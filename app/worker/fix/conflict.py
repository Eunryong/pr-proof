"""PR과 대상 브랜치의 충돌을 모델이 풀고 프로그램이 확인한다 (docs/DESIGN.md 4.12).

충돌 표시가 든 합친 트리를 임시 커밋으로 만들어 그 위의 worktree에서 고친다. 그래서 모델이 바꾼
것이 `git diff HEAD` 그대로이고, 허용 범위·비밀값·저장과 다시 적용이 다른 수정안과 같은 코드로 돈다.
임시 커밋은 올리지 않는다. 올리는 커밋은 푼 결과의 트리에 PR head와 대상 브랜치의 끝을 부모로 둔
병합 커밋이다(`app/worker/fix/proposal.py`).
"""

import json
import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from app.shared.db_pure import FixAttempt
from app.shared.job_pure import PRJob
from app.worker.config.repo_config_pure import ModelSettings
from app.worker.core.bundle_pure import CONFLICT_BUNDLE
from app.worker.core.secret_pure import find_secret, find_secret_in_text
from app.worker.fix import conflict_pure, scope
from app.worker.fix.conflict_pure import CONFLICT_POLICY, Conflict, ConflictFix, Side
from app.worker.fix.model_fix import FIX_CALL_BUDGET_USD, MAX_FILE_BYTES, file_hashes
from app.worker.fix.model_fix_pure import Written, written_from_json, written_to_json
from app.worker.fix.proposal_pure import SECRET_BLOCKED
from app.worker.fix.scope_pure import parse_porcelain
from app.worker.git import repo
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
    PipelineTool,
)
from app.worker.sandbox.safe_read import read_regular_file
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, PrScope
from app.worker.store.state import Store
from app.worker.testing.test_lines import format_test_line
from app.worker.testing.test_run_pure import TestRun

MAX_COMMITS: Final = 30  # 한쪽마다 모델에게 보이는 커밋 수
_TEMPORARY: Final = ("pr-proof", "pr-proof@localhost")

# 이 상태면 고쳐서 나아질 것이 없다. 충돌만 풀고 돌리지 못했다고 알린다
_UNTESTED: Final = frozenset({"no_env", "unrunnable", "no_tests"})

log = logging.getLogger(__name__)


@dataclass
class ConflictTools:
    """충돌 해결이 쓰는 외부 동작."""

    run_model: EditCode
    # 합친 worktree의 지금 상태를 빌드·테스트한다
    run_tests: Callable[[], TestRun]
    # 합치기 전 PR의 빌드·테스트. 합친 코드가 실패했을 때만 한 번 부른다
    run_before: Callable[[], TestRun]
    max_diff_chars: int
    command: PipelineTool | None = None
    is_stale: Callable[[], bool] = lambda: False
    secrets: Sequence[str] = ()


@dataclass(frozen=True)
class _Solved:
    """충돌을 푼 상태 하나: 모델의 글, 패치, 합친 코드의 실행, 새로 실패한 것."""

    text: str
    patch: str
    run: TestRun
    broken: tuple[str, ...]


class _Cancelled(Exception):
    pass


class _CapHit(Exception):
    pass


def find(worktree: Path, head_sha: str, base_ref: str) -> Conflict | None:
    """PR head에 대상 브랜치의 지금 끝을 합칠 때의 충돌. 없으면 None."""
    base_sha = repo.fetch_branch(worktree, base_ref)
    merged = repo.merge_tree(worktree, head_sha, base_sha)
    if not merged.files and not merged.problems:
        return None
    why = conflict_pure.unsupported(merged)
    if why:
        return Conflict(base_ref, base_sha, merged.files, unsupported=why)
    try:
        texts = [_text_at(worktree, merged.tree, f) for f in merged.files]
    except UnicodeDecodeError:
        return Conflict(base_ref, base_sha, merged.files, unsupported="글로 읽을 수 없는 파일")
    places = sum(conflict_pure.count_places(t) for t in texts)
    return Conflict(base_ref, base_sha, merged.files, places)


def _text_at(worktree: Path, commit: str, path: str) -> str:
    entry = repo.list_base_entries(worktree, commit, [path]).get(path)
    return "" if entry is None else repo.read_blob(worktree, entry.sha)


@contextmanager
def merged_worktree(worktree: Path, head_sha: str, base_sha: str) -> Iterator[tuple[Path, str]]:
    """충돌 표시가 든 합친 코드의 worktree와 그 임시 커밋."""
    tree = repo.merge_tree(worktree, head_sha, base_sha).tree
    sha = repo.commit_tree(worktree, tree, (head_sha, base_sha), "merge", _TEMPORARY)
    with repo.side_worktree(worktree, sha) as side:
        yield side, sha


def _sides(merged: Path, conflict: Conflict, head_sha: str) -> list[Side]:
    fork = repo.merge_base(merged, conflict.base_sha, head_sha)
    return [
        Side(
            label,
            repo.path_commits(merged, fork, sha, conflict.files, MAX_COMMITS),
            "".join(repo.commit_diff(merged, fork, sha, f) for f in conflict.files),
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
    """merged(`merged_worktree`)의 충돌을 모델이 풀고 출구 검사를 한다. 새 커밋이 와서 멈추면 None.

    앞서 푼 같은 충돌(다른 PR, 대상 브랜치가 나아가기 전)은 저장한 답을 넣고, 모두 채워졌으면 모델을
    부르지 않는다. 충돌이 풀리면 프로그램이 합친 코드의 빌드·테스트를 한 번 돌린다. 새로 실패한 것이
    있으면 실패한 글을 넘겨 모델이 고치게 하고 다시 한 번 돌린다. 이때는 충돌하지 않은 파일도 바꿀
    수 있다. 끝내 고치지 못하면 충돌만 푼 것을 돌려주고 실패한 것을 broken에 적는다.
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
    originals = {
        f: [_text_at(merged, sha, f) for sha in (head_sha, conflict.base_sha)] for f in files
    }
    marked = {f: _read(merged, f) for f in files}
    tracked = set(repo.list_files(merged))
    solved: list[_Solved] = []  # 충돌이 풀린 회차. 첫 번째는 충돌한 파일만 바꾼 것이다
    before: list[TestRun] = []

    def left() -> list[str]:
        return [f for f in files if conflict_pure.leftover(_read(merged, f), originals[f])]

    def check_tool(args: Mapping[str, str]) -> str:
        remaining = left()
        return f"충돌 표시가 남음: {', '.join(remaining)}" if remaining else "남은 충돌 표시 없음"

    pipeline_tools: dict[str, PipelineTool] = {
        mcp_pure.CHECK_RULES: check_tool,
        mcp_pure.RUN_TESTS: lambda args: "네가 끝내면 프로그램이 한 번 돌린다",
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
        call = budget.begin(PrScope(), stage="fix", tier=tier, model=model, attempt=attempt)
        if isinstance(call, Denied):
            raise _CapHit(call.reason)
        result = tools.run_model(
            merged,
            conflict_pure.build_prompt(
                files, sides, max_chars=tools.max_diff_chars, feedback=feedback
            ),
            system_prompt=conflict_pure.SYSTEM_PROMPT, model=model,
            max_budget_usd=FIX_CALL_BUDGET_USD[tier], tools=pipeline_tools,
            timeout=FIX_TOOLS_TIMEOUT_S,
        )  # fmt: skip
        failure = None if result.ok else f"모델 호출 실패: {result.error}: {result.detail}"
        budget.finish(
            call, ok=result.ok, error=failure, model_id=result.model_id,
            input_tokens=result.input_tokens, output_tokens=result.output_tokens,
            permission_denials=len(result.permission_denials),
        )  # fmt: skip
        used.append(result.model_id or model)
        log.info("충돌 해결 모델: 명령 %d회, %.0f초",
                 result.tool_usage.run_command,
                 result.tool_usage.seconds)  # fmt: skip
        if result.environment:
            raise AIEnvironmentError(result.environment)
        if tools.is_stale():
            raise _Cancelled
        if failure is not None:
            raise WriteFailed(failure)
        store.save_result(
            key, stage="fix", model=result.model_id or model,
            prompt_version=conflict_pure.PROMPT_VERSION,
            result_json=written_to_json(Written(result.applied, result.text)),
        )  # fmt: skip
        return WriteResult(artifact=key)

    def verify(state: LoopState) -> Verdict:
        entry = store.cached_result(state["artifact"])
        if entry is None:
            raise LookupError(f"저장한 해결이 없다: {state['artifact']}")
        return check(written_from_json(entry.result_json).text)

    def check(text: str) -> Verdict:
        # 충돌이 풀린 뒤 합친 코드가 실패하면 그것을 고치는 데 필요한 다른 파일도 바꿀 수 있다
        allowed = tracked if solved else set(files)
        checked = scope.check_scope(merged, allowed, ignored_before, policy=CONFLICT_POLICY)
        if not checked.ok:
            return Verdict("drop", f"허용 범위 밖의 변경: {checked.detail}")
        patch = repo.head_diff(merged)
        kind = find_secret(patch, tools.secrets) or find_secret_in_text(text, tools.secrets)
        if kind is not None:
            return Verdict("drop", f"{SECRET_BLOCKED} ({kind})")
        if remaining := left():
            return Verdict("retry", f"충돌 표시가 남음: {', '.join(remaining)}")
        run = tools.run_tests()
        if run.cancelled or tools.is_stale():
            raise _Cancelled
        if run.status in _UNTESTED:
            solved.append(_Solved(text, patch, run, ()))
            return Verdict("pass")
        if not run.ok and not before:
            before.append(tools.run_before())
        broken = conflict_pure.broken_by_merge(
            run, before[0] if before else None, format_test_line(run)
        )
        if not broken and solved and conflict_pure.tests_lost(solved[0].run, run):
            return Verdict("retry", "테스트를 없애거나 건너뛰게 했다. 되살리고 원인을 고친다")
        solved.append(_Solved(text, patch, run, broken))
        if not broken:
            return Verdict("pass")
        log.info("합친 코드에서 새로 실패함: %s", ", ".join(broken))
        why = f"충돌은 풀렸지만 합친 코드에서 새로 실패함: {', '.join(broken)}\n{run.output}"
        return Verdict("retry", why)

    def ready(attempts: int) -> ConflictFix:
        """마지막 회차가 통과했으면 그것, 아니면 충돌만 푼 첫 회차로 되돌린 것."""
        last = solved[-1]
        if last.broken:
            last = solved[0]
            repo.reset_worktree(merged)
            repo.apply_patch(merged, last.patch.encode())
        _save_places(store, budget.repo, merged, marked, used[-1] if used else models.light)
        changed = {e.path for e in parse_porcelain(repo.status(merged))}
        return replace(
            outcome("ready", attempts, "", last.text),
            extra=tuple(sorted(changed - set(files))), tests=last.run.passed_count,
            broken=last.broken,
            untested=format_test_line(last.run) if last.run.status in _UNTESTED else "",
        )  # fmt: skip

    policy = LoopPolicy(
        max_attempts=max_attempts, may_call=budget.may_call(PrScope()),
        heavy_after=None if models.heavy == models.light else HEAVY_AFTER_FAILURES,
    )  # fmt: skip
    start: LoopState = {"task": {}}
    try:
        reused = _reuse(store, budget.repo, merged, files)
        if reused:
            log.info("앞서 푼 같은 충돌의 답을 씀: %d곳 중 %d곳", conflict.places, reused)
        if reused and not left():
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
        return ready(len(used)) if solved else outcome("budget", len(used), str(e))
    attempts, detail = final.get("attempt", 0), final.get("detail", "")
    if solved:
        return ready(attempts)
    match final["outcome"]:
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
    hashes = file_hashes(merged, (*fix.files, *fix.extra))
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
