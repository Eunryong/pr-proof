"""app/worker/report/report.py: 결과 코멘트에는 무엇이 성공했고 무엇이 실패했는지만 있다."""

from datetime import date
from typing import Final

import pytest

from app.worker.config.base_config import BaseConfig
from app.worker.config.repo_config_pure import RepoConfig
from app.worker.core.rule_pure import CheckMethod, Rule, RuleSource, UnreadDoc
from app.worker.core.tools_pure import RuffConfig, RuffSetup, config_rule
from app.worker.core.violation_pure import Violation, violation_id
from app.worker.env.plan_pure import BaseRun, StepSummary
from app.worker.env.use_pure import EnvView
from app.worker.fix.conflict_pure import ConflictFix
from app.worker.fix.fix_decision_pure import Decided, FixDecision
from app.worker.fix.fix_pure import MechanicalFix
from app.worker.fix.merged_fix_pure import CarriedFrom
from app.worker.fix.proposal_pure import SECRET_BLOCKED, ProposalResult
from app.worker.report import report
from app.worker.report.report import FixView
from app.worker.rules.doc_rules_pure import (
    CallUsage,
    CheckerRef,
    Found,
    NoRuleDocs,
    NoRulesFound,
    NotRun,
    RuleChecked,
    RuleJudged,
    RuleUnchecked,
    RunJudged,
)
from app.worker.rules.linked_issues_pure import IssueGap, LinkedIssues
from app.worker.rules.pr_check_pure import PrChecks, PrRuleResult, PrViolation
from app.worker.rules.pr_description_pure import Mismatch, PrDescription
from app.worker.rules.rule_docs_source_pure import DocsSource, RuleChange
from app.worker.testing.test_run_pure import EnvUse, StepRun, TestReport, TestRun, combine_units

from ..helpers import pytest_run

HEAD: Final = "a" * 40
USAGE: Final = CallUsage(3, 50, 20, ("claude-sonnet-5-6",), 22092, 4585)
REF: Final = CheckerRef(key="k", id="c" * 64, kind="ruff", cached=True)
PASSED: Final = pytest_run(0, TestReport(passed=9, total=9))
AT: Final = " (`README.md`의 `가드레일`)"  # 규칙이 적힌 곳
WHY: Final = "어떤 값이 API 키인지는 뜻을 읽어야 안다"


def render_result(*args, **kw) -> str:  # noqa: ANN002, ANN003
    return report.render_result(*args, **kw).body


def _base(memory_gb: float = 1, problems: tuple[str, ...] = ()) -> BaseConfig:
    return BaseConfig(repo=RepoConfig(), memory_gb=memory_gb, max_memory_gb=4,
                      ruff=RuffSetup("0.17.5"), problems=problems)  # fmt: skip


def _rule(n: int, text: str = "") -> Rule:
    source = RuleSource("README.md", "가드레일", "h")
    return Rule(id=f"R-{n}", text=text or f"규칙 {n}", source=source,
                origin="document", scope=(), check=CheckMethod("checker"), fix="model")  # fmt: skip


def _judged(n: int, **fields: object) -> RuleJudged:
    return RuleJudged(_rule(n), WHY, "part", **{"pairs": 17, **fields})  # type: ignore[arg-type]


def _violation(rule_id: str, line: int = 3, file: str = "orders/a.py", **fields: object):
    values = {"message": "m", "found_by": "model", "code": "", "line_text": "x",
              "mechanical_fix": False, **fields}  # fmt: skip
    return Violation(id=violation_id(rule_id, file, f"x{line}", 0), rule_id=rule_id, file=file,
                     line=line, **values)  # type: ignore[arg-type]  # fmt: skip


def _found(*outcomes: object, violations: tuple[Violation, ...] = (), **fields: object) -> Found:
    return Found(tuple(outcomes), violations, 0, USAGE, **fields)  # type: ignore[arg-type]


MATCHED: Final = Mismatch("matched", "TIMEOUT이 30에서 5가 됨", "타임아웃을 줄인다", "app/a.py",
                          "new", 2, "TIMEOUT = 5", ("app/a.py",), 1)  # fmt: skip


def test_clean_result_names_what_was_checked() -> None:
    """확인 방법과 까닭, 호출 수, 토큰은 어디에도 없다."""
    text = render_result(
        PASSED, HEAD, base=_base(), doc_rules=_found(*(_judged(n) for n in range(2))),
        description=PrDescription("checked", matched=(MATCHED,), paths=("app/a.py", "b.md")),
        issues=LinkedIssues("none"),
    )  # fmt: skip
    assert text == (
        "### pr-proof\n\n**✅ 모두 통과했습니다**\n\n"
        "<details><summary>✅ 통과: 테스트 9개, 규칙 2개, PR 설명의 문장 1개</summary>\n\n"
        "#### 테스트\n\n✅ 테스트 9개 통과\n\n"
        "#### 규칙\n\n✅ 규칙 2개 통과\n"
        "- `규칙 0` (`README.md`의 `가드레일`)\n- `규칙 1` (`README.md`의 `가드레일`)\n\n"
        "#### PR 설명\n\n✅ PR 설명의 문장 1개가 코드와 같음\n"
        "- ✅ `타임아웃을 줄인다`\n  - 코드에서 확인한 것: `TIMEOUT이 30에서 5가 됨`\n"
        "  - 바뀐 파일\n    - `app/a.py:2`\n\n</details>\n\n"
        "<sub>커밋 `aaaaaaa`</sub>\n"
    )


@pytest.mark.parametrize(
    ("run", "line"),
    [
        (pytest_run(0, TestReport(passed=747, skipped=14, total=761)),
         "✅ 테스트 747개 통과"),
        (pytest_run(5, TestReport()), "⚠️ 실행된 테스트가 없음"),
        (pytest_run(124, None, timed_out=True), "❌ 테스트를 끝내지 못함: 시간 초과"),
        (pytest_run(None, None, cancelled=True), "새 커밋이 올라와 중단함"),
        (pytest_run(137, None), "❌ 테스트를 실행하지 못함: 메모리 한도 1.5GB 초과"),
        (TestRun(unplanned="환경이 없음"), "❌ 테스트를 실행하지 못함: 환경이 없음"),
        (TestRun(unplanned="문서만 있음", nothing_to_run=True),
         "⚠️ 테스트를 실행하지 못함: 문서만 있음"),
        (TestRun(build=(StepRun("npm run build", 2, output="x"),)),
         "❌ 빌드 실패: `npm run build`"),
        (TestRun(test=StepRun("t", 1), verdict="failed"), "❌ 테스트 실패"),
    ],
)  # fmt: skip
def test_each_test_status_has_one_line(run: TestRun, line: str) -> None:
    assert report.run_lines(run, 1.5) == [line]


def test_errors_while_loading_tests_are_failures() -> None:
    files = tuple(f"tests/test_{n}.py" for n in range(37))
    lines = report.run_lines(pytest_run(2, TestReport(errors=37, failed_tests=files)))
    assert lines[:2] == ["❌ 테스트 37개 실패", "- `tests/test_0.py`"]


def test_failed_tests_are_named_up_to_the_limit() -> None:
    ids = tuple(f"tests/test_a.py::test_{n}" for n in range(12))
    lines = report.run_lines(pytest_run(1, TestReport(failed=12, total=12, failed_tests=ids)))
    assert lines[:2] == ["❌ 테스트 12개 실패", "- `tests/test_a.py::test_0`"]
    assert lines[-1] == "- 외 2개" and len(lines) == 12


def test_flaky_tests_are_apart_from_failures() -> None:
    one = TestReport(passed=8, failed=1, total=9, failed_tests=("t::a",))
    assert report.run_lines(pytest_run(1, one, flaky=("t::a",))) == [
        "✅ 테스트 9개 통과", "⚠️ 다시 돌려야 통과한 테스트 1개", "- `t::a`",
    ]  # fmt: skip
    two = TestReport(passed=7, failed=2, total=9, failed_tests=("t::a", "t::b"))
    assert report.run_lines(pytest_run(1, two, flaky=("t::a",))) == [
        "❌ 테스트 실패: `t::b`",
    ]  # fmt: skip


def test_every_unit_that_did_not_pass_is_shown() -> None:
    good = TestRun(test=StepRun("t", 0), verdict="passed", unit="lib",
                   report=TestReport(passed=3, total=3))  # fmt: skip
    failed = TestRun(test=StepRun("t", 1), verdict="failed", unit="api",
                     report=TestReport(failed=1, total=1, failed_tests=("t::x",)))  # fmt: skip
    broken = TestRun(build=(StepRun("compile", 2),), unit="app")
    assert report.run_lines(combine_units((good, failed, broken))) == [
        "❌ `api` 테스트 실패: `t::x`", "❌ `app` 빌드 실패: `compile`",
    ]  # fmt: skip
    other = TestRun(test=StepRun("t", 0), verdict="passed", unit="web",
                    report=TestReport(passed=2, total=2))  # fmt: skip
    assert report.run_lines(combine_units((good, other))) == ["✅ 테스트 5개 통과"]


def test_env_lines_only_say_what_changes_the_reading() -> None:
    steps = (StepSummary("app: compile", 2, 1.0), StepSummary("api: build", 0, 1.0))
    base = BaseRun("failed", steps, TestReport(failed=1, total=1, failed_tests=("api: t::old",)))
    day, use = date(2026, 12, 31), EnvUse(1, changed_inputs=("package.json",))
    red = EnvView(object(), base, day, EnvUse(1))  # type: ignore[arg-type]
    assert report.env_lines(None) == [] == report.env_lines(red)
    assert report.env_lines(EnvView(object(), base, day, use)) == [  # type: ignore[arg-type]
        "⚠️ PR이 바꾼 `package.json`는 쓰지 않음 (신뢰된 작성자가 아님)",
    ]
    counts = TestReport(failed=2, total=2, failed_tests=("t::old", "t::new"))
    api = TestRun(test=StepRun("t", 1), verdict="failed", unit="api", report=counts)
    app = TestRun(build=(StepRun("compile", 2), StepRun("lint", 1)), unit="app")
    note = " (12월 31일에 원래 코드에서도 실패함)"
    assert report.run_lines(combine_units((api, app)), env=red) == [
        "❌ `api` 테스트 2개 실패", f"- `t::old`{note}", "- `t::new`",
        f"❌ `app` 빌드 실패: `compile`{note}, `lint`",
    ]  # fmt: skip


def test_broken_rules_show_the_rule_and_the_places() -> None:
    found = _found(
        _judged(1), _judged(2), _judged(3, pairs=0),
        violations=(_violation("R-1", 3), _violation("R-1", 9)),
    )  # fmt: skip
    assert report.rule_lines(found) == [
        f"❌ 규칙 위반: `규칙 1`{AT}", "- `orders/a.py:3`", "- `orders/a.py:9`",
        "✅ 규칙 1개 통과", f"- `규칙 2`{AT}",
        "<details><summary>이 PR과 관련 없는 규칙 1개</summary>", "", f"- `규칙 3`{AT}", "",
        "</details>",
    ]  # fmt: skip


def test_tool_config_violations_show_the_tool_message() -> None:
    rule = config_rule(RuffConfig("pyproject.toml", "[tool.ruff]\n", "b" * 40))
    v = _violation("F401", code="F401", message="`os` imported but unused")
    lines = report.rule_lines(_found(RuleChecked(rule, REF), violations=(v,)))
    assert lines[0].startswith("❌ 규칙 위반: ")
    assert lines[1] == "- `orders/a.py:3` `` `os` imported but unused ``"


def test_places_are_capped_per_rule() -> None:
    many = tuple(_violation("R-1", n) for n in range(1, 14))
    lines = report.rule_lines(_found(_judged(1), violations=many))
    assert lines[-1] == "- 외 3개" and len(lines) == 12


def test_violation_the_model_dismissed_is_not_counted() -> None:
    v = _violation("R-1")
    d = FixDecision(v.id, "skip", "model", reason="not_a_violation", why="예외")
    decided = Decided((d,), 1, 0, 10, 10)
    assert report.rule_lines(_found(_judged(1), violations=(v,)), None, decided) == [
        "✅ 규칙 1개 통과", f"- `규칙 1`{AT}"
    ]  # fmt: skip


def test_unchecked_rules_are_never_counted_as_passed() -> None:
    found = _found(
        _judged(1), _judged(2, left=17, left_kind="cap"), _judged(3, left=2, left_kind="cap"),
        _judged(4, undecided=1, undecided_why="호출처가 없음"),
        RuleUnchecked(_rule(5), "model_failed", ""),
        RuleUnchecked(_rule(6), "run", ""), RuleUnchecked(_rule(7), "pr", ""),
    )  # fmt: skip
    lines = report.rule_lines(found)
    assert lines[:2] == [
        f"⚠️ 규칙: `규칙 2`{AT}", f"- 모델 호출 한도 초과. {report.RERUN_HINT}",
    ]  # fmt: skip
    assert sum(line.startswith("⚠️ ") for line in lines) == 6
    assert "- 코드만으로 판단할 수 없음: `호출처가 없음`" in lines
    assert f"- 일부만 검사함: 모델 호출 한도 초과. {report.RERUN_HINT}" in lines
    assert lines[-2:] == ["✅ 규칙 1개 통과", f"- `규칙 1`{AT}"]


def test_run_and_pr_rules_count_in_the_same_line() -> None:
    results = (PrRuleResult(_rule(3), "checked"), PrRuleResult(_rule(4), "not_applicable"))
    pr = PrChecks(results, (PrViolation("R-3", "commit", "pattern", sha="b" * 40, quote="wip"),))
    found = _found(
        *(RuleUnchecked(_rule(n), "run" if n < 3 else "pr", "") for n in range(1, 5)),
        runs=(RunJudged("R-1", "kept", "", ""), RunJudged("R-2", "broken", "실패가 있음", "")),
    )
    assert report.rule_lines(found, pr) == [
        f"❌ 규칙 위반: `규칙 2`{AT}", "- `실패가 있음`", f"❌ 규칙 위반: `규칙 3`{AT}",
        "- 커밋 `bbbbbbb` `wip`", "✅ 규칙 1개 통과", f"- `규칙 1`{AT}",
        "<details><summary>이 PR과 관련 없는 규칙 1개</summary>", "", f"- `규칙 4`{AT}", "",
        "</details>",
    ]  # fmt: skip


def test_results_without_rules() -> None:
    assert report.rule_lines(None) == []
    assert report.rule_lines(NoRuleDocs()) == [report.NO_RULES] == report.rule_lines(NoRulesFound())
    assert report.rule_lines(NotRun("x")) == ["⚠️ 규칙 검사 실패: `x`"]
    unread = NoRuleDocs(unread=(UnreadDoc("A.md", "too big"),))
    assert report.rule_lines(unread) == ["⚠️ 규칙 문서 읽기 실패", "- `A.md`"]
    assert report.rule_lines(_found(_judged(1, pairs=0)))[0] == "✅ 이 PR과 관련 있는 규칙 없음"


def test_pr_that_removes_a_rule_says_so() -> None:
    source = DocsSource(("README.md",), "head", removed=(RuleChange("R-9", "print 금지"),))
    assert report.rule_lines(_found(_judged(1), source=source))[2:] == [
        "⚠️ 이 PR이 규칙 문서를 바꿈 (바꾼 뒤의 규칙으로 확인함, 없어지는 규칙 1개)",
        "- `print 금지`",
    ]


def test_description_and_issue_lines() -> None:
    assert report.description_lines(None) == [] == report.issue_lines(None)
    assert report.description_lines(PrDescription("empty")) == ["⚠️ PR 설명이 비어 있음"]
    capped = PrDescription("unchecked", gap="cap")
    assert report.description_lines(capped) == ["⚠️ PR 설명 검사 실패: 모델 호출 한도 초과"]
    wrong = PrDescription("checked", (Mismatch("different", "3회인데 5회", file="c.py", line=8),),
                          files=5, shown=4, left=("big.py",), left_gaps=("token_limit",),
                          unanswered=("로그를 남긴다.",))  # fmt: skip
    assert report.description_lines(wrong) == [
        "❌ PR 설명과 다름: `3회인데 5회` (`c.py:8`)",
        "⚠️ 바뀐 파일 5개 중 1개를 읽지 않음: 모델 토큰 한도 초과", "- `big.py`",
        "⚠️ 코드와 비교가 끝나지 않은 문장 1개: 모델의 답이 없거나 코드와 맞지 않음",
        "- `로그를 남긴다.`",
    ]  # fmt: skip
    assert report.issue_lines(LinkedIssues("checked", (73,))) == ["✅ 이슈 #73 해결"]
    gap = LinkedIssues("checked", (73,), (IssueGap(73, "missing", "로그가 없음"),))
    assert report.issue_lines(gap) == ["❌ 이슈 #73에서 빠진 것: `로그가 없음`"]


def _fix(status: str = "ready") -> MechanicalFix:
    return MechanicalFix(status=status, targets=("v",))  # type: ignore[arg-type,call-arg]


def test_fix_lines_name_the_proposal_or_what_to_do() -> None:
    done = FixView(1, 2, "done", fix=_fix(), proposal=ProposalResult(number=900))
    assert report.fix_lines({"mechanical": done}) == [
        "수정안 #900", "⚠️ 크기 상한으로 수정안에 넣지 못한 위반 2건",
    ]  # fmt: skip
    assert report.fix_lines({"model": FixView(1, 0, "approval")}) == [
        "`/fix model`을 달면 수정안을 만듭니다"
    ]
    assert report.fix_lines({"mechanical": FixView(1, 0, "done", fix=_fix("tests_changed"))}) == [
        "⚠️ 수정안을 만들지 못함: 고친 뒤 테스트 결과가 달라짐"
    ]


def _conflict(**view) -> str:
    return render_result(PASSED, HEAD, fixes={"conflict": FixView(1, 0, **view)})


def test_conflict_line_says_solved_or_which_file_is_left() -> None:
    solved = ConflictFix("ready", ("a.tsx",))
    text = _conflict(state="done", fix=solved, proposal=ProposalResult(commit="c" * 40))
    assert f"✅ 충돌 1곳 해결: 커밋 {'c' * 40}" in text
    failed = ConflictFix("failed", ("a.tsx",), detail="긴 까닭")
    text = _conflict(state="done", fix=failed)
    assert "### ❌ 고칠 것 1개\n1. 충돌을 풀지 못함: `a.tsx`" in text and "긴 까닭" not in text
    assert "1. 충돌 1곳: 푸는 중" in _conflict(state="running")
    assert "/fix conflict" in _conflict(state="approval")
    assert "충돌" not in render_result(PASSED, HEAD)


def test_patch_is_shown_only_when_no_proposal_could_be_opened() -> None:
    patch = "-import sys\n+```\n"
    forked = FixView(1, 0, "done", fix=_fix(), proposal=ProposalResult(reason="포크"), patch=patch)
    text = render_result(PASSED, HEAD, fixes={"mechanical": forked})
    assert "⚠️ 수정안 PR을 열지 못함: 포크" in text and "````diff\n-import sys" in text
    secret = ProposalResult(reason=SECRET_BLOCKED)
    blocked = FixView(1, 0, "done", fix=_fix(), proposal=secret, patch=patch)
    assert "import sys" not in render_result(PASSED, HEAD, fixes={"mechanical": blocked})


def test_carried_result_and_config_problems() -> None:
    carried = CarriedFrom(900, "model", "b" * 40, unverified=1)
    text = render_result(PASSED, HEAD, carried=carried, base=_base(problems=("설정이 깨짐",)))
    assert "수정안 #900을 머지한 커밋이라 그 검사의 결과를 옮겨 적음" in text
    assert "⚠️ 고친 위반 1건은 도구로 재검사하지 못함" in text
    assert "### ⚠️ 직접 확인할 것 1개\n- 설정 문제\n  - 설정이 깨짐" in text


def test_waiting_comments_show_no_result() -> None:
    for text in (
        report.render_progress(HEAD, "테스트 실행"),
        *(report.render_environment_wait(HEAD, final=f) for f in (True, False)),
        *(report.render_pipeline_error(HEAD, final=f) for f in (True, False)),
    ):
        assert not any(mark in text for mark in (report.OK, report.FAILED, report.UNKNOWN))


def test_closed_pr_replaces_only_the_unfinished_line() -> None:
    result = render_result(PASSED, HEAD)
    commit = f"<sub>커밋 `{HEAD[:7]}`</sub>"
    ahead = report.render_progress(HEAD, "빌드").replace(
        commit, f"- #3가 머지된 것으로 보고 미리 검사\n\n{commit}"
    )
    for text in (
        report.render_progress(HEAD, "환경 준비"),
        report.with_progress(result, "수정"),
        report.render_waiting(HEAD, 3),
        report.render_environment_wait(HEAD, final=False),
        report.render_pipeline_error(HEAD, final=False),
        ahead,
    ):
        stopped = report.stopped_by_close(text, merged=True)
        assert stopped is not None
        changed = set(stopped.splitlines()) - set(text.splitlines())
        assert changed == {"PR이 머지되어 검사를 중단함"}
        assert len(stopped.splitlines()) == len(text.splitlines())
        assert "PR이 닫혀 검사를 중단함" in (report.stopped_by_close(text, merged=False) or "")
        assert report.stopped_by_close(stopped, merged=True) is None
    for text in (
        result,
        report.render_environment_wait(HEAD, final=True),
        report.render_pipeline_error(HEAD, final=True),
        "",
    ):
        assert report.stopped_by_close(text, merged=True) is None


def test_untrusted_text_cannot_leave_its_code_span() -> None:
    """파일 이름은 PR 작성자가, 메시지는 코드의 식별자로 만들어진다 (T10)."""
    nasty = "orders/`@team`<b>.py"
    v = _violation("F401", file=nasty, code="F401", message="`x` @team <b>bad</b>")
    rule = config_rule(RuffConfig("pyproject.toml", "[tool.ruff]\n", "b" * 40))
    text = render_result(PASSED, HEAD, doc_rules=_found(RuleChecked(rule, REF), violations=(v,)))
    assert f"   - ``{nasty}:3`` `` `x` @team <b>bad</b> ``" in text


@pytest.mark.parametrize(
    ("run", "state"),
    [
        (TestRun(unplanned="환경을 정하지 못함"), "failure"),
        (TestRun(unplanned="문서만 있음", nothing_to_run=True), "success"),
        (pytest_run(124, None, timed_out=True), "failure"),
        (pytest_run(137, None), "failure"),
    ],
)
def test_what_did_not_run_is_not_shown_as_passed(run: TestRun, state: str) -> None:
    assert report.render_result(run, "a" * 40).status.state == state


def test_an_environment_that_does_not_cover_the_pr_is_a_failure() -> None:
    shown = report.render_result(
        TestRun(test=StepRun("t", 0), verdict="passed"),
        "a" * 40,
        env_gap="환경을 맞추지 못함",
    )
    assert shown.status.state == "failure" and "1. 환경을 맞추지 못함" in shown.body
    assert "모두 통과했습니다" not in shown.body
