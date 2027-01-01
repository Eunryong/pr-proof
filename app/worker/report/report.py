"""결과를 PR 코멘트용 마크다운으로 바꾼다 (docs/DESIGN.md 4.9). 판정을 새로 내지 않고 모델 값만
보인다.

고칠 것과 사람이 직접 확인할 것을 내용과 자리까지 맨 위에 모으고, 통과한 것은 하나로 접는다. 접은
것에는 확인마다 무엇을 보았는지가 있다: 돌린 테스트 파일과 테스트 이름, 지킨 규칙의 원문, PR 설명의
문장마다 확인한 곳. 모델 호출 수와 토큰은 싣지 않는다. 그것은 SQLite의 기록(`ai_calls`)에 있다.

확인마다 줄의 목록을 만든다. 줄 앞의 표시가 갈 곳을 정한다: ❌는 고칠 것, ⚠️는 직접 확인할 것, ✅는
통과한 것이다. 표시가 붙은 한 줄이 항목 하나이고, 그 아래의 목록은 그 항목의 내용이다.

규칙의 인용, 파일 경로, 테스트 이름, 도구의 메시지, 모델이 쓴 글은 모두 믿지 않는 글이라 코드
스팬이나 코드 울타리 안에만 넣는다 (app/worker/core/markdown_pure.py).
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from app.worker.config.base_config import BaseConfig
from app.worker.core.bundle_pure import CONFLICT_BUNDLE, TESTS_BUNDLE
from app.worker.core.markdown_pure import code_fence, inline_code
from app.worker.core.rule_pure import Rule
from app.worker.core.violation_pure import Violation
from app.worker.env.use_pure import EnvView, ignored_inputs_note
from app.worker.fix.conflict_pure import ConflictFix
from app.worker.fix.fix_decision_pure import Decided
from app.worker.fix.fix_pure import MechanicalFix
from app.worker.fix.merged_fix_pure import CarriedFrom
from app.worker.fix.model_fix_pure import ModelFix
from app.worker.fix.proposal_pure import SECRET_BLOCKED, ProposalResult
from app.worker.fix.test_fix_pure import TestFix
from app.worker.git.git_pure import CommitStatus
from app.worker.lang.install_pure import InstallFailureKind
from app.worker.rules.doc_rules_pure import (
    DocRules,
    Found,
    NoRuleDocs,
    NoRulesFound,
    NotRun,
    RuleChecked,
    RuleJudged,
    RuleOutcome,
    RuleUnchecked,
    outcomes_by_rule,
)
from app.worker.rules.linked_issues_pure import LinkedIssues
from app.worker.rules.pr_check_pure import WHERE_LABEL, PrChecks, PrViolation
from app.worker.rules.pr_description_pure import Mismatch, PrDescription
from app.worker.rules.rule_docs_source_pure import DocsSource
from app.worker.rules.since_pure import Problem, Shown, compare, problem
from app.worker.sandbox.docker_cli import MEMORY_LIMIT_GB
from app.worker.testing.test_run_pure import TestFile, TestRun

HEADER: Final = "### pr-proof"
OK: Final = "✅"
FAILED: Final = "❌"
UNKNOWN: Final = "⚠️"
# 한 목록에 싣는 수. 나머지는 건수만 적는다 (GitHub 코멘트 상한은 65,536자다)
MAX_LISTED: Final = 10
MAX_RULES: Final = 30
MAX_SAID: Final = 3  # PR 설명의 문장 하나에 싣는 "코드에서 확인한 것"의 수
MAX_TEXT_CHARS: Final = 300
MAX_PATCH_CHARS: Final = 6000
# GitHub 코멘트 상한 65,536자에서 앞에 붙는 숨은 표시와 진행 중 줄의 자리를 뺀 것
MAX_COMMENT_CHARS: Final = 65_000
_COMMITTED: Final = (CONFLICT_BUNDLE, TESTS_BUNDLE)  # 수정안 PR 없이 커밋으로 올리는 묶음
NO_RULES: Final = (
    "규칙 문서가 없어서 규칙은 검사하지 않았습니다. `CONTRIBUTING.md`나 `README.md`에 팀의 규칙을 "
    "적어 두면 다음부터 함께 검사합니다."
)
RERUN_HINT: Final = "`/fix`라고 댓글을 남기면 이어서 검사합니다."
# 검사가 끝나지 않은 실제 이유. 여러 단계의 종류(kind, gap)가 같은 낱말을 쓴다
_GAP: Final[Mapping[str, str]] = {
    "cap": "모델 호출 한도를 넘었습니다.",
    "token_limit": "모델의 토큰 한도를 넘었습니다.",
    "timeout": "모델의 답이 제시간에 오지 않았습니다.",
    "usage_limit": "모델 사용량 한도를 넘었습니다.",
    "budget": "모델 호출 한 번에 쓸 수 있는 비용을 넘었습니다.",
    "read_limit": "모델이 파일을 읽을 수 있는 횟수를 넘었습니다.",
    "bad_answer": "모델의 답이 정해진 형식과 달랐습니다.",
    "model_failed": "모델을 호출하다 오류가 났습니다.",
    "unreadable": "바뀐 파일을 읽지 못했습니다.",
    "tool_unavailable": "검사 도구를 준비하지 못했습니다.",
    "run_failed": "검사기를 실행하다 오류가 났습니다.",
    "no_checker": "이 규칙을 검사할 검사기가 없습니다.",
    "plan_none": "자동으로 검사할 방법이 없습니다.",
    "no_facts": "PR의 글을 불러오지 못했습니다.",
    "no_diff": "바뀐 내용이 없습니다.",
    "other_repo": "다른 저장소의 이슈만 연결되어 있습니다.",
    "undecided": "코드만으로는 판단할 수 없습니다.",
    "partial": "일부만 검사했습니다.",
    "tests": "테스트 결과가 없습니다.",
}
_FIX_FAILED: Final[Mapping[str, str]] = {
    "failed": "고친 코드가 검증을 통과하지 못했습니다.",
    "dropped": "만든 수정안이 맞지 않아 버렸습니다.",
    "refused": "모델을 실행하지 않았습니다.",
    "nothing_fixed": "적용할 수 있는 수정이 없었습니다.",
    "new_violations": "고치고 나니 원래 없던 위반이 생겼습니다.",
    "out_of_scope": "고치면 안 되는 파일까지 바뀌었습니다.",
    "secret": "비밀값으로 보이는 내용이 들어 있습니다.",
    "tests_changed": "고치고 나니 테스트 결과가 달라졌습니다.",
    "unchecked": "고친 코드를 규칙으로 다시 검사하지 못했습니다.",
    "too_big": "수정안이 너무 커졌습니다.",
    "budget": f"모델 호출 한도를 넘었습니다. {RERUN_HINT}",
}
_MISMATCH: Final[Mapping[str, str]] = {
    "unrelated": "PR과 관련 없는 수정이 들어 있습니다",
    "missing": "PR 설명에는 있지만 코드에는 없습니다",
    "different": "코드가 PR 설명과 다릅니다",
}
# 커밋에 다는 상태 (PR의 머지 화면). 결과의 상태는 `_status`가 정한다
CHECKING: Final = CommitStatus("pending", "검사 중")
QUEUED: Final = CommitStatus("pending", "검사 대기 중")
FIXING: Final = CommitStatus("pending", "고치는 중")
RETRYING: Final = CommitStatus("pending", "오류가 나서 잠시 뒤 다시 검사합니다")
NOT_CHECKED: Final = CommitStatus("error", "오류가 나서 검사를 끝내지 못했습니다")
_BLOCKING: Final = (
    "테스트",
    "규칙",
    "대상 브랜치",
    "테스트 환경",
)  # 실패하면 커밋 상태도 실패인 확인
FixState = Literal["running", "approval", "merged", "open", "rejected", "done"]


@dataclass(frozen=True)
class FixView:
    """모델 수정 묶음의 지금 상태 (4.9 "수정 결과"). 그래프가 만들고 코멘트는 그리기만 한다."""

    targets: int  # 그 묶음의 수정 대상 위반 수
    size_capped: int  # 크기 상한으로 수정안에 넣지 못한 위반 수 (11.2 D6)
    state: FixState
    number: int | None = None  # merged·open·rejected의 수정안 PR 번호
    fix: ModelFix | MechanicalFix | ConflictFix | TestFix | None = None  # state가 done일 때
    proposal: ProposalResult | None = None
    patch: str = ""  # 검증을 통과한 패치 (`fix_attempts`). 수정안 PR을 열지 못했을 때 보인다


@dataclass(frozen=True)
class Result:
    """끝난 검사의 결과 코멘트와, 같은 결과로 정한 커밋 상태."""

    body: str
    status: CommitStatus
    problems: tuple[Problem, ...] = ()  # 고칠 것


def _listed(items: Sequence[str], limit: int = MAX_LISTED) -> list[str]:
    shown = [f"- {item}" for item in items[:limit]]
    return shown + ([f"- 외 {len(items) - limit}개"] if len(items) > limit else [])


# --- 테스트 ---------------------------------------------------------------------


def run_lines(
    run: TestRun, memory_gb: float = MEMORY_LIMIT_GB, env: EnvView | None = None
) -> list[str]:
    """테스트의 결과. 모두 통과했으면 합친 수이고, 아니면 통과하지 못한 묶음마다 한 줄이다. 실패한
    테스트와 빌드 단계가 env의 base 실행에서도 실패했으면 그 옆에 적는다."""
    if run.status == "passed" or not run.units:
        return _unit_lines(run, memory_gb, env)
    lines: list[str] = []
    for unit in run.units:
        if unit.status not in ("passed", "no_tests"):
            lines += _unit_lines(unit, memory_gb, env)
    return lines


def _failed_before(env: EnvView | None) -> frozenset[str]:
    """처방을 확인할 때 base에서 실패한 테스트와 단계의 이름. 묶음이 여럿이면 앞에 묶음 이름이
    있다."""
    if env is None:
        return frozenset()
    base = env.base_run
    steps = (s.name for s in base.steps if s.exit_code != 0)
    return frozenset((*steps, *(base.report.failed_tests if base.report else ())))


def _unit_lines(run: TestRun, memory_gb: float, env: EnvView | None) -> list[str]:
    report, name = run.report, f"{inline_code(run.unit, 100)} " if run.unit else ""
    before = _failed_before(env)

    def failure(what: str, limit: int) -> str:
        known = env is not None and (f"{run.unit}: {what}" if run.unit else what) in before
        day = (
            f" ({env.base_day:%-m월 %-d일}에는 이 PR이 없는 코드에서도 실패했습니다)"
            if known
            else ""
        )
        return inline_code(what, limit) + day

    match run.status:
        case "passed":
            count = f" {run.passed_count}개" if report is not None else ""
            lines = (
                [f"{OK} {name}테스트{count}가 통과했습니다."]
                if report is None or run.passed_count
                else []
            )
            if run.flaky:
                lines.append(
                    f"{UNKNOWN} 테스트 {len(run.flaky)}개는 처음에 실패했다가 다시 돌렸을 때 "
                    "통과했습니다."
                )
                lines += _listed([inline_code(t, MAX_TEXT_CHARS) for t in run.flaky])
            return lines
        case "failed":
            failed = [t for t in (report.failed_tests if report else ()) if t not in run.flaky]
            bad = report.failed + report.errors - len(run.flaky) if report else 0
            if bad == 1 and len(failed) == 1:
                return [
                    f"{FAILED} {name}테스트가 실패했습니다: {failure(failed[0], MAX_TEXT_CHARS)}"
                ]
            count = f" {bad}개" if bad > 0 else ""
            return [f"{FAILED} {name}테스트{count}가 실패했습니다.",
                    *_listed([failure(t, MAX_TEXT_CHARS) for t in failed])]  # fmt: skip
        case "build_failed":
            steps = ", ".join(failure(s.name, 100) for s in run.failed_builds)
            return [f"{FAILED} {name}빌드가 실패했습니다{f': {steps}' if steps else '.'}"]
        case "no_tests" if run.units and all(u.scope for u in run.units):
            return [f"{OK} 이 PR이 바꾼 코드와 관련 있는 테스트가 없습니다."]
        case "no_tests":
            return [
                f"{UNKNOWN} 실행된 테스트가 없습니다. "
                "바뀐 기능이 잘 동작하는지 한번 실행해 봐 주세요."
            ]
        case "timeout":
            return [f"{FAILED} {name}테스트가 제한 시간 안에 끝나지 않았습니다."]
        case "cancelled":
            return ["새 커밋이 올라와서 검사를 멈췄습니다."]
        case "unrunnable":
            why = f"메모리 한도 {memory_gb:g}GB를 넘었습니다." if run.memory_exceeded else (
                run.unrunnable_reason or "")  # fmt: skip
            return [f"{FAILED} {name}테스트를 실행하지 못했습니다. {why}"]
        case "no_env":
            mark = UNKNOWN if run.nothing_to_run else FAILED
            return [f"{mark} 테스트를 실행하지 못했습니다. {run.unplanned}"]


def _files(run: TestRun) -> list[TestFile]:
    """테스트가 돈 파일. 봐야 할 것부터: 실패, 이 PR이 바꾼 테스트. 모두 건너뛴 파일은 넣지
    않는다."""
    changed = _changed_tests(run)
    files = [f for f in _all_files(run) if f.passed or f.failed]
    return sorted(files, key=lambda f: (not f.failed, f.path not in changed, f.path))


def _all_files(run: TestRun) -> list[TestFile]:
    return [f for u in (run.units or (run,)) if u.report is not None for f in u.report.files]


def _changed_tests(run: TestRun) -> set[str]:
    return {p for u in (run.units or (run,)) if u.scope is not None for p in u.scope.changed}


def skipped_lines(run: TestRun) -> list[str]:
    """건너뛴 테스트와 그 이유. 돌린 테스트가 있으면 접어서 끝에 싣고, 하나도 돌지 않았으면 ⚠️로
    적는다."""
    count = run.report.skipped if run.report is not None else 0
    if not count:
        return []
    groups: dict[tuple[str, str], int] = {}
    for f in _all_files(run):
        for _, why in f.skipped:
            groups[f.path, why] = groups.get((f.path, why), 0) + 1
    items = _listed([
        f"{inline_code(path, 200)} {n}개{f': {inline_code(why, MAX_TEXT_CHARS)}' if why else ''}"
        for (path, why), n in sorted(groups.items(), key=lambda kv: -kv[1])
    ])  # fmt: skip
    title = f"건너뛴 테스트 {count}개"
    if run.status == "passed" and not run.passed_count:
        return [f"{UNKNOWN} 테스트 {count}개를 모두 건너뛰어 실행된 테스트가 없습니다.", *items]
    if not items:
        return [title]
    return [f"<details><summary>{title}</summary>", "", *items, "", "</details>"]


def scope_lines(run: TestRun) -> list[str]:
    """무엇을 돌렸는지: 빌드 단계, 고른 테스트 파일, 앞선 실행의 결과를 다시 썼는지."""
    lines = []
    if run.build and run.status in ("passed", "failed", "no_tests") and not run.failed_builds:
        steps = ", ".join(inline_code(s.name, 100) for s in run.build)
        lines.append(f"{OK} 빌드가 통과했습니다: {steps}")
    units = run.units or (run,)
    scopes = [u.scope for u in units if u.scope is not None]
    files = sum(s.files for s in scopes)
    if not files:
        return lines
    if files == sum(s.total for s in scopes):
        lines.append(f"테스트 파일 {files}개를 모두 돌렸습니다.")
    else:
        lines.append(f"이 PR이 바꾼 코드와 관련 있는 테스트 파일 {files}개를 돌렸습니다. "
                     "관련 없는 테스트는 건너뛰었습니다.")  # fmt: skip
    if any(s.reused for s in scopes):
        lines[-1] += " 앞서 통과했고 그 뒤로 바뀐 것이 없는 테스트는 그때의 결과를 썼습니다."
    named = [n for u in units if u.scope and not (u.report and u.report.files)
             for n in u.scope.names]  # fmt: skip
    return lines + _listed([inline_code(n, 200) for n in named])


def file_lines(run: TestRun) -> list[str]:
    """테스트 파일마다 결과와 테스트 이름 몇 개. 나머지 파일은 `folded_lines`가 접어 싣는다."""
    changed = _changed_tests(run)
    return [line for f in _files(run)[:MAX_LISTED] for line in _file_block(f, changed)]


def _file_block(f: TestFile, changed: set[str]) -> list[str]:
    """파일 한 줄과 그 아래 테스트 이름. 표로 두지 않는다: 긴 경로와 이름은 칸 안에서 줄이 바뀌지
    않아 다른 칸이 한 글자 폭으로 눌린다."""
    counts = [(f.failed, "실패"), (f.passed, "통과")]
    mark = FAILED if f.failed else OK
    result = ", ".join(f"{len(names)}개 {word}" for names, word in counts if names)
    mine = " (이 PR이 바꾼 테스트)" if f.path in changed else ""
    names = [inline_code(n or "파일을 불러오지 못함") for n in (*f.failed, *f.passed)]
    return [f"- {mark} {inline_code(f.path, 200)} {result}{mine}",
            *(f"  {line}" for line in _listed(names, 2))]  # fmt: skip


def folded_lines(run: TestRun, room: int) -> list[str]:
    """목록에 다 싣지 못한 파일과, 돌린 테스트의 이름 전부. 접어 싣고, room자를 넘는 것은 수만
    적는다."""
    files, changed = _files(run), _changed_tests(run)
    rest = [_file_block(f, changed) for f in files[MAX_LISTED:]]
    names = [_name_lines(f) for f in files]
    total = sum(len(f.passed) + len(f.failed) for f in files)
    others = _folded(f"나머지 테스트 파일 {len(rest)}개", rest, room)
    room -= sum(len(line) + 1 for line in others)
    return others + _folded(f"돌린 테스트 이름 {total}개 모두 보기", names, room)


def _name_lines(f: TestFile) -> tuple[str, ...]:
    marked = [*((FAILED, n) for n in f.failed), *((OK, n) for n in f.passed)]
    return (f"**{inline_code(f.path, 200)}**", "",
            *(f"- {mark} {inline_code(n or '파일을 불러오지 못함')}" for mark, n in marked),
            "")  # fmt: skip


def _folded(title: str, blocks: Sequence[Sequence[str]], room: int) -> list[str]:
    """접는 블록. room자 안에 드는 앞의 blocks만 싣고 나머지는 파일 수로 적는다."""
    if not blocks:
        return []
    lines = [f"<details><summary>{title}</summary>", ""]
    room -= sum(len(line) + 1 for line in lines) + 100  # 닫는 줄과 남은 수의 자리
    kept = 0
    for block in blocks:
        room -= sum(len(line) + 1 for line in block)
        if room < 0:
            break
        lines += block
        kept += 1
    if not kept:
        return []
    if kept < len(blocks):
        lines += ["", f"코멘트에 더 적을 수 없어 파일 {len(blocks) - kept}개는 뺐습니다."]
    return [*lines, "", "</details>"]


def env_lines(view: EnvView | None) -> list[str]:
    """PR이 바꾼 의존성을 쓰지 않고 돌렸다는 안내."""
    note = ignored_inputs_note(view.use) if view is not None else None
    return [f"{UNKNOWN} {note}"] if note is not None else []


# --- 규칙 -----------------------------------------------------------------------


def dismissed(found: Found, decisions: Decided | None) -> Found:
    """도구·검사기가 잡았지만 수정 판단의 모델이 위반이 아니라고 답한 것을 뺀 결과 (4.6)."""
    if decisions is None:
        return found
    out = {d.violation_id for d in decisions.decisions
           if d.reason == "not_a_violation" and d.decided_by == "model"}  # fmt: skip
    return replace(found, violations=tuple(v for v in found.violations if v.id not in out))


def _gap_of(outcome: RuleOutcome, found: Found, pr: PrChecks | None) -> str | None:
    """규칙의 검사가 끝나지 않은 까닭의 종류. 끝났으면 None, 해당하는 변경이 없으면 "none"이다."""
    match outcome:
        case RuleChecked():
            return None
        case RuleJudged():
            if outcome.no_target:
                return "none"
            if outcome.undecided:
                return "undecided"
            if not outcome.left:
                return None
            return "partial" if outcome.left < outcome.pairs else outcome.left_kind or "cap"
        case RuleUnchecked(kind="run"):
            verdict = next((r.verdict for r in found.runs if r.rule_id == outcome.rule.id), "tests")
            return {"kept": None, "broken": None, "left": "model_failed"}.get(verdict, verdict)
        case RuleUnchecked(kind="pr"):
            result = (
                next((r for r in pr.results if r.rule.id == outcome.rule.id), None) if pr else None
            )
            if result is None:
                return "no_facts"
            if result.status == "not_applicable":
                return "none"
            if result.status == "checked":
                return "partial" if result.partial else None
            return result.kind or "no_facts"
        case _:
            return outcome.kind


def rule_lines(
    result: DocRules | None, pr: PrChecks | None = None, decisions: Decided | None = None
) -> list[str]:
    """규칙의 결과: 어긴 규칙과 그 자리, 사람이 직접 볼 규칙과 이유, 통과한 규칙."""
    if result is None:
        return []
    lines = _source_lines(result.source)
    match result:
        case NotRun(reason=reason):
            return [
                f"{UNKNOWN} 규칙을 검사하다 오류가 났습니다: {inline_code(reason, MAX_TEXT_CHARS)}",
                *lines,
            ]
        case NoRuleDocs(unread=unread) if unread:
            docs = [inline_code(d.path, 200) for d in unread]
            return [f"{UNKNOWN} 규칙 문서를 읽지 못했습니다.", *_listed(docs), *lines]
        case NoRuleDocs() | NoRulesFound():
            return [NO_RULES, *lines]
        case Found():
            return _found_lines(dismissed(result, decisions), pr) + lines


def _found_lines(found: Found, pr: PrChecks | None) -> list[str]:
    places = _broken_places(found, pr)
    rules = {o.rule.id: o.rule for o in found.outcomes}
    passed: list[str] = []
    unrelated: list[str] = []
    missed: list[str] = []
    for outcome in found.outcomes:
        gap, rule = _gap_of(outcome, found, pr), _rule_line(outcome.rule)
        if gap == "none":
            unrelated.append(rule)
        elif outcome.rule.id in places:
            continue
        elif gap is None:
            passed.append(rule)
        else:
            said = _gap_detail(outcome, found, pr)
            why = _GAP.get(gap, "이전 검사의 결과입니다.")
            if gap == "partial" and isinstance(outcome, RuleJudged):
                gap = outcome.left_kind or "cap"
                why += f" {_GAP.get(gap, gap)}"
            if said:
                why += f" {inline_code(said, MAX_TEXT_CHARS)}"
            missed += [
                f"{UNKNOWN} 이 규칙은 끝까지 검사하지 못했습니다: {rule}",
                f"- {why}{f' {RERUN_HINT}' if gap == 'cap' else ''}",
            ]
    lines: list[str] = []
    for rule_id, (text, where) in places.items():
        rule = rules.get(rule_id)
        said = _rule_line(rule) if rule else inline_code(text, MAX_TEXT_CHARS)
        lines += [f"{FAILED} 규칙을 어겼습니다: {said}", *_listed(where)]
    lines += missed
    if passed:
        lines += [f"{OK} 규칙 {len(passed)}개를 지켰습니다.", *_listed(passed, MAX_RULES)]
    if len(unrelated) == len(found.outcomes):
        lines.append(f"{OK} 이 PR과 관련 있는 규칙이 없습니다.")
    if unrelated:
        lines += [f"<details><summary>이 PR과 관련 없는 규칙 {len(unrelated)}개</summary>",
                  "", *_listed(unrelated, MAX_RULES), "", "</details>"]  # fmt: skip
    if found.sections:
        lines.append(
            f"{UNKNOWN} 규칙 문서가 커서 관련 있는 부분 {len(found.sections)}곳만 읽었습니다."
        )
    if found.note:
        lines.append(f"{UNKNOWN} 규칙 문서를 읽지 못해 도구 설정에 적힌 규칙만 검사했습니다.")
    return lines


def _rule_line(rule: Rule) -> str:
    """규칙의 원문과 적힌 곳."""
    where = inline_code(rule.source.file, 200)
    if rule.source.section:
        where += f"의 {inline_code(rule.source.section, 100)}"
    return f"{inline_code(rule.text, MAX_TEXT_CHARS)} ({where})"


def _gap_detail(outcome: RuleOutcome, found: Found, pr: PrChecks | None) -> str:
    """검사가 끝나지 않은 까닭으로 모델이 쓴 글. 호출이나 도구의 실패는 종류만으로 충분해 비운다."""
    match outcome:
        case RuleJudged():
            return outcome.undecided_why if outcome.undecided else ""
        case RuleUnchecked(kind="run"):
            for run in found.runs:
                if run.rule_id == outcome.rule.id and run.verdict == "undecided":
                    return run.why
        case RuleUnchecked(kind="pr"):
            for r in pr.results if pr is not None else ():
                if r.rule.id == outcome.rule.id:
                    return r.partial or (r.reason if r.kind == "plan_none" else "")
    return ""


def _broken_places(found: Found, pr: PrChecks | None) -> dict[str, tuple[str, list[str]]]:
    """{어긴 규칙의 id: (규칙의 글, 어긴 자리들)}."""
    out: dict[str, tuple[str, list[str]]] = {}
    by_rule, texts = outcomes_by_rule(found), {o.rule.id: o.rule.text for o in found.outcomes}
    for v in found.violations:
        rule = by_rule[v.rule_id].rule
        out.setdefault(rule.id, (rule.text, []))[1].append(_place(v))
    for run in found.runs:
        if run.verdict == "broken":
            out.setdefault(run.rule_id, (texts.get(run.rule_id, run.rule_id), []))[1].append(
                inline_code(run.why, MAX_TEXT_CHARS)
            )
    for r in pr.results if pr is not None else ():
        where = [_pr_place(v) for v in pr.violations if v.rule_id == r.rule.id] if pr else []
        if where:
            out[r.rule.id] = (r.rule.text, where)
    return out


def _place(v: Violation) -> str:
    if v.unit == "file":
        return inline_code(v.file, 200)
    where = inline_code(f"{v.file}:{v.line}", 200)
    # 도구 설정의 규칙은 글이 "설정대로 통과한다" 하나라, 무엇이 틀렸는지는 도구의 메시지에만 있다
    return f"{where} {inline_code(v.message, MAX_TEXT_CHARS)}" if v.rule_id == v.code else where


def _pr_place(v: PrViolation) -> str:
    where = f"커밋 `{v.sha[:7]}`" if v.where == "commit" else WHERE_LABEL[v.where]
    return f"{where} {inline_code(v.quote, MAX_TEXT_CHARS)}" if v.quote else where


def _source_lines(source: DocsSource | None) -> list[str]:
    """PR이 규칙 문서를 고쳤다는 한 줄. 어느 쪽 문서의 규칙으로 확인했는지가 결과를 바꾼다 (4.3)."""
    if source is None:
        return []
    whose = "바뀌기 전" if source.read_from == "base" else "바뀐"
    gone = f" 머지하면 규칙 {len(source.removed)}개가 없어집니다." if source.removed else ""
    return [f"{UNKNOWN} 이 PR에서 규칙 문서가 바뀌었습니다. "
            f"{whose} 문서를 기준으로 검사했습니다. "
            f"바뀐 규칙이 맞는지 봐 주세요.{gone}",
            *_listed([inline_code(c.text, MAX_TEXT_CHARS) for c in source.removed])]  # fmt: skip


# --- PR 설명과 이슈 ---------------------------------------------------------------


def _why(*gaps: str) -> str:
    return " ".join(_GAP.get(g, "알 수 없는 오류가 났습니다.") for g in gaps)


def _unread(d: PrDescription | LinkedIssues) -> list[str]:
    """모델이 읽지 않은 바뀐 파일의 이름과 실제 이유."""
    if not d.left:
        return []
    return [f"{UNKNOWN} 바뀐 파일 {d.files}개 가운데 {len(d.left)}개는 읽지 못했습니다. "
            f"{_why(*d.left_gaps)}",
            *_listed([inline_code(p, 200) for p in d.left])]  # fmt: skip


def description_lines(d: PrDescription | None, *, since: bool = False) -> list[str]:
    """since면 지난 커밋에서 확인한 문장은 수만 적는다."""
    if d is None:
        return []
    if d.status == "empty":
        return [f"{UNKNOWN} PR 설명이 비어 있습니다. 무엇을 왜 바꿨는지 적어 주세요."]
    if d.status == "unchecked":
        return [f"{UNKNOWN} PR 설명을 코드와 비교하지 못했습니다. {_why(d.gap)}"]
    unseen = _unread(d)
    if d.missing_gap:
        unseen.append(
            f"{UNKNOWN} PR 설명에 적힌 내용이 코드에 빠져 있는지는 검사하지 못했습니다. "
            f"{_why(d.missing_gap)}"
        )
    if d.unanswered:
        why = (
            _why(d.missing_gap)
            if d.missing_gap
            else "모델이 답하지 않았거나 답이 코드와 맞지 않았습니다."
        )
        unseen += [f"{UNKNOWN} PR 설명의 문장 {len(d.unanswered)}개는 코드와 비교하지 못했습니다. "
                   f"{why}",
                   *_listed([inline_code(s, MAX_TEXT_CHARS) for s in d.unanswered])]  # fmt: skip
    skip = d.carried if since else ()
    checked = _matched_lines(d, skip)
    if since and d.carried:
        unseen.append(f"앞 커밋에서 확인한 PR 설명의 문장 {len(d.carried)}개는 그대로입니다.")
    if not d.items:
        if not checked:
            return unseen or [
                f"{UNKNOWN} PR 설명에 무엇을 바꿨는지가 적혀 있지 않아 코드와 비교하지 못했습니다."
            ]
        return [*_matched_block(checked, d, skip), *unseen]
    items = []
    for m in d.items:
        where = f" ({inline_code(f'{m.file}:{m.line}', 200)})" if m.file else ""
        items.append(
            f"{FAILED} {_MISMATCH[m.kind]}: {inline_code(m.summary, MAX_TEXT_CHARS)}{where}"
        )
    return [*items, *_matched_block(checked, d, skip), *unseen]


def _matched_block(checked: Sequence[str], d: PrDescription, skip: Sequence[int]) -> list[str]:
    count = len({m.sentence for m in d.matched} - set(skip))
    return [f"{OK} PR 설명의 문장 {count}개가 코드와 일치합니다.", *checked] if checked else []


def _matched_lines(d: PrDescription, skip: Sequence[int]) -> list[str]:
    """설명의 문장마다 코드에서 확인한 것과 그 자리. skip의 문장은 뺀다."""
    groups: dict[int, list[Mismatch]] = {}
    for m in d.matched:
        if m.sentence not in skip:
            groups.setdefault(m.sentence, []).append(m)
    lines = []
    for found in list(groups.values())[:MAX_RULES]:
        said = list(dict.fromkeys(inline_code(m.summary, MAX_TEXT_CHARS) for m in found))
        places = dict.fromkeys(f"{m.file}:{m.line}" if m.line else m.file for m in found)
        pointed = {m.file for m in found}
        files = [*places, *dict.fromkeys(f for m in found for f in m.files if f not in pointed)]
        lines += [
            f"- {OK} {inline_code(found[0].claim, MAX_TEXT_CHARS)}",
            *(f"  - 코드에서 확인한 것: {s}" for s in said[:MAX_SAID]),
            "  - 바뀐 파일",
            *(f"    {line}" for line in _listed([inline_code(p, 200) for p in files])),
        ]
    if len(groups) > MAX_RULES:
        lines.append(f"- 외 {len(groups) - MAX_RULES}개")
    return lines


def issue_lines(d: LinkedIssues | None) -> list[str]:
    """연결된 이슈의 결과. 연결된 이슈가 없으면 줄도 없다."""
    if d is None or d.status == "none":
        return []
    if d.status == "unchecked":
        why = "이슈를 불러오지 못했습니다." if d.gap == "unreadable" else _why(d.gap)
        return [f"{UNKNOWN} 연결된 이슈를 확인하지 못했습니다. {why}"]
    names, unseen = ", ".join(f"#{n}" for n in d.issues), _unread(d)
    if not d.missing:
        return [f"{OK} 이슈 {names}에서 요구한 내용이 모두 들어 있습니다.", *unseen]
    items = [f"{FAILED} 이슈 #{g.issue}에서 요구한 내용이 빠져 있습니다: "
             f"{inline_code(g.summary, MAX_TEXT_CHARS)}"
             for g in d.missing]  # fmt: skip
    return [*items, *unseen]


# --- 수정안 ---------------------------------------------------------------------


def conflict_lines(view: FixView | None) -> list[str]:
    """대상 브랜치와의 충돌 (4.12). 충돌이 없으면 싣지 않는다."""
    if view is None:
        return []
    fix, proposal = view.fix, view.proposal
    if view.state == "approval":
        return [
            f"{FAILED} 대상 브랜치와 {view.targets}곳이 충돌합니다. "
            f"`/fix {CONFLICT_BUNDLE}`라고 댓글을 남기면 풀어 드립니다."
        ]
    if not isinstance(fix, ConflictFix):
        return [f"{FAILED} 충돌 {view.targets}곳: 푸는 중"]
    if not fix.ready:
        files = ", ".join(inline_code(f, MAX_TEXT_CHARS) for f in fix.files[:MAX_LISTED])
        hint = f". {_FIX_FAILED['budget']}" if fix.status == "budget" else ""
        if fix.cause:
            return [
                f"{FAILED} 충돌을 풀었지만 빌드나 테스트를 통과하지 못해 올리지 않았습니다.",
                f"- 원인: {inline_code(fix.cause, MAX_TEXT_CHARS)}",
            ]
        return [f"{FAILED} 충돌을 풀지 못했습니다: {files}{hint}"]
    if proposal is None:
        return [f"{FAILED} 충돌 {view.targets}곳: 푸는 중"]
    if proposal.commit:
        return [f"{OK} 충돌 {view.targets}곳을 풀어 커밋으로 올렸습니다: {proposal.commit}"]
    return [f"{FAILED} 충돌은 풀었지만 커밋을 올리지 못했습니다. {_undelivered(proposal)}"]


def landed_lines(landed: tuple[int, str] | None) -> list[str]:
    """PR의 대상 브랜치가 이미 머지된 PR의 브랜치일 때 (4.15 "쌓인 PR")."""
    if landed is None:
        return []
    number, into = landed
    name = inline_code(into, MAX_TEXT_CHARS)
    return [f"{FAILED} 이 PR의 대상 브랜치를 바꿔 주세요: {name}. 지금 대상은 이미 머지된 "
            f"#{number}의 브랜치여서, 이대로 머지하면 {name}에 반영되지 않습니다."]  # fmt: skip


def test_fix_lines(view: FixView | None) -> list[str]:
    """실패한 테스트를 고친 결과 (4.13). 끝내 고치지 못했으면 원인을 적는다."""
    if view is None:
        return []
    fix, proposal = view.fix, view.proposal
    if view.state == "approval":
        return [f"`/fix {TESTS_BUNDLE}`라고 댓글을 남기면 고쳐 드립니다."]
    if not isinstance(fix, TestFix):
        return ["원인을 찾아 고치고 있습니다."]
    cause = f"원인: {inline_code(fix.cause, MAX_TEXT_CHARS)}" if fix.cause else ""
    if fix.ready:
        if proposal is None:
            return ["고친 커밋을 올리고 있습니다."]
        if proposal.commit:
            return [f"{OK} 실패한 테스트를 고쳐 커밋으로 올렸습니다: {proposal.commit}", cause]
        return [f"{FAILED} 고쳤지만 커밋을 올리지 못했습니다. {_undelivered(proposal)}", cause]
    if fix.status == "stacked":
        return [f"{FAILED} 이 PR만으로는 통과하지 못하지만, 뒤에 이어지는 #{fix.above}까지 합치면 "
                f"통과합니다. #{fix.above}까지 함께 머지해 주세요."]  # fmt: skip
    if not fix.tries:
        why = (
            _FIX_FAILED["budget"]
            if fix.status == "budget"
            else inline_code(fix.detail, MAX_TEXT_CHARS)
        )
        return [f"{FAILED} 고치지 못했습니다. {why}"]
    lines = [f"{FAILED} {fix.attempts}번 고쳐 봤지만 통과하지 못했습니다."]
    if cause:
        lines.append(cause)
    if fix.left and fix.left != fix.failed:
        lines += [
            "마지막까지 실패한 항목은 다음과 같습니다.",
            *_listed([inline_code(t, MAX_TEXT_CHARS) for t in fix.left]),
        ]
    return lines


def fix_lines(fixes: Mapping[str, FixView]) -> list[str]:
    lines: list[str] = []
    for bundle, view in fixes.items():
        lines += _fix_line(bundle, view)
        if view.size_capped:
            lines.append(
                f"{UNKNOWN} 수정안이 너무 커져서 위반 {view.size_capped}건은 고치지 못했습니다."
            )
    return lines


def _fix_line(bundle: str, view: FixView) -> list[str]:
    match view.state:
        case "running":
            return ["수정안을 만들고 있습니다."]
        case "approval":
            return [f"`/fix {bundle}`이라고 댓글을 남기면 수정안을 만들어 드립니다."]
        case "open":
            return [f"수정안을 #{view.number}에 올렸습니다. 확인하고 머지해 주세요."]
        case "merged":
            return [f"수정안(#{view.number})이 머지되었습니다."]
        case "rejected":
            return [f"수정안(#{view.number})이 닫혀서 다시 만들지 않습니다."]
        case "done":
            return _done_line(view)


def _done_line(view: FixView) -> list[str]:
    fix, proposal = view.fix, view.proposal
    if fix is None:
        return []
    if not fix.ready:
        return [f"{UNKNOWN} 수정안을 만들지 못했습니다. {_FIX_FAILED.get(fix.status, fix.status)}"]
    if proposal is None:
        return []
    if proposal.number is not None:
        return [f"수정안을 #{proposal.number}에 올렸습니다. 확인하고 머지해 주세요."]
    return [
        f"{UNKNOWN} 수정안을 PR로 올리지 못했습니다. {_undelivered(proposal)}",
        *_patch(view, proposal),
    ]


def _undelivered(proposal: ProposalResult) -> str:
    """고친 것을 올리지 못한 이유."""
    if proposal.secret_blocked:
        where = proposal.reason.removeprefix(SECRET_BLOCKED)
        return f"비밀값으로 보이는 내용이 들어 있습니다{where}."
    return proposal.reason


def _patch(view: FixView, proposal: ProposalResult) -> list[str]:
    """수정안 PR을 열지 못했을 때만 검증을 통과한 패치를 접어 보인다. 비밀값이면 싣지 않는다."""
    if proposal.secret_blocked or not view.patch:
        return []
    patch = view.patch
    if len(patch) > MAX_PATCH_CHARS:
        patch = patch[:MAX_PATCH_CHARS] + "\n… (생략)"
    fence = code_fence(patch)
    return ["", "<details><summary>수정 내용</summary>", "", f"{fence}diff", patch, fence, "",
            "</details>", ""]  # fmt: skip


# --- PR 코멘트 전체 -------------------------------------------------------------


def _comment(head_sha: str, *parts: Sequence[str]) -> str:
    """확인마다의 줄들을 빈 줄로 나눠 한 코멘트로."""
    blocks = ["\n".join(_spaced(part)) for part in parts if part]
    return "\n\n".join([HEADER, *blocks, f"<sub>커밋 `{head_sha[:7]}`</sub>"]) + "\n"


_LIST_LINE: Final = re.compile(r"\s*(- |\d+\. |```)")


def _spaced(lines: Sequence[str]) -> list[str]:
    """목록이 아닌 줄 앞에 빈 줄을 둔다. 없으면 GitHub이 앞줄에 이어 붙인다."""
    out: list[str] = []
    fenced = False
    for line in lines:
        if line and out and out[-1] and not fenced and not _LIST_LINE.match(line):
            out.append("")
        fenced = fenced or line.startswith("<details>")
        fenced = fenced and line != "</details>"
        out.append(line)
    return out


@dataclass(frozen=True)
class _Block:
    """확인의 결과에서 표시가 붙은 한 줄과 그 아래의 내용. 표시가 없는 줄은 mark가 ""다."""

    mark: str
    title: str
    details: tuple[str, ...] = ()

    def lines(self) -> list[str]:
        return [f"{self.mark} {self.title}" if self.mark else self.title, *self.details]


def _blocks(lines: Sequence[str]) -> list[_Block]:
    """줄의 목록을 항목으로 나눈다. 접은 블록은 통째로 표시 없는 항목 하나다."""
    out: list[_Block] = []
    folded = False
    for line in lines:
        if out and (folded or line.lstrip().startswith("- ")):
            out[-1] = replace(out[-1], details=(*out[-1].details, line))
            folded = folded and line != "</details>"
        elif line:
            mark = next((m for m in (OK, FAILED, UNKNOWN) if line.startswith(f"{m} ")), "")
            out.append(_Block(mark, line.removeprefix(f"{mark} ") if mark else line))
            folded = line.startswith("<details>")
    return out


def _with_test_fix(ran: list[_Block], test_fix: Sequence[str]) -> list[_Block]:
    """실패한 테스트를 고치려 한 결과를 그 실패 아래에 붙인다."""
    if not ran or not test_fix:
        return [*ran, *_blocks(test_fix)]
    tried = _blocks(test_fix)
    notes = [line for b in tried for line in (f"- {b.title}", *(f"  {d}" for d in b.details))]
    at = max((i for i, b in enumerate(ran) if b.mark == FAILED), default=len(ran) - 1)
    mark = FAILED if any(b.mark == FAILED for b in tried) else ran[at].mark
    joined = replace(ran[at], mark=mark, details=(*ran[at].details, *notes))
    return [*ran[:at], joined, *ran[at + 1 :]]


def _items(title: str, blocks: Sequence[_Block], *, numbered: bool = False) -> list[str]:
    """고칠 것이나 직접 확인할 것의 목록."""
    if not blocks:
        return []
    lines = [f"### {title}"]
    for n, block in enumerate(blocks[:MAX_RULES], 1):
        bullet = f"{n}. " if numbered else "- "
        lines += [bullet + block.title, *(" " * len(bullet) + d for d in block.details)]
    if len(blocks) > MAX_RULES:
        lines += ["", f"외 {len(blocks) - MAX_RULES}개"]
    return lines


_COUNTED: Final = re.compile(
    r"(.+?) (\d+)개(?:가 통과했습니다|를 지켰습니다|가 코드와 일치합니다)\."
)


def _since_line(since: Shown) -> list[str]:
    if not since.files:
        return [f"`{since.sha[:7]}` 뒤로 이 PR이 바꾼 파일이 없어 빌드와 테스트만 다시 돌렸습니다."]
    return [f"`{since.sha[:7]}` 뒤로 바뀐 파일 {since.files}개를 검사했습니다."]


def _against(since: Shown, bad: Sequence[_Block], found: Sequence[Problem]) -> list[str]:
    """고칠 것을 지난 검사와 견주어 새로 나온 것, 아직 남은 것, 고쳐진 것으로 나눈다."""
    seen = compare(since.problems, found)
    lists = [
        _items(
            f"{FAILED} 새로 고쳐야 할 점이 {len(seen.new)}개 있습니다",
            [bad[i] for i in seen.new],
            numbered=True,
        ),
        _items(
            f"{FAILED} 아직 고치지 않은 점이 {len(seen.left)}개 있습니다",
            [bad[i] for i in seen.left],
            numbered=True,
        ),
        _items(
            f"{OK} 지난 커밋의 문제 {len(seen.fixed)}개가 해결되었습니다",
            [_Block(OK, p.title) for p in seen.fixed],
        ),
    ]
    return [line for found in lists if found for line in ("", *found)][1:]


def _passed_line(run: TestRun, checks: Mapping[str, Sequence[_Block]]) -> str:
    """접은 것의 제목: 통과한 확인과 그 수. 수가 없는 것은 확인의 이름이고, 볼 것이 없던 확인은
    뺀다."""
    names = []
    if run.status != "passed" and run.passed_count:
        names.append(f"테스트 {run.passed_count:,}개")
    for name, blocks in checks.items():
        for block in blocks:
            if block.mark != OK or block.title.endswith("없습니다."):
                continue
            found = _COUNTED.fullmatch(block.title)
            names.append(f"{found[1]} {int(found[2]):,}개" if found else name)
    return f"{OK} 통과한 항목: {', '.join(names)}" if names else "검사한 내용 자세히 보기"


def _passed(title: str, sections: Mapping[str, Sequence[str]]) -> list[str]:
    """통과한 것 전부를 접은 블록. 펼치면 확인마다 절 하나다."""
    shown = [line for name, lines in sections.items() if lines
             for line in ("", f"#### {name}", "", *_spaced(lines))]  # fmt: skip
    return [f"<details><summary>{title}</summary>", *shown, "", "</details>"] if shown else []


def _having(checks: Mapping[str, Sequence[str]], mark: str) -> list[str]:
    """그 표시가 붙은 줄이 있는 확인의 이름."""
    return [n for n, lines in checks.items() if any(x.startswith(mark) for x in lines)]


def _status(checks: Mapping[str, Sequence[str]]) -> CommitStatus:
    """테스트나 규칙이 실패했으면 실패, 아니면 통과다. 통과여도 사람이 볼 것의 이름을 적는다."""
    bad, unsure = _having(checks, FAILED), _having(checks, UNKNOWN)
    said = [f"고쳐야 할 항목: {', '.join(bad)}"] if bad else []
    said += [f"직접 확인할 항목: {', '.join(unsure)}"] if unsure else []
    failed = any(name in _BLOCKING for name in bad)
    return CommitStatus("failure" if failed else "success", ". ".join(said) or "모두 통과했습니다")


def _config_lines(base: BaseConfig | None) -> list[str]:
    return (
        [
            f"{UNKNOWN} `.pipeline.yaml`이나 도구 설정에 고칠 곳이 있습니다.",
            *(f"- {p}" for p in base.problems),
        ]
        if base and base.problems
        else []
    )


def carried_lines(carried: CarriedFrom | None) -> list[str]:
    """수정안을 머지한 커밋이라 다시 검사하지 않고 결과를 옮겨 적었다는 안내 (4.9)."""
    if carried is None:
        return []
    lines = [
        f"수정안(#{carried.number})을 머지한 커밋이라, 수정안을 검사한 결과를 그대로 옮겼습니다."
    ]
    if carried.unverified:
        lines.append(
            f"{UNKNOWN} 고친 위반 {carried.unverified}건은 도구로 다시 검사하지 못했습니다."
        )
    return lines


def render_result(
    run: TestRun,
    head_sha: str,
    *,
    base: BaseConfig | None = None,
    doc_rules: DocRules | None = None,
    decisions: Decided | None = None,
    fixes: Mapping[str, FixView] | None = None,
    pr: PrChecks | None = None,
    carried: CarriedFrom | None = None,
    description: PrDescription | None = None,
    issues: LinkedIssues | None = None,
    env: EnvView | None = None,
    since: Shown | None = None,
    landed: tuple[int, str] | None = None,
    env_gap: str = "",
) -> Result:
    """결과 코멘트와 커밋 상태. fixes는 묶음마다 수정했으면 그 결과, 아니면 대기나 진행 중이다.
    since가 있으면 그 커밋의 검사와 견주어 달라진 것을 적는다. env_gap은 환경을
    PR에 맞추지 못한 이유다."""
    views = fixes or {}
    ran = run_lines(run, base.memory_gb if base else MEMORY_LIMIT_GB, env)
    skipped = skipped_lines(run)
    test_fix, conflict = test_fix_lines(views.get(TESTS_BUNDLE)), conflict_lines(
        views.get(CONFLICT_BUNDLE))  # fmt: skip
    environment, rules = env_lines(env), rule_lines(doc_rules, pr, decisions)
    said = description_lines(description, since=since is not None)
    issue = issue_lines(issues)
    proposals = fix_lines({b: v for b, v in views.items() if b not in _COMMITTED})
    fixed = any(line.startswith(OK) for line in test_fix)
    checks = {
        "테스트": test_fix if fixed else [*ran, *skipped, *environment, *test_fix],
        "규칙": rules, "PR 설명": said, "이슈": issue, "충돌": conflict,
        "대상 브랜치": landed_lines(landed),
        "테스트 환경": [f"{FAILED} {env_gap}"] if env_gap else [],
        "설정": _config_lines(base),
    }  # fmt: skip
    blocks = {name: _blocks(lines) for name, lines in checks.items()}
    blocks["테스트"] = [] if fixed else [
        *_with_test_fix(_blocks(ran), test_fix), *_blocks([*environment, *skipped])
    ]  # fmt: skip
    every = [b for found in blocks.values() for b in found]
    bad, unsure = ([b for b in every if b.mark == m] for m in (FAILED, UNKNOWN))
    problems = tuple(
        problem(name, b.title) for name, found in blocks.items() for b in found if b.mark == FAILED
    )
    # 표시도 없고 접을 것도 아닌 줄(규칙 문서가 없음 등)은 접지 않고 보인다
    notes = [line for b in every if not b.mark and not _is_aside(b) for line in b.lines()]
    good = {name: [line for b in found if b.mark == OK for line in b.lines()]
            for name, found in blocks.items()}  # fmt: skip
    aside = {name: [line for b in found if _is_aside(b) for line in b.lines()]
             for name, found in blocks.items()}  # fmt: skip

    all_passed = not bad and not unsure and bool(_having(checks, OK))

    def body(folded: Sequence[str]) -> str:
        ran_files = {"테스트": [*scope_lines(run), *file_lines(run), *folded]}
        checked = {n: [*good[n], *ran_files.get(n, ()), *aside[n]] for n in blocks}
        return _comment(
            head_sha,
            _since_line(since) if since is not None else [],
            [f"**{OK} 모두 통과했습니다**"] if all_passed else [],
            _items(f"{FAILED} 고쳐야 할 점이 {len(bad)}개 있습니다", bad, numbered=True)
            if since is None
            else _against(since, bad, problems),
            [*notes, *(test_fix if fixed else ()), *proposals],
            _items(f"{UNKNOWN} 직접 확인해 주세요", unsure),
            carried_lines(carried),
            _passed(_passed_line(run, blocks), checked),
        )

    # 새 커밋의 코멘트에는 돌린 테스트의 이름을 모두 싣지 않는다
    names = folded_lines(run, MAX_COMMENT_CHARS - len(body(()))) if since is None else []
    return Result(body(names), _status(checks), problems)


def _is_aside(block: _Block) -> bool:
    """통과한 것과 같이 접는 줄: 이미 접은 블록, 이유를 모르는 건너뛴 테스트의 수, 옮겨 온 확인의
    수."""
    return block.title.startswith(("<details>", "건너뛴 테스트 ", "앞 커밋에서 확인한 "))


def install_failure_reason(kind: InstallFailureKind, packages: Sequence[str] = ()) -> str:
    if kind == "source_only" and packages:
        names = ", ".join(inline_code(p, 100) for p in packages[:MAX_LISTED])
        return f"패키지를 설치하지 못했습니다. 바로 설치할 수 있는 파일(wheel)이 없습니다: {names}"
    if kind == "disallowed":
        return (
            "패키지를 설치하지 못했습니다. "
            "의존성 파일에 바로 설치할 수 있는 파일(wheel)이 없는 줄이 "
            "있습니다."
        )
    return "패키지를 설치하지 못했습니다."


def _working(step: str) -> str:
    return f"지금 진행하고 있습니다: {step}"


def render_progress(head_sha: str, step: str) -> str:
    return _comment(head_sha, [_working(step)])


def with_progress(result: str, step: str) -> str:
    """결과 코멘트의 끝(커밋 줄 앞)에 지금 하는 일을 붙인다."""
    body, mark, commit = result.rpartition("<sub>커밋 ")
    return f"{body}{_working(step)}\n\n{mark}{commit}"


# 끝나지 않은 검사가 코멘트에 남기는 줄 (`render_progress`, `with_progress`, `render_waiting`,
# 다시 할 시도가 남은 `render_environment_wait`·`render_pipeline_error`)
_UNFINISHED: Final = re.compile(
    r"지금 진행하고 있습니다: .+|.+의 검사가 끝나면 이어서 검사하겠습니다\."
    r"|.+ 잠시 뒤 다시 시도하겠습니다\."
    # 이 글로 바뀌기 전에 단 코멘트
    r"|진행 중 \(.+\)|대기 중: .+|(환경 문제|파이프라인 오류)로 대기 중 .+"
)


def stopped_by_close(body: str, *, merged: bool) -> str | None:
    """닫힌 PR의 결과 코멘트에서 끝나지 않은 검사의 줄을 검사를 중단했다는 글로 바꾼다. 앞에 적은
    결과는 그대로 둔다. 끝난 검사의 코멘트면 None.

    그 줄은 커밋 줄과 미리 한 검사의 목록(`ahead.AheadGitHub`)을 뺀 마지막 줄이다. 그 위는 보지
    않는다. 결과에 옮겨 적은 PR의 글이 같은 모양일 수 있다."""
    lines = body.splitlines()
    for at in range(len(lines) - 1, -1, -1):
        if not lines[at] or lines[at].startswith(("- ", "<sub>커밋 ")):
            continue
        if not _UNFINISHED.fullmatch(lines[at]):
            return None
        lines[at] = f"PR이 {'머지되어' if merged else '닫혀서'} 검사를 멈췄습니다."
        return "\n".join(lines) + "\n"
    return None


def closed_status(*, merged: bool) -> CommitStatus:
    return CommitStatus("error", f"PR이 {'머지되어' if merged else '닫혀서'} 검사를 멈췄습니다")


def waiting_status(first: int) -> CommitStatus:
    return CommitStatus("pending", f"같은 파일을 바꾸는 #{first}의 검사를 기다리고 있습니다")


def render_waiting(head_sha: str, first: int) -> str:
    """같은 갈래의 앞 PR을 기다린다 (4.15)."""
    return _comment(
        head_sha, [f"같은 파일을 바꾸는 #{first}의 검사가 끝나면 이어서 검사하겠습니다."]
    )


def render_environment_wait(head_sha: str, *, final: bool) -> str:
    """환경 오류. 실패처럼 보이는 표시를 남기지 않는다 (DESIGN.md F9)."""
    if final:
        return _comment(
            head_sha,
            ["검사 환경에 문제가 생겨 검사하지 못했습니다. 다음 커밋에서 다시 검사하겠습니다."],
        )
    return _comment(head_sha, ["검사 환경에 문제가 생겼습니다. 잠시 뒤 다시 시도하겠습니다."])


def render_pipeline_error(head_sha: str, *, final: bool) -> str:
    """환경 오류가 아닌 예외(파이프라인 버그, 작업 시간 초과). PR 코드 탓으로 보이지 않게 쓴다."""
    if final:
        return _comment(
            head_sha,
            ["pr-proof에 오류가 나서 검사하지 못했습니다. 다음 커밋에서 다시 검사하겠습니다."],
        )
    return _comment(head_sha, ["pr-proof에 오류가 났습니다. 잠시 뒤 다시 시도하겠습니다."])
