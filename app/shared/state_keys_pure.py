"""웹과 워커가 같이 쓰는 Redis 키 형식과 큐의 값. 읽기·쓰기 코드는 각자 자기 쪽에 둔다."""

from typing import Final

QUEUE_NAME: Final = "pipeline"
PREFIX: Final = "pipeline"

DELIVERY_TTL_SECONDS: Final = 24 * 60 * 60  # GitHub 재전송 웹훅을 건너뛰는 기간
WORKER_FUNCTION: Final = "app.worker.main.handle"
# 환경 오류는 워커가 예외를 올려 이 간격으로 다시 시도한다. 상한이 있어 무한 반복하지 않는다
RETRY_INTERVALS: Final = (60, 300, 900)
JOB_TIMEOUT_SECONDS: Final = 30 * 60  # 큐의 작업 하나. 검사는 묶음마다 작업 하나다 (5.6)
JOB_TTL_SECONDS: Final = 6 * 60 * 60  # 워커가 죽어 키를 못 지워도 이 시간 뒤 다시 등록할 수 있다


# PR이 닫혔다는 최신 head 표시. 어떤 커밋 SHA와도 같지 않아서, 그 PR의 돌고 있는 작업이 자기를 낡은
# 작업으로 보고 멈춘다
CLOSED_HEAD: Final = "closed"


def latest_head(repo: str, pr_number: int) -> str:
    """PR의 최신 head SHA. 웹이 쓰고 워커가 낡은 작업인지 확인할 때 읽는다."""
    return f"{PREFIX}:latest_head:{repo}#{pr_number}"


def job(dedup_key: str) -> str:
    """대기·실행 중인 작업 표시. 웹이 등록할 때 만들고 워커가 끝나면 지운다."""
    return f"{PREFIX}:job:{dedup_key}"


def pr_turn(repo: str, pr_number: int) -> str:
    """지금 이 PR의 작업을 돌리는 워커의 표시. 한 PR의 작업은 한 번에 하나만 돈다."""
    return f"{PREFIX}:turn:{repo}#{pr_number}"


def ahead(repo: str, pr_number: int) -> str:
    """앞 PR이 머지된 것으로 보고 미리 처리한 상태의 JSON (DESIGN 4.15)."""
    return f"{PREFIX}:ahead:{repo}#{pr_number}"


def open_prs(repo: str) -> str:
    """지난 동기화가 본 열린 PR 번호의 JSON. 다음 동기화가 사라진 PR을 알아낸다."""
    return f"{PREFIX}:open_prs:{repo}"


def delivery(delivery_id: str) -> str:
    """처리한 웹훅 delivery ID."""
    return f"{PREFIX}:delivery:{delivery_id}"
