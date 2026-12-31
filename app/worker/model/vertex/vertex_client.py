"""Vertex AI의 Gemini `:generateContent` 호출 (Google Gen AI SDK `google-genai`).

자격 증명은 비밀값 파일(`config.VERTEX_CREDENTIALS`)의 Google 사용자 자격 증명(gcloud ADC의
`authorized_user` JSON)이다. SDK가 그 refresh token으로 액세스 토큰을 받고 만료 전에 새로 받는다.
요청 본문은 `gemini_pure.to_request`가 만든 REST 모양 그대로 SDK의 형식에 넣고, 응답은 REST 모양으로
되돌려 `gemini_pure.to_chat_response`에 준다.
"""

import json
import threading
from collections.abc import Callable, Mapping
from typing import Final, Protocol

import httpx2
from google import genai
from google.auth import exceptions as auth_exceptions
from google.auth.transport.requests import Request as AuthRequest
from google.genai import errors as genai_errors
from google.genai import types
from google.oauth2.credentials import Credentials

from app.shared.config import VERTEX_CREDENTIALS, ConfigError, VertexSettings, read_secret
from app.worker.model.model_backend import AIErrorKind
from app.worker.model.vertex import gemini_pure

# 호출 하나의 시간 상한. 생각을 길게 하는 답이나 큰 입력에 여유를 둔다
DEFAULT_TIMEOUT_S: Final = 600.0
SCOPES: Final = ("https://www.googleapis.com/auth/cloud-platform",)
_MAX_ERR_CHARS: Final = 400
# 다시 넣으면 풀릴 수 있는 응답: 한도(429)와 서버 쪽 오류
_RETRYABLE: Final = frozenset({429, 500, 502, 503, 504})


class VertexApiError(RuntimeError):
    """Vertex AI 호출 실패. environment면 모델의 답이 아니라 환경(인증, 네트워크, 한도) 문제다."""

    def __init__(
        self,
        kind: AIErrorKind,
        detail: str,
        *,
        status: int | None = None,
        environment: bool = False,
    ) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.status = status
        self.environment = environment


class GenerateContent(Protocol):
    """SDK의 `client.models.generate_content`와 같은 꼴. 시험은 이 자리에 가짜를 넣는다."""

    def __call__(
        self, *, model: str, contents: object, config: types.GenerateContentConfig
    ) -> types.GenerateContentResponse: ...


def user_credentials(raw: str) -> Credentials:
    """비밀값 파일의 글을 Google 사용자 자격 증명으로 읽는다. 맞지 않으면 환경 오류."""
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise VertexApiError(
            AIErrorKind.LAUNCH, f"Vertex 자격 증명을 읽지 못함: {e}", environment=True
        ) from e
    keys = ("client_id", "client_secret", "refresh_token")
    if (
        not isinstance(data, dict)
        or data.get("type") != "authorized_user"
        or not all(isinstance(data.get(k), str) and data[k] for k in keys)
    ):
        raise VertexApiError(
            AIErrorKind.LAUNCH,
            f"{VERTEX_CREDENTIALS}가 authorized_user 자격 증명이 아님 "
            "(gcloud auth application-default login의 파일을 복사한다)",
            environment=True,
        )
    return Credentials.from_authorized_user_info(data, scopes=list(SCOPES))


def _sdk_config(request: Mapping[str, object], timeout: float) -> types.GenerateContentConfig:
    config: dict[str, object] = dict(request.get("generationConfig") or {})
    for key in ("systemInstruction", "tools"):
        if key in request:
            config[key] = request[key]
    config["automaticFunctionCalling"] = {"disable": True}  # 도구 호출은 백엔드의 루프가 한다
    config["httpOptions"] = {"timeout": int(timeout * 1000)}
    return types.GenerateContentConfig.model_validate(config)


def _api_error(e: genai_errors.APIError) -> VertexApiError:
    code = e.code
    auth = code in (401, 403)
    text = str(e.details)
    kind = AIErrorKind.LAUNCH if auth else AIErrorKind.EXIT
    if code == 400 and "token count" in text and "exceeds" in text:
        kind = AIErrorKind.TOKEN_LIMIT  # "The input token count (N) exceeds the maximum ..."
    return VertexApiError(
        kind,
        f"Vertex AI HTTP {code}: {text[:_MAX_ERR_CHARS]}",
        status=code,
        environment=auth or code in _RETRYABLE,
    )


class VertexClient:
    """Chat 형식의 요청을 `:generateContent`로 보내고 Chat 형식의 응답으로 돌려준다."""

    def __init__(
        self,
        settings: VertexSettings,
        read_credentials: Callable[[], str] = lambda: read_secret(VERTEX_CREDENTIALS),
        *,
        generate: GenerateContent | None = None,
    ) -> None:
        """generate가 없으면 처음 부를 때 자격 증명을 읽어 SDK 클라이언트를 만든다."""
        self.settings = settings
        self._read = read_credentials
        self._generate = generate
        self._sdk: genai.Client | None = None
        self._making = threading.Lock()

    def _credentials(self) -> Credentials:
        try:
            raw = self._read()
        except ConfigError as e:
            raise VertexApiError(
                AIErrorKind.LAUNCH, f"Vertex 자격 증명을 읽지 못함: {e}", environment=True
            ) from e
        return user_credentials(raw)

    def _generator(self) -> GenerateContent:
        with self._making:  # 나란히 도는 호출이 저마다 만들면 버려진 쪽의 연결이 닫힌다
            if self._generate is None:
                # 클라이언트가 지워지면 연결을 닫으므로 메서드만이 아니라 클라이언트를 붙잡아 둔다
                self._sdk = genai.Client(
                    enterprise=True,
                    project=self.settings.project,
                    location=self.settings.location,
                    credentials=self._credentials(),
                )
                self._generate = self._sdk.models.generate_content
        return self._generate

    def __call__(
        self, payload: Mapping[str, object], *, timeout: float = DEFAULT_TIMEOUT_S
    ) -> Mapping[str, object]:
        model = str(payload.get("model") or self.settings.model)
        request = gemini_pure.to_request(payload, self.settings.thinking)
        config = _sdk_config(request, timeout)
        try:
            response = self._generator()(model=model, contents=request["contents"], config=config)
        except genai_errors.APIError as e:
            raise _api_error(e) from e
        except httpx2.TimeoutException as e:
            raise VertexApiError(AIErrorKind.TIMEOUT, f"Vertex AI 시간 초과 ({timeout:g}초)") from e
        except (auth_exceptions.GoogleAuthError, httpx2.HTTPError, OSError) as e:
            raise VertexApiError(
                AIErrorKind.LAUNCH, f"Vertex AI 통신 실패: {e}", environment=True
            ) from e
        data = response.model_dump(mode="json", by_alias=True, exclude_none=True)
        chat = gemini_pure.to_chat_response(data, model)
        if chat is None:
            feedback = data.get("promptFeedback")
            raise VertexApiError(
                AIErrorKind.BAD_JSON, f"Vertex AI 응답에 후보가 없음: {str(feedback)[:200]}"
            )
        return chat

    def check(self) -> bool:
        """자격 증명으로 액세스 토큰을 받을 수 있는지."""
        try:
            self._credentials().refresh(AuthRequest())
        except (VertexApiError, auth_exceptions.GoogleAuthError, OSError):
            return False
        return True
