"""PR의 빌드·테스트가 설치되지 않은 패키지 탓에 실패했는지 모델에게 묻는다 (docs/DESIGN.md
4.13)."""

import json
import logging
from pathlib import Path

from app.worker.env import missing_pure
from app.worker.env.recipe_pure import Recipe, recipe_json
from app.worker.model.model_backend import ReadCode
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import CALL_BUDGET_USD, Denied, EnvScope
from app.worker.store.state import Store

log = logging.getLogger(__name__)


def not_installed(
    recipe: Recipe, failure: str, worktree: Path, *, head_sha: str, store: Store,
    budget: CallBudget, model: str, read_code: ReadCode,
) -> str:  # fmt: skip
    """설치되지 않은 것의 설명. 환경 탓이 아니거나 답을 받지 못했으면 빈 글이다(코드를 고치러
    간다)."""
    shown = recipe_json(recipe)
    key = missing_pure.key(shown, failure, head_sha, model)
    entry = store.cached_result(key)
    if entry is not None:
        return missing_pure.parse(json.loads(entry.result_json))
    call = budget.begin(EnvScope(budget.repo), stage="env", tier="light", model=model)
    if isinstance(call, Denied):
        return ""
    with read_code(worktree) as ask:
        answer = ask(
            missing_pure.build_prompt(shown, failure), system_prompt=missing_pure.SYSTEM_PROMPT,
            schema=missing_pure.SCHEMA, model=model, max_budget_usd=CALL_BUDGET_USD["light"],
        )  # fmt: skip
    error, found = None if answer.ok else f"{answer.error}: {answer.detail}", ""
    if error is None:
        try:
            found = missing_pure.parse(answer.data or {})
        except ValueError as e:
            error = f"답의 형식이 틀림: {e}"
    budget.finish(
        call, ok=error is None, error=error, model_id=answer.model_id,
        input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
        permission_denials=answer.permission_denials,
    )  # fmt: skip
    if error is not None:
        log.warning("실패가 환경 탓인지 정하지 못해 코드를 고치러 감: %s", error)
        return ""
    store.save_result(
        key, stage="env", model=answer.model_id or model,
        prompt_version=missing_pure.PROMPT_VERSION,
        result_json=json.dumps(answer.data, ensure_ascii=False),
    )  # fmt: skip
    log.info("실패가 환경 탓인지: %s", found or "아님")
    return found
