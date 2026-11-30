"""Vertex 구현의 부품: 구현 고르기, 주소, 토큰, 시간 상한, 스키마 재시도, 환경 오류.

모델이 답하는 흐름(ask, reading, fix)은 `tests/worker/model/test_model_backend_contract.py`가 실제
Vertex AI로 확인한다. 형식 변환은 `test_gemini_pure.py`에 있다.
"""

import io
import json
import subprocess
import urllib.error
from collections.abc import Mapping
from pathlib import Path

import pytest

from app.shared.config import ConfigError, ModelConfig, VertexSettings
from app.worker.git import repo
from app.worker.model import backends
from app.worker.model.model_backend import AIEnvironmentError, AIErrorKind
from app.worker.model.vertex import vertex_backend, vertex_client
from app.worker.model.vertex.vertex_backend import VertexBackend
from app.worker.model.vertex.vertex_client import TokenSource, VertexApiError, VertexClient

SETTINGS = VertexSettings(project="my-project-123")
CREDS = json.dumps({
    "type": "authorized_user", "client_id": "id", "client_secret": "secret",
    "refresh_token": "refresh", "quota_project_id": "quota-project",
})  # fmt: skip
SCHEMA = {"type": "object"}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    )  # fmt: skip


def _no_credentials() -> str:
    raise ConfigError("비밀값 파일이 없다")


def _chat(content: str) -> dict[str, object]:
    return {"model": "gemini-3.8-flash", "choices": [{"message": {"content": content}}]}


def test_backends_from_config_selects_vertex() -> None:
    backend = backends.from_config(ModelConfig(backend="vertex", vertex=SETTINGS))
    assert isinstance(backend, VertexBackend) and backend.settings == SETTINGS


def test_endpoint_uses_the_regional_host_except_for_global() -> None:
    assert vertex_client.endpoint(SETTINGS, "gemini-3.8-flash") == (
        "https://aiplatform.googleapis.com/v1/projects/my-project-123/locations/global"
        "/publishers/google/models/gemini-3.8-flash:generateContent"
    )
    regional = VertexSettings(project="my-project-123", location="us-central1")
    assert vertex_client.endpoint(regional, "m").startswith(
        "https://us-central1-aiplatform.googleapis.com/v1/projects/my-project-123/locations/us-central1/"
    )


def test_timeout_defaults_to_and_is_capped_at_20_minutes() -> None:
    assert vertex_backend._effective_timeout(None) == 1200.0
    assert vertex_backend._effective_timeout(1800) == 1200.0
    assert vertex_backend._effective_timeout(30) == 30


class _Token:
    """oauth2 토큰 응답을 흉내 내고 받은 요청을 센다."""

    def __init__(self, body: object, status: int = 200) -> None:
        self.body, self.status, self.calls = body, status, 0

    def __call__(self, req, timeout):  # noqa: ANN001, ANN204
        self.calls += 1
        assert req.full_url == vertex_client.TOKEN_URL
        assert b"grant_type=refresh_token" in req.data and b"refresh_token=refresh" in req.data
        raw = json.dumps(self.body).encode()
        if self.status != 200:
            raise urllib.error.HTTPError(req.full_url, self.status, "x", {}, io.BytesIO(raw))
        return io.BytesIO(raw)


def test_token_is_reused_until_shortly_before_it_expires(monkeypatch) -> None:
    fake = _Token({"access_token": "tok", "expires_in": 3600})
    monkeypatch.setattr(vertex_client.urllib.request, "urlopen", fake)
    now = [0.0]
    tokens = TokenSource(lambda: CREDS, clock=lambda: now[0])
    assert tokens.token() == "tok" and tokens.quota_project == "quota-project"
    now[0] = 3600 - 61
    tokens.token()
    assert fake.calls == 1
    now[0] = 3600 - 59
    tokens.token()
    assert fake.calls == 2


@pytest.mark.parametrize(
    "creds",
    [
        json.dumps({"type": "service_account", "client_id": "a"}),
        json.dumps({"type": "authorized_user", "client_id": "a", "client_secret": "b"}),
        "not json",
    ],
)
def test_credentials_that_are_not_a_user_refresh_token_are_an_environment_error(
    creds: str,
) -> None:
    with pytest.raises(VertexApiError) as e:
        TokenSource(lambda: creds).token()
    assert e.value.kind == AIErrorKind.LAUNCH and e.value.environment


def test_refused_refresh_token_is_an_environment_error(monkeypatch) -> None:
    monkeypatch.setattr(vertex_client.urllib.request, "urlopen", _Token({"error": "x"}, 400))
    with pytest.raises(VertexApiError) as e:
        TokenSource(lambda: CREDS).token()
    assert e.value.status == 400 and e.value.environment is False
    monkeypatch.setattr(vertex_client.urllib.request, "urlopen", _Token({"error": "x"}, 401))
    with pytest.raises(VertexApiError) as e:
        TokenSource(lambda: CREDS).token()
    assert e.value.environment


def test_ask_retries_with_plain_json_when_the_schema_is_refused() -> None:
    sent: list[Mapping[str, object]] = []

    def post(payload: Mapping[str, object], *, timeout: float) -> Mapping[str, object]:
        sent.append(payload)
        if len(sent) == 1:
            raise VertexApiError(AIErrorKind.EXIT, "HTTP 400: schema", status=400)
        return _chat('{"ok": true}')

    backend = VertexBackend(settings=SETTINGS, post_chat=post)
    got = backend.ask("q", system_prompt="s", schema=SCHEMA, model="m", max_budget_usd=0.1)
    assert got.ok and got.data == {"ok": True}
    assert sent[0]["response_format"]["type"] == "json_schema"
    assert sent[1]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("status", [401, 429, 503])
def test_auth_quota_and_server_errors_raise_an_environment_error(status: int) -> None:
    def post(payload: Mapping[str, object], *, timeout: float) -> Mapping[str, object]:
        raise VertexApiError(AIErrorKind.EXIT, f"HTTP {status}", status=status, environment=True)

    backend = VertexBackend(settings=SETTINGS, post_chat=post)
    with pytest.raises(AIEnvironmentError):
        backend.ask("q", system_prompt="s", schema=SCHEMA, model="m", max_budget_usd=0.1)


def test_missing_credentials_fail_the_startup_check_and_leave_the_worktree(tmp_path: Path) -> None:
    client = VertexClient(SETTINGS, TokenSource(_no_credentials))
    backend = VertexBackend(settings=SETTINGS, client=client)
    assert backend.startup_check().ok is False
    with pytest.raises(AIEnvironmentError):
        backend.ask("q", system_prompt="s", schema=SCHEMA, model="m", max_budget_usd=0.1)

    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    repo.record_git_dir(wt)
    (wt / "app.py").write_text("X = 1\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "init")
    fixed = backend.fix(wt, "고쳐라", system_prompt="지시", model="m", max_budget_usd=0.5)
    assert not fixed.ok and fixed.error == AIErrorKind.LAUNCH and fixed.environment
    status = subprocess.run(["git", "status", "--porcelain"], cwd=wt, capture_output=True,
                            text=True).stdout  # fmt: skip
    assert status == ""
