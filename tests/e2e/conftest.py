"""E2E 공용. 모델이 필요한 테스트는 `PR_PROOF_REAL_MODEL=1`일 때만 돈다(`needs_model`). 그 값이
없으면 모델을 부르는 순간 테스트가 실패한다. `PR_PROOF_BACKEND=vertex`면 Vertex AI를 쓰고
(`PR_PROOF_VERTEX_PROJECT`, `PR_PROOF_VERTEX_LOCATION`, `PR_PROOF_VERTEX_MODEL`),
`PR_PROOF_MODEL_MEMO`가 있으면 호출을 그 파일에 남기고 같은 입력의 도구 없는 호출은 저장한 답을
다시 쓴다(`model_memo.py`)."""

import os
from pathlib import Path

import pytest

from app.shared.config import VertexSettings
from app.shared.model_names_pure import DEFAULT_VERTEX_LOCATION, VERTEX_BACKEND
from app.worker.evaluation.evaluation import MODEL_MEMO_ENV, REAL_MODEL_ENV
from app.worker.model import backends
from app.worker.model.claude import claude_cli
from app.worker.model.vertex import vertex_client
from app.worker.model.vertex.vertex_backend import VertexBackend

from .model_memo import Memo


def model_allowed() -> bool:
    return os.environ.get(REAL_MODEL_ENV) == "1"


def needs_model() -> None:
    if not model_allowed():
        pytest.skip(f"모델을 부르는 테스트 ({REAL_MODEL_ENV}=1)")


def _refuse(*args, **kwargs):
    pytest.fail(f"{REAL_MODEL_ENV}=1 없이 모델을 불렀다")


@pytest.fixture(autouse=True)
def model_calls(monkeypatch, request) -> None:
    if not model_allowed():
        monkeypatch.setattr(claude_cli, "run_structured", _refuse)
        monkeypatch.setattr(claude_cli, "run_claude", _refuse)
        monkeypatch.setattr(vertex_client.VertexClient, "__call__", _refuse)
        return
    if os.environ.get("PR_PROOF_BACKEND") == VERTEX_BACKEND:
        settings = VertexSettings(
            project=os.environ["PR_PROOF_VERTEX_PROJECT"],
            location=os.environ.get("PR_PROOF_VERTEX_LOCATION", DEFAULT_VERTEX_LOCATION),
        )
        model_override = os.environ.get("PR_PROOF_VERTEX_MODEL") or settings.model
        monkeypatch.setattr(
            backends,
            "default_backend",
            lambda: VertexBackend(settings=settings, model_override=model_override),
        )
        return
    if memo_path := os.environ.get(MODEL_MEMO_ENV):
        memo = Memo(Path(memo_path))
        test = lambda: request.node.nodeid  # noqa: E731
        monkeypatch.setattr(claude_cli, "run_structured",
                            memo.structured(claude_cli.run_structured, test))  # fmt: skip
        monkeypatch.setattr(claude_cli, "run_claude", memo.fix(claude_cli.run_claude, test))
