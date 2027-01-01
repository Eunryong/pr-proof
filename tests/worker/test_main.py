"""app/worker/main.py·update.py: update 작업이 체크아웃부터 코멘트까지 가는 흐름. Docker·GitHub
없이."""

from pathlib import Path

import pytest
from rq.timeouts import JobTimeoutException
from sqlmodel import Session, select

from app.shared import config, state_keys_pure
from app.shared.comment_pure import result_marker
from app.shared.db_pure import Run
from app.shared.job_pure import PRJob
from app.shared.ops_alert_pure import TEXT
from app.worker import flow_nodes, main, preflight, retry, update
from app.worker.git.github import GitHub, GitHubError
from app.worker.git.lanes import Divided
from app.worker.lang.python import DependencyInstallError
from app.worker.report import report
from app.worker.rules import doc_rules
from app.worker.rules.doc_rules_pure import NoRuleDocs
from app.worker.sandbox.docker_cli import SandboxError

from ..redis_stand_ins import UNREACHABLE_REDIS_URL
from .helpers import BASE, HEAD, PASSED, bodies, use_runner


def _payload(kind: str = "update", **extra) -> str:
    fields = {"repo": "o/r", "pr_number": 1, "kind": kind, "source": "webhook"} | extra
    if kind != "command":
        fields.setdefault("head_sha", HEAD)
        fields.setdefault("base_sha", "b" * 40)
    return PRJob(**fields).model_dump_json()


def test_passed_run_posts_progress_then_result(env) -> None:
    use_runner(env, lambda *a, **k: PASSED)
    assert main.handle(_payload(), env["deps"]) == "passed"
    posted = bodies(env["gh"])
    assert "지금 진행하고 있습니다: 체크아웃\n" in posted[0]
    assert "지금 진행하고 있습니다: 규칙 읽기\n" in posted[1]
    assert "지금 진행하고 있습니다: 환경 준비\n" in posted[2]
    assert "지금 진행하고 있습니다: 빌드\n" in posted[3]
    assert "지금 진행하고 있습니다: 테스트 실행\n" in posted[4]
    assert "✅ 테스트 9개가 통과했습니다." in posted[-1]
    # 규칙 문서도 ruff 설정도 없는 base다. 파이프라인이 정한 규칙으로 검사하지 않는다 (2.2)
    assert "규칙 문서가 없어서 규칙은 검사하지 않았습니다." in posted[-1]
    # 첫 코멘트 뒤에는 같은 코멘트를 고친다
    assert env["gh"].kinds() == ["find", "create", *["patch"] * 5]
    assert env["deps"].store.last_comment_id("o/r", 1) == 555


def test_job_key_is_released_after_success(env) -> None:
    use_runner(env, lambda *a, **k: PASSED)
    job = PRJob.model_validate_json(_payload())
    env["redis"].set(state_keys_pure.job(job.dedup_key), "1")
    main.handle(_payload(), env["deps"])
    assert env["redis"].get(state_keys_pure.job(job.dedup_key)) is None


def _states(env) -> list[str]:
    with Session(env["deps"].store.engine) as session:
        return [r.state for r in session.exec(select(Run)).all()]


def test_stale_job_does_nothing(env) -> None:
    env["gh"].head = "c" * 40
    assert main.handle(_payload(), env["deps"]) == "stale"
    assert env["gh"].kinds() == []  # 코멘트를 건드리지 않는다
    assert _states(env) == []


def test_closed_pr_is_not_checked(env) -> None:
    """닫히기 전에 등록된 작업이 닫힌 뒤에 실행된다 (워커가 죽어 RQ가 나중에 다시 실행한 경우)."""
    env["gh"].state = "closed"
    use_runner(env, lambda *a, **k: pytest.fail("닫힌 PR을 검사하면 안 된다"))
    assert main.handle(_payload(), env["deps"]) == "closed"
    assert env["gh"].kinds() == []  # 코멘트도 제안 PR도 건드리지 않는다
    assert _states(env) == []
    # 닫힘 표시를 head로 덮지 않는다. 덮으면 돌고 있던 작업이 멈추지 않는다
    assert env["redis"].get(state_keys_pure.latest_head("o/r", 1)).decode() == update.CLOSED_HEAD


def test_late_webhook_for_old_commit_restores_latest_head(env) -> None:
    """새 커밋 c의 웹훅 뒤에 옛 커밋 a의 웹훅이 늦게 와서 Redis가 a로 덮였다."""
    env["gh"].head = "c" * 40
    env["redis"].set(state_keys_pure.latest_head("o/r", 1), HEAD)
    use_runner(env, lambda *a, **k: pytest.fail("옛 커밋을 검사하면 안 된다"))
    assert main.handle(_payload(), env["deps"]) == "stale"
    assert env["redis"].get(state_keys_pure.latest_head("o/r", 1)).decode() == "c" * 40


def test_current_commit_runs_even_if_redis_was_overwritten(env) -> None:
    """반대 순서: 새 커밋의 작업이 먼저 꺼내졌는데 Redis에는 늦게 온 옛 커밋이 적혀 있다."""
    env["redis"].set(state_keys_pure.latest_head("o/r", 1), "0" * 40)
    use_runner(env, lambda *a, **k: PASSED)
    assert main.handle(_payload(), env["deps"]) == "passed"
    assert env["redis"].get(state_keys_pure.latest_head("o/r", 1)).decode() == HEAD


@pytest.mark.parametrize("final", [False, True])
def test_head_lookup_failure_is_environment_error(env, final: bool) -> None:
    env["gh"].head_error = "gh: 401"
    env["monkeypatch"].setattr(retry, "attempt", lambda: (4 if final else 1, final))
    job = PRJob.model_validate_json(_payload())
    env["redis"].set(state_keys_pure.job(job.dedup_key), "1")
    with pytest.raises(GitHubError):
        main.handle(_payload(), env["deps"], checks=_checks())  # 시작 전 확인은 모두 통과로 둔다
    assert _states(env) == []
    assert (env["redis"].get(state_keys_pure.job(job.dedup_key)) is None) == final


@pytest.mark.parametrize(
    "error", [RuntimeError("버그"), JobTimeoutException("30분 초과")], ids=["bug", "job-timeout"]
)
def test_unexpected_error_is_recorded_and_retried(env, error: Exception) -> None:
    use_runner(env, lambda *a, **k: (_ for _ in ()).throw(error))
    env["monkeypatch"].setattr(retry, "attempt", lambda: (1, False))
    job = PRJob.model_validate_json(_payload())
    env["redis"].set(state_keys_pure.job(job.dedup_key), "1")
    with pytest.raises(type(error)):
        main.handle(_payload(), env["deps"])
    assert _states(env) == ["error"]  # running으로 남으면 동기화가 죽은 워커로 보고 계속 넣는다
    body = bodies(env["gh"])[-1]
    assert "pr-proof에 오류가 났습니다. 잠시 뒤 다시 시도하겠습니다." in body and "실패" not in body
    assert env["redis"].get(state_keys_pure.job(job.dedup_key)) is not None  # 재시도 동안 키 유지


def test_last_unexpected_error_releases_key(env) -> None:
    use_runner(env, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("버그")))
    env["monkeypatch"].setattr(retry, "attempt", lambda: (4, True))
    job = PRJob.model_validate_json(_payload())
    env["redis"].set(state_keys_pure.job(job.dedup_key), "1")
    with pytest.raises(RuntimeError):
        main.handle(_payload(), env["deps"])
    assert "pr-proof에 오류가 나서 검사하지 못했습니다." in bodies(env["gh"])[-1]
    assert env["redis"].get(state_keys_pure.job(job.dedup_key)) is None


def test_commit_that_goes_stale_during_tests_leaves_no_result(env) -> None:
    def run_then_new_commit(*args, **kwargs):
        env["redis"].set(state_keys_pure.latest_head("o/r", 1), "c" * 40)
        return PASSED

    use_runner(env, run_then_new_commit)
    assert main.handle(_payload(), env["deps"]) == "stale"
    assert not any("통과" in b for b in bodies(env["gh"]))  # 새 커밋의 작업이 코멘트를 고친다


def test_pr_closed_during_the_check_stops_it_without_running_tests(redis_env) -> None:
    """검사가 도는 중에 PR이 닫혔다. api가 닫힘 소식을 받는 즉시 닫힘 표시를 적고(`queue.enqueue`),
    돌던 검사는 다음 확인에서 멈춘다. 테스트까지 가지 않고 결과도 남기지 않는다. 큐 등록은 실제
    Redis로 한다."""
    env = redis_env
    from app.api import queue

    def closed_while_reading_rules(*a, **k):
        closing = PRJob(repo="o/r", pr_number=1, kind="close", source="webhook")
        assert queue.enqueue(env["redis"], closing) == "queued"
        return NoRuleDocs()

    env["monkeypatch"].setattr(doc_rules, "read", closed_while_reading_rules)
    use_runner(env, lambda *a, **k: pytest.fail("닫힌 PR의 테스트를 돌리면 안 된다"))
    assert main.handle(_payload(), env["deps"]) == "stale"
    assert _states(env) == ["cancelled"]
    assert not any("통과" in b for b in bodies(env["gh"]))


def _close(env) -> str:
    """PR을 닫고 닫힘 작업을 돌린다. 결과 코멘트는 마지막으로 쓴 그대로 GitHub에 있다."""
    gh, body = env["gh"], bodies(env["gh"])[-1]
    gh.state = "closed"
    gh.comments = f"555\tme\t{body.splitlines()[0]}\n"
    gh.issue_comments[555] = {"login": "me", "association": "OWNER", "body": body}
    return main.handle(_payload("close"), env["deps"])


def test_pr_closed_between_two_jobs_of_a_check_says_so(env) -> None:
    """검사의 앞 묶음이 끝나고 다음 묶음을 기다리는 사이에 PR이 닫혔다. 다음 묶음은 닫힌 것만 보고
    끝나므로 닫힘 작업이 코멘트와 기록을 정리한다."""
    pushed: list[PRJob] = []
    env["deps"].push_next = lambda job, **_: pushed.append(job)
    env["monkeypatch"].setattr(update, "_lanes", lambda *a: Divided())
    use_runner(env, lambda *a, **k: pytest.fail("닫힌 PR의 테스트를 돌리면 안 된다"))
    assert main.handle(_payload(), env["deps"]) == update.NEXT
    assert pushed and _states(env) == ["running"]
    env["gh"].state = "closed"
    assert main.handle(_payload(), env["deps"]) == "closed"
    assert _close(env) == "closed:0"
    body = bodies(env["gh"])[-1]
    assert "PR이 닫혀서 검사를 멈췄습니다." in body and "지금 진행하고" not in body
    assert f"head={HEAD}" in body.splitlines()[0]
    assert _states(env) == ["cancelled"]


def test_closing_a_checked_pr_leaves_its_result(env) -> None:
    use_runner(env, lambda *a, **k: PASSED)
    main.handle(_payload(), env["deps"])
    before = bodies(env["gh"])
    assert _close(env) == "closed:0"
    assert bodies(env["gh"]) == before
    assert _states(env) == ["done"]


def _status(env) -> tuple[str, str]:
    """HEAD의 머지 화면에 보이는 상태."""
    shown = env["gh"]._statuses_of(HEAD).splitlines()[0].split("\t")
    return shown[0], shown[2]


def test_closing_during_a_recheck_brings_the_result_back_to_the_status(env) -> None:
    """결과가 있는 커밋을 다시 검사하는 동안에는 코멘트를 두고 상태만 바꾼다. 그때 머지되면 상태가
    진행 중에 멈추지 않고 앞의 결과로 돌아간다. 상태를 단 워커와 닫는 워커는 다르다."""
    use_runner(env, lambda *a, **k: PASSED)
    main.handle(_payload(), env["deps"])
    before, done = bodies(env["gh"]), _status(env)
    assert done[0] == "success"
    GitHub(env["gh"]).set_status("o/r", 1, HEAD, report.CHECKING)
    assert _status(env)[0] == "pending"
    assert _close(env) == "closed:0"
    assert _status(env) == done and bodies(env["gh"]) == before


def test_closing_before_any_result_ends_the_waiting_status(env) -> None:
    gh = env["gh"]
    gh.state = "closed"
    GitHub(gh).set_status("o/r", 1, HEAD, report.QUEUED)
    assert main.handle(_payload("close"), env["deps"]) == "closed:0"
    assert _status(env) == ("error", "PR이 닫혀서 검사를 멈췄습니다")


def test_closing_leaves_another_servers_comment(env) -> None:
    gh, marker = env["gh"], result_marker("ffffffff", "0.1.3", HEAD)
    gh.state, gh.comments = "closed", f"555\tme\t{marker}\n"
    assert main.handle(_payload("close"), env["deps"]) == "closed:0"
    assert gh.kinds() == ["find"]


def test_close_job_for_a_pr_that_is_open_puts_the_head_back(env) -> None:
    """닫힘 소식이 다시 열림보다 늦게 왔다. api가 적은 닫힘 표시를 GitHub의 지금 head로 되돌려,
    다음 검사가 멈추지 않게 한다."""
    env["redis"].set(state_keys_pure.latest_head("o/r", 1), state_keys_pure.CLOSED_HEAD)
    payload = PRJob(repo="o/r", pr_number=1, kind="close", source="webhook").model_dump_json()
    assert main.handle(payload, env["deps"]) == "still_open"
    assert env["redis"].get(state_keys_pure.latest_head("o/r", 1)).decode() == env["gh"].head


def test_environment_error_shows_wait_and_raises_for_retry(env) -> None:
    def broken(*args, **kwargs):
        raise SandboxError("docker 중단")

    use_runner(env, broken)
    env["monkeypatch"].setattr(retry, "attempt", lambda: (1, False))
    job = PRJob.model_validate_json(_payload())
    env["redis"].set(state_keys_pure.job(job.dedup_key), "1")
    with pytest.raises(SandboxError):
        main.handle(_payload(), env["deps"])
    body = bodies(env["gh"])[-1]
    assert (
        "검사 환경에 문제가 생겼습니다. 잠시 뒤 다시 시도하겠습니다." in body and "실패" not in body
    )
    assert env["redis"].get(state_keys_pure.job(job.dedup_key)) is not None  # 재시도 동안 키 유지


def test_last_environment_retry_says_not_checked_and_releases_key(env) -> None:
    use_runner(env, lambda *a, **k: (_ for _ in ()).throw(SandboxError("x")))
    env["monkeypatch"].setattr(retry, "attempt", lambda: (4, True))
    job = PRJob.model_validate_json(_payload())
    env["redis"].set(state_keys_pure.job(job.dedup_key), "1")
    with pytest.raises(SandboxError):
        main.handle(_payload(), env["deps"], checks=_checks())  # 시작 전 확인은 모두 통과로 둔다
    assert "검사 환경에 문제가 생겨 검사하지 못했습니다." in bodies(env["gh"])[-1]
    # 동기화가 30분 뒤 같은 커밋을 다시 넣을 수 있어야 한다
    assert env["redis"].get(state_keys_pure.job(job.dedup_key)) is None


def _fails_until_replanned(env, kind: str) -> list[object]:
    """환경을 다시 만들기 전에는 의존성 설치가 실패한다. 다시 만들 때 받은 까닭을 모은다."""
    replanned: list[object] = []
    planned = flow_nodes.plan_environment

    def plan(*args, pr=None, **kwargs):
        if pr is not None:
            replanned.append(pr.note)
        return planned(*args, **kwargs)

    def install(*args, **kwargs):
        if not replanned:
            raise DependencyInstallError(kind, "key", "No matching distribution found for x")
        return PASSED

    use_runner(env, install)
    env["monkeypatch"].setattr(flow_nodes, "plan_environment", plan)
    env["monkeypatch"].setattr(flow_nodes.missing, "not_installed", lambda *a, **k: "x가 없음")
    return replanned


def test_resolution_failure_rebuilds_the_environment(env) -> None:
    replanned = _fails_until_replanned(env, "resolution")
    assert main.handle(_payload(), env["deps"]) == "passed"
    (note,) = replanned
    assert "x가 없음" in note and "No matching distribution found for x" in note
    assert "실행하지 못했습니다" not in bodies(env["gh"])[-1]


def test_tests_get_repo_memory_limit(env) -> None:
    seen = {}

    def runner(*args, **kwargs):
        seen.update(kwargs)
        return PASSED

    use_runner(env, runner)
    main.handle(_payload(), env["deps"])
    assert seen["memory_gb"] == BASE.memory_gb


def test_commit_that_goes_stale_during_rule_reading_stops(env) -> None:
    def newer_commit_arrives(*a, **k):
        env["redis"].set(state_keys_pure.latest_head("o/r", 1), "c" * 40)
        return NoRuleDocs()

    env["monkeypatch"].setattr(doc_rules, "read", newer_commit_arrives)
    use_runner(env, lambda *a, **k: pytest.fail("테스트까지 가면 안 된다"))
    assert main.handle(_payload(), env["deps"]) == "stale"


@pytest.mark.parametrize(("attempt", "replans"), [(1, False), (2, True)])
def test_unknown_install_failure_uses_retry_count(env, attempt: int, replans: bool) -> None:
    replanned = _fails_until_replanned(env, "unknown")
    env["monkeypatch"].setattr(retry, "attempt", lambda: (attempt, False))
    if replans:
        assert main.handle(_payload(), env["deps"]) == "passed"
    else:
        with pytest.raises(DependencyInstallError):
            main.handle(_payload(), env["deps"])
        assert (
            "검사 환경에 문제가 생겼습니다. 잠시 뒤 다시 시도하겠습니다." in bodies(env["gh"])[-1]
        )
    assert bool(replanned) is replans


def _checks(*failing: str):
    """시작 전 확인의 결과. failing에 든 종류만 실패한다."""
    names = {"gh_login": "GitHub 로그인", "claude_login": "Claude 로그인", "docker": "Docker"}

    def run(redis, **_: object) -> list[preflight.Check]:
        return [preflight.Check(n, k not in failing, "", k) for k, n in names.items()]

    return run


def _never(redis) -> list[preflight.Check]:
    raise AssertionError("알리지 않을 실패에서 시작 전 확인을 다시 돌림")


def test_only_used_up_environment_failures_notify_what_to_do(env, notifications) -> None:
    """6-4: 재시도를 모두 쓴 환경 오류만 시작 전 확인으로 다시 가려, 실패한 확인의 정한 한 줄을
    띄운다. 재시도가 남은 실패, 확인이 모두 통과하는 환경 오류(가리지 못함), 파이프라인 오류는
    알리지 않는다. 같은 종류는 다른 PR에서 다시 나도 30분에 한 번이다. 예외 메시지는 들어가지
    않는다."""
    env["gh"].head_error = "gh: 401 token=ghp_should_not_leave"

    def fail(final: bool, checks, pr: int = 1) -> None:
        env["monkeypatch"].setattr(retry, "attempt", lambda: (4 if final else 1, final))
        with pytest.raises(GitHubError):
            main.handle(_payload(pr_number=pr), env["deps"], checks=checks)

    fail(False, _never)
    fail(True, _checks())
    assert notifications == []
    fail(True, _checks("docker"))
    fail(True, _checks("docker"), pr=2)
    assert notifications == [TEXT["docker"]]
    env["gh"].head_error = None
    use_runner(env, lambda *a, **k: (_ for _ in ()).throw(RuntimeError("버그 ghp_x")))
    env["monkeypatch"].setattr(retry, "attempt", lambda: (4, True))
    with pytest.raises(RuntimeError):
        main.handle(_payload(), env["deps"], checks=_never)
    assert notifications == [TEXT["docker"]]
    assert not any("ghp_" in text or "401" in text for text in notifications)


def test_repeated_start_up_failures_notify_once_per_window(
    tmp_path: Path, monkeypatch, notifications
) -> None:
    """launchd가 시작 전 확인에서 멈춘 워커를 1분마다 다시 띄워도 같은 오류는 30분에 한 번만 뜬다.
    표시는 data_dir의 파일이라 프로세스를 넘어 남는다. 종류가 다르면 따로 뜬다."""
    # 시작 전 확인을 바꿔 끼워 Redis에 명령을 보내기 전에 멈춘다. 운영 Redis를 가리키지 않게 한다
    settings = config.PipelineConfig(
        repos=["o/r"], data_dir=tmp_path, redis_url=UNREACHABLE_REDIS_URL
    )
    monkeypatch.setattr(main.config, "load_config", lambda: settings)
    monkeypatch.setattr(main.preflight, "run_checks", _checks("claude_login", "docker"))
    assert [main.main() for _ in range(5)] == [1] * 5
    assert notifications == [TEXT["claude_login"], TEXT["docker"]]
