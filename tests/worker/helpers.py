"""워커 흐름 테스트의 공용 값과 도우미 (test_main, test_command)."""

import json
from pathlib import Path
from typing import Any, Final

from app.shared.db_pure import EnvPlanEntry
from app.worker import graph
from app.worker.config.base_config import BaseConfig
from app.worker.config.repo_config_pure import FixSettings, PrDescriptionSettings, RepoConfig
from app.worker.core.tools_pure import RuffSetup
from app.worker.env.plan import EnvReady
from app.worker.env.plan_pure import BaseRun, base_run_to_json
from app.worker.env.recipe_pure import Builtin, recipe_json
from app.worker.lang import python
from app.worker.store.state import Store
from app.worker.testing.test_run_pure import StepRun, TestReport, TestRun

from .git.test_github import FakeGh

HEAD: Final = "a" * 40
# 흐름 테스트의 서버 id와 판 (결과 코멘트의 표시에 실린다)
ME: Final = "0e0e0e0e"
ME_VERSION: Final = "0.1.3"


def pytest_run(
    exit_code: int | None,
    report: TestReport | None = None,
    *,
    flaky: tuple[str, ...] = (),
    **step: Any,
) -> TestRun:
    """pytest 한 번의 결과를 Python 프로필이 만드는 모양으로. step은 StepRun의 나머지 값이다."""
    return python.pytest_result(StepRun(python.PYTEST_STEP, exit_code, **step), report, flaky=flaky)


PASSED: Final = pytest_run(0, TestReport(passed=9, total=9))
# 흐름 테스트는 승인 대기(/fix)를 단계별로 보려고 require_approval: true로 둔다.
# 기본값(자동 수정)의 흐름은 test_fix_flow·test_auto_flow가 본다. PR 설명 확인(4.5 끝)은 꺼서 가짜
# 모델의 차례에 끼어들지 않게 한다 (그 확인은 test_pr_description*이 본다)
APPROVAL_REPO: Final = RepoConfig(
    fix=FixSettings(require_approval=True), pr_description=PrDescriptionSettings(enabled=False)
)
# ruff 설정이 없는 base. 도구 설정의 규칙이 없다
BASE: Final = BaseConfig(repo=APPROVAL_REPO, memory_gb=2, max_memory_gb=4, ruff=RuffSetup("0.17.5"))


def builtin_planned(worktree: Path, base_sha: str, *, store: Store, **_: object) -> EnvReady:
    """환경 준비가 저장해 둔 "Python 실행 방법" 답을 쓴 것과 같은 결과."""
    base_run = BaseRun("passed", (), None)
    plan_id = store.save_env_plan(EnvPlanEntry(
        repo="o/r", model="m", prompt_version="p", recipe_json=json.dumps(recipe_json(Builtin())),
        reads_json="{}", base_run_json=base_run_to_json(base_run),
    ))  # fmt: skip
    return EnvReady(plan_id, Builtin(), base_run, {}, cached=True)


def use_runner(env, fn) -> None:
    env["monkeypatch"].setattr(graph, "run_pr_tests", fn)


def bodies(gh: FakeGh) -> list[str]:
    return [body for args, stdin in gh.calls if stdin and (body := json.loads(stdin).get("body"))]
