"""PR과 대상 브랜치의 충돌을 모델이 풀고 프로그램이 확인한다 (docs/DESIGN.md 4.12).

충돌 표시가 든 합친 트리를 임시 커밋으로 만들어 그 위의 worktree에서 고친다. 그래서 모델이 바꾼
것이 `git diff HEAD` 그대로이고, 허용 범위·비밀값·저장과 다시 적용이 다른 수정안과 같은 코드로 돈다.
임시 커밋은 올리지 않는다. 올리는 커밋은 푼 결과의 트리에 PR head와 대상 브랜치의 끝을 부모로 둔
병합 커밋이다(`app/worker/fix/proposal.py`).
"""

import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from app.shared.db_pure import FixAttempt
from app.shared.job_pure import PRJob
from app.worker.config.repo_config_pure import ModelSettings
from app.worker.core.bundle_pure import CONFLICT_BUNDLE, TESTS_BUNDLE
from app.worker.core.secret_pure import find_secret, find_secret_in_text
from app.worker.fix import conflict_pure, scope
from app.worker.fix.conflict_pure import CONFLICT_POLICY, Conflict, ConflictFix, DoneFix, Side
from app.worker.fix.model_fix import FIX_CALL_BUDGET_USD, MAX_FILE_BYTES, file_hashes
from app.worker.fix.model_fix_pure import Written, written_from_json, written_to_json
from app.worker.fix.proposal_pure import SECRET_BLOCKED
from app.worker.git import repo
from app.worker.git.git_pure import TEMPORARY_AUTHOR
from app.worker.model import mcp_pure
from app.worker.model.loop import (
    HEAVY_AFTER_FAILURES,
    LoopPolicy,
    LoopState,
    Verdict,
    WriteFailed,
    WriteResult,
    build_loop,
)
from app.worker.model.model_backend import (
    FIX_TOOLS_TIMEOUT_S,
    AIEnvironmentError,
    EditCode,
    EditResult,
    PipelineTool,
)
from app.worker.sandbox.safe_read import read_regular_file
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, PrScope
from app.worker.store.state import Store

MAX_COMMITS: Final = 30  # 한쪽마다 모델에게 보이는 커밋 수

log = logging.getLogger(__name__)


@dataclass
class ConflictTools:
    """충돌 해결이 쓰는 외부 동작."""

    run_model: EditCode
    max_diff_chars: int
    command: PipelineTool | None = None
    is_stale: Callable[[], bool] = lambda: False
    secrets: Sequence[str] = ()


PARALLEL: Final = 6  # 나란히 도는 충돌 해결 호출 수


class _Cancelled(Exception):
    pass


class _CapHit(Exception):
    pass


def find(worktree: Path, head_sha: str, base_ref: str) -> Conflict | None:
    """PR head에 대상 브랜치의 지금 끝을 합칠 때의 충돌. 없으면 None."""
    base_sha = repo.fetch_branch(worktree, base_ref)
    merged = repo.merge_tree(worktree, head_sha, base_sha)
    if not merged.files and not merged.problems:
        if repo.crossed(worktree, head_sha, base_sha):
            return Conflict(base_ref, base_sha, ())
        return None
    why = conflict_pure.unsupported(merged)
    if why:
        return Conflict(base_ref, base_sha, merged.files, unsupported=why)
    binary = {
        f for commit in (merged.tree, head_sha, base_sha)
        for f in repo.binary_paths(worktree, commit, merged.files)
    }  # fmt: skip
    texts_in = [f for f in merged.files if f not in binary]
    try:
        texts = [_text_at(worktree, merged.tree, f) for f in texts_in]
    except UnicodeDecodeError:
        return Conflict(base_ref, base_sha, merged.files, unsupported="글로 읽을 수 없는 파일")
    places = sum(conflict_pure.count_places(t) for t in texts)
    notes = conflict_pure.other_conflicts(merged)
    if binary:
        notes = (*notes, f"{conflict_pure.BINARY_NOTE}: {', '.join(sorted(binary))}")
    return Conflict(base_ref, base_sha, merged.files, places or len(notes), notes=notes,
                    binary=tuple(sorted(binary)))  # fmt: skip


def _text_at(worktree: Path, commit: str, path: str) -> str:
    entry = repo.list_base_entries(worktree, commit, [path]).get(path)
    return "" if entry is None else repo.read_blob(worktree, entry.sha)


@contextmanager
def merged_worktree(worktree: Path, head_sha: str, base_sha: str) -> Iterator[tuple[Path, str]]:
    """충돌 표시가 든 합친 코드의 worktree와 그 임시 커밋."""
    tree = repo.merge_tree(worktree, head_sha, base_sha).tree
    sha = repo.commit_tree(worktree, tree, (head_sha, base_sha), "merge", TEMPORARY_AUTHOR)
    with repo.side_worktree(worktree, sha) as side:
        yield side, sha


def _sides(merged: Path, conflict: Conflict, head_sha: str) -> list[Side]:
    fork = repo.merge_base(merged, conflict.base_sha, head_sha)
    return [
        Side(
            label,
            repo.path_commits(merged, fork, sha, conflict.files, MAX_COMMITS),
            "".join(
                repo.commit_diff(merged, fork, sha, f)
                for f in conflict.files
                if f not in conflict.binary
            ),
        )
        for label, sha in (("PR 쪽", head_sha), ("대상 브랜치 쪽", conflict.base_sha))
    ]


def _read(worktree: Path, rel: str) -> str:
    path = repo.worktree_file(worktree, rel)
    data = read_regular_file(path, max_bytes=MAX_FILE_BYTES) if path is not None else None
    return data.decode("utf-8", errors="replace") if data is not None else ""


def _reuse(store: Store, repo_name: str, merged: Path, files: Sequence[str]) -> int:
    """앞서 푼 같은 충돌의 답을 파일에 넣고 그 곳의 수를 돌려준다. 답이 없는 곳은 그대로 둔다."""
    count = 0
    for path in files:
        target, split = (
            repo.worktree_file(merged, path),
            conflict_pure.split_places(_read(merged, path)),
        )
        if target is None or split is None:
            continue
        entries = [
            store.cached_result(conflict_pure.place_key(repo_name, path, p)) for p in split.places
        ]
        hits = sum(e is not None for e in entries)
        if hits:
            answers = [
                marked if e is None else json.loads(e.result_json)
                for marked, e in zip(split.marked, entries, strict=True)
            ]
            target.write_bytes(split.fill(answers).encode())
            count += hits
    return count


def _save_places(
    store: Store, repo_name: str, merged: Path, marked: Mapping[str, str], model: str
) -> None:
    """확인을 통과한 답을 충돌한 곳마다 저장한다. 같은 충돌에 답이 둘이면 저장하지 않는다."""
    for path, text in marked.items():
        split = conflict_pure.split_places(text)
        answers = split.answers_in(_read(merged, path)) if split is not None else None
        if split is None or answers is None:
            continue
        by_key: dict[str, set[str]] = {}
        for place, answer in zip(split.places, answers, strict=True):
            by_key.setdefault(conflict_pure.place_key(repo_name, path, place), set()).add(answer)
        for key, found in by_key.items():
            if len(found) == 1:
                store.save_result(
                    key, stage="fix", model=model, prompt_version=conflict_pure.PROMPT_VERSION,
                    result_json=json.dumps(found.pop(), ensure_ascii=False),
                )  # fmt: skip


def done_fixes(store: Store, repo_name: str) -> list[DoneFix]:
    """이 저장소에서 통과한 충돌 해결과 테스트 수정 (새것부터). 같은 수정은 하나만 남긴다."""
    found = {}
    for row in store.done_fixes(repo_name, (CONFLICT_BUNDLE, TESTS_BUNDLE)):
        text = json.loads(row.explanation_json) if row.explanation_json else ""
        found.setdefault((row.pr_number, row.patch), DoneFix(row.pr_number, text, row.patch or ""))
    return list(found.values())


def resolve(
    conflict: Conflict,
    *,
    merged: Path,
    head_sha: str,
    store: Store,
    budget: CallBudget,
    models: ModelSettings,
    max_attempts: int,
    tools: ConflictTools,
    generation: int,
) -> ConflictFix | None:
    """merged(`merged_worktree`)의 충돌한 파일을 모델이 고친다. 새 커밋이 와서 멈추면 None.

    앞서 푼 같은 충돌(다른 PR, 대상 브랜치가 나아가기 전)은 저장한 답을 넣고, 모두 채워졌으면 모델을
    부르지 않는다. 규칙과 테스트는 보지 않는다. 올린 커밋의 검사가 본다.
    """
    files = conflict.files
    used: list[str] = []
    reused = 0

    def outcome(status: conflict_pure.ConflictStatus, attempts: int, detail: str = "",
                explanation: str = "") -> ConflictFix:  # fmt: skip
        return ConflictFix(
            status, files, detail, explanation, models=tuple(dict.fromkeys(used)),
            attempts=attempts, reused=reused,
        )  # fmt: skip

    outside = repo.outside_symlinks(merged)
    if outside:
        return outcome(
            "refused", 0, f"worktree 밖을 가리키는 심볼릭 링크: {', '.join(outside[:5])}"
        )
    ignored_before = scope.snapshot_ignored(merged)
    sides = _sides(merged, conflict, head_sha)
    written = [f for f in files if f not in conflict.binary]
    originals = {
        f: [_text_at(merged, sha, f) for sha in (head_sha, conflict.base_sha)] for f in written
    }
    marked = {f: _read(merged, f) for f in written}
    done = done_fixes(store, budget.repo)
    explanation = ""

    def left() -> list[str]:
        return [f for f in written if problem(f)]

    def problem(path: str) -> str:
        """그 파일을 아직 풀지 못한 까닭. 풀었으면 ""."""
        text = _read(merged, path)
        if conflict_pure.leftover(text, originals[path]):
            return f"{path}: 충돌 표시가 남음"
        if count := conflict_pure.diff_signs(text, originals[path]):
            return f"{path}: 변경 내용의 `+`나 `-`가 줄 앞에 들어감 ({count}줄). 기호를 뗀다"
        return ""

    def check_tool(mine: Sequence[str]) -> PipelineTool:
        def check_markers(args: Mapping[str, str]) -> str:
            found = [f for f in left() if f in mine]
            return "\n".join(map(problem, found)) or "남은 충돌 표시 없음"

        return check_markers

    pipeline_tools: dict[str, PipelineTool] = {
        mcp_pure.RUN_TESTS: lambda args: "이 단계에서는 돌리지 않는다. 커밋을 올린 뒤에 돌린다",
    }
    if tools.command is not None:
        pipeline_tools[mcp_pure.RUN_COMMAND] = tools.command

    def write(state: LoopState) -> WriteResult:
        attempt, tier = state["attempt"], state["tier"]
        model = models.heavy if tier == "heavy" else models.light
        feedback = state.get("feedback", [])
        key = conflict_pure.write_key(
            head_sha, conflict.base_sha, repo.head_diff(merged), feedback, model, generation
        )
        entry = store.cached_result(key)
        if entry is not None:
            written = written_from_json(entry.result_json)
            if written.patch:
                try:
                    repo.apply_patch(merged, written.patch)
                except repo.GitError as e:
                    raise WriteFailed(f"저장한 해결을 적용하지 못함: {e}") from e
            budget.record_hit(PrScope(), stage="fix", tier=tier, model=model)
            return WriteResult(artifact=key)
        jobs = []
        remaining = left()
        asked = conflict_pure.groups(remaining, files, conflict.notes)
        if feedback and not remaining:  # 표시는 없는데 확인에 떨어졌다. 모두 함께 다시 본다
            asked = [files]
        for group in asked:
            call = budget.begin(PrScope(), stage="fix", tier=tier, model=model, attempt=attempt)
            if isinstance(call, Denied):
                if not jobs:
                    raise _CapHit(call.reason)
                break
            jobs.append((group, call))
        prompts = [
            conflict_pure.build_prompt(
                files, sides, max_chars=tools.max_diff_chars, feedback=feedback,
                notes=conflict.notes, done=done, mine=group if len(jobs) > 1 else (),
            )
            for group, _ in jobs
        ]  # fmt: skip

        def run(job: tuple[tuple[str, ...], int], prompt: str) -> EditResult:
            return tools.run_model(
                merged, prompt, system_prompt=conflict_pure.SYSTEM_PROMPT, model=model,
                max_budget_usd=FIX_CALL_BUDGET_USD[tier],
                tools={**pipeline_tools, mcp_pure.CHECK_RULES: check_tool(job[0])},
                timeout=FIX_TOOLS_TIMEOUT_S,
            )  # fmt: skip

        with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
            results = list(pool.map(run, jobs, prompts))
        failure = None
        for (group, call), result in zip(jobs, results, strict=True):
            failed = None if result.ok else f"모델 호출 실패: {result.error}: {result.detail}"
            budget.finish(
                call, ok=result.ok, error=failed, model_id=result.model_id,
                input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                permission_denials=len(result.permission_denials),
            )  # fmt: skip
            used.append(result.model_id or model)
            log.info("충돌 해결 모델 %s: 도구 %d회, 명령 %d회, %.0f초", list(group),
                     result.tool_uses, result.tool_usage.run_command,
                     result.tool_usage.seconds)  # fmt: skip
            failure = failure or failed
        for result in results:
            if result.environment:
                raise AIEnvironmentError(result.environment)
        if tools.is_stale():
            raise _Cancelled
        if failure is not None:  # 다른 묶음이 푼 것은 남아 있고, 다음 회차는 남은 것만 묻는다
            raise WriteFailed(failure)
        store.save_result(
            key, stage="fix", model=used[-1],
            prompt_version=conflict_pure.PROMPT_VERSION,
            result_json=written_to_json(Written(
                b"".join(r.applied for r in results),
                "\n".join(r.text.strip() for r in results if r.text.strip()),
            )),
        )  # fmt: skip
        return WriteResult(artifact=key)

    def verify(state: LoopState) -> Verdict:
        entry = store.cached_result(state["artifact"])
        if entry is None:
            raise LookupError(f"저장한 해결이 없다: {state['artifact']}")
        return check(written_from_json(entry.result_json).text)

    def check(text: str) -> Verdict:
        nonlocal explanation
        changed = scope.track_changes(merged)
        checked = scope.check_scope(merged, set(files), ignored_before, policy=CONFLICT_POLICY)
        if not checked.ok:
            return Verdict("retry", f"충돌한 파일이 아닌 변경 (되돌린다): {checked.detail}")
        patch = repo.head_diff(merged) if changed else ""
        kind = find_secret(patch, tools.secrets) or find_secret_in_text(text, tools.secrets)
        if kind is not None:
            return Verdict("drop", f"{SECRET_BLOCKED} ({kind})")
        if remaining := left():
            return Verdict("retry", "\n".join(map(problem, remaining)))
        explanation = text
        return Verdict("pass")

    def ready(attempts: int) -> ConflictFix:
        _save_places(store, budget.repo, merged, marked, used[-1] if used else models.light)
        return replace(
            outcome("ready", attempts, "", explanation), changed=scope.track_changes(merged)
        )

    policy = LoopPolicy(
        max_attempts=max_attempts, may_call=budget.may_call(PrScope()),
        heavy_after=None if models.heavy == models.light else HEAVY_AFTER_FAILURES,
    )  # fmt: skip
    start: LoopState = {"task": {}}
    try:
        reused = _reuse(store, budget.repo, merged, written)
        if reused:
            log.info("앞서 푼 같은 충돌의 답을 씀: %d곳 중 %d곳", conflict.places, reused)
        if reused and not left() and not conflict.notes:
            verdict = check("")
            if verdict.status == "pass":
                return ready(0)
            if verdict.status == "drop":
                repo.reset_worktree(merged)
                ignored_before, reused = scope.snapshot_ignored(merged), 0
            else:
                start["feedback"] = [verdict.detail]
        final = build_loop("conflict", write, verify, policy).invoke(start)
    except _Cancelled:
        return None
    except _CapHit as e:
        return outcome("budget", len(used), str(e))
    attempts, detail = final.get("attempt", 0), final.get("detail", "")
    match final["outcome"]:
        case "accepted":
            return ready(attempts)
        case "dropped":
            return outcome("dropped", attempts, detail)
        case "budget":
            return outcome("budget", attempts, detail or "호출 상한")
        case _:
            return outcome("failed", attempts, detail)


def save_attempt(
    store: Store, job: PRJob, conflict: Conflict, fix: ConflictFix, merged: Path
) -> ConflictFix:
    """결과를 `fix_attempts`에 저장하고 그 id를 붙인다. merge_base 자리에는 합친 대상 브랜치의
    커밋을 적는다. 패치는 충돌 표시가 든 임시 커밋과의 차이다."""
    ready = fix.ready
    hashes = file_hashes(merged, fix.changed)
    attempt_id = store.save_fix_attempt(FixAttempt(
        repo=job.repo, pr_number=job.pr_number, head_sha=job.head_sha,
        merge_base=conflict.base_sha, bundle=CONFLICT_BUNDLE, status=fix.status,
        attempts=fix.attempts, models_json=json.dumps(list(fix.models)), detail=fix.detail,
        targets_json="[]", patch=repo.head_diff(merged) if ready else None,
        explanation_json=json.dumps(fix.explanation, ensure_ascii=False) if ready else None,
        file_hashes_json=json.dumps(hashes) if ready else None,
    ))  # fmt: skip
    if not ready:
        log.warning("충돌을 풀지 못함 %s#%s (%s): %s",
                    job.repo, job.pr_number, fix.status, fix.detail)  # fmt: skip
    return replace(fix, attempt_id=attempt_id)
