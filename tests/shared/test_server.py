"""서버 id(데이터 폴더의 파일)와 패키지의 판."""

import http.server
import json
import re
import socket
import threading
import tomllib
from pathlib import Path

from app.shared import server, version


def test_id_is_made_once_and_then_only_read(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert server.read_id(data) is None
    assert not data.exists()  # 읽기만으로는 아무것도 쓰지 않는다
    first = server.load_id(data)
    assert len(first) == 8 and int(first, 16) >= 0
    assert (data / server.ID_FILE).read_text().strip() == first
    assert server.load_id(data) == first and server.read_id(data) == first
    assert [p.name for p in data.iterdir()] == [server.ID_FILE]  # 임시 파일이 남지 않는다


def test_another_data_dir_is_another_server(tmp_path: Path) -> None:
    assert server.load_id(tmp_path / "a") != server.load_id(tmp_path / "b")


def test_broken_id_file_is_replaced(tmp_path: Path) -> None:
    (tmp_path / server.ID_FILE).write_text("이상한 값\n")
    assert server.read_id(tmp_path) is None
    made = server.load_id(tmp_path)
    assert server.read_id(tmp_path) == made


def test_package_version_is_the_package_json_version() -> None:
    data = json.loads((version.REPO_ROOT / "package.json").read_text())
    assert version.package() == data["version"]


def test_pyproject_version_matches_package_json() -> None:
    """npm 판(`0.1.4-beta.0`)과 PEP 440 판(`0.1.4b0`)이 어긋나지 않는다."""
    npm_version = version.package()
    py_version = tomllib.loads((version.REPO_ROOT / "pyproject.toml").read_text())["project"][
        "version"
    ]
    expected = re.sub(
        r"-(alpha|beta|rc)\.(\d+)$",
        lambda m: {"alpha": "a", "beta": "b", "rc": "rc"}[m.group(1)] + m.group(2),
        npm_version,
    )
    assert py_version == expected


def test_current_server(tmp_path: Path) -> None:
    me = server.current(tmp_path)
    assert (me.id, me.version) == (server.read_id(tmp_path), version.package())


def _serve(handler: type[http.server.BaseHTTPRequestHandler]) -> tuple[http.server.HTTPServer, int]:
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"status": "ok", "server": "abcd1234"}' if self.path == "/healthz" else b""
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


class _NotFound(_Health):
    def do_GET(self) -> None:  # noqa: N802
        self.send_error(404)


def test_ask_health_returns_the_body_of_any_answer() -> None:
    """pr-proof의 답은 본문을, 다른 프로그램의 오류 답도 본문(빈 값일 수 있음)을 돌려준다. 오류 답을
    None으로 바꾸면 끼어든 프로세스를 「답 없음」으로 잘못 본다."""
    srv, port = _serve(_Health)
    try:
        assert server.ask_health(port, "127.0.0.1") == b'{"status": "ok", "server": "abcd1234"}'
        assert server.listening(port)
    finally:
        srv.shutdown()
    srv, port = _serve(_NotFound)
    try:
        body = server.ask_health(port, "127.0.0.1")
        assert body is not None and b"404" in body
    finally:
        srv.shutdown()


def test_ask_health_is_none_when_nothing_listens() -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # 듣지 않는 포트
        assert server.ask_health(port, "127.0.0.1") is None
        assert not server.listening(port)
