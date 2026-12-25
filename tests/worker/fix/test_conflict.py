"""app/worker/fix/conflict.py: 로컬 git 원격으로 충돌을 찾고, 저장한 해결의 출구 검사와 올리는
커밋을 확인한다. 모델은 부르지 않는다(저장한 회차를 다시 쓴다)."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.shared.job_pure import PRJob
from app.worker.config.repo_config_pure import CallSettings, ModelSettings
from app.worker.fix import conflict, conflict_pure, model_fix, proposal
from app.worker.fix.model_fix_pure import Written, written_to_json
from app.worker.git import repo
from app.worker.git.github import GitHub
from app.worker.store.budget import CallBudget
from app.worker.store.state import Store
from app.worker.testing.test_run_pure import StepRun, TestReport, TestRun

from ...redis_stand_ins import MemoryKeys
from ..git.test_github import FakeGh

BASE_TEXT = "one\ntwo\nthree\n"
SOLVED = "one\nTWO base\nthree\n"
OK = TestRun(test=StepRun("t", 0), verdict="passed", report=TestReport(passed=5, total=5))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


def _commit(path: Path, name: str, text: str, message: str) -> str:
    (path / name).write_text(text)
    _git(path, "add", ".")
    _git(path, "commit", "-q", "-m", message)
    return _git(path, "rev-parse", "HEAD")


@pytest.fixture
def pr(tmp_path: Path):
    """main과 feature가 app.py의 같은 줄을 다르게 바꿨다. main은 other.py도 바꿨다."""
    remote = tmp_path / "remote"
    remote.mkdir()
    _git(remote, "init", "-q", "-b", "main")
    _git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")
    old_base = _commit(remote, "app.py", BASE_TEXT, "start")
    _git(remote, "checkout", "-q", "-b", "feature")
    head = _commit(remote, "app.py", "one\nTWO\nthree\n", "대문자로")
    _git(remote, "update-ref", "refs/pull/1/head", head)
    _git(remote, "checkout", "-q", "main")
    _commit(remote, "other.py", "X = 1\n", "other")
    tip = _commit(remote, "app.py", "one\ntwo base\nthree\n", "base를 붙임")
    data = tmp_path / "data"
    with repo.checkout(data, "o/r", 1, head, old_base, url=str(remote)) as co:
        yield SimpleNamespace(
            remote=remote, head=head, old_base=old_base, tip=tip, worktree=co.path,
            store=Store(tmp_path / "p.db", MemoryKeys()),
            job=PRJob(
                kind="update", source="webhook", repo="o/r", pr_number=1, head_sha=head,
                base_sha=old_base,
            ),
        )  # fmt: skip


def test_find_uses_the_tip_of_the_target_branch(pr) -> None:
    found = conflict.find(pr.worktree, pr.head, "main")
    assert found == conflict_pure.Conflict("main", pr.tip, ("app.py",), places=1)
    assert repo.head_diff(pr.worktree) == ""  # 찾기는 worktree를 바꾸지 않는다


def test_find_is_none_without_a_conflict(pr) -> None:
    _git(pr.remote, "branch", "clean", pr.old_base)
    assert conflict.find(pr.worktree, pr.head, "clean") is None


def test_a_missing_target_branch_is_a_git_error(pr) -> None:
    with pytest.raises(repo.GitError):
        conflict.find(pr.worktree, pr.head, "gone")


def test_a_deleted_file_is_found_but_not_supported(pr) -> None:
    _git(pr.remote, "checkout", "-q", "-b", "deleted", pr.old_base)
    _git(pr.remote, "rm", "-q", "app.py")
    _git(pr.remote, "commit", "-q", "-m", "지움")
    found = conflict.find(pr.worktree, pr.head, "deleted")
    assert found is not None and "modify/delete" in found.unsupported


def _resolve(pr, side: Path, text: str, runs: list[TestRun], known=(), extra: str = ""):
    """app.py를 text로 바꾼 회차를 저장해 두고 한 회차만 돌린다."""
    found = conflict.find(pr.worktree, pr.head, "main")
    models = ModelSettings()
    key = conflict_pure.write_key(
        pr.head, pr.tip, model_fix.file_hashes(side, found.files), [], models.light, 0
    )
    (side / "app.py").write_text(text)
    if extra:
        (side / extra).write_text("changed\n")
    patch = repo.head_diff(side).encode()
    repo.reset_worktree(side)
    pr.store.save_result(
        key, stage="fix", model="m", prompt_version="p",
        result_json=written_to_json(Written(patch, "두 쪽을 합침")),
    )  # fmt: skip

    def no_model(*args, **kwargs):
        raise AssertionError("저장한 회차가 있어 모델을 부르지 않는다")

    fix = conflict.resolve(
        found, merged=side, head_sha=pr.head, known_failures=known, store=pr.store,
        budget=CallBudget(pr.store, "o/r", 1, pr.head, CallSettings()), models=models,
        max_attempts=1, generation=0,
        tools=conflict.ConflictTools(no_model, lambda: runs.pop(0), max_diff_chars=1000),
    )  # fmt: skip
    return found, fix


def test_a_resolved_conflict_passes_with_the_merged_tests(pr) -> None:
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        assert (side / "other.py").exists() and "<<<<<<<" in (side / "app.py").read_text()
        _, fix = _resolve(pr, side, SOLVED, [OK])
    assert fix.ready and fix.tests == 5 and fix.explanation == "두 쪽을 합침"


def test_leftover_markers_fail_before_the_tests_run(pr) -> None:
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        _, fix = _resolve(pr, side, "one\n=======\nTWO base\nthree\n", [])
    assert fix.status == "failed" and "충돌 표시" in fix.detail


def test_changing_another_file_is_dropped(pr) -> None:
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        _, fix = _resolve(pr, side, SOLVED, [], extra="other.py")
    assert fix.status == "dropped" and "other.py" in fix.detail


def test_only_tests_that_failed_before_the_merge_may_fail(pr) -> None:
    report = TestReport(passed=4, failed=1, total=5, failed_tests=("t1",))
    failed = TestRun(test=StepRun("t", 1), verdict="failed", report=report)
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        _, bad = _resolve(pr, side, SOLVED, [failed])
        repo.reset_worktree(side)
        _, known = _resolve(pr, side, SOLVED, [failed], known={"t1"})
    assert bad.status == "failed" and "t1" in bad.detail
    assert known.ready and known.known_failures == 1


def test_a_stopped_run_returns_nothing(pr) -> None:
    stopped = TestRun(test=StepRun("t", None, cancelled=True))
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        assert _resolve(pr, side, SOLVED, [stopped])[1] is None


def test_the_delivered_commit_merges_cleanly_into_the_target_branch(pr) -> None:
    gh = FakeGh(head=pr.head)
    gh.head_ref = "feature"
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        found, fix = _resolve(pr, side, SOLVED, [OK])
        fix = conflict.save_attempt(pr.store, pr.job, found, fix, side)
    # 전달은 새로 합친 worktree에 저장한 패치를 적용해서 한다
    with conflict.merged_worktree(pr.worktree, pr.head, pr.tip) as (side, _):
        stored = model_fix.reapply(pr.store, fix.attempt_id, side)
        assert not isinstance(stored, str)
        result = proposal.open_conflict_proposal(
            pr.job, side, pr.store, GitHub(gh), found, fix, patch=stored.patch, secrets=[]
        )
    assert result.number is not None
    branch = "pipeline/pr-1-fix-conflict"
    assert _git(pr.remote, "show", f"{branch}:app.py") == SOLVED.strip()
    parents = _git(pr.remote, "rev-list", "--parents", "-n", "1", branch).split()[1:]
    assert parents == [pr.head, pr.tip]
    # 수정안을 병합 커밋으로 머지한 브랜치는 대상 브랜치와 충돌하지 않는다
    _git(pr.remote, "checkout", "-q", "feature")
    _git(pr.remote, "merge", "-q", "--no-ff", "-m", "m", branch)
    _git(pr.remote, "merge-tree", "--write-tree", "feature", "main")
    assert gh.pulls[result.number]["base"] == "feature"
    assert "병합 커밋으로 머지" in gh.pulls[result.number]["body"]


def test_a_fork_gets_no_proposal(pr) -> None:
    gh = FakeGh(head=pr.head)
    gh.head_repo = "someone/r"
    found = conflict_pure.Conflict("main", pr.tip, ("app.py",), 1)
    fix = conflict_pure.ConflictFix("ready", ("app.py",))
    result = proposal.open_conflict_proposal(
        pr.job, pr.worktree, pr.store, GitHub(gh), found, fix, patch="+x\n", secrets=[]
    )
    assert result.reason == proposal.FORK_NO_PR
