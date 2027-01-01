"""환경을 PR이 바꾼 것에 맞추기 (4.5 "PR에 맞추기", "환경의 이력"). 실제 git 저장소와 SQLite로 본다.
모델은 부르지 않는다: 답이 필요한 자리는 저장된 답으로 둔다."""

import json
from pathlib import Path

import pytest

from app.worker.config.repo_config_pure import CallSettings
from app.worker.env import changes, changes_pure, history
from app.worker.env.history_pure import HISTORY_DIR
from app.worker.env.plan import (
    EnvReady,
    EnvUnplanned,
    PrTarget,
    _Planner,
    _Verified,
    saved_for_pr,
)
from app.worker.env.plan_pure import BaseRun
from app.worker.env.recipe_pure import Builtin
from app.worker.env.use_pure import EnvPlanned, EnvSkipped
from app.worker.git import repo
from app.worker.store.budget import CallBudget
from app.worker.store.state import Store

from .test_plan import PASSED, _commit, _git, _never, _plan, _Runs, _save, clone, store  # noqa: F401

TESTS = {"server/pyproject.toml": "[project]\n", "server/tests/test_a.py": "def test(): pass\n"}


def _pr(clone: Path) -> tuple[str, str]:  # noqa: F811
    """base와, 서버 테스트를 더한 PR의 커밋."""
    base = _git(clone, "rev-parse", "HEAD")
    return base, _commit(clone, TESTS)


def _save_pr_plan(store: Store, clone: Path, head: str, *paths: str) -> int:  # noqa: F811
    reads = {p: _git(clone, "rev-parse", f"{head}:{p}") for p in paths}
    return _save(store, clone, head, reads_json=json.dumps(reads), pr_number=5)


def _fit(clone, store, current, base, head, *, replan=None, cap=0):  # noqa: ANN001, ANN202, F811
    budget = CallBudget(store, "o/r", 5, head, CallSettings(pr_base=cap, pr_max=cap))
    return changes.fit_to_pr(
        clone, current, number=5, base_sha=base, head_sha=head, store=store, budget=budget,
        model="sonnet", read_code=_never, replan=replan or _no_replan,
    )  # fmt: skip


def _no_replan(target: PrTarget):  # noqa: ANN202
    raise AssertionError("환경을 바꿀 필요가 없으면 다시 정하지 않는다")


def _answered(store, clone, plan_id, base, head, needed: bool) -> None:  # noqa: ANN001, F811
    changed = repo.name_status(clone, base, head)
    changes._save(store, changes._key(store, clone, plan_id, head, changed, "sonnet"), "sonnet",
                  {"change_needed": needed, "reason": "서버 테스트를 돌리지 않음"})  # fmt: skip


def test_an_unchanged_or_covered_pr_keeps_the_environment(clone: Path, store: Store) -> None:  # noqa: F811
    base, head = _pr(clone)
    plan = _save(store, clone, base)
    assert _fit(clone, store, EnvPlanned(plan), base, base) == EnvPlanned(plan)
    _answered(store, clone, plan, base, head, needed=False)
    assert _fit(clone, store, EnvPlanned(plan), base, head) == EnvPlanned(plan)


def test_a_fitted_environment_is_not_asked_again_until_another_file_changes(
    clone: Path, store: Store  # noqa: F811
) -> None:  # fmt: skip
    base, head = _pr(clone)
    plan = _save(store, clone, base)
    _answered(store, clone, plan, base, head, needed=True)
    targets: list[PrTarget] = []

    def replan(target: PrTarget) -> EnvReady:
        targets.append(target)
        new = _save_pr_plan(store, clone, head, "Makefile", "server/pyproject.toml")
        return EnvReady(new, Builtin(), BaseRun("passed", (), None), {}, cached=False)

    got = _fit(clone, store, EnvPlanned(plan), base, head, replan=replan)
    assert got.plan_id != plan and got.gap == ""
    assert (targets[0].number, targets[0].head_sha, targets[0].plan_id) == (5, head, plan)
    assert "서버 테스트를 돌리지 않음" in targets[0].note
    later = _commit(clone, {"server/tests/test_a.py": "def test(): assert True\n"})
    assert _fit(clone, store, EnvPlanned(plan), base, later) == got
    more = _commit(clone, {"server/tests/test_b.py": "def test(): pass\n"})
    assert _fit(clone, store, EnvPlanned(plan), base, more).gap  # 물어야 하는데 상한이 0이다


@pytest.mark.parametrize("has_plan", [True, False])
def test_failing_to_fit_is_told_instead_of_passing(
    clone: Path, store: Store, has_plan: bool  # noqa: F811
) -> None:  # fmt: skip
    base, head = _pr(clone)
    plan = _save(store, clone, base) if has_plan else None
    current = EnvPlanned(plan) if has_plan else EnvSkipped("문서만 있음", nothing=True)
    _answered(store, clone, plan, base, head, needed=True)
    got = _fit(clone, store, current, base, head, replan=lambda _: EnvUnplanned("unverified", "x"))
    said = got.gap if has_plan else got.reason
    assert "모두 테스트할 환경을 만들지 못했습니다" in said and "서버 테스트를 돌리지 않음" in said
    assert has_plan or not got.nothing


def test_a_plan_fitted_to_a_pr_is_used_on_the_base_only_after_the_merge(
    clone: Path, store: Store  # noqa: F811
) -> None:  # fmt: skip
    base, head = _pr(clone)
    old = _save(store, clone, base)
    fitted = _save_pr_plan(store, clone, head, "Makefile", "server/pyproject.toml")
    assert _plan(clone, store, base).plan_id == old
    assert _plan(clone, store, head).plan_id == fitted  # 머지된 뒤의 base
    found = saved_for_pr(clone, head, store=store, repo_name="o/r", model="sonnet")
    assert found is not None and found.plan_id == fitted
    assert saved_for_pr(clone, base, store=store, repo_name="o/r", model="sonnet") is None
    _git(clone, "checkout", "-q", base)
    moved = _commit(clone, {"Makefile": "all:\n\techo 2\n"})
    runs = _Runs(PASSED)
    _plan(clone, store, moved, runs=runs)  # 옛 처방을 돌려 본다. 머지되지 않은 PR의 것이 아니다
    assert f"#{old}" in store.env_history("o/r")[0].summary


def test_every_attempt_is_kept_and_laid_out_for_the_model(
    clone: Path, store: Store, tmp_path: Path  # noqa: F811
) -> None:  # fmt: skip
    """실패한 시도도 남는다. 저장소가 같은 이름의 링크를 두어도 그 너머에 쓰지 않는다."""
    base, _ = _pr(clone)
    history.add(store, "o/r", pr_number=None, commit_sha=base, summary="층을 굽지\n못함",
                detail="E: no make", answer={"kind": "recipe"})  # fmt: skip
    history.add(store, "o/other", pr_number=1, commit_sha=base, summary="다른 저장소")
    outside = tmp_path / "outside"
    outside.mkdir()
    (clone / HISTORY_DIR).symlink_to(outside)
    (clone / ".gitignore").write_text("*.diff\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-q", "-m", "링크")
    head = _git(clone, "rev-parse", "HEAD")
    with repo.side_worktree(clone, head) as side:
        assert history.lay_out(side, store, "o/r", changes=(base, head)) == 1
        folder = side / HISTORY_DIR
        index = (folder / "INDEX.md").read_text()
        assert "base 커밋" in index and "층을 굽지 못함" in index and "다른 저장소" not in index
        (one,) = folder.glob("0*.md")
        assert "E: no make" in one.read_text() and '"kind": "recipe"' in one.read_text()
        assert "A\tserver/tests/test_a.py" in (folder / "commits.txt").read_text()
        assert "+def test(): pass" in (folder / "pr.diff").read_text()
        listed = repo.list_files(side)
        assert {f"{HISTORY_DIR}/{n}" for n in ("INDEX.md", "pr.diff", "commits.txt")} <= set(listed)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize(
    ("files", "removed", "kept"),
    [
        ({"test_b.py": "x\n"}, None, {"test_b.py": "*"}),
        ({"README.md": "더 고침\n"}, None, {"README.md": "해시"}),
        ({}, "README.md", {"README.md": ""}),
    ],
)
def test_a_fitted_plan_survives_edits_but_waits_for_the_merge(
    clone: Path, store: Store,  # noqa: F811
    files: dict[str, str], removed: str | None, kept: dict[str, str]
) -> None:  # fmt: skip
    """모델이 PR의 파일을 하나도 적지 않았다. 더한 테스트를 또 고쳐도 환경은 그대로 쓰고, 머지되지
    않은 base에서는 쓰지 않는다."""
    base = _git(clone, "rev-parse", "HEAD")
    if removed:
        _git(clone, "rm", "-q", removed)
    head = _commit(clone, files)
    pr = PrTarget(5, head, None, "x")
    with repo.side_worktree(clone, head) as side:
        planner = _Planner(
            side, head, _never, (), None, store=store, budget=CallBudget(store, "o/r", 5, head,
            CallSettings()), model="sonnet", run_recipe=_Runs(PASSED), start=None, pr=pr,
            span=(base, head),
        )  # fmt: skip
        makefile = _git(clone, "rev-parse", "HEAD:Makefile")
        saved = planner._save(_Verified(Builtin(), PASSED, {"Makefile": makefile}), "")
    added = {p: v if v in ("*", "") else "해시" for p, v in saved.reads.items() if p != "Makefile"}
    assert added == kept

    def use(sha: str) -> int | None:
        found = saved_for_pr(clone, sha, store=store, repo_name="o/r", model="sonnet")
        return found.plan_id if found else None

    assert use(head) == saved.plan_id and use(base) is None
    if "test_b.py" in files:
        later = _commit(clone, {"test_b.py": "y\n"})
        assert use(later) == saved.plan_id
        changed = repo.name_status(clone, base, head)
        keys = {changes._key(store, clone, saved.plan_id, s, changed, "m") for s in (head, later)}
        assert len(keys) == 1  # 같은 물음이라 모델에게 다시 묻지 않는다


def _check(what: str, command: str = "", problem: str = "", left_out: str = "") -> dict[str, str]:
    return {"what": what, "command": command, "problem": problem, "left_out": left_out}


@pytest.mark.parametrize(
    ("checks", "missing"),
    [
        ([], ""),
        ([_check("빌드", "npm run build"), _check("단위", "npm test")], ""),
        ([_check("빌드", "npm run build"), _check("서버 pytest"), _check("화면 vitest")],
         "서버 pytest, 화면 vitest"),
        ([_check("단위", "npm test", problem="vitest를 설치하지 않음")], "단위"),
        ([_check("실제 결제", left_out="비밀값이 있어야 함")], ""),
        ([_check("단위", "  ")], "단위"),
    ],
)  # fmt: skip
def test_a_check_that_nothing_runs_needs_another_environment(
    checks: list[dict[str, str]], missing: str
) -> None:
    """무엇이 도는지는 모델이 하나씩 적고, 환경을 바꿀지는 그것에서 계산한다."""
    needed, reason = changes_pure.parse({"checks": checks, "reason": "새 테스트를 더하지 않음"})
    assert needed is bool(missing)
    assert reason == "새 테스트를 더하지 않음" + (f" (돌지 않는 것: {missing})" if missing else "")


@pytest.mark.parametrize("data", [
    {}, {"checks": "없음", "reason": "x"}, {"checks": [], "reason": " "},
    {"checks": ["단위"], "reason": "x"}, {"checks": [{"what": "단위"}], "reason": "x"},
    {"checks": [_check(" ", "npm test")], "reason": "x"},
])  # fmt: skip
def test_an_answer_of_the_wrong_shape_is_refused(data: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        changes_pure.parse(data)
