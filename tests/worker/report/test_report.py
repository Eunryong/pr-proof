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
from app.worker.rules.since_pure import Problem, Shown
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
        "<details><summary>✅ 통과한 항목: 테스트 9개, 규칙 2개, PR 설명의 문장 1개</summary>\n\n"
        "#### 테스트\n\n✅ 테스트 9개가 통과했습니다.\n\n"
        "#### 규칙\n\n✅ 규칙 2개를 지켰습니다.\n"
        "- `규칙 0` (`README.md`의 `가드레일`)\n- `규칙 1` (`README.md`의 `가드레일`)\n\n"
        "#### PR 설명\n\n✅ PR 설명의 문장 1개가 코드와 일치합니다.\n"
        "- ✅ `타임아웃을 줄인다`\n  - 코드에서 확인한 것: `TIMEOUT이 30에서 5가 됨`\n"
        "  - 바뀐 파일\n    - `app/a.py:2`\n\n</details>\n\n"
        "<sub>커밋 `aaaaaaa`</sub>\n"
    )


@pytest.mark.parametrize(
    ("run", "line"),
    [
        (pytest_run(0, TestReport(passed=747, skipped=14, total=761)),
         "✅ 테스트 747개가 통과했습니다."),
        (pytest_run(5, TestReport()), "⚠️ 실행된 테스트가 없습니다. "
        "바뀐 기능이 잘 동작하는지 한번 실행해 봐 주세요."),
        (pytest_run(124, None, timed_out=True), "❌ 테스트가 제한 시간 안에 끝나지 않았습니다."),
        (pytest_run(None, None, cancelled=True), "새 커밋이 올라와서 검사를 멈췄습니다."),
        (pytest_run(137, None), "❌ 테스트를 실행하지 못했습니다. 메모리 한도 1.5GB를 넘었습니다."),
        (TestRun(unplanned="환경이 없음"), "❌ 테스트를 실행하지 못했습니다. 환경이 없음"),
        (TestRun(unplanned="문서만 있음", nothing_to_run=True),
         "⚠️ 테스트를 실행하지 못했습니다. 문서만 있음"),
        (TestRun(build=(StepRun("npm run build", 2, output="x"),)),
         "❌ 빌드가 실패했습니다: `npm run build`"),
        (TestRun(test=StepRun("t", 1), verdict="failed"), "❌ 테스트가 실패했습니다."),
    ],
)  # fmt: skip
def test_each_test_status_has_one_line(run: TestRun, line: str) -> None:
    assert report.run_lines(run, 1.5) == [line]


def test_errors_while_loading_tests_are_failures() -> None:
    files = tuple(f"tests/test_{n}.py" for n in range(37))
    lines = report.run_lines(pytest_run(2, TestReport(errors=37, failed_tests=files)))
    assert lines[:2] == ["❌ 테스트 37개가 실패했습니다.", "- `tests/test_0.py`"]


def test_failed_tests_are_named_up_to_the_limit() -> None:
    ids = tuple(f"tests/test_a.py::test_{n}" for n in range(12))
    lines = report.run_lines(pytest_run(1, TestReport(failed=12, total=12, failed_tests=ids)))
    assert lines[:2] == ["❌ 테스트 12개가 실패했습니다.", "- `tests/test_a.py::test_0`"]
    assert lines[-1] == "- 외 2개" and len(lines) == 12


def test_flaky_tests_are_apart_from_failures() -> None:
    one = TestReport(passed=8, failed=1, total=9, failed_tests=("t::a",))
    assert report.run_lines(pytest_run(1, one, flaky=("t::a",))) == [
        "✅ 테스트 9개가 통과했습니다.",
        "⚠️ 테스트 1개는 처음에 실패했다가 다시 돌렸을 때 통과했습니다.",
        "- `t::a`",
    ]  # fmt: skip
    two = TestReport(passed=7, failed=2, total=9, failed_tests=("t::a", "t::b"))
    assert report.run_lines(pytest_run(1, two, flaky=("t::a",))) == [
        "❌ 테스트가 실패했습니다: `t::b`",
    ]  # fmt: skip


def test_every_unit_that_did_not_pass_is_shown() -> None:
    good = TestRun(test=StepRun("t", 0), verdict="passed", unit="lib",
                   report=TestReport(passed=3, total=3))  # fmt: skip
    failed = TestRun(test=StepRun("t", 1), verdict="failed", unit="api",
                     report=TestReport(failed=1, total=1, failed_tests=("t::x",)))  # fmt: skip
    broken = TestRun(build=(StepRun("compile", 2),), unit="app")
    assert report.run_lines(combine_units((good, failed, broken))) == [
        "❌ `api` 테스트가 실패했습니다: `t::x`", "❌ `app` 빌드가 실패했습니다: `compile`",
    ]  # fmt: skip
    other = TestRun(test=StepRun("t", 0), verdict="passed", unit="web",
                    report=TestReport(passed=2, total=2))  # fmt: skip
    assert report.run_lines(combine_units((good, other))) == ["✅ 테스트 5개가 통과했습니다."]


def test_env_lines_only_say_what_changes_the_reading() -> None:
    steps = (StepSummary("app: compile", 2, 1.0), StepSummary("api: build", 0, 1.0))
    base = BaseRun("failed", steps, TestReport(failed=1, total=1, failed_tests=("api: t::old",)))
    day, use = date(2026, 12, 31), EnvUse(1, changed_inputs=("package.json",))
    red = EnvView(object(), base, day, EnvUse(1))  # type: ignore[arg-type]
    assert report.env_lines(None) == [] == report.env_lines(red)
    assert report.env_lines(EnvView(object(), base, day, use)) == [  # type: ignore[arg-type]
        "⚠️ 등록되지 않은 작성자의 PR이라, 바뀐 파일(`package.json`) 대신 원래 파일로 설치했습니다.",
    ]
    counts = TestReport(failed=2, total=2, failed_tests=("t::old", "t::new"))
    api = TestRun(test=StepRun("t", 1), verdict="failed", unit="api", report=counts)
    app = TestRun(build=(StepRun("compile", 2), StepRun("lint", 1)), unit="app")
    note = " (12월 31일에는 이 PR이 없는 코드에서도 실패했습니다)"
    assert report.run_lines(combine_units((api, app)), env=red) == [
        "❌ `api` 테스트 2개가 실패했습니다.", f"- `t::old`{note}", "- `t::new`",
        f"❌ `app` 빌드가 실패했습니다: `compile`{note}, `lint`",
    ]  # fmt: skip


def test_broken_rules_show_the_rule_and_the_places() -> None:
    found = _found(
        _judged(1), _judged(2), _judged(3, pairs=0),
        violations=(_violation("R-1", 3), _violation("R-1", 9)),
    )  # fmt: skip
    assert report.rule_lines(found) == [
        f"❌ 규칙을 어겼습니다: `규칙 1`{AT}", "- `orders/a.py:3`", "- `orders/a.py:9`",
        "✅ 규칙 1개를 지켰습니다.", f"- `규칙 2`{AT}",
        "<details><summary>이 PR과 관련 없는 규칙 1개</summary>", "", f"- `규칙 3`{AT}", "",
        "</details>",
    ]  # fmt: skip


def test_tool_config_violations_show_the_tool_message() -> None:
    rule = config_rule(RuffConfig("pyproject.toml", "[tool.ruff]\n", "b" * 40))
    v = _violation("F401", code="F401", message="`os` imported but unused")
    lines = report.rule_lines(_found(RuleChecked(rule, REF), violations=(v,)))
    assert lines[0].startswith("❌ 규칙을 어겼습니다: ")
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
        "✅ 규칙 1개를 지켰습니다.", f"- `규칙 1`{AT}"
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
        f"⚠️ 이 규칙은 끝까지 검사하지 못했습니다: `규칙 2`{AT}",
        f"- 모델 호출 한도를 넘었습니다. {report.RERUN_HINT}",
    ]  # fmt: skip
    assert sum(line.startswith("⚠️ ") for line in lines) == 6
    assert "- 코드만으로는 판단할 수 없습니다. `호출처가 없음`" in lines
    assert f"- 일부만 검사했습니다. 모델 호출 한도를 넘었습니다. {report.RERUN_HINT}" in lines
    assert lines[-2:] == ["✅ 규칙 1개를 지켰습니다.", f"- `규칙 1`{AT}"]


def test_run_and_pr_rules_count_in_the_same_line() -> None:
    results = (PrRuleResult(_rule(3), "checked"), PrRuleResult(_rule(4), "not_applicable"))
    pr = PrChecks(results, (PrViolation("R-3", "commit", "pattern", sha="b" * 40, quote="wip"),))
    found = _found(
        *(RuleUnchecked(_rule(n), "run" if n < 3 else "pr", "") for n in range(1, 5)),
        runs=(RunJudged("R-1", "kept", "", ""), RunJudged("R-2", "broken", "실패가 있음", "")),
    )
    assert report.rule_lines(found, pr) == [
        f"❌ 규칙을 어겼습니다: `규칙 2`{AT}",
        "- `실패가 있음`",
        f"❌ 규칙을 어겼습니다: `규칙 3`{AT}",
        "- 커밋 `bbbbbbb` `wip`", "✅ 규칙 1개를 지켰습니다.", f"- `규칙 1`{AT}",
        "<details><summary>이 PR과 관련 없는 규칙 1개</summary>", "", f"- `규칙 4`{AT}", "",
        "</details>",
    ]  # fmt: skip


def test_results_without_rules() -> None:
    assert report.rule_lines(None) == []
    assert report.rule_lines(NoRuleDocs()) == [report.NO_RULES] == report.rule_lines(NoRulesFound())
    assert report.rule_lines(NotRun("x")) == ["⚠️ 규칙을 검사하다 오류가 났습니다: `x`"]
    unread = NoRuleDocs(unread=(UnreadDoc("A.md", "too big"),))
    assert report.rule_lines(unread) == ["⚠️ 규칙 문서를 읽지 못했습니다.", "- `A.md`"]
    assert (
        report.rule_lines(_found(_judged(1, pairs=0)))[0] == "✅ 이 PR과 관련 있는 규칙이 없습니다."
    )


def test_pr_that_removes_a_rule_says_so() -> None:
    source = DocsSource(("README.md",), "head", removed=(RuleChange("R-9", "print 금지"),))
    assert report.rule_lines(_found(_judged(1), source=source))[2:] == [
        "⚠️ 이 PR에서 규칙 문서가 바뀌었습니다. 바뀐 문서를 기준으로 검사했습니다. "
        "바뀐 규칙이 맞는지 봐 주세요. 머지하면 규칙 1개가 없어집니다.",
        "- `print 금지`",
    ]


def test_description_and_issue_lines() -> None:
    assert report.description_lines(None) == [] == report.issue_lines(None)
    assert report.description_lines(PrDescription("empty")) == [
        "⚠️ PR 설명이 비어 있습니다. 무엇을 왜 바꿨는지 적어 주세요."
    ]
    capped = PrDescription("unchecked", gap="cap")
    assert report.description_lines(capped) == [
        "⚠️ PR 설명을 코드와 비교하지 못했습니다. 모델 호출 한도를 넘었습니다."
    ]
    wrong = PrDescription("checked", (Mismatch("different", "3회인데 5회", file="c.py", line=8),),
                          files=5, shown=4, left=("big.py",), left_gaps=("token_limit",),
                          unanswered=("로그를 남긴다.",))  # fmt: skip
    assert report.description_lines(wrong) == [
        "❌ 코드가 PR 설명과 다릅니다: `3회인데 5회` (`c.py:8`)",
        "⚠️ 바뀐 파일 5개 가운데 1개는 읽지 못했습니다. 모델의 토큰 한도를 넘었습니다.",
        "- `big.py`",
        "⚠️ PR 설명의 문장 1개는 코드와 비교하지 못했습니다. "
        "모델이 답하지 않았거나 답이 코드와 맞지 않았습니다.",
        "- `로그를 남긴다.`",
    ]  # fmt: skip
    assert report.issue_lines(LinkedIssues("checked", (73,))) == [
        "✅ 이슈 #73에서 요구한 내용이 모두 들어 있습니다."
    ]
    gap = LinkedIssues("checked", (73,), (IssueGap(73, "missing", "로그가 없음"),))
    assert report.issue_lines(gap) == ["❌ 이슈 #73에서 요구한 내용이 빠져 있습니다: `로그가 없음`"]


def _fix(status: str = "ready") -> MechanicalFix:
    return MechanicalFix(status=status, targets=("v",))  # type: ignore[arg-type,call-arg]


def test_fix_lines_name_the_proposal_or_what_to_do() -> None:
    done = FixView(1, 2, "done", fix=_fix(), proposal=ProposalResult(number=900))
    assert report.fix_lines({"mechanical": done}) == [
        "수정안을 #900에 올렸습니다. 확인하고 머지해 주세요.",
        "⚠️ 수정안이 너무 커져서 위반 2건은 고치지 못했습니다.",
    ]  # fmt: skip
    assert report.fix_lines({"model": FixView(1, 0, "approval")}) == [
        "`/fix model`이라고 댓글을 남기면 수정안을 만들어 드립니다."
    ]
    assert report.fix_lines({"mechanical": FixView(1, 0, "done", fix=_fix("tests_changed"))}) == [
        "⚠️ 수정안을 만들지 못했습니다. 고치고 나니 테스트 결과가 달라졌습니다."
    ]


def _conflict(**view) -> str:
    return render_result(PASSED, HEAD, fixes={"conflict": FixView(1, 0, **view)})


def test_conflict_line_says_solved_or_which_file_is_left() -> None:
    solved = ConflictFix("ready", ("a.tsx",))
    text = _conflict(state="done", fix=solved, proposal=ProposalResult(commit="c" * 40))
    assert f"✅ 충돌 1곳을 풀어 커밋으로 올렸습니다: {'c' * 40}" in text
    failed = ConflictFix("failed", ("a.tsx",), detail="긴 까닭")
    text = _conflict(state="done", fix=failed)
    assert (
        "### ❌ 고쳐야 할 점이 1개 있습니다\n1. 충돌을 풀지 못했습니다: `a.tsx`" in text
        and "긴 까닭" not in text
    )
    assert "1. 충돌 1곳: 푸는 중" in _conflict(state="running")
    assert "/fix conflict" in _conflict(state="approval")
    assert "충돌" not in render_result(PASSED, HEAD)


def test_patch_is_shown_only_when_no_proposal_could_be_opened() -> None:
    patch = "-import sys\n+```\n"
    forked = FixView(1, 0, "done", fix=_fix(), proposal=ProposalResult(reason="포크"), patch=patch)
    text = render_result(PASSED, HEAD, fixes={"mechanical": forked})
    assert "⚠️ 수정안을 PR로 올리지 못했습니다. 포크" in text and "````diff\n-import sys" in text
    secret = ProposalResult(reason=SECRET_BLOCKED)
    blocked = FixView(1, 0, "done", fix=_fix(), proposal=secret, patch=patch)
    assert "import sys" not in render_result(PASSED, HEAD, fixes={"mechanical": blocked})


def test_carried_result_and_config_problems() -> None:
    carried = CarriedFrom(900, "model", "b" * 40, unverified=1)
    text = render_result(PASSED, HEAD, carried=carried, base=_base(problems=("설정이 깨짐",)))
    assert "수정안(#900)을 머지한 커밋이라, 수정안을 검사한 결과를 그대로 옮겼습니다." in text
    assert "⚠️ 고친 위반 1건은 도구로 다시 검사하지 못했습니다." in text
    assert (
        "### ⚠️ 직접 확인해 주세요\n- `.pipeline.yaml`이나 도구 설정에 고칠 "
        "곳이 있습니다.\n  - 설정이 깨짐" in text
    )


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
        commit, f"- 앞 PR(#3)이 머지된다고 보고 미리 검사한 결과입니다.\n\n{commit}"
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
        assert changed == {"PR이 머지되어 검사를 멈췄습니다."}
        assert len(stopped.splitlines()) == len(text.splitlines())
        assert "PR이 닫혀서 검사를 멈췄습니다." in (
            report.stopped_by_close(text, merged=False) or ""
        )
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


def _body(run: TestRun, problems: tuple[Problem, ...], **kw: object) -> str:
    return render_result(run, HEAD, since=Shown("b" * 40, 1, problems), **kw)


def test_a_problem_written_in_the_old_words_is_still_the_same_problem() -> None:
    """저장해 둔 고칠 것의 글이 지금과 달라도, 옮겨 적은 규칙과 자리가 같으면 새 문제가 아니다."""
    failed = pytest_run(1, TestReport(failed=2, total=2, failed_tests=("t::a", "t::b")))
    found = _found(_judged(1), _judged(2), violations=(_violation("R-1"), _violation("R-2")))
    old = (
        Problem("테스트|테스트 실패", "테스트 실패: `t::a`"),
        Problem(f"규칙|규칙 위반: `규칙 1`{AT}", f"규칙 위반: `규칙 1`{AT}"),
        Problem("이슈|x", "이슈 #73에서 빠진 것: `로그가 없음`"),
        Problem("충돌|x", "충돌을 풀지 못함: `a.py`"),
    )
    conflict = FixView(1, 0, "done", fix=ConflictFix("failed", ("a.py",)))
    gap = LinkedIssues("checked", (73,), (IssueGap(73, "missing", "로그가 없음"),))
    text = _body(failed, old, doc_rules=found, issues=gap, fixes={"conflict": conflict})
    new, left = text.split("### ❌ 아직 고치지 않은 점이 4개 있습니다")
    assert "### ❌ 새로 고쳐야 할 점이 1개 있습니다\n1. 규칙을 어겼습니다: `규칙 2`" in new
    assert all(t in left for t in ("테스트 2개가 실패", "`규칙 1`", "`로그가 없음`", "`a.py`"))
    assert "해결되었습니다" not in text


def test_fixed_problems_are_listed_apart() -> None:
    old = (Problem("규칙|x", f"규칙을 어겼습니다: `규칙 1`{AT}"),)
    text = _body(PASSED, old, doc_rules=_found(_judged(1)))
    title = "### ✅ 지난 커밋의 문제 1개가 해결되었습니다"
    assert f"{title}\n- 규칙을 어겼습니다: `규칙 1`{AT}" in text


def test_comments_written_before_the_wording_changed_are_also_closed() -> None:
    for line in ("진행 중 (빌드)", "환경 문제로 대기 중 (잠시 뒤 다시 시도합니다)"):
        text = report.render_progress(HEAD, "빌드").replace("지금 진행하고 있습니다: 빌드", line)
        assert line in text
        assert "PR이 머지되어 검사를 멈췄습니다." in (
            report.stopped_by_close(text, merged=True) or ""
        )
