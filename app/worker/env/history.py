"""환경의 이력을 남기고 모델이 읽을 파일로 내놓는다 (DESIGN 4.5 "환경의 이력").

이력은 길어질 수 있어 요청에 넣지 않는다. 모델이 읽는 폴더에 파일로 두고, 모델이 필요한 것을 골라
읽는다. 같은 저장소의 이력만 내놓는다.
"""

import json
import shutil
from collections.abc import Mapping
from pathlib import Path

from app.shared.db_pure import EnvHistoryEntry
from app.worker.env.history_pure import HISTORY_DIR, files
from app.worker.git import repo
from app.worker.store.state import Store


def add(
    store: Store, repo_name: str, *, pr_number: int | None, commit_sha: str, summary: str,
    detail: str = "", answer: Mapping[str, object] | None = None,
) -> None:  # fmt: skip
    store.add_env_history(EnvHistoryEntry(
        repo=repo_name, pr_number=pr_number, commit_sha=commit_sha, summary=summary, detail=detail,
        answer_json=json.dumps(answer, ensure_ascii=False, indent=2) if answer else "",
    ))  # fmt: skip


def lay_out(
    side: Path, store: Store, repo_name: str, *, changes: tuple[str, str] | None = None
) -> int:
    """side(잠깐 만든 worktree)에 이력의 파일을 쓰고 이력의 수를 돌려준다. changes는 PR의 (갈라진
    커밋, head)이고, 있으면 커밋마다의 변경과 전체 diff도 쓴다."""
    entries = store.env_history(repo_name)
    found = files(entries)
    if changes is not None:
        old, new = changes
        found["commits.txt"] = repo.commit_log(side, old, new)
        found["pr.diff"] = repo.tree_diff(side, old, new)
    folder = side / HISTORY_DIR
    if folder.is_symlink() or folder.is_file():  # 저장소에 같은 이름이 있으면 그것을 치운다
        folder.unlink()
    elif folder.exists():
        shutil.rmtree(folder)
    folder.mkdir()
    for name, text in found.items():
        (folder / name).write_text(text, encoding="utf-8")
    repo.track_new(side, [f"{HISTORY_DIR}/{name}" for name in found], ignored=True)
    return len(entries)
