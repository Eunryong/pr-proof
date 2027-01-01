"""쌓인 PR을 GitHub의 PR 기록에서 읽는다 (docs/DESIGN.md 4.15 "쌓인 PR")."""

from app.worker.git import stack_pure
from app.worker.git.github import GitHub, PullRefs
from app.worker.git.stack_pure import MergedPull


def landed(github: GitHub, repo_name: str, refs: PullRefs) -> MergedPull | None:
    """PR의 대상 브랜치를 이미 다른 곳에 머지한 PR. 없으면 None."""
    of_ref = github.merged_pulls(repo_name, head=refs.base_ref)
    if len(of_ref) != 1:
        return None
    into = github.merged_pulls(repo_name, base=refs.base_ref)
    return stack_pure.landed(of_ref, into, refs.created_at)
