"""실패한 빌드·테스트의 원인을 모델이 한 회차씩 고친다 (docs/DESIGN.md 4.13). 수정 → 빌드 →
테스트를 도는 선은 그래프(`graph.py`)에 있고, 여기에는 회차 하나와 그 뒤의 판정만 있다. 실패와
회차마다의 원인·바꾼 내용·결과는 `test_fix_tries`에 남고, 같은 실패를 다시 만나면 모델에게
자료로 준다."""

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial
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
from app.worker.fix.test_fix_pure import TEST_FIX_POLICY, PastTry, TestFix, TestTry, TestWork
from app.worker.git import repo
from app.worker.model import mcp_pure
from app.worker.model.loop import HEAVY_AFTER_FAILURES, LoopPolicy, choose_tier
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
    max_diff_chars: int
    command: PipelineTool | None = None
    is_stale: Callable[[], bool] = lambda: False
    secrets: Sequence[str] = ()
    commands: Sequence[str] = ()  # 빌드와 테스트가 돌리는 명령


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


def start(
    job: PRJob, before: TestRun, *, base: str, worktree: Path, store: Store, secrets: Sequence[str]
) -> TestWork:
    """실패를 `test_fix_tries`에 남기고 고치기를 시작하는 상태를 만든다."""
    failed, output = _names(before), test_fix_pure.failure_output(before)
    work = TestWork(base, failed, failed, output, test_fix_pure.stage_of(before))
    _keep(store, job, work, 0, "", "", _FOUND, secrets)
    outside = repo.outside_symlinks(worktree)
    if outside:
        why = f"worktree 밖을 가리키는 심볼릭 링크: {', '.join(outside[:5])}"
        return replace(work, next="done", status="refused", detail=why)
    return work


def _clean(text: str, secrets: Sequence[str]) -> str:
    """비밀값이 보이는 글은 비운다."""
    return "" if find_secret_in_text(text, secrets) else text


def _keep(
    store: Store, job: PRJob, work: TestWork, attempt: int, cause: str, diff: str, result: str,
    secrets: Sequence[str],
) -> None:  # fmt: skip
    """실패나 회차 하나를 남긴다."""
    store.add_test_fix_try(TestFixTry(
        repo=job.repo, pr_number=job.pr_number, head_sha=job.head_sha, attempt=attempt,
        failed_json=json.dumps(list(work.failed), ensure_ascii=False),
        output=_clean(work.output, secrets), cause=_clean(cause, secrets),
        diff=_clean(diff, secrets), result=_clean(result, secrets),
    ))  # fmt: skip


def _again(
    job: PRJob, work: TestWork, why: str, *, store: Store, secrets: Sequence[str],
    max_attempts: int, run: TestRun | None = None,
) -> TestWork:  # fmt: skip
    """통과하지 못한 회차를 남기고 다시 고치러 보낸다. run은 이번에 실패한 빌드나 테스트다. 그
    단계의 횟수를 다 썼으면 끝낸다."""
    cause = _clean(test_fix_pure.cause_of(work.explanation), secrets)
    log.info("테스트 수정 %d회차 실패: %s (원인: %s)", work.attempt, why, cause)
    _keep(store, job, work, work.attempt, cause, work.patch, why, secrets)
    if run is not None:
        output, stage = test_fix_pure.failure_output(run), test_fix_pure.stage_of(run)
        work = replace(work, failed=_names(run), output=output, stage=stage)
    work = replace(
        work,
        tries=(*work.tries, TestTry(work.attempt, work.failed, cause, _clean(why, secrets))),
        feedback=(_clean(f"{why}\n찾은 원인: {cause}", secrets),),
    )
    if work.left(work.stage, max_attempts):
        return replace(work, next="fix")
    return replace(work, next="done", status="failed", detail=_clean(why, secrets))


def write(
    job: PRJob,
    work: TestWork,
    *,
    worktree: Path,
    ignored_before: frozenset[str],
    pr_diff: str,
    store: Store,
    budget: CallBudget,
    models: ModelSettings,
    max_attempts: int,
    tools: TestFixTools,
    generation: int,
) -> TestWork | None:
    """모델이 지금의 실패를 한 회차 고친다. 고쳤으면 다음은 빌드다. 새 커밋이 와서 멈추면 None."""
    policy = LoopPolicy(
        max_attempts=max_attempts, may_call=budget.may_call(PrScope()),
        heavy_after=None if models.heavy == models.light else HEAVY_AFTER_FAILURES,
    )  # fmt: skip
    tier = choose_tier([{"tier": t} for t in work.tiers], policy)
    if tier is None:
        return replace(work, next="done", status="budget", detail="호출 상한")
    model = models.heavy if tier == "heavy" else models.light
    seen = (*work.feedback, work.output) if work.tries else ()
    key = test_fix_pure.write_key(job.head_sha, work.patch, seen, model, generation)
    entry = store.cached_result(key)
    again = partial(_again, job, store=store, secrets=tools.secrets, max_attempts=max_attempts)
    attempt = work.attempt + 1
    if entry is not None:
        written = written_from_json(entry.result_json)
        budget.record_hit(PrScope(), stage="fix", tier=tier, model=model)
        work = replace(work, used=(*work.used, work.stage), tiers=(*work.tiers, tier))
        if written.patch:
            try:
                repo.apply_patch(worktree, written.patch)
            except repo.GitError as e:
                return again(work, f"저장한 수정을 적용하지 못함: {e}")
        text = written.text
    else:
        call = budget.begin(PrScope(), stage="fix", tier=tier, model=model, attempt=attempt)
        if isinstance(call, Denied):
            return replace(work, next="done", status="budget", detail=call.reason)
        result = tools.run_model(
            worktree,
            test_fix_pure.build_prompt(
                work.failed, work.output, pr_diff=pr_diff, max_chars=tools.max_diff_chars,
                past=_past(store, job.repo, work.failed), feedback=work.feedback,
                current=work.patch, done=done_fixes(store, job.repo), commands=tools.commands,
            ),
            system_prompt=test_fix_pure.SYSTEM_PROMPT, model=model,
            max_budget_usd=FIX_CALL_BUDGET_USD[tier], tools=_pipeline_tools(tools),
            timeout=FIX_TOOLS_TIMEOUT_S,
        )  # fmt: skip
        failure = None if result.ok else f"모델 호출 실패: {result.error}: {result.detail}"
        budget.finish(
            call, ok=result.ok, error=failure, model_id=result.model_id,
            input_tokens=result.input_tokens, output_tokens=result.output_tokens,
            permission_denials=len(result.permission_denials),
        )  # fmt: skip
        log.info("테스트 수정 %d회차: 명령 %d회, %.0f초", attempt, result.tool_usage.run_command,
                 result.tool_usage.seconds)  # fmt: skip
        if result.environment:
            raise AIEnvironmentError(result.environment)
        if tools.is_stale():
            return None
        text = result.text or ""
        work = replace(
            work, used=(*work.used, work.stage), tiers=(*work.tiers, tier),
            models=(*work.models, result.model_id or model),
        )  # fmt: skip
        if failure is None:
            store.save_result(
                key, stage="fix", model=result.model_id or model,
                prompt_version=test_fix_pure.PROMPT_VERSION,
                result_json=written_to_json(Written(result.applied, text)),
            )  # fmt: skip
    changed = scope.track_changes(worktree)
    checked = scope.check_scope(worktree, set(changed), ignored_before, policy=TEST_FIX_POLICY)
    patch = repo.head_diff(worktree)
    kind = find_secret(patch, tools.secrets) or find_secret_in_text(text, tools.secrets)
    if kind is not None:
        why = f"{SECRET_BLOCKED} ({kind})"
        _keep(store, job, work, attempt, "", "", why, tools.secrets)
        return replace(work, next="done", status="dropped", detail=why, patch="")
    work = replace(work, patch=patch, files=tuple(changed), explanation=text)
    if entry is None and failure is not None:
        return again(work, failure)
    if not changed:
        return again(work, "아무 파일도 바꾸지 않음")
    if not checked.ok:
        return again(work, f"바꿀 수 없는 것을 바꿈 (되돌린다): {checked.detail}")
    return replace(work, next="build")


def _pipeline_tools(tools: TestFixTools) -> dict[str, PipelineTool]:
    def not_here(args: object) -> str:
        return "이 단계에서는 쓰지 않는다. 네가 끝내면 프로그램이 빌드하고 테스트한다"

    out: dict[str, PipelineTool] = {
        mcp_pure.CHECK_RULES: not_here, mcp_pure.RUN_TESTS: not_here,
    }  # fmt: skip
    if tools.command is not None:
        out[mcp_pure.RUN_COMMAND] = tools.command
    return out


def _found(
    job: PRJob, work: TestWork, run: TestRun, *, store: Store, secrets: Sequence[str]
) -> TestWork:
    """충돌을 푼 코드가 처음 실패했다. 코드를 고쳐 나아질 실패면 고치러 보내고, 돌리지 못했으면
    확인하지 못한 것이라 끝낸다."""
    failed, output = _names(run), test_fix_pure.failure_output(run)
    if run.status not in test_fix_pure.FIXABLE:
        return replace(work, next="done", status="failed", detail=_clean(failed[0], secrets))
    note = "대상 브랜치와의 충돌을 푼 코드다. 충돌을 풀며 빠지거나 겹친 줄이 원인일 수 있다"
    work = replace(
        work, first=failed, failed=failed, output=output, next="fix",
        stage=test_fix_pure.stage_of(run), feedback=(note,),
    )  # fmt: skip
    _keep(store, job, work, 0, "", "", _FOUND, secrets)
    return work


def after_build(
    job: PRJob, work: TestWork, run: TestRun, *, store: Store, secrets: Sequence[str],
    max_attempts: int,
) -> TestWork:  # fmt: skip
    """고친 코드의 빌드가 끝난 뒤: 통과하면 테스트로, 실패하면 그 오류를 들고 수정으로."""
    if run.status == "no_tests":
        return replace(work, next="test")
    if not work.attempt:
        return _found(job, work, run, store=store, secrets=secrets)
    return _again(job, work, f"아직 실패함: {', '.join(_names(run))}", run=run, store=store,
                  secrets=secrets, max_attempts=max_attempts)  # fmt: skip


def after_test(
    job: PRJob, work: TestWork, before: TestRun, run: TestRun, *, store: Store,
    secrets: Sequence[str], max_attempts: int,
) -> TestWork:  # fmt: skip
    """고친 코드의 테스트가 끝난 뒤: 통과하면 끝내고, 실패하면 그 출력을 들고 수정으로."""
    if not work.attempt:
        if run.status not in ("passed", "no_tests"):
            return _found(job, work, run, store=store, secrets=secrets)
        return replace(work, next="done", status="ready", tests=run.passed_count)
    if run.status not in ("passed", "no_tests"):
        return _again(job, work, f"아직 실패함: {', '.join(_names(run))}", run=run, store=store,
                      secrets=secrets, max_attempts=max_attempts)  # fmt: skip
    if test_fix_pure.tests_lost(before, run):
        why = "테스트를 없애거나 건너뛰게 함. 되살리고 원인을 고친다"
        return _again(job, work, why, store=store, secrets=secrets, max_attempts=max_attempts)
    cause = _clean(test_fix_pure.cause_of(work.explanation), secrets)
    _keep(store, job, work, work.attempt, cause, work.patch, "", secrets)
    return replace(
        work, next="done", status="ready", tests=run.passed_count, failed=(),
        tries=(*work.tries, TestTry(work.attempt, (), cause, "")),
    )  # fmt: skip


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
