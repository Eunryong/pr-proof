"""워커 작업이 쓰는 의존 객체."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial

from redis import Redis
from rq import Queue, Retry

from app.shared import config, server, state_keys_pure
from app.shared.job_pure import PRJob
from app.worker.config.repo_config_pure import ForcedModel
from app.worker.git.github import GitHub
from app.worker.model import backends, usage_fallback
from app.worker.model.model_backend import ModelBackend
from app.worker.store.state import Store


def _to_front(queue: Queue, job: PRJob) -> None:
    """대기 중인 같은 작업을 맨 앞으로 옮긴다. 이미 돌고 있으면 그대로 둔다."""
    for queued in queue.jobs:
        if PRJob.model_validate_json(queued.args[0]).dedup_key == job.dedup_key:
            if queue.connection.lrem(queue.key, 1, queued.id):
                queue.push_job_id(queued.id, at_front=True)
            return


def push_next(redis: Redis, job: PRJob, *, held: bool, wait_s: int = 0, front: bool = True) -> None:
    """이어서 할 작업을 큐의 맨 앞에 넣는다. 한 PR의 검사가 끝난 뒤 다음 PR로 간다. front가
    아니면 맨 뒤에 넣는다(앞 PR이 머지된 것으로 보고 미리 하는 검사, 4.15). held는 이
    작업의 키를 지금 작업이 쥐고 있는지다. 아니면 이미 대기 중인 같은 작업은 다시 넣지 않고 맨
    앞으로만 옮긴다. wait_s를 주면 그만큼 뒤에 큐에 들어간다."""
    key = state_keys_pure.job(job.dedup_key)
    queue = Queue(state_keys_pure.QUEUE_NAME, connection=redis)
    if not redis.set(key, "1", nx=not held, ex=state_keys_pure.JOB_TTL_SECONDS):
        if front:
            _to_front(queue, job)
        return
    intervals = list(state_keys_pure.RETRY_INTERVALS)
    options = {
        "retry": Retry(max=len(intervals), interval=intervals),
        "job_timeout": state_keys_pure.JOB_TIMEOUT_SECONDS, "at_front": front,
    }  # fmt: skip
    work = (state_keys_pure.WORKER_FUNCTION, job.model_dump_json())
    if wait_s:
        queue.enqueue_in(timedelta(seconds=wait_s), *work, **options)
    else:
        queue.enqueue(*work, **options)


@dataclass
class Deps:
    store: Store
    github: GitHub
    settings: config.PipelineConfig
    # 모델 구현 (`app/worker/model/model_backend.py`). 호출하는 쪽은 이것만 안다
    backend: ModelBackend = field(default_factory=lambda: backends.default_backend())
    # 검사의 다음 묶음을 큐에 넣는 함수. 없으면 한 작업에서 끝까지 돈다
    push_next: Callable[..., None] | None = None

    @classmethod
    def from_config(cls) -> "Deps":
        settings = config.load_config()
        redis = Redis.from_url(settings.redis_url)
        github = GitHub(server=server.current(settings.data_dir))
        backend, fallen = usage_fallback.active(
            settings.model, settings.data_dir, backends.from_config(settings.model)
        )
        if fallen and settings.model.vertex is not None:
            # 모든 단계를 Vertex 모델의 이름으로 돌려, 저장한 답의 키에 실제로 답한 모델이
            # 들어가게 한다
            forced = ForcedModel(settings.model.vertex.model)
            settings = settings.model_copy(
                update={"model": settings.model.model_copy(update={"default": forced})}
            )
        return cls(
            Store(settings.db_path, redis), github, settings, backend, partial(push_next, redis)
        )
