"""PR 설명 확인: 새 커밋에서 지난 결과를 옮겨 오고 남은 것만 묻기 (docs/DESIGN.md 4.5 "새 커밋의
검사", pr-proof#215). 부르는 것은 app/worker/rules/pr_description.py가 한다."""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from app.worker.core.cache_key_pure import prompt_version
from app.worker.core.prompt_text_pure import load
from app.worker.rules.diff_batches_pure import names
from app.worker.rules.pr_description_pure import (
    MAX_CLAIM_CHARS,
    Described,
    Earlier,
    FileDiff,
    Mismatch,
    Other,
    PrDescription,
    Verified,
    boundary_tag,
    changed_lines,
    number,
)

Changed = Mapping[tuple[str, str, int], str]  # (경로, side, 줄 번호) → 내용 (`changed_lines`)

SINCE_SYSTEM: Final = "\n" + load(__file__, "pr_description.since")


@dataclass(frozen=True)
class Scope:
    """이번에 물을 것과 옮겨 온 것. 처음 검사하는 PR이면 모두 비어 있고 open이 None이다.

    open은 답을 받을 문장의 번호, matched는 옮겨 온 확인, done은 변경을 말한 문장이 아니라고 이미
    답한 문장, problems는 다시 확인할 지난 어긋남, untouched는 그중 이번에 바뀌지 않은 파일의
    것이다. text는 프롬프트에 붙는 블록이다."""

    open: frozenset[int] | None = None
    matched: tuple[Mismatch, ...] = ()
    done: tuple[Other, ...] = ()
    problems: tuple[Mismatch, ...] = ()
    untouched: tuple[Mismatch, ...] = ()
    text: str = ""
    sha: str = ""
    paths: tuple[str, ...] = ()  # 이번에 바뀐 파일

    @property
    def system(self) -> str:
        return "" if self.open is None else SINCE_SYSTEM

    @property
    def version(self) -> str:
        return "" if self.open is None else SINCE_VERSION

    @property
    def nothing(self) -> bool:
        """물을 것이 없다."""
        return self.open is not None and not self.open and not self.paths

    @property
    def earlier(self) -> Earlier:
        return Earlier(self.problems, self.sha, False, self.paths)

    @property
    def carried(self) -> tuple[int, ...]:
        """지난번에 확인해 다시 묻지 않는 문장."""
        return tuple(dict.fromkeys(m.sentence for m in self.matched))

    def only(self, found: Verified) -> Verified:
        """묻지 않은 문장의 답을 뺀다."""
        if self.open is None:
            return found
        asked = self.open
        return replace(
            found, kept=tuple(m for m in found.kept if not m.sentence or m.sentence in asked),
            matched=tuple(m for m in found.matched if m.sentence in asked),
        )  # fmt: skip

    def others(self, answered: Sequence[Other]) -> tuple[Other, ...]:
        if self.open is None:
            return tuple(answered)
        return (*(o for o in answered if o.sentence in self.open), *self.done)


WHOLE: Final = Scope()


def usable(before: PrDescription | None) -> bool:
    """지난 결과를 바탕으로 이번 변경만 물을 수 있다: 지난번에 모든 파일을 읽고 모두 견주었다."""
    return (
        before is not None and before.status == "checked" and bool(before.sentences)
        and not before.left and not before.missing_gap
    )  # fmt: skip


def scope_of(
    before: PrDescription, sha: str, described: Described, files: Sequence[FileDiff],
    since: Sequence[FileDiff],
) -> Scope:  # fmt: skip
    """files는 PR 전체가 바꾼 것, since는 지난 커밋(sha) 뒤로 바꾼 것이다.

    제목과 본문의 문장은 근거가 된 줄이 PR에 남아 있을 때만 옮긴다. 커밋 메시지는 그 커밋에 대한
    글이라, 뒤의 커밋이 그 줄을 다시 바꿨어도 옮긴다."""
    sentences = number(described).sentences
    at = {s[:MAX_CLAIM_CHARS]: n for n, s in enumerate(sentences, 1)}
    living = {s[:MAX_CLAIM_CHARS] for s in number(replace(described, commits=())).sentences}
    changed = changed_lines(files)
    paths, touched = {f.path for f in files}, tuple(f.path for f in since)
    matched, problems, reopened = [], [], set()
    for m in before.matched:
        if m.claim not in at:
            continue
        placed = _placed(m, changed, paths)
        if placed is None and m.claim in living:
            reopened.add(at[m.claim])
            continue
        placed = placed or replace(m, side="", line=0, code="")
        matched.append(replace(
            placed, sentence=at[m.claim], files=tuple(f for f in m.files if f in paths)
        ))  # fmt: skip
    for m in before.items:
        if m.claim and m.claim not in at:
            continue
        placed = m if m.kind == "missing" else _placed(m, changed, paths)
        if placed is not None:
            problems.append(replace(placed, sentence=at.get(m.claim, 0)))
    matched = [m for m in matched if m.sentence not in reopened]
    seen = {s[:MAX_CLAIM_CHARS] for s in before.sentences}
    seen -= {s[:MAX_CLAIM_CHARS] for s in before.unanswered}
    asked = {n for claim, n in at.items() if claim not in seen} | reopened
    if touched:
        asked |= {at[m.claim] for m in before.items if m.claim in at}
    matched = [m for m in matched if m.sentence not in asked]
    known = {m.sentence for m in (*matched, *problems)}
    done = tuple(Other(sentence=n) for n in range(1, len(sentences) + 1) if n not in asked | known)
    untouched = tuple(m for m in problems if m.kind != "missing" and m.file not in touched)
    scope = Scope(
        frozenset(asked), tuple(matched), done, tuple(problems), untouched, sha=sha, paths=touched
    )
    return replace(scope, text=_text(scope, len(sentences), sorted(paths)))


def _placed(m: Mismatch, changed: Changed, paths: Collection[str]) -> Mismatch | None:
    """지난 근거 줄의 지금 자리. PR이 바꾼 줄에 더는 없으면 None."""
    if not m.code:
        return m if m.file in paths else None
    found = [n for (path, side, n), text in changed.items()
             if path == m.file and side == m.side and text.strip() == m.code]  # fmt: skip
    line = min(found, key=lambda n: (abs(n - m.line), n), default=None)
    return None if line is None else replace(m, line=line)


def _text(scope: Scope, count: int, paths: Sequence[str]) -> str:
    asked = scope.open or frozenset()
    closed = [n for n in range(1, count + 1) if n not in asked]
    body = "\n".join([
        f"앞 커밋 {scope.sha[:12]}까지는 이미 견주었다.",
        f"답할 문장: {_numbers(sorted(asked))}",
        f"이미 확인해 답하지 않는 문장: {_numbers(closed)}",
        "이 PR이 바꾼 파일:", names(paths),
    ])  # fmt: skip
    tag = boundary_tag(body)
    return f"\n<<<SINCE tag={tag}>>>\n{body}\n<<<END SINCE tag={tag}>>>\n"


def _numbers(found: Sequence[int]) -> str:
    return ", ".join(map(str, found)) or "(없음)"


SINCE_VERSION: Final = prompt_version(
    SINCE_SYSTEM, {}, _text(Scope(frozenset({1}), sha="0" * 40), 2, ("f.py",))
)
