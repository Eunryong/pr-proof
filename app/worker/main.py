"""진입점: RQ 워커. `python -m app.worker.main`.

큐의 작업 하나를 handle()이 종류별로 나눠 처리한다 (update.py, command.py, feedback_job.py).
환경 오류는 PR에 실패로 남기지 않고 예외를 올려 RQ가 정해진 간격으로 다시 시도하게 한다
(retry.py, 상한 있음).
"""

import logging
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from functools import partial
from typing import Final

from redis import Redis
from rq import Queue, SimpleWorker
from sqlalchemy.exc import SQLAlchemyError

from app.shared import config, state_keys_pure
from app.shared.job_pure import PRJob
from app.worker import command, feedback_job, preflight, retry, update
from app.worker.deps import Deps, push_next
from app.worker.model import backends
from app.worker.store.locks import pr_turn
from app.worker.store.state import open_engine

log = logging.getLogger(__name__)

BUSY_WAIT_S: Final = 15  # 같은 PR의 작업이 돌고 있을 때 다시 넣기까지
ONE: Final = "--one"  # 확인을 마친 `main`이 띄우는 워커 하나


def handle(
    payload: str,
    deps: Deps | None = None,
    checks: Callable[[Redis], list[preflight.Check]] | None = None,
) -> str:
    job = PRJob.model_validate_json(payload)
    if deps is not None:
        return _handle(job, deps, checks)
    deps = Deps.from_config()
    redis = deps.store.redis
    with pr_turn(redis, state_keys_pure.pr_turn(job.repo, job.pr_number)) as mine:
        if mine:
            return _handle(job, deps, checks)
        # 다른 워커가 이 PR의 작업을 돌리고 있다. 그동안 다른 PR의 작업을 한다
        push_next(redis, job, held=True, wait_s=BUSY_WAIT_S)
        return "busy"


def _handle(job: PRJob, deps: Deps, checks: Callable[[Redis], list[preflight.Check]] | None) -> str:
    try:
        if job.kind == "update":
            result = update.process_update(job, deps)
        elif job.kind == "command":
            result = command.process_command(job, deps)
        elif job.kind == "feedback":
            result = feedback_job.process_feedback(job, deps)
        elif job.kind == "resolve":
            result = feedback_job.process_resolve(job, deps)
        else:
            result = update.process_close(job, deps)
    except Exception as error:
        # 재시도를 모두 쓴 환경 오류만 시작 전 확인으로 다시 가려 알린다. 앞 시도의 실패는 RQ가
        # 다시 하고, 다시 해서 풀리는 오류는 알리지 않는다. 확인이 모두 통과하면 알리지 않는다
        if isinstance(error, retry.EnvironmentFailure) and retry.attempt()[1]:
            run_checks = checks or partial(preflight.run_checks, backend=deps.backend)
            preflight.alert(run_checks(deps.store.redis), deps.settings.data_dir)
        raise
    # 같은 작업의 다음 묶음이 큐에 있으면 키를 넘겨준다
    if job.kind != "update" or result != update.NEXT:
        deps.store.release(job)
    return result


def _serve(redis: Redis) -> int:
    # macOS에서 fork 문제를 피하려고 작업을 같은 프로세스에서 실행한다
    worker = SimpleWorker([Queue(state_keys_pure.QUEUE_NAME, connection=redis)], connection=redis)
    worker.work(with_scheduler=True)
    return 0


def _serve_many(count: int) -> int:
    """워커 프로세스 count개를 띄우고 기다린다. 하나라도 끝나면 나머지도 멈추고 끝난다. 다시
    띄우는 것은 이 프로세스를 띄운 쪽(honcho, launchd)이 한다."""
    children = [subprocess.Popen([sys.executable, "-m", "app.worker.main", ONE])
                for _ in range(count)]  # fmt: skip

    def stop(*_: object) -> None:
        for child in children:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while all(child.poll() is None for child in children):
        time.sleep(1)
    stop()
    return max(abs(child.wait()) for child in children)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = config.load_config()
    if ONE in sys.argv[1:]:
        return _serve(Redis.from_url(settings.redis_url))
    # 웹 쪽 동기화는 읽기만 한다. 배포가 더한 테이블과 열을 작업이 오기 전에 만들어 둔다
    try:
        open_engine(settings.db_path).dispose()
    except (OSError, SQLAlchemyError, RuntimeError):
        log.exception("DB 스키마를 맞추지 못해 워커를 시작하지 않는다: %s", settings.db_path)
        return 1
    redis = Redis.from_url(settings.redis_url)
    checks = preflight.run_checks(redis, backend=backends.from_config(settings.model))
    problems = preflight.failures(checks)
    if problems:
        for problem in problems:
            log.error(problem)
        preflight.alert(checks, settings.data_dir)
        return 1
    return _serve(redis) if settings.workers == 1 else _serve_many(settings.workers)


if __name__ == "__main__":
    sys.exit(main())
