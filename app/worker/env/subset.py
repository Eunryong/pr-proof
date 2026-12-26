"""바뀐 파일에 닿는 테스트만 돌리고, 읽는 파일이 모두 같은 묶음은 지난 통과를 다시 쓴다.
빌드는 묶음마다 항상 돌린다 (docs/DESIGN.md 4.14)."""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from app.shared.db_pure import TestedUnit
from app.worker.core import repo_map_pure
from app.worker.env import subset_pure
from app.worker.env.recipe_pure import EnvRecipe, Unit
from app.worker.env.subset_pure import UnitMap
from app.worker.git import repo
from app.worker.model.model_backend import AskModel
from app.worker.sandbox.safe_read import read_regular_file
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import CALL_BUDGET_USD, Denied, EnvScope
from app.worker.store.state import Store
from app.worker.testing.test_run_pure import StepRun, TestReport, TestRun, TestScope

MAX_TEXT_BYTES: Final = 1024 * 1024  # 이보다 큰 파일은 글로 읽지 않는다

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Chooser:
    """돌릴 테스트를 고르는 데 드는 것. worktree의 HEAD는 돌릴 코드이고, since는 PR의 변경을 셀
    기준 커밋이다."""

    store: Store
    budget: CallBudget
    ask: AskModel
    model: str
    since: str


def unit_maps(recipe: EnvRecipe, files: tuple[str, ...], c: Chooser) -> tuple[UnitMap, ...]:
    """묶음마다 테스트를 고르는 방법. 처방마다 한 번 묻고 저장한다. 답이 없으면 고르지 않는다."""
    key = subset_pure.key(recipe, c.model)
    entry = c.store.cached_result(key)
    if entry is not None:
        return subset_pure.parse(json.loads(entry.result_json), recipe)
    none = subset_pure.parse({}, recipe)
    call = c.budget.begin(EnvScope(c.budget.repo), stage="env", tier="light", model=c.model)
    if isinstance(call, Denied):
        return none
    answer = c.ask(
        subset_pure.build_prompt(recipe, subset_pure.folders(files)),
        system_prompt=subset_pure.SYSTEM_PROMPT, schema=subset_pure.SCHEMA, model=c.model,
        max_budget_usd=CALL_BUDGET_USD["light"],
    )  # fmt: skip
    failure = None if answer.ok else f"{answer.error}: {answer.detail}"
    maps = none
    if failure is None:
        try:
            maps = subset_pure.parse(answer.data or {}, recipe)
        except (KeyError, TypeError, AttributeError) as e:
            failure = f"답의 형식이 틀림: {type(e).__name__}"
    c.budget.finish(
        call, ok=failure is None, error=failure, model_id=answer.model_id,
        input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
        permission_denials=answer.permission_denials,
    )  # fmt: skip
    if failure is not None:
        log.warning("테스트를 고르는 방법을 정하지 못해 전부 돌림: %s", failure)
        return none
    c.store.save_result(
        key, stage="env", model=answer.model_id or c.model,
        prompt_version=subset_pure.PROMPT_VERSION,
        result_json=json.dumps(answer.data, ensure_ascii=False),
    )  # fmt: skip
    return maps


def read_links(worktree: Path, files: tuple[str, ...], gone: tuple[str, ...]):
    """worktree의 파일이 서로 어떻게 이어지는지. gone은 PR이 지운 파일이고, 아직 그것을 가리키는
    파일을 찾는 데 쓴다."""
    texts = {}
    for path in files:
        target = repo.worktree_file(worktree, path)
        data = read_regular_file(target, max_bytes=MAX_TEXT_BYTES) if target is not None else None
        if data is not None and b"\0" not in data:
            texts[path] = data.decode("utf-8", errors="replace")
    return repo_map_pure.links((*files, *gone), texts)


def run_chosen(
    recipe: EnvRecipe,
    plan_id: int,
    worktree: Path,
    c: Chooser,
    run_units: Callable[[tuple[Unit, ...]], list[TestRun]],
) -> list[TestRun]:
    """묶음마다 고른 것을 돌린 결과. 테스트를 돌리지 않는 묶음도 빌드는 돌린다. 고른
    실행이 결과를 내지 못하면 그 묶음을 전부 돌린다."""
    blobs = repo.tree_blobs(worktree, "HEAD")
    files = tuple(blobs)
    changed = repo.changed_paths(worktree, c.since, "HEAD")
    edges = read_links(worktree, files, tuple(p for p in changed if p not in blobs))
    maps = unit_maps(recipe, files, c)
    picks = subset_pure.pick(recipe, maps, edges, files, changed)
    out: list[TestRun] = []
    for picked, m in zip(picks, maps, strict=True):
        name = picked.unit.name
        if picked.skip:
            log.info("테스트 고르기 %s: 바뀐 것이 닿지 않아 빌드만 돌림", name)
            built = _build(picked.unit, run_units)
            out.append(replace(built, scope=TestScope(0, picked.total)))
            if built.cancelled:
                break
            continue
        unit = picked.narrowed(m.command)
        count = picked.total if picked.files is None else len(picked.files)
        scope = TestScope(count, picked.total)
        reads = {p for f in picked.files or () for p in repo_map_pure.reach(edges, f)}
        reads |= {p for p in files if subset_pure.inside(p, m.paths)}
        key = subset_pure.content_key(plan_id, unit, reads, blobs)
        if (known := c.store.tested_unit(key)) is not None:
            log.info("테스트 고르기 %s: 읽는 파일이 모두 같아 지난 통과를 쓰고 빌드만 돌림", name)
            built = _build(picked.unit, run_units)
            passed = _known(known, name, replace(scope, reused=True))
            ok = built.status == "no_tests"
            out.append(replace(passed, build=built.build) if ok else replace(built, scope=scope))
            if built.cancelled:
                break
            continue
        log.info("테스트 고르기 %s: 테스트 파일 %d개 중 %d개", name, picked.total, count)
        run = run_units((unit,))[0]
        if picked.files and run.status in ("unrunnable", "no_tests"):
            log.warning(
                "고른 테스트가 결과를 내지 못해 %s을 전부 돌림: %s", name, run.output[-300:]
            )
            run, scope = run_units((picked.unit,))[0], TestScope(picked.total, picked.total)
        elif run.status in ("passed", "no_tests"):
            _keep(c, key, run)
        out.append(replace(run, unit=name, scope=scope))
        if run.cancelled:
            break
    return out


def _build(unit: Unit, run_units: Callable[[tuple[Unit, ...]], list[TestRun]]) -> TestRun:
    """묶음의 빌드 단계만 돌린 결과. 빌드 단계가 없는 묶음은 컨테이너를 띄우지 않는다."""
    if not unit.build:
        return TestRun(verdict="no_tests", unit=unit.name)
    return replace(run_units((replace(unit, test=None),))[0], unit=unit.name)


def _keep(c: Chooser, key: str, run: TestRun) -> None:
    r = run.report or TestReport()
    c.store.save_tested_unit(TestedUnit(
        key=key, repo=c.budget.repo, pr_number=c.budget.pr_number, head_sha=c.budget.head_sha,
        verdict=run.status, passed=r.passed, skipped=r.skipped, total=r.total,
    ))  # fmt: skip


def _known(row: TestedUnit, name: str, scope: TestScope) -> TestRun:
    if row.verdict == "no_tests":
        return TestRun(verdict="no_tests", unit=name, scope=scope)
    report = TestReport(passed=row.passed, skipped=row.skipped, total=row.total)
    return TestRun(
        test=StepRun("지난 결과", 0), verdict="passed", report=report, unit=name, scope=scope
    )
