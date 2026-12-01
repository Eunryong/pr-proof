"""모델 이름·백엔드 이름·Vertex AI 설정 값의 꼴.

저장소의 `.pipeline.yaml`(app/worker/config/repo_config_pure.py)과 파이프라인 쪽 설정
(app/shared/config.py), 설정 명령(app/setup/setup_pure.py), 모델 구현 고르기
(app/worker/model/backends.py)가 같이 쓴다. 외부 호출 없음.
"""

from typing import Final

# `-`로 시작하면 CLI 옵션으로 읽히므로 막는다. `/`와 `:`는 판이 붙은 모델 이름을 위해 허용한다.
MODEL_NAME_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$"

CLAUDE_CLI_BACKEND: Final = "claude-cli"
VERTEX_BACKEND: Final = "vertex"
KNOWN_BACKENDS: Final = (CLAUDE_CLI_BACKEND, VERTEX_BACKEND)
# Vertex AI의 프로젝트 id(소문자로 시작, 6~30자)와 지역(`global`, `us-central1` 등)
VERTEX_PROJECT_PATTERN: Final = r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$"
VERTEX_LOCATION_PATTERN: Final = r"^[a-z][a-z0-9-]*[a-z0-9]$"
DEFAULT_VERTEX_LOCATION: Final = "global"
DEFAULT_VERTEX_MODEL: Final = "gemini-3.8-flash"
# Gemini의 추론 수준(`thinkingLevel`). 주지 않으면 모델의 기본값(high)으로 길게 생각한다
VERTEX_THINKING_PATTERN: Final = r"^(minimal|low|medium|high)$"
DEFAULT_VERTEX_THINKING: Final = "medium"
