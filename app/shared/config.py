"""파이프라인 쪽 설정과 비밀값 읽기.

설정: `<설정 폴더>/config.yaml`. 비밀값: `<설정 폴더>/<이름>` 파일 (chmod 600).
설정 폴더는 기본 `~/.config/pipeline`이고, `PIPELINE_CONFIG_DIR`로 경로만 바꿀 수 있다.
비밀값 자체는 환경변수로 받지 않는다.
"""

import os
import stat
from pathlib import Path
from typing import Final

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from app.shared.embed_models_pure import E5_SMALL, EMBED_MODELS
from app.shared.model_names_pure import (
    CLAUDE_CLI_BACKEND,
    DEFAULT_VERTEX_LOCATION,
    DEFAULT_VERTEX_MODEL,
    DEFAULT_VERTEX_THINKING,
    KNOWN_BACKENDS,
    MODEL_NAME_PATTERN,
    VERTEX_BACKEND,
    VERTEX_LOCATION_PATTERN,
    VERTEX_PROJECT_PATTERN,
    VERTEX_THINKING_PATTERN,
)

DEFAULT_CONFIG_DIR: Final = Path.home() / ".config" / "pipeline"
CONFIG_DIR_ENV: Final = "PIPELINE_CONFIG_DIR"
WEBHOOK_SECRET: Final = "webhook_secret"
# Vertex AI를 부를 Google 사용자 자격 증명 (gcloud ADC의 authorized_user JSON을 복사한 것)
VERTEX_CREDENTIALS: Final = "vertex_credentials.json"


class ConfigError(RuntimeError):
    """설정이나 비밀값 파일이 없거나 잘못됐다."""


class SyncConfig(BaseModel):
    interval_minutes: float = 5  # 0이면 동기화 루프를 띄우지 않는다
    closed_check_seconds: float = 20  # 머지되거나 닫힌 PR을 확인하는 간격. 0이면 하지 않는다
    env_error_backoff_minutes: float = 30
    # .venv 설치(최대 15분) 동안은 생존 확인을 남기지 못하므로 그보다 길게 둔다
    heartbeat_timeout_minutes: float = 20


class SandboxConfig(BaseModel):
    # 대상 리포가 .pipeline.yaml의 sandbox.memory_gb로 올릴 수 있는 상한
    max_memory_gb: float = 4
    # 이미지 태그와 작업 컨테이너 이름 접두어. 기본값은 app/worker/sandbox/docker_cli.py와 같다
    # (tests/shared/test_config.py가 확인). 같은 Docker를 쓰는 다른 실행과 겹치지 않게 바꿀 수 있다
    image: str = "pipeline-sandbox"
    container_prefix: str = "pr-proof-job"


class CallMaxima(BaseModel):
    """리포의 `.pipeline.yaml`이 `model.calls`로 정할 수 있는 각 값의 최댓값. 적지 않으면
    걸지 않는다 (DESIGN.md 10절)."""

    max_pr_max: int | None = None
    max_ruleset_max: int | None = None
    max_repo_daily: int | None = None


class VertexSettings(BaseModel):
    """Vertex AI의 Gemini를 부를 곳. 자격 증명은 비밀값 파일 `VERTEX_CREDENTIALS`에 있다."""

    project: str = Field(pattern=VERTEX_PROJECT_PATTERN)
    location: str = Field(default=DEFAULT_VERTEX_LOCATION, pattern=VERTEX_LOCATION_PATTERN)
    model: str = Field(default=DEFAULT_VERTEX_MODEL, pattern=MODEL_NAME_PATTERN)
    thinking: str = Field(default=DEFAULT_VERTEX_THINKING, pattern=VERTEX_THINKING_PATTERN)


class ModelConfig(BaseModel):
    # 모델 구현 이름 ("claude-cli" 또는 "vertex"). 기본은 claude CLI
    backend: str = CLAUDE_CLI_BACKEND
    # 이 컴퓨터가 처리하는 모든 저장소의 모든 단계에 쓸 모델 (DESIGN.md 10절 "파이프라인 쪽 설정").
    # 저장소의 `.pipeline.yaml`이 단계별로 적은 값이 앞서고, 없으면 코드의 단계별 기본값이다
    default: str | None = Field(default=None, pattern=MODEL_NAME_PATTERN)
    # Vertex AI 설정. backend가 vertex면 처음부터 이것으로 돌고, claude-cli면 claude가 계정의
    # 사용량 한도에 닿았을 때 한도가 풀릴 때까지 이것으로 돈다. 없으면 넘기지 않는다
    vertex: VertexSettings | None = None
    calls: CallMaxima = CallMaxima()

    @field_validator("backend")
    @classmethod
    def _known_backend(cls, value: str) -> str:
        if value not in KNOWN_BACKENDS:
            known = ", ".join(KNOWN_BACKENDS)
            raise ValueError(f"받을 수 있는 모델 구현이 아님: {value} (가능: {known})")
        return value

    @model_validator(mode="after")
    def _vertex_needs_settings(self) -> "ModelConfig":
        if self.backend == VERTEX_BACKEND and self.vertex is None:
            raise ValueError("backend가 vertex면 model.vertex(project 등)가 있어야 한다")
        return self


class RagConfig(BaseModel):
    """과거 기록 검색의 파이프라인 쪽 설정 (DESIGN.md 6.5, 10절). 모델은
    `app/shared/embed_models_pure.py`의 `EMBED_MODELS`에 판과 해시를 고정한 것만 받는다."""

    embed_model: str = E5_SMALL
    # 이 컴퓨터에서 검색을 쓸지 (`pr-proof rag on|off`, configure가 묻는다). 저장소의
    # `.pipeline.yaml`의 `rag.enabled`보다 먼저 본다: false면 어느 저장소도 검색하지 않는다. 없으면
    # 묻기 전의 설치이고 저장소의 설정을 따른다. true면 입구가 실행 환경을 새로 깔 때 `[rag]`도 깐다
    allowed: bool | None = Field(default=None, strict=True)

    @field_validator("embed_model")
    @classmethod
    def _known(cls, value: str) -> str:
        if value not in EMBED_MODELS:
            known = ", ".join(sorted(EMBED_MODELS))
            raise ValueError(f"받을 수 있는 임베딩 모델이 아님: {value} (가능: {known})")
        return value


class PipelineConfig(BaseModel):
    repos: list[str]  # 처리할 리포 허용 목록 "owner/name"
    redis_url: str = "redis://127.0.0.1:6379/0"
    # bare 캐시, worktree, .venv, SQLite, 검색을 켜면 chroma/와 임베딩 모델(models/)
    data_dir: Path = Path.home() / ".cache" / "pipeline"
    sync: SyncConfig = SyncConfig()
    sandbox: SandboxConfig = SandboxConfig()
    model: ModelConfig = ModelConfig()
    rag: RagConfig = RagConfig()
    # 같이 도는 워커 프로세스 수. PR 하나의 작업은 한 번에 하나만 돈다 (DESIGN 4.15)
    workers: int = Field(default=4, ge=1)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pipeline.db"


def config_dir() -> Path:
    return Path(os.environ.get(CONFIG_DIR_ENV, DEFAULT_CONFIG_DIR)).expanduser()


def load_config(directory: Path | None = None) -> PipelineConfig:
    path = (directory or config_dir()) / "config.yaml"
    if not path.is_file():
        raise ConfigError(f"설정 파일이 없다: {path}")
    return PipelineConfig.model_validate(yaml.safe_load(path.read_text()) or {})


def read_secret(name: str, directory: Path | None = None) -> str:
    """비밀값 파일을 읽는다. 그룹·다른 사용자가 읽을 수 있으면 거부한다."""
    path = (directory or config_dir()) / name
    if not path.is_file():
        raise ConfigError(f"비밀값 파일이 없다: {path}")
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ConfigError(f"비밀값 파일 권한이 넓다 (chmod 600 필요): {path}")
    value = path.read_text().strip()
    if not value:
        raise ConfigError(f"비밀값 파일이 비어 있다: {path}")
    return value
