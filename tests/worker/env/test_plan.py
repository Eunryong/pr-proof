"""app/worker/env/plan.py: 저장한 처방을 다시 쓰는 길과 호출 상한. 모델과 Docker를 쓰지 않는다.

처방을 새로 정하는 길은 실제 모델이 필요하다(`test_plan_real_model.py`). 여기서는 저장된 처방과 실제
git 저장소로, 모델에 닿기 전에 끝나는 경우만 본다. read_code는 불리면 테스트를 실패시킨다. 굽고
돌리기는 정해 둔 결과를 돌려주는 함수로 넘긴다(docker로 굽는 길은 `test_env_docker.py`).
"""

import json
import subprocess
from pathlib import Path

import pytest

from app.shared.db_pure import EnvPlanEntry
from app.worker.config.repo_config_pure import CallSettings
from app.worker.env.install import Limits
from app.worker.env.install_pure import BakeFailed
from app.worker.env.plan import EnvReady, EnvUnplanned, plan_environment
from app.worker.env.plan_pure import PROMPT_VERSION, BaseRun, base_run_to_json
from app.worker.env.recipe_pure import Builtin, recipe_json
from app.worker.git import repo
from app.worker.store.budget import CallBudget
from app.worker.store.state import Store
from app.worker.testing.test_run_pure import StepRun, TestRun

from ...redis_stand_ins import MemoryKeys

RECIPE = {
    "system": {"image": "debian:bookworm-slim", "commands": ["apt-get install -y make"]},
    "build": [{"name": "build", "command": "make"}],
}
LIMITS = Limits(memory_gb=1, cpus=1, install_timeout_s=60, step_timeout_s=60)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def _commit(clone: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (clone / name).parent.mkdir(parents=True, exist_ok=True)
        (clone / name).write_text(text)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "c")
    return _git(clone, "rev-parse", "HEAD")


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _commit(path, {"Makefile": "all:\n\ttrue\n", "README.md": "make\n"})
    repo.record_git_dir(path)
    return path


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "pipeline.db", MemoryKeys())


def _never(worktree: Path):  # noqa: ANN202
    raise AssertionError("저장한 처방을 쓰거나 상한에 걸린 경우에는 모델 폴더를 열지 않는다")


def _no_builtin(side: Path) -> TestRun:
    raise AssertionError("처방으로 도는 저장소에서는 Python 실행 방법을 부르지 않는다")


PASSED = TestRun(build=(StepRun("build", 0),), verdict="passed")
BUILD_FAILED = TestRun(build=(StepRun("build", 2, output="error: x"),))
NOT_FOUND = TestRun(build=(StepRun("build", 127, output="make: not found"),))
BAKE_FAILED = BakeFailed("system", "system.commands[0]", 100, False, "E: no make")


class _Runs:
    """굽고 돌리기 대역. 부를 때마다 받은 처방을 적고 정해 둔 결과를 돌려준다."""

    def __init__(self, result: BakeFailed | TestRun) -> None:
        self.result = result
        self.recipes: list[object] = []

    def __call__(self, recipe: object, side: Path) -> BakeFailed | TestRun:
        assert side.is_dir()
        self.recipes.append(recipe)
        return self.result


def _plan(  # noqa: ANN202
    clone: Path, store: Store, base: str, *, model: str = "sonnet", cap: int = 0,
    runs: _Runs | None = None,
):  # fmt: skip
    budget = CallBudget(store, "o/r", 0, base, CallSettings(ruleset_base=cap))
    return plan_environment(clone, base, store=store, budget=budget, model=model,
                            read_code=_never, limits=LIMITS, builtin=_no_builtin,
                            bake_and_run=runs or _Runs(BAKE_FAILED))  # fmt: skip


def _save(store: Store, clone: Path, base: str, **fields: object) -> int:
    reads = {"Makefile": _git(clone, "rev-parse", f"{base}:Makefile")}
    entry = {"repo": "o/r", "model": "sonnet", "prompt_version": PROMPT_VERSION,
             "recipe_json": json.dumps(RECIPE), "reads_json": json.dumps(reads),
             "base_run_json": base_run_to_json(BaseRun("passed", (), None)), **fields}  # fmt: skip
    return store.save_env_plan(EnvPlanEntry(**entry))


def test_stored_plan_is_reused_while_its_reads_are_unchanged(clone: Path, store: Store) -> None:
    base = _git(clone, "rev-parse", "HEAD")
    plan_id = _save(store, clone, base)
    later = _commit(clone, {"README.md": "다른 설명\n"})  # 처방이 기대지 않은 파일만 바뀜
    got = _plan(clone, store, later)
    assert isinstance(got, EnvReady) and got.cached and got.plan_id == plan_id
    assert [s.name for s in got.recipe.units[0].build] == ["build"]
    calls = store.model_calls("o/r", 0)
    assert [(c.stage, c.cache_hit, c.counted, c.ruleset_key) for c in calls] == [
        ("env", True, 0, "env:o/r")
    ]


def test_newest_fresh_plan_wins(clone: Path, store: Store) -> None:
    base = _git(clone, "rev-parse", "HEAD")
    _save(store, clone, base)
    newer = _save(store, clone, base)
    got = _plan(clone, store, base)
    assert isinstance(got, EnvReady) and got.plan_id == newer


def _changed_base(clone: Path, change: str) -> str:
    if change == "read_changed":
        return _commit(clone, {"Makefile": "all:\n\tfalse\n"})
    if change == "read_removed":
        _git(clone, "rm", "-q", "Makefile")
        _git(clone, "commit", "-q", "-m", "rm")
    return _git(clone, "rev-parse", "HEAD")


DEPS_RECIPE = {
    **RECIPE,
    "deps": {"inputs": ["package.json"], "commands": ["npm ci"]},
}


def test_latest_plan_that_passes_after_only_install_inputs_changed_is_saved_without_the_model(
    clone: Path, store: Store
) -> None:
    """바뀐 것이 설치 입력(deps.inputs)뿐이고 옛 처방이 새 base에서 통과하면, 모델을 부르지 않고
    새 base의 해시로 저장한다. 명령은 그대로이고 설치할 목록만 바뀐 것이라 판단할 것이 없다."""
    base = _commit(clone, {"package.json": "{}\n"})
    reads = {p: _git(clone, "rev-parse", f"{base}:{p}") for p in ("Makefile", "package.json")}
    old_id = _save(store, clone, base, recipe_json=json.dumps(DEPS_RECIPE),
                   reads_json=json.dumps(reads))  # fmt: skip
    later = _commit(clone, {"package.json": '{"dependencies": {"a": "1"}}\n'})
    runs = _Runs(PASSED)
    got = _plan(clone, store, later, cap=0, runs=runs)
    assert isinstance(got, EnvReady) and got.cached and got.plan_id != old_id
    assert len(runs.recipes) == 1 and f"#{old_id}" in got.rounds[0].summary
    assert got.reads["package.json"] == _git(clone, "rev-parse", f"{later}:package.json")
    again = _plan(clone, store, later, cap=0, runs=_Runs(BAKE_FAILED))
    assert isinstance(again, EnvReady) and again.plan_id == got.plan_id  # 이제 그대로 다시 쓴다
    assert [c.cache_hit for c in store.model_calls("o/r", 0)] == [True, True]


@pytest.mark.parametrize("change", ["read_changed", "other_model", "old_prompt"])
def test_latest_plan_that_passes_goes_back_to_the_model_when_more_than_inputs_changed(
    clone: Path, store: Store, change: str
) -> None:
    """설치 입력이 아닌 기댄 파일, 모델, 지시문 판이 바뀌었으면 옛 처방이 통과해도 모델이 다시 본다.
    상한이 0이라 모델을 부르지 못하면 통과한 옛 처방을 이번에만 쓰고 저장하지 않는다. 그래서 다음
    base에서도 다시 보러 간다."""
    base = _git(clone, "rev-parse", "HEAD")
    fields = {"other_model": {"model": "opus"}, "old_prompt": {"prompt_version": "old"}}
    old_id = _save(store, clone, base, **fields.get(change, {}))
    base = _changed_base(clone, change)
    runs = _Runs(PASSED)
    got = _plan(clone, store, base, cap=0, runs=runs)
    assert isinstance(got, EnvReady) and got.cached and got.plan_id == old_id
    assert len(runs.recipes) == 1
    assert "모델이 다시 봄" in got.rounds[0].summary and "keep" in got.rounds[0].feedback
    assert "이번에만 그대로 씀" in got.rounds[-1].summary
    again = _plan(clone, store, base, cap=0, runs=_Runs(PASSED))
    assert isinstance(again, EnvReady) and again.plan_id == old_id
    assert "모델이 다시 봄" in again.rounds[0].summary  # 저장하지 않았으니 다시 보러 간다
    assert store.model_calls("o/r", 0) == []


@pytest.mark.parametrize(
    ("result", "said"),
    [
        (BUILD_FAILED, "base 실행 build_failed (build)"),
        (NOT_FOUND, "base 실행 build_failed (build)"),
        (BAKE_FAILED, "층 system을 굽지 못함"),
    ],
)
def test_latest_plan_that_fails_goes_to_the_model_with_its_result(
    clone: Path, store: Store, result: BakeFailed | TestRun, said: str
) -> None:
    """옛 처방이 새 base에서 틀리면 새로 정하러 간다. 상한이 0이라 모델 폴더를 열기 전에 멈추고,
    옛 처방을 돌린 결과가 회차 기록에 남는다."""
    base = _git(clone, "rev-parse", "HEAD")
    _save(store, clone, base)
    base = _changed_base(clone, "read_changed")
    got = _plan(clone, store, base, cap=0, runs=_Runs(result))
    assert isinstance(got, EnvUnplanned) and got.kind == "cap"
    assert len(got.rounds) == 1 and said in got.rounds[0].summary
    assert "글자 그대로" in got.rounds[0].feedback
    assert store.model_calls("o/r", 0) == []


def test_removed_read_is_dropped_from_the_saved_hashes(clone: Path, store: Store) -> None:
    base = _git(clone, "rev-parse", "HEAD")
    _save(store, clone, base)
    base = _changed_base(clone, "read_removed")
    got = _plan(clone, store, base, runs=_Runs(PASSED))
    assert isinstance(got, EnvReady) and got.reads == {}


def test_broken_row_is_skipped_and_nothing_is_baked(clone: Path, store: Store) -> None:
    base = _git(clone, "rev-parse", "HEAD")
    _save(store, clone, base, reads_json="[")
    runs = _Runs(PASSED)
    got = _plan(clone, store, base, cap=0, runs=runs)
    assert isinstance(got, EnvUnplanned) and got.kind == "cap"
    assert runs.recipes == []


def test_builtin_choice_is_checked_on_the_new_base_without_baking(
    clone: Path, store: Store
) -> None:
    """모델이 고른 Python 실행 방법도 기댄 파일이 바뀌면 새 base에서 굽지 않고 돌려 본다."""
    base = _git(clone, "rev-parse", "HEAD")
    _save(store, clone, base, recipe_json=json.dumps(recipe_json(Builtin())))
    later = _commit(clone, {"Makefile": "all:\n\tfalse\n"})
    ran: list[bool] = []

    def builtin(side: Path) -> TestRun:
        ran.append((side / "Makefile").read_text().endswith("false\n"))
        return TestRun(test=StepRun("pytest", 5), verdict="no_tests")

    budget = CallBudget(store, "o/r", 0, later, CallSettings(ruleset_base=0))
    got = plan_environment(clone, later, store=store, budget=budget, model="sonnet",
                           read_code=_never, limits=LIMITS, builtin=builtin)  # fmt: skip
    assert isinstance(got, EnvReady) and got.recipe == Builtin() and ran == [True]
