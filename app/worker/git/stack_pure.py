"""다른 PR 위에 쌓인 PR의 관계 (docs/DESIGN.md 4.15 "쌓인 PR"). PR의 대상 브랜치가 다른 PR의
브랜치면 그 위에 쌓인 것이다."""

from collections.abc import Sequence
from dataclasses import dataclass

from app.worker.git.lanes_pure import OpenPull


@dataclass(frozen=True)
class MergedPull:
    number: int
    base_ref: str
    merged_at: str  # ISO 8601 (UTC, "Z")


def above(prs: Sequence[OpenPull], head_ref: str) -> tuple[OpenPull, ...]:
    """head_ref 위에 한 줄로 쌓인 열린 PR, 가까운 것부터. 한 브랜치를 여러 PR이 대상으로 하면 여럿이
    같이 쓰는 브랜치라 거기서 멈춘다."""
    found: list[OpenPull] = []
    seen = {head_ref}
    while len(on := [p for p in prs if p.base_ref == head_ref]) == 1 and on[0].head_ref not in seen:
        found.append(on[0])
        head_ref = on[0].head_ref
        seen.add(head_ref)
    return tuple(found)


def landed(
    of_ref: Sequence[MergedPull], merged_into_ref: Sequence[MergedPull], opened_at: str
) -> MergedPull | None:
    """opened_at에 연 PR의 대상 브랜치가 그 뒤에 머지된 다른 PR의 브랜치면 그 PR. 거기에 머지해도 그
    PR이 들어간 브랜치에는 들어가지 않는다. of_ref는 그 브랜치를 머지한 PR, merged_into_ref는 그
    브랜치에 머지된 PR이다. 여러 번 머지됐거나 그전부터 PR을 받던 브랜치(develop 등)는 계속 쓰는
    브랜치라 아니다."""
    if len(of_ref) != 1 or not opened_at or of_ref[0].merged_at < opened_at:
        return None
    only = of_ref[0]
    return None if any(p.merged_at < only.merged_at for p in merged_into_ref) else only
