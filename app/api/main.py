"""진입점: FastAPI 앱. `uvicorn app.api.main:app --port 8765`.

웹훅을 받고, 같은 프로세스에서 동기화 루프를 주기적으로 돌린다 (docs/DESIGN.md F2).
"""

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis import Redis
from redis.exceptions import RedisError

from app.api import sync, webhook
from app.api.history import History
from app.shared import config, notify, server
from app.shared import port_check_pure as port_check
from app.shared.ops_alert_pure import Kind

log = logging.getLogger(__name__)

# 자기 소켓이 연결을 받기 시작했는지 다시 보는 간격. uvicorn은 시작 처리가 끝난 뒤에 소켓을 연다
LISTEN_POLL_SECONDS: Final = 0.2
# 알림 표시 파일의 이름 (`data_dir/alerts/`)
PORT_ALERT_KEY: Final = "webhook_port"


async def sync_loop(
    settings: config.PipelineConfig,
    redis: Redis,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """시작할 때 한 번, 이후 interval_minutes마다 동기화한다. gh 호출은 스레드에서 돌려
    웹훅 응답을 막지 않는다. 한 번 실패해도 루프는 계속 돈다. 두 주기 연속으로 gh 로그인이나
    Redis가 실패하면 macOS 알림을 띄운다 (6-4)."""
    history = History(settings.db_path)
    failing: frozenset[Kind] = frozenset()
    while True:
        current: frozenset[Kind] = frozenset()
        try:
            result = await asyncio.to_thread(sync.run_once, settings, redis, history)
            current = result.environment
            if result.enqueued:
                log.info("동기화로 등록: %s", result.enqueued)
        except RedisError:
            log.exception("동기화 실패: Redis")
            current = frozenset({"redis"})
        except Exception:  # 루프가 죽으면 동기화가 조용히 멈춘다
            log.exception("동기화 실패")
        sync.alert_lasting(failing, current, settings.data_dir)
        failing = current
        await sleep(settings.sync.interval_minutes * 60)


async def closed_loop(
    settings: config.PipelineConfig,
    redis: Redis,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """머지되거나 닫힌 PR을 closed_check_seconds마다 찾는다. 웹훅이 오지 않아도 다음 PR이 바로
    시작되게 한다. 한 번 실패해도 루프는 계속 돈다."""
    while True:
        await sleep(settings.sync.closed_check_seconds)
        try:
            closed = await asyncio.to_thread(sync.check_closed, settings, redis)
            if closed:
                log.info("머지되거나 닫힌 PR: %s", closed)
        except Exception:  # 루프가 죽으면 머지를 알아채지 못한다
            log.exception("닫힌 PR 확인 실패")


async def self_check(
    port: int,
    my_id: str,
    data_dir: Path,
    *,
    listening: Callable[[int], bool] = server.listening,
    ask: Callable[[int, str], bytes | None] = server.ask_health,
    alert: Callable[[str, str, Path], object] = notify.send_text,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> port_check.Verdict:
    """웹훅을 넘겨받는 주소(`localhost:<포트>`)에 답하는 것이 이 서버인지 한 번 본다 (pr-proof#137).
    자기 소켓이 연결을 받기 시작할 때까지 기다린다. 소켓을 열지 못하면 uvicorn이 프로세스를
    끝내므로 기다림에 상한을 두지 않는다. 다른 프로세스가 답하면 로그와 macOS 알림으로 알린다."""
    while not await asyncio.to_thread(listening, port):
        await sleep(LISTEN_POLL_SECONDS)
    body = await asyncio.to_thread(ask, port, port_check.CHECK_HOST)
    verdict = port_check.judge(body, my_id)
    if verdict == "other":
        text = port_check.taken_text(port)
        log.error(text)
        await asyncio.to_thread(alert, PORT_ALERT_KEY, text, data_dir)
    elif verdict == "none":
        log.warning("%s:%d에 답이 없어 웹훅을 받는지 확인하지 못함", port_check.CHECK_HOST, port)
    return verdict


def check_port(environ: Mapping[str, str]) -> int | None:
    """시작 확인을 할 포트. Procfile로 띄우면 `API_PORT`가 있다. 없으면(테스트, uvicorn을 직접
    띄움) 포트를 모르므로 확인하지 않는다."""
    value = environ.get(port_check.PORT_ENV, "").strip()
    return int(value) if value.isdigit() else None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = config.load_config()
    app.state.secret = config.read_secret(config.WEBHOOK_SECRET)
    app.state.allowed_repos = frozenset(settings.repos)
    app.state.redis = Redis.from_url(settings.redis_url)
    app.state.server_id = server.load_id(settings.data_dir)
    tasks: list[asyncio.Task[object]] = []
    if settings.sync.interval_minutes > 0:
        tasks.append(asyncio.create_task(sync_loop(settings, app.state.redis)))
        if settings.sync.closed_check_seconds > 0:
            tasks.append(asyncio.create_task(closed_loop(settings, app.state.redis)))
    port = check_port(os.environ)
    if port is not None:
        tasks.append(asyncio.create_task(self_check(port, app.state.server_id, settings.data_dir)))
    yield
    for task in tasks:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    app.state.redis.close()


app = FastAPI(lifespan=lifespan)


@app.get(port_check.HEALTH_PATH)
def healthz(request: Request) -> dict[str, str]:
    return port_check.health_body(request.app.state.server_id)


@app.post("/webhook/github")
async def github_webhook(request: Request) -> JSONResponse:
    body = await request.body()
    try:
        payload = json.loads(body) if body else {}
    except json.JSONDecodeError:
        payload = {}
    result = webhook.handle(
        body=body,
        payload=payload,
        event=request.headers.get("X-GitHub-Event"),
        delivery_id=request.headers.get("X-GitHub-Delivery"),
        signature_header=request.headers.get("X-Hub-Signature-256"),
        secret=request.app.state.secret,
        allowed_repos=request.app.state.allowed_repos,
        redis=request.app.state.redis,
    )
    return JSONResponse(result.body, status_code=result.status_code)
