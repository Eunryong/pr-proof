"""app/worker/fix/conflict_pure.py와 git_pure.parse_merge_tree: 풀 수 있는 충돌인지, 남은 표시."""

import pytest

from app.worker.fix.conflict_pure import (
    Side,
    build_prompt,
    count_places,
    leftover,
    new_failures,
    unsupported,
)
from app.worker.git.git_pure import MergedTree, parse_merge_tree
from app.worker.testing.test_run_pure import StepRun, TestReport, TestRun

MARKED = "a\n<<<<<<< x\nb\n||||||| o\nc\n=======\nd\n>>>>>>> y\ne\n"
CONTENTS = "CONFLICT (contents)"


def _merged(files=("a.py",), modes=("100644",), kind=CONTENTS) -> MergedTree:
    return MergedTree("t", tuple(files), frozenset(modes), ((kind, tuple(files)),))


def test_parse_merge_tree_keeps_conflicts_and_drops_auto_merges() -> None:
    output = "\0".join([
        "tree1", "100644 o1 1\ta b.py", "100755 o2 2\ta b.py", "",
        "1", "c.py", "Auto-merging", "Auto-merging c.py\n",
        "1", "a b.py", CONTENTS, "CONFLICT (content): Merge conflict in a b.py\n", "",
    ])  # fmt: skip
    assert parse_merge_tree(output) == MergedTree(
        "tree1", ("a b.py",), frozenset({"100644", "100755"}), ((CONTENTS, ("a b.py",)),)
    )
    assert parse_merge_tree("tree1\0") == MergedTree("tree1")


@pytest.mark.parametrize(
    "merged",
    [
        _merged(kind="CONFLICT (modify/delete)"),
        _merged(kind="CONFLICT (binary)"),
        _merged(modes=("120000",)),
        _merged(files=(".github/workflows/ci.yml",)),
        MergedTree("t", (), frozenset(), ((CONTENTS, ()),)),
    ],
)
def test_only_text_conflicts_are_given_to_the_model(merged: MergedTree) -> None:
    assert unsupported(merged)


def test_text_conflicts_are_supported() -> None:
    assert unsupported(_merged(modes=("100644", "100755"))) == ""


def test_leftover_counts_every_marker() -> None:
    assert count_places(MARKED) == 1
    assert leftover(MARKED, ["a\n", "a\n"]) == 4
    assert leftover("a\n=======\nd\n", ["a\n", "d\n"]) == 1
    assert leftover("a\nb\nd\ne\n", ["a\n", "d\n"]) == 0


def test_a_line_that_was_already_in_a_side_is_not_leftover() -> None:
    assert leftover("Title\n=======\n", ["Title\n=======\n", ""]) == 0
    assert leftover("Title\n=======\n=======\n", ["Title\n=======\n", "=======\n"]) == 1


def _run(verdict, report=None, exit_code=1) -> TestRun:
    return TestRun(test=StepRun("t", exit_code), verdict=verdict, report=report)


def test_new_failures() -> None:
    failed = TestReport(passed=3, failed=2, total=5, failed_tests=("a", "b"))
    assert new_failures(_run("passed", exit_code=0), ()) == ()
    assert new_failures(_run("failed", failed), {"a"}) == ("b",)
    assert new_failures(_run("failed", failed), {"a", "b"}) == ()


@pytest.mark.parametrize(
    "run",
    [
        _run("no_tests"),
        _run("unrunnable"),
        _run("failed"),
        TestRun(unplanned="환경 없음"),
        TestRun(build=(StepRun("build", 1),)),
    ],
)
def test_a_run_without_a_test_result_is_not_accepted(run: TestRun) -> None:
    assert new_failures(run, {"a"}) is None


def test_prompt_drops_diffs_that_do_not_fit() -> None:
    sides = [Side("PR 쪽", "- 고침", "D" * 10), Side("대상 브랜치 쪽", "", "E" * 10)]
    assert "D" * 10 in build_prompt(["a.py"], sides, max_chars=20)
    small = build_prompt(["a.py"], sides, max_chars=19, feedback=["표시가 남음"])
    assert "D" * 10 not in small and "- 고침" in small and "표시가 남음" in small
