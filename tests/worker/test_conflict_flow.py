"""충돌 찾기가 작업 흐름에 이어지는 것: 풀지 않는 충돌은 모델 없이 결과 코멘트에 실패로 남는다."""

from typing import Final

import pytest

from app.shared.job_pure import PRJob
from app.worker.fix import conflict
from app.worker.fix.conflict_pure import Conflict
from app.worker.update import process_update

from .helpers import BASE, HEAD, PASSED, bodies, use_runner

JOB: Final = PRJob(
    kind="update", source="webhook", repo="o/r", pr_number=1, head_sha=HEAD, base_sha="b" * 40
)


@pytest.fixture
def conflicted(env):
    env["gh"].base_ref = "main"
    use_runner(env, lambda *a, **k: PASSED)

    def found(unsupported: str = ""):
        seen = []

        def find(worktree, head_sha, base_ref):
            seen.append((head_sha, base_ref))
            return Conflict(base_ref, "c" * 40, ("a.tsx",), 1, unsupported)

        env["monkeypatch"].setattr(conflict, "find", find)
        return seen

    return env, found


def test_an_unsupported_conflict_is_reported_as_a_failure(conflicted) -> None:
    env, found = conflicted
    seen = found("일반 파일이 아닌 것이 충돌함")
    process_update(JOB, env["deps"])
    assert seen == [(HEAD, "main")]
    assert "1. 충돌을 풀지 못했습니다: `a.tsx`" in bodies(env["gh"])[-1]


def test_a_fork_conflict_is_not_solved(conflicted) -> None:
    env, found = conflicted
    found()
    env["gh"].head_repo = "someone/r"
    process_update(JOB, env["deps"])
    assert "1. 충돌을 풀지 못했습니다: `a.tsx`" in bodies(env["gh"])[-1]


def test_a_conflict_waits_for_approval_when_the_repo_asks(conflicted) -> None:
    env, found = conflicted
    assert BASE.repo.fix.require_approval
    found()
    process_update(JOB, env["deps"])
    assert "`/fix conflict`라고 댓글을 남기면" in bodies(env["gh"])[-1]
