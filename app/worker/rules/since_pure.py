"""새 커밋의 검사가 볼 것 (docs/DESIGN.md 4.5 "새 커밋의 검사", pr-proof#215): 지난번에 끝까지
검사한 커밋의 결과, 그 뒤로 이 PR이 바꾼 것, 지난 결과와 견준 이번 결과. 데이터와 계산만 한다."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from app.worker.core.diff_pure import added_lines
from app.worker.core.violation_pure import Violation
from app.worker.rules.doc_rules_pure import DocRules, Found, RuleJudged
from app.worker.rules.linked_issues_pure import LinkedIssues
from app.worker.rules.pr_description_pure import PrDescription

Lines = Mapping[str, frozenset[int]]  # 파일 → 줄 번호


# --- 지난 검사 ---


@dataclass(frozen=True)
class Problem:
    """결과 코멘트의 고칠 것 하나. key는 줄 번호와 개수를 뺀 글이고 같은 것인지 가리는 데 쓴다."""

    key: str
    title: str


_LINE_NO: Final = re.compile(r"(?<=:)\d+(?=`)")
_COUNT: Final = re.compile(r" \d+개")


def problem(section: str, title: str) -> Problem:
    """테스트는 실패한 테스트의 이름이 바뀌어도 같은 고칠 것이다."""
    same = _LINE_NO.sub("", title)
    if section == "테스트":
        same = _COUNT.sub("", same).partition(":")[0]
    return Problem(f"{section}|{same}", title)


@dataclass(frozen=True)
class Shown:
    """새 코멘트에 적는, 견준 커밋과 그 커밋의 고칠 것. files는 그 뒤로 바뀐 파일 수다."""

    sha: str
    files: int
    problems: tuple[Problem, ...] = ()


@dataclass(frozen=True)
class LastCheck:
    """끝까지 검사한 커밋과 그 결과. commit은 그 검사가 본 커밋이다: 미리 한 검사면 PR에 없는 로컬
    커밋이고 아니면 sha와 같다. shown은 그 검사의 코멘트가 견준 커밋이다."""

    sha: str
    commit: str
    doc_rules: DocRules | None = None
    description: PrDescription | None = None
    issues: LinkedIssues | None = None
    problems: tuple[Problem, ...] = ()
    shown: Shown | None = None


@dataclass(frozen=True)
class Since:
    """이번 검사가 견주는 지난 검사. tree는 그 커밋에 대상 브랜치의 지금 내용을 합친 트리이고,
    이것과 지금 커밋의 차이가 그 뒤로 이 PR이 바꾼 것이다."""

    checked: LastCheck
    tree: str
    shown: Shown | None


def shown_for(checked: LastCheck, sha: str, files: int) -> Shown | None:
    """sha의 코멘트에 적을 것. 같은 커밋을 다시 검사하면 그 커밋의 코멘트가 견준 것 그대로다."""
    if checked.sha == sha:
        return checked.shown
    return Shown(checked.sha, files, checked.problems)


@dataclass(frozen=True)
class Compared:
    """이번 고칠 것을 지난번과 견준 것. new와 left는 이번 목록에서의 자리다."""

    new: tuple[int, ...]
    left: tuple[int, ...]
    fixed: tuple[Problem, ...]


def compare(before: Sequence[Problem], now: Sequence[Problem]) -> Compared:
    old, keys = {p.key for p in before}, {p.key for p in now}
    new = tuple(i for i, p in enumerate(now) if p.key not in old)
    left = tuple(i for i, p in enumerate(now) if p.key in old)
    return Compared(new, left, tuple(p for p in before if p.key not in keys))


# --- 모델 판단 ---


@dataclass(frozen=True)
class Narrowed:
    """지난 커밋에서 이미 판단한 규칙(rules)은 lines만 본다. before는 그 규칙의 지난 위반이다.
    moved가 거짓이면 그 뒤로 PR이 바꾼 것이 없다."""

    rules: frozenset[str]
    lines: Lines
    before: tuple[Violation, ...]
    moved: bool


def narrowed(before: DocRules | None, now: Found, diff: str) -> Narrowed:
    """지난번과 글이 같고 바뀐 곳을 모두 판단한 규칙만 좁힌다. 나머지 규칙은 PR 전체를 본다."""
    if not isinstance(before, Found):
        return Narrowed(frozenset(), {}, (), True)
    judged = {
        o.rule.id: o.rule for o in before.outcomes
        if isinstance(o, RuleJudged) and not o.left and not o.undecided
    }  # fmt: skip
    same = frozenset(o.rule.id for o in now.outcomes if judged.get(o.rule.id) == o.rule)
    old = tuple(v for v in before.violations if v.found_by == "model" and v.rule_id in same)
    return Narrowed(same, added_lines(diff), old, bool(diff))


def nearest(text: str, line: int, lines: Sequence[str], among: frozenset[int]) -> int | None:
    """among의 줄 가운데 내용이 text인, line에 가장 가까운 줄. 없으면 None."""
    found = [n for n in among if 1 <= n <= len(lines) and lines[n - 1].strip() == text.strip()]
    return min(found, key=lambda n: (abs(n - line), n), default=None)


# 체크포인트에서 되살릴 수 있게 graph.py가 등록하는 타입
STATE_TYPES: Final = (
    ("app.worker.rules.since_pure", "Since"),
    ("app.worker.rules.since_pure", "LastCheck"),
    ("app.worker.rules.since_pure", "Shown"),
    ("app.worker.rules.since_pure", "Problem"),
)
