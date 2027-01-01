"""PR 설명 확인 (docs/DESIGN.md 4.5 끝 "PR 설명과 diff 견주기"): PR이 글로 말한 것과 실제로 바뀐
것이 맞는지 모델이 견주고, 말한 변경마다 확인한 곳과 어긋난 곳을 결과 코멘트에 알린다. 고치지
않는다.

그래프의 `pr_description` node가 PR 단위 확인 다음, 테스트 전에 부른다(규칙이 없어도 돈다).
가드레일(8.6)이 들인 작업에서만 이 node까지 오고, 그때만 PR 글을 읽는다.

모델은 위반 판단과 같은 장치로 부른다: worktree의 일반 파일을 복사한 모델 폴더를 읽을 수 있게 하고
(`ModelBackend.reading`, claude 구현은 읽기 도구 Read, Grep, Glob만 준다, 8.4), 폴더는 물을 때만
연다. 호출은 PR 상한(9.2)에서 센다. 답은 (보인 PR 글, diff, 파이프라인 수정안의
변경, 모델, 프롬프트 판)의 키로 모델이 읽은 경로의 해시와 함께 저장하고, 그 경로가 모두 그대로일
때만 다시 쓴다. 호출 상한, 실패는 저장하지 않는다.

PR마다 바로 앞 견주기 결과도 한 줄 둔다(`earlier_key`). 커밋이 올라와 다시 견줄 때 그 결과와, PR
글이 바뀌었는지, 그 커밋과 지금 커밋 사이에 바뀐 파일(`CodeReader.changed_since`, 위반 판단과 같은
장치)을 자료로 같이 준다. 모델이 그대로라고 답한 어긋남은 지난 설명 글을 그대로 쓴다.

번호를 붙인 diff가 호출 하나에 들어가지 않으면 묶음으로 나눠 묶음마다 호출 하나를 같이 돌리고
(`_check_batches`, app/worker/rules/diff_batches.py), 마지막 호출 하나가 묶음들의 요약을 모아 "없는
변경"과 아직 답이 없는 문장을 본다. 묶음의 결과는 읽을 때마다 저장하고, 읽지 못한 묶음만 다시 읽거나
나눠 읽는다. 호출은 묶음 수 + 1에 다시 읽은 것을 더한 만큼이고 모두 PR 상한에서 센다.
"""

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from app.worker.git import repo
from app.worker.lang.python import read_sources
from app.worker.model.model_backend import ReadCode, StructuredResult
from app.worker.rules.checkers import STALE
from app.worker.rules.diff_batches import (
    UNUSED,
    Reader,
    failed_gap,
    finish_call,
    read_batches,
    save_digest,
)
from app.worker.rules.diff_batches_pure import Split, parse_changes, split, unseen_paths
from app.worker.rules.judge import CodeReader
from app.worker.rules.judge_pure import pr_label, reads_from_json
from app.worker.rules.pr_check_pure import PrFacts
from app.worker.rules.pr_description_batch_pure import (
    BATCH_SCHEMA,
    BATCH_SYSTEM,
    BATCH_VERSION,
    MISSING_SCHEMA,
    MISSING_SYSTEM,
    BatchFound,
    batch_key,
    batch_to_json,
    build_batch_prompt,
    build_missing_prompt,
    changes_of,
    earlier_for_batch,
    earlier_missing,
    merge,
    only_kinds,
)
from app.worker.rules.pr_description_pure import (
    ANSWER_SCHEMA,
    CALL_BUDGET_USD,
    MAX_DIFF_CHARS,
    PROMPT_VERSION,
    SYSTEM_PROMPT,
    Described,
    DescriptionUsage,
    Earlier,
    Mismatch,
    Other,
    PrDescription,
    build_prompt,
    changed_lines,
    described_from,
    description_key,
    earlier_from_json,
    earlier_key,
    earlier_to_json,
    is_empty,
    items_from_json,
    items_to_json,
    number,
    others_from_json,
    parse_answer,
    parse_diff,
    parse_others,
    pipeline_lines,
    pipeline_text,
    render_view,
    settle,
    tool_uses_for,
    unwired_symbol_facts,
    verify,
)
from app.worker.rules.pr_description_since_pure import WHOLE, Scope, scope_of, usable
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, PrScope
from app.worker.store.state import Store

log = logging.getLogger(__name__)

STAGE: Final = "pr_description"


@dataclass(frozen=True)
class Before:
    """지난번에 검사한 커밋(sha)의 결과와 그 뒤로 이 PR이 바꾼 것."""

    sha: str
    result: PrDescription | None
    diff: str


@dataclass(frozen=True)
class Tools:
    store: Store
    budget: CallBudget
    read_code: ReadCode  # 코드를 읽을 수 있게 하고 묻는 폴더를 연다(`ModelBackend.reading`)
    model: str  # `model.judge` (위반 판단과 같은 몫)
    max_diff_chars: int = MAX_DIFF_CHARS  # 모델 구현의 단일 호출 diff 글자 수 상한 (pr-proof#156)


MAX_SCAN_PY_FILES: Final = 300


def _python_sources(worktree: Path) -> Mapping[str, str]:
    """worktree의 Python 파일(상한까지)을 안전하게 읽어 정적 심볼 참조 확인에 쓴다."""
    try:
        paths = [
            p.relative_to(worktree).as_posix()
            for p in sorted(worktree.rglob("*.py"))
            if ".git" not in p.parts and ".venv" not in p.parts
        ][:MAX_SCAN_PY_FILES]
    except OSError:
        return {}
    return read_sources(worktree, paths) if paths else {}


def pipeline_diffs(worktree: Path, facts: PrFacts) -> tuple[str, ...]:
    """파이프라인 수정안의 커밋(머지 커밋이 아닌 것)마다 그 커밋이 바꾼 내용. 읽지 못한 커밋은
    빼고 로그에 남긴다(그 변경은 모델이 PR의 변경으로 볼 수 있다)."""
    out = []
    for c in facts.commits:
        if not c.pipeline or c.merge:
            continue
        try:
            out.append(repo.commit_patch(worktree, c.sha))
        except (repo.GitError, UnicodeDecodeError) as e:
            log.warning("파이프라인 수정안 커밋의 변경을 읽지 못함 %s: %s", c.sha[:7], e)
    return tuple(out)


def check(
    facts: PrFacts | str,
    changes_diff: str,
    worktree: Path,
    tools: Tools,
    *,
    pipeline: Sequence[str] = (),
    known: int = 0,
    is_stale: Callable[[], bool] = lambda: False,
    before: Before | None = None,
) -> PrDescription:
    """PR 글과 diff를 견준다. facts가 글이면 PR 사실을 읽지 못한 까닭이다. pipeline은 파이프라인
    수정안의 커밋들이 바꾼 내용(`pipeline_diffs`), known은 이 검사의 코드 위반 수다(PR 상한의 대상
    위반 수). 설명이 비었으면 모델을 부르지 않는다. before가 있으면 그 커밋 뒤로 바뀐 것과 새
    문장만 묻고 나머지는 지난 결과를 옮긴다."""
    if isinstance(facts, str):
        return PrDescription("unchecked", gap="no_facts", detail=facts)
    described = described_from(facts)
    if is_empty(described):
        return PrDescription("empty", text_cut=described.cut)
    files = parse_diff(changes_diff)
    if not files:
        return PrDescription("unchecked", gap="no_diff", text_cut=described.cut)
    changed, by_pipeline = changed_lines(files), pipeline_lines(pipeline)
    paths, scope = tuple(f.path for f in files), WHOLE
    if before is not None and usable(before.result):
        since = parse_diff(before.diff)
        scope = scope_of(before.result, before.sha, described, files, since)
        if scope.nothing:
            return _with(before.result, items=scope.problems, matched=scope.matched,
                         text_cut=described.cut, usage=DescriptionUsage())  # fmt: skip
        files, changes_diff = since, before.diff
        changed = {**changed, **changed_lines(since)}
        paths = tuple(dict.fromkeys((*paths, *scope.paths)))
    parts = split(files, limit=tools.max_diff_chars)
    view = render_view(files, limit=tools.max_diff_chars)
    shown_pipeline = pipeline_text(pipeline)
    whole = parts.single and not view.not_shown
    base = PrDescription(
        "checked", files=len(files), shown=len(files), text_cut=described.cut,
        batches=0 if whole else len(parts.batches), paths=paths,
    )  # fmt: skip
    key = description_key(described, changes_diff, shown_pipeline + scope.text, tools.model,
                          ("" if whole else BATCH_VERSION) + scope.version)  # fmt: skip
    head = tools.budget.head_sha
    pointer = earlier_key(pr_label(tools.budget.repo, tools.budget.pr_number), tools.model)
    with ExitStack() as stack:
        code = CodeReader(worktree, tools.read_code, stack)
        entry = tools.store.cached_result(key)
        if entry is not None and code.unchanged(reads_from_json(entry.result_json)):
            try:
                saved = items_from_json(entry.result_json)
                others = others_from_json(entry.result_json)
            except ValueError as e:
                log.warning("저장한 PR 설명 확인의 답을 읽지 못해 다시 물음: %s", e)
            else:
                verified = scope.only(
                    verify(saved, described, changed, by_pipeline, paths=base.paths)
                )
                tools.budget.record_hit(PrScope(), stage=STAGE, tier="light", model=tools.model)
                answers = (*verified.kept, *verified.matched, *scope.matched)
                _remember(tools.store, pointer, answers, head, described, tools.model)
                usage = DescriptionUsage(cached=1, dropped=len(verified.dropped))
                return _result(base, described, scope, verified.kept, verified.matched, others,
                               usage=usage)  # fmt: skip
        if is_stale():
            return _with(base, status="unchecked", gap="cap", detail=STALE)
        if not whole:
            return _check_batches(base, described, scope, parts, shown_pipeline, changed,
                                  by_pipeline, key, pointer, code, tools, known)  # fmt: skip
        call = tools.budget.with_targets(known).begin(
            PrScope(), stage=STAGE, tier="light", model=tools.model
        )
        if isinstance(call, Denied):
            log.info("PR 설명 확인을 하지 않음: %s", call.reason)
            return _with(base, status="unchecked", gap="cap", detail=call.reason)
        earlier = (
            _earlier(tools.store, pointer, described, code, head) if scope.open is None
            else scope.earlier
        )  # fmt: skip
        static_facts = unwired_symbol_facts(files, _python_sources(worktree))
        answer = code.ask(
            build_prompt(described, view, shown_pipeline, earlier, static_facts) + scope.text,
            system_prompt=SYSTEM_PROMPT + scope.system,
            schema=ANSWER_SCHEMA,
            model=tools.model,
            max_budget_usd=CALL_BUDGET_USD,
            max_tool_uses=tool_uses_for(len(files)),
        )
        log.info(
            "PR 설명 확인 호출: 도구 %d회, 읽은 경로 %s, 입력 %s, 출력 %s토큰, 거부 %d건",
            answer.tool_uses, list(answer.reads), answer.input_tokens, answer.output_tokens,
            answer.permission_denials,
        )  # fmt: skip
        failure = None if answer.ok else f"{answer.error}: {answer.detail}"
        items, others, reads = None, (), {}
        if failure is None:
            try:
                items = parse_answer(answer.data or {})
                others = parse_others(answer.data or {})
                reads = code.digests(answer.reads)
            except ValueError as e:
                failure = f"답의 형식이 틀림: {str(e).splitlines()[0]}"
            except repo.GitError as e:
                failure = f"모델이 읽은 파일을 확인하지 못함: {e}"
        tools.budget.finish(
            call, ok=failure is None, error=failure, model_id=answer.model_id,
            input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
            permission_denials=answer.permission_denials,
        )  # fmt: skip
        model_id = answer.model_id or tools.model
        usage = DescriptionUsage(
            calls=1, tool_uses=answer.tool_uses, input_tokens=answer.input_tokens or 0,
            output_tokens=answer.output_tokens or 0, models=(model_id,),
            earlier=int(earlier is not None), earlier_items=len(earlier.items) if earlier else 0,
        )  # fmt: skip
        if failure is not None or items is None:
            log.warning("PR 설명 확인 실패: %s", failure)
            return _with(base, status="unchecked", gap=failed_gap(answer), detail=failure or "",
                         usage=usage)  # fmt: skip
        verified = scope.only(verify(items, described, changed, by_pipeline,
                                     earlier.items if earlier else (), base.paths))  # fmt: skip
        for reason in verified.dropped:
            log.info("PR 설명 확인의 답을 버림: %s", reason)
        if earlier is not None:
            log.info("PR 설명 확인: 지난 결과를 주고 다시 견줌, 지난 어긋남 %d건 중 유지 %d건",
                     len(earlier.items), verified.same)  # fmt: skip
        answers = (*verified.kept, *verified.matched)
        tools.store.save_result(key, stage=STAGE, model=model_id, prompt_version=PROMPT_VERSION,
                                result_json=items_to_json(answers, reads, others))  # fmt: skip
        _remember(tools.store, pointer, (*answers, *scope.matched), head, described, model_id)
        usage = replace(usage, dropped=len(verified.dropped), kept_earlier=verified.same)
        return _result(base, described, scope, verified.kept, verified.matched, others,
                       usage=usage)  # fmt: skip


def _check_batches(
    base: PrDescription, described: Described, scope: Scope, parts: Split, shown_pipeline: str,
    changed: Mapping[tuple[str, str, int], str],
    by_pipeline: Mapping[str, frozenset[tuple[str, str]]], key: str, pointer: str,
    code: CodeReader, tools: Tools, known: int,
) -> PrDescription:  # fmt: skip
    """변경이 커서 diff를 묶음으로 나눈 PR을 견준다. 묶음마다 "관련 없는 수정"과 "설명과 다름", 그
    묶음의 요약을 받고(`read_batches`), 마지막 호출 하나가 요약을 모아 "설명에는 있는데 코드에
    없음"과 아직 답이 없는 문장을 본다. 읽지 못한 묶음의 파일은 이유와 같이 결과의 left에 둔다.
    전체 결과는 모든 묶음을 읽었을 때만 저장한다."""
    head = tools.budget.head_sha
    budget = tools.budget.with_targets(known)
    # 요약을 모으는 호출의 몫을 먼저 잡는다
    last = budget.begin(PrScope(), stage=STAGE, tier="light", model=tools.model)
    if isinstance(last, Denied):
        log.info("PR 설명 확인을 하지 않음: %s", last.reason)
        return _with(base, status="unchecked", gap="cap", detail=last.reason)
    earlier = (
        _earlier(tools.store, pointer, described, code, head) if scope.open is None
        else scope.earlier
    )  # fmt: skip
    keyed = shown_pipeline + scope.text

    def saved(now: Split, i: int) -> BatchFound | None:
        entry = tools.store.cached_result(batch_key(described, now, i, keyed, tools.model))
        if entry is None:
            return None
        text = entry.result_json
        try:
            reads = reads_from_json(text)
            if not code.unchanged(reads):
                return None
            items, summary = items_from_json(text), changes_of(text)
        except ValueError as e:
            log.warning("저장한 묶음 결과의 형식이 틀려 다시 물음: %s", e)
            return None
        verified = verify(items, described, changed, by_pipeline, paths=base.paths)
        return BatchFound(scope.only(verified), summary, reads)

    def prompt(now: Split, i: int) -> str:
        scoped = earlier_for_batch(earlier, now.batches[i])
        return build_batch_prompt(described, now, i, shown_pipeline, scoped) + scope.text

    def take(now: Split, i: int, answer: StructuredResult) -> BatchFound:
        items = only_kinds(parse_answer(answer.data or {}), last=False)
        summary = parse_changes(answer.data or {})
        scoped = earlier_for_batch(earlier, now.batches[i])
        priors = scoped.items if scoped is not None else ()
        verified = scope.only(verify(items, described, changed, by_pipeline, priors, base.paths))
        for reason in verified.dropped:
            log.info("PR 설명 확인의 답을 버림: %s", reason)
        found = BatchFound(verified, summary, code.digests(answer.reads))
        tools.store.save_result(
            batch_key(described, now, i, keyed, tools.model), stage=f"{STAGE}_batch",
            model=answer.model_id or tools.model, prompt_version=BATCH_VERSION,
            result_json=batch_to_json(found),
        )  # fmt: skip
        save_digest(tools.store, now.batches[i], summary, tools.model, answer.model_id)
        return found

    done = read_batches(parts, Reader(
        stage=STAGE, model=tools.model, store=tools.store, budget=budget, code=code,
        saved=saved, prompt=prompt, take=take,
        options={"system_prompt": BATCH_SYSTEM + scope.system, "schema": BATCH_SCHEMA},
    ))  # fmt: skip
    parts, answers = done.parts, done.answers
    base = _with(base, batches=len(parts.batches))
    usage = _usage(answers, earlier, tools.model)
    seen = [f for f in done.results if f is not None]
    if not seen:
        budget.finish(last, ok=False, error=UNUSED)
        return _with(base, status="unchecked", gap=done.gaps[-1], usage=usage,
                     detail=done.capped or "묶음을 읽은 호출이 모두 실패함")  # fmt: skip
    groups = [scope.untouched, *(f.verified.kept for f in seen)]
    matched_groups = [f.verified.matched for f in seen]
    dropped = sum(len(f.verified.dropped) for f in seen)
    same = sum(f.verified.same for f in seen)
    reads = {path: digest for f in seen for path, digest in f.reads.items()}
    changes = [f.changes if f is not None else None for f in done.results]
    left = unseen_paths(parts, changes)
    base = _with(base, left=left, left_gaps=done.gaps, shown=parts.files - len(left))
    found = [m for group in (*groups, *matched_groups, scope.matched) for m in group]
    missing_earlier = earlier_missing(earlier)
    answer = code.ask(
        build_missing_prompt(described, parts, changes, missing_earlier, found) + scope.text,
        system_prompt=MISSING_SYSTEM + scope.system, schema=MISSING_SCHEMA, model=tools.model,
        max_budget_usd=CALL_BUDGET_USD, max_tool_uses=tool_uses_for(parts.files),
    )  # fmt: skip
    failure = None if answer.ok else f"{answer.error}: {answer.detail}"
    if failure is None:
        try:
            items = only_kinds(parse_answer(answer.data or {}), last=True)
            others = parse_others(answer.data or {})
            reads.update(code.digests(answer.reads))
        except ValueError as e:
            failure = f"답의 형식이 틀림: {str(e).splitlines()[0]}"
        except repo.GitError as e:
            failure = f"모델이 읽은 파일을 확인하지 못함: {e}"
    finish_call(budget, last, answer, failure)
    log.info(
        "PR 설명 확인 요약 모으기: 도구 %d회, 읽은 경로 %s, 입력 %s, 출력 %s토큰",
        answer.tool_uses, list(answer.reads), answer.input_tokens, answer.output_tokens,
    )  # fmt: skip
    usage = _usage([*answers, answer], earlier, tools.model)
    if failure is not None:
        # 묶음에서 확인한 것은 보인다. 묶음의 결과는 저장돼 있어 다음 검사는 이 호출만 다시 한다
        log.warning("PR 설명 확인의 요약 모으기 실패: %s", failure)
        matched = [m for g in matched_groups for m in g]
        return _result(base, described, scope, merge(groups), matched, (),
                       missing_gap=failed_gap(answer), detail=failure,
                       usage=replace(usage, dropped=dropped, kept_earlier=same))  # fmt: skip
    priors = missing_earlier.items if missing_earlier is not None else ()
    verified = scope.only(verify(items, described, changed, by_pipeline, priors, base.paths))
    for reason in verified.dropped:
        log.info("PR 설명 확인의 답을 버림: %s", reason)
    kept = merge([*groups, verified.kept])
    matched = [m for group in (*matched_groups, verified.matched) for m in group]
    model_id = answer.model_id or tools.model
    if not left:  # 묶음을 모두 봤다
        saved = items_to_json((*kept, *matched), reads, others)
        tools.store.save_result(key, stage=STAGE, model=model_id, prompt_version=BATCH_VERSION,
                                result_json=saved)  # fmt: skip
    _remember(tools.store, pointer, (*kept, *matched, *scope.matched), head, described, model_id)
    usage = replace(usage, dropped=dropped + len(verified.dropped),
                    kept_earlier=same + verified.same)  # fmt: skip
    return _result(base, described, scope, kept, matched, others, usage=usage)


def _result(
    base: PrDescription, described: Described, scope: Scope, kept: Sequence[Mismatch],
    matched: Sequence[Mismatch], others: Sequence[Other], **changes: object,
) -> PrDescription:  # fmt: skip
    """확인을 지난 답과 지난 커밋에서 옮겨 온 답을 문장마다 모은 결과. 답이 없는 문장은
    unanswered에 둔다."""
    sentences = number(described).sentences
    settled, left = settle(sentences, kept, (*scope.matched, *matched), scope.others(others))
    if left:
        log.info("PR 설명 확인: 문장 %d개 중 답이 없는 것 %s", len(sentences), list(left))
    return _with(base, items=tuple(kept), matched=settled, sentences=sentences,
                 carried=scope.carried,
                 unanswered=tuple(sentences[n - 1] for n in left), **changes)  # fmt: skip


def _usage(
    answers: Sequence[StructuredResult], earlier: Earlier | None, model: str
) -> DescriptionUsage:
    """호출 여러 개가 쓴 양의 합."""
    return DescriptionUsage(
        calls=len(answers),
        tool_uses=sum(a.tool_uses for a in answers),
        input_tokens=sum(a.input_tokens or 0 for a in answers),
        output_tokens=sum(a.output_tokens or 0 for a in answers),
        models=tuple(dict.fromkeys(a.model_id or model for a in answers)),
        earlier=int(earlier is not None),
        earlier_items=len(earlier.items) if earlier else 0,
    )


def _earlier(
    store: Store, pointer: str, described: Described, code: CodeReader, head: str
) -> Earlier | None:
    """같은 PR의 바로 앞 견주기 결과와 그 뒤 바뀐 파일. 없거나 읽지 못하면 None이다."""
    entry = store.cached_result(pointer)
    if entry is None:
        return None
    try:
        earlier = earlier_from_json(entry.result_json, described)
    except ValueError as e:
        log.warning("PR 설명 확인의 지난 결과를 읽지 못함: %s", e)
        return None
    return replace(earlier, changed=code.changed_since(earlier.sha, head))


def _remember(
    store: Store, pointer: str, items: Sequence[Mismatch], head: str, described: Described,
    model: str,
) -> None:  # fmt: skip
    """이 커밋의 결과를 이 PR의 바로 앞 결과로 둔다 (다음 커밋이 읽는다)."""
    store.save_result(pointer, stage=f"{STAGE}_earlier", model=model,
                      prompt_version=PROMPT_VERSION,
                      result_json=earlier_to_json(items, head, described))  # fmt: skip


def _with(result: PrDescription, **changes: object) -> PrDescription:
    return replace(result, **changes)  # type: ignore[arg-type]
