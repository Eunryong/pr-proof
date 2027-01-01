"""모델의 직접 판단 (docs/DESIGN.md 4.5): 검사기를 만들지 못한 규칙을 PR이 바꾼 hunk에 대해 모델이
본다.

모델은 worktree의 일반 파일을 복사한 모델 폴더를 읽을 수 있게 하고 부른다(`ModelBackend.reading`,
claude 구현은 읽기 도구 Read, Grep, Glob을 준다, 8.4). hunk 밖을 봐야 판단할 수 있으면 모델이 그곳을
찾아 읽고, 돌려 봐야 알 수 있으면 환경 준비가 정한 샌드박스에서 명령을 돌린다(`env/shell.py`).
호출은 `PARALLEL`개까지 나란히 돌고 폴더는 나란히 도는 호출마다 하나다(묻는 호출이 있을 때만
연다). 모델이 무엇을 써도 worktree에 반영하지 않는다. 호출은
여러 파일의 hunk를 `MAX_HUNKS_PER_CALL`개씩 묶고 답은 (규칙, hunk)
쌍마다 `model_cache`에 모델이 읽은 경로들의 해시와 함께 저장한다. 저장된 쌍은 모델이 연 파일이 모두
그대로면 다시 쓴다(검색하거나 훑은 폴더는 보지 않는다).
답은 결정적으로 확인해 PR이 바꾼 줄을 그 줄의 내용 그대로 인용한 것만
위반으로 남긴다.

저장한 값에는 모델의 근거 메모와 답을 낸 PR·커밋도 둔다. 같은 PR의 저장된 쌍이 읽은 곳이 바뀌어
다시 물어야 하면 그 쌍의 지난 판단과 근거, 그 커밋과 지금 커밋 사이에 바뀐 파일(git)과 읽은 곳 중
해시가 달라진 경로를 같이 준다. 모델이 유지한다고 답하면 지난 답을 그대로 다시 쓴다(결정적 확인은
똑같이 지난다). 다른 PR이 저장한 같은 키의 답은 지금처럼 읽은 곳이 그대로일 때만 쓰고, 지난
판단으로 보이지는 않는다.

호출은 PR 상한(9.2)에서 세고, 상한은 묻는 데 필요한 호출 수만큼 는다. 상한에 걸리거나 호출이
실패하면 남은 쌍을 그 규칙의 "판단하지 못함"으로 두고 저장하지 않는다. `/fix`나 다음 검사가 남은
쌍만 다시 묻는다. 모델이 읽어 봐도 판단할 수 없다고 답한 쌍은 그 까닭과 함께 저장한다(같은
입력에는 같은 답이다).
"""

import logging
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final

from app.worker.core.diff_pure import added_lines
from app.worker.core.rule_pure import Rule, applies_to
from app.worker.core.violation_pure import Violation, violation_id
from app.worker.git import repo
from app.worker.model.claude import workdir
from app.worker.model.model_backend import (
    FIX_TOOLS_TIMEOUT_S,
    AskModel,
    PipelineTool,
    ReadCode,
    StructuredResult,
)
from app.worker.rules.checkers import STALE
from app.worker.rules.detect import source_lines
from app.worker.rules.doc_rules_pure import JudgeGap
from app.worker.rules.judge_pure import (
    ANSWER_SCHEMA,
    CALL_BUDGET_USD,
    COMMAND_NOTE,
    MAX_COMMAND_TOOL_USES,
    MAX_TOOL_USES,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    Asked,
    Flag,
    Hunk,
    JudgeUsage,
    Origin,
    Prior,
    batches,
    build_prompt,
    flags_from_json,
    flags_to_json,
    hunks_for,
    judge_key,
    parse_answer,
    pr_label,
    prior_from_json,
    reads_from_json,
    undecided_from_json,
    undecided_to_json,
    verify_answer,
)
from app.worker.rules.since_pure import Narrowed, nearest
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, PrScope
from app.worker.store.state import Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Gap:
    """한 규칙에서 판단하지 못한 쌍."""

    kind: JudgeGap
    detail: str
    pairs: int


@dataclass(frozen=True)
class Undecided:
    """한 규칙에서 모델이 이 자료로는 판단할 수 없다고 답한 쌍."""

    pairs: int
    why: str  # 처음 답한 까닭


@dataclass(frozen=True)
class Judged:
    violations: tuple[Violation, ...]
    gaps: Mapping[str, Gap]  # 규칙 id → 판단하지 못한 쌍. 다 판단한 규칙은 없다
    usage: JudgeUsage
    undecided: Mapping[str, Undecided] = field(default_factory=dict)
    pairs: Mapping[str, int] = field(default_factory=dict)  # 규칙 id → 본 (규칙, hunk) 쌍 수


@dataclass
class _Run:
    """판단 한 번의 누적 값."""

    flags: dict[tuple[str, str], list[Flag]] = field(default_factory=dict)  # (파일, 규칙) → 위반
    gaps: dict[str, Gap] = field(default_factory=dict)
    undecided: dict[str, Undecided] = field(default_factory=dict)
    pairs: dict[str, int] = field(default_factory=dict)
    stop: tuple[JudgeGap, str] | None = None  # 상한에 걸려 남은 쌍을 묻지 않는다
    # 까닭 → 규칙 하나라도 판단하지 못한 바뀐 곳 (파일, 첫 줄)
    left: dict[JudgeGap, set[tuple[str, int]]] = field(default_factory=dict)
    calls: int = 0
    cached: int = 0
    dropped: int = 0
    reasked: int = 0  # 지난 판단을 주고 다시 물은 쌍
    kept_prior: int = 0  # 그중 모델이 지난 판단을 유지한 쌍
    input_tokens: int = 0
    output_tokens: int = 0
    models: list[str] = field(default_factory=list)

    def found(self) -> int:
        return sum(len(f) for f in self.flags.values())

    def undecide(self, rule_id: str, why: str) -> None:
        old = self.undecided.get(rule_id)
        self.undecided[rule_id] = Undecided((old.pairs if old else 0) + 1, old.why if old else why)

    def leave(self, asked: Asked, kind: JudgeGap, detail: str) -> None:
        self.leave_place([r.id for r in asked.rules], (asked.hunk.file, asked.hunk.start), kind,
                         detail)  # fmt: skip

    def leave_place(
        self, rule_ids: Sequence[str], place: tuple[str, int], kind: JudgeGap, detail: str
    ) -> None:
        self.left.setdefault(kind, set()).add(place)
        for rule_id in rule_ids:
            self._leave_one(rule_id, kind, detail)

    def _leave_one(self, rule_id: str, kind: JudgeGap, detail: str) -> None:
        gap = self.gaps.get(rule_id)
        if gap is not None and kind == "unreadable":  # 이어서 할 수 있는 까닭을 덮지 않는다
            kind, detail = gap.kind, gap.detail
        self.gaps[rule_id] = Gap(kind, detail, (gap.pairs if gap else 0) + 1)


class CodeReader:
    """판단 한 번이 보는 PR의 코드: 읽기 도구를 주는 모델 폴더(처음 물을 때 연다)와 경로의 해시,
    앞 커밋과 지금 커밋 사이에 바뀐 파일."""

    def __init__(
        self, worktree: Path, read_code: ReadCode, stack: ExitStack,
        command: PipelineTool | None = None,
    ) -> None:  # fmt: skip
        self.worktree, self._read_code, self._stack = worktree, read_code, stack
        self._command = command
        # 나란히 도는 호출마다 폴더 하나를 쓴다. 끝난 호출의 폴더는 다음 호출이 다시 쓴다
        self._askers: list[AskModel] = []
        self._opening = threading.Lock()
        self._files: list[str] | None = None
        self._digests: dict[str, str] = {}
        self._changed: dict[tuple[str, str], tuple[str, ...] | None] = {}

    def ask(self, prompt: str, **kwargs: object) -> StructuredResult:
        """폴더를 읽을 수 있는 모델에게 묻는다. 지시문과 도구 상한은 부르는 쪽이 준 것을 쓰고, 주지
        않으면 위반 판단의 것이다."""
        options: dict[str, object] = {
            "system_prompt": SYSTEM_PROMPT, "max_tool_uses": MAX_TOOL_USES,
        }  # fmt: skip
        if self._command is not None:
            options = {
                "system_prompt": SYSTEM_PROMPT + COMMAND_NOTE,
                "max_tool_uses": MAX_COMMAND_TOOL_USES, "timeout": FIX_TOOLS_TIMEOUT_S,
            }  # fmt: skip
        with self._opening:
            if self._askers:
                asker = self._askers.pop()
            else:
                opening = {} if self._command is None else {"command": self._command}
                asker = self._stack.enter_context(self._read_code(self.worktree, **opening))
        try:
            return asker(prompt, **{**options, **kwargs})
        finally:
            with self._opening:
                self._askers.append(asker)

    def digests(self, paths: Sequence[str]) -> dict[str, str]:
        """경로(worktree 기준) → 지금의 해시 (`workdir.path_digest`). git이 실패하면 GitError."""
        if paths and self._files is None:
            self._files = repo.list_files(self.worktree)
        for path in paths:
            if path not in self._digests:
                self._digests[path] = workdir.path_digest(self.worktree, path, self._files or [])
        return {p: self._digests[p] for p in paths}

    def unchanged(self, reads: Mapping[str, str]) -> bool:
        """저장한 답을 낼 때 모델이 연 파일이 모두 그대로인지. 검색하거나 훑은 폴더는 보지 않는다:
        다른 PR이 머지될 때마다 바뀌어 이미 한 판단을 모두 버리게 된다. 확인하지 못하면 그대로가
        아니다."""
        try:
            if reads and self._files is None:
                self._files = repo.list_files(self.worktree)
            opened = {p: d for p, d in reads.items() if not self._is_folder(p)}
            return self.digests(sorted(opened)) == opened
        except repo.GitError as e:
            log.warning("모델 판단이 읽은 파일을 확인하지 못함: %s", e)
            return False

    def _is_folder(self, path: str) -> bool:
        prefix = path.rstrip("/") + "/"
        return path == "." or any(f.startswith(prefix) for f in self._files or ())

    def moved(self, reads: Mapping[str, str]) -> tuple[str, ...]:
        """reads 중 지금 해시가 저장한 해시와 다른 경로. 확인하지 못하면 빈 튜플이다."""
        try:
            now = self.digests(sorted(reads))
        except repo.GitError:
            return ()
        return tuple(p for p in sorted(reads) if now[p] != reads[p])

    def changed_since(self, sha: str, head: str) -> tuple[str, ...] | None:
        """커밋 sha와 head 사이에 바뀐 파일(`repo.changed_paths`). 같은 PR의 앞 커밋이라 worktree의
        저장소(bare 캐시)에 있다. 커밋 해시가 아니거나 없어서(강제 push 뒤 지워짐 등) 구하지
        못하면 None이다."""
        if (sha, head) not in self._changed:
            out = None
            if _SHA.fullmatch(sha) and _SHA.fullmatch(head):
                try:
                    out = repo.changed_paths(self.worktree, sha, head)
                except repo.GitError as e:
                    log.info(
                        "지난 판단 뒤 바뀐 파일을 구하지 못함 %s..%s: %s", sha[:7], head[:7], e
                    )
            self._changed[(sha, head)] = out
        return self._changed[(sha, head)]


PARALLEL: Final = 4  # 나란히 도는 호출 수
_SHA: Final = re.compile(r"[0-9a-f]{40}")


def judge(
    rules: Sequence[Rule],
    worktree: Path,
    changes_diff: str,
    *,
    store: Store,
    budget: CallBudget,
    model: str,
    read_code: ReadCode,
    known: int = 0,
    is_stale: Callable[[], bool] = lambda: False,
    command: PipelineTool | None = None,
    narrow: Narrowed | None = None,
) -> Judged:
    """rules를 PR이 바꾼 파일의 hunk에 대해 판단한다. model은 `model.judge`다. read_code는
    worktree의 코드를 읽을 수 있게 하고 묻는 폴더를 연다(`ModelBackend.reading`).

    known은 이 검사에서 도구·검사기가 이미 찾은 위반 수다. PR 상한의 대상 위반 수에 더한다 (9.2).
    새 커밋이 와서 낡았으면 남은 파일은 묻지 않는다 (결과는 쓰이지 않는다). command는 샌드박스에서
    명령을 돌리는 함수다. 돌릴 환경이 없으면 None이고 모델은 읽기만 한다. 명령이
    읽은 것은 저장소 전체를 훑은 것으로 적는다. narrow의 규칙은 지난 커밋 뒤로 바뀐 줄과 지난 위반의
    줄만 묻는다. 그 뒤로 바뀐 것이 없으면 묻지 않고 지난 위반을 옮긴다.
    """
    with ExitStack() as stack:
        code = CodeReader(worktree, read_code, stack, command)
        return _judge(rules, worktree, changes_diff, store=store, budget=budget, model=model,
                      code=code, known=known, is_stale=is_stale, narrow=narrow)  # fmt: skip


def _judge(
    rules: Sequence[Rule],
    worktree: Path,
    changes_diff: str,
    *,
    store: Store,
    budget: CallBudget,
    model: str,
    code: CodeReader,
    known: int,
    is_stale: Callable[[], bool],
    narrow: Narrowed | None,
) -> Judged:
    run = _Run()
    hunks_seen = 0
    origin = Origin(pr_label(budget.repo, budget.pr_number), budget.head_sha)
    to_ask: list[Asked] = []
    carried: list[Violation] = []
    done = narrow.rules if narrow is not None else frozenset()
    # 파일의 종류로 거르지 않는다. 조금 바뀐 파일부터 물어, 크게 바뀐 생성 파일(잠금 파일 등)이
    # 호출 상한을 먼저 쓰지 않게 한다
    by_size = sorted(added_lines(changes_diff).items(), key=lambda item: (len(item[1]), item[0]))
    for file, changed in by_size:
        if not changed:
            continue
        file_rules = tuple(r for r in rules if applies_to(r, file))
        if not file_rules:
            continue
        lines = source_lines(worktree, file)
        if not lines:
            # 링크, 특수 파일, 크기 초과. 보지 못한 것을 위반 없음으로 세지 않는다
            hunks_seen += 1
            for rule in file_rules:
                run.pairs[rule.id] = run.pairs.get(rule.id, 0) + 1
            run.leave_place([r.id for r in file_rules], (file, 1), "unreadable", file)
            continue
        hunks = hunks_for(file, lines, changed)
        hunks_seen += len(hunks)
        for rule in file_rules:
            run.pairs[rule.id] = run.pairs.get(rule.id, 0) + len(hunks)
        whole = tuple(r for r in file_rules if r.id not in done)
        groups = [(whole, hunks)]
        if narrow is not None and len(whole) < len(file_rules):
            old = _still_there(narrow.before, file, lines, changed)
            if not narrow.moved:
                carried += old
            else:
                asked = (narrow.lines.get(file, frozenset()) & changed) | {v.line for v in old}
                groups.append((tuple(r for r in file_rules if r.id in done),
                               hunks_for(file, lines, frozenset(asked))))  # fmt: skip
        for group, places in groups:
            if group and places:
                to_ask += _from_cache(group, places, store=store, model=model, run=run, code=code,
                                      origin=origin)  # fmt: skip
    chunks = batches(to_ask)
    lock = threading.Lock()  # run과 저장은 한 번에 하나만. 모델을 기다리는 동안은 놓는다

    def ask(done: int, chunk: Sequence[Asked]) -> None:
        with lock:
            if run.stop is None and is_stale():
                run.stop = ("cap", STALE)
            if run.stop is not None:
                for asked in chunk:
                    run.leave(asked, *run.stop)
                return
            allowed = budget.with_targets(known + run.found()).with_judging(len(chunks) - done)
        _ask(chunk, store=store, budget=allowed, model=model, code=code, run=run, origin=origin,
             lock=lock)  # fmt: skip

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        asking = [pool.submit(ask, done, chunk) for done, chunk in enumerate(chunks)]
        try:
            for one in asking:
                one.result()
        except BaseException:
            for one in asking:
                one.cancel()
            raise
    if run.cached:
        budget.record_hit(PrScope(), stage="judge", tier="light", model=model)
    if run.reasked:
        log.info("모델 판단: 지난 판단을 주고 다시 물음 %d쌍, 그중 유지 %d쌍", run.reasked,
                 run.kept_prior)  # fmt: skip
    usage = JudgeUsage(
        rules=len(rules), hunks=hunks_seen, calls=run.calls, cached=run.cached,
        dropped=run.dropped, input_tokens=run.input_tokens, output_tokens=run.output_tokens,
        models=tuple(sorted(set(run.models))), reasked=run.reasked, kept_prior=run.kept_prior,
        left_hunks=len(set().union(*run.left.values())), capped_hunks=len(run.left.get("cap", ())),
    )  # fmt: skip
    return Judged((*carried, *_violations(run.flags, rules, worktree)), dict(run.gaps), usage,
                  dict(run.undecided), dict(run.pairs))  # fmt: skip


def _still_there(
    before: Sequence[Violation], file: str, lines: Sequence[str], changed: frozenset[int]
) -> list[Violation]:
    """이 파일의 지난 위반 가운데 그 줄이 PR이 바꾼 줄에 남아 있는 것. 줄 번호는 지금 것이다."""
    out = []
    for v in before:
        if v.file != file:
            continue
        line = nearest(v.line_text or "", v.line, lines, changed)
        if line is not None:
            out.append(replace(v, line=line, covered=None, rejected_in=None))
    return out


def _from_cache(
    rules: Sequence[Rule], hunks: Sequence[Hunk], *, store: Store, model: str, run: _Run,
    code: CodeReader, origin: Origin,
) -> list[Asked]:  # fmt: skip
    """저장된 쌍은 답을 꺼내 run에 넣고, 저장되지 않았거나 그 답을 낼 때 모델이 읽은 곳이 바뀐 쌍만
    hunk마다 묶어 돌려준다. 읽은 곳이 바뀐 쌍이 같은 PR의 답이면 그 답을 지난 판단으로 붙인다."""
    to_ask = []
    for hunk in hunks:
        missing = []
        priors: dict[str, Prior] = {}
        for rule in rules:
            entry = store.cached_result(judge_key(rule, hunk, model))
            if entry is None:
                missing.append(rule)
                continue
            reads = reads_from_json(entry.result_json)
            if not code.unchanged(reads):
                missing.append(rule)
                prior = prior_from_json(rule.id, hunk, entry.result_json, origin.pr)
                if prior is not None:
                    priors[rule.id] = replace(
                        prior, changed=code.changed_since(prior.sha, origin.sha),
                        moved=code.moved(reads),
                    )  # fmt: skip
                continue
            run.cached += 1
            why = undecided_from_json(entry.result_json)
            if why is not None:
                run.undecide(rule.id, why)
                continue
            flags = flags_from_json(rule.id, hunk, entry.result_json)
            run.flags.setdefault((hunk.file, rule.id), []).extend(flags)
        if missing:
            to_ask.append(Asked(hunk, tuple(missing), priors))
    return to_ask


def _ask(
    chunk: Sequence[Asked], *, store: Store, budget: CallBudget, model: str, code: CodeReader,
    run: _Run, origin: Origin, lock: threading.Lock,
) -> None:  # fmt: skip
    """hunk 묶음 하나를 묻는다. 저장하는 쌍의 읽은 곳은 이번에 읽은 경로이고, 지난
    판단을 준 쌍은 지난번에 읽은 경로도 더한다(지난 판단을 바탕으로 낸 답이라 그곳이 바뀌면
    다시 묻는다)."""
    with lock:
        call = budget.begin(PrScope(), stage="judge", tier="light", model=model)
        if isinstance(call, Denied):
            log.info("모델 판단을 하지 않음: %s", call.reason)
            run.stop = ("cap", call.reason)
            for asked in chunk:
                run.leave(asked, *run.stop)
            return
    answer = code.ask(
        build_prompt(chunk),
        schema=ANSWER_SCHEMA,
        model=model,
        max_budget_usd=CALL_BUDGET_USD,
    )
    with lock:
        _keep(chunk, answer, call, store=store, budget=budget, model=model, code=code, run=run,
              origin=origin)  # fmt: skip


def _keep(
    chunk: Sequence[Asked], answer: StructuredResult, call: int, *, store: Store,
    budget: CallBudget, model: str, code: CodeReader, run: _Run, origin: Origin,
) -> None:  # fmt: skip
    """묶음 하나의 답을 읽어 run에 더하고 저장한다."""
    reasked = sum(len(a.priors) for a in chunk)
    run.reasked += reasked
    log.info(
        "모델 판단 호출: hunk %d개, 지난 판단을 준 쌍 %d개, 도구 %d회, 읽은 경로 %s, 입력 %s, "
        "출력 %s토큰, 거부 %d건",
        len(chunk), reasked, answer.tool_uses, list(answer.reads), answer.input_tokens,
        answer.output_tokens, answer.permission_denials,
    )  # fmt: skip
    failure = None if answer.ok else f"{answer.error}: {answer.detail}"
    parsed, reads = None, {}
    if failure is None:
        try:
            parsed = parse_answer(answer.data or {})
            prior_paths = {p for a in chunk for prior in a.priors.values() for p in prior.reads}
            reads = code.digests(sorted(set(answer.reads) | prior_paths))
        except ValueError as e:
            failure = f"답의 형식이 틀림: {str(e).splitlines()[0]}"
        except repo.GitError as e:
            failure = f"모델이 읽은 파일을 확인하지 못함: {e}"
    budget.finish(
        call, ok=failure is None, error=failure, model_id=answer.model_id,
        input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
        permission_denials=answer.permission_denials,
    )  # fmt: skip
    run.calls += 1
    run.input_tokens += answer.input_tokens or 0
    run.output_tokens += answer.output_tokens or 0
    run.models.append(answer.model_id or model)
    if failure is not None or parsed is None:
        log.warning("모델 판단 실패: %s", failure)
        for asked in chunk:
            run.leave(asked, "model_failed", failure or "")
        return
    verified = verify_answer(chunk, parsed)
    for reason in verified.dropped:
        log.info("모델 판단의 답을 버림: %s", reason)
    run.dropped += len(verified.dropped)
    run.kept_prior += len(verified.kept_prior)
    called = {p: reads[p] for p in answer.reads if p in reads}
    for (at, rule_id), flags in verified.kept.items():
        hunk = chunk[at].hunk
        rule = next(r for r in chunk[at].rules if r.id == rule_id)
        why = verified.undecided.get((at, rule_id))
        prior = chunk[at].priors.get(rule_id)
        pair_reads = called if prior is None else {
            **called, **{p: reads[p] for p in prior.reads if p in reads}
        }  # fmt: skip
        basis = verified.basis.get((at, rule_id), "")
        if prior is not None:
            log.info("모델 판단의 지난 판단 %s: %s %s — %s",
                     "유지" if (at, rule_id) in verified.kept_prior else "바뀜", rule_id,
                     hunk.file, basis)  # fmt: skip
        saved = (
            flags_to_json(hunk, flags, pair_reads, basis=basis, origin=origin) if why is None
            else undecided_to_json(why, pair_reads, basis=basis, origin=origin)
        )  # fmt: skip
        store.save_result(
            judge_key(rule, hunk, model), stage="judge", model=answer.model_id or model,
            prompt_version=PROMPT_VERSION, result_json=saved,
        )  # fmt: skip
        if why is not None:
            run.undecide(rule_id, why)
        run.flags.setdefault((hunk.file, rule_id), []).extend(flags)


def _violations(
    flags: Mapping[tuple[str, str], Sequence[Flag]], rules: Sequence[Rule], worktree: Path
) -> tuple[Violation, ...]:
    """찾은 위반을 7.3의 위반으로. 같은 줄 내용의 몇 번째인지는 그 파일에서 그 줄 위에 같은 내용의
    줄이 몇 개인지로 센다 (줄 번호를 id에 쓰지 않는다)."""
    texts = {r.id: r.text for r in rules}
    out = []
    for (file, rule_id), found in flags.items():
        lines = [line.strip() for line in source_lines(worktree, file)]
        for flag in sorted({f.line: f for f in found}.values(), key=lambda f: f.line):
            occurrence = lines[: flag.line - 1].count(flag.quote)
            out.append(Violation(
                id=violation_id(rule_id, file, flag.quote, occurrence), rule_id=rule_id,
                file=file, line=flag.line, message=flag.why or texts[rule_id], found_by="model",
                line_text=flag.quote,
            ))  # fmt: skip
    return tuple(sorted(out, key=lambda v: (v.file, v.line, v.rule_id)))
