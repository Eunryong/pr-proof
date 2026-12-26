"""나란히 도는 워커 프로세스와 스레드 사이의 차례. 같은 컴퓨터의 파일 잠금(flock)을 쓴다: 잡은
프로세스가 죽으면 운영체제가 푼다. PR 하나의 차례(`pr_turn`)만 Redis에 둔다."""

import fcntl
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Final

from redis import Redis

_POLL_S: Final = 0.5
# 돌던 작업이 다음 묶음을 큐에 넣고 차례를 놓을 때까지 기다리는 시간
_HANDOVER_S: Final = 5.0
# 차례의 수명. 도는 동안 계속 늘리고, 워커가 죽으면 이만큼 뒤에 풀린다
_TURN_S: Final = 60


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """path를 이름으로 하는 일을 한 번에 하나만 한다. 풀릴 때까지 기다린다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


@contextmanager
def slot(folder: Path, count: int, is_stale: Callable[[], bool] | None = None) -> Iterator[bool]:
    """count개의 자리 중 하나를 잡고 돈다. 기다리는 동안 작업이 낡으면 잡지 않고 False를 준다."""
    folder.mkdir(parents=True, exist_ok=True)
    files = [(folder / str(i)).open("a") for i in range(count)]
    try:
        waits = 0
        while (taken := _first_free(files)) is None:
            if is_stale is not None and waits % 20 == 0 and is_stale():
                break
            waits += 1
            time.sleep(_POLL_S)
        yield taken is not None
    finally:
        for file in files:  # 닫으면 잠금도 풀린다
            file.close()


def _first_free(files: list[IO[str]]) -> IO[str] | None:
    for file in files:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return file
        except BlockingIOError:
            continue
    return None


@contextmanager
def pr_turn(redis: Redis, key: str) -> Iterator[bool]:
    """한 PR의 작업은 한 번에 하나만 돈다. 다른 워커가 돌고 있으면 False를 준다."""
    token = uuid.uuid4().hex
    until = time.monotonic() + _HANDOVER_S
    while not redis.set(key, token, nx=True, ex=_TURN_S):
        if time.monotonic() >= until:
            yield False
            return
        time.sleep(_POLL_S)
    done = threading.Event()

    def hold() -> None:
        while not done.wait(_TURN_S / 4):
            redis.expire(key, _TURN_S)

    thread = threading.Thread(target=hold, name="pr-turn", daemon=True)
    thread.start()
    try:
        yield True
    finally:
        done.set()
        thread.join()
        if redis.get(key) == token.encode():
            redis.delete(key)
