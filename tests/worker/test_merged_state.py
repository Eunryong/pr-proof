"""머지한 뒤의 상태로 판정하는 것 (4.13, 4.15 "쌓인 PR"): 실제 git 저장소에서 본다. 빌드는 합친
코드에 필요한 파일이 있는지로 대신한다."""

import subprocess
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.shared.db_pure import base_at
from app.shared.job_pure import PRJob
from app.worker import ahead, flow_nodes, graph, update
from app.worker.config.access_pure import AccessSettings
from app.worker.fix.test_fix_pure import TestFix, TestWork
from app.worker.flow_state import Built
from app.worker.git import repo
from app.worker.git.github import PullRefs
from app.worker.git.lanes_pure import OpenPull
from app.worker.testing.test_run_pure import StepRun, TestRun

from .helpers import PASSED, bodies, use_runner

BROKEN = TestRun(build=(StepRun("build", 1, output="main.ts가 없음"),))
NEW_FILE = (
    "diff --git a/main.ts b/main.ts\nnew file mode 100644\nindex 0000000..587be6b\n"
    "--- /dev/null\n+++ b/main.ts\n@@ -0,0 +1 @@\n+x\n"
)


def _git(at: Path, *args: str) -> str:
    who = ("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false")
    done = subprocess.run(["git", *who, *args], cwd=at, capture_output=True, text=True, check=True)
    return done.stdout.strip()


@pytest.fixture
def stacked(tmp_path: Path, monkeypatch):
    """main ← s2(#2) ← s3(#3) ← s4(#4). #2에 필요한 main.ts는 #4에 있다."""
    origin, sha = tmp_path / "origin", {}
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    for branch, name in (("main", "README.md"), ("s2", "a.ts"), ("s3", "b.ts"), ("s4", "main.ts")):
        if branch != "main":
            _git(origin, "checkout", "-q", "-b", branch)
        (origin / name).write_text("x\n")
        _git(origin, "add", ".")
        _git(origin, "commit", "-q", "-m", branch)
        sha[branch] = _git(origin, "rev-parse", "HEAD")
    worktree = tmp_path / "wt"
    _git(tmp_path, "clone", "-q", str(origin), str(worktree))
    _git(worktree, "checkout", "-q", sha["s2"])
    repo.record_git_dir(worktree)
    prs = [
        OpenPull(n, sha[f"s{n}"], "b" * 40, f"s{n}", base, "OWNER", "me")
        for n, base in ((2, "main"), (3, "s2"), (4, "s3"))
    ]
    monkeypatch.setattr(repo, "fetch_branch", lambda _, branch: sha[branch])
    monkeypatch.setattr(flow_nodes, "_commands", lambda *_: ("build",))
    monkeypatch.setattr(flow_nodes, "doc_runtime", lambda *_: None)
    monkeypatch.setattr(flow_nodes, "fixing", lambda *_: None)
    store = SimpleNamespace(
        stands_for={}, pr_head=lambda job: job.head_sha, is_stale=lambda _: False
    )
    with ExitStack() as stack:
        ctx = SimpleNamespace(
            worktree=worktree, stack=stack, store=store, merged_on=None, fix_code=None, dirty=False,
            base=SimpleNamespace(access=AccessSettings()),
            github=SimpleNamespace(
                open_prs=lambda _: prs, pr_refs=lambda *_: PullRefs("", "", True, base_ref="main")
            ),
        )  # fmt: skip
        job = PRJob(repo="o/r", pr_number=2, kind="update", source="sync", head_sha=sha["s2"],
                    base_sha=sha["main"])  # fmt: skip
        yield ctx, {"job": job}, prs


def _build_for(built: list[str]):
    def build_for(ctx, job, env) -> Built:
        side = ctx.merged_on[0]
        built.append(",".join(sorted(p.name for p in side.glob("*.ts"))))
        return Built(BROKEN, lambda: PASSED if (side / "main.ts").exists() else BROKEN)

    return build_for


def test_the_nearest_pr_above_that_makes_it_pass_is_found(stacked) -> None:
    ctx, state, _ = stacked
    built: list[str] = []
    assert flow_nodes._passing_above(ctx, state, _build_for(built)) == 4
    assert built == ["a.ts,b.ts", "a.ts,b.ts,main.ts"]
    assert ctx.merged_on is None and repo.head_diff(ctx.worktree) == ""


def test_a_new_commit_below_is_merged_into_the_prs_above(stacked) -> None:
    """위의 PR이 이 PR의 새 커밋을 아직 품지 않았다. 두 코드를 합쳐 본다."""
    ctx, state, _ = stacked
    (ctx.worktree / "c.ts").write_text("x\n")
    _git(ctx.worktree, "add", ".")
    _git(ctx.worktree, "commit", "-q", "-m", "more")
    head = _git(ctx.worktree, "rev-parse", "HEAD")
    state["job"] = state["job"].model_copy(update={"head_sha": head})
    built: list[str] = []
    assert flow_nodes._passing_above(ctx, state, _build_for(built)) == 4
    assert built[0] == "a.ts,b.ts,c.ts"
    assert set(ctx.store.stands_for.values()) == {head}  # 낡은 작업으로 보고 멈추지 않는다


def test_code_of_an_untrusted_author_above_is_not_run(stacked) -> None:
    ctx, state, prs = stacked
    prs[1] = OpenPull(3, prs[1].head_sha, "b" * 40, "s3", "s2", "NONE", "stranger")
    built: list[str] = []
    assert flow_nodes._passing_above(ctx, state, _build_for(built)) == 0
    assert built == []


@pytest.mark.parametrize(("requested", "tried"), [(False, 1), (True, 0)])
def test_a_stacked_pr_is_not_fixed_unless_a_person_asks(
    stacked, monkeypatch, requested: bool, tried: int
) -> None:
    """위의 PR로 풀리면 모델을 부르러 가지 않는다. `/fix tests`면 합쳐 보지 않고 고치러 간다."""

    class WentToFix(Exception):
        pass

    def went(*_, **__):
        raise WentToFix

    ctx, state, _ = stacked
    ctx.backend, calls = None, []
    refs = PullRefs("", "", True, head_repo="o/r", base_ref="main")
    ctx.github.pr_refs = lambda *_: refs
    for name in ("ensure_checkout", "fresh_worktree"):
        monkeypatch.setattr(flow_nodes, name, lambda *_: None)
    monkeypatch.setattr(flow_nodes, "fix_unavailable", lambda _: "")
    monkeypatch.setattr(flow_nodes, "fix_base", went)
    monkeypatch.setattr(flow_nodes, "_passing_above", lambda *_: calls.append(1) or 4)
    state |= {"test_run": BROKEN, "tests_requested": requested}
    run = lambda: flow_nodes.fix_tests(ctx, state, shell_for=None, build_for=None)  # noqa: E731
    if requested:
        with pytest.raises(WentToFix):
            run()
    else:
        fix = run()["test_fix"]
        assert isinstance(fix, TestFix) and (fix.status, fix.above, fix.ready) == (
            "stacked",
            4,
            False,
        )
    assert len(calls) == tried


def test_a_resumed_fix_keeps_new_files_or_stops(stacked, monkeypatch) -> None:
    """다른 프로세스가 이어받은 수정에 새로 만든 파일이 들어 있다. 빠지면 빌드하지 않고 멈춘다."""
    ctx, state, _ = stacked
    monkeypatch.setattr(flow_nodes, "fresh_worktree", lambda *_: None)
    state["test_work"] = TestWork("", ("build",), ("build",), "", "build", patch=NEW_FILE)
    code = flow_nodes.open_fix_code(ctx, state)
    assert "main.ts" in repo.head_diff(code.worktree)
    code.close()
    _git(ctx.worktree, "reset", "-q", "--hard")
    (ctx.worktree / "main.ts").unlink(missing_ok=True)
    monkeypatch.setattr(flow_nodes.scope, "track_changes", lambda _: [])
    with pytest.raises(RuntimeError, match="저장한 것과 다름"):
        flow_nodes.open_fix_code(ctx, state)


@pytest.mark.parametrize(
    ("merged", "status", "head_repo", "pushed"),
    [
        (True, "passed", "o/r", [3]),  # 머지된 브랜치를 대상으로 하는 PR
        (False, "build_failed", "o/r", [1]),  # 위의 PR을 기다리던 아래의 PR
        (False, "passed", "o/r", []),
        (True, "passed", "someone/r", []),
    ],
)
def test_closing_a_pr_rechecks_its_neighbours_in_the_stack(
    merged: bool, status: str, head_repo: str, pushed: list[int]
) -> None:
    prs = [
        OpenPull(n, f"{n}" * 40, "b" * 40, head, base, "OWNER", "me")
        for n, head, base in ((1, "s1", "main"), (3, "s3", "s2"), (9, "other", "main"))
    ]
    got: list[int] = []
    done = SimpleNamespace(kind="update", state="done", test_status=status)
    deps = SimpleNamespace(
        github=SimpleNamespace(open_prs=lambda _: prs),
        store=SimpleNamespace(runs=lambda *_: [done]),
        push_next=lambda job, **_: got.append(job.pr_number),
    )
    job = PRJob(repo="o/r", pr_number=2, kind="close", source="sync")
    refs = PullRefs("h", "b", False, "s2", head_repo, base_ref="s1", merged=merged)
    update._start_stacked(job, deps, refs)
    assert got == pushed and "passed" not in ahead.BAD


def test_the_checked_target_is_recorded_and_a_new_target_starts_over(env) -> None:
    """합쳐 본 대상 브랜치를 남긴다. 대상이 다른 브랜치로 바뀌면 지난 검사와 견주지 않는다."""
    env["gh"].base_ref = "main"
    env["monkeypatch"].setattr(flow_nodes.conflict, "find", lambda *_: None)
    use_runner(env, lambda *a, **k: PASSED)
    job = PRJob(repo="o/r", pr_number=1, kind="update", source="sync", head_sha=env["gh"].head,
                base_sha="b" * 40)  # fmt: skip
    assert update.process_update(job, env["deps"]) == "passed"
    store = env["deps"].store
    (first,) = store.runs("o/r", 1, job.head_sha)
    assert first.base == base_at("main", env["gh"].base)
    for base, found in (("main@new", True), ("other@new", False)):
        ctx = update.flow_context(env["deps"], store.start_run(job, base=base), None)
        assert (graph.previous(job, ctx) is not None) is found


def test_a_target_that_was_already_merged_is_something_to_fix(env) -> None:
    env["gh"].base_ref = "s1"
    env["monkeypatch"].setattr(flow_nodes.conflict, "find", lambda *_: None)
    merged = SimpleNamespace(number=7, base_ref="main")
    env["monkeypatch"].setattr(flow_nodes.stack, "landed", lambda *_: merged)
    use_runner(env, lambda *a, **k: PASSED)
    job = PRJob(repo="o/r", pr_number=1, kind="update", source="sync", head_sha=env["gh"].head,
                base_sha="b" * 40)  # fmt: skip
    update.process_update(job, env["deps"])
    assert "1. 이 PR의 대상 브랜치를 바꿔 주세요: `main`." in bodies(env["gh"])[-1]
