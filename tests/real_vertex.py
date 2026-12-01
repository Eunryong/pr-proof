"""실제 모델을 부르는 테스트가 쓰는 Vertex AI 구현.

테스트는 모두 빈 설정 폴더로 돈다(`conftest.isolated_config_dir`). 실제로 부를 때만 운영자의 설정
폴더(`~/.config/pipeline`)에서 자격 증명 파일 하나와 프로젝트를 읽는다. 다른 비밀값은 읽지 않는다.
프로젝트·지역·모델은 `PR_PROOF_VERTEX_PROJECT`·`PR_PROOF_VERTEX_LOCATION`·`PR_PROOF_VERTEX_MODEL`이
있으면 그것을 쓴다.
"""

import os
from typing import Final

from app.shared import config
from app.worker.model.vertex.vertex_backend import VertexBackend
from app.worker.model.vertex.vertex_client import TokenSource, VertexClient

PROJECT_ENV: Final = "PR_PROOF_VERTEX_PROJECT"
LOCATION_ENV: Final = "PR_PROOF_VERTEX_LOCATION"
MODEL_ENV: Final = "PR_PROOF_VERTEX_MODEL"


def settings() -> config.VertexSettings:
    configured = config.load_config(config.DEFAULT_CONFIG_DIR).model.vertex
    if not os.environ.get(PROJECT_ENV) and configured is None:
        raise RuntimeError(f"{PROJECT_ENV}도 운영자 설정의 model.vertex도 없다")
    base = configured or config.VertexSettings(project=os.environ[PROJECT_ENV])
    given = {
        field: os.environ[env]
        for field, env in (("project", PROJECT_ENV), ("location", LOCATION_ENV),
                           ("model", MODEL_ENV))
        if os.environ.get(env)
    }  # fmt: skip
    return config.VertexSettings(**{**base.model_dump(), **given})


def backend(*, override_model: bool = True) -> VertexBackend:
    """운영자의 자격 증명으로 부르는 Vertex 구현. override_model이면 단계가 고른 모델 이름(sonnet
    등) 대신 설정의 Gemini 모델로 부른다."""
    chosen = settings()
    tokens = TokenSource(
        lambda: config.read_secret(config.VERTEX_CREDENTIALS, config.DEFAULT_CONFIG_DIR)
    )
    return VertexBackend(
        settings=chosen,
        model_override=chosen.model if override_model else None,
        client=VertexClient(chosen, tokens),
    )
