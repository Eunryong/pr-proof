"""환경 처방 정하기 (DESIGN 4.5 "환경 처방 정하기"): 모델이 저장소의 base 커밋을 읽고 처방을 쓰고,
프로그램이 그 처방을 base에서 굽고 돌려 확인한다. 틀리면 그 결과를 다음 회차에 주고 고치게 한다.

모델은 base 커밋의 side worktree를 복사한 모델 폴더를 읽기 도구로 읽는다(`ModelBackend.reading`,
claude 구현은 Read·Grep·Glob, 8.4). 그리고 같은 커밋의 복사본이 든 일회용 컨테이너에서 명령을 직접
돌려 본다(`workbench.py`): 저장소의 글대로 설치하고 빌드·테스트해 보고, 된 방법을 처방으로 쓴다.
읽을 파일은 모델이 스스로 찾는다. 프로그램이 "빌드 파일 이름"을 골라 주면 그것이 새 고정 목록이
되고, 명령이 문서나 스크립트에만 적힌 저장소에서 명령을 놓친다.
base의 환경을 정할 때는 PR의 diff, 설명, 코멘트를 주지 않는다. 믿는 작성자의 PR에 맞출 때만(`pr`)
모델이 PR의 코드를 읽고, 처방을 PR의 커밋에서 돌려 확인한다. 그때도 네트워크가 닿는 작업대에는
base의 코드만 있다.

회차마다 한 일과 결과는 실패한 것까지 `env_history`에 남기고, 다음에 환경을 정하는 모델이 읽는다
(`history.py`).

회차는 공용 틀(`model/loop.py`)의 write → verify다. write는 모델 호출 하나, verify는 처방 검사, 층
굽기(`install.ensure_layers`), base에서 빌드·테스트(`run.run_recipe`)다. 확인한 처방은
`env_plans`에 기댄 경로의 git 객체 해시와 함께 저장하고, 그 경로가 모두 그대로인 base에서는 모델을
부르지 않고 다시 쓴다. 그렇지 않으면 가장 최근 처방을 새 base에서 먼저 굽고 돌린다. 층의 키는
처방의 글과 의존성 입력이라 입력이 그대로면 구워 둔 층을 다시 쓰고 빌드·테스트만 돈다. 바뀐 것이
설치 입력(`deps.inputs`)뿐이고 통과하면 모델을 부르지 않고 새 base의 해시로 다시 저장한다. 지시문,
모델, 그 밖의 기댄 파일(README, Makefile 등)이 바뀌었으면 통과해도 모델에게 그 처방과 결과를 보이고,
모델이 그대로 둘지(keep) 고칠지 정한다(`plan_pure.review_reasons`). 명령을 바꿔야 하는지는 글을
읽어야 알 수 있기 때문이다. 틀리면 그 결과를 첫 회차에 직전 답으로 준다. 다시 보던 중 호출 상한이나
모델 호출 실패로 끝나면 통과한 옛 처방을 저장하지 않고 이번에만 쓴다(다음 base에서 다시 본다).
확인하지 못한 처방, 호출 상한, 모델 호출 실패는 저장하지 않는다. 굽는 중의
네트워크 실패와 docker 오류(`SandboxError`)는 환경 오류라 회차로 세지 않고 그대로 올라간다.
"""

import json
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from app.shared.db_pure import EnvPlanEntry
from app.worker.env import history
from app.worker.env.install import Limits, ensure_layers
from app.worker.env.install_pure import BakeFailed
from app.worker.env.plan_pure import (
    ANSWER_SCHEMA,
    CALL_BUDGET_USD,
    KEEP_NOT_ALLOWED,
    MAX_COMMANDS,
    MAX_ROUNDS,
    MAX_TOOL_USES,
    PROMPT_VERSION,
    RED_NOT_ALLOWED,
    SYSTEM_PROMPT,
    THINKING_TIMEOUT_S,
    Answer,
    BaseIsRed,
    BaseRun,
    Keep,
    NothingToRun,
    Platform,
    Previous,
    RecipeAnswer,
    StoredPlan,
    UnplannedKind,
    bake_feedback,
    base_run_of,
    base_run_to_json,
    build_prompt,
    failing_step,
    is_fresh,
    judge_run,
    plan_reads,
    problems_feedback,
    read_answer,
    reads_problems,
    review_note,
    review_reasons,
    run_feedback,
    stored_plan,
)
from app.worker.env.recipe_pure import (
    BUILTIN_JSON,
    Builtin,
    EnvRecipe,
    Recipe,
    recipe_json,
    validate,
)
from app.worker.env.run import run_recipe as run_layers
from app.worker.env.workbench import opened as open_workbench
from app.worker.git import repo
from app.worker.git.git_pure import TreeEntry
from app.worker.model.loop import (
    LoopPolicy,
    LoopState,
    Verdict,
    WriteFailed,
    WriteResult,
    build_loop,
)
from app.worker.model.mcp_pure import ToolLimits
from app.worker.model.model_backend import AskModel, ReadCode
from app.worker.sandbox import docker_cli
from app.worker.store.budget import CallBudget
from app.worker.store.call_budget_pure import Denied, EnvScope
from app.worker.store.state import Store
from app.worker.testing.test_run_pure import TestRun

log = logging.getLogger(__name__)

_TREE_MODE = "040000"


@dataclass(frozen=True)
class Round:
    """회차 하나의 기록. feedback은 다음 회차에 준 글이고, 확인을 통과했으면 비었다."""

    number: int
    summary: str
    feedback: str = ""
    answer: Mapping[str, object] | None = None  # 그 회차에 모델이 낸 답


@dataclass(frozen=True)
class PrTarget:
    """처방을 맞출 PR. plan_id는 지금의 처방(없으면 None), note는 첫 회차에 보일, 처방을
    고칠 이유다."""

    number: int
    head_sha: str
    plan_id: int | None
    note: str


@dataclass(frozen=True)
class EnvReady:
    """base에서 확인한 처방. base_run.base_is_red가 있으면 처방은 맞고 base 자체가 빨갛다."""

    plan_id: int
    recipe: Recipe
    base_run: BaseRun
    reads: Mapping[str, str]  # 기댄 경로 → base의 git 객체 해시
    cached: bool
    rounds: tuple[Round, ...] = ()


@dataclass(frozen=True)
class EnvUnplanned:
    """처방이 없다. unverified면 reason이 마지막 회차의 확인 결과다."""

    kind: UnplannedKind
    reason: str
    rounds: tuple[Round, ...] = ()


EnvPlan = EnvReady | EnvUnplanned


def plan_environment(
    worktree: Path,
    base_sha: str,
    *,
    store: Store,
    budget: CallBudget,
    model: str,
    read_code: ReadCode,
    limits: Limits,
    builtin: "Callable[[Path], TestRun]",
    names: docker_cli.Names = docker_cli.DEFAULT_NAMES,
    bake_and_run: "BakeAndRun | None" = None,
    cache: Path | None = None,
    pr: PrTarget | None = None,
    max_rounds: int = MAX_ROUNDS,
) -> EnvPlan:
    """base_sha의 처방을 돌려준다. worktree는 그 저장소의 worktree(base의 side worktree를 여기서
    만든다), model은 `model.env`다. 저장한 처방이 그대로 쓸 만하면 모델을 부르지 않는다. 아니면
    가장 최근 처방을 새 base에서 먼저 돌려 보고, 설치 입력 말고 바뀐 것이 있으면 모델이 다시
    본다. builtin은 그 폴더를 파이프라인의 Python 실행 방법으로 돌리는 함수다(모델이 처방 대신 고를
    수 있다). bake_and_run은 처방을 굽고 돌리는 함수다(기본은 docker로). cache는 의존성 층을 굽는
    동안 붙일 저장소의 캐시 폴더다. pr이 있으면 저장한 것을 그대로 쓰지 않고
    모델이 pr.plan_id의 처방을 max_rounds회 안에 고치고, PR의 커밋에서 확인한다.

    docker나 네트워크가 실패하면 SandboxError, git이 실패하면 GitError를 올린다.
    """
    planned = _planned(
        worktree, base_sha, store=store, budget=budget, model=model, read_code=read_code,
        limits=limits, builtin=builtin, names=names, bake_and_run=bake_and_run, cache=cache,
        pr=pr, max_rounds=max_rounds,
    )  # fmt: skip
    for r in planned.rounds:
        history.add(store, budget.repo, pr_number=pr.number if pr else None,
                    commit_sha=pr.head_sha if pr else base_sha, summary=r.summary,
                    detail=r.feedback, answer=r.answer)  # fmt: skip
    return planned


def _planned(
    worktree: Path, base_sha: str, *, store: Store, budget: CallBudget, model: str,
    read_code: ReadCode, limits: Limits, builtin: "Callable[[Path], TestRun]",
    names: docker_cli.Names, bake_and_run: "BakeAndRun | None", cache: Path | None,
    pr: PrTarget | None, max_rounds: int,
) -> EnvPlan:  # fmt: skip
    scope = EnvScope(budget.repo)
    saved = None
    if pr is None:
        saved = _saved(worktree, base_sha, store=store, repo_name=budget.repo, model=model)
    if saved is not None:
        budget.record_hit(scope, stage="env", tier="light", model=model)
        return saved
    run_recipe = bake_and_run or _docker_bake_and_run(limits, names, cache, builtin)
    latest = _latest(store, worktree, base_sha, budget.repo) if pr is None else None
    if latest is None:
        denied = budget.decide(scope, "light")
        if isinstance(denied, Denied):
            return EnvUnplanned("cap", denied.reason)
    start: _Start | None = None
    current: EnvPlanEntry | None = None
    if pr is not None:
        current = store.env_plan(pr.plan_id) if pr.plan_id is not None else None
        read = _read(current) if current is not None else None
        previous = Previous(read.raw if read else None, pr.note, may_choose_red=False)
        why = f"PR #{pr.number}에 맞게 고치러 감"
        start = _Start(previous, None, Round(0, why, pr.note), pr.plan_id or 0)
    elif latest is not None:
        with repo.side_worktree(worktree, base_sha) as side:
            tried = _retry_latest(latest, side, base_sha, run_recipe, store=store,
                                  repo_name=budget.repo, model=model)  # fmt: skip
        if isinstance(tried, EnvReady):
            budget.record_hit(scope, stage="env", tier="light", model=model)
            return tried
        start = tried
        denied = budget.decide(scope, "light")
        if isinstance(denied, Denied):
            unplanned = EnvUnplanned("cap", denied.reason, (start.round,))
            return _unreviewed(start, unplanned) if start.keepable is not None else unplanned
    target = pr.head_sha if pr is not None else base_sha
    root = _root_listing(repo.base_root_entries(worktree, target))
    platform = Platform(
        arch=docker_cli.run("info", "--format", "{{.Architecture}}").stdout.strip(),
        cpus=limits.cpus,
        memory_gb=limits.memory_gb,
        install_timeout_s=limits.install_timeout_s,
        step_timeout_s=limits.step_timeout_s,
    )
    # 회차마다 모델 호출 하나와 층 둘의 굽기, 실행 단계들이 있다
    round_s = THINKING_TIMEOUT_S + 4 * limits.install_timeout_s
    commands = ToolLimits(calls=MAX_COMMANDS, seconds=limits.install_timeout_s)
    with ExitStack() as stack:
        side = stack.enter_context(repo.side_worktree(worktree, target))
        # 네트워크가 닿는 작업대에는 PR의 코드를 넣지 않는다
        bench_side = side
        if pr is not None:
            bench_side = stack.enter_context(repo.side_worktree(worktree, base_sha))
        bench = stack.enter_context(
            open_workbench(bench_side, limits, lifetime_s=MAX_ROUNDS * round_s, names=names)
        )
        span = None
        if pr is not None:
            span = (repo.merge_base(worktree, base_sha, pr.head_sha), pr.head_sha)
        events = history.lay_out(side, store, budget.repo, changes=span)
        ask = stack.enter_context(read_code(side, command=bench.run, limits=commands))
        repo.reset_worktree(side)  # 이력은 모델이 읽는 폴더에만 남긴다
        planner = _Planner(side, target, ask, root, platform, store=store, budget=budget,
                           model=model, run_recipe=run_recipe, start=start,
                           max_rounds=max_rounds, pr=pr, current=current,
                           events=events, span=span)  # fmt: skip
        planned = planner.run()
    if (
        isinstance(planned, EnvUnplanned) and planned.kind != "nothing_to_run"
        and start is not None and start.keepable is not None
    ):  # fmt: skip
        return _unreviewed(start, planned)
    return planned


def _unreviewed(start: "_Start", unplanned: EnvUnplanned) -> EnvReady:
    """다시 보던 저장한 처방을 모델이 끝내 보지 못했다(호출 상한, 실패, 회차 안에 확인 못 함).
    새 base에서 통과한 그 처방을 이번에만 쓰고 저장하지 않는다. 다음 base에서 다시 본다."""
    assert start.keepable is not None
    kept = start.keepable
    log.warning("저장한 처방 #%s을 다시 보지 못해 이번에만 그대로 씀: %s", start.plan_id,
                unplanned.reason)  # fmt: skip
    note = Round(0, f"다시 보지 못해 저장한 처방 #{start.plan_id}을 이번에만 그대로 씀: "
                    f"{unplanned.kind}")  # fmt: skip
    return EnvReady(start.plan_id, kept.recipe, base_run_of(kept.run, ""), kept.reads,
                    cached=True, rounds=(*unplanned.rounds, note))  # fmt: skip


# 처방과 그 처방을 돌릴 폴더 → 굽지 못한 층 또는 base에서 돌린 결과
BakeAndRun = Callable[[Recipe, Path], BakeFailed | TestRun]


def _docker_bake_and_run(
    limits: Limits, names: docker_cli.Names, cache: Path | None, builtin: Callable[[Path], TestRun]
) -> BakeAndRun:
    def bake_and_run(recipe: Recipe, side: Path) -> BakeFailed | TestRun:
        repo.reset_worktree(side)
        if isinstance(recipe, Builtin):
            return builtin(side)
        layers = ensure_layers(recipe, side, limits, names=names, cache=cache)
        if isinstance(layers, BakeFailed):
            return layers
        built = ", ".join(f"{layer.name} {'다시 씀' if layer.reused else '구움'}"
                          for layer in layers.layers)  # fmt: skip
        log.info("환경 처방의 층: %s", built)
        return run_layers(layers, recipe, side, limits, names=names)

    return bake_and_run


@dataclass(frozen=True)
class _Latest:
    """가장 최근에 저장한 처방 (그대로는 쓰지 못한 것)."""

    plan_id: int
    recipe: Recipe
    raw: Mapping[str, object]  # 첫 회차에 직전 답으로 보이는 모양
    stored: StoredPlan

    @property
    def reads(self) -> tuple[str, ...]:
        return tuple(self.stored.reads)


@dataclass(frozen=True)
class _Start:
    """옛 처방을 새 base에서 돌린 결과. 첫 회차의 직전 답이 된다."""

    previous: Previous
    choosable: "_Verified | None"
    round: Round
    plan_id: int
    # 통과했지만 모델이 다시 볼 처방. 모델이 keep으로 답하면 이것을 저장한다
    keepable: "_Verified | None" = None


def _latest(store: Store, worktree: Path, base_sha: str, repo_name: str) -> _Latest | None:
    """그 저장소의 가장 최근 처방. 모델·프롬프트 판은 여기서 보지 않는다(`_retry_latest`가 본다).
    PR에 맞춘 처방은 기댄 파일이 base에 모두 있을 때만, 곧 머지된 뒤에만 본다."""
    for entry in store.env_plans(repo_name):
        read = _read(entry)
        if read is None:
            continue
        if entry.pr_number is not None:
            found = _blobs(worktree, base_sha, read.reads)
            if any((path in found) != bool(sha) for path, sha in read.stored.reads.items()):
                continue
        return read
    return None


def _read(entry: EnvPlanEntry) -> _Latest | None:
    """저장한 한 줄. 깨졌거나 지금의 처방 검사를 지나지 못하면 None."""
    plan = stored_plan(
        model=entry.model, prompt_version=entry.prompt_version, recipe_json=entry.recipe_json,
        reads_json=entry.reads_json, base_run_json=entry.base_run_json,
    )  # fmt: skip
    recipe = validate(plan.recipe) if plan is not None else []
    if plan is None or isinstance(recipe, list):
        return None
    raw = (
        {"kind": "python_builtin", "recipe": None} if plan.recipe == BUILTIN_JSON
        else {"kind": "recipe", "recipe": recipe_json(recipe)}
    ) | {"reads": list(plan.reads)}  # fmt: skip
    return _Latest(entry.id, recipe, raw, plan)


def _retry_latest(
    latest: _Latest, side: Path, base_sha: str, run_recipe: BakeAndRun, *,
    store: Store, repo_name: str, model: str,
) -> EnvReady | _Start:  # fmt: skip
    """옛 처방을 새 base에서 굽고 돌린다. 맞고 바뀐 것이 설치 입력뿐이면 새 base의 해시로 저장한
    처방, 맞지만 다시 볼 까닭이 있으면 모델이 keep을 고를 수 있는 첫 회차의 자료, 틀리면 그 결과를
    준 첫 회차의 자료."""
    head = f"저장한 처방 #{latest.plan_id}을 바뀐 base에서 돌림"
    result = run_recipe(latest.recipe, side)
    if isinstance(result, BakeFailed):
        what = "시간 상한" if result.timed_out else f"종료 코드 {result.exit_code}"
        summary = f"{head}: 층 {result.layer}을 굽지 못함: {result.step}, {what}"
        feedback, choosable = bake_feedback(result), None
    else:
        found = _blobs(side, base_sha, latest.reads)
        verdict = judge_run(result, latest.recipe)
        failing = failing_step(result) if not result.ok else None
        where = f" ({failing.name})" if failing is not None else ""
        summary = f"{head}: base 실행 {result.status}{where}"
        inputs = (latest.recipe.deps.inputs if isinstance(latest.recipe, EnvRecipe)
                  and latest.recipe.deps is not None else ())  # fmt: skip
        reasons = review_reasons(latest.stored, model=model, prompt_version=PROMPT_VERSION,
                                 found=found, install_inputs=inputs)  # fmt: skip
        # PR에 맞춘 처방이면 이미 머지됐다. 더하고 지운 파일을 보던 것은 더 필요 없다
        found = {p: sha for p, sha in found.items() if latest.stored.reads[p] != "*"}
        if verdict == "proven" and reasons:
            note = review_note(latest.plan_id, reasons, result)
            log.info("%s. 모델이 다시 본다: %s", summary, "; ".join(reasons))
            return _Start(
                Previous(latest.raw, note, may_choose_red=False, may_keep=True), None,
                Round(0, f"{summary}, 모델이 다시 봄", note), latest.plan_id,
                keepable=_Verified(latest.recipe, result, found),
            )  # fmt: skip
        if verdict == "proven":
            base_run = base_run_of(result, "")
            plan_id = store.save_env_plan(EnvPlanEntry(
                repo=repo_name, model=model, prompt_version=PROMPT_VERSION,
                recipe_json=json.dumps(recipe_json(latest.recipe), ensure_ascii=False),
                reads_json=json.dumps(found, sort_keys=True),
                base_run_json=base_run_to_json(base_run),
            ))  # fmt: skip
            log.info("%s. 모델을 부르지 않고 처방 #%s으로 저장", summary, plan_id)
            return EnvReady(plan_id, latest.recipe, base_run, found, cached=True,
                            rounds=(Round(0, summary),))  # fmt: skip
        feedback = run_feedback(result)
        choosable = _Verified(latest.recipe, result, found) if verdict == "choose" else None
    log.info("%s", summary)
    note = f"{head}. 바꿀 까닭이 없는 층은 글자 그대로 둔다.\n{feedback}"
    previous = Previous(latest.raw, note, may_choose_red=choosable is not None)
    return _Start(previous, choosable, Round(0, summary, note), latest.plan_id)


def saved_for_pr(
    worktree: Path, head_sha: str, *, store: Store, repo_name: str, model: str
) -> EnvReady | None:
    """PR에 맞춘 처방 중 그것이 기댄 파일이 이 커밋에 모두 그대로 있는 것. 같은 PR의 앞 커밋이나
    아래에 쌓인 PR에서 맞춘 것이다."""
    return _saved(worktree, head_sha, store=store, repo_name=repo_name, model=model, of_prs=True)


def _saved(
    worktree: Path, base_sha: str, *, store: Store, repo_name: str, model: str,
    of_prs: bool = False,
) -> EnvReady | None:  # fmt: skip
    """그 저장소의 처방 중 최신부터, 모델·프롬프트 판이 같고 기댄 경로가 모두 그대로인 것. of_prs면
    PR에 맞춘 것만 본다."""
    for entry in store.env_plans(repo_name):
        if of_prs and entry.pr_number is None:
            continue
        plan = stored_plan(
            model=entry.model, prompt_version=entry.prompt_version, recipe_json=entry.recipe_json,
            reads_json=entry.reads_json, base_run_json=entry.base_run_json,
        )  # fmt: skip
        if plan is None:
            log.warning("저장한 처방 #%s을 읽지 못해 건너뜀", entry.id)
            continue
        blobs = _blobs(worktree, base_sha, tuple(plan.reads))
        if not is_fresh(plan, model=model, prompt_version=PROMPT_VERSION, blobs=blobs):
            continue
        recipe = validate(plan.recipe)
        if isinstance(recipe, list):
            log.warning("저장한 처방 #%s이 지금의 처방 검사를 지나지 못함: %s", entry.id, recipe[0])
            continue
        return EnvReady(entry.id, recipe, plan.base_run, plan.reads, cached=True)
    return None


def _blobs(worktree: Path, base_sha: str, paths: Sequence[str]) -> dict[str, str]:
    """paths 중 base에 있는 것 → git 객체 해시(파일은 blob, 폴더는 tree)."""
    return {path: e.sha for path, e in repo.list_base_entries(worktree, base_sha, paths).items()}


def _root_listing(entries: Mapping[str, TreeEntry]) -> tuple[str, ...]:
    return tuple(sorted(p + "/" if e.mode == _TREE_MODE else p for p, e in entries.items()))


@dataclass(frozen=True)
class _Verified:
    """base에서 굽고 돌린 처방."""

    recipe: Recipe
    run: TestRun
    reads: Mapping[str, str]


class _Stop(Exception):
    """회차를 더 돌지 않고 끝낸다 (호출 상한, 모델 호출 실패)."""

    def __init__(self, unplanned: EnvUnplanned) -> None:
        super().__init__(unplanned.reason)
        self.unplanned = unplanned


class _Planner:
    """처방 정하기 한 번. 회차 사이에 넘기는 것(직전 답, 고를 수 있는 처방)을 들고 있다."""

    def __init__(
        self, side: Path, base_sha: str, ask: AskModel, root: tuple[str, ...], platform: Platform,
        *, store: Store, budget: CallBudget, model: str, run_recipe: BakeAndRun,
        start: _Start | None, max_rounds: int = MAX_ROUNDS, pr: PrTarget | None = None,
        current: EnvPlanEntry | None = None, events: int = 0,
        span: tuple[str, str] | None = None,
    ) -> None:  # fmt: skip
        # pr이면 처방을 PR의 커밋(side, base_sha)에서 확인한다. current는 그때 고치던 처방이고,
        # span은 PR의 (갈라진 커밋, head)다
        self.pr, self.current, self.events, self.span = pr, current, events, span
        self.side, self.base_sha, self.ask = side, base_sha, ask
        self.root, self.platform = root, platform
        self.store, self.budget, self.model = store, budget, model
        self.run_recipe, self.max_rounds = run_recipe, max_rounds
        self.scope = EnvScope(budget.repo)
        self.answers: dict[str, tuple[Answer, Mapping[str, object]]] = {}
        self.rounds: list[Round] = [start.round] if start is not None else []
        self.previous: Previous | None = start.previous if start is not None else None
        # 직전 회차가 "모델이 고름"이면 그 처방
        self.choosable: _Verified | None = start.choosable if start is not None else None
        # 다시 보라고 받은 저장한 처방. 회차가 지나도 keep으로 돌아갈 수 있다
        self.keepable: _Verified | None = start.keepable if start is not None else None
        self.ready: tuple[_Verified, str] | None = None  # 확인한 처방과 base가 빨갛다는 까닭

    def run(self) -> EnvPlan:
        policy = LoopPolicy(
            max_attempts=self.max_rounds,
            may_call=self.budget.may_call(self.scope),
            heavy_after=None,
        )
        try:
            final = build_loop("plan_env", self.write, self.verify, policy).invoke({"task": {}})
        except _Stop as stop:
            return replace(stop.unplanned, rounds=tuple(self.rounds))
        rounds = tuple(self.rounds)
        match final["outcome"]:
            case "accepted":
                assert self.ready is not None
                return self._save(*self.ready)
            case "dropped":
                return EnvUnplanned("nothing_to_run", final.get("detail", ""), rounds)
            case "budget":
                denied = self.budget.decide(self.scope, "light")
                why = denied.reason if isinstance(denied, Denied) else "호출 상한"
                return EnvUnplanned("cap", why, rounds)
            case _:
                last = rounds[-1].feedback if rounds else final.get("detail", "")
                return EnvUnplanned("unverified", last, rounds)

    def write(self, state: LoopState) -> WriteResult:
        number = state["attempt"]
        call = self.budget.begin(self.scope, stage="env", tier=state["tier"], model=self.model,
                                 attempt=number)  # fmt: skip
        if isinstance(call, Denied):
            raise _Stop(EnvUnplanned("cap", call.reason))
        result = self.ask(
            build_prompt(
                number,
                self.root,
                self.platform,
                self.previous,
                events=self.events,
                pr=self.pr.number if self.pr is not None else None,
            ),
            system_prompt=SYSTEM_PROMPT,
            schema=ANSWER_SCHEMA,
            model=self.model,
            max_budget_usd=CALL_BUDGET_USD,
            max_tool_uses=MAX_TOOL_USES,
            timeout=THINKING_TIMEOUT_S + self.platform.install_timeout_s,
        )
        log.info("환경 처방 %d회차 호출: 도구 %d회, 읽은 경로 %s, 입력 %s, 출력 %s토큰", number,
                 result.tool_uses, list(result.reads), result.input_tokens,
                 result.output_tokens)  # fmt: skip
        failure = None if result.ok else f"{result.error}: {result.detail}"
        answer, unreadable = None, ""
        if failure is None:
            try:
                answer = read_answer(result.data or {})
            except ValueError as e:
                unreadable = f"답의 형식이 틀림: {str(e).splitlines()[0]}"
        self.budget.finish(
            call, ok=answer is not None, error=failure or unreadable or None,
            model_id=result.model_id, input_tokens=result.input_tokens,
            output_tokens=result.output_tokens, permission_denials=result.permission_denials,
        )  # fmt: skip
        if failure is not None:
            raise _Stop(EnvUnplanned("model_failed", failure))
        if answer is None:
            self._note(number, unreadable, unreadable, answer=None, choosable=None)
            raise WriteFailed(unreadable)
        key = str(number)
        self.answers[key] = (answer, result.data or {})
        return WriteResult(artifact=key)

    def verify(self, state: LoopState) -> Verdict:
        number = state["attempt"]
        answer, raw = self.answers[state["artifact"]]
        match answer:
            case NothingToRun(reason=reason):
                self.rounds.append(Round(number, f"돌릴 것이 없다고 답함: {reason}", answer=raw))
                return Verdict("drop", detail=reason)
            case BaseIsRed(reason=reason):
                if self.choosable is None:
                    return self._retry(number, raw, "고를 수 없는 회차에 base_is_red를 고름",
                                       RED_NOT_ALLOWED, choosable=None)  # fmt: skip
                self.ready = (self.choosable, reason)
                self.rounds.append(Round(number, f"base가 빨갛다고 답함: {reason}", answer=raw))
                return Verdict("pass")
            case Keep(reason=reason):
                if self.keepable is None:
                    return self._retry(number, raw, "고를 수 없는 회차에 keep을 고름",
                                       KEEP_NOT_ALLOWED, choosable=None)  # fmt: skip
                self.ready = (self.keepable, "")
                said = f"저장한 처방을 그대로 두라고 답함: {reason}"
                self.rounds.append(Round(number, said, answer=raw))
                return Verdict("pass")
            case RecipeAnswer():
                return self._try_recipe(number, answer, raw)

    def _try_recipe(self, number: int, answer: RecipeAnswer, raw: Mapping[str, object]) -> Verdict:
        recipe = validate(answer.recipe)
        if isinstance(recipe, list):
            return self._retry(number, raw, f"처방 검사에서 고칠 곳 {len(recipe)}개",
                               problems_feedback(recipe), choosable=None)  # fmt: skip
        reads = plan_reads(answer, recipe)
        found = _blobs(self.side, self.base_sha, reads)
        problems = reads_problems(reads, found)
        if problems:
            return self._retry(number, raw, f"처방 검사에서 고칠 곳 {len(problems)}개",
                               problems_feedback(problems), choosable=None)  # fmt: skip
        run = self.run_recipe(recipe, self.side)
        if isinstance(run, BakeFailed):
            what = "시간 상한" if run.timed_out else f"종료 코드 {run.exit_code}"
            return self._retry(number, raw, f"층 {run.layer}을 굽지 못함: {run.step}, {what}",
                               bake_feedback(run), choosable=None)  # fmt: skip
        verified = _Verified(recipe, run, found)
        failing = failing_step(run) if not run.ok else None
        where = f" ({failing.name})" if failing is not None else ""
        at = f"PR #{self.pr.number}" if self.pr is not None else "base"
        summary = f"{at} 실행 {run.status}{where}"
        verdict = judge_run(run, recipe)
        if self.pr is not None and verdict == "choose":
            # PR의 코드 탓인지 빠진 설치 탓인지는 뒤의 빌드·테스트 단계가 가려 고친다 (4.13)
            verdict = "proven"
        match verdict:
            case "proven":
                self.ready = (verified, "")
                self.rounds.append(Round(number, summary, answer=raw))
                return Verdict("pass")
            case "choose":
                return self._retry(number, raw, summary, run_feedback(run), choosable=verified)
            case "repair":
                return self._retry(number, raw, summary, run_feedback(run), choosable=None)

    def _retry(
        self, number: int, raw: Mapping[str, object], summary: str, feedback: str, *,
        choosable: _Verified | None,
    ) -> Verdict:  # fmt: skip
        self._note(number, summary, feedback, answer=raw, choosable=choosable)
        return Verdict("retry", detail=summary, feedback=(feedback,))

    def _note(
        self, number: int, summary: str, feedback: str, *, answer: Mapping[str, object] | None,
        choosable: _Verified | None,
    ) -> None:  # fmt: skip
        log.info("환경 처방 %d회차: %s", number, summary)
        self.rounds.append(Round(number, summary, feedback, answer))
        self.previous = Previous(answer, feedback, may_choose_red=choosable is not None,
                                 may_keep=self.keepable is not None)  # fmt: skip
        self.choosable = choosable

    def _save(self, verified: _Verified, base_is_red: str) -> EnvReady:
        base_run = base_run_of(verified.run, base_is_red)
        reads = verified.reads
        if self.pr is not None:
            # base_run은 PR 전의 코드의 결과다. PR의 실행으로 바꾸지 않는다
            before = _read(self.current) if self.current is not None else None
            base_run = before.stored.base_run if before else BaseRun("no_tests", (), None)
            reads = self._reads_of_pr(reads)
        plan_id = self.store.save_env_plan(EnvPlanEntry(
            repo=self.budget.repo, model=self.model, prompt_version=PROMPT_VERSION,
            recipe_json=json.dumps(recipe_json(verified.recipe), ensure_ascii=False),
            reads_json=json.dumps(dict(reads), sort_keys=True),
            base_run_json=base_run_to_json(base_run),
            pr_number=self.pr.number if self.pr is not None else None,
        ))  # fmt: skip
        return EnvReady(plan_id, verified.recipe, base_run, reads, cached=False,
                        rounds=tuple(self.rounds))  # fmt: skip

    def _reads_of_pr(self, reads: Mapping[str, str]) -> Mapping[str, str]:
        """PR이 바꾼 파일이 하나라도 든 기댄 경로. 그래야 머지되기 전의 base에서 쓰이지 않는다.
        모델이 하나도 적지 않았으면 PR이 더하고 지운 파일이 그대로 더하고 지워져 있는지를 더한다.
        더하거나 지운 것이 없으면 고친 파일의 해시를 더한다."""
        assert self.span is not None
        changed = repo.name_status(self.side, *self.span)
        before = _blobs(self.side, self.span[0], tuple(reads))
        if any(before.get(path) != sha for path, sha in reads.items()):
            return reads
        moved = {p: "*" if kind == "A" else "" for kind, p in changed if kind in "AD"}
        now = _blobs(self.side, self.base_sha, [p for _, p in changed])
        return {**reads, **(moved or now)}
