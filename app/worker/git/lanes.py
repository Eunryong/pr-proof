"""열린 PR끼리 견주어 갈래를 나눈다 (docs/DESIGN.md 4.15). git만 쓰고 모델은 부르지 않는다. PR의
코드는 실행하지 않고 커밋만 받는다."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from typing import Final

from app.worker.git import repo
from app.worker.git.lanes_pure import OpenPull, lanes, waits

PIPELINE_COMMIT: Final = "(pr-proof)"  # 파이프라인이 PR에 올리는 커밋 제목의 끝


@dataclass(frozen=True)
class Divided:
    """열린 PR과 그 갈래. waiting은 기다려야 하는 PR → 기다릴 PR, heads는 방금 받은 PR의 커밋, tip은
    대상 브랜치의 끝이다."""

    prs: tuple[OpenPull, ...] = ()
    lanes: tuple[tuple[int, ...], ...] = ()
    waiting: Mapping[int, int] = field(default_factory=dict)
    heads: Mapping[int, str] = field(default_factory=dict)
    tip: str = ""


def divide(data_dir: Path, repo_name: str, prs: Sequence[OpenPull], base_ref: str) -> Divided:
    """갈래와, 기다려야 하는 PR이 기다릴 PR. prs의 대상 브랜치는 모두 base_ref다. 부르는 쪽이
    저장소마다 한 번에 하나만 돌린다."""
    prs = sorted(prs, key=lambda p: p.number)
    bare = repo.ensure_bare(data_dir, repo_name)
    if not prs:
        return Divided()
    heads = repo.fetch_heads(bare, [p.number for p in prs], [base_ref])
    tip = heads[f"branch/{base_ref}"]
    conflicts, contains = [], []
    for a, b in combinations(prs, 2):
        related = _relation(bare, heads[f"pr/{a.number}"], heads[f"pr/{b.number}"], tip)
        if related == "conflict":
            conflicts.append((a.number, b.number))
        elif related == "first_inside":
            contains.append((a.number, b.number))
        elif related == "second_inside":
            contains.append((b.number, a.number))
    divided = lanes([p.number for p in prs], conflicts, contains)
    return Divided(
        tuple(prs), tuple(map(tuple, divided)), waits(divided, (*conflicts, *contains)),
        {p.number: heads[f"pr/{p.number}"] for p in prs}, tip,
    )  # fmt: skip


@lru_cache(maxsize=4096)
def _relation(bare: Path, a: str, b: str, base: str) -> str:
    """base는 대상 브랜치의 끝이다. 한쪽이 base와 충돌하는 파일은 다른 쪽이 base를 이미 합쳤으면 그
    PR과도 충돌하는 것으로 보이므로 세지 않는다. 품었는지는 사람이 쓴 커밋으로 본다: 대상
    브랜치를 합친 커밋과 파이프라인이 올린 커밋은 뺀다."""
    ours, theirs = _own(bare, base, a), _own(bare, base, b)
    if ours and ours <= theirs:
        return "first_inside"
    if theirs and theirs < ours:
        return "second_inside"
    both = repo.conflicts(bare, a, b)
    if both:
        both -= _with_base(bare, base, a) | _with_base(bare, base, b)
    return "conflict" if both else ""


@lru_cache(maxsize=1024)
def _own(bare: Path, base: str, head: str) -> frozenset[str]:
    return repo.own_commits(bare, base, head, PIPELINE_COMMIT)


@lru_cache(maxsize=1024)
def _with_base(bare: Path, base: str, head: str) -> frozenset[str]:
    return repo.conflicts(bare, base, head)
