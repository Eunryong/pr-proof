"""작업 흐름 그래프의 단계별 node와 분기 함수 (docs/DESIGN.md 5.1, 5.2).

각 함수는 `FlowContext`와 `FlowState`를 받아 다음 상태 갱신(또는 분기 이름)을 돌려준다.
`app/worker/graph.py`의 `build_graph`가 이 함수들을 묶어 LangGraph로 조립한다.
"""

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any

from langgraph.graph import END
from langgraph.types import interrupt

from app.shared.job_pure import PRJob
from app.worker import records
from app.worker.config.access_pure import Author, is_trusted
from app.worker.core.diff_pure import same_changes
from app.worker.env import cache_dir, default_limits, missing, use
from app.worker.env.changes import fit_to_pr
from app.worker.env.plan import EnvPlan, EnvUnplanned, PrTarget, plan_environment
from app.worker.env.plan_pure import MAX_ROUNDS, pr_failure_note
from app.worker.env.recipe_pure import EnvRecipe
from app.worker.env.use_pure import EnvPlanned, EnvRef
from app.worker.fix import (
    conflict,
    decide,
    mechanical_fix,
    model_fix,
    model_fix_pure,
    proposal,
    scope,
    test_fix,
    test_fix_pure,
)
from app.worker.fix.conflict_pure import ConflictFix, merge_title
from app.worker.fix.fix_decision_pure import SafetyNet, open_targets
from app.worker.fix.model_fix_pure import Picked
from app.worker.fix.proposal_pure import ProposalResult
from app.worker.fix.test_fix_pure import TestFix, TestWork
from app.worker.flow_state import (
    AWAIT_FIX,
    BUILD,
    BUNDLES,
    CONFLICT,
    DELIVER_CONFLICT,
    DELIVER_TESTS,
    FIX_COMMENT,
    FIX_CONFLICT,
    FIX_NODES,
    FIX_TESTS,
    JUDGE,
    LOAD_RULES,
    MECHANICAL,
    MODEL,
    PLAN_ENV,
    STATE_KEYS,
    TEST,
    TESTS,
    Built,
    FixCode,
    FlowContext,
    FlowState,
    Route,
    doc_runtime,
    ensure_checkout,
    enter_checkout,
    fresh_worktree,
    keep_alive,
    progress,
    rag_switch,
)
from app.worker.git import repo, stack, stack_pure
from app.worker.git.git_pure import TEMPORARY_AUTHOR
from app.worker.git.lanes_pure import OpenPull
from app.worker.lang import python
from app.worker.model.model_backend import PipelineTool, fix_unavailable
from app.worker.report import report
from app.worker.report.report import FixView
from app.worker.rules import (
    detect,
    doc_rules,
    doc_rules_pure,
    linked_issues,
    linked_issues_pure,
    pr_check,
    pr_check_pure,
    pr_description,
    pr_description_pure,
    run_check,
    run_check_pure,
)
from app.worker.rules.checker_authoring_pure import Checked
from app.worker.rules.doc_rules_pure import DocRules, Found, RulesRead
from app.worker.rules.pr_check_pure import PrFacts
from app.worker.rules.since_pure import LastCheck, Since, shown_for
from app.worker.store import rag_switch_pure
from app.worker.store.call_budget_pure import RulesetScope
from app.worker.store.locks import exclusive
from app.worker.store.rag_pure import Retrieval
from app.worker.testing.generated_tests_pure import Suite
from app.worker.testing.test_lines import format_test_line
from app.worker.testing.test_run_pure import TestRun

TestsFn = Callable[[PRJob, EnvRef | None], TestRun]
BuildFn = Callable[[FlowContext, PRJob, EnvRef | None], Built]
BuiltinFn = Callable[[Path], TestRun]  # 폴더를 파이프라인의 Python 실행 방법으로 돌린다
SuiteFn = Callable[[PRJob, Mapping[str, bytes] | None, Sequence[str], EnvRef | None], Suite]
# 모델이 샌드박스에서 명령을 돌리는 함수를 여는 것. 돌릴 환경이 없으면 None을 준다
ShellFn = Callable[..., AbstractContextManager[PipelineTool | None]]


log = logging.getLogger(__name__)


def _doc_rules_done(ctx: FlowContext, result: DocRules) -> FlowState:
    ctx.doc_rules = result  # 의존성 설치가 실패해도(그래프 밖 예외) 코멘트에 보인다
    return {"doc_rules": result}


def _pr_facts(ctx: FlowContext, job: PRJob) -> PrFacts | str:
    """이 작업의 PR 사실. 처음 부를 때 한 번 읽는다 (GitHub 조회 한 번)."""
    if ctx.pr_facts is None:
        ctx.pr_facts = pr_check.gather(
            ctx.worktree, ctx.merge_base or job.base_sha, job.head_sha, github=ctx.github,
            store=ctx.store, repo_name=job.repo, pr_number=job.pr_number,
        )  # fmt: skip
    return ctx.pr_facts


def checkout(ctx: FlowContext, state: FlowState) -> FlowState:
    enter_checkout(ctx, state["job"])
    return {"since": _since(ctx, state["job"])}


def _since(ctx: FlowContext, job: PRJob) -> Since | None:
    """이번 검사가 견줄 지난 검사 (4.5 "새 커밋의 검사"). 지난 커밋에서 이어지지 않거나(강제 push)
    대상 브랜치를 합칠 수 없으면 None이고 PR 전체를 본다."""
    checked = _checked(ctx)
    if checked is None or not repo.is_ancestor(ctx.worktree, checked.sha, job.head_sha):
        return None
    try:
        merged = repo.merge_tree(ctx.worktree, checked.commit, ctx.merge_base)
    except repo.GitError as e:
        log.warning("지난 검사의 커밋을 읽지 못해 PR 전체를 봄: %s", e)
        return None
    if merged.files or merged.problems:
        return None
    files = len(repo.changed_paths(ctx.worktree, merged.tree, job.head_sha))
    log.info("%s#%s %s: %s 뒤로 바뀐 파일 %d개만 봄", job.repo, job.pr_number, job.head_sha[:7],
             checked.sha[:7], files)  # fmt: skip
    return Since(checked, merged.tree, shown_for(checked, ctx.store.pr_head(job), files))


def _checked(ctx: FlowContext) -> LastCheck | None:
    found = ctx.previous
    if found is None:
        return None
    values, since = found.values, found.values.get("since")
    if not values.get("commented"):
        # 같은 커밋을 다시 검사하다 멈췄다. 그 검사가 견주던 것을 쓴다
        return since.checked if since is not None else None
    return LastCheck(
        found.sha, found.commit, values.get("doc_rules"), values.get("pr_description"),
        values.get("linked_issues"), render(ctx, values).problems,
        since.shown if since is not None else None,
    )  # fmt: skip


def _diff_since(ctx: FlowContext, state: FlowState) -> str | None:
    """지난번에 검사한 커밋 뒤로 이 PR이 바꾼 것. 견줄 지난 검사가 없으면 None."""
    since = state.get("since")
    if since is None:
        return None
    return repo.tree_diff(ctx.worktree, since.tree, state["job"].head_sha)


def _judged_before(ctx: FlowContext, state: FlowState) -> dict[str, Any]:
    diff = _diff_since(ctx, state)
    return {} if diff is None else {"before": state["since"].checked.doc_rules, "since": diff}


def load_rules(ctx: FlowContext, state: FlowState) -> FlowState:
    """규칙 문서와 base의 도구 설정을 읽는다 (5.1 load_rules). 규칙이 없으면 여기서 끝난다.
    믿는 작성자의 PR이 규칙 문서를 고쳤으면 그 PR의 문서를 읽는다 (4.3)."""
    job = state["job"]
    progress(ctx, job, "규칙 읽기")
    ctx.first_call = doc_rules.last_call_id(ctx.store, job.repo, job.pr_number)
    switch = rag_switch(ctx, state)
    if switch.missing_extras:
        log.warning("%s %s", job.repo, rag_switch_pure.describe(switch))
    rt = doc_runtime(ctx, {**state, "rag_switch": switch})
    if rt.retriever is not None:  # 검색을 켠 첫 검사에서 폴더를 만들고 밀린 기록을 넣는다 (6.5)
        rt.retriever.prepare()
    read = doc_rules.read(
        ctx.worktree, job.base_sha, ctx.base.repo.rules, rt, ctx.changes_diff,
        head_sha=job.head_sha, fork_sha=ctx.merge_base,
        trusted=is_trusted(ctx.author, ctx.base.access),
    )  # fmt: skip
    if isinstance(read, RulesRead):
        return {"rules_read": read, "rag_switch": switch}
    return {**_doc_rules_done(ctx, read), "rag_switch": switch}


def author_checkers(ctx: FlowContext, state: FlowState) -> FlowState:
    """규칙마다 도구나 검사기를 정하거나 저장한 것을 쓴다 (5.1 plan_checks, author_checker)."""
    job = state["job"]
    used: list[Retrieval] = []
    outcomes = doc_rules.author(
        state["rules_read"], doc_runtime(ctx, state), is_stale=lambda: ctx.store.is_stale(job),
        on_retrieval=used.append,
    )  # fmt: skip
    if isinstance(outcomes, tuple):
        return {"rule_checks": outcomes, "checker_retrievals": tuple(used)}
    return _doc_rules_done(ctx, outcomes)


def detect_rules(ctx: FlowContext, state: FlowState) -> FlowState:
    """채택한 도구와 검사기를 PR이 바꾼 파일에 돌린다 (5.1 detect). 바뀐 줄의 위반만 남긴다."""
    result = doc_rules.find(
        state["rules_read"], state["rule_checks"], ctx.worktree, ctx.changes_diff,
        doc_runtime(ctx, state), since_call=ctx.first_call,
        retrievals=state.get("checker_retrievals", ()),
    )  # fmt: skip
    return _doc_rules_done(ctx, result)


def start_ahead(
    ctx: FlowContext, state: FlowState, nodes: Mapping[str, Callable[[FlowContext], Any]]
) -> None:
    """모델 판단을 기다리지 않아도 되는 뒤 단계를 같이 시작한다. 결과는 그 단계의 차례에
    `take_ahead`로 꺼낸다. 작업이 도중에 끝나면 worktree를 지우기 전에 모두 멈추기를 기다린다."""
    if not ctx.together:
        return
    ensure_checkout(ctx, state["job"])
    doc_runtime(ctx, state)  # 같이 도는 단계가 하나를 나눠 쓴다
    quiet = replace(ctx, quiet=True)
    pool = ctx.stack.enter_context(ThreadPoolExecutor(max_workers=len(nodes)))

    def run(name: str, node: Callable[[FlowContext], Any]) -> Any:
        started = time.monotonic()
        try:
            return node(quiet)
        finally:
            log.info("같이 돈 단계 %s: %.1f초", name, time.monotonic() - started)

    for name, node in nodes.items():
        ctx.ahead[name] = pool.submit(run, name, node)


def take_ahead(ctx: FlowContext, name: str, node: Callable[[], Any]) -> Any:
    """같이 시작해 둔 단계의 결과. 시작해 두지 않았으면 지금 돌린다."""
    started = ctx.ahead.pop(name, None)
    return node() if started is None else started.result()


def judge_rules(ctx: FlowContext, state: FlowState, *, shell_for: ShellFn) -> FlowState:
    """검사기를 만들지 못한 규칙을 모델이 바뀐 hunk에 대해 본다 (5.1 detect의 모델 판단, 4.5).

    그 뒤 사람이 닫은 수정안이 고친 줄에 표시하고(4.6 표의 첫 줄), 작성자가 고친 이전 위반과
    이번 위반을 기록한다 (4.10). 모델은 앞의 환경 준비가 정한 환경에서 명령을 돌려 볼 수 있다.
    """
    job, result = state["job"], state.get("doc_rules")
    if not isinstance(result, Found):
        return {}
    ensure_checkout(ctx, job)  # `/fix`가 이어 할 때는 새 프로세스다
    if any(isinstance(o, doc_rules_pure.RuleJudged) for o in result.outcomes):
        progress(ctx, job, "모델 판단, 테스트" if TEST in ctx.ahead else "모델 판단")
        with shell_for(job, state.get("env")) as command:
            result = doc_rules.judge(
                result, ctx.worktree, ctx.changes_diff, doc_runtime(ctx, state),
                is_stale=lambda: ctx.store.is_stale(job), command=command,
                **_judged_before(ctx, state),
            )  # fmt: skip
    return _judged(ctx, job, result)


def _judged(ctx: FlowContext, job: PRJob, result: Found) -> FlowState:
    result = records.mark_rejected(ctx.store, job, result)
    merged_fix = any(
        p.state == "merged" and p.merge_commit == job.head_sha
        for p in ctx.store.proposals(job.repo, job.pr_number)
    )
    records.after_detect(
        ctx.store, job, result, ctx.worktree, proposal.pipeline_secrets(),
        merged_fix=merged_fix,
    )  # fmt: skip
    return _doc_rules_done(ctx, result)


def pr_check_rules(ctx: FlowContext, state: FlowState) -> FlowState:
    """확인 대상이 `pr`인 규칙을 PR 자체에 대해 본다 (4.5 끝). PR 규칙이 없으면 PR의 글을 읽지
    않는다. 가드레일(8.6)이 들인 작업에서만 이 node까지 온다. `/fix`가 남은 PR 단위 판단을 이어
    할 때도 이 node를 지난다."""
    job, found = state["job"], state.get("doc_rules")
    rules_ = pr_check.pr_rules(found)
    if not rules_:
        return {}
    ensure_checkout(ctx, job)
    progress(ctx, job, "PR 단위 확인")
    rt = doc_runtime(ctx, state)
    read = state.get("rules_read")
    scope = RulesetScope(read.key, len(read.rules)) if read is not None else RulesetScope("pr")
    facts = _pr_facts(ctx, job)
    tools = pr_check.Tools(
        store=rt.store, budget=rt.budget, ask=rt.backend.ask, sandbox=rt.sandbox,
        plan_model=rt.models.checker, judge_model=rt.models.judge, ruleset=scope,
    )  # fmt: skip
    known = len(found.violations) if isinstance(found, Found) else 0
    result = pr_check.check(
        rules_, facts, tools, known=known, is_stale=lambda: ctx.store.is_stale(job)
    )
    result, moved = pr_check_pure.for_code(result)
    ctx.pr_checks = result
    if not moved:
        return {"pr_checks": result}
    found = doc_rules.judge_moved(
        found, moved, ctx.worktree, ctx.changes_diff, rt,
        is_stale=lambda: ctx.store.is_stale(job), **_judged_before(ctx, state),
    )  # fmt: skip
    return {"pr_checks": result, **_judged(ctx, job, found)}


def describe_pr(ctx: FlowContext, state: FlowState) -> FlowState:
    """PR 글(제목, 본문, 커밋 메시지)과 diff를 모델이 견준다 (4.5 끝). 팀 문서의 규칙과 따로
    돌고(규칙이 없어도), 알리기만 한다. 가드레일(8.6)이 들인 작업에서만 이 node까지 와서 PR 글을
    읽는다. `.pipeline.yaml`의 `pr_description.enabled: false`면 돌지 않는다. `/fix`가 앞
    node부터 다시 돌 때 이미 견준 결과가 있으면(호출 상한으로 남은 것이 아니면) 그대로 둔다."""
    job = state["job"]
    if not ctx.base.repo.pr_description.enabled:
        return {}
    saved = state.get("pr_description")
    if saved is not None and not pr_description_pure.description_left(saved):
        return {}
    ensure_checkout(ctx, job)
    progress(ctx, job, "PR 설명 확인")
    rt, found = doc_runtime(ctx, state), state.get("doc_rules")
    facts = _pr_facts(ctx, job)
    pipeline = () if isinstance(facts, str) else pr_description.pipeline_diffs(ctx.worktree, facts)
    before, diff = None, _diff_since(ctx, state)
    if diff is not None:
        checked = state["since"].checked
        before = pr_description.Before(checked.sha, checked.description, diff)
    result = pr_description.check(
        facts, ctx.changes_diff.decode("utf-8", errors="replace"), ctx.worktree,
        pr_description.Tools(
            store=rt.store, budget=rt.budget, read_code=rt.backend.reading,
            model=rt.models.judge, max_diff_chars=rt.backend.capabilities.max_diff_chars,
        ),
        pipeline=pipeline, known=len(found.violations) if isinstance(found, Found) else 0,
        is_stale=lambda: ctx.store.is_stale(job), before=before,
    )  # fmt: skip
    ctx.pr_description = result
    return {"pr_description": result}


def check_issues(ctx: FlowContext, state: FlowState) -> FlowState:
    """PR이 닫겠다고 한 이슈가 요구한 것과 diff를 모델이 견준다 (4.5 끝). 규칙과 따로 돌고,
    알리기만 한다. 가드레일(8.6)이 들인 작업에서만 이 node까지 와서 이슈를 읽는다. 연결된 이슈가
    없으면 모델을 부르지 않는다. `.pipeline.yaml`의 `linked_issues.enabled: false`면 돌지
    않는다. `/fix`가 앞 node부터 다시 돌 때 이미 견준 결과가 있으면(호출 상한으로 남은 것이
    아니면) 그대로 둔다."""
    job = state["job"]
    if not ctx.base.repo.linked_issues.enabled:
        return {}
    saved = state.get("linked_issues")
    if saved is not None and not linked_issues_pure.issues_left(saved):
        return {}
    ensure_checkout(ctx, job)
    linked = linked_issues.read(ctx.github, job.repo, job.pr_number)
    # 연결된 이슈가 없으면 진행 글을 고치지 않는다 (GitHub 호출 하나를 아낀다)
    if not isinstance(linked, str) and linked.issues:
        progress(ctx, job, "이슈 확인")
    before, diff = None, _diff_since(ctx, state)
    if diff is not None:
        checked = state["since"].checked
        before = linked_issues.Before(checked.sha, checked.issues, diff)
    rt, found = doc_runtime(ctx, state), state.get("doc_rules")
    result = linked_issues.check(
        linked, job.repo,
        ctx.changes_diff.decode("utf-8", errors="replace"), ctx.worktree,
        linked_issues.Tools(
            store=rt.store, budget=rt.budget, read_code=rt.backend.reading,
            model=rt.models.judge, max_diff_chars=rt.backend.capabilities.max_diff_chars,
        ),
        known=len(found.violations) if isinstance(found, Found) else 0,
        is_stale=lambda: ctx.store.is_stale(job), before=before,
    )  # fmt: skip
    ctx.linked_issues = result
    return {"linked_issues": result}


def after_doc_step(ctx: FlowContext, state: FlowState) -> str:
    if state.get("stopped") or ctx.store.is_stale(state["job"]):
        return "stop"
    return "done" if "doc_rules" in state else "next"


def plan_env(ctx: FlowContext, state: FlowState, *, builtin: BuiltinFn) -> FlowState:
    """저장소를 무엇으로 빌드하고 테스트할지 모델이 정하거나 저장한 것을 쓴다 (4.5).

    답은 환경 처방이거나 파이프라인의 Python 실행 방법(builtin)이다. 언어나 파일 이름으로
    미리 가르지 않는다. 답은 base에만 의존해 저장소 단위로 저장하고, 기댄 파일이 그대로면 모델도
    설치도 부르지 않는다. 새 커밋이 와도 멈추지 않는다(구운 층은 다음 커밋에도 쓴다). 낡은 커밋이면
    다음 분기가 멈춘다.
    """
    job = state["job"]
    ensure_checkout(ctx, job)
    if failure := state.get("env_failure"):
        fixing(ctx, state, "설치되지 않은 것이 있어 환경을 다시 만듦")
        used = state.get("env_rounds", 0)
        env = state["env"]
        target = PrTarget(
            job.pr_number, job.head_sha, env.plan_id,
            pr_failure_note(env.plan_id, *failure),
        )  # fmt: skip
        plan = _plan(ctx, state, builtin, pr=target, max_rounds=MAX_ROUNDS - used)
        if isinstance(plan, EnvUnplanned):  # 회차를 다 썼다. 지금 환경에서 코드를 고치러 간다
            log.warning("환경을 다시 만들지 못함: %s", plan.reason)
            return {"env_rounds": MAX_ROUNDS}
        spent = sum(1 for r in plan.rounds if r.number)
        return {"env": use.ref_of(plan), "env_rounds": used + spent}
    progress(ctx, job, "환경 준비")
    return {"env": environment_for(ctx, state, builtin=builtin)}


def after_env(ctx: FlowContext, state: FlowState) -> str:
    if route(ctx, state) == "stop":
        return END
    return BUILD if state.get("env_failure") else JUDGE


def _not_installed(ctx: FlowContext, state: FlowState, run: TestRun) -> FlowState | None:
    """실패가 설치되지 않은 패키지 탓이면 환경을 다시 만들러 가는 상태. 환경의 회차를 다 썼으면
    None이다(코드를 고치러 간다). PR의 출력으로 설치할 것을 정하므로 믿는 작성자의 PR만이다(위협
    T40)."""
    env, used = state.get("env"), state.get("env_rounds", 0)
    if (
        run.status not in ("failed", "build_failed", "unrunnable") or run.memory_exceeded
        or used >= MAX_ROUNDS or not is_trusted(ctx.author, ctx.base.access)
        or not isinstance(env, EnvPlanned) or (found := use.stored(ctx.store, env.plan_id)) is None
    ):  # fmt: skip
        return None
    job, rt, output = state["job"], doc_runtime(ctx, state), test_fix_pure.failure_output(run)
    why = missing.not_installed(
        found[0], output, ctx.fix_code.worktree if ctx.fix_code is not None else ctx.worktree,
        head_sha=job.head_sha, store=rt.store, budget=rt.budget, model=rt.models.env,
        read_code=rt.backend.reading,
    )  # fmt: skip
    if not why:
        return None
    if ctx.fix_code is not None:  # 모델의 명령 환경도 새 환경으로 다시 연다
        ctx.fix_code.close()
    out: FlowState = {"env_failure": (why, output)}
    if (work := state.get("test_work")) is not None:
        out["test_work"] = replace(work, next="build")
    return out


def environment_for(ctx: FlowContext, state: FlowState, *, builtin: BuiltinFn) -> EnvRef:
    """이 작업을 돌릴 환경의 참조. base의 환경을 정하고, 믿는 작성자의 PR이면 PR이 바꾼 것에 맞춘다.
    상태에 정해 둔 것이 있으면 그것이고, 정하지 못했던 것(호출 상한 등)은 다시 정한다."""
    if isinstance(known := state.get("env"), EnvPlanned):
        return known
    job, env = state["job"], use.ref_of(_plan(ctx, state, builtin))
    if not is_trusted(ctx.author, ctx.base.access):  # PR의 글로 설치할 것을 정하지 않는다 (T40)
        return env
    rt = doc_runtime(ctx, state)
    with keep_alive(ctx):
        return fit_to_pr(
            ctx.worktree, env, number=job.pr_number, base_sha=job.base_sha, head_sha=job.head_sha,
            store=rt.store, budget=rt.budget, model=rt.models.env, read_code=rt.backend.reading,
            replan=lambda target: _plan(ctx, state, builtin, pr=target),
        )  # fmt: skip


def _plan(
    ctx: FlowContext, state: FlowState, builtin: BuiltinFn, *,
    pr: PrTarget | None = None, max_rounds: int = MAX_ROUNDS,
) -> EnvPlan:  # fmt: skip
    job, rt = state["job"], doc_runtime(ctx, state)
    # 같은 저장소의 PR이 나란히 오면 하나만 정하고 나머지는 저장된 답을 쓴다
    turn = exclusive(ctx.data_dir / "locks" / f"env-{job.repo.replace('/', '__')}")
    with keep_alive(ctx), turn:
        return plan_environment(
            ctx.worktree, job.base_sha, store=rt.store, budget=rt.budget, model=rt.models.env,
            read_code=rt.backend.reading, limits=default_limits(), builtin=builtin,
            names=ctx.sandbox_names, cache=cache_dir(ctx.data_dir, job.repo),
            pr=pr, max_rounds=max_rounds,
        )  # fmt: skip


def build(ctx: FlowContext, state: FlowState, *, build_for: BuildFn) -> FlowState:
    """코드를 빌드한다. 처음 검사와 고친 뒤의 확인이 같은 node를 지난다. 빌드 단계는 바뀐 것과
    상관없이 모두 돌린다."""
    job, work = state["job"], state.get("test_work")
    if work is None:
        progress(ctx, job, "빌드")
        ctx.built = take_ahead(ctx, BUILD, lambda: build_for(ctx, job, state.get("env")))
        return {"stopped": "cancelled"} if ctx.built.run.cancelled else {"env_failure": None}
    open_fix_code(ctx, state)
    fixing(ctx, state, f"{_worked_on(work)} 빌드")
    ctx.built = build_for(ctx, job, state.get("env"))
    run = ctx.built.run
    if run.cancelled:
        return {"stopped": "cancelled"}
    if (again := _not_installed(ctx, state, run)) is not None:
        _close_built(ctx)
        return again
    work = test_fix.after_build(job, work, run, **_judging(ctx, state))
    log.info("테스트 수정 %d회차 빌드: %s", work.attempt, run.status)
    if work.next != "test":
        _close_built(ctx)
    return {**_worked(ctx, state, work), "env_failure": None}


def _worked_on(work: TestWork) -> str:
    return f"고친 코드 ({work.attempt}번째 수정)" if work.attempt else "충돌을 푼 코드"


def _close_built(ctx: FlowContext) -> None:
    if ctx.built is not None:
        ctx.built.close()
        ctx.built = None


def _judging(ctx: FlowContext, state: FlowState) -> dict[str, Any]:
    return {
        "store": ctx.store, "secrets": proposal.pipeline_secrets(),
        "max_attempts": ctx.base.repo.fix.max_retries,
    }  # fmt: skip


def _worked(ctx: FlowContext, state: FlowState, work: TestWork) -> FlowState:
    """한 단계를 지난 상태. 끝났으면 결과를 저장하고 고치던 코드를 지운다."""
    if work.next != "done":
        return {"test_work": work}
    code, job = ctx.fix_code, state["job"]
    if work.conflict:
        fix = _checked_conflict(state["conflict_fix"], work)
        saved = conflict.save_attempt(ctx.store, job, state["conflict"], fix, code.worktree)
        out: FlowState = {"test_work": work, "conflict_fix": saved}
    else:
        tests = test_fix.save_attempt(ctx.store, job, work.result(), code.worktree)
        out = {"test_work": work, "test_fix": tests}
    code.close()
    return out


def _checked_conflict(fix: ConflictFix, work: TestWork) -> ConflictFix:
    """빌드와 테스트로 확인한 충돌 해결. 통과하지 못했으면 올리지 않는다."""
    result = work.result()
    if work.status != "ready":
        why = result.cause or work.detail
        return replace(fix, status="failed", detail=f"빌드·테스트: {work.detail}", cause=why)
    notes = [t for t in (fix.explanation, work.explanation) if t]
    return replace(
        fix, changed=work.files, explanation="\n\n".join(notes), tests=work.tests,
        cause=result.cause, models=tuple(dict.fromkeys((*fix.models, *work.models))),
    )  # fmt: skip


def after_work(ctx: FlowContext, state: FlowState, otherwise: str) -> str:
    """수정 → 빌드 → 테스트의 다음 자리. 고치는 중이 아니면 otherwise다."""
    if route(ctx, state) == "stop":
        return END
    if state.get("env_failure"):
        return PLAN_ENV
    work = state.get("test_work")
    if work is None:
        return otherwise
    deliver = DELIVER_CONFLICT if work.conflict else DELIVER_TESTS
    return {"fix": FIX_TESTS, "build": BUILD, "test": TEST, "done": deliver}[work.next]


def test(ctx: FlowContext, state: FlowState, *, build_for: BuildFn) -> FlowState:
    """빌드한 환경에서 테스트한다. 고치는 중이면 결과에 따라 끝내거나 다시 고치러 보낸다."""
    job, work = state["job"], state.get("test_work")
    if work is None:
        progress(ctx, job, "테스트 실행")
    else:
        open_fix_code(ctx, state)
        fixing(ctx, state, f"{_worked_on(work)} 테스트")

    def tested() -> TestRun:
        if ctx.built is None:  # 다른 프로세스가 이어 받았다
            ctx.built = build_for(ctx, job, state.get("env"))
        return ctx.built.test()

    run = take_ahead(ctx, TEST, tested)
    _close_built(ctx)
    if (again := _not_installed(ctx, state, run)) is not None:
        return again
    if work is not None:
        if run.cancelled:
            return {"stopped": "cancelled"}
        log.info("테스트 수정 %d회차 테스트: %s", work.attempt, run.status)
        before = state.get("work_run") if work.conflict else state["test_run"]
        first = work.conflict and not work.attempt
        work = test_fix.after_test(job, work, before or TestRun(), run, **_judging(ctx, state))
        out = _worked(ctx, state, work)
        return {**out, "work_run": run} if first else out
    if run.cancelled:
        return {"test_run": run, "stopped": "cancelled"}
    out: FlowState = {"test_run": run}
    doc = state.get("doc_rules")
    if isinstance(doc, Found) and doc.violations:  # 위반 줄이 테스트로 실행되는지 (4.5)
        covered = python.annotate_coverage(doc.violations, run.coverage_xml, ctx.worktree)
        ctx.doc_rules = out["doc_rules"] = replace(doc, violations=covered)
    doc = out.get("doc_rules", doc)
    if isinstance(doc, Found) and run_check_pure.run_rules(doc):
        # 실행 결과의 규칙은 테스트와 정적 검사의 결과를 보고 모델이 정한다 (4.5)
        progress(ctx, job, "실행 결과의 규칙")
        runs = run_check.judge_runs(
            doc, run, doc_runtime(ctx, state),
            is_stale=lambda: ctx.store.is_stale(job),
        )  # fmt: skip
        ctx.doc_rules = out["doc_rules"] = replace(doc, runs=runs)
    return out


def decide_fixes(ctx: FlowContext, state: FlowState) -> FlowState:
    """위반마다 fix/skip을 정한다 (5.1 decide). 표가 테스트 상태와 커버리지를 본다."""
    job, found = state["job"], state.get("doc_rules")
    if not isinstance(found, Found) or not found.violations:
        return {}
    ensure_checkout(ctx, job)  # `/fix`가 다시 돌릴 때는 새 프로세스다
    progress(ctx, job, "수정 판단")
    rt, run = doc_runtime(ctx, state), state["test_run"]
    decided = decide.decide(
        found, SafetyNet.of(run), ctx.changes_diff, store=rt.store,
        budget=rt.budget, model=rt.models.decide, ask=rt.backend.ask, retriever=rt.retriever,
        context_of=records.context_of(ctx.worktree),
        manual=bool(state.get("model_requested")), current_pr=job.pr_number,
    )  # fmt: skip
    return {"fix_decisions": decided}


def targets(state: FlowState, bundle: str) -> Picked | None:
    """수정 판단이 그 묶음으로 정한 위반. 없으면 None."""
    found, decided = state.get("doc_rules"), state.get("fix_decisions")
    if not isinstance(found, Found) or decided is None:
        return None
    pick = mechanical_fix.pick_targets if bundle == MECHANICAL else model_fix_pure.pick_targets
    picked = pick(found.violations, decided.decisions)
    return picked if picked.targets else None


def _counts(state: FlowState, bundle: str) -> dict[str, int] | None:
    """그 묶음이 고칠 것의 수. 없으면 None."""
    if bundle == CONFLICT:
        found = state.get("conflict")
        return None if found is None else {"targets": found.places, "size_capped": 0}
    if bundle == TESTS:
        run = state.get("test_run")
        if run is None or run.status not in test_fix_pure.FIXABLE:
            return None
        failed = test_fix_pure.failed_names(run, format_test_line(run))
        return {"targets": len(failed), "size_capped": 0}
    picked = targets(state, bundle)
    if picked is None:
        return None
    return {"targets": len(picked.targets), "size_capped": len(picked.size_capped)}


def fix_view(ctx: FlowContext, state: FlowState, bundle: str) -> FixView | None:
    counts = _counts(state, bundle)
    if counts is None or (ctx.predicted and bundle not in (CONFLICT, TESTS)):
        return None
    result_key, requested_key = STATE_KEYS[bundle]
    done = state.get(result_key)
    if done is not None:
        result = state.get("proposals", {}).get(bundle)
        attempt = ctx.store.fix_attempt(done.attempt_id) if done.attempt_id else None
        patch = (attempt.patch or "") if attempt is not None else ""
        return FixView(**counts, state="done", fix=done, proposal=result, patch=patch)
    job, requested = state["job"], state.get(requested_key, False)
    history, number = "", None
    if bundle not in (CONFLICT, TESTS):  # 수정안 PR이 없어 막을 이력도 없다
        history, number = proposal.blocked_by_history(
            ctx.store, job.repo, job.pr_number, bundle, job.head_sha
        )
    # `/fix`로 다시 돌리면 이 커밋의 열린 수정안 PR을 같은 브랜치로 갱신한다
    if history and not (history == "open" and requested):
        return FixView(**counts, state=history, number=number)
    if ctx.base.repo.fix.require_approval and not requested:
        return FixView(**counts, state="approval")
    return FixView(**counts, state="running")


def awaiting(ctx: FlowContext, state: FlowState) -> list[str]:
    """승인을 기다리는 묶음."""
    return [
        b for b in BUNDLES if (v := fix_view(ctx, state, b)) is not None and v.state == "approval"
    ]


def render(ctx: FlowContext, state: FlowState) -> report.Result:
    job, since = state["job"], state.get("since")
    return report.render_result(
        state["test_run"],
        job.head_sha,
        base=ctx.base,
        doc_rules=state.get("doc_rules"),
        decisions=state.get("fix_decisions"),
        fixes={b: v for b in BUNDLES if (v := fix_view(ctx, state, b)) is not None},
        pr=state.get("pr_checks"),
        carried=state.get("carried"),
        description=state.get("pr_description"),
        issues=state.get("linked_issues"),
        env=use.view(ctx.store, state["test_run"].env),
        since=since.shown if since is not None else None,
        landed=state.get("landed"),
        env_gap=env.gap if isinstance(env := state.get("env"), EnvPlanned) else "",
    )


def _show_result(ctx: FlowContext, state: FlowState) -> None:
    job, result = state["job"], render(ctx, state)
    ctx.comment_id = ctx.github.upsert_comment(
        job.repo, job.pr_number, result.body, ctx.comment_id, head_sha=job.head_sha,
        status=result.status,
    )  # fmt: skip


def comment(ctx: FlowContext, state: FlowState) -> FlowState:
    _show_result(ctx, state)
    return {"commented": True}


def fixing(ctx: FlowContext, state: FlowState, step: str) -> None:
    """수정 단계의 진행 글. 이미 쓴 검사 결과는 남기고 그 아래에 붙인다."""
    job = state["job"]
    if not state.get("commented"):
        return progress(ctx, job, step)
    if ctx.quiet:
        return None
    ctx.comment_id = ctx.github.upsert_comment(
        job.repo, job.pr_number, report.with_progress(render(ctx, state).body, step),
        ctx.comment_id, head_sha=job.head_sha, status=report.FIXING,
    )  # fmt: skip
    return None


def next_fix(ctx: FlowContext, state: FlowState) -> str:
    """코멘트 뒤: 바로 고칠 묶음이 있으면 그 수정, 승인을 기다릴 묶음이 있으면 대기."""
    if ctx.store.is_stale(state["job"]):
        return END
    for bundle in BUNDLES:
        view = fix_view(ctx, state, bundle)
        if view is not None and view.state == "running":
            return FIX_NODES[bundle]
    return AWAIT_FIX if awaiting(ctx, state) else END


def await_fix(ctx: FlowContext, state: FlowState) -> FlowState:
    # 상태를 체크포인트에 남기고 멈춘다. 워커는 다른 작업을 처리한다.
    # /fix <묶음>이 오면 이 node부터 재개된다
    ensure_checkout(ctx, state["job"])
    bundles = awaiting(ctx, state)
    approval = interrupt({"skills": bundles, "head_sha": state["job"].head_sha})
    bundle = approval.get("skill") if isinstance(approval, dict) else None
    if bundle not in bundles:
        return {"fix_skill": ""}
    return {"fix_skill": bundle, STATE_KEYS[bundle][1]: True}


def after_await(state: FlowState) -> str:
    return FIX_NODES.get(state.get("fix_skill") or "", END)


def fix_mechanical(ctx: FlowContext, state: FlowState, *, tests_for: TestsFn) -> FlowState:
    """fix·mechanical로 정한 위반을 도구의 수정으로 고친다 (5.1 fix_mechanical, 4.7, 4.8)."""
    job, found = state["job"], state["doc_rules"]
    picked = targets(state, MECHANICAL)
    fresh_worktree(ctx, job)
    fixing(ctx, state, "기계적 수정")
    rt = doc_runtime(ctx, state)
    notes = model_fix.notes_for(found, picked, ctx.worktree)
    outcome = mechanical_fix.fix_violations(
        found, picked, worktree=ctx.worktree, merge_base=ctx.merge_base,
        base_sha=job.base_sha, test_before=state["test_run"],
        checks=doc_rules.saved_checks(found, rt.store), sandbox=rt.sandbox,
        run_tests=lambda: tests_for(job, state.get("env")),
        is_stale=lambda: ctx.store.is_stale(job),
        secrets=proposal.pipeline_secrets(), disabled=rt.disabled,
    )  # fmt: skip
    if outcome is None:
        return {"stopped": "cancelled"}
    outcome = mechanical_fix.save_attempt(
        ctx.store, job, ctx.merge_base, outcome, notes, ctx.worktree
    )
    records.after_failed_fix(
        ctx.store, job, outcome, notes, ctx.worktree, proposal.pipeline_secrets()
    )
    return {"mechanical_fix": outcome}


def find_conflict(ctx: FlowContext, state: FlowState) -> FlowState:
    """PR head에 대상 브랜치의 지금 끝을 합쳐 충돌을 찾는다 (4.12). 모델은 부르지 않는다. 풀 수
    없는 충돌이면 그 결과까지 정한다."""
    job = state["job"]
    ensure_checkout(ctx, job)
    refs = ctx.github.pr_refs(job.repo, job.pr_number)
    if not refs.base_ref:
        return {"conflict": None}
    gone = None if ctx.predicted else stack.landed(ctx.github, job.repo, refs)
    landed = (gone.number, gone.base_ref) if gone is not None else None
    found = conflict.find(ctx.worktree, job.head_sha, refs.base_ref)
    if found is None:
        return {"conflict": None, "landed": landed}
    why = found.unsupported or fix_unavailable(ctx.backend)
    if refs.head_repo != job.repo:
        why = proposal.FORK_NO_PR
    if not why:
        return {"conflict": found, "landed": landed}
    log.info("충돌을 풀지 않음 %s#%s: %s", job.repo, job.pr_number, why)
    refused = ConflictFix("refused", found.files, why)
    return {"conflict": found, "conflict_fix": refused, "landed": landed}


def fix_conflict(
    ctx: FlowContext, state: FlowState, *, shell_for: ShellFn, builtin: BuiltinFn
) -> FlowState:
    """대상 브랜치와 충돌한 파일을 모델이 고친다 (4.12). 푼 코드는 빌드와 테스트를 통과한 뒤에만
    올리고, 규칙은 올린 커밋에서 본다."""
    job, found = state["job"], state["conflict"]
    fresh_worktree(ctx, job)
    env = environment_for(ctx, state, builtin=builtin)
    if not found.files:  # 고칠 것 없이 합친 커밋만 올린다
        work = test_fix_pure.for_conflict(found.base_sha, "", ())
        return {"conflict_fix": ConflictFix("ready", ()), "test_work": work, "env": env}
    progress(ctx, job, "충돌 해결")
    rt = doc_runtime(ctx, state)
    with conflict.merged_worktree(ctx.worktree, job.head_sha, found.base_sha) as (merged, sha):
        with shell_for(job, env, (merged, sha)) as command:
            outcome = conflict.resolve(
                found, merged=merged, head_sha=job.head_sha, store=rt.store,
                budget=rt.budget.with_targets(found.places), models=ctx.base.repo.model,
                max_attempts=ctx.base.repo.fix.max_retries,
                generation=ctx.store.call_grants(job.repo, job.pr_number),
                tools=conflict.ConflictTools(
                    run_model=ctx.backend.fix,
                    max_diff_chars=ctx.backend.capabilities.max_diff_chars, command=command,
                    is_stale=lambda: ctx.store.is_stale(job), secrets=proposal.pipeline_secrets(),
                ),
            )  # fmt: skip
        if outcome is None:
            return {"stopped": "cancelled"}
        if not outcome.ready:
            saved = conflict.save_attempt(ctx.store, job, found, outcome, merged)
            return {"conflict_fix": saved, "env": env}
        patch = repo.head_diff(merged)
        work = test_fix_pure.for_conflict(found.base_sha, patch, outcome.changed)
        return {"conflict_fix": outcome, "test_work": work, "env": env}


def after_find(ctx: FlowContext, state: FlowState) -> str:
    """풀 충돌이 있으면 규칙과 테스트보다 먼저 푼다. 풀지 못하는 충돌이나 승인을 기다리는 저장소면
    PR의 커밋을 그대로 검사한다."""
    if route(ctx, state) == "stop":
        return END
    view = fix_view(ctx, state, CONFLICT)
    return FIX_CONFLICT if view is not None and view.state == "running" else LOAD_RULES


def after_conflict(ctx: FlowContext, state: FlowState) -> str:
    """커밋을 올렸으면 끝낸다. 올리지 못했으면 검사로 가고, 이미 검사한 커밋(`/fix`)이면 결과를
    고쳐 쓴다."""
    if route(ctx, state) == "stop":
        return END
    return FIX_COMMENT if state.get("commented") else LOAD_RULES


def deliver_conflict(ctx: FlowContext, state: FlowState) -> FlowState:
    """빌드와 테스트를 통과한 충돌 해결만 원래 PR의 브랜치에 커밋으로 올린다 (4.12). 두 커밋을 새로
    합치고 저장한 패치를 적용해 파일 해시를 맞춰 본 뒤 올린다."""
    fix, found = state["conflict_fix"], state["conflict"]
    if not fix.ready:
        return {"test_work": None}
    job = state["job"]
    fresh_worktree(ctx, job)
    progress(ctx, job, "충돌 해결 커밋")
    with conflict.merged_worktree(ctx.worktree, job.head_sha, found.base_sha) as (merged, _):
        stored = model_fix.reapply(ctx.store, fix.attempt_id, merged)
        if isinstance(stored, str):
            result = ProposalResult(reason=stored)
        else:
            result = proposal.push_conflict_commit(
                job, merged, ctx.github, found, fix, patch=stored.patch or ""
            )
    proposals = {**state.get("proposals", {}), CONFLICT: result}
    out: FlowState = {"proposals": proposals, "test_work": None}
    if result.commit:  # 나머지 검사는 올린 커밋에서 한다
        if not ctx.predicted:
            progress(ctx, job, f"{merge_title(found)}: 커밋 {result.commit}. 그 커밋을 검사합니다")
        out["stopped"] = "pushed"
    return out


def _passes_with(
    ctx: FlowContext, job: PRJob, env: EnvRef | None, pr: OpenPull, build_for: BuildFn
) -> bool:
    """대상 브랜치에 이 PR과 위에 쌓인 pr까지 합친 코드가 빌드와 테스트를 통과하는지."""
    sha = repo.fetch_branch(ctx.worktree, pr.head_ref)
    if not repo.is_ancestor(ctx.worktree, job.head_sha, sha):
        merged = repo.merge_tree(ctx.worktree, sha, job.head_sha)
        if merged.files or merged.problems:
            return False
        parents = (sha, job.head_sha)
        sha = repo.commit_tree(ctx.worktree, merged.tree, parents, "merge", TEMPORARY_AUTHOR)
    # 이 커밋을 돌리는 동안에도 이 PR의 head가 바뀌었는지를 본다
    ctx.store.stands_for[sha] = ctx.store.pr_head(job)
    with repo.side_worktree(ctx.worktree, sha) as side:
        ctx.merged_on = (side, sha, base_tip(ctx, job))
        try:
            built = build_for(ctx, job.model_copy(update={"head_sha": sha}), env)
            try:
                run = built.test()
            finally:
                built.close()
        finally:
            ctx.merged_on = None
    log.info("#%s까지 합친 코드: %s", pr.number, run.status)
    return run.status in ("passed", "no_tests")


def _passing_above(ctx: FlowContext, state: FlowState, build_for: BuildFn) -> int:
    """위에 쌓인 PR 중 거기까지 합치면 통과하는 가장 가까운 것의 번호. 없으면 0. 환경 처방으로 도는
    저장소만 합친 코드를 돌릴 수 있다."""
    job = state["job"]
    if not _commands(ctx, state.get("env")):
        return 0
    doc_runtime(ctx, state)  # 호출 상한은 합친 커밋이 아니라 이 PR의 커밋으로 센다
    prs = ctx.github.open_prs(job.repo)
    me = next((p for p in prs if p.number == job.pr_number), None)
    for pr in stack_pure.above(prs, me.head_ref) if me is not None else ():
        author = Author(pr.author_association, pr.author_login)
        if not is_trusted(author, ctx.base.access) or ctx.store.is_stale(job):
            return 0
        fixing(ctx, state, f"위에 쌓인 #{pr.number}까지 합쳐 빌드와 테스트")
        if _passes_with(ctx, job, state.get("env"), pr, build_for):
            return pr.number
    return 0


def fix_tests(
    ctx: FlowContext, state: FlowState, *, shell_for: ShellFn, build_for: BuildFn
) -> FlowState:
    """실패한 빌드·테스트의 원인을 모델이 찾아 한 회차 고친다 (4.13). 다음은 빌드 node이고, 거기나
    테스트 node에서 또 실패하면 여기로 돌아온다. 회차마다의 실패와 원인이 상태와 `test_fix_tries`에
    남는다. 빠진 것이 위에 쌓인 PR에 있으면 고치지 않는다. 사람이 `/fix`로 시키면 고친다."""
    job, env, work = state["job"], state.get("env"), state.get("test_work")
    ensure_checkout(ctx, job)
    if work is None:
        run, why = state["test_run"], fix_unavailable(ctx.backend)
        if ctx.github.pr_refs(job.repo, job.pr_number).head_repo != job.repo:
            why = "포크에서 온 PR이라 커밋을 올릴 수 없음"
        if why:
            failed = test_fix_pure.failed_names(run, format_test_line(run))
            return {"test_fix": TestFix("refused", failed, detail=why)}
        fresh_worktree(ctx, job)
        if not state.get("tests_requested") and (n := _passing_above(ctx, state, build_for)):
            failed = test_fix_pure.failed_names(run, format_test_line(run))
            return {"test_fix": TestFix("stacked", failed, above=n)}
        base = fix_base(ctx, job, merge=bool(_commands(ctx, env)))
        code = open_fix_code(ctx, state, base=base, shell_for=shell_for)
        work = test_fix.start(
            job, run, base=base, worktree=code.worktree, store=ctx.store,
            secrets=proposal.pipeline_secrets(),
        )  # fmt: skip
        if work.next == "done":
            return _worked(ctx, state, work)
    code = open_fix_code(ctx, state, shell_for=shell_for)
    what = "빌드" if work.stage == "build" else "테스트"
    fixing(ctx, state, f"실패한 {what} 수정 ({work.attempt + 1}번째)")
    rt = doc_runtime(ctx, state)
    after = test_fix.write(
        job, work, worktree=code.worktree, ignored_before=code.ignored,
        pr_diff=ctx.changes_diff.decode("utf-8", errors="replace"), store=rt.store,
        budget=rt.budget.with_targets(len(work.first)), models=ctx.base.repo.model,
        max_attempts=ctx.base.repo.fix.max_retries,
        generation=ctx.store.call_grants(job.repo, job.pr_number),
        tools=test_fix.TestFixTools(
            run_model=ctx.backend.fix, max_diff_chars=ctx.backend.capabilities.max_diff_chars,
            command=code.command, is_stale=lambda: ctx.store.is_stale(job),
            secrets=proposal.pipeline_secrets(), commands=_commands(ctx, env),
        ),
    )  # fmt: skip
    return {"stopped": "cancelled"} if after is None else _worked(ctx, state, after)


def base_tip(ctx: FlowContext, job: PRJob) -> str:
    """대상 브랜치의 지금 끝."""
    base_ref = ctx.github.pr_refs(job.repo, job.pr_number).base_ref
    return repo.fetch_branch(ctx.worktree, base_ref) if base_ref else job.base_sha


def _commands(ctx: FlowContext, env: EnvRef | None) -> tuple[str, ...]:
    """처방이 빌드와 테스트에 돌리는 명령. 처방으로 돌지 않으면 없다."""
    found = use.stored(ctx.store, env.plan_id) if isinstance(env, EnvPlanned) else None
    if found is None or not isinstance(found[0], EnvRecipe):
        return ()
    return tuple(
        f"[{unit.name}: {step.name}] {step.command}"
        for unit in found[0].units
        for step in (*unit.build, *((unit.test,) if unit.test else ()))
    )


def fix_base(ctx: FlowContext, job: PRJob, *, merge: bool) -> str:
    """고치는 코드에 합칠 대상 브랜치의 커밋. 처방으로 도는 테스트는 대상 브랜치를 합친 코드에서
    돌아, 고치는 코드도 같게 한다. 합칠 것이 없거나 충돌하면 ""(PR의 코드 그대로)다."""
    base = base_tip(ctx, job) if merge else ""
    if not base or repo.merge_base(ctx.worktree, base, job.head_sha) == base:
        return ""
    merged = repo.merge_tree(ctx.worktree, job.head_sha, base)
    return "" if merged.files or merged.problems else base


def open_fix_code(
    ctx: FlowContext, state: FlowState, *, base: str | None = None, shell_for: ShellFn | None = None
) -> FixCode:
    """고치는 중인 코드. 이 프로세스가 연 것이 없으면(다른 프로세스가 이어 받았다) 상태의 커밋을
    합친 코드에 지금까지 고친 내용을 적용해 다시 만든다. 모델의 명령 환경은 수정 node가 연다."""
    job, work = state["job"], state.get("test_work")
    stack = ExitStack()
    if ctx.fix_code is None:
        base = work.base if work is not None else base or ""
        ctx.stack.callback(stack.close)
        if work is not None:
            fresh_worktree(ctx, job)
        worktree, sha = ctx.worktree, job.head_sha
        if base:
            side = conflict.merged_worktree(ctx.worktree, job.head_sha, base)
            worktree, sha = stack.enter_context(side)
            ctx.merged_on = (worktree, sha, base)
        ignored = scope.snapshot_ignored(worktree)
        if work is not None and work.patch:
            repo.apply_patch(worktree, work.patch.encode())
            scope.track_changes(worktree)  # 새로 만든 파일도 diff에 나온다
            if not same_changes(repo.head_diff(worktree), work.patch):
                raise RuntimeError("저장한 수정을 다시 적용한 코드가 저장한 것과 다름")

        def close() -> None:
            stack.close()
            ctx.merged_on = ctx.fix_code = None

        ctx.fix_code = FixCode(worktree, None, ignored, close)
    code = ctx.fix_code
    if shell_for is not None and code.command is None:
        at = ctx.merged_on[1] if ctx.merged_on is not None else job.head_sha
        opened = shell_for(job, state.get("env"), (code.worktree, at))
        ctx.stack.callback(stack.close)
        code.command, shut = stack.enter_context(opened), code.close

        def close_both() -> None:
            stack.close()
            shut()

        code.close = close_both
    return code


def deliver_tests(ctx: FlowContext, state: FlowState) -> FlowState:
    """테스트를 통과한 수정만 원래 PR의 브랜치에 커밋으로 올린다 (4.13)."""
    fix, job = state["test_fix"], state["job"]
    if not fix.ready:
        return {"test_work": None}
    fresh_worktree(ctx, job)
    fixing(ctx, state, "실패한 테스트를 고친 커밋")
    if fix.base:
        with conflict.merged_worktree(ctx.worktree, job.head_sha, fix.base) as (side, _):
            result = _push_tests(ctx, job, fix, side)
    else:
        result = _push_tests(ctx, job, fix, ctx.worktree)
    proposals = {**state.get("proposals", {}), TESTS: result}
    out: FlowState = {"proposals": proposals, "test_work": None}
    if result.commit:  # 나머지 검사는 올린 커밋에서 한다
        if not ctx.predicted:
            step = f"실패한 테스트를 고친 커밋 {result.commit}을 올림. 그 커밋을 검사합니다"
            fixing(ctx, state, step)
        out["stopped"] = "pushed"
    return out


def _push_tests(ctx: FlowContext, job: PRJob, fix: TestFix, worktree: Path) -> ProposalResult:
    stored = model_fix.reapply(ctx.store, fix.attempt_id, worktree)
    if isinstance(stored, str):
        return ProposalResult(reason=stored)
    return proposal.push_test_fix(job, worktree, ctx.github, fix, patch=stored.patch or "")


def deliver_mechanical(ctx: FlowContext, state: FlowState) -> FlowState:
    """검증을 통과한 기계적 수정안만 수정안 PR로 올린다 (5.1 deliver). 늘 새 worktree에 저장한
    패치를 적용하고 파일 해시를 맞춰 본 뒤 올린다 (4.8 끝)."""
    fix = state["mechanical_fix"]
    if not fix.ready:
        return {}
    job = state["job"]
    fresh_worktree(ctx, job)
    fixing(ctx, state, "수정안 PR (기계적 수정)")
    stored = model_fix.reapply(ctx.store, fix.attempt_id, ctx.worktree)
    if isinstance(stored, str):
        result = ProposalResult(reason=stored)
    else:
        result = proposal.open_mechanical_proposal(
            job, ctx.worktree, ctx.store, ctx.github, fix, state["doc_rules"],
            patch=stored.patch or "", tool=ctx.base.ruff.label,
        )  # fmt: skip
    return {"proposals": {**state.get("proposals", {}), MECHANICAL: result}}


def fix_model(
    ctx: FlowContext, state: FlowState, *, suite_for: SuiteFn, shell_for: ShellFn
) -> FlowState:
    """fix·model로 정한 위반을 모델이 도구로 확인하며 고치고 출구 검사를 한다 (5.1)."""
    job, found = state["job"], state["doc_rules"]
    picked = targets(state, MODEL)
    fresh_worktree(ctx, job)
    fixing(ctx, state, "모델 수정")
    rt = doc_runtime(ctx, state)
    env = state.get("env")
    budget = rt.budget.with_targets(open_targets(state["fix_decisions"].decisions))
    checks = doc_rules.saved_checks(found, rt.store)
    tools = model_fix.FixTools(
        run_model=ctx.backend.fix,
        unavailable=fix_unavailable(ctx.backend),
        recheck=lambda changed, new: detect.detect(
            checks,
            ctx.worktree,
            changed,
            new_files=new,
            sandbox=rt.sandbox,
            disabled=rt.disabled,
        ),  # fmt: skip
        rules_rechecked=sum(1 for c in checks if isinstance(c, Checked)),
        run_suite=lambda generated, files: suite_for(job, generated, files, env),
        is_stale=lambda: ctx.store.is_stale(job),
        secrets=proposal.pipeline_secrets(),
    )
    notes = model_fix.notes_for(found, picked, ctx.worktree)
    with shell_for(job, env) as command:
        outcome = model_fix.fix_violations(
            found, picked, worktree=ctx.worktree, merge_base=ctx.merge_base,
            test_before=state["test_run"], store=rt.store, budget=budget,
            models=ctx.base.repo.model, max_attempts=ctx.base.repo.fix.max_retries,
            tools=replace(tools, command=command),
            generation=ctx.store.call_grants(job.repo, job.pr_number), retriever=rt.retriever,
            context_of=records.context_of(ctx.worktree),
        )  # fmt: skip
    if outcome is None:
        return {"stopped": "cancelled"}
    outcome = model_fix.save_attempt(ctx.store, job, ctx.merge_base, outcome, notes, ctx.worktree)
    records.after_failed_fix(
        ctx.store, job, outcome, notes, ctx.worktree, proposal.pipeline_secrets()
    )
    return {"model_fix": outcome}


def deliver_model(ctx: FlowContext, state: FlowState) -> FlowState:
    """검증을 통과한 모델 수정안만 수정안 PR로 올린다 (5.1 deliver).

    늘 새 worktree에 저장한 패치(`fix_attempts`)를 적용하고 파일 해시를 맞춰 본 뒤 올린다
    (4.8 끝). 전달이 실패해 재시도가 이 node부터 이어 가도 모델을 다시 부르지 않고 같은 패치가
    올라간다 (3.1의 C6).
    """
    fix = state["model_fix"]
    if not fix.ready:
        return {}
    job = state["job"]
    fresh_worktree(ctx, job)
    fixing(ctx, state, "수정안 PR (모델 수정)")
    stored = model_fix.reapply(ctx.store, fix.attempt_id, ctx.worktree)
    if isinstance(stored, str):
        result = ProposalResult(reason=stored)
    else:
        skipped = sum(1 for d in state["fix_decisions"].decisions if d.action == "skip")
        result = proposal.open_model_proposal(
            job, ctx.worktree, ctx.store, ctx.github, fix, state["doc_rules"],
            patch=stored.patch or "", skipped=skipped,
        )  # fmt: skip
    return {"proposals": {**state.get("proposals", {}), MODEL: result}}


def fix_comment(ctx: FlowContext, state: FlowState) -> FlowState:
    _show_result(ctx, state)
    return {}


def route(ctx: FlowContext, state: FlowState) -> Route:
    if state.get("stopped") or ctx.store.is_stale(state["job"]):
        return "stop"
    return "next"
