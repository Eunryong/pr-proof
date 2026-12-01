"""E2E 공용. 모델이 필요한 테스트는 `PR_PROOF_REAL_MODEL=1`일 때만 돈다(`needs_model`). 그 값이
없으면 모델을 부르는 순간 테스트가 실패한다. 부르는 모델은 Vertex AI의 Gemini다
(`tests/real_vertex.py`: 운영자의 자격 증명과 `model.vertex`). claude CLI는 부르지 않는다.
`PR_PROOF_MODEL_MEMO`가 있으면 호출을 그 파일에 남기고 같은 입력의 도구 없는 호출은 저장한 답을
다시 쓴다(`model_memo.py`)."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.worker.evaluation.evaluation import MODEL_MEMO_ENV, REAL_MODEL_ENV
from app.worker.model import backends
from app.worker.model.claude import claude_cli
from app.worker.model.model_backend import AskModel
from app.worker.model.vertex import vertex_client
from app.worker.model.vertex.vertex_backend import VertexBackend

from .. import real_vertex
from .model_memo import Memo


def model_allowed() -> bool:
    return os.environ.get(REAL_MODEL_ENV) == "1"


def needs_model() -> None:
    if not model_allowed():
        pytest.skip(f"모델을 부르는 테스트 ({REAL_MODEL_ENV}=1)")


def _refuse(*args, **kwargs):
    pytest.fail(f"{REAL_MODEL_ENV}=1 없이 모델을 불렀다")


def _refuse_claude(*args, **kwargs):
    pytest.fail("e2e는 claude CLI를 부르지 않는다 (Vertex AI만)")


def _memo_reading(reading, memo: Memo, test):  # noqa: ANN001, ANN202
    """읽기 도구로 묻는 판단도 도구 없는 물음처럼 같은 입력의 답을 다시 쓴다."""

    @contextmanager
    def wrapped(worktree: Path) -> Iterator[AskModel]:
        with reading(worktree) as ask_in_folder:
            yield memo.structured(ask_in_folder, test)

    return wrapped


@pytest.fixture(autouse=True)
def model_calls(monkeypatch, request) -> None:
    monkeypatch.setattr(claude_cli, "run_structured", _refuse_claude)
    monkeypatch.setattr(claude_cli, "run_claude", _refuse_claude)
    if not model_allowed():
        monkeypatch.setattr(vertex_client.VertexClient, "__call__", _refuse)
        return
    memo = Memo(Path(path)) if (path := os.environ.get(MODEL_MEMO_ENV)) else None
    test = lambda: request.node.nodeid  # noqa: E731

    def make() -> VertexBackend:
        made = real_vertex.backend()
        if memo is not None:
            made.ask = memo.structured(made.ask, test)  # type: ignore[method-assign]
            made.fix = memo.fix(made.fix, test)  # type: ignore[method-assign]
            made.reading = _memo_reading(made.reading, memo, test)  # type: ignore[method-assign]
        return made

    monkeypatch.setattr(backends, "default_backend", make)
