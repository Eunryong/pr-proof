from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

import pytest
from rq import Queue

from app.api import sync
from app.api.github import FeedbackItem, GitHubReadError, OpenPR, PRComment
from app.api.history import History
from app.shared import config, state_keys_pure
from app.shared.feedback_pure import FEEDBACK_MARKER
from app.shared.job_pure import PRJob
from app.shared.ops_alert_pure import TEXT
from app.worker.store.state import Store

HEAD: Final = "h" * 40


@pytest.fixture
def env(tmp_path: Path, real_redis):
    """동기화의 큐 등록과 작업 키는 실제 Redis로 본다 (tests/conftest.py)."""
    redis = real_redis
    settings = config.PipelineConfig(repos=["o/r"], data_dir=tmp_path)
    return {
        "redis": redis,
        "settings": settings,
        "store": Store(settings.db_path, redis),
        "history": History(settings.db_path),
    }


def _pr(number: int = 1, head: str = HEAD, ref: str = "feature") -> OpenPR:
    return OpenPR(number=number, head_sha=head, base_sha="b" * 40, head_ref=ref, draft=False)


def _job(head: str = HEAD) -> PRJob:
    return PRJob(
        repo="o/r", pr_number=1, kind="update", head_sha=head, base_sha="b" * 40, source="sync"
    )


HEAD_TIME: Final = "2026-11-17T10:00:00Z"


def _comment(cid: int, body: str, assoc: str = "MEMBER", at: str = "2026-11-17T10:05:00Z"):
    return PRComment(id=cid, author_association=assoc, created_at=at, body=body)


def _sync(env, prs, now=None, comments=(), feedback=(), tip=lambda repo, branch: ""):
    return sync.run_once(
        env["settings"], env["redis"], env["history"], list_prs=lambda repo: prs,
        head_time=lambda repo, sha: HEAD_TIME,
        list_comments=lambda repo, n, since: [c for c in comments if c.created_at >= since],
        list_feedback=lambda repo, n: list(feedback),
        branch_tip=tip,
        now=now,
    )  # fmt: skip


def _queued(env) -> list[PRJob]:
    return [
        PRJob.model_validate_json(j.args[0])
        for j in Queue(state_keys_pure.QUEUE_NAME, connection=env["redis"]).jobs
    ]


def test_unseen_head_is_queued_as_sync_job(env) -> None:
    result = _sync(env, [_pr()])
    assert result.enqueued == [("o/r", 1, "no_record")]
    (job,) = _queued(env)
    assert (job.source, job.head_sha, job.delivery_id) == ("sync", HEAD, None)
    assert env["redis"].get(state_keys_pure.latest_head("o/r", 1)) == HEAD.encode()


def test_open_prs_are_queued_oldest_first_whatever_order_github_lists_them(env) -> None:
    result = _sync(env, [_pr(25, head="c" * 40), _pr(7, head="d" * 40), _pr(15)])
    assert [number for _, number, _ in result.enqueued] == [7, 15, 25]
    assert [job.pr_number for job in _queued(env)] == [7, 15, 25]


def test_author_values_are_carried_for_the_record(env) -> None:
    """동기화도 판단하지 않고 실어 넘기기만 한다 (8.6). `gh pr list`에는 PR 작성자의
    author_association이 없어 로그인 이름만 싣는다."""
    pr = OpenPR(number=1, head_sha=HEAD, base_sha="b" * 40, head_ref="f", draft=False,
                author_login="outsider")  # fmt: skip
    comment = PRComment(id=7, author_association="MEMBER", created_at="2026-11-17T10:05:00Z",
                        body="/fix", login="maintainer")  # fmt: skip
    _sync(env, [pr], comments=[comment])
    command, update = sorted(_queued(env), key=lambda j: j.kind)
    assert (update.author_association, update.author_login) == (None, "outsider")
    assert (command.author_login, command.commenter_association, command.commenter_login) == (
        "outsider", "MEMBER", "maintainer",
    )  # fmt: skip


def test_blocked_head_is_not_queued_again(env) -> None:
    """승인을 기다리는 외부 작성자의 PR은 주기마다 다시 넣지 않는다 (8.6)."""
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "blocked")
    assert _sync(env, [_pr()]).enqueued == []


def test_head_another_server_did_is_not_queued_again(env) -> None:
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "elsewhere")
    assert _sync(env, [_pr()]).enqueued == []
    assert _sync(env, [_pr()], now=datetime.now(UTC) + timedelta(days=1)).enqueued == []


def test_deferred_head_is_queued_once_more_after_the_wait(env) -> None:
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "deferred")
    assert _sync(env, [_pr()], now=datetime.now(UTC) + timedelta(minutes=29)).enqueued == []
    later = datetime.now(UTC) + timedelta(minutes=31)
    assert _sync(env, [_pr()], now=later).enqueued == [("o/r", 1, "deferred")]


def test_done_head_is_not_queued_again(env) -> None:
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "done", test_status="passed")
    assert _sync(env, [_pr()]).enqueued == []


def test_env_error_waits_for_backoff(env) -> None:
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "env_error")
    assert _sync(env, [_pr()]).enqueued == []  # 방금 끝남
    later = datetime.now(UTC) + timedelta(minutes=31)
    assert _sync(env, [_pr()], now=later).enqueued == [("o/r", 1, "env_error_backoff")]


def test_dead_worker_job_key_is_cleared_and_requeued(env, notifications) -> None:
    env["store"].start_run(_job())  # running으로 남음
    env["redis"].set(state_keys_pure.job(_job().dedup_key), "1")  # 죽은 워커가 남긴 키
    later = datetime.now(UTC) + timedelta(minutes=21)
    assert _sync(env, [_pr()], now=later).enqueued == [("o/r", 1, "dead_worker")]
    assert notifications == []  # 다시 넣기는 사람이 할 일이 아니라 알리지 않는다


def test_already_queued_job_is_not_duplicated(env) -> None:
    _sync(env, [_pr()])
    assert _sync(env, [_pr()]).enqueued == []  # 아직 처리 전이라 기록 없음, 하지만 키가 있다
    assert len(_queued(env)) == 1


def test_pipeline_branches_are_skipped(env) -> None:
    assert _sync(env, [_pr(ref="pipeline/pr-1-fix-lint")]).enqueued == []


@pytest.mark.parametrize(("auth", "environment"), [(False, {"gh_login"}), (True, set())])
def test_github_failure_skips_repo_without_raising(env, auth: bool, environment) -> None:
    """조회가 실패하면 `gh auth status`로 가린다. 로그인 확인도 실패해야 사람이 할 일(gh_login)로
    본다. 로그인이 통과하면(저장소 하나의 조회 실패, GitHub 장애) 환경 오류로 보지 않는다."""

    def broken(repo: str):
        raise GitHubReadError("gh 로그인 만료")

    result = sync.run_once(
        env["settings"], env["redis"], env["history"], list_prs=broken, auth_ok=lambda: auth
    )
    assert result.failed_repos == ["o/r"] and result.enqueued == []
    assert result.environment == environment


def test_token_mode_failure_is_gh_token(env, tmp_path, monkeypatch) -> None:
    """토큰 방식(설정 폴더에 github_token)이면 알림은 토큰을 바꾸라는 글(gh_token)이다."""
    from app.shared import config, github_auth

    token = tmp_path / github_auth.TOKEN_FILE
    token.write_text("github_pat_FAKE")
    token.chmod(0o600)
    monkeypatch.setenv(config.CONFIG_DIR_ENV, str(tmp_path))

    def broken(repo: str):
        raise GitHubReadError("Bad credentials")

    result = sync.run_once(
        env["settings"], env["redis"], env["history"], list_prs=broken, auth_ok=lambda: False
    )
    assert result.environment == {"gh_token"}


def test_successful_listing_does_not_check_gh_login(env) -> None:
    def never() -> bool:
        raise AssertionError("조회가 됐는데 로그인을 확인함")

    result = sync.run_once(
        env["settings"], env["redis"], env["history"], list_prs=lambda r: [],
        auth_ok=never,
    )  # fmt: skip
    assert result.environment == frozenset()


def test_only_errors_seen_in_two_cycles_in_a_row_notify(tmp_path: Path, notifications) -> None:
    """동기화의 다시 하기는 다음 주기다. 한 주기만 실패한 것은 알리지 않고, 연속 두 주기면 띄운다.
    같은 종류는 30분에 한 번이라 셋째 주기는 띄우지 않는다."""
    gh = frozenset({"gh_login"})
    sync.alert_lasting(frozenset(), gh, tmp_path)
    assert notifications == []
    sync.alert_lasting(gh, frozenset({"redis"}), tmp_path)
    assert notifications == []
    sync.alert_lasting(gh, gh, tmp_path)
    sync.alert_lasting(gh, gh, tmp_path)
    assert notifications == [TEXT["gh_login"]]


# --- 놓친 명령 ---------------------------------------------------------------------


def _commands(env) -> list[PRJob]:
    return [j for j in _queued(env) if j.kind == "command"]


def test_missed_command_is_queued(env) -> None:
    result = _sync(env, [_pr()], comments=[_comment(5, "/recheck\n설명")])
    (job,) = _commands(env)
    assert (job.command, job.comment_id, job.source) == ("/recheck", 5, "sync")
    assert ("o/r", 1, "missed_command") in result.enqueued


@pytest.mark.parametrize(
    "comment",
    [
        _comment(6, "/fix lint", assoc="CONTRIBUTOR"),
        _comment(7, "/fix lint", assoc="NONE"),
        _comment(12, "/fix model", assoc="CONTRIBUTOR"),
        _comment(8, "<!-- pr-proof -->\n/recheck"),
        _comment(9, "<!-- pr-proof:reply -->\n> /fix model"),
        _comment(10, "LGTM"),
        _comment(11, "/fix lint", at="2026-11-17T09:59:59Z"),  # 지금 head보다 먼저 단 명령
    ],
    ids=[
        "contributor",
        "none",
        "fix-model-contributor",
        "own-result",
        "own-reply",
        "not-command",
        "before-head",
    ],
)
def test_missed_command_filters_like_webhook(env, comment) -> None:
    _sync(env, [_pr()], comments=[comment])
    assert _commands(env) == []


def test_handled_command_is_not_queued_again(env) -> None:
    command = PRJob(
        repo="o/r", pr_number=1, kind="command", command="/recheck", comment_id=5, source="webhook"
    )
    env["store"].record_command(command, "recheck:passed")
    _sync(env, [_pr()], comments=[_comment(5, "/recheck")])
    assert _commands(env) == []


def test_comment_lookup_failure_still_syncs_heads(env) -> None:
    def broken(repo, n, since):
        raise GitHubReadError("502")

    sync.run_once(
        env["settings"], env["redis"], env["history"], list_prs=lambda repo: [_pr()],
        head_time=lambda repo, sha: HEAD_TIME, list_comments=broken,
        list_feedback=lambda repo, n: [],
    )  # fmt: skip
    assert [j.kind for j in _queued(env)] == ["update"]


def test_webhook_and_sync_share_the_filter() -> None:
    """권한 확인이 한쪽에만 있으면 그쪽이 구멍이 된다. 같은 함수를 쓰는지 본다."""
    from app.api import webhook
    from app.shared import comment_pure

    assert webhook.command_in_comment is comment_pure.command_in_comment
    assert sync.command_in_comment is comment_pure.command_in_comment


def test_closed_pr_with_open_proposal_gets_close_job(env) -> None:
    """close 웹훅을 놓쳐도 열린 제안이 남은 닫힌 PR은 close 작업으로 정리한다."""
    env["store"].record_proposal("o/r", 7, "lint", HEAD, "pipeline/pr-7-fix-lint", 900)
    env["store"].record_proposal("o/r", 1, "lint", HEAD, "pipeline/pr-1-fix-lint", 901)
    result = _sync(env, [_pr(1)])  # 7번은 이제 열린 PR 목록에 없다
    closes = [j for j in _queued(env) if j.kind == "close"]
    assert [(j.pr_number, j.source) for j in closes] == [(7, "sync")]
    assert ("o/r", 7, "closed_pr") in result.enqueued


def test_result_of_older_pipeline_code_is_queued_once_without_recheck(env) -> None:
    """배포 뒤 열린 PR의 결과가 옛 코드의 것이면 동기화가 `/recheck` 없이 다시 넣는다. 지금 코드로
    끝난 기록이 생기면 다시 넣지 않는다."""
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "done", test_status="passed")

    def sync_as(commit: str):
        return sync.run_once(
            env["settings"], env["redis"], env["history"], list_prs=lambda repo: [_pr()],
            head_time=lambda repo, sha: HEAD_TIME, list_comments=lambda repo, n, since: [],
            list_feedback=lambda repo, n: [], pipeline_commit=commit,
        )  # fmt: skip

    assert sync_as("f" * 40).enqueued == [("o/r", 1, "new_pipeline")]
    assert [(j.kind, j.source, j.head_sha) for j in _queued(env)] == [("update", "sync", HEAD)]
    assert sync_as("").enqueued == []  # 커밋을 모르면 이 규칙을 쓰지 않는다


# --- PR 코멘트 (feedback) · 수정안 머지 (resolve) ----------------------------------------


def _item(
    item_id: int,
    body: str = "고쳐 주세요",
    login: str = "kim",
    assoc: str = "MEMBER",
    kind: str = "review_comment",
) -> FeedbackItem:
    return FeedbackItem(kind=kind, id=item_id, login=login, author_association=assoc, body=body)  # type: ignore[arg-type]  # fmt: skip


def _jobs(env, kind: str) -> list[PRJob]:
    return [j for j in _queued(env) if j.kind == kind]


def _handle(env, kind: str, item_id: int, **extra) -> None:
    env["store"].record_feedback(
        repo="o/r", pr_number=1, kind=kind, item_id=item_id, thread_id=None, login="kim",
        head_sha=HEAD, verdict=extra.pop("verdict", "no_action"), **extra,
    )  # fmt: skip


def test_unhandled_feedback_is_queued_once_per_pr_without_recheck(env) -> None:
    """웹훅이 오지 않았거나 이 기능이 생기기 전에 달린 코멘트도 동기화가 본다."""
    items = [_item(1), _item(2, login="Copilot", assoc="NONE"), _item(3, kind="issue_comment")]
    result = _sync(env, [_pr()], feedback=items)
    (job,) = _jobs(env, "feedback")
    assert (job.pr_number, job.source, job.head_sha, job.base_sha) == (1, "sync", HEAD, "b" * 40)
    assert ("o/r", 1, "unhandled_feedback") in result.enqueued
    assert [e for e in result.enqueued if e[2] == "unhandled_feedback"] == [
        ("o/r", 1, "unhandled_feedback")
    ]


def test_pr_with_only_handled_feedback_is_not_queued_again(env) -> None:
    _handle(env, "review_comment", 1)
    _handle(env, "issue_comment", 3)
    result = _sync(env, [_pr()], feedback=[_item(1), _item(3, kind="issue_comment")])
    assert _jobs(env, "feedback") == []
    assert all(reason != "unhandled_feedback" for _, _, reason in result.enqueued)


def test_one_unhandled_among_handled_is_enough(env) -> None:
    _handle(env, "review_comment", 1)
    _sync(env, [_pr()], feedback=[_item(1), _item(2)])
    assert len(_jobs(env, "feedback")) == 1


def test_same_id_of_another_kind_is_not_handled(env) -> None:
    """키는 (종류, id)다. 리뷰 id와 코멘트 id가 같은 숫자여도 서로 다른 글이다."""
    _handle(env, "review", 1)
    _sync(env, [_pr()], feedback=[_item(1, kind="issue_comment")])
    assert len(_jobs(env, "feedback")) == 1


@pytest.mark.parametrize(
    "item",
    [
        _item(1, login="outsider", assoc="CONTRIBUTOR"),
        _item(2, login="outsider", assoc="NONE"),
        _item(3, body=f"{FEEDBACK_MARKER}\n답글", assoc="OWNER", login="owner"),
        _item(4, body="<!-- pr-proof -->\n결과", assoc="OWNER", login="owner"),
        _item(5, body="<!-- pr-proof:reply -->\n> /fix", assoc="OWNER", login="owner"),
        _item(6, body="/fix model", assoc="OWNER", login="owner"),
        _item(7, body="  "),
    ],
    ids=["contributor", "none", "own-reply", "own-result", "own-command-reply", "command", "empty"],
)
def test_feedback_filter_is_the_webhooks(env, item: FeedbackItem) -> None:
    result = _sync(env, [_pr()], feedback=[item])
    assert _jobs(env, "feedback") == []
    assert all(reason != "unhandled_feedback" for _, _, reason in result.enqueued)


def test_copilot_feedback_is_queued_whatever_the_association(env) -> None:
    _sync(env, [_pr()], feedback=[_item(1, login="copilot-pull-request-reviewer", assoc="NONE")])
    assert len(_jobs(env, "feedback")) == 1


def test_pipeline_branch_prs_get_no_feedback_job(env) -> None:
    _sync(env, [_pr(ref="pipeline/pr-1-fix-model")], feedback=[_item(1)])
    assert _jobs(env, "feedback") == []


def test_feedback_is_queued_even_when_the_head_is_done(env) -> None:
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "done", test_status="passed")
    result = _sync(env, [_pr()], feedback=[_item(1)], now=datetime.now(UTC))
    assert [r for _, _, r in result.enqueued] == ["unhandled_feedback"]


def test_blocked_pr_gets_no_feedback_job(env) -> None:
    """승인을 기다리는 PR에 넣으면 주기마다 승인 안내를 다시 달고 blocked 기록이 쌓인다."""
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, "blocked")
    _sync(env, [_pr()], feedback=[_item(1)])
    assert _jobs(env, "feedback") == []


@pytest.mark.parametrize("state", ["elsewhere", "deferred"])
def test_pr_another_server_handles_gets_no_feedback_job(env, state: str) -> None:
    """그 서버가 코멘트도 다룬다. 넣으면 주기마다 워커가 표시만 읽고 끝난다."""
    run = env["store"].start_run(_job())
    env["store"].finish_run(run, state)
    _sync(env, [_pr()], feedback=[_item(1)])
    assert _jobs(env, "feedback") == []


def test_feedback_lookup_failure_still_syncs_the_rest(env) -> None:
    def broken(repo, n):
        raise GitHubReadError("502")

    sync.run_once(
        env["settings"], env["redis"], env["history"], list_prs=lambda repo: [_pr()],
        head_time=lambda repo, sha: HEAD_TIME, list_comments=lambda repo, n, since: [],
        list_feedback=broken,
    )  # fmt: skip
    assert [j.kind for j in _queued(env)] == ["update"]


def test_webhook_and_sync_share_the_feedback_filter() -> None:
    from app.api import webhook
    from app.shared import feedback_pure

    assert webhook.feedback_in_comment is feedback_pure.feedback_in_comment
    assert sync.feedback_in_comment is feedback_pure.feedback_in_comment


def _accepted(
    env, number: int, proposal: int = 900, thread: str | None = "T1", pr: int = 1
) -> None:
    env["store"].record_feedback(
        repo="o/r", pr_number=pr, kind="review_comment", item_id=number, thread_id=thread,
        login="Copilot", head_sha=HEAD, verdict="accepted", proposal_number=proposal,
    )  # fmt: skip


def test_accepted_comment_awaiting_merge_gets_a_resolve_job(env) -> None:
    _accepted(env, 11)
    result = _sync(env, [_pr()])
    (job,) = _jobs(env, "resolve")
    assert (job.pr_number, job.source, job.head_sha) == (1, "sync", None)
    assert ("o/r", 1, "awaiting_resolve") in result.enqueued


def test_resolve_job_is_queued_even_when_the_original_pr_is_closed(env) -> None:
    """수정안을 머지한 뒤 원래 PR도 머지됐을 수 있다. 열린 PR 목록에 없어도 넣는다."""
    _accepted(env, 11, pr=7)
    result = _sync(env, [])
    assert [(j.pr_number, j.source) for j in _jobs(env, "resolve")] == [(7, "sync")]
    assert result.enqueued == [("o/r", 7, "awaiting_resolve")]


def test_resolve_job_is_one_per_pr(env) -> None:
    _accepted(env, 11)
    _accepted(env, 12, thread="T2")
    _sync(env, [_pr()])
    assert len(_jobs(env, "resolve")) == 1


@pytest.mark.parametrize(
    "setup",
    ["resolved", "no_thread", "closed_without_merge"],
)
def test_nothing_to_resolve_means_no_resolve_job(env, setup: str) -> None:
    store = env["store"]
    if setup == "resolved":
        _accepted(env, 11)
        (row,) = store.handled_feedback("o/r", 1)
        store.mark_feedback_resolved([row.id], datetime.now(UTC))
    elif setup == "no_thread":
        _accepted(env, 11, thread=None)  # 리뷰 본문·일반 코멘트는 스레드가 없다
    else:
        _accepted(env, 11, proposal=900)
        store.record_proposal("o/r", 1, "model", HEAD, "pipeline/pr-1-fix-model", 900)
        (p,) = store.proposals("o/r", 1)
        store.set_proposal_state(p.id, "rejected")
    _sync(env, [_pr()])
    assert _jobs(env, "resolve") == []


def test_not_accepted_comment_is_not_awaiting_resolve(env) -> None:
    _handle(env, "review_comment", 1, verdict="rejected")
    _sync(env, [_pr()])
    assert _jobs(env, "resolve") == []


def test_moved_target_branch_is_looked_up_once_and_queues_its_prs(env) -> None:
    for number in (1, 2):
        job = _job().model_copy(update={"pr_number": number})
        run = env["store"].start_run(job, base="main@old")
        env["store"].finish_run(run, "done", test_status="passed")
    prs = [replace(_pr(n), base_ref="main") for n in (1, 2)]
    asked: list[str] = []

    def tip(repo: str, branch: str) -> str:
        asked.append(branch)
        return "new"

    assert _sync(env, prs, tip=lambda *_: "old").enqueued == []
    assert _sync(env, prs, tip=tip).enqueued == [("o/r", n, "base_moved") for n in (1, 2)]
    assert asked == ["main"]


def test_target_branch_that_cannot_be_read_queues_nothing(env) -> None:
    run = env["store"].start_run(_job(), base="main@old")
    env["store"].finish_run(run, "done", test_status="passed")

    def broken(repo: str, branch: str) -> str:
        raise GitHubReadError("끊김")

    assert _sync(env, [replace(_pr(), base_ref="main")], tip=broken).enqueued == []
