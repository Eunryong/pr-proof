"""서버(api, worker)를 띄우기 전에 할 일: Docker를 기다리고 Redis를 띄우고(pr-proof#200), 서버만
쓰는 Docker 설정을 만든다(pr-proof#202).

`scripts/start.sh`는 `python -m app.setup.services`로, `pr-proof start`는 `prepare`로 부른다.

- Docker가 꺼져 있으면 켜질 때까지 기다린다. Docker를 켜지는 않는다.
- Redis가 답하지 않으면 패키지의 docker-compose.yml로 띄우고 답할 때까지 기다린다. config.yaml의
  redis_url이 기본값이 아니면 pr-proof가 띄운 Redis가 아니므로 건드리지 않는다.
- Redis를 띄우지 못해도 서버는 띄운다. 워커의 시작 확인(`app/worker/preflight.py`)이 알리고 멈춘다.
- Docker Desktop의 로그인 정보 도우미는 이미지를 받거나 만들 때마다 Docker Desktop의 데이터를 읽어,
  macOS가 서버를 띄울 때마다 파이썬의 이름으로 권한을 묻는다. 서버의 Docker 설정에서는 뺀다.
"""

import json
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final

from redis import Redis
from redis.exceptions import RedisError

from app.setup import files
from app.shared import config
from app.worker.sandbox.docker_cli import minimal_env

DOCKER_POLL_SECONDS: Final = 10.0
REDIS_POLL_SECONDS: Final = 1.0
REDIS_WAIT_SECONDS: Final = 30.0
# scripts/start.sh가 같은 경로(기본 실행 환경 폴더 아래)를 적는다
DOCKER_CONFIG_FOLDER: Final = "docker"
DESKTOP_HELPER: Final = "desktop"
# 로그인 정보가 하나도 없으면 docker가 다른 도우미(osxkeychain)를 스스로 찾아 부른다. 쓰지 않는 주소
# 하나를 적어 막는다
NO_LOGIN: Final[Mapping[str, object]] = {"pr-proof.invalid": {}}


def docker_config_env(home: Path, runtime: Path) -> dict[str, str]:
    """서버만 쓰는 Docker 설정 폴더를 만들고 그것을 가리키는 환경 변수를 준다.

    사용자의 설정(`~/.docker`)에서 Docker Desktop의 로그인 정보 도우미만 뺀 것이다. 그 도우미를 쓰지
    않으면 만들지 않고, 서버도 사용자의 설정을 그대로 쓴다.
    """
    source, target = home / ".docker", runtime / DOCKER_CONFIG_FOLDER
    saved = target / "config.json"
    try:
        data = json.loads((source / "config.json").read_text())
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get("credsStore") != DESKTOP_HELPER:
        saved.unlink(missing_ok=True)
        return {}
    del data["credsStore"]
    data["auths"] = {**NO_LOGIN, **(data.get("auths") or {})}
    files.write_private(saved, json.dumps(data, indent=2), replace=True)
    for name in ("contexts", "cli-plugins"):  # 어느 Docker에 붙을지와 compose·buildx
        link = target / name
        if not link.is_symlink() and (source / name).exists():
            link.symlink_to(source / name)
    return {"DOCKER_CONFIG": str(target)}


def quiet(args: list[str], timeout: float = 30, env: Mapping[str, str] | None = None) -> bool:
    env = minimal_env() if env is None else env
    try:
        return subprocess.run(args, capture_output=True, env=env, timeout=timeout,
                              check=False).returncode == 0  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return False


def docker_ok(env: Mapping[str, str] | None = None) -> bool:
    return quiet(["docker", "info"], env=env)


def redis_ok(url: str) -> bool:
    try:
        return bool(Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2).ping())
    except (RedisError, ValueError):
        return False


def compose_up(env: Mapping[str, str] | None = None) -> bool:
    """패키지의 docker-compose.yml로 Redis를 띄운다. 프로젝트 이름은 그 파일의 `name`이라, 어느
    폴더에서 띄워도 같은 컨테이너다."""
    compose = files.PACKAGE_ROOT / "docker-compose.yml"
    return quiet(["docker", "compose", "-f", str(compose), "up", "-d"], 300, env)


def prepare(
    redis_url: str,
    *,
    docker_ok: Callable[[], bool] = docker_ok,
    redis_ok: Callable[[str], bool] = redis_ok,
    compose_up: Callable[[], bool] = compose_up,
    sleep: Callable[[float], object] = time.sleep,
    out: Callable[[str], object] = print,
) -> None:
    if not docker_ok():
        out("Docker가 꺼져 있어 켜질 때까지 서버를 띄우지 않고 기다립니다.")
        while not docker_ok():
            sleep(DOCKER_POLL_SECONDS)
        out("Docker가 켜졌습니다.")
    if redis_url != config.PipelineConfig(repos=[]).redis_url or redis_ok(redis_url):
        return
    if compose_up():
        waited = 0.0
        while waited < REDIS_WAIT_SECONDS:
            if redis_ok(redis_url):
                out("Redis를 띄웠습니다.")
                return
            sleep(REDIS_POLL_SECONDS)
            waited += REDIS_POLL_SECONDS
    out("Redis를 띄우지 못했습니다. 6379 포트를 다른 프로그램이 쓰고 있는지 확인하세요.")


def redis_url(directory: Path | None = None) -> str | None:
    """config.yaml의 redis_url. 읽지 못하면 None이고, 무엇이 잘못됐는지는 서버가 시작하며 말한다."""
    try:
        return config.load_config(directory).redis_url
    except (config.ConfigError, OSError, ValueError):
        return None


def main() -> int:
    env = minimal_env() | docker_config_env(Path.home(), files.runtime_home())
    url = redis_url()
    if url is not None:
        prepare(url, docker_ok=lambda: docker_ok(env), compose_up=lambda: compose_up(env),
                out=lambda text: print(text, flush=True))  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
