"""큰 변경의 묶음을 모델로 읽는다 (docs/DESIGN.md 4.5 끝 "큰 변경"). PR 설명 확인과 이슈 확인이
쓴다. 나누는 것과 읽지 못한 묶음을 어떻게 할지는 app/worker/rules/diff_batches_pure.py가 정한다.

    read ─→ check ─(다시 읽을 묶음이 있음)→ read
              └─(없음)→ 끝

`read`는 기다리는 묶음을 `PARALLEL`개까지 같이 읽고, 답이 오는 대로 저장한다. 워커가 도중에 멈춰도
읽은 묶음은 다음 검사가 다시 읽지 않는다. `check`는 읽지 못한 묶음을 다시 읽거나 둘로 나눈다.
묶음의 결과는 `model_cache`에 있으므로 이 그래프는 체크포인트를 쓰지 않는다. 호출 상한의 기록과
저장은 부르는 쪽 스레드에서만 한다.
"""

import logging
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from typing import Final, Generic, TypedDict, TypeVar

from langgraph.graph import END, START, StateGraph

from app.worker.git import repo
from app.worker.model.model_backend import AIErrorKind, StructuredResult
from app.worker.rules.diff_batches_pure import (
    DIGEST_SCHEMA,
    DIGEST_SYSTEM,
    DIGEST_VERSION,
    Batch,
    Piece,
    ReadGap,
    Split,
    after_read,
    changes_from_json,
    changes_to_json,
    digest_key,
    digest_prompt,
    parse_changes,
    split_of,
    start_pieces,
    too_large_key,
)
from app.worker.rules.judge import CodeReader
from app.worker.rules.pr_description_pure import CALL_BUDGET_USD, CallGap, tool_uses_for
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, PrScope, Stage
from app.worker.store.state import Store

log = logging.getLogger(__name__)

PARALLEL: Final = 4  # 같이 도는 호출 수. 그만큼 읽기 폴더(worktree의 사본)가 열린다
DIGEST_STAGE: Final = "diff_digest"  # 저장한 요약의 단계 이름 (`model_cache`)
TOO_LARGE_STAGE: Final = "diff_too_large"
UNUSED: Final = "읽은 묶음이 없어 쓰지 않음"
READ: Final = "read"
CHECK: Final = "check"

T = TypeVar("T")


def finish_call(
    budget: CallBudget, call: int, answer: StructuredResult, failure: str | None
) -> None:
    budget.finish(
        call, ok=failure is None, error=failure, model_id=answer.model_id,
        input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
        permission_denials=answer.permission_denials,
    )  # fmt: skip


_CALL_GAPS: Final[Mapping[AIErrorKind, CallGap]] = {
    AIErrorKind.TOKEN_LIMIT: "token_limit",
    AIErrorKind.TIMEOUT: "timeout",
    AIErrorKind.USAGE_LIMIT: "usage_limit",
    AIErrorKind.BUDGET: "budget",
    AIErrorKind.TOOL_CAP: "read_limit",
    AIErrorKind.BAD_JSON: "bad_answer",
}


def failed_gap(answer: StructuredResult) -> CallGap:
    """답을 쓰지 못한 호출의 까닭. 호출은 됐는데 답이 확인을 지나지 못했으면 쓸 수 없는 답이다."""
    if answer.error is None:
        return "bad_answer"
    return _CALL_GAPS.get(answer.error, "model_failed")


@dataclass(frozen=True)
class Reader(Generic[T]):
    """묶음을 읽는 쪽이 정하는 것. 묶음은 (지금의 나눔, 그 안의 번호)로 가리킨다. T는 묶음 하나의
    결과다."""

    stage: Stage
    model: str
    store: Store
    budget: CallBudget
    code: CodeReader
    saved: Callable[[Split, int], T | None]  # 앞서 읽어 저장한 결과
    prompt: Callable[[Split, int], str]
    # 답을 결과로 바꿔 저장한다. 쓸 수 없는 답이면 ValueError나 GitError
    take: Callable[[Split, int, StructuredResult], T]
    options: Mapping[str, object]  # 지시문과 답의 스키마


@dataclass(frozen=True)
class BatchesRead(Generic[T]):
    parts: Split  # 나눠 읽은 뒤의 묶음들
    results: tuple[T | None, ...]  # 묶음마다의 결과. 읽지 못했으면 None
    gaps: tuple[ReadGap, ...]  # 읽지 못한 이유들
    answers: tuple[StructuredResult, ...]  # 부른 호출마다의 답 (쓴 양을 센다)
    capped: str = ""  # 호출 상한에 걸렸으면 그 설명


class _ReadState(TypedDict):
    pieces: tuple[Piece, ...]
    results: dict[tuple[int, ...], object]  # 읽은 묶음의 자리 → 결과
    answers: tuple[StructuredResult, ...]
    capped: str


def read_batches(parts: Split, reader: Reader[T]) -> BatchesRead[T]:
    """묶음을 모두 읽는다. 읽지 못한 묶음만 다시 읽고, 토큰 한도를 넘은 묶음은 나눠 읽는다."""
    store, budget = reader.store, reader.budget

    def too_large(batch: Batch) -> bool:
        return store.cached_result(too_large_key(batch, reader.model)) is not None

    def read(state: _ReadState) -> _ReadState:
        pieces, results = list(state["pieces"]), dict(state["results"])
        answers, capped = list(state["answers"]), state["capped"]
        now = split_of(pieces, parts.files)
        asking: dict[int, int] = {}  # 묶음 번호 → 상한에 적은 호출
        for i, piece in enumerate(pieces):
            if piece.state != "waiting":
                continue
            kept = reader.saved(now, i)
            if kept is not None:
                results[piece.place] = kept
                pieces[i] = replace(piece, state="read", gap="")
                budget.record_hit(PrScope(), stage=reader.stage, tier="light", model=reader.model)
                continue
            call = budget.begin(PrScope(), stage=reader.stage, tier="light", model=reader.model,
                                attempt=piece.calls + 1)  # fmt: skip
            if isinstance(call, Denied):
                capped = call.reason
                pieces[i] = replace(piece, state="left", gap="cap")
                continue
            asking[i] = call
        options = {
            "model": reader.model, "max_budget_usd": CALL_BUDGET_USD,
            "max_tool_uses": tool_uses_for(parts.files), **reader.options,
        }  # fmt: skip
        with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
            asked = {
                pool.submit(reader.code.ask, reader.prompt(now, i), **options): i for i in asking
            }
            for done in as_completed(asked):
                i, answer = asked[done], done.result()
                answers.append(answer)
                failure = None if answer.ok else f"{answer.error}: {answer.detail}"
                if failure is None:
                    try:
                        results[pieces[i].place] = reader.take(now, i, answer)
                    except ValueError as e:
                        failure = f"답의 형식이 틀림: {str(e).splitlines()[0]}"
                    except repo.GitError as e:
                        failure = f"모델이 읽은 파일의 해시를 구하는 중 git 오류: {e}"
                finish_call(budget, asking[i], answer, failure)
                pieces[i] = replace(
                    pieces[i], state="read" if failure is None else "waiting",
                    gap="" if failure is None else failed_gap(answer), calls=pieces[i].calls + 1,
                )  # fmt: skip
                log.info(
                    "%s 묶음 %d/%d: 도구 %d회, 입력 %s, 출력 %s토큰%s", reader.stage, i + 1,
                    len(pieces), answer.tool_uses, answer.input_tokens, answer.output_tokens,
                    f", 실패: {failure}" if failure else "",
                )  # fmt: skip
        return {
            "pieces": tuple(pieces), "results": results, "answers": tuple(answers),
            "capped": capped,
        }  # fmt: skip

    def check(state: _ReadState) -> dict[str, object]:
        pieces = after_read(state["pieces"])
        places = {p.place for p in pieces}
        for piece in state["pieces"]:
            if piece.place not in places:
                log.info("%s: 토큰 한도를 넘은 묶음을 둘로 나눔 (%d자)", reader.stage,
                         len(piece.batch.text))  # fmt: skip
                store.save_result(
                    too_large_key(piece.batch, reader.model), stage=TOO_LARGE_STAGE,
                    model=reader.model, prompt_version=DIGEST_VERSION, result_json="{}",
                )  # fmt: skip
        return {"pieces": pieces}

    def after_check(state: _ReadState) -> str:
        return READ if any(p.state == "waiting" for p in state["pieces"]) else END

    graph = StateGraph(_ReadState)
    graph.add_node(READ, read)
    graph.add_node(CHECK, check)
    graph.add_edge(START, READ)
    graph.add_edge(READ, CHECK)
    graph.add_conditional_edges(CHECK, after_check, [READ, END])
    # 묶음은 파일 사이나 줄 사이에서만 나누므로 나누는 횟수는 가장 큰 묶음의 파일과 줄 수를 넘지
    # 않는다. 한 번 도는 데 node 둘이고, 나눈 것마다 한 번 더 읽을 수 있다
    cuts = max((sum(len(b.rows) + 1 for b in batch.blocks) for batch in parts.batches), default=0)
    final = graph.compile(name="read_batches", checkpointer=False).invoke(
        _ReadState(pieces=start_pieces(parts, too_large), results={}, answers=(), capped=""),
        {"recursion_limit": 4 * (cuts + 1) + 1},
    )
    pieces = final["pieces"]
    return BatchesRead(
        split_of(pieces, parts.files), tuple(final["results"].get(p.place) for p in pieces),
        tuple(dict.fromkeys(p.gap for p in pieces if p.state == "left")), final["answers"],
        final["capped"],
    )  # fmt: skip


def saved_digest(store: Store, batch: Batch, model: str) -> tuple[str, ...] | None:
    """저장해 둔 묶음의 요약. 없거나 형식이 틀리면 None이다."""
    entry = store.cached_result(digest_key(batch, model))
    try:
        return changes_from_json(entry.result_json) if entry is not None else None
    except ValueError as e:
        log.warning("저장한 묶음 요약의 형식이 틀려 다시 물음: %s", e)
        return None


def save_digest(
    store: Store, batch: Batch, changes: tuple[str, ...], model: str, model_id: str = ""
) -> None:
    """model은 키에 넣는 설정의 모델 이름, model_id는 답한 모델의 전체 id다."""
    store.save_result(
        digest_key(batch, model), stage=DIGEST_STAGE, model=model_id or model,
        prompt_version=DIGEST_VERSION, result_json=changes_to_json(changes),
    )  # fmt: skip


def read_digests(
    parts: Split, *, stage: Stage, store: Store, budget: CallBudget, code: CodeReader, model: str
) -> BatchesRead[tuple[str, ...]]:
    """묶음마다의 요약만 받는다. 저장한 요약이 있는 묶음은 읽지 않는다."""

    def take(now: Split, index: int, answer: StructuredResult) -> tuple[str, ...]:
        changes = parse_changes(answer.data or {})
        save_digest(store, now.batches[index], changes, model, answer.model_id)
        return changes

    return read_batches(parts, Reader(
        stage=stage, model=model, store=store, budget=budget, code=code,
        saved=lambda now, i: saved_digest(store, now.batches[i], model),
        prompt=digest_prompt, take=take,
        options={"system_prompt": DIGEST_SYSTEM, "schema": DIGEST_SCHEMA},
    ))  # fmt: skip
