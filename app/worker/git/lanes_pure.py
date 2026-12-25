"""열린 PR을 갈래로 나눈다 (docs/DESIGN.md 4.15). 서로 충돌하거나 한쪽이 다른 쪽에 통째로 들어
있는 PR은 같은 갈래이고 차례대로 검사한다."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class OpenPull:
    number: int
    head_sha: str
    base_sha: str
    head_ref: str
    base_ref: str
    author_association: str = ""
    author_login: str = ""


def lanes(
    numbers: Sequence[int],
    conflicts: Collection[tuple[int, int]],
    contains: Collection[tuple[int, int]],
) -> list[list[int]]:
    """갈래마다 검사할 순서의 PR 번호. contains는 (안에 든 PR, 품은 PR)이다. 안에 든 것이 적은 PR이
    먼저이고, 같으면 번호순이다."""
    parent = {n: n for n in numbers}

    def root(n: int) -> int:
        while parent[n] != n:
            n = parent[n]
        return n

    for a, b in (*conflicts, *contains):
        parent[root(a)] = root(b)
    grouped: dict[int, list[int]] = {}
    for n in numbers:
        grouped.setdefault(root(n), []).append(n)
    inside = {n: sum(outer == n for _, outer in contains) for n in numbers}
    return sorted(sorted(lane, key=lambda n: (inside[n], n)) for lane in grouped.values())


def waits(
    divided: Sequence[Sequence[int]], related: Collection[tuple[int, int]]
) -> Mapping[int, int]:
    """기다려야 하는 PR → 직접 겹치는 앞 PR 중 맨 앞. 한 갈래여도 직접 겹치지 않으면 기다리지
    않는다."""
    pairs = {frozenset(pair) for pair in related}
    out = {}
    for lane in divided:
        for i, n in enumerate(lane):
            first = next((m for m in lane[:i] if frozenset((m, n)) in pairs), None)
            if first is not None:
                out[n] = first
    return out
