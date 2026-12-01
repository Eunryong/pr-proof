"""Vertex AI의 Gemini `:generateContent` 호출과 액세스 토큰 (표준 라이브러리 `urllib`만 사용).

자격 증명은 비밀값 파일(`config.VERTEX_CREDENTIALS`)의 Google 사용자 자격 증명(gcloud ADC의
`authorized_user` JSON)이다. 그 refresh token으로 `oauth2.googleapis.com/token`에서 액세스 토큰(약
1시간)을 받아 만료 전까지 다시 쓴다.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Final

from app.shared.config import VERTEX_CREDENTIALS, ConfigError, VertexSettings, read_secret
from app.worker.model.model_backend import AIErrorKind
from app.worker.model.vertex import gemini_pure

# 호출 하나의 시간 상한. 생각을 길게 하는 답이나 큰 입력에 여유를 둔다
DEFAULT_TIMEOUT_S: Final = 600.0
TOKEN_TIMEOUT_S: Final = 30.0
TOKEN_URL: Final = "https://oauth2.googleapis.com/token"
_REFRESH_MARGIN_S: Final = 60.0  # 만료 이만큼 전에 새로 받는다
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


def endpoint(settings: VertexSettings, model: str) -> str:
    """모델의 `:generateContent` 주소. `global`은 지역 접두어가 없는 호스트다."""
    host = "aiplatform.googleapis.com"
    if settings.location != "global":
        host = f"{settings.location}-{host}"
    return (
        f"https://{host}/v1/projects/{settings.project}/locations/{settings.location}"
        f"/publishers/google/models/{urllib.parse.quote(model, safe='.-_')}:generateContent"
    )


def _open(req: urllib.request.Request, timeout: float, what: str) -> str:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except TimeoutError as e:
        raise VertexApiError(AIErrorKind.TIMEOUT, f"{what} 시간 초과 ({timeout:g}초)") from e
    except urllib.error.HTTPError as e:
        snippet = e.read().decode("utf-8", errors="replace").strip()[:_MAX_ERR_CHARS]
        auth = e.code in (401, 403)
        raise VertexApiError(
            AIErrorKind.LAUNCH if auth else AIErrorKind.EXIT,
            f"{what} HTTP {e.code}: {snippet}",
            status=e.code,
            environment=auth or e.code in _RETRYABLE,
        ) from e
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise VertexApiError(AIErrorKind.TIMEOUT, f"{what} 시간 초과 ({timeout:g}초)") from e
        raise VertexApiError(
            AIErrorKind.LAUNCH, f"{what}에 연결하지 못함: {e.reason}", environment=True
        ) from e
    except OSError as e:
        raise VertexApiError(AIErrorKind.LAUNCH, f"{what} 통신 실패: {e}", environment=True) from e


def _json_object(raw: str, what: str) -> dict[str, object]:
    try:
        parsed = json.loads(raw)
    except ValueError as e:
        raise VertexApiError(AIErrorKind.BAD_JSON, f"{what} 응답이 JSON이 아님: {raw[:200]}") from e
    if not isinstance(parsed, dict):
        raise VertexApiError(AIErrorKind.BAD_JSON, f"{what} 응답이 JSON 객체가 아님")
    return parsed


class TokenSource:
    """비밀값 파일의 refresh token으로 액세스 토큰을 받고 만료 전까지 다시 쓴다."""

    def __init__(
        self,
        read_credentials: Callable[[], str] = lambda: read_secret(VERTEX_CREDENTIALS),
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._read = read_credentials
        self._clock = clock
        self._token = ""
        self._expires = 0.0
        self.quota_project = ""

    def token(self) -> str:
        if self._token and self._clock() < self._expires - _REFRESH_MARGIN_S:
            return self._token
        creds = self._credentials()
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
            "refresh_token": creds["refresh_token"],
        }).encode()  # fmt: skip
        req = urllib.request.Request(TOKEN_URL, data=form, method="POST")
        got = _json_object(_open(req, TOKEN_TIMEOUT_S, "Google 토큰 서버"), "Google 토큰 서버")
        token, life = got.get("access_token"), got.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(life, int):
            raise VertexApiError(
                AIErrorKind.LAUNCH, "Google 토큰 서버가 토큰을 주지 않음", environment=True
            )
        self._token, self._expires = token, self._clock() + life
        return token

    def _credentials(self) -> dict[str, str]:
        try:
            data = json.loads(self._read())
        except (ConfigError, ValueError) as e:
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
        quota = data.get("quota_project_id")
        self.quota_project = quota if isinstance(quota, str) else ""
        return {k: data[k] for k in keys}


class VertexClient:
    """Chat 형식의 요청을 `:generateContent`로 보내고 Chat 형식의 응답으로 돌려준다."""

    def __init__(self, settings: VertexSettings, tokens: TokenSource | None = None) -> None:
        self.settings = settings
        self._tokens = tokens or TokenSource()

    def __call__(
        self, payload: Mapping[str, object], *, timeout: float = DEFAULT_TIMEOUT_S
    ) -> Mapping[str, object]:
        model = str(payload.get("model") or self.settings.model)
        request = gemini_pure.to_request(payload, self.settings.thinking)
        body = json.dumps(request, ensure_ascii=False).encode("utf-8")
        token = self._tokens.token()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "x-goog-user-project": self._tokens.quota_project or self.settings.project,
        }
        url = endpoint(self.settings, model)
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        data = _json_object(_open(req, timeout, "Vertex AI"), "Vertex AI")
        chat = gemini_pure.to_chat_response(data, model)
        if chat is None:
            feedback = data.get("promptFeedback")
            raise VertexApiError(
                AIErrorKind.BAD_JSON, f"Vertex AI 응답에 후보가 없음: {str(feedback)[:200]}"
            )
        return chat

    def check(self) -> bool:
        """자격 증명으로 토큰을 받을 수 있는지."""
        try:
            self._tokens.token()
        except VertexApiError:
            return False
        return True
