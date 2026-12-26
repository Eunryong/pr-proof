"""Vertex 구현의 부품: 구현 고르기, 자격 증명, SDK 호출, 시간 상한, 스키마 재시도, 환경 오류.

모델이 답하는 흐름(ask, reading, fix)은 `tests/worker/model/test_model_backend_contract.py`가 실제
Vertex AI로 확인한다. 형식 변환은 `test_gemini_pure.py`에 있다.
"""

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from google.genai import errors as genai_errors
from google.genai import types

from app.shared.config import ConfigError, ModelConfig, VertexSettings
from app.worker.git import repo
from app.worker.model import backends
from app.worker.model.model_backend import AIEnvironmentError, AIErrorKind
from app.worker.model.vertex import chat_pure, vertex_backend, vertex_client
from app.worker.model.vertex.vertex_backend import VertexBackend
from app.worker.model.vertex.vertex_client import VertexApiError, VertexClient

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


def test_vertex_from_config_calls_the_configured_gemini_model_not_the_stage_name() -> None:
    """단계가 고른 이름(sonnet)이 아니라 설정의 Vertex 모델로 부른다 (pr-proof#191)."""
    chosen = VertexSettings(project="my-project-123", model="gemini-x")
    built = backends.from_config(ModelConfig(backend="vertex", vertex=chosen))
    assert isinstance(built, VertexBackend)
    assert built._effective_model("sonnet") == "gemini-x"


def test_timeout_defaults_to_and_is_capped_at_20_minutes() -> None:
    assert vertex_backend._effective_timeout(None) == 1200.0
    assert vertex_backend._effective_timeout(1800) == 1200.0
    assert vertex_backend._effective_timeout(30) == 30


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
        vertex_client.user_credentials(creds)
    assert e.value.kind == AIErrorKind.LAUNCH and e.value.environment
    got = vertex_client.user_credentials(CREDS)
    assert got.refresh_token == "refresh" and got.quota_project_id == "quota-project"


class _Generate:
    """SDK의 generate_content 자리. 받은 인자를 남기고 정한 응답이나 오류를 낸다."""

    def __init__(self, answer: object) -> None:
        self.answer = answer
        self.calls: list[dict[str, object]] = []

    def __call__(self, *, model: str, contents: object, config: types.GenerateContentConfig):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if isinstance(self.answer, Exception):
            raise self.answer
        return types.GenerateContentResponse.model_validate(self.answer)


def _payload() -> dict[str, object]:
    return chat_pure.build_chat_request(
        model="gemini-3.8-flash",
        messages=[{"role": "system", "content": "지시"}, {"role": "user", "content": "물음"}],
        json_schema=SCHEMA,
    )


def test_client_sends_the_request_through_the_sdk_and_reads_the_answer() -> None:
    generate = _Generate({
        "candidates": [{"content": {"role": "model", "parts": [{"text": '{"ok": true}'}]}}],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
        "modelVersion": "gemini-3.8-flash",
    })  # fmt: skip
    client = VertexClient(SETTINGS, _no_credentials, generate=generate)
    chat = client(_payload(), timeout=30)
    assert chat["choices"][0]["message"]["content"] == '{"ok": true}'
    sent = generate.calls[0]
    assert sent["model"] == "gemini-3.8-flash"
    assert sent["contents"] == [{"role": "user", "parts": [{"text": "물음"}]}]
    config = sent["config"]
    assert config.system_instruction.parts[0].text == "지시"
    assert config.response_json_schema == SCHEMA
    assert config.thinking_config.thinking_level.value.lower() == "medium"
    assert config.automatic_function_calling.disable is True
    assert config.http_options.timeout == 30_000


@pytest.mark.parametrize(
    ("code", "environment"), [(400, False), (401, True), (429, True), (503, True)]
)
def test_sdk_errors_keep_the_status_and_say_whether_it_is_the_environment(
    code: int, environment: bool
) -> None:
    error = genai_errors.APIError(code, {"error": {"message": "x", "status": "S"}})
    client = VertexClient(SETTINGS, _no_credentials, generate=_Generate(error))
    with pytest.raises(VertexApiError) as e:
        client(_payload())
    assert e.value.status == code and e.value.environment is environment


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
    client = VertexClient(SETTINGS, _no_credentials)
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
