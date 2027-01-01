from typing import Final

import pytest

from app.worker.git.lanes_pure import OpenPull
from app.worker.git.stack_pure import MergedPull, above, landed

OPENED: Final = "2027-01-01T14:00:00Z"
AFTER: Final = "2027-01-01T15:00:00Z"
BEFORE: Final = "2027-01-01T13:00:00Z"


def _pr(number: int, head: str, base: str) -> OpenPull:
    return OpenPull(number, f"{number}" * 40, "b" * 40, head, base, "OWNER", "me")


STACK: Final = (_pr(4, "s4", "s3"), _pr(2, "s2", "s1"), _pr(3, "s3", "s2"))


@pytest.mark.parametrize(
    ("prs", "head", "numbers"),
    [
        (STACK, "s2", [3, 4]),
        (STACK, "s4", []),
        ((*STACK, _pr(9, "x", "s3")), "s2", [3]),  # s3은 여러 PR이 같이 쓰는 브랜치다
        ((_pr(1, "a", "b"), _pr(2, "b", "a")), "a", [2]),  # 서로를 대상으로 해도 끝난다
    ],
)
def test_prs_above_are_followed_while_the_stack_is_one_line(prs, head, numbers) -> None:
    assert [p.number for p in above(prs, head)] == numbers


@pytest.mark.parametrize(
    ("of_ref", "into", "opened", "found"),
    [
        ([MergedPull(1, "main", AFTER)], [], OPENED, 1),
        ([MergedPull(1, "main", AFTER)], [MergedPull(2, "s1", "2027-01-01T16:00:00Z")], OPENED, 1),
        ([], [], OPENED, None),
        ([MergedPull(1, "main", BEFORE)], [], OPENED, None),  # 머지된 뒤에 연 PR
        ([MergedPull(1, "main", AFTER)], [MergedPull(7, "s1", BEFORE)], OPENED, None),  # develop
        ([MergedPull(1, "main", AFTER), MergedPull(5, "main", AFTER)], [], OPENED, None),
        ([MergedPull(1, "main", AFTER)], [], "", None),  # 연 시각을 모른다
    ],
)
def test_landed_only_when_the_target_was_merged_once_under_an_open_pr(
    of_ref, into, opened, found
) -> None:
    got = landed(of_ref, into, opened)
    assert (got.number if got else None) == found
