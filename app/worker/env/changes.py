"""환경 처방을 PR이 바꾼 것에 맞춘다 (DESIGN 4.5 "PR에 맞추기").

모델이 PR의 코드에 있는 빌드와 테스트를 찾아 지금 처방이 모두 돌리는지 본다. 빠진 것이 있으면
처방을 고쳐 PR의 코드에서 돌려 확인한다(`plan.plan_environment`의 pr). PR의 코드는 읽기 도구와
네트워크가 없는 실행 단계에만 들어간다. 부르는 쪽이 믿는 작성자의 PR에만 부른다(위협 T40).
"""

import json
import logging
from collections.abc import Callable
from pathlib import Path

from app.worker.env import changes_pure, history
from app.worker.env.plan import EnvPlan, EnvReady, PrTarget, saved_for_pr
from app.worker.env.plan_pure import pr_change_note
from app.worker.env.use import stored
from app.worker.env.use_pure import EnvPlanned, EnvRef, EnvSkipped, not_fitted_reason
from app.worker.git import repo
from app.worker.model.model_backend import ReadCode
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import CALL_BUDGET_USD, Denied, PrScope
from app.worker.store.state import Store

log = logging.getLogger(__name__)


class _NotAnswered(Exception):
    """모델의 답을 받지 못했다."""


def fit_to_pr(
    worktree: Path, current: EnvRef, *, number: int, base_sha: str, head_sha: str, store: Store,
    budget: CallBudget, model: str, read_code: ReadCode, replan: Callable[[PrTarget], EnvPlan],
) -> EnvRef:  # fmt: skip
    """PR의 코드를 돌릴 환경. 맞추지 못했으면 지금의 환경에 그 이유를 적어 돌려준다."""
    start = repo.merge_base(worktree, base_sha, head_sha)
    changed = repo.name_status(worktree, start, head_sha)
    if not changed:
        return current
    fitted = saved_for_pr(worktree, head_sha, store=store, repo_name=budget.repo, model=model)
    if fitted is not None:
        current = EnvPlanned(fitted.plan_id)
    plan_id = current.plan_id if isinstance(current, EnvPlanned) else None
    try:
        needed, reason = _ask(worktree, plan_id, number, (start, head_sha), changed, store=store,
                              budget=budget, model=model, read_code=read_code)  # fmt: skip
    except _NotAnswered as e:
        return _not_fitted(current, str(e))
    if not needed:
        return current
    target = PrTarget(number, head_sha, plan_id, pr_change_note(plan_id, reason))
    plan = replan(target)
    if not isinstance(plan, EnvReady):
        return _not_fitted(current, f"{reason} ({plan.reason})")
    # 방금 이 PR에 맞춘 처방이다. 다음 커밋이 같은 파일만 고치면 다시 묻지 않는다
    _save(store, _key(store, worktree, plan.plan_id, head_sha, changed, model), model,
          {"change_needed": False, "reason": reason})  # fmt: skip
    return EnvPlanned(plan.plan_id)


def _not_fitted(current: EnvRef, why: str) -> EnvRef:
    log.warning("환경을 PR에 맞추지 못함: %s", why)
    reason = not_fitted_reason(why)
    if isinstance(current, EnvPlanned):
        return EnvPlanned(current.plan_id, gap=reason)
    return EnvSkipped(reason)


def _shown(store: Store, plan_id: int | None) -> dict[str, object] | None:
    entry = store.env_plan(plan_id) if plan_id is not None else None
    return json.loads(entry.recipe_json) if entry is not None else None


def _key(
    store: Store, worktree: Path, plan_id: int | None, head_sha: str,
    changed: tuple[tuple[str, str], ...], model: str,
) -> str:  # fmt: skip
    entry = store.env_plan(plan_id) if plan_id is not None else None
    kept = json.loads(entry.reads_json) if entry is not None else {}
    paths = [path for path, sha in kept.items() if sha not in ("*", "")]
    reads = {p: e.sha for p, e in repo.list_base_entries(worktree, head_sha, paths).items()}
    return changes_pure.key(_shown(store, plan_id), changed, reads, model)


def _save(store: Store, key: str, model: str, data: dict[str, object]) -> None:
    store.save_result(
        key, stage="env", model=model, prompt_version=changes_pure.PROMPT_VERSION,
        result_json=json.dumps(data, ensure_ascii=False),
    )  # fmt: skip


def _ask(
    worktree: Path, plan_id: int | None, number: int, span: tuple[str, str],
    changed: tuple[tuple[str, str], ...], *, store: Store, budget: CallBudget, model: str,
    read_code: ReadCode,
) -> tuple[bool, str]:  # fmt: skip
    """(환경을 바꿔야 하는지, 이유)."""
    if plan_id is not None and stored(store, plan_id) is None:
        raise _NotAnswered(f"저장한 환경 처방 #{plan_id}을 읽지 못함")
    key = _key(store, worktree, plan_id, span[1], changed, model)
    if (entry := store.cached_result(key)) is not None:
        budget.record_hit(PrScope(), stage="env", tier="light", model=model)
        kept = json.loads(entry.result_json)
        return kept["change_needed"], kept["reason"]
    call = budget.begin(PrScope(), stage="env", tier="light", model=model)
    if isinstance(call, Denied):
        raise _NotAnswered(call.reason)
    with repo.side_worktree(worktree, span[1]) as side:
        events = history.lay_out(side, store, budget.repo, changes=span)
        with read_code(side) as ask:
            answer = ask(
                changes_pure.build_prompt(_shown(store, plan_id), changed, events),
                system_prompt=changes_pure.SYSTEM_PROMPT, schema=changes_pure.SCHEMA, model=model,
                max_budget_usd=CALL_BUDGET_USD["light"],
            )  # fmt: skip
    error, found = None if answer.ok else f"{answer.error}: {answer.detail}", (False, "")
    if error is None:
        try:
            found = changes_pure.parse(answer.data or {})
        except ValueError as e:
            error = f"답의 형식이 틀림: {e}"
    budget.finish(
        call, ok=error is None, error=error, model_id=answer.model_id,
        input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
        permission_denials=answer.permission_denials,
    )  # fmt: skip
    if error is not None:
        raise _NotAnswered(f"모델 호출이 실패함: {error}")
    _save(store, key, answer.model_id or model, {"change_needed": found[0], "reason": found[1]})
    said = "환경을 바꿔야 함" if found[0] else "지금 환경을 그대로 씀"
    log.info("PR #%d: %s: %s", number, said, found[1])
    history.add(store, budget.repo, pr_number=number, commit_sha=span[1],
                summary=f"PR의 변경을 보고 {said}: {found[1]}")  # fmt: skip
    return found
