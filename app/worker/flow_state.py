"""작업 흐름의 상태, 컨텍스트, 체크포인트, 공용 실행 도우미 (docs/DESIGN.md 5.5, 5.6).

그래프 노드(`app/worker/flow_nodes.py`)와 그래프 조립·실행(`app/worker/graph.py`)이 같이 쓰는
데이터 정의와 런타임 도우미를 둔다.
"""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

from app.shared.config import CallMaxima
from app.shared.embed_models_pure import E5_SMALL, EMBED_MODELS
from app.shared.job_pure import PRJob
from app.worker.config import base_config
from app.worker.config.access_pure import Author
from app.worker.config.base_config import BaseConfig
from app.worker.config.repo_config_pure import call_limits
from app.worker.core.bundle_pure import (
    CONFLICT_BUNDLE,
    MECHANICAL_BUNDLE,
    MODEL_BUNDLE,
    TESTS_BUNDLE,
)
from app.worker.env import use_pure
from app.worker.env.use_pure import EnvRef
from app.worker.fix import (
    conflict_pure,
    fix_decision_pure,
    fix_pure,
    merged_fix_pure,
    model_fix_pure,
    proposal,
    test_fix_pure,
)
from app.worker.fix.conflict_pure import Conflict, ConflictFix
from app.worker.fix.fix_decision_pure import Decided
from app.worker.fix.fix_pure import MechanicalFix
from app.worker.fix.merged_fix_pure import CarriedFrom
from app.worker.fix.model_fix_pure import ModelFix
from app.worker.fix.proposal_pure import ProposalResult
from app.worker.fix.test_fix_pure import TestFix, TestWork
from app.worker.git import repo
from app.worker.git.github import GitHub
from app.worker.git.repo import CHANGES_DIFF
from app.worker.model import mcp_pure
from app.worker.model.model_backend import ModelBackend, PipelineTool
from app.worker.report import report
from app.worker.rules import (
    doc_rules,
    doc_rules_pure,
    linked_issues_pure,
    pr_check_pure,
    pr_description_pure,
    since_pure,
)
from app.worker.rules.doc_rules import Runtime as DocRuntime
from app.worker.rules.doc_rules_pure import DocRules, RuleOutcome, RulesRead
from app.worker.rules.linked_issues_pure import LinkedIssues
from app.worker.rules.pr_check_pure import PrChecks, PrFacts
from app.worker.rules.pr_description_pure import PrDescription
from app.worker.rules.since_pure import Since
from app.worker.sandbox import docker_cli
from app.worker.store import memory, rag_pure, rag_switch_pure
from app.worker.store.budget import CallBudget
from app.worker.store.rag_pure import Retrieval
from app.worker.store.rag_switch_pure import RagSwitch
from app.worker.store.state import DB_WAIT_S, Store
from app.worker.testing import generated_tests_pure, test_run_pure
from app.worker.testing.test_run_pure import TestRun

log = logging.getLogger(__name__)

Route = Literal["next", "stop"]
PendingFix = Literal["awaiting", "interrupted_fix", "rerun"]

CHECKPOINT_DB: Final = "checkpoints.db"
AWAIT_FIX: Final = "await_fix"
FIX_COMMENT: Final = "fix_comment"
LOAD_RULES: Final = "load_rules"
AUTHOR_CHECKERS: Final = "author_checkers"
DETECT: Final = "detect"
JUDGE: Final = "judge"
PR_CHECK: Final = "pr_check"
PR_DESCRIPTION: Final = "pr_description"
LINKED_ISSUES: Final = "linked_issues"
PLAN_ENV: Final = "plan_env"
BUILD: Final = "build"
TEST: Final = "test"
DECIDE: Final = "decide"
FIND_CONFLICT: Final = "find_conflict"
FIX_CONFLICT: Final = "fix_conflict"
DELIVER_CONFLICT: Final = "deliver_conflict"
FIX_TESTS: Final = "fix_tests"
DELIVER_TESTS: Final = "deliver_tests"
FIX_MECHANICAL: Final = "fix_mechanical"
DELIVER_MECHANICAL: Final = "deliver_mechanical"
FIX_MODEL: Final = "fix_model"
DELIVER_MODEL: Final = "deliver_model"
MECHANICAL: Final = MECHANICAL_BUNDLE
MODEL: Final = MODEL_BUNDLE
CONFLICT: Final = CONFLICT_BUNDLE
TESTS: Final = TESTS_BUNDLE
# 고치는 순서. 충돌, 실패한 테스트가 먼저이고, 그다음은 싼 쪽부터 (9.3)
BUNDLES: Final = (CONFLICT, TESTS, MECHANICAL, MODEL)
# 묶음 → 수정 node, 전달 node. `/fix <묶음>`이 승인하거나 다시 돌린다
FIX_NODES: Final[Mapping[str, str]] = {
    CONFLICT: FIX_CONFLICT, TESTS: FIX_TESTS, MECHANICAL: FIX_MECHANICAL, MODEL: FIX_MODEL,
}  # fmt: skip
DELIVER_NODES: Final[Mapping[str, str]] = {
    CONFLICT: DELIVER_CONFLICT, TESTS: DELIVER_TESTS, MECHANICAL: DELIVER_MECHANICAL,
    MODEL: DELIVER_MODEL,
}  # fmt: skip
# 묶음 → (결과의 상태 키, `/fix`로 승인했거나 다시 돌리게 한 표시의 상태 키)
STATE_KEYS: Final[Mapping[str, tuple[str, str]]] = {
    CONFLICT: ("conflict_fix", "conflict_requested"),
    TESTS: ("test_fix", "tests_requested"),
    MECHANICAL: ("mechanical_fix", "mechanical_requested"),
    MODEL: ("model_fix", "model_requested"),
}
# 작업을 다시 시도할 때 처음부터 하지 않고 이어 가는 node. 앞 node의 결과(검증한 패치)가 저장돼 있다
RESUMABLE: Final = frozenset({DELIVER_CONFLICT, DELIVER_TESTS, DELIVER_MECHANICAL, DELIVER_MODEL})
# 큐의 작업 하나가 여기까지 돌고 다음 작업에 넘긴다: 충돌 풀기, 환경 준비, 검수·테스트와 결과
# 코멘트, 실패를 고치는 회차마다 하나, 수정 묶음마다 하나 (5.6)
STAGE_ENDS: Final = (
    FIX_CONFLICT, DELIVER_CONFLICT, PLAN_ENV, "comment", FIX_TESTS, FIX_COMMENT,
)  # fmt: skip
TEST_SLOTS: Final = 2  # 이 컴퓨터에서 같이 도는 테스트 수
SLOT_DIR: Final = "test-slots"
TOOL_DIR: Final = "tools"  # 도구 캐시 (data_dir 아래, venvs와 같은 자리)
# 긴 단계(환경 준비)가 생존 확인을 남기는 간격. 동기화가 죽은 워커로 보는 기준
# (`sync.heartbeat_timeout_minutes`, 기본 20분)보다 훨씬 짧으면 된다
KEEP_ALIVE_SECONDS: Final = 60
# 체크포인트에서 되살릴 수 있는 상태 타입 (나머지는 langgraph가 막는다)
_STATE_TYPES: Final = (
    ("app.shared.job_pure", "PRJob"),
    ("app.worker.fix.proposal_pure", "ProposalResult"),
    *doc_rules_pure.STATE_TYPES,
    *fix_decision_pure.STATE_TYPES,
    *model_fix_pure.STATE_TYPES,
    *conflict_pure.STATE_TYPES,
    *test_fix_pure.STATE_TYPES,
    *generated_tests_pure.STATE_TYPES,
    *test_run_pure.STATE_TYPES,
    *mcp_pure.STATE_TYPES,
    *merged_fix_pure.STATE_TYPES,
    *fix_pure.STATE_TYPES,
    *rag_pure.STATE_TYPES,
    *rag_switch_pure.STATE_TYPES,
    *pr_check_pure.STATE_TYPES,
    *pr_description_pure.STATE_TYPES,
    *linked_issues_pure.STATE_TYPES,
    *since_pure.STATE_TYPES,
    *use_pure.STATE_TYPES,
)


class FlowState(TypedDict, total=False):
    job: PRJob
    # 지난번에 검사한 커밋 (4.5 "새 커밋의 검사"). 처음 검사하거나 이어지지 않으면 None
    since: Since | None
    rules_read: RulesRead  # 규칙 읽기 → 검사 방법 정하기 → 위반 찾기 사이에만 쓴다
    rule_checks: tuple[RuleOutcome, ...]
    checker_retrievals: tuple[Retrieval, ...]  # 검사기 작성에 넣은 과거 기록 (Found로 옮긴다)
    rag_switch: RagSwitch  # 이 검사의 검색 상태와 이유 (규칙 읽기에서 정함, 6.7)
    doc_rules: DocRules  # 규칙 경로의 결과. 코멘트의 규칙 절은 이 값으로만 그린다
    # PR 단위 확인의 결과 (4.5 끝). PR 규칙이 있는 검사만. 알리기만 하고 수정 경로는 읽지 않는다
    pr_checks: PrChecks
    # PR 설명 확인의 결과 (4.5 끝). `.pipeline.yaml`로 끄지 않은 검사만. 알리기만 한다
    pr_description: PrDescription
    # 이슈 확인의 결과 (4.5 끝). `.pipeline.yaml`로 끄지 않은 검사만. 알리기만 한다
    linked_issues: LinkedIssues
    fix_decisions: Decided  # 위반마다 수정 판단 (테스트 뒤, 4.6)
    # 대상 브랜치를 이미 머지한 PR의 번호와 그 PR이 들어간 브랜치 (4.15 "쌓인 PR"). 없으면 None
    landed: tuple[int, str] | None
    conflict: Conflict | None  # 대상 브랜치와의 충돌 (4.12). 없으면 None
    conflict_fix: ConflictFix | None  # 충돌 해결 묶음의 결과
    conflict_requested: bool
    # 고치는 중인 실패. 수정 → 빌드 → 테스트를 도는 동안만 있다 (4.13)
    test_work: TestWork | None
    # 충돌을 푼 코드의 첫 테스트. 고친 뒤 테스트가 사라졌는지 견준다
    work_run: TestRun | None
    test_fix: TestFix | None  # 실패한 테스트와 회차마다의 원인·결과 (4.13)
    tests_requested: bool
    mechanical_fix: MechanicalFix | None  # 기계적 수정 묶음의 결과. 수정안 PR은 proposals에
    mechanical_requested: bool  # 사람이 `/fix`로 이 커밋의 기계적 묶음을 승인했거나 다시 돌림
    model_fix: ModelFix | None  # 모델 수정 묶음의 결과 (4.7, 4.8)
    model_requested: bool
    # 환경 준비의 결과 (4.5). 본문은 env_plans에 있다
    env: EnvRef
    # PR의 코드가 설치되지 않은 것 때문에 실패해 환경을 다시 만드는 중이면 (설치되지 않은 것, 실패한
    # 출력). 다시 만들고 빌드하면 비운다
    env_failure: tuple[str, str] | None
    env_rounds: int  # 다시 만드는 데 쓴 회차
    test_run: TestRun
    commented: bool
    fix_skill: str  # 승인 대기에서 `/fix`가 고른 묶음
    proposals: dict[str, ProposalResult]  # 묶음 → 수정안 PR
    # 수정안을 머지한 커밋이라 검사하지 않고 검증한 결과를 옮겨 적었다 (`carry_flow`)
    carried: CarriedFrom
    stopped: Literal["stale", "cancelled", "pushed", "next"]


@dataclass
class Built:
    """빌드한 코드. test는 빌드한 환경에서 테스트하고, close는 그 환경을 지운다."""

    run: TestRun
    test: Callable[[], TestRun]
    close: Callable[[], None] = lambda: None


@dataclass
class FixCode:
    """실패한 테스트를 고치는 worktree, 모델이 명령을 돌리는 함수, 고치기 전의 무시된 파일."""

    worktree: Path
    command: PipelineTool | None
    ignored: frozenset[str]
    close: Callable[[], None]


@dataclass(frozen=True)
class Previous:
    """이 PR에서 마지막으로 끝까지 간 검사: PR의 커밋, 그 검사가 본 커밋, 그래프 상태."""

    sha: str
    commit: str
    values: FlowState


@dataclass
class FlowContext:
    store: Store
    github: GitHub
    data_dir: Path
    run_id: int
    comment_id: int | None
    max_memory_gb: float
    backend: ModelBackend  # 모델 구현 (`app/worker/model/model_backend.py`). 워커가 작업마다 넘긴다
    call_maxima: CallMaxima = field(default_factory=CallMaxima)
    sandbox_names: docker_cli.Names = docker_cli.DEFAULT_NAMES
    started: float = field(default_factory=time.monotonic)
    stack: ExitStack = field(default_factory=ExitStack)
    worktree: Path | None = None
    merge_base: str | None = None  # PR이 바꾼 줄을 셀 기준 (repo.Checkout.merge_base)
    previous: Previous | None = None  # 이번 검사가 견줄 지난 검사. 처음부터 볼 때는 None
    # 이 커밋의 끝난 결과가 이미 코멘트에 있다. 다시 검사하는 동안 진행 글로 덮지 않는다
    keep_comment: bool = False
    base: BaseConfig | None = None
    # 의존성 설치가 실패해도(그래프 밖 예외) 코멘트에 규칙 결과를 쓰려고 여기에도 둔다
    doc_rules: DocRules | None = None
    doc_runtime: DocRuntime | None = None
    pr_checks: PrChecks | None = None  # doc_rules와 같은 까닭으로 둔다
    pr_description: PrDescription | None = None  # doc_rules와 같은 까닭으로 둔다
    linked_issues: LinkedIssues | None = None  # doc_rules와 같은 까닭으로 둔다
    # 이 작업에서 읽은 PR 사실 (PR 단위 확인과 PR 설명 확인이 같이 쓴다. 그래프 상태에 넣지 않는다)
    pr_facts: PrFacts | str | None = None
    first_call: int = 0  # 규칙 경로를 시작하기 전 마지막 호출 기록의 id
    dirty: bool = False  # 수정이 worktree를 바꿨다. 다음 수정은 새 worktree에서 한다
    changes_diff: bytes = b""  # 테스트 전에 읽은 PR의 diff (테스트 뒤에는 샌드박스가 바꿀 수 있다)
    run_tests: Callable[..., TestRun] | None = None  # 없으면 run_pr_tests
    rag_model: str = E5_SMALL  # 파이프라인 쪽 `rag.embed_model`. 저장소가 검색을 켰을 때만 쓴다
    # 파이프라인 쪽 `rag.allowed` (`pr-proof rag on|off`). False면 이 컴퓨터에서 검색하지 않는다
    rag_allowed: bool | None = None
    # 파이프라인 쪽 `model.default`. 저장소의 `.pipeline.yaml`이 적지 않은 단계의 모델이다
    default_model: str | None = None
    # 이 작업의 승인 확인이 GitHub에서 읽은 PR 작성자. 규칙 문서를 PR의 것으로 읽을지 정하는 데
    # 쓴다. 없으면 믿지 않는 작성자로 본다
    author: Author | None = None
    # 검수와 같이 시작한 뒤 단계의 결과 (단계 이름 → 결과, `flow_nodes.start_ahead`)
    together: bool = False
    # 실패한 작업을 RQ가 다시 시도하는 것인지
    retrying: bool = False
    ahead: dict[str, Future[Any]] = field(default_factory=dict)
    quiet: bool = False  # 진행 글을 고치지 않는다
    # 앞 PR이 머지된 것으로 보고 미리 하는 검사. 충돌과 테스트만 고치고 수정안 PR은 만들지 않는다
    predicted: bool = False
    # 실패한 테스트를 고치는 동안 테스트가 도는 곳: 대상 브랜치를 합친 worktree, 그 커밋, 합친
    # 대상 브랜치의 커밋. 모델이 고치는 코드와 테스트가 보는 코드가 같다 (4.13)
    merged_on: tuple[Path, str, str] | None = None
    fix_code: FixCode | None = None  # 고치는 중인 코드. 회차와 단계가 바뀌어도 그대로 쓴다
    built: Built | None = None  # 빌드 node가 빌드한 코드. 테스트 node가 그 안에서 돌리고 지운다


def timed(
    ctx: FlowContext, name: str, node: Callable[[Any], Any],
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[Any], Any]:  # fmt: skip
    """단계가 끝날 때(실패해 예외로 나갈 때도) 걸린 시간을 로그와 그 검사의 줄에 남긴다. 시간을
    남기다 실패하면 로그에만 적는다. 단계의 결과와 단계가 낸 예외는 그대로 나간다."""

    def run(state: Any) -> Any:
        start = clock()
        try:
            return node(state)
        finally:
            seconds = clock() - start
            log.info("단계 %s: %.1f초", name, seconds)
            try:
                ctx.store.add_stage_time(ctx.run_id, name, seconds)
            except Exception:  # noqa: BLE001 (기록의 실패가 검사를 바꾸지 않는다)
                log.warning("단계 %s의 시간을 남기지 못함", name, exc_info=True)

    return run


def is_stale_for(ctx: FlowContext, job: PRJob) -> Callable[[], bool]:
    def is_stale() -> bool:
        ctx.store.heartbeat(ctx.run_id)  # 10초마다 불리므로 생존 확인도 같이 남긴다
        return ctx.store.is_stale(job)

    return is_stale


@contextmanager
def keep_alive(ctx: FlowContext, seconds: float = KEEP_ALIVE_SECONDS) -> Iterator[None]:
    """블록 안에서 seconds마다 생존 확인을 남긴다. 테스트처럼 낡았는지를 폴링하지 않는 긴 단계가
    동기화에게 죽은 워커로 보여 같은 커밋이 다시 큐에 들어가지 않게 한다."""
    done = threading.Event()

    def beat() -> None:
        while not done.wait(seconds):
            try:
                ctx.store.heartbeat(ctx.run_id)
            except Exception:  # noqa: BLE001 (생존 확인의 실패가 단계를 멈추지 않는다)
                log.warning("생존 확인을 남기지 못함", exc_info=True)

    thread = threading.Thread(target=beat, name="keep-alive", daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def thread_id(repo_name: str, pr_number: int, head_sha: str) -> str:
    return f"{repo_name}#{pr_number}#{head_sha}"


def thread_config(job: PRJob) -> dict[str, Any]:
    return {"configurable": {"thread_id": thread_id(job.repo, job.pr_number, job.head_sha)}}


def open_checkpointer(data_dir: Path, stack: ExitStack) -> SqliteSaver:
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / CHECKPOINT_DB, check_same_thread=False, timeout=DB_WAIT_S)
    stack.callback(conn.close)
    return SqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=list(_STATE_TYPES)))


def enter_checkout(ctx: FlowContext, job: PRJob) -> None:
    co = ctx.stack.enter_context(
        repo.checkout(
            ctx.data_dir, job.repo, job.pr_number, job.head_sha, job.base_sha,
            base_ref=ctx.github.pr_refs(job.repo, job.pr_number).base_ref,
        )
    )  # fmt: skip
    ctx.worktree = co.path
    ctx.merge_base = co.merge_base
    ctx.dirty = False
    ctx.base = base_config.load(
        co.path, job.base_sha, ctx.max_memory_gb, default_model=ctx.default_model
    )
    try:  # 테스트 전에 읽어 둔다. 테스트 뒤에는 샌드박스의 PR 코드가 바꿀 수 있다
        ctx.changes_diff = (co.path / CHANGES_DIFF).read_bytes()
    except OSError:
        ctx.changes_diff = b""


def ensure_checkout(ctx: FlowContext, job: PRJob) -> None:
    """재개하면 새 프로세스라 worktree와 base 설정이 없다. 수정안 상태를 보려면 필요하다."""
    if ctx.base is None:
        enter_checkout(ctx, job)


def fresh_worktree(ctx: FlowContext, job: PRJob) -> None:
    """수정 단계의 worktree. 재개했거나(지워졌다) 앞 수정이 바꿨으면 새로 만든다."""
    if ctx.worktree is None or ctx.dirty:
        enter_checkout(ctx, job)
    ctx.dirty = True


def progress(ctx: FlowContext, job: PRJob, step: str) -> None:
    if ctx.quiet:
        return
    if ctx.keep_comment:
        ctx.github.set_status(
            job.repo, job.pr_number, ctx.store.pr_head(job), report.CHECKING, ctx.comment_id
        )
        return
    ctx.comment_id = ctx.github.upsert_comment(
        job.repo, job.pr_number, report.render_progress(job.head_sha, step), ctx.comment_id,
        head_sha=job.head_sha, status=report.CHECKING,
    )  # fmt: skip


def rag_switch(ctx: FlowContext, state: FlowState) -> RagSwitch:
    """이 검사의 검색 상태. 규칙 읽기에서 한 번 정해 상태에 두고, 재개한 프로세스도 그 값을
    쓴다. 상태에 없으면(이 값이 생기기 전의 체크포인트) 지금 정한다 (6.7)."""
    saved = state.get("rag_switch")
    if saved is not None:
        return saved
    return memory.switch_for(
        ctx.store, state["job"].repo, ctx.base.repo.rag.enabled, allowed=ctx.rag_allowed
    )


def retriever_for(ctx: FlowContext, job: PRJob, switch: RagSwitch) -> memory.Retriever | None:
    """검색이 켜진 검사만 검색한다 (6.5, 6.7). 꺼져 있으면 memory의 검색 함수를 부르지 않으므로
    chromadb도 임베딩 모델도 쓰지 않는다 (완료 기준 5-8)."""
    if not switch.on:
        return None
    return memory.open_retriever(
        ctx.data_dir, ctx.store, job.repo, ctx.base.repo.rag, EMBED_MODELS[ctx.rag_model]
    )


def doc_runtime(ctx: FlowContext, state: FlowState) -> DocRuntime:
    job = state["job"]
    if ctx.doc_runtime is None:
        models = ctx.base.repo.model
        limits = call_limits(models.calls, **ctx.call_maxima.model_dump())
        ctx.doc_runtime = DocRuntime(
            store=ctx.store,
            budget=CallBudget(ctx.store, job.repo, job.pr_number, job.head_sha, limits),
            models=models,
            backend=ctx.backend,
            sandbox=doc_rules.sandbox_for(
                ctx.data_dir / TOOL_DIR, ctx.base.ruff, ctx.sandbox_names.image
            ),
            ruff=ctx.base.ruff,
            disabled=frozenset(ctx.base.repo.rules.disabled),
            retriever=retriever_for(ctx, job, rag_switch(ctx, state)),
            secrets=tuple(proposal.pipeline_secrets()),
        )
    return ctx.doc_runtime
