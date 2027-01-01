"""`update` 작업: PR의 한 커밋을 검사하고 코멘트에 결과를 남긴다."""

import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from app.shared import notify, ops_alert_pure, state_keys_pure, version
from app.shared.comment_pure import read_owner
from app.shared.db_pure import base_at
from app.shared.job_pure import PRJob
from app.shared.other_server_pure import (
    DEFER_WAIT,
    DEFERRED,
    ELSEWHERE,
    Server,
    Verdict,
    decide,
    should_recommend,
    skips,
)
from app.worker import ahead, graph, guard, records, retry
from app.worker.config import base_config
from app.worker.config.access_pure import Author, NeedsApproval, is_trusted
from app.worker.core.bundle_pure import CONFLICT_BUNDLE
from app.worker.deps import Deps
from app.worker.fix import merged_fix_pure, proposal
from app.worker.fix.merged_fix_pure import CarriedFrom, VerifiedCheck
from app.worker.fix.proposal_pure import BRANCH_PREFIX
from app.worker.git import lanes, repo
from app.worker.git.github import PullRefs, ResultComment
from app.worker.git.lanes import Divided
from app.worker.git.lanes_pure import OpenPull
from app.worker.lang.python import DependencyInstallError
from app.worker.report import report
from app.worker.rules.doc_rules_pure import Found
from app.worker.sandbox import docker_cli
from app.worker.store.locks import exclusive

CLOSED_HEAD: Final = state_keys_pure.CLOSED_HEAD  # PR이 닫혔다는 Redis 최신 head 표시

log = logging.getLogger(__name__)


def admit(job: PRJob, deps: Deps, final: bool) -> PullRefs | str:
    """GitHub에서 PR의 지금 상태를 확인하고 가드레일을 지난다 (8.6). 검사할 작업이면 조회한 PR을,
    아니면 결과 이름을 돌려준다.

    닫힌 PR은 검사하지 않는다. 닫히기 전에 등록된 작업이 닫힌 뒤에 실행될 수 있다(워커가 죽어 RQ가
    나중에 다시 실행한 경우). 그대로 두면 닫힌 PR의 코멘트를 고치고 제안 PR을 연다. 최신 head를
    닫힘 표시로 되돌려, 이미 돌고 있는 작업도 멈추게 한다.

    신뢰되지 않은 작성자의 PR이고 지금 head가 승인되지 않았으면 승인 안내만 달고 끝낸다. 같은
    조회에서 읽은 작성자 값으로 정한다. 조회나 base 설정 읽기에 실패하면 환경 오류로 재시도한다
    (아직 runs 기록 전이므로 마지막 시도면 작업 키만 지운다).
    """
    try:
        refs = deps.github.pr_refs(job.repo, job.pr_number)
        if not refs.open:
            deps.store.set_latest_head(job.repo, job.pr_number, CLOSED_HEAD)
            return "closed"
        gate = guard.check(job, deps, refs)
        if isinstance(gate.decision, NeedsApproval):
            return guard.block(job, deps, refs)
    except retry.EnvironmentFailure:
        if final:
            deps.store.release(job)
        raise
    return refs


WAITING: Final = "waiting"  # 같은 갈래의 앞 PR을 기다린다 (4.15)
NEXT: Final = "next"  # 이 커밋의 다음 묶음을 큐에 넣었다


def flow_context(
    deps: Deps, run_id: int, comment_id: int | None, author: Author | None = None
) -> graph.FlowContext:
    """author는 이 작업의 가드레일(8.6)이 GitHub에서 읽은 PR 작성자다. 규칙을 읽지 않는 흐름은
    넘기지 않는다."""
    return graph.FlowContext(
        store=deps.store,
        github=deps.github,
        data_dir=deps.settings.data_dir,
        run_id=run_id,
        comment_id=comment_id,
        max_memory_gb=deps.settings.sandbox.max_memory_gb,
        backend=deps.backend,
        call_maxima=deps.settings.model.calls,
        rag_model=deps.settings.rag.embed_model,
        rag_allowed=deps.settings.rag.allowed,
        default_model=deps.settings.model.default,
        author=author,
        sandbox_names=docker_cli.Names(
            image=deps.settings.sandbox.image,
            container_prefix=deps.settings.sandbox.container_prefix,
        ),
    )


def pending_fix(job: PRJob, deps: Deps, bundle: str) -> graph.PendingFix | None:
    """이 커밋에 `/fix`로 재개할 묶음의 수정이 있으면 그 종류 (승인 대기, 실패, 다시 돌리기)."""
    return graph.pending_kind(job, flow_context(deps, run_id=0, comment_id=None), bundle)


def resume_fix(job: PRJob, deps: Deps, approval: dict[str, Any], author: Author) -> str:
    """/fix 승인: 멈춰 있던 그래프를 수정 단계부터 이어 간다. job은 PR의 지금 head의 update 작업.

    가드레일(8.6)을 지난 명령 작업에서만 부른다. author는 그때 GitHub에서 읽은 PR 작성자다.
    """
    store = deps.store
    _, final = retry.attempt()
    store.set_latest_head(job.repo, job.pr_number, job.head_sha)
    run_id = store.start_run(job, kind="fix", author=author)
    ctx = flow_context(deps, run_id, store.last_comment_id(job.repo, job.pr_number), author)
    try:
        result = graph.resume_fix(job, ctx, approval)
    # 수정 뒤 테스트의 설치 실패는 수정 전에 설치가 됐으므로 환경 쪽으로 본다
    except (DependencyInstallError, *retry.EnvironmentFailure) as e:
        retry.environment_failure(job, ctx, run_id, final, e)
        raise
    except Exception as e:  # 파이프라인 버그, rq JobTimeoutException
        retry.unexpected_error(job, ctx, run_id, final, e)
        raise
    if result is None:
        store.finish_run(run_id, "done", comment_id=ctx.comment_id)
        return "no_pending_fix"
    if result.get("stopped"):
        store.finish_run(run_id, "cancelled", comment_id=ctx.comment_id)
        _push_new_commit(job, deps, result)
        return "stale"
    # 다시 돌린 수정 판단이 모두 skip이면 그 묶음의 수정이 돌지 않는다
    done = result.get(graph.STATE_KEYS[approval["skill"]][0])
    status = done.status if done is not None else "no_targets"
    store.finish_run(run_id, "done", test_status=status, comment_id=ctx.comment_id)
    return f"fix:{status}"


def process_update(job: PRJob, deps: Deps) -> str:
    _, final = retry.attempt()
    admitted = admit(job, deps, final)
    if isinstance(admitted, str):
        return admitted  # closed, needs_approval: 할 일이 없다
    if deps.push_next is None or _continues(job, deps):
        return _checked(job, deps, admitted)
    try:
        found = _lanes(job.repo, admitted.base_ref, deps)
        _start_freed(job, deps, found)
        first = found.waiting.get(job.pr_number)
        if first is None:
            if _promote(job, deps, admitted, found):
                return "stale"
        else:
            waited = _wait_for(job, deps, admitted, first)
            target = _targets(job.repo, deps, found).get(job.pr_number)
            if waited != WAITING or target is None:
                return waited
            result = _run_ahead(job, deps, admitted, target)
            if result != NEXT:
                _start_ahead(job, deps, found)
            return result
    except retry.EnvironmentFailure:
        if final:
            deps.store.release(job)
        raise
    return _checked(job, deps, admitted)


def _checked(job: PRJob, deps: Deps, refs: PullRefs) -> str:
    """실제 커밋의 검사. 끝나면 이 결과를 기다리던 다음 PR을 시작한다."""
    result = run_admitted(job, deps, refs)
    if deps.push_next is not None and result not in (NEXT, "stale", ELSEWHERE, DEFERRED):
        _start_ahead(job, deps, _lanes(job.repo, refs.base_ref, deps))
    return result


def _lanes(repo_name: str, base_ref: str, deps: Deps) -> Divided:
    """대상 브랜치가 base_ref인 열린 PR의 갈래 (4.15). 믿지 않는 작성자의 PR과 파이프라인의
    수정안은 넣지 않는다. 다른 PR을 기다리게 하지 않는다."""
    data_dir = deps.settings.data_dir
    prs = [
        p for p in deps.github.open_prs(repo_name)
        if p.base_ref == base_ref and not p.head_ref.startswith(BRANCH_PREFIX)
    ]  # fmt: skip
    if not prs:
        return Divided()
    with _lanes_lock(data_dir, repo_name):
        access = base_config.load_access(data_dir, repo_name, prs[0].base_sha)
        prs = [p for p in prs if is_trusted(Author(p.author_association, p.author_login), access)]
        found = lanes.divide(data_dir, repo_name, prs, base_ref)
    log.info("갈래 %s %s: %s, 기다림 %s", repo_name, base_ref, found.lanes, dict(found.waiting))
    return found


def _lanes_lock(data_dir: Path, repo_name: str) -> AbstractContextManager[None]:
    return exclusive(data_dir / "locks" / f"lanes-{repo_name.replace('/', '__')}")


def _targets(repo_name: str, deps: Deps, found: Divided) -> dict[int, ahead.Target]:
    """갈래마다 지금 미리 처리할 PR."""

    def passed(number: int, head: str) -> bool:
        runs = [r for r in deps.store.runs(repo_name, number, head) if r.state == "done"]
        return bool(runs) and runs[-1].test_status not in ahead.BAD

    out = {}
    with _lanes_lock(deps.settings.data_dir, repo_name):
        for lane in found.lanes:
            target = ahead.next_in_lane(
                deps.store.redis, repo.bare_path(deps.settings.data_dir, repo_name), repo_name,
                lane, found.heads, found.tip, waiting=found.waiting, passed=passed,
            )  # fmt: skip
            if target is not None:
                out[target.number] = target
    return out


def _start_ahead(job: PRJob, deps: Deps, found: Divided) -> None:
    """갈래마다 다음으로 미리 처리할 PR을 큐에 넣는다."""
    targets = _targets(job.repo, deps, found)
    for pr in sorted(found.prs, key=lambda p: -p.number):
        if pr.number in targets and pr.number != job.pr_number:
            deps.push_next(_job_of(job.repo, pr), held=False, front=False)


def _job_of(repo_name: str, pr: OpenPull) -> PRJob:
    return PRJob(
        repo=repo_name, pr_number=pr.number, kind="update", head_sha=pr.head_sha,
        base_sha=pr.base_sha, source="sync", author_login=pr.author_login or None,
    )  # fmt: skip


def _promote(job: PRJob, deps: Deps, refs: PullRefs, found: Divided) -> bool:
    """미리 고쳐 둔 것이 있고 대상 브랜치의 내용이 예상과 같으면, 고친 것을 한 커밋으로 올리고 그
    커밋의 검사를 큐에 넣는다."""
    data_dir, name, number = deps.settings.data_dir, job.repo, job.pr_number
    state = ahead.load(deps.store.redis, name, number)
    if state is None or not state.merged or not state.notes or state.head != refs.head_sha:
        return False
    bare = repo.bare_path(data_dir, name)
    if refs.head_repo != name or repo.tree_of(bare, found.tip) != state.base_tree:
        return False
    message = f"{refs.base_ref}를 합치고 {', '.join(state.notes)} (pr-proof)"
    commit = repo.bare_commit(
        bare, repo.tree_of(bare, state.merged), (refs.head_sha, found.tip), message,
        deps.github.identity(),
    )  # fmt: skip
    try:
        repo.push_bare(bare, commit, refs.head_ref)
    except repo.GitError as e:
        log.warning("미리 고친 커밋을 올리지 못해 다시 검사함 %s#%s: %s", name, number, e)
        return False
    deps.github.set_status(name, number, commit, report.QUEUED)
    deps.github.reply(name, number, f"✅ 미리 고쳐 둔 내용을 커밋으로 올렸습니다: {commit}\n\n"
                      + "\n".join(f"- {n}" for n in state.notes))  # fmt: skip
    base_sha = deps.github.pr_refs(name, number).base_sha
    deps.push_next(job.model_copy(update={"head_sha": commit, "base_sha": base_sha}), held=False)
    return True


def _run_ahead(job: PRJob, deps: Deps, refs: PullRefs, target: ahead.Target) -> str:
    """앞 PR이 머지된 것으로 보고 이 PR의 한 묶음을 돌린다. 충돌과 실패한 테스트를 고친 커밋은
    저장소 캐시에만 둔다."""
    store, name, number = deps.store, job.repo, job.pr_number
    attempt, final = retry.attempt()
    bare = repo.bare_path(deps.settings.data_dir, name)
    state = ahead.load(store.redis, name, number)
    if (
        state is None or state.head != job.head_sha or state.merged or state.failed
        or state.base_tree != repo.tree_of(bare, target.base)
    ):  # fmt: skip
        state = ahead.begin(bare, refs.head_sha, target)
        ahead.save(store.redis, bare, name, number, state)
        log.info("미리 시작 %s#%s: %s 다음", name, number, state.after)
    local = job.model_copy(update={"head_sha": state.tip, "base_sha": state.base})
    store.stands_for[state.tip] = refs.head_sha
    resume = _continues(local, deps)
    run_id = (store.running_run(local) if resume else None) or store.start_run(
        local, author=guard.author(refs)
    )
    github = ahead.AheadGitHub(deps.github, job, state)
    comment_id, finished = store.comment_to_edit(
        name, number, refs.head_sha, store.last_comment_id(name, number)
    )
    ctx = flow_context(replace(deps, github=github), run_id, comment_id, guard.author(refs))
    ctx.predicted, ctx.keep_comment = True, finished
    ctx.previous = graph.previous(local, ctx)
    try:
        result = graph.run_flow(local, ctx, retry=attempt > 1, resume=resume, staged=True)
    except Exception as e:
        if final:
            ahead.save(store.redis, bare, name, number,
                       state.model_copy(update={"failed": True}))  # fmt: skip
        if isinstance(e, retry.EnvironmentFailure):
            retry.environment_failure(local, ctx, run_id, final, e)
        else:
            retry.unexpected_error(local, ctx, run_id, final, e)
        raise
    stopped = result.get("stopped")
    if stopped == "next":
        store.heartbeat(run_id)
        store.set_comment(run_id, ctx.comment_id)
    elif stopped == "pushed":
        store.finish_run(run_id, "cancelled", comment_id=ctx.comment_id)
        kind, made = next((k, p) for k, p in result["proposals"].items() if p.commit)
        note = (
            (f"충돌 {result['conflict'].places}곳 해결" if result["conflict"].files
             else "커밋 기록을 이음") if kind == CONFLICT_BUNDLE
            else f"실패한 테스트 {len(result['test_fix'].failed)}개 고침"
        )  # fmt: skip
        state = state.model_copy(update={"tip": made.commit, "notes": [*state.notes, note]})
        ahead.save(store.redis, bare, name, number, state)
    elif stopped:
        store.finish_run(run_id, "cancelled", comment_id=ctx.comment_id)
        return "stale"
    else:
        status = result["test_run"].status
        store.finish_run(run_id, "done", test_status=status, comment_id=ctx.comment_id)
        merged = None if status in ahead.BAD else ahead.merge(bare, state.base, state.tip)
        state = state.model_copy(update={"merged": merged or "", "failed": merged is None})
        ahead.save(store.redis, bare, name, number, state)
        log.info("미리 끝냄 %s#%s: %s, %s", name, number, status, state.notes)
        return f"ahead:{status}"
    deps.push_next(job, held=True, front=False)
    return NEXT


def _wait_for(job: PRJob, deps: Deps, refs: PullRefs, first: int) -> str:
    """앞 PR이 머지되거나 닫힐 때까지 검사하지 않는다. 이미 그렇게 적었으면 다시 적지 않는다."""
    store = deps.store
    store.set_latest_head(job.repo, job.pr_number, refs.head_sha)
    if refs.head_sha != job.head_sha:
        return "stale"
    found = deps.github.result_comment(job.repo, job.pr_number)
    if skips(other_server(job, deps, found)):
        return ELSEWHERE
    runs = store.runs(job.repo, job.pr_number, job.head_sha)
    if runs and runs[-1].state == WAITING and runs[-1].waits_for == first:
        return WAITING
    comment_id, finished = store.comment_to_edit(
        job.repo, job.pr_number, job.head_sha, found.id if found is not None else None
    )
    if finished:
        deps.github.set_status(
            job.repo, job.pr_number, job.head_sha, report.waiting_status(first), comment_id
        )
    else:
        comment_id = deps.github.upsert_comment(
            job.repo, job.pr_number, report.render_waiting(job.head_sha, first), comment_id,
            head_sha=job.head_sha, search=False, status=report.waiting_status(first),
        )  # fmt: skip
    run_id = store.start_run(job, author=guard.author(refs))
    store.finish_run(run_id, WAITING, comment_id=comment_id, waits_for=first)
    return WAITING


def _start_freed(job: PRJob, deps: Deps, found: Divided, *, merged: bool = False) -> None:
    """기다리던 PR 중 더 기다리지 않아도 되거나 기다릴 PR이 바뀐 것을 큐에 넣는다. merged면
    대상 브랜치가 나아갔으므로 이미 검사한 PR도 넣는다: 저장한 판단과 닿지 않는
    테스트의 결과는 다시 쓴다."""
    others = (pr for pr in found.prs if pr.number != job.pr_number)
    for pr in sorted(others, key=lambda p: -p.number):  # 맨 앞에 넣으므로 큰 번호부터
        runs = [r for r in deps.store.runs(job.repo, pr.number, pr.head_sha) if r.kind == "update"]
        if not runs:
            continue
        first, last = found.waiting.get(pr.number), runs[-1]
        moved = last.state == WAITING and last.waits_for != first
        if moved or (merged and first is None and last.state == "done"):
            deps.push_next(_job_of(job.repo, pr), held=False)


def _start_stacked(job: PRJob, deps: Deps, refs: PullRefs) -> None:
    """닫힌 PR과 쌓여 있던 PR 중 결과가 달라질 것을 다시 검사한다 (4.15 "쌓인 PR"): 머지됐으면 그
    브랜치를 대상으로 하는 PR, 머지되지 않았으면 그 PR까지 합쳐야 통과하던 아래의 PR."""
    if refs.head_repo != job.repo:
        return
    for pr in deps.github.open_prs(job.repo):
        on_top, below = pr.base_ref == refs.head_ref, pr.head_ref == refs.base_ref
        if not (on_top if refs.merged else below) or pr.head_ref.startswith(BRANCH_PREFIX):
            continue
        runs = [r for r in deps.store.runs(job.repo, pr.number, pr.head_sha) if r.kind == "update"]
        if runs and runs[-1].state == "done":
            if refs.merged or runs[-1].test_status in ahead.BAD:
                deps.push_next(_job_of(job.repo, pr), held=False)


def run_admitted(
    job: PRJob, deps: Deps, refs: PullRefs, *, carry: bool = True, claim: bool = False
) -> str:
    """가드레일(8.6)을 지난 update 작업을 돌린다. refs는 같은 작업에서 방금 조회한 PR이다.

    웹훅은 순서대로 오지 않을 수 있다. 옛 커밋의 웹훅이 늦게 오면 Redis의 최신 head가 옛 커밋으로
    덮이고, 그대로 두면 옛 커밋의 결과가 PR에 남는다. 그래서 최신 head를 GitHub의 값으로 바로잡고,
    이 작업의 커밋이 지금 head가 아니면 더 새 커밋의 작업(또는 동기화)에 맡긴다.

    코멘트를 고치기 전에 결과 코멘트의 표시로 다른 서버가 이 PR을 맡고 있는지 본다(`other_server`).
    검사하지 않거나 미루면 코멘트를 건드리지 않고 runs에 그 상태만 남긴다. claim은 사람이 단
    `/recheck`의 작업이고, 표시와 관계없이 검사한다.

    이 커밋이 파이프라인 수정안의 머지 커밋이고 내용이 검증한 수정안과 같으면 검사하지 않고 검증한
    결과를 옮겨 적는다(`carry_plan`). carry가 False면(`/recheck`) 늘 처음부터 검사한다.
    """
    store, github = deps.store, deps.github
    attempt, final = retry.attempt()
    store.set_latest_head(job.repo, job.pr_number, refs.head_sha)
    if refs.head_sha != job.head_sha:
        return "stale"
    looked = github.server is not None
    try:
        found = github.result_comment(job.repo, job.pr_number) if looked else None
        verdict = other_server(job, deps, found, claim=claim)
        tip = github.branch_tip(job.repo, refs.base_ref) if refs.base_ref else ""
    except retry.EnvironmentFailure:
        if final:
            store.release(job)  # 아직 runs 기록 전이다 (admit과 같다)
        raise
    resume = carry and _continues(job, deps)
    if skips(verdict):
        state = ELSEWHERE if verdict.action == "elsewhere" else DEFERRED
        store.finish_run(store.start_run(job, author=guard.author(refs)), state)
        return state
    run_id = (store.running_run(job) if resume else None) or store.start_run(
        job, author=guard.author(refs), base=base_at(refs.base_ref, tip) if tip else None
    )
    if looked:
        last_id = found.id if found is not None else None
    else:
        last_id = store.last_comment_id(job.repo, job.pr_number)
    comment_id, finished = store.comment_to_edit(job.repo, job.pr_number, job.head_sha, last_id)
    fresh = looked or last_id is not None  # 코멘트가 있는지 다시 찾지 않는다
    ctx = flow_context(deps, run_id, comment_id, guard.author(refs))
    try:
        if carry:
            ctx.previous, ctx.keep_comment = graph.previous(job, ctx), finished
        if resume or ctx.keep_comment:
            pass  # 적어 둔 결과나 진행 글을 그대로 둔다
        else:
            ctx.comment_id = github.upsert_comment(
                job.repo, job.pr_number, report.render_progress(job.head_sha, "체크아웃"),
                comment_id, head_sha=job.head_sha, search=not fresh, status=report.CHECKING,
            )  # fmt: skip
        # 이전 커밋의 열린 제안을 정리한다. 머지됐는지도 여기서 알게 된다 (루프 방지에 쓴다)
        proposal.refresh(store, github, job.repo, job.pr_number)
        plan = "이어서 돎" if resume else carry_plan(job, ctx) if carry else "/recheck"
        proposal.supersede(store, github, job.repo, job.pr_number, job.head_sha)
        if isinstance(plan, Carry):
            result = graph.carry_flow(job, ctx, plan.values)
        else:
            if carry and not resume and plan != merged_fix_pure.NOT_MERGE_COMMIT:
                log.info("수정안의 머지 커밋이지만 처음부터 검사함 %s#%s %s: %s",
                         job.repo, job.pr_number, job.head_sha[:7], plan)  # fmt: skip
            result = graph.run_flow(
                job, ctx, retry=attempt > 1, resume=resume, staged=deps.push_next is not None
            )
    except (DependencyInstallError, *retry.EnvironmentFailure) as e:
        retry.environment_failure(job, ctx, run_id, final, e)
        raise
    except Exception as e:  # 파이프라인 버그, rq JobTimeoutException(작업 시간 초과)
        retry.unexpected_error(job, ctx, run_id, final, e)
        raise

    if result.get("stopped") == "next":
        store.heartbeat(run_id)
        store.set_comment(run_id, ctx.comment_id)
        deps.push_next(job, held=True)
        return NEXT
    if result.get("stopped"):
        store.finish_run(run_id, "cancelled", comment_id=ctx.comment_id)
        _push_new_commit(job, deps, result)
        return "stale"  # 새 커밋의 작업이 코멘트를 이어서 고친다
    run = result["test_run"]
    store.finish_run(run_id, "done", test_status=run.status, comment_id=ctx.comment_id)
    return run.status


def _continues(job: PRJob, deps: Deps) -> bool:
    """이 커밋의 검사를 멈춘 곳부터 이어 갈지. 파이프라인의 코드가 그 뒤 바뀌었으면 저장된 상태의
    모양이 다를 수 있어 처음부터 한다."""
    runs = [r for r in deps.store.runs(job.repo, job.pr_number, job.head_sha) if r.kind == "update"]
    if (
        deps.push_next is None
        or not runs
        or runs[-1].pipeline_commit != (version.current() or None)
    ):
        return False
    return graph.unfinished(job, flow_context(deps, run_id=0, comment_id=None))


def _push_new_commit(job: PRJob, deps: Deps, result: graph.FlowState) -> None:
    """충돌이나 테스트를 고친 커밋을 올렸으면 그 커밋의 검사를 바로 큐에 넣는다."""
    if result.get("stopped") != "pushed" or deps.push_next is None:
        return
    commit = next((p.commit for p in result.get("proposals", {}).values() if p.commit), "")
    deps.github.set_status(job.repo, job.pr_number, commit, report.QUEUED)
    base_sha = deps.github.pr_refs(job.repo, job.pr_number).base_sha
    deps.push_next(job.model_copy(update={"head_sha": commit, "base_sha": base_sha}), held=False)


def other_server(
    job: PRJob, deps: Deps, found: ResultComment | None, *, claim: bool = False
) -> Verdict:
    """결과 코멘트(found, 이 계정이 단 것)의 표시를 읽어 이 PR의 지금 커밋(job.head_sha)을 이
    서버가 다룰지 정한다 (`other_server_pure.decide`). 코멘트를 고치거나 모델을 부르기 전에 부른다.

    미룬 적이 있는지는 이 커밋의 runs에서 처음 미룬 때로 안다. 검사하지 않거나 미룰 때, 판이 낮은
    서버의 것을 넘겨받을 때는 로그 한 줄과 운영 알림으로 사람에게 권한다. 저장소를 목록에서 빼지
    않고 PR에도 아무것도 달지 않는다.
    """
    me = deps.github.server
    if me is None:
        return Verdict("check")
    head = job.head_sha or ""
    owner = read_owner(found.marker) if found is not None else None
    deferred = [
        r.finished_at for r in deps.store.runs(job.repo, job.pr_number, head)
        if r.state == DEFERRED and r.finished_at is not None
    ]  # fmt: skip
    verdict = decide(
        owner, me, head, claim=claim, deferred_at=min(deferred, default=None),
        now=datetime.now(UTC),
    )  # fmt: skip
    _tell(job, deps, me, verdict)
    return verdict


def _tell(job: PRJob, deps: Deps, me: Server, verdict: Verdict) -> None:
    other = verdict.other
    if other is None:
        return
    where = f"{job.repo}#{job.pr_number} {(job.head_sha or '')[:7]}"
    if verdict.timed_out:
        log.warning(
            "다른 pr-proof 서버 %s(판 %s)가 %d분이 지나도 이 커밋을 처리하지 않아 "
            "넘겨받아 검사함: %s",
            other.server_id, other.version, DEFER_WAIT.total_seconds() // 60, where,
        )  # fmt: skip
        return
    if not should_recommend(verdict):
        log.info("사람이 단 명령이라 다른 pr-proof 서버 %s(판 %s)의 코멘트를 넘겨받아 검사함: %s",
                 other.server_id, other.version, where)  # fmt: skip
        return
    text = ops_alert_pure.other_server_text(job.repo, me.version, other.version, verdict.relation)
    log.warning("%s (%s, 다른 서버 %s)", text, where, other.server_id)
    notify.send_text(
        ops_alert_pure.other_server_key(job.repo, other.server_id), text, deps.settings.data_dir,
        window_seconds=ops_alert_pure.OTHER_SERVER_WINDOW_SECONDS,
    )  # fmt: skip


@dataclass(frozen=True)
class Carry:
    """옮겨 적을 그래프 상태 (`graph.carry_flow`)."""

    values: graph.FlowState


def carry_plan(job: PRJob, ctx: graph.FlowContext) -> Carry | str:
    """이 커밋에 검증한 결과를 옮겨 적을 수 있으면 그 상태, 아니면 까닭 (4.9 "수정안 PR 상태
    관리"). 판정은 `merged_fix_pure`가 하고 여기서는 재료를 모은다: 수정안과 저장한 수정 시도, 두
    커밋의 검사 기록, 검증한 커밋의 체크포인트, bare 캐시의 머지 커밋(부모, 트리, 파일).

    `proposal.refresh` 뒤에 부른다(머지 여부와 머지 커밋을 거기서 안다). bare 캐시를 받지 못하면
    환경 오류로 올라간다(처음부터 검사해도 같은 곳에서 실패한다).
    """
    store = ctx.store
    picked = merged_fix_pure.merged_proposal(store.proposals(job.repo, job.pr_number), job.head_sha)
    if isinstance(picked, str):
        return picked
    assert picked.attempt_id is not None
    attempt = store.fix_attempt(picked.attempt_id)
    problem = merged_fix_pure.attempt_problem(attempt, picked)
    if problem is not None:
        return problem
    assert attempt is not None and attempt.patch is not None
    verified_sha = picked.head_sha
    problem = merged_fix_pure.runs_problem(
        store.runs(job.repo, job.pr_number, verified_sha),
        store.runs(job.repo, job.pr_number, job.head_sha),
        version.current(),
    )
    if problem is not None:
        return problem
    check, values = _verified_check(job.model_copy(update={"head_sha": verified_sha}), ctx,
                                    picked.skill)  # fmt: skip
    problem = merged_fix_pure.state_problem(
        check, bundle=picked.skill, attempt_id=picked.attempt_id, base_sha=job.base_sha
    )
    if problem is not None:
        return problem
    assert isinstance(check.found, Found) and check.decisions is not None
    assert check.fix is not None and job.head_sha is not None
    bare = repo.ensure_bare(ctx.data_dir, job.repo)
    repo.fetch_commit(bare, verified_sha)
    repo.fetch_commit(bare, job.head_sha)
    try:
        expected = repo.patched_tree(
            bare, verified_sha, attempt.patch.encode(), ctx.data_dir / "tmp"
        )
    except repo.GitError as e:
        log.info("저장한 패치를 검증한 커밋에 다시 적용하지 못함: %s", e)
        return "저장한 패치를 검증한 커밋에 적용하지 못함"
    problem = merged_fix_pure.merge_problem(
        verified_sha, repo.commit_parents(bare, job.head_sha), repo.tree_of(bare, job.head_sha),
        expected,
    )  # fmt: skip
    if problem is not None:
        return problem
    lines: dict[str, list[str] | None] = {}

    def lines_of(path: str) -> list[str] | None:
        if path not in lines:
            lines[path] = repo.bare_lines(bare, job.head_sha, path)
        return lines[path]

    moved = merged_fix_pure.carried(
        check.found, check.decisions, merged_fix_pure.fixed_ids(check.fix), attempt.patch,
        lines_of,
    )  # fmt: skip
    if isinstance(moved, str):
        return moved
    found, decisions = moved
    if records.mark_rejected(store, job, found) != found:
        return "검증한 뒤 같은 줄을 고친 수정안이 거절됨"
    out: graph.FlowState = {
        "doc_rules": found, "test_run": check.test_run, "fix_decisions": decisions,
        "carried": CarriedFrom(picked.number, picked.skill, verified_sha,
                               merged_fix_pure.unverified_count(check.fix)),
    }  # fmt: skip
    if values.get("pr_checks") is not None:
        out["pr_checks"] = values["pr_checks"]
    if values.get("pr_description") is not None:
        # PR 글도 사람의 커밋도 그대로이고 수정안의 변경은 세지 않으므로 검증한 커밋의 결과를 쓴다.
        # 수정안이 바꾼 줄을 가리키면 처음부터 검사한다
        description = merged_fix_pure.carried_description(values["pr_description"], attempt.patch)
        if isinstance(description, str):
            return description
        out["pr_description"] = description
    if values.get("linked_issues") is not None:
        # 이슈 글은 그대로이고 항목은 줄을 가리키지 않으므로 검증한 커밋의 결과를 그대로 쓴다
        out["linked_issues"] = values["linked_issues"]
    if values.get("rag_switch") is not None:
        out["rag_switch"] = values["rag_switch"]
    return Carry(out)


def _verified_check(
    verified: PRJob, ctx: graph.FlowContext, bundle: str
) -> tuple[VerifiedCheck, dict[str, Any]]:
    values, finished = graph.finished_values(verified, ctx)
    job = values.get("job")
    return VerifiedCheck(
        finished=finished,
        base_sha=job.base_sha if isinstance(job, PRJob) else None,
        found=values.get("doc_rules"),
        test_run=values.get("test_run"),
        decisions=values.get("fix_decisions"),
        fix=values.get(graph.STATE_KEYS[bundle][0]),
        pr_checks=values.get("pr_checks"),
        pr_description=values.get("pr_description"),
        linked_issues=values.get("linked_issues"),
    ), dict(values)


def _tell_stopped(job: PRJob, deps: Deps, refs: PullRefs) -> None:
    """닫힌 PR에서 끝나지 않은 검사의 기록을 닫고, 코멘트의 진행 글을 중단했다는 글로 바꾼다. 검사가
    도는 중에 멈췄든 다음 묶음을 기다리다 멈췄든 뒤에 도는 것은 닫힘 작업뿐이라 여기서 한다. 다른
    서버가 단 코멘트는 그 서버가 고친다."""
    deps.store.cancel_unfinished(job.repo, job.pr_number)
    found = deps.github.result_comment(job.repo, job.pr_number)
    if found is None:
        return _end_status(job, deps, refs)
    owner, me = read_owner(found.marker), deps.github.server
    if owner is not None and me is not None and owner.server_id != me.id:
        return
    body = deps.github.issue_comment(job.repo, found.id).body.partition("\n")[2]  # 첫 줄은 표시
    stopped = report.stopped_by_close(body, merged=refs.merged)
    if stopped is not None:
        head_sha = owner.head_sha if owner is not None else refs.head_sha
        deps.github.upsert_comment(
            job.repo, job.pr_number, stopped, found.id, head_sha=head_sha, search=False,
            status=report.closed_status(merged=refs.merged),
        )  # fmt: skip
    _end_status(job, deps, refs, found.id)


def _end_status(job: PRJob, deps: Deps, refs: PullRefs, comment_id: int | None = None) -> None:
    """닫힌 PR의 마지막 커밋에 남은 진행 중 상태를 끝낸다. 결과가 있는 커밋을 다시 검사할 때는
    코멘트를 두고 상태만 바꾸므로 코멘트로는 알 수 없다. 앞서 나온 결과가 있으면 그것으로
    되돌린다."""
    statuses = deps.github.statuses(job.repo, refs.head_sha)
    if not statuses or statuses[0].state != "pending":
        return
    ended = next((s for s in statuses if s.state != "pending"), None)
    status = ended or report.closed_status(merged=refs.merged)
    deps.github.set_status(job.repo, job.pr_number, refs.head_sha, status, comment_id)


def process_close(job: PRJob, deps: Deps) -> str:
    """원본 PR이 닫혔다: 진행 중인 검사를 멈추고, 남은 제안 PR을 닫고 브랜치를 지운다 (F10).

    돌고 있는 검사를 멈추는 것은 이 작업이 아니라 웹훅을 받은 api다(`app/api/queue.py`): 닫힘
    소식을 받는 즉시 최신 head를 닫힘 표시로 바꾸고, 돌던 작업이 다음 확인(단계 사이, 테스트 중에는
    10초마다)에서 낡은 작업으로 보고 멈춘다. 한 PR의 작업은 한 번에 하나라
    이 작업은 돌던 검사가 끝난 뒤에야 돈다.
    여기서는 표시를 한 번 더 적고(동기화가 넣은 닫힘 작업은 api가 표시하지 않는다) 수정안을 닫고,
    끝나지 않은 검사의 코멘트에 중단했다고 적는다.
    다시 열리면(reopened) 웹훅이 최신 head를 새로 적는다.

    먼저 GitHub에서 PR이 정말 닫혔는지 본다. closed 웹훅이 reopened보다 늦게 오거나, 동기화의
    열린 PR 목록이 잘려 열린 PR이 빠지면, 열린 PR의 제안을 닫게 된다. 열려 있으면 api가 적은 닫힘
    표시를 GitHub의 지금 head로 되돌린다(그 사이 멈춘 검사는 동기화가 다시 넣는다).
    """
    _, final = retry.attempt()
    try:
        refs = deps.github.pr_refs(job.repo, job.pr_number)
        if refs.open:
            deps.store.set_latest_head(job.repo, job.pr_number, refs.head_sha)
            return "still_open"
        deps.store.set_latest_head(job.repo, job.pr_number, CLOSED_HEAD)
        closed = proposal.close_all(deps.store, deps.github, job.repo, job.pr_number)
        _tell_stopped(job, deps, refs)
        if deps.push_next is not None:
            found = _lanes(job.repo, refs.base_ref, deps)
            _start_freed(job, deps, found, merged=refs.merged)
            _start_ahead(job, deps, found)
            _start_stacked(job, deps, refs)
    except Exception:
        if final:
            deps.store.release(job)
        raise
    return f"closed:{closed}"
