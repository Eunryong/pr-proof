"""웹훅을 넘겨받는 주소에 답한 것이 이 서버인지 가르기 (pr-proof#137). 외부 호출 없음.

api는 `127.0.0.1:<포트>`에서 뜬다. 같은 포트를 다른 프로세스가 모든 주소로 듣고 있어도 둘 다 뜨고,
`localhost:<포트>`로 보낸 요청은 `localhost`가 `::1`로 먼저 풀려 그 프로세스가 받는다. 그래서 api의
`/healthz`는 서버 id를 같이 돌려주고, 확인하는 쪽은 `localhost`로 물어 그 id가 자기 것인지 본다.
"""

import json
from collections.abc import Mapping
from typing import Final, Literal

# api의 포트. Procfile(`--port ${API_PORT:-8765}`)과 `pr-proof.env`가 같은 이름을 쓴다
PORT_ENV: Final = "API_PORT"
DEFAULT_PORT: Final = 8765
HEALTH_PATH: Final = "/healthz"
# 웹훅을 넘겨 주는 쪽이 흔히 쓰는 이름. IPv6로 먼저 풀리므로 다른 프로세스가 끼어드는 자리다
CHECK_HOST: Final = "localhost"

Verdict = Literal["self", "other", "none"]


def health_body(server_id: str) -> dict[str, str]:
    return {"status": "ok", "server": server_id}


def _parse(body: bytes) -> Mapping[str, object] | None:
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def is_pr_proof(body: bytes | None) -> bool:
    """답이 pr-proof api의 `/healthz`인지 (어느 서버인지는 묻지 않는다)."""
    data = _parse(body) if body is not None else None
    return data is not None and data.get("status") == "ok"


def judge(body: bytes | None, my_id: str | None) -> Verdict:
    """답한 것이 이 서버면 self, 답이 없으면 none, 그 밖(다른 프로그램, id가 다른 pr-proof)은 other.
    이 서버의 id를 모르면(None) 자기 것인지 가를 수 없으므로 pr-proof의 답이기만 하면 self다."""
    if body is None:
        return "none"
    if not is_pr_proof(body):
        return "other"
    data = _parse(body) or {}
    if my_id is None or data.get("server") == my_id:
        return "self"
    return "other"


def taken_text(port: int) -> str:
    """다른 프로세스가 답했을 때 사람이 할 일."""
    return (
        f"pr-proof: {CHECK_HOST}:{port}로 보낸 요청에 이 서버가 아닌 다른 프로세스가 답했습니다. "
        f"이 주소로 넘기는 웹훅은 pr-proof에 오지 않습니다. "
        f"lsof -nP -iTCP:{port} -sTCP:LISTEN 으로 찾아 끄세요."
    )


def check_line(verdict: Verdict, port: int) -> str:
    """`pr-proof list --check`의 한 줄."""
    where = f"{CHECK_HOST}:{port}"
    if verdict == "self":
        return f"웹훅 받는 주소 {where}: 이 서버가 받음"
    if verdict == "none":
        return f"웹훅 받는 주소 {where}: 답이 없음 (서버가 꺼져 있음)"
    return taken_text(port).removeprefix("pr-proof: ")
