"""워커의 작업 흐름 (LangGraph, docs/DESIGN.md 5.1).

    체크아웃 → 규칙 읽기 → 검사 방법 정하기 → 위반 찾기 → 환경 준비 → 모델 판단 → PR 단위 확인
        → PR 설명 확인 → 이슈 확인 → 빌드 → 테스트 → 수정 판단 → 코멘트
        ─┬─ (고칠 위반 없음) → 끝
         ├─ (기본: 바로) 충돌 해결 → 빌드 → 테스트 → 커밋 올리기
         ├─ (기본: 바로) 실패 수정 → 빌드 → 테스트 ─ (통과) → 커밋 올리기
         │                  └──────── 실패 ◀──┴───────┘
         ├─ (기본: 바로) 기계적 수정 → 수정안 PR ─┬→ 수정 코멘트 ─┬─ (남은 묶음 없음) → 끝
         ├─ (기본: 바로) 모델 수정 → 수정안 PR ───┘              └─ 다른 묶음의 대기·수정
         └─ 승인 대기(interrupt, `require_approval: true`) ─ /fix <묶음>

상태·컨텍스트·체크포인트 정의는 `app/worker/flow_state.py`, 각 단계의 node와 분기 함수는
`app/worker/flow_nodes.py`에 있다. 이 모듈은 테스트 실행, 그래프 조립, 체크포인트 기반 실행·재개
진입점을 맡고, 바깥에서 import하던 기호를 그대로 내보낸다.
"""

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from app.shared.job_pure import PRJob
from app.worker import flow_nodes, records
from app.worker.config.access_pure import is_trusted
from app.worker.env import cache_dir, shell, use
from app.worker.env.recipe_pure import Builtin
from app.worker.env.shell import ShellBase
from app.worker.env.subset import Chooser
from app.worker.env.use import PlannedRun
from app.worker.env.use_pure import EnvPlanned, EnvRef, EnvSkipped
from app.worker.fix import fix_decision_pure, proposal
from app.worker.flow_state import (
    _STATE_TYPES,
    AUTHOR_CHECKERS,
    AWAIT_FIX,
    BUILD,
    BUNDLES,
    CHECKPOINT_DB,
    CONFLICT,
    DECIDE,
    DELIVER_CONFLICT,
    DELIVER_MECHANICAL,
    DELIVER_MODEL,
    DELIVER_NODES,
    DELIVER_TESTS,
    DETECT,
    FIND_CONFLICT,
    FIX_COMMENT,
    FIX_CONFLICT,
    FIX_MECHANICAL,
    FIX_MODEL,
    FIX_NODES,
    FIX_TESTS,
    JUDGE,
    LINKED_ISSUES,
    LOAD_RULES,
    MECHANICAL,
    MODEL,
    PLAN_ENV,
    PR_CHECK,
    PR_DESCRIPTION,
    RESUMABLE,
    SLOT_DIR,
    STAGE_ENDS,
    STATE_KEYS,
    TEST,
    TEST_SLOTS,
    TESTS,
    TOOL_DIR,
    Built,
    FlowContext,
    FlowState,
    PendingFix,
    Previous,
    Route,
    doc_runtime,
    enter_checkout,
    is_stale_for,
    open_checkpointer,
    thread_config,
    thread_id,
    timed,
)
from app.worker.git import repo
from app.worker.git.git_pure import TEMPORARY_AUTHOR
from app.worker.lang import python
from app.worker.lang.install_pure import install_failure_outcome
from app.worker.model.model_backend import PipelineTool
from app.worker.report import report
from app.worker.rules import doc_rules, pr_check_pure
from app.worker.rules.doc_rules_pure import Found
from app.worker.sandbox import container, docker_cli, toolcache
from app.worker.store.locks import slot
from app.worker.testing.generated_tests_pure import Suite
from app.worker.testing.test_run_pure import StepRun, TestRun

__all__ = [
    "AUTHOR_CHECKERS",
    "AWAIT_FIX",
    "BUNDLES",
    "CHECKPOINT_DB",
    "DECIDE",
    "DELIVER_CONFLICT",
    "DELIVER_MECHANICAL",
    "DELIVER_MODEL",
    "DELIVER_NODES",
    "DETECT",
    "FIND_CONFLICT",
    "FIX_COMMENT",
    "FIX_CONFLICT",
    "FIX_MECHANICAL",
    "FIX_MODEL",
    "FIX_NODES",
    "JUDGE",
    "LINKED_ISSUES",
    "LOAD_RULES",
    "MECHANICAL",
    "MODEL",
    "PLAN_ENV",
    "PR_CHECK",
    "PR_DESCRIPTION",
    "RESUMABLE",
    "STATE_KEYS",
    "TEST",
    "TOOL_DIR",
    "FlowContext",
    "FlowState",
    "PendingFix",
    "Previous",
    "Route",
    "_STATE_TYPES",
    "build_graph",
    "carry_flow",
    "checked_values",
    "finished_values",
    "open_checkpointer",
    "pending_fix",
    "pending_kind",
    "pr_suite",
    "pr_tests",
    "resume_fix",
    "run_flow",
    "run_pr_tests",
    "shell_for",
    "thread_config",
    "thread_id",
    "timed",
]


def _python_mounts(
    worktree: Path, venv_cache: Path, tool_cache: Path, memory_gb: float, names: docker_cli.Names
) -> tuple[tuple[Path, str], ...]:
    """파이프라인의 Python 실행 방법이 컨테이너에 붙이는 것: 설치한 .venv와 Python 런타임."""
    image = docker_cli.ensure_image(names.image)
    runtime = python.ensure_runtime(tool_cache, names.image)
    venv_dir = python.ensure_venv(
        worktree, image, runtime, cache_dir=venv_cache, tag=names.image, memory_gb=memory_gb
    )
    return (venv_dir, python.VENV_IN_CONTAINER), (runtime.dir, python.RUNTIME_IN_CONTAINER)


def run_pr_tests(
    worktree: Path,
    *,
    job_id: str | None = None,
    is_stale: Callable[[], bool] | None = None,
    venv_cache: Path = python.VENV_CACHE,
    tool_cache: Path = toolcache.TOOL_CACHE,
    memory_gb: float = docker_cli.MEMORY_LIMIT_GB,
    names: docker_cli.Names = docker_cli.DEFAULT_NAMES,
    contexts: bool = False,
    env: PlannedRun | Builtin | EnvSkipped | None = None,
    chooser: Chooser | None = None,
) -> TestRun:
    """테스트 단계. env가 환경 처방이면 층을 갖추고 빌드·테스트한다. 처방이 없다고 정했으면
    (`EnvSkipped`) 그 까닭으로 `no_env`다. 모델이 파이프라인의 Python 실행 방법을 골랐거나
    (`Builtin`) env가 없으면(수정 단계. 그 방법으로 돈 저장소만 온다) 이미지 준비 → Python 런타임
    (도구 캐시) → .venv 준비 → 작업 컨테이너에서 pytest → 결과다.

    Docker 실패와 런타임을 받지 못함은 docker_cli.SandboxError(환경 오류), pip 실패는
    python.DependencyInstallError로 올라간다. 처리는 app/worker/update.py가 정한다.
    """
    if isinstance(env, EnvSkipped):
        return TestRun(unplanned=env.reason, nothing_to_run=env.nothing)
    if isinstance(env, PlannedRun):
        return use.run_planned(
            env, worktree, names=names, job_id=job_id, is_stale=is_stale, chooser=chooser
        )
    mounts = _python_mounts(worktree, venv_cache, tool_cache, memory_gb, names)
    with container.running(
        worktree, mounts, job_id=job_id, memory_gb=memory_gb, names=names
    ) as name:
        return python.run_tests(name, worktree, is_stale=is_stale, contexts=contexts)


def pr_tests(
    ctx: FlowContext,
    job: PRJob,
    worktree: Path | None = None,
    *,
    contexts: bool = False,
    env: EnvRef | None = None,
) -> TestRun:
    """ctx의 worktree(또는 worktree)에서 PR의 테스트를 샌드박스로 돌린다. 테스트 node와 수정 단계,
    코멘트 수정(4.11)이 같이 쓴다. env는 환경 준비가 정한 것이다.

    처방으로 돌리면 ctx의 worktree에 대상 브랜치를 합친 따로 된 worktree에서, 바뀐 파일에 닿는
    테스트만 돈다 (4.14). 빌드가 남긴 파일이 수정안의 변경으로 보이지 않는다.
    """
    kw: dict[str, object] = {"contexts": True} if contexts else {}
    if env is not None:
        kw["env"] = _prepared(ctx, job, env)
        if worktree is None and isinstance(kw["env"], PlannedRun):
            with _merged(ctx, job) as (side, sha, since):
                kw["env"] = replace(kw["env"], head_sha=sha)
                kw["chooser"] = _chooser(ctx, job, since)
                return _run_tests(ctx, job, side, kw)
    return _run_tests(ctx, job, worktree or ctx.worktree, kw)


def _prepared(ctx: FlowContext, job: PRJob, env: EnvRef) -> PlannedRun | Builtin | EnvSkipped:
    """환경의 참조를 돌릴 수 있는 값으로. 의존성 입력을 PR의 것으로 쓸지는 작성자를 믿는지로 정한다.
    믿는지는 규칙 문서를 PR의 것으로 읽을지와 같은 값이다(가드레일이 GitHub에서 읽은 작성자와
    base의 `access.trusted`)."""
    return use.prepare(
        ctx.store, env, base_sha=job.base_sha, head_sha=job.head_sha,
        trusted=is_trusted(ctx.author, ctx.base.access), cache=cache_dir(ctx.data_dir, job.repo),
    )  # fmt: skip


def _chooser(ctx: FlowContext, job: PRJob, since: str) -> Chooser:
    rt = doc_runtime(ctx, {"job": job})
    return Chooser(rt.store, rt.budget, rt.backend.ask, rt.models.env, since)


@contextmanager
def _merged(ctx: FlowContext, job: PRJob) -> Iterator[tuple[Path, str, str]]:
    """ctx의 worktree의 지금 내용(커밋하지 않은 수정까지)에 대상 브랜치의 지금 끝을 합친 커밋의
    worktree, 그 커밋, PR의 변경을 셀 기준. 충돌하면 합치지 않는다."""
    if ctx.merged_on is not None:
        worktree, head, base = ctx.merged_on
    else:
        worktree, head = ctx.worktree, job.head_sha
        base = flow_nodes.base_tip(ctx, job)
    patch = repo.head_diff(worktree)
    if patch:
        with TemporaryDirectory() as scratch:
            tree = repo.patched_tree(worktree, head, patch.encode(), Path(scratch))
        head = repo.commit_tree(worktree, tree, (head,), "fix", TEMPORARY_AUTHOR)
    merged = repo.merge_tree(worktree, head, base)
    if merged.files or merged.problems:
        since = repo.merge_base(worktree, base, head)
    else:
        since = base
        head = repo.commit_tree(worktree, merged.tree, (head, since), "merge", TEMPORARY_AUTHOR)
    with repo.side_worktree(worktree, head) as side:
        yield side, head, since


def pr_build(ctx: FlowContext, job: PRJob, env: EnvRef | None) -> Built:
    """PR의 코드를 빌드해 둔다 (빌드 node). 처방으로 돌리면 대상 브랜치를 합친 따로 된 worktree에서
    빌드하고, 테스트 node가 같은 컨테이너에서 바뀐 파일에 닿는 테스트만 돌린다 (4.14). 처방이
    없으면 빌드 단계가 없고 테스트만 돈다."""
    ready = _prepared(ctx, job, env) if env is not None else None
    if ctx.run_tests is not None or not isinstance(ready, PlannedRun):
        return Built(TestRun(verdict="no_tests"), lambda: _installed(ctx, job, env))
    stack = ExitStack()
    ctx.stack.callback(stack.close)
    side, sha, since = stack.enter_context(_merged(ctx, job))
    is_stale = is_stale_for(ctx, job)

    def in_slot(work: Callable[[], TestRun]) -> TestRun:
        with slot(ctx.data_dir / SLOT_DIR, TEST_SLOTS, is_stale) as free:
            return work() if free else TestRun(test=StepRun("", None, cancelled=True))

    opened: list[use.Built] = []

    def build() -> TestRun:
        opened.append(stack.enter_context(use.built(
            replace(ready, head_sha=sha), side, names=ctx.sandbox_names, job_id=f"{ctx.run_id}",
            is_stale=is_stale,
        )))  # fmt: skip
        return opened[0].run

    run = in_slot(build)
    if not opened:
        return Built(run, lambda: run, stack.close)
    chooser = _chooser(ctx, job, since)
    return Built(run, lambda: in_slot(lambda: opened[0].test(chooser)), stack.close)


def _installed(ctx: FlowContext, job: PRJob, env: EnvRef | None) -> TestRun:
    """처방의 빌드 단계가 없는 테스트. 의존성을 설치하지 못한 것은 환경의 실패로 돌려준다. 네트워크
    탓일 수 있으면 그대로 올려 작업을 다시 시도하게 한다."""
    try:
        return pr_tests(ctx, job, env=env)
    except python.DependencyInstallError as e:
        if install_failure_outcome(e.kind, 2 if ctx.retrying else 1) == "environment":
            raise
        why = report.install_failure_reason(e.kind, e.packages)
        step = StepRun("의존성 설치", None, output=str(e))
        return TestRun(test=step, verdict="unrunnable", unrunnable_why=why)


def _run_tests(
    ctx: FlowContext, job: PRJob, worktree: Path, options: Mapping[str, object]
) -> TestRun:
    is_stale = is_stale_for(ctx, job)
    with slot(ctx.data_dir / SLOT_DIR, TEST_SLOTS, is_stale) as free:
        if not free:
            return TestRun(test=StepRun("", None, cancelled=True))
        return (ctx.run_tests or run_pr_tests)(
            worktree,
            job_id=f"{ctx.run_id}",
            is_stale=is_stale,
            venv_cache=ctx.data_dir / "venvs",
            tool_cache=ctx.data_dir / TOOL_DIR,
            memory_gb=ctx.base.memory_gb,
            names=ctx.sandbox_names,
            **options,
        )


@contextmanager
def shell_for(
    ctx: FlowContext, job: PRJob, env: EnvRef | None, merged: tuple[Path, str] | None = None
) -> Iterator[PipelineTool | None]:
    """위반 판단, 수정 작성, 충돌 해결의 모델이 명령을 돌리는 함수 (4.5, 4.7, 4.12). ctx의
    worktree에 대고, merged(합친 worktree와 그 임시 커밋)가 있으면 그것에 대고 돌린다. 테스트와 같은
    환경에서 돈다. 환경을 정하지 못했으면 None이다. 층을 굽고 컨테이너를 띄우는 일은 모델이 첫
    명령을 부를 때 한다."""
    if not isinstance(env, EnvPlanned):
        yield None
        return
    worktree, sha = merged or (ctx.worktree, job.head_sha)
    at = job.model_copy(update={"head_sha": sha})
    with shell.opened(
        worktree, lambda: _shell_base(ctx, at, worktree, env), names=ctx.sandbox_names,
        is_stale=is_stale_for(ctx, job),
    ) as opened:  # fmt: skip
        yield opened.run


def _shell_base(ctx: FlowContext, job: PRJob, worktree: Path, env: EnvRef) -> ShellBase | str:
    ready = _prepared(ctx, job, env)
    if isinstance(ready, EnvSkipped):
        return ready.reason
    if isinstance(ready, PlannedRun):
        return use.shell_base(ready, worktree, names=ctx.sandbox_names)
    memory_gb = ctx.base.memory_gb
    try:
        mounts = _python_mounts(
            worktree, ctx.data_dir / "venvs", ctx.data_dir / TOOL_DIR, memory_gb, ctx.sandbox_names
        )
    except python.DependencyInstallError as e:
        return str(e)
    return ShellBase(None, mounts, python.shell_env(worktree), memory_gb)


def builtin_run(ctx: FlowContext) -> Callable[[Path], TestRun]:
    """폴더를 파이프라인의 Python 실행 방법으로 돌리는 함수. 환경을 정할 때 base에서 확인하는 데
    쓴다. 의존성을 설치하지 못하면 이 방법이 맞지 않는 것이라 실행 불가로 돌려준다."""

    def run(side: Path) -> TestRun:
        try:
            return (ctx.run_tests or run_pr_tests)(
                side, venv_cache=ctx.data_dir / "venvs", tool_cache=ctx.data_dir / TOOL_DIR,
                memory_gb=ctx.base.memory_gb, names=ctx.sandbox_names,
            )  # fmt: skip
        except python.DependencyInstallError as e:
            return TestRun(verdict="unrunnable", unrunnable_why=str(e))

    return run


def environment_for(ctx: FlowContext, state: FlowState) -> EnvRef:
    """코멘트 작업이 같은 커밋의 검사가 정한 환경을 쓰거나 새로 정한다."""
    return flow_nodes.environment_for(ctx, state, builtin=builtin_run(ctx))


def pr_suite(
    ctx: FlowContext, job: PRJob, generated: Mapping[str, bytes] | None, files: Sequence[str],
    env: EnvRef | None = None,
) -> Suite:  # fmt: skip
    """수정 작성의 테스트 도구와 출구 검사의 테스트 (4.7, 4.8의 6번). generated가 있으면 PR
    head의 따로 된 worktree에 그 테스트 파일만 얹어 고치기 전 코드로 돌린다. env는 수정 전 테스트를
    돌린 환경이다. 처방으로 돌면 파일마다의 결과와 실행한 줄은 비어 있다."""

    def read(run: TestRun, worktree: Path) -> Suite:
        if run.env is not None:
            return Suite(run, {}, {}, {})
        return python.read_suite(run, worktree, files)

    if generated is None:
        return read(pr_tests(ctx, job, contexts=True, env=env), ctx.worktree)
    with repo.side_worktree(ctx.worktree, job.head_sha) as side:
        for rel, data in generated.items():
            (side / rel).parent.mkdir(parents=True, exist_ok=True)
            (side / rel).write_bytes(data)
        return read(pr_tests(ctx, job, side, contexts=True, env=env), side)


def build_graph(ctx: FlowContext, checkpointer: SqliteSaver | None = None):
    tests_for = lambda job, env=None: pr_tests(ctx, job, env=env)  # noqa: E731
    suite_for = lambda job, *args: pr_suite(ctx, job, *args)  # noqa: E731
    open_shell = lambda job, env, merged=None: shell_for(ctx, job, env, merged)  # noqa: E731
    route = lambda state: flow_nodes.route(ctx, state)  # noqa: E731
    after_doc = lambda state: flow_nodes.after_doc_step(ctx, state)  # noqa: E731
    next_fix = lambda state: flow_nodes.next_fix(ctx, state)  # noqa: E731

    fix_targets = [AWAIT_FIX, FIX_CONFLICT, FIX_TESTS, FIX_MECHANICAL, FIX_MODEL, END]
    graph = StateGraph(FlowState)
    graph.add_node("checkout", timed(ctx, "checkout", lambda s: flow_nodes.checkout(ctx, s)))
    graph.add_node(LOAD_RULES, timed(ctx, LOAD_RULES, lambda s: flow_nodes.load_rules(ctx, s)))
    graph.add_node(
        AUTHOR_CHECKERS,
        timed(ctx, AUTHOR_CHECKERS, lambda s: flow_nodes.author_checkers(ctx, s)),
    )
    graph.add_node(DETECT, timed(ctx, DETECT, lambda s: flow_nodes.detect_rules(ctx, s)))

    def judge(state: FlowState) -> FlowState:
        env = state.get("env")
        ahead: dict[str, Callable[[FlowContext], Any]] = {
            PR_DESCRIPTION: lambda c: flow_nodes.describe_pr(c, state),
            LINKED_ISSUES: lambda c: flow_nodes.check_issues(c, state),
        }
        if isinstance(env, EnvPlanned):  # 처방의 테스트는 따로 된 worktree에서 돈다
            ready: Future[Built] = Future()

            def build_ahead(c: FlowContext) -> Built:
                try:
                    ready.set_result(pr_build(c, state["job"], env))
                except BaseException as e:
                    ready.set_exception(e)
                return ready.result()

            ahead[BUILD] = build_ahead
            ahead[TEST] = lambda c: ready.result().test()  # 빌드가 끝나는 대로 그 안에서 돈다
        flow_nodes.start_ahead(ctx, state, ahead)
        return flow_nodes.judge_rules(ctx, state, shell_for=open_shell)

    def describe(state: FlowState) -> FlowState:
        node = lambda: flow_nodes.describe_pr(ctx, state)  # noqa: E731
        out = flow_nodes.take_ahead(ctx, PR_DESCRIPTION, node)
        ctx.pr_description = out.get("pr_description", ctx.pr_description)
        return out

    def issues(state: FlowState) -> FlowState:
        node = lambda: flow_nodes.check_issues(ctx, state)  # noqa: E731
        out = flow_nodes.take_ahead(ctx, LINKED_ISSUES, node)
        ctx.linked_issues = out.get("linked_issues", ctx.linked_issues)
        return out

    graph.add_node(JUDGE, timed(ctx, JUDGE, judge))
    graph.add_node(PR_CHECK, timed(ctx, PR_CHECK, lambda s: flow_nodes.pr_check_rules(ctx, s)))
    graph.add_node(
        PR_DESCRIPTION,
        timed(ctx, PR_DESCRIPTION, describe),
    )
    graph.add_node(
        LINKED_ISSUES,
        timed(ctx, LINKED_ISSUES, issues),
    )
    graph.add_node(
        PLAN_ENV,
        timed(ctx, PLAN_ENV, lambda s: flow_nodes.plan_env(ctx, s, builtin=builtin_run(ctx))),
    )
    graph.add_node(BUILD, timed(ctx, BUILD, lambda s: flow_nodes.build(ctx, s, build_for=pr_build)))
    graph.add_node(TEST, timed(ctx, TEST, lambda s: flow_nodes.test(ctx, s, build_for=pr_build)))
    graph.add_node(DECIDE, timed(ctx, DECIDE, lambda s: flow_nodes.decide_fixes(ctx, s)))
    graph.add_node(
        FIND_CONFLICT, timed(ctx, FIND_CONFLICT, lambda s: flow_nodes.find_conflict(ctx, s))
    )
    graph.add_node("comment", timed(ctx, "comment", lambda s: flow_nodes.comment(ctx, s)))
    graph.add_node(AWAIT_FIX, timed(ctx, AWAIT_FIX, lambda s: flow_nodes.await_fix(ctx, s)))
    graph.add_node(
        FIX_CONFLICT,
        timed(
            ctx,
            FIX_CONFLICT,
            lambda s: flow_nodes.fix_conflict(
                ctx,
                s,
                shell_for=open_shell,
                builtin=builtin_run(ctx),
            ),
        ),  # fmt: skip
    )
    graph.add_node(
        DELIVER_CONFLICT,
        timed(ctx, DELIVER_CONFLICT, lambda s: flow_nodes.deliver_conflict(ctx, s)),
    )
    graph.add_node(
        FIX_TESTS,
        timed(
            ctx,
            FIX_TESTS,
            lambda s: flow_nodes.fix_tests(ctx, s, shell_for=open_shell, build_for=pr_build),
        ),
    )
    graph.add_node(
        DELIVER_TESTS, timed(ctx, DELIVER_TESTS, lambda s: flow_nodes.deliver_tests(ctx, s))
    )
    graph.add_node(
        FIX_MECHANICAL,
        timed(
            ctx, FIX_MECHANICAL, lambda s: flow_nodes.fix_mechanical(ctx, s, tests_for=tests_for)
        ),
    )
    graph.add_node(
        DELIVER_MECHANICAL,
        timed(ctx, DELIVER_MECHANICAL, lambda s: flow_nodes.deliver_mechanical(ctx, s)),
    )
    graph.add_node(
        FIX_MODEL,
        timed(
            ctx,
            FIX_MODEL,
            lambda s: flow_nodes.fix_model(ctx, s, suite_for=suite_for, shell_for=open_shell),
        ),  # fmt: skip
    )
    graph.add_node(
        DELIVER_MODEL,
        timed(ctx, DELIVER_MODEL, lambda s: flow_nodes.deliver_model(ctx, s)),
    )
    graph.add_node(FIX_COMMENT, timed(ctx, FIX_COMMENT, lambda s: flow_nodes.fix_comment(ctx, s)))
    graph.add_edge(START, "checkout")
    graph.add_conditional_edges("checkout", route, {"next": FIND_CONFLICT, "stop": END})
    graph.add_conditional_edges(
        FIND_CONFLICT, lambda s: flow_nodes.after_find(ctx, s), [FIX_CONFLICT, LOAD_RULES, END]
    )
    graph.add_conditional_edges(
        LOAD_RULES, after_doc, {"next": AUTHOR_CHECKERS, "done": PLAN_ENV, "stop": END}
    )
    graph.add_conditional_edges(
        AUTHOR_CHECKERS, after_doc, {"next": DETECT, "done": PLAN_ENV, "stop": END}
    )
    graph.add_conditional_edges(DETECT, route, {"next": PLAN_ENV, "stop": END})
    # 빌드·테스트가 설치되지 않은 것 때문에 실패해 돌아왔으면 다시 빌드로 간다
    graph.add_conditional_edges(
        PLAN_ENV, lambda s: flow_nodes.after_env(ctx, s), [JUDGE, BUILD, END]
    )
    graph.add_conditional_edges(JUDGE, route, {"next": PR_CHECK, "stop": END})
    graph.add_conditional_edges(PR_CHECK, route, {"next": PR_DESCRIPTION, "stop": END})
    graph.add_conditional_edges(PR_DESCRIPTION, route, {"next": LINKED_ISSUES, "stop": END})
    graph.add_conditional_edges(LINKED_ISSUES, route, {"next": BUILD, "stop": END})
    # 처음 검사는 빌드 → 테스트 → 수정 판단으로 간다. 고치는 중이면 실패한 자리에서 수정으로
    # 돌아가고, 고친 코드는 다시 빌드부터 지난다
    worked = (FIX_TESTS, DELIVER_TESTS, DELIVER_CONFLICT)
    after_work = lambda other: lambda s: flow_nodes.after_work(ctx, s, other)  # noqa: E731
    graph.add_conditional_edges(BUILD, after_work(TEST), [TEST, PLAN_ENV, *worked, END])
    graph.add_conditional_edges(TEST, after_work(DECIDE), [DECIDE, PLAN_ENV, *worked, END])
    graph.add_conditional_edges(DECIDE, route, {"next": "comment", "stop": END})
    graph.add_conditional_edges("comment", next_fix, fix_targets)
    graph.add_conditional_edges(
        AWAIT_FIX, flow_nodes.after_await, [FIX_CONFLICT, FIX_TESTS, FIX_MECHANICAL, FIX_MODEL, END]
    )
    # 충돌을 푼 코드도 빌드와 테스트를 지나고, 통과한 뒤에만 올린다
    graph.add_conditional_edges(
        FIX_CONFLICT, after_work(DELIVER_CONFLICT), [BUILD, DELIVER_CONFLICT, END]
    )
    graph.add_conditional_edges(
        DELIVER_CONFLICT,
        lambda s: flow_nodes.after_conflict(ctx, s),
        [FIX_COMMENT, LOAD_RULES, END],
    )
    graph.add_conditional_edges(FIX_TESTS, after_work(DELIVER_TESTS), [BUILD, *worked, END])
    graph.add_conditional_edges(DELIVER_TESTS, route, {"next": FIX_COMMENT, "stop": END})
    graph.add_conditional_edges(FIX_MECHANICAL, route, {"next": DELIVER_MECHANICAL, "stop": END})
    graph.add_conditional_edges(DELIVER_MECHANICAL, route, {"next": FIX_COMMENT, "stop": END})
    graph.add_conditional_edges(FIX_MODEL, route, {"next": DELIVER_MODEL, "stop": END})
    graph.add_conditional_edges(DELIVER_MODEL, route, {"next": FIX_COMMENT, "stop": END})
    graph.add_conditional_edges(FIX_COMMENT, next_fix, fix_targets)
    return graph.compile(checkpointer=checkpointer)


def unfinished(job: PRJob, ctx: FlowContext) -> bool:
    """이 커밋의 검사가 도중에 멈춰 있어 이어서 돌 수 있는지. `/fix` 승인을 기다리는 것은 아니다."""
    with ExitStack() as stack:
        flow = build_graph(ctx, open_checkpointer(ctx.data_dir, stack))
        waiting = set(flow.get_state(thread_config(job)).next)
    return bool(waiting - {START, AWAIT_FIX, "checkout"})


def run_flow(
    job: PRJob, ctx: FlowContext, *, retry: bool = False, resume: bool = False, staged: bool = False
) -> FlowState:
    """검사를 실행한다. resume이면 저장된 상태에서 멈춘 node부터 이어 가고, 아니면 같은 커밋의 이전
    체크포인트를 지우고 처음부터 한다.

    staged면 한 묶음(`STAGE_ENDS`)만 돌고 멈춘다. 남은 것이 있으면 stopped가 "next"다. retry는 같은
    작업을 RQ가 다시 시도하는 것이고, 전달(`deliver_*`)에서 실패했으면 그 node부터 이어 간다 (5.6).

    코멘트까지 가지 못했으면 stopped가 들어 있다. 승인 대기로 멈추면 commented만 있다.
    """
    ends = list(STAGE_ENDS) if staged else None
    ctx.together, ctx.retrying = staged, retry
    with ctx.stack:
        saver = open_checkpointer(ctx.data_dir, ctx.stack)
        config = thread_config(job)
        flow = build_graph(ctx, saver)
        if resume:
            values = flow.get_state(config).values
            enter_checkout(ctx, job)
            # 의존성 설치가 실패했을 때의 코멘트가 보는 앞 묶음의 결과
            ctx.doc_rules = values.get("doc_rules")
            ctx.pr_checks = values.get("pr_checks")
            ctx.pr_description = values.get("pr_description")
            ctx.linked_issues = values.get("linked_issues")
        saved = flow.get_state(config)
        # 전달하던 것과 실패한 테스트를 고치던 것은 멈춘 node부터 이어 간다
        midway = RESUMABLE & set(saved.next) or (saved.next and saved.values.get("test_work"))
        if resume or (retry and midway):
            result = flow.invoke(None, config, interrupt_after=ends)
        else:
            saver.delete_thread(config["configurable"]["thread_id"])
            result = flow.invoke({"job": job}, config, interrupt_after=ends)
        waiting = set(flow.get_state(config).next)
        if staged and waiting == {AWAIT_FIX}:  # 승인 대기는 그 node가 돌아야 기록된다
            result, waiting = flow.invoke(None, config), set()
    if staged and waiting and not result.get("stopped"):
        result["stopped"] = "next"
    if not result.get("commented"):
        result.setdefault("stopped", "stale")
    return result


def checked_values(job: PRJob, ctx: FlowContext) -> Mapping[str, Any]:
    """이 커밋의 규칙 검사가 체크포인트에 남긴 상태(규칙 결과, 테스트 결과 등). 없으면 빈 dict.

    코멘트 수정(4.11)이 같은 커밋에서 이미 한 실행을 되풀이하지 않으려고 읽는다. 그래프를 돌리지
    않는다.
    """
    with ExitStack() as stack:
        saver = open_checkpointer(ctx.data_dir, stack)
        return dict(build_graph(ctx, saver).get_state(thread_config(job)).values)


def finished_values(job: PRJob, ctx: FlowContext) -> tuple[Mapping[str, Any], bool]:
    """이 커밋의 체크포인트 상태와, 그래프가 멈춘 node 없이 코멘트까지 갔는지. 그래프를 돌리지
    않는다. 수정안을 머지한 커밋이 검증한 커밋의 결과를 옮겨 적을 때 읽는다 (`carry_flow`)."""
    with ExitStack() as stack:
        snapshot = build_graph(ctx, open_checkpointer(ctx.data_dir, stack)).get_state(
            thread_config(job)
        )
    values = dict(snapshot.values)
    return values, not snapshot.next and bool(values.get("commented"))


def previous(job: PRJob, ctx: FlowContext) -> Previous | None:
    """이 PR에서 마지막으로 끝까지 간 검사와 그 그래프 상태. 없거나 그 뒤 PR의 대상이 다른
    브랜치로 바뀌었으면 None이다: PR의 변경이 달라져 처음부터 본다."""
    run = ctx.store.finished_run(job.repo, job.pr_number, ctx.run_id)
    if run is None:
        return None
    before, now = run.base, ctx.store.run_base(ctx.run_id)
    if before and now and before.rpartition("@")[0] != now.rpartition("@")[0]:
        return None
    values = checked_values(job.model_copy(update={"head_sha": run.head_sha}), ctx)
    return Previous(run.pr_head or run.head_sha, run.head_sha, values) if values else None


def carry_flow(job: PRJob, ctx: FlowContext, values: FlowState) -> FlowState:
    """수정안을 머지한 커밋에 검증한 결과(values)를 옮겨 적는다. 규칙 검사, 테스트, 수정, 모델
    호출은 하지 않는다 (4.9 "수정안 PR 상태 관리").

    이 커밋의 체크포인트를 values로 채워 수정 판단이 끝난 것처럼 두고 코멘트부터 돌린다. 그래서
    결과 코멘트는 보통의 검사와 같은 길로 그려지고, 이 커밋의 체크포인트(코멘트 수정이 읽는다)와
    위반 기록(다음 커밋의 "작성자가 고친 위반"이 읽는다)도 보통의 검사처럼 남는다. 체크아웃은 base
    설정과 위반 기록의 앞뒤 줄을 읽으려고 한다.
    """
    with ctx.stack:
        saver = open_checkpointer(ctx.data_dir, ctx.stack)
        config = thread_config(job)
        flow = build_graph(ctx, saver)
        saver.delete_thread(config["configurable"]["thread_id"])
        enter_checkout(ctx, job)
        found = values["doc_rules"]
        ctx.doc_rules = found
        if isinstance(found, Found):
            # 수정안이 고친 위반은 작성자가 아니라 수정안이 고친 것이다 (그 채택 기록은 수정안 쪽)
            records.after_detect(
                ctx.store, job, found, ctx.worktree, proposal.pipeline_secrets(), merged_fix=True
            )
        config = flow.update_state(config, {**values, "job": job, "since": None}, as_node=DECIDE)
        result = flow.invoke(None, config)
    if not result.get("commented"):
        result.setdefault("stopped", "stale")
    return result


def _awaiting_skills(value: object) -> list[str]:
    if not isinstance(value, dict):
        return []
    if "skills" in value:
        return list(value["skills"])
    return [value["skill"]] if "skill" in value else []  # 2단계 전 체크포인트 ({"skill": "lint"})


def _rerun(values: Mapping[str, Any], bundle: str, *, blocked: str = "") -> bool:
    """그 묶음에 `/fix`로 다시 돌릴 것이 있는지.

    기계적 수정과 충돌 해결은 수정안을 내지 못하고 끝난 경우에만 다시 돌린다. 모델 묶음은 머지된
    수정안 커밋이 아니면, 실패·호출 상한뿐 아니라 지난 판단이 `skip`했거나 이미 수정안 PR이 열려
    있는 커밋도 사람이 `/fix`로 다시 시도·갱신할 수 있다 (pr-proof#149).
    """
    fix = values.get(STATE_KEYS[bundle][0])
    failed = fix is not None and not fix.ready
    if bundle != MODEL:
        return failed
    if blocked == "merged":
        return False
    decided = values.get("fix_decisions")
    has_model_candidates = decided is not None and any(
        d.method != MECHANICAL
        and not (d.action == "skip" and d.reason in fix_decision_pure.TABLE_SKIPS)
        for d in decided.decisions
    )
    return (
        failed
        or has_model_candidates
        or doc_rules.judge_left(values.get("doc_rules"))
        or pr_check_pure.judge_left(values.get("pr_checks"))
    )


def pending_fix(job: PRJob, ctx: FlowContext, saver: SqliteSaver, bundle: str) -> PendingFix | None:
    """이 커밋에 그 묶음의 재개할 수정이 있는지. 승인 대기 중이거나, 수정·전달 도중 실패해 다시
    시도할 수 있거나, 수정안을 내지 못하고 끝나 다시 돌릴 수 있다."""
    snapshot = build_graph(ctx, saver).get_state(thread_config(job))
    blocked = proposal.blocked_by_history(ctx.store, job.repo, job.pr_number, bundle, job.head_sha)[
        0
    ]
    if AWAIT_FIX in snapshot.next and snapshot.interrupts:
        if bundle in _awaiting_skills(snapshot.interrupts[0].value):
            return "awaiting"
        # 다른 묶음이 승인을 기다려도 이 묶음은 다시 돌릴 수 있다. 끝나면 다시 그 승인을 기다린다
        return "rerun" if _rerun(snapshot.values, bundle, blocked=blocked) else None
    if FIX_NODES[bundle] in snapshot.next or DELIVER_NODES[bundle] in snapshot.next:
        return "interrupted_fix"
    work = snapshot.values.get("test_work")
    if snapshot.next and work and bundle == (CONFLICT if work.conflict else TESTS):
        return "interrupted_fix"  # 고친 코드를 빌드하거나 테스트하던 중이다
    if snapshot.next:
        return None
    return "rerun" if _rerun(snapshot.values, bundle, blocked=blocked) else None


def pending_kind(job: PRJob, ctx: FlowContext, bundle: str) -> PendingFix | None:
    with ExitStack() as stack:
        return pending_fix(job, ctx, open_checkpointer(ctx.data_dir, stack), bundle)


def resume_fix(job: PRJob, ctx: FlowContext, approval: dict[str, Any]) -> FlowState | None:
    """멈춰 있던 그래프를 approval["skill"] 묶음의 수정부터 이어서 실행한다. 없으면 None.

    수정안을 내지 못하고 끝난 수정(검증 실패 등)은 수정 판단부터 다시 돈다. 모델 묶음은 호출
    상한으로 정하지 못한 판단을 다시 묻고 새 시도 세대로 고친다. 테스트 결과와 다른 묶음의 결과는
    그대로 둔다.
    """
    bundle = approval["skill"]
    with ctx.stack:
        saver = open_checkpointer(ctx.data_dir, ctx.stack)
        pending = pending_fix(job, ctx, saver, bundle)
        if pending is None:
            return None
        graph = build_graph(ctx, saver)
        config = thread_config(job)
        if pending == "rerun":
            result_key, requested_key = STATE_KEYS[bundle]
            values = graph.get_state(config).values
            # 호출 상한으로 남은 모델 판단이 있으면 모델 판단부터, PR 단위 판단만 남았으면 PR 단위
            # 확인부터, 아니면 수정 판단부터 다시 돈다
            after = TEST
            if doc_rules.judge_left(values.get("doc_rules")):
                after = DETECT
            elif pr_check_pure.judge_left(values.get("pr_checks")):
                after = JUDGE
            config = graph.update_state(
                config, {result_key: None, requested_key: True}, as_node=after
            )
        command = Command(resume=approval) if pending == "awaiting" else None
        result = graph.invoke(command, config)
    if ctx.store.is_stale(job):
        result.setdefault("stopped", "stale")
    return result
