"""실패한 빌드·테스트의 원인을 모델이 찾아 고치고 프로그램이 다시 돌려 확인한다
(docs/DESIGN.md 4.13). 실패와 회차마다의 원인·바꾼 내용·결과는 `test_fix_tries`에 남고, 같은 실패를
다시 만나면 모델에게 자료로 준다."""

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from app.shared.db_pure import FixAttempt, TestFixTry
from app.shared.job_pure import PRJob
from app.worker.config.repo_config_pure import ModelSettings
from app.worker.core.bundle_pure import TESTS_BUNDLE
from app.worker.core.secret_pure import find_secret, find_secret_in_text
from app.worker.fix import scope, test_fix_pure
from app.worker.fix.conflict import done_fixes
from app.worker.fix.model_fix import FIX_CALL_BUDGET_USD, file_hashes
from app.worker.fix.model_fix_pure import Written, written_from_json, written_to_json
from app.worker.fix.proposal_pure import SECRET_BLOCKED
from app.worker.fix.test_fix_pure import TEST_FIX_POLICY, PastTry, TestFix, TestTry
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
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, PrScope
from app.worker.store.state import Store
from app.worker.testing.test_lines import format_test_line
from app.worker.testing.test_run_pure import TestRun

_FOUND: Final = "고치기 전"

log = logging.getLogger(__name__)


@dataclass
class TestFixTools:
    """테스트 수정이 쓰는 외부 동작."""

    __test__ = False

    run_model: EditCode
    run_tests: Callable[[], TestRun]  # worktree의 지금 상태를 빌드·테스트한다
    max_diff_chars: int
    command: PipelineTool | None = None
    is_stale: Callable[[], bool] = lambda: False
    secrets: Sequence[str] = ()
    commands: Sequence[str] = ()  # 빌드와 테스트가 돌리는 명령


class _Cancelled(Exception):
    pass


class _CapHit(Exception):
    pass


def _names(run: TestRun) -> tuple[str, ...]:
    return test_fix_pure.failed_names(run, format_test_line(run))


def _past(store: Store, repo_name: str, failed: Sequence[str]) -> list[PastTry]:
    """같은 것이 실패했던 회차 (새것부터)."""
    found = []
    for row in store.test_fix_tries(repo_name):
        names = tuple(json.loads(row.failed_json))
        if row.attempt and set(names) & set(failed):
            found.append(PastTry(row.pr_number, names, row.cause, row.diff, row.result))
    return found


def fix_tests(
    job: PRJob,
    before: TestRun,
    *,
    worktree: Path,
    pr_diff: str,
    store: Store,
    budget: CallBudget,
    models: ModelSettings,
    max_attempts: int,
    tools: TestFixTools,
    generation: int,
) -> TestFix | None:
    """before에서 실패한 것을 고친다. 회차마다 모델이 고치면 프로그램이 전체를 한 번 돌리고, 또
    실패하면 그 출력을 넘겨 다시 고치게 한다(max_attempts회까지). 새 커밋이 와서 멈추면 None."""
    failed = _names(before)
    past = _past(store, job.repo, failed)
    done = done_fixes(store, job.repo)
    used: list[str] = []
    tries: list[TestTry] = []
    last = {"names": failed, "output": test_fix_pure.failure_output(before)}

    def clean(text: str) -> str:
        return "" if find_secret_in_text(text, tools.secrets) else text

    def keep(attempt: int, cause: str, diff: str, result: str, run: TestRun | None) -> None:
        """실패나 회차 하나를 남긴다. 비밀값이 보이는 글은 비운다."""
        store.add_test_fix_try(TestFixTry(
            repo=job.repo, pr_number=job.pr_number, head_sha=job.head_sha, attempt=attempt,
            failed_json=json.dumps(list(last["names"]), ensure_ascii=False),
            output=clean(last["output"]), cause=clean(cause), diff=clean(diff),
            result=clean(result),
        ))  # fmt: skip
        if run is not None:
            last["names"] = () if run.ok else _names(run)
            last["output"] = test_fix_pure.failure_output(run)
        if attempt:
            tries.append(TestTry(attempt, tuple(last["names"]), clean(cause), clean(result)))

    def outcome(status: test_fix_pure.TestFixStatus, detail: str = "") -> TestFix:
        return TestFix(
            status, failed, tuple(tries), detail, models=tuple(dict.fromkeys(used)),
            attempts=len(tries),
        )  # fmt: skip

    keep(0, "", "", _FOUND, None)
    outside = repo.outside_symlinks(worktree)
    if outside:
        return outcome("refused", f"worktree 밖을 가리키는 심볼릭 링크: {', '.join(outside[:5])}")
    ignored_before = scope.snapshot_ignored(worktree)

    def not_here(args: object) -> str:
        return "이 단계에서는 쓰지 않는다. 네가 끝내면 프로그램이 전체를 돌린다"

    pipeline_tools: dict[str, PipelineTool] = {
        mcp_pure.CHECK_RULES: not_here, mcp_pure.RUN_TESTS: not_here,
    }  # fmt: skip
    if tools.command is not None:
        pipeline_tools[mcp_pure.RUN_COMMAND] = tools.command

    def write(state: LoopState) -> WriteResult:
        attempt, tier = state["attempt"], state["tier"]
        model = models.heavy if tier == "heavy" else models.light
        feedback = state.get("feedback", [])
        current = repo.head_diff(worktree)
        key = test_fix_pure.write_key(job.head_sha, current, feedback, model, generation)
        entry = store.cached_result(key)
        if entry is not None:
            written = written_from_json(entry.result_json)
            if written.patch:
                try:
                    repo.apply_patch(worktree, written.patch)
                except repo.GitError as e:
                    raise WriteFailed(f"저장한 수정을 적용하지 못함: {e}") from e
            budget.record_hit(PrScope(), stage="fix", tier=tier, model=model)
            return WriteResult(artifact=key)
        call = budget.begin(PrScope(), stage="fix", tier=tier, model=model, attempt=attempt)
        if isinstance(call, Denied):
            raise _CapHit(call.reason)
        result = tools.run_model(
            worktree,
            test_fix_pure.build_prompt(
                failed, test_fix_pure.failure_output(before), pr_diff=pr_diff,
                max_chars=tools.max_diff_chars, past=past, feedback=feedback, current=current,
                done=done, commands=tools.commands,
            ),
            system_prompt=test_fix_pure.SYSTEM_PROMPT, model=model,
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
        log.info("테스트 수정 %d회차: 명령 %d회, %.0f초", attempt, result.tool_usage.run_command,
                 result.tool_usage.seconds)  # fmt: skip
        if result.environment:
            raise AIEnvironmentError(result.environment)
        if tools.is_stale():
            raise _Cancelled
        if failure is not None:
            keep(attempt, "", repo.head_diff(worktree), failure, None)
            raise WriteFailed(failure)
        store.save_result(
            key, stage="fix", model=result.model_id or model,
            prompt_version=test_fix_pure.PROMPT_VERSION,
            result_json=written_to_json(Written(result.applied, result.text)),
        )  # fmt: skip
        return WriteResult(artifact=key)

    def verify(state: LoopState) -> Verdict:
        entry = store.cached_result(state["artifact"])
        if entry is None:
            raise LookupError(f"저장한 수정이 없다: {state['artifact']}")
        text, attempt = written_from_json(entry.result_json).text, state["attempt"]
        cause = test_fix_pure.cause_of(text)

        def retry(why: str, patch: str, run: TestRun | None = None) -> Verdict:
            log.info("테스트 수정 %d회차 실패: %s (원인: %s)", attempt, why, cause)
            keep(attempt, cause, patch, why, run)
            shown = f"{why}\n찾은 원인: {cause}"
            if run is not None:
                shown += f"\n{test_fix_pure.failure_output(run)}"
            return Verdict("retry", shown)

        changed = scope.track_changes(worktree)
        patch = repo.head_diff(worktree)
        if not changed:
            return retry("아무 파일도 바꾸지 않음", patch)
        checked = scope.check_scope(worktree, set(changed), ignored_before, policy=TEST_FIX_POLICY)
        if not checked.ok:
            return retry(f"바꿀 수 없는 것을 바꿈 (되돌린다): {checked.detail}", patch)
        kind = find_secret(patch, tools.secrets) or find_secret_in_text(text, tools.secrets)
        if kind is not None:
            why = f"{SECRET_BLOCKED} ({kind})"
            keep(attempt, "", "", why, None)
            return Verdict("drop", why)
        run = tools.run_tests()
        if run.cancelled or tools.is_stale():
            raise _Cancelled
        if not run.ok:
            return retry(f"아직 실패함: {', '.join(_names(run))}", patch, run)
        if test_fix_pure.tests_lost(before, run):
            return retry("테스트를 없애거나 건너뛰게 함. 되살리고 원인을 고친다", patch)
        keep(attempt, cause, patch, "", run)
        passed.update(explanation=text, files=changed, tests=run.passed_count)
        return Verdict("pass")

    passed: dict[str, object] = {}
    policy = LoopPolicy(
        max_attempts=max_attempts, may_call=budget.may_call(PrScope()),
        heavy_after=None if models.heavy == models.light else HEAVY_AFTER_FAILURES,
    )  # fmt: skip
    try:
        final = build_loop("tests", write, verify, policy).invoke({"task": {}})
    except _Cancelled:
        return None
    except _CapHit as e:
        return outcome("budget", str(e))
    detail = final.get("detail", "")
    match final["outcome"]:
        case "accepted":
            return replace(outcome("ready"), **passed)
        case "dropped":
            return outcome("dropped", detail)
        case "budget":
            return outcome("budget", detail or "호출 상한")
        case _:
            return outcome("failed", detail)


def save_attempt(store: Store, job: PRJob, fix: TestFix, worktree: Path) -> TestFix:
    """결과를 `fix_attempts`에 저장하고 그 id를 붙인다. 통과한 패치만 저장한다."""
    ready = fix.ready
    attempt_id = store.save_fix_attempt(FixAttempt(
        repo=job.repo, pr_number=job.pr_number, head_sha=job.head_sha,
        merge_base=fix.base or job.base_sha,
        bundle=TESTS_BUNDLE, status=fix.status, attempts=fix.attempts,
        models_json=json.dumps(list(fix.models)), detail=fix.detail, targets_json="[]",
        patch=repo.head_diff(worktree) if ready else None,
        explanation_json=json.dumps(fix.explanation, ensure_ascii=False) if ready else None,
        file_hashes_json=json.dumps(file_hashes(worktree, fix.files)) if ready else None,
    ))  # fmt: skip
    if not ready:
        log.warning("실패한 테스트를 고치지 못함 %s#%s (%s, %d회): %s",
                    job.repo, job.pr_number, fix.status, fix.attempts, fix.detail)  # fmt: skip
    return replace(fix, attempt_id=attempt_id)
