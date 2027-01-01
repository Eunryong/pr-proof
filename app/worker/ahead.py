"""앞 PR이 머지된 것으로 보고 다음 PR을 미리 처리하는 데 쓰는 것 (docs/DESIGN.md 4.15 "미리 하기").

갈래의 순서대로 `feat/develop` 같은 대상 브랜치의 끝에 앞 PR들을 합쳐 예상 끝을 만들고, 다음 PR의
검사를 그 위에서 돌린다. 충돌과 실패한 테스트를 고친 커밋은 GitHub에 올리지 않고 저장소 캐시에만
둔다. 앞 PR이 실제로 머지돼 대상 브랜치의 내용이 예상과 같아지면 그때 한 커밋으로 올린다.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from pydantic import BaseModel
from redis import Redis

from app.shared import state_keys_pure
from app.shared.job_pure import PRJob
from app.worker.git import repo
from app.worker.git.git_pure import CommitStatus
from app.worker.git.github import GitHub, PullRefs

log = logging.getLogger(__name__)

_AUTHOR: Final = ("pr-proof", "pr-proof@localhost")
# 이 상태로 끝난 PR은 머지되지 않을 것으로 보고 그 위에 다음 PR을 쌓지 않는다
BAD: Final = frozenset({"failed", "build_failed", "timeout", "unrunnable", "cancelled"})


class Ahead(BaseModel):
    """PR 하나를 예상 끝에 합친 상태. head는 PR의 실제 커밋이고 tip은 고친 것까지 담은 로컬
    커밋이다. merged는 통과한 뒤 base에 tip을 합친 커밋이며 다음 PR의 base가 된다."""

    head: str
    base: str
    base_tree: str
    tip: str
    after: list[int] = []
    merged: str = ""
    failed: bool = False
    notes: list[str] = []


class Target(BaseModel):
    """갈래에서 지금 처리할 PR과 그 예상 끝."""

    number: int
    base: str
    after: list[int]


def load(redis: Redis, repo_name: str, number: int) -> Ahead | None:
    raw = redis.get(state_keys_pure.ahead(repo_name, number))
    return None if raw is None else Ahead.model_validate_json(raw)


def save(redis: Redis, bare: Path, repo_name: str, number: int, state: Ahead) -> None:
    """상태를 적고, 커밋이 저장소 캐시에서 지워지지 않게 참조로 붙잡는다."""
    repo.set_ref(bare, repo.ahead_ref(number, "base"), state.base)
    repo.set_ref(bare, repo.ahead_ref(number, "tip"), state.tip)
    if state.merged:
        repo.set_ref(bare, repo.ahead_ref(number, "merged"), state.merged)
    redis.set(state_keys_pure.ahead(repo_name, number), state.model_dump_json())


def next_in_lane(
    redis: Redis, bare: Path, repo_name: str, lane: Sequence[int], heads: Mapping[int, str],
    tip: str, *, waiting: Mapping[int, int], passed: Callable[[int, str], bool],
) -> Target | None:  # fmt: skip
    """갈래에서 다음으로 미리 처리할 PR. 앞 PR이 아직 끝나지 않았거나 실패했으면 None이다."""
    base, after = tip, []
    for number in lane:
        head, state = heads[number], load(redis, repo_name, number)
        same = state is not None and state.head == head
        same = same and state.base_tree == repo.tree_of(bare, base)
        if not (same and state.merged):
            if number in waiting:
                failed = same and state.failed
                return None if failed else Target(number=number, base=base, after=after)
            if not passed(number, head):
                return None
            merged = merge(bare, base, head)
            if merged is None:
                return None
            state = Ahead(head=head, base=base, base_tree=repo.tree_of(bare, base), tip=head,
                          after=after, merged=merged)  # fmt: skip
            save(redis, bare, repo_name, number, state)
        base, after = state.merged, [*after, number]
    return None


def merge(bare: Path, base: str, head: str) -> str | None:
    """base에 head를 합친 로컬 커밋. 충돌하면 None."""
    tree = repo.clean_merge(bare, base, head)
    return None if tree is None else repo.bare_commit(bare, tree, (base, head), "ahead", _AUTHOR)


def begin(bare: Path, head: str, target: Target) -> Ahead:
    """tip은 내용이 head와 같은 새 커밋이다. 실제 커밋의 검사 기록과 섞이지 않는다."""
    tip = repo.bare_commit(bare, repo.tree_of(bare, head), (head,), "ahead (pr-proof)", _AUTHOR)
    return Ahead(head=head, base=target.base, base_tree=repo.tree_of(bare, target.base), tip=tip,
                 after=target.after)  # fmt: skip


class AheadGitHub(GitHub):
    """미리 하는 검사가 보는 GitHub. PR의 커밋과 대상 브랜치를 로컬 커밋으로 바꿔 보여 주고,
    고친 커밋의 답글은 달지 않는다. 결과 코멘트에는 미리 한 결과라고 적는다. 커밋 상태는 늘
    대기다: 앞 PR이 머지된 뒤의 코드를 본 결과라 PR의 지금 커밋이 통과했다는 뜻이 아니다."""

    def __init__(self, real: GitHub, job: PRJob, state: Ahead) -> None:
        super().__init__(real._run, real.server)
        self._job, self._state = job, state

    def pr_refs(self, repo_name: str, pr_number: int) -> PullRefs:
        number = self._job.pr_number
        return replace(
            super().pr_refs(repo_name, pr_number), head_sha=self._state.tip,
            base_sha=self._state.base, head_ref=repo.ahead_ref(number, "tip"),
            base_ref=repo.ahead_ref(number, "base"),
        )  # fmt: skip

    def reply(self, repo_name: str, pr_number: int, body: str) -> int:
        log.info("미리 고친 것 %s#%s: %s", repo_name, pr_number, body.splitlines()[0])
        return 0

    def upsert_comment(
        self, repo_name: str, pr_number: int, body: str, comment_id: int | None, *,
        head_sha: str, search: bool = True, status: CommitStatus | None = None,
    ) -> int:  # fmt: skip
        state, before = self._state, ", ".join(f"#{n}" for n in self._state.after)
        note = f"앞 PR({before})이 머지된다고 보고 미리 검사한 결과입니다."
        lines = [note, *(f"{n}: 앞 PR이 머지되면 커밋으로 올리겠습니다." for n in state.notes)]
        body = body.replace(
            f"<sub>커밋 `{state.tip[:7]}`</sub>",
            "\n".join(f"- {line}" for line in lines) + f"\n\n<sub>커밋 `{state.head[:7]}`</sub>",
        )
        return super().upsert_comment(
            repo_name, pr_number, body, comment_id, head_sha=state.head, search=search,
            status=CommitStatus("pending", f"앞 PR({before})이 머지되기를 기다리고 있습니다"),
        )  # fmt: skip
