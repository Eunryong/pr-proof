"""환경의 이력을 모델이 읽을 글로 만든다 (DESIGN 4.5 "환경의 이력"). 계산만 한다."""

from collections.abc import Sequence
from typing import Final

from app.shared.db_pure import EnvHistoryEntry

HISTORY_DIR: Final = "pr-proof-history"  # 모델이 읽는 폴더 안의 자리. 저장소의 것이 아니다


def files(entries: Sequence[EnvHistoryEntry]) -> dict[str, str]:
    """파일 이름 → 글. INDEX.md는 한 줄에 하나씩이고, 자세한 것은 번호의 파일에 있다."""
    out = {"INDEX.md": "".join(f"- {_name(e)}: {_head(e)}\n" for e in entries)}
    for e in entries:
        answer = f"\n그때의 답:\n{e.answer_json}\n" if e.answer_json else ""
        detail = f"\n결과:\n{e.detail}\n" if e.detail else ""
        out[_name(e)] = f"{_head(e)}\n{answer}{detail}"
    return out


def _name(entry: EnvHistoryEntry) -> str:
    return f"{entry.id:05}.md"


def _head(entry: EnvHistoryEntry) -> str:
    where = "base" if entry.pr_number is None else f"PR #{entry.pr_number}"
    summary = " ".join(entry.summary.split())
    return f"{entry.created_at:%Y-%m-%d} {where} 커밋 {entry.commit_sha[:12]}: {summary}"
