import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.shared.job_pure import PRJob
from app.worker import graph
from app.worker.env.install import Limits
from app.worker.env.use import PlannedRun
from app.worker.env.use_pure import EnvPlanned, EnvSkipped
from app.worker.git import repo
from app.worker.graph import run_pr_tests
from app.worker.sandbox import docker_cli
from app.worker.sandbox.docker_cli import SandboxError
from app.worker.testing.test_run_pure import EnvUse, StepRun, TestRun
from tests.sandbox_names import TEST_NAMES


@pytest.mark.docker
def test_runs_eval_repo_tests(worktree: Path, venv_cache: Path) -> None:
    run = run_pr_tests(worktree, venv_cache=venv_cache, names=TEST_NAMES)
    assert run.status == "passed"
    assert run.report.total == 9
    assert run.coverage_xml is not None


def test_environment_error_propagates(tmp_path: Path, monkeypatch) -> None:
    def no_docker(*args, **kwargs):
        raise SandboxError("docker 없음")

    monkeypatch.setattr(docker_cli, "ensure_image", no_docker)
    (tmp_path / "a.py").write_text("")
    with pytest.raises(SandboxError):
        run_pr_tests(tmp_path, venv_cache=tmp_path / "cache")


def test_a_repo_without_an_environment_is_not_run(tmp_path: Path, monkeypatch) -> None:
    """환경이 없다고 정했으면 어떤 파일이 있든 그 까닭으로 `no_env`이고 아무것도 준비하지 않는다."""
    monkeypatch.setattr(
        docker_cli, "ensure_image", lambda *a, **k: pytest.fail("docker를 부르면 안 된다")
    )
    (tmp_path / "a.py").write_text("")
    skipped = run_pr_tests(tmp_path, env=EnvSkipped("모델이 돌릴 것이 없다고 답함"))
    assert (skipped.status, skipped.unplanned) == ("no_env", "모델이 돌릴 것이 없다고 답함")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def _job(sha: str) -> PRJob:
    return PRJob(kind="update", source="webhook", repo="o/r", pr_number=1, head_sha=sha,
                 base_sha=sha)  # fmt: skip


@pytest.fixture
def fixed(tmp_path: Path) -> tuple[SimpleNamespace, PRJob]:
    """커밋한 파일 하나를 고치고 새 테스트 파일을 더한 worktree와 그 작업."""
    path = tmp_path / "wt"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    repo.record_git_dir(path)
    (path / "a.go").write_text("old\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "head")
    head = _git(path, "rev-parse", "HEAD")
    (path / "a.go").write_text("new\n")
    (path / "pipeline_a_test.go").write_text("test\n")
    repo.track_new(path, ["pipeline_a_test.go"])
    job = _job(head)
    return SimpleNamespace(worktree=path, merged_on=None), job


def _planned_runs(monkeypatch, seen: list[dict[str, str]]) -> None:
    """처방으로 돌리는 자리에서 그 폴더의 파일을 적고, 빌드 산출물을 남긴다."""
    planned = PlannedRun(1, None, "b", "h", False, Limits(1, 1, 60, 60))
    monkeypatch.setattr(graph, "_prepared", lambda *a: planned)

    def run(ctx, job, worktree: Path, options) -> TestRun:
        assert options["env"].plan_id == planned.plan_id
        seen.append({p.name: p.read_text() for p in worktree.iterdir() if p.is_file()
                     and p.name != ".git"})  # fmt: skip
        (worktree / "built.o").write_text("x")
        return TestRun(test=StepRun("t", 0), verdict="passed", env=EnvUse(1))

    monkeypatch.setattr(graph, "_run_tests", run)


def test_a_recipe_runs_the_fix_in_a_copy_so_build_output_is_not_part_of_it(
    fixed, monkeypatch
) -> None:
    ctx, job = fixed
    seen: list[dict[str, str]] = []
    _planned_runs(monkeypatch, seen)
    ctx.github = SimpleNamespace(pr_refs=lambda *a: SimpleNamespace(base_ref=""))
    monkeypatch.setattr(graph, "_chooser", lambda *a: None)
    suite = graph.pr_suite(ctx, job, None, ["a.go"], EnvPlanned(1))
    assert seen == [{"a.go": "new\n", "pipeline_a_test.go": "test\n"}]
    assert suite.run.ok and not suite.lines and not suite.outcomes
    assert not (ctx.worktree / "built.o").exists()


def test_generated_tests_run_on_the_code_before_the_fix(fixed, monkeypatch) -> None:
    ctx, job = fixed
    seen: list[dict[str, str]] = []
    _planned_runs(monkeypatch, seen)
    graph.pr_suite(ctx, job, {"pkg/pipeline_b_test.go": b"b\n"}, ["a.go"], EnvPlanned(1))
    assert seen == [{"a.go": "old\n"}]  # 새 파일은 pkg/ 아래에 있다


@pytest.mark.parametrize("env", [None, EnvSkipped("상한")])
def test_without_an_environment_the_model_gets_no_command(env) -> None:
    ctx = SimpleNamespace(worktree=Path("unused"))
    with graph.shell_for(ctx, _job("a" * 40), env) as command:
        assert command is None


def test_the_environment_is_prepared_before_the_model_judges(tmp_path: Path) -> None:
    edges = {(e.source, e.target) for e in graph.build_graph(SimpleNamespace()).get_graph().edges}
    assert (graph.DETECT, graph.PLAN_ENV) in edges and (graph.PLAN_ENV, graph.JUDGE) in edges
    assert (graph.LOAD_RULES, graph.PLAN_ENV) in edges  # 규칙이 없어도 테스트를 돌린다
    assert (graph.LINKED_ISSUES, graph.BUILD) in edges and (graph.BUILD, graph.TEST) in edges
