"""테스트 결과 파일 읽기: JUnit XML.

pytest `--junitxml`, ctest `--output-junit`, GoogleTest `--gtest_output=xml`이 내는 방언을 읽는다.
결과 파일은 샌드박스에서 PR 코드가 도는 동안 만들어지므로 믿을 수 없는 입력으로 다룬다.
DTD·엔티티를 거부하는 파서(defusedxml)로 읽고 크기를 제한하며, 형식이 어긋나면 None이다.
파일 읽기는 호출하는 쪽이 한다.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.worker.testing.test_run_pure import TestFile, TestReport, group_failures

MAX_JUNIT_BYTES: Final = 50 * 1024 * 1024  # 큰 테스트 묶음의 결과도 들어가게 (report.json과 같다)
# testcase의 status 속성: ctest는 실패를 자식 없이 status="fail"로만 적기도 한다
_SKIPPED_STATUS: Final = frozenset({"notrun", "disabled"})
_ROOTS: Final = frozenset({"testsuites", "testsuite"})

Outcome = Literal["passed", "failed", "error", "skipped"]


@dataclass(frozen=True)
class TestCase:
    """테스트 하나. id는 classname과 name을 점으로 이은 것(같으면 name), file은 저장소 기준 경로이고
    결과 파일에 없으면 ""다. message는 실패나 오류의 글, 건너뛴 까닭이다. name과 suite는 결과 파일의
    name과 classname이다."""

    __test__ = False  # 이름이 Test로 시작해도 pytest가 테스트 클래스로 모으지 않게

    id: str
    file: str
    outcome: Outcome
    message: str = field(default="", compare=False)
    name: str = field(default="", compare=False)
    suite: str = field(default="", compare=False)


def read_junit(
    data: bytes, *, workdir: str = "/work", max_bytes: int = MAX_JUNIT_BYTES
) -> tuple[TestCase, ...] | None:
    """JUnit XML의 testcase를 차례대로 읽는다. 크거나 깨졌거나 DTD·엔티티가 있으면 None."""
    if len(data) > max_bytes:
        return None
    try:
        root = fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (ParseError, DefusedXmlException, ValueError):
        return None
    if root.tag not in _ROOTS:
        return None
    cases = []
    for case in root.iter("testcase"):
        name = case.get("name")
        if not name:
            return None
        classname = case.get("classname") or ""
        cases.append(
            TestCase(
                id=f"{classname}.{name}" if classname and classname != name else name,
                file=case.get("file", "").removeprefix(f"{workdir}/"),
                outcome=_outcome(case),
                message=_message(case),
                name=name,
                suite=classname,
            )
        )
    return tuple(cases)


def _message(case: Element) -> str:
    """실패나 오류의 글, 건너뛴 까닭. 글 안에 요약이 들어 있지 않으면 앞에 붙인다."""
    if (skipped := case.find("skipped")) is not None and _outcome(case) == "skipped":
        return skipped.get("message") or ""
    if _outcome(case) not in ("failed", "error"):
        return ""
    found = [e for tag in ("error", "failure") for e in case.findall(tag)]
    parts = [(e.get("message") or "", "".join(e.itertext())) for e in found]
    texts = [text if head in text else f"{head}\n{text}" for head, text in parts]
    return "\n".join(texts) or case.findtext("system-out") or ""


def _outcome(case: Element) -> Outcome:
    if case.find("error") is not None:
        return "error"
    if case.find("failure") is not None or case.get("status") == "fail":
        return "failed"
    if case.find("skipped") is not None or case.get("status") in _SKIPPED_STATUS:
        return "skipped"
    return "passed"


def _source(case: TestCase, modules: Mapping[str, str]) -> tuple[str, str]:
    """(테스트 파일, 그 파일 안에서의 이름). 결과 파일에 경로가 없으면 classname의 앞부분을 모듈
    이름으로 보고 찾는다. 찾지 못하면 classname을 파일 자리에 둔다."""
    if case.file:
        # node의 테스트 도구는 묶음이 없는 테스트의 classname을 "test"로 적는다
        plain = case.suite in ("", "test", case.name)
        return case.file, case.name if plain else f"{case.suite}: {case.name}"
    parts = case.suite.split(".")
    for end in range(len(parts), 0, -1):
        if (path := modules.get(".".join(parts[:end]))) is not None:
            return path, ".".join((*parts[end:], case.name))
    return case.suite, case.name


def _modules(names: Iterable[str], files: Iterable[str]) -> dict[str, str]:
    """{names의 앞부분: 그 모듈의 파일}. `a/b/test_c.py`는 `a.b.test_c`, `b.test_c`, `test_c`로
    찾고, 같은 이름의 파일이 둘이면 넣지 않는다."""
    wanted = {".".join(p[:n]) for name in names for p in (name.split("."),)
              for n in range(1, len(p) + 1)}  # fmt: skip
    found: dict[str, set[str]] = {}
    for path in files:
        parts = path.rsplit(".", 1)[0].split("/")
        for start in range(len(parts)):
            if (module := ".".join(parts[start:])) in wanted:
                found.setdefault(module, set()).add(path)
    whole = {path.rsplit(".", 1)[0].replace("/", "."): path for path in files}
    unique = {m: next(iter(p)) for m, p in found.items() if len(p) == 1}
    return unique | {m: whole[m] for m in found if m in whole}


def by_file(cases: Sequence[TestCase], files: Sequence[str] = ()) -> tuple[TestFile, ...]:
    """테스트를 파일마다 모은다. files는 저장소의 파일이다."""
    modules = _modules({c.suite for c in cases if not c.file and c.suite}, files)
    passed: dict[str, list[str]] = {}
    failed: dict[str, list[str]] = {}
    skipped: dict[str, list[tuple[str, str]]] = {}
    paths: dict[str, None] = {}
    for case in cases:
        path, name = _source(case, modules)
        paths[path] = None
        if case.outcome == "passed":
            passed.setdefault(path, []).append(name)
        elif case.outcome == "skipped":
            skipped.setdefault(path, []).append((name, case.message))
        else:
            failed.setdefault(path, []).append(name)
    return tuple(
        TestFile(p, *(tuple(group.get(p, ())) for group in (passed, failed, skipped)))
        for p in paths
    )


def summarize(cases: Sequence[TestCase], files: Sequence[str] = ()) -> TestReport:
    """테스트마다의 결과를 수로 세고 파일마다 모은다. failed_tests는 실패와 오류의 id다."""
    n = Counter(c.outcome for c in cases)
    return TestReport(
        passed=n["passed"],
        failed=n["failed"],
        errors=n["error"],
        skipped=n["skipped"],
        total=len(cases),
        failed_tests=tuple(c.id for c in cases if c.outcome in ("failed", "error")),
        failures=group_failures(
            (c.id, c.message) for c in cases if c.outcome in ("failed", "error")
        ),
        files=by_file(cases, files),
    )
