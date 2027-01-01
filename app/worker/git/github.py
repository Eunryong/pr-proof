"""GitHub 쓰기 (gh CLI): PR 코멘트 하나를 달고 진행하면서 고치고, 커밋에 검사 상태를 단다."""

import json
import logging
import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, cast, get_args

from app.shared import config, github_auth
from app.shared.comment_pure import COMMENT_MARKER, REPLY_MARKER, result_marker
from app.shared.feedback_pure import FEEDBACK_MARKER
from app.shared.other_server_pure import Server
from app.worker.git import git_pure
from app.worker.git.git_pure import CommitState, CommitStatus, Linked
from app.worker.git.lanes_pure import OpenPull
from app.worker.git.stack_pure import MergedPull

GH_TIMEOUT: Final = 60
_ENV_PASSTHROUGH: Final = ("PATH", "HOME", "GH_CONFIG_DIR")
_FULL_SHA: Final = re.compile(r"[0-9a-f]{40}")
# 머지 화면에 보이는 이름. 같은 이름의 새 상태가 앞의 것을 덮는다
STATUS_CONTEXT: Final = "pr-proof"
MAX_STATUS_CHARS: Final = 140  # GitHub이 받는 커밋 상태의 설명 길이
# 다시 시도해도 같은 실패: 토큰에 권한이 없음, 저장소나 커밋이 없음, 한 커밋의 상태 수 상한
_STATUS_REFUSED: Final = ("Resource not accessible", "404", "422")

log = logging.getLogger(__name__)

GhRunner = Callable[[list[str], str | None], str]


@dataclass(frozen=True)
class PullRefs:
    head_sha: str
    base_sha: str
    open: bool
    head_ref: str = ""  # PR 브랜치 이름. 제안 PR의 base가 된다
    head_repo: str = ""  # PR 브랜치가 있는 리포. 원본 리포와 다르면 포크 PR
    # PR 작성자와 저장소의 관계, 로그인 이름. 워커가 체크아웃 전에 이 값으로 실행을 정한다 (8.6)
    author_association: str = ""
    author_login: str = ""
    base_ref: str = ""  # PR이 들어갈 브랜치 이름
    merged: bool = False
    created_at: str = ""  # PR을 연 시각 (ISO 8601, UTC)


@dataclass(frozen=True)
class PullText:
    title: str
    body: str
    branch: str


@dataclass(frozen=True)
class IssueComment:
    login: str
    association: str
    body: str
    pr_number: int | None  # 이 저장소의 어느 PR(이슈)에 달렸는지. 알 수 없으면 None


@dataclass(frozen=True)
class ReviewComment:
    path: str
    line: int  # 수정안 PR의 새 쪽(RIGHT) 줄 번호
    body: str


@dataclass(frozen=True)
class PullStatus:
    open: bool
    merged: bool
    merge_commit: str | None


@dataclass(frozen=True)
class ThreadComment:
    """리뷰 스레드의 코멘트 하나. id는 REST의 코멘트 id(GraphQL의 databaseId)다."""

    id: int
    login: str
    association: str
    body: str
    original_commit: str = ""  # 코멘트를 처음 단 커밋. original_line이 이 커밋 기준이다


@dataclass(frozen=True)
class ReviewThread:
    """줄 리뷰 코멘트의 스레드. comments의 첫 코멘트가 스레드를 연 글이다."""

    id: str  # GraphQL 노드 id. 해결됨으로 바꿀 때 쓴다
    resolved: bool
    outdated: bool
    path: str
    line: int | None  # 코드가 바뀌어 줄을 잃은 스레드는 None
    comments: tuple[ThreadComment, ...]
    original_line: int | None = None  # 첫 코멘트의 original_commit 기준 줄. 낡아도 남는다


@dataclass(frozen=True)
class ReviewBody:
    """리뷰의 본문 (줄 코멘트와 따로 단 글)."""

    id: int
    login: str
    association: str
    body: str


@dataclass(frozen=True)
class ResultComment:
    """이 계정이 단 결과 코멘트. marker는 그 첫 줄(표시)이다."""

    id: int
    marker: str


@dataclass(frozen=True)
class PullComment:
    """PR의 일반 코멘트."""

    id: int
    login: str
    association: str
    body: str


# 스레드는 100개, 스레드마다 코멘트는 50개까지 읽는다
THREADS_QUERY: Final = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 50) {
            nodes { databaseId author { login } authorAssociation body originalCommit { oid } }
          }
        }
      }
    }
  }
}
"""
# PR이 닫겠다고 한 이슈 (본문의 `Closes #N`·`Fixes #N`과 PR 화면에서 연결한 것을 GitHub이 모은다).
# 이슈는 10개, 이슈마다 댓글은 최근 50개까지 읽는다 (`git_pure`의 상한)
CLOSING_ISSUES_QUERY: Final = f"""
query($owner: String!, $name: String!, $number: Int!) {{
  repository(owner: $owner, name: $name) {{
    pullRequest(number: $number) {{
      closingIssuesReferences(first: {git_pure.MAX_FETCHED_ISSUES}) {{
        totalCount
        nodes {{
          __typename number title body repository {{ nameWithOwner }}
          comments(last: {git_pure.MAX_FETCHED_COMMENTS}) {{
            totalCount nodes {{ authorAssociation body }}
          }}
        }}
      }}
    }}
  }}
}}
"""
RESOLVE_MUTATION: Final = """
mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { id isResolved } }
}
"""
# Copilot 리뷰의 스레드는 해결한 사유를 같이 받는다 (화면의 Addressed / Won't fix / Incorrect)
RESOLVE_WITH_REASON_MUTATION: Final = """
mutation($id: ID!, $reason: PullRequestReviewThreadResolutionReason!) {
  resolveReviewThread(input: {threadId: $id, resolutionReason: $reason}) {
    thread { id isResolved resolutionReason }
  }
}
"""

# 브랜치가 이미 없을 때 GitHub이 돌려주는 실패
_BRANCH_GONE: Final = ("Not Found", "404", "422", "Reference does not exist")


class GitHubError(RuntimeError):
    """gh 호출 실패. 로그인 만료·네트워크 문제일 수 있어 환경 오류로 다룬다."""


def run_gh(args: list[str], stdin: str | None = None) -> str:
    """gh를 최소 환경으로 부른다. 토큰 방식이면 토큰을 이 프로세스에만 넘긴다(`github_auth`)."""
    try:
        env = github_auth.gh_env(_ENV_PASSTHROUGH)
    except config.ConfigError as e:
        raise GitHubError(f"GitHub 토큰을 읽지 못함: {e}") from e
    try:
        proc = subprocess.run(
            ["gh", *args],
            input=stdin,
            capture_output=True,
            text=True,
            env=env,
            timeout=GH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitHubError(f"gh 실행 실패: {e}") from e
    if proc.returncode != 0:
        detail = github_auth.failure_detail(proc.stderr, proc.stdout, proc.returncode, env)
        raise GitHubError(f"gh {' '.join(args[:2])} 실패: {detail}")
    return proc.stdout


class GitHub:
    def __init__(self, runner: GhRunner = run_gh, server: Server | None = None) -> None:
        """server는 결과 코멘트의 표시에 싣는 이 서버의 id와 판이다. 없으면 서버 정보가 없는 표시만
        단다(다른 서버에게는 주인을 모르는 코멘트로 보인다)."""
        self._run = runner
        self._login: str | None = None
        self._statuses: dict[tuple[str, str], CommitStatus] = {}
        self.server = server

    def login(self) -> str:
        if self._login is None:
            self._login = self._run(["api", "user", "--jq", ".login"], None).strip()
        return self._login

    def pr_refs(self, repo: str, pr_number: int) -> PullRefs:
        """PR의 지금 head·base SHA, 열림 여부, 작성자. 조회 한 번에서 같이 읽는다."""
        jq = (
            '[.head.sha, .base.sha, .state, .head.ref, (.head.repo.full_name // ""), '
            '(.author_association // ""), (.user.login // ""), '
            '(.base.ref // ""), (.merged // false), (.created_at // "")] | @tsv'
        )
        out = self._run(["api", f"repos/{repo}/pulls/{pr_number}", "--jq", jq], None)
        fields = (out.rstrip("\n").split("\t") + [""] * 10)[:10]
        head, base, state, head_ref, head_repo, association, login, base_ref, merged, at = fields
        # 응답을 읽지 못한 것도 조회 실패다. 빈 head로 판단하거나 안내를 달지 않는다 (8.6)
        if not (_FULL_SHA.fullmatch(head) and _FULL_SHA.fullmatch(base)):
            raise GitHubError(f"PR 조회 응답을 읽지 못함: {repo}#{pr_number}")
        return PullRefs(
            head_sha=head, base_sha=base, open=state == "open", head_ref=head_ref,
            head_repo=head_repo, author_association=association, author_login=login,
            base_ref=base_ref, merged=merged == "true", created_at=at,
        )  # fmt: skip

    def open_prs(self, repo: str) -> list[OpenPull]:
        """열린 PR 전부. 갈래를 나누는 데 쓴다 (4.15)."""
        jq = (
            ".[] | [.number, .head.sha, .base.sha, .head.ref, .base.ref, "
            '(.author_association // ""), (.user.login // "")] | @tsv'
        )
        out = self._run(
            ["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100", "--jq", jq], None
        )
        rows = (line.split("\t") for line in out.splitlines() if line)
        return [OpenPull(int(number), *rest) for number, *rest in rows]

    def branch_tip(self, repo: str, branch: str) -> str:
        """브랜치의 지금 끝 커밋. PR 조회의 base 커밋은 PR이 마지막으로 바뀐 때의 것이다."""
        path = f"repos/{repo}/git/ref/heads/{branch}"
        return self._run(["api", path, "--jq", ".object.sha"], None).strip()

    def merged_pulls(self, repo: str, *, head: str = "", base: str = "") -> list[MergedPull]:
        """브랜치 head를 머지한 PR이나 브랜치 base에 머지된 PR (오래된 것부터 100개까지)."""
        owner = repo.partition("/")[0]
        args = ["api", "--method", "GET", f"repos/{repo}/pulls", "-f", "state=closed",
                "-f", "sort=created", "-f", "direction=asc", "-f", "per_page=100"]  # fmt: skip
        args += ["-f", f"head={owner}:{head}"] if head else ["-f", f"base={base}"]
        jq = ".[] | select(.merged_at != null) | [.number, .base.ref, .merged_at] | @tsv"
        rows = (line.split("\t") for line in self._run([*args, "--jq", jq], None).splitlines())
        return [MergedPull(int(number), ref, at) for number, ref, at in rows]

    def pr_text(self, repo: str, pr_number: int) -> PullText:
        """PR의 제목·본문·브랜치 이름 (4.5 PR 사실). 작성자가 쓴 믿지 않는 글이다.

        가드레일(8.6)이 작업을 들인 뒤 PR 단위 확인만 부른다. 가드레일의 조회(`pr_refs`)는 이 글을
        읽지 않는다.
        """
        jq = '{title: (.title // ""), body: (.body // ""), branch: (.head.ref // "")} | @json'
        out = self._run(["api", f"repos/{repo}/pulls/{pr_number}", "--jq", jq], None)
        try:
            item = json.loads(out)
            return PullText(str(item["title"]), str(item["body"]), str(item["branch"]))
        except (ValueError, KeyError, TypeError) as e:
            raise GitHubError(f"PR 글 조회 응답을 읽지 못함: {repo}#{pr_number}") from e

    def linked_issues(self, repo: str, pr_number: int) -> Linked:
        """PR이 닫겠다고 한 이슈와 그 제목·본문·최근 댓글 (GraphQL `closingIssuesReferences`).
        모두 믿지 않는 글이다. 가드레일(8.6)이 작업을 들인 뒤 이슈 확인만 부른다."""
        owner, _, name = repo.partition("/")
        out = self._run(
            ["api", "graphql", "-f", f"query={CLOSING_ISSUES_QUERY}", "-F", f"owner={owner}",
             "-F", f"name={name}", "-F", f"number={pr_number}"],
            None,
        )  # fmt: skip
        try:
            data = json.loads(out)
            if not isinstance(data, dict):
                raise ValueError("응답이 객체가 아님")
            return git_pure.parse_closing_issues(data)
        except ValueError as e:
            raise GitHubError(f"연결된 이슈 조회 응답을 읽지 못함: {repo}#{pr_number}: {e}") from e

    def issue_comment(self, repo: str, comment_id: int) -> IssueComment:
        """코멘트 하나의 지금 작성자, 관계, 본문, 달린 PR. 승인자 확인에 쓴다 (8.6)."""
        jq = (
            '{login: (.user.login // ""), association: (.author_association // ""), '
            'issue_url: (.issue_url // ""), body: (.body // "")} | @json'
        )
        out = self._run(["api", f"repos/{repo}/issues/comments/{comment_id}", "--jq", jq], None)
        try:
            item = json.loads(out)
            url = str(item["issue_url"])
            prefix = f"/repos/{repo.lower()}/issues/"
            number = url.rsplit("/", 1)[1]
            pr_number = int(number) if prefix in url.lower() and number.isdigit() else None
            return IssueComment(
                login=str(item["login"]), association=str(item["association"]),
                body=str(item["body"]), pr_number=pr_number,
            )  # fmt: skip
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise GitHubError(f"코멘트 조회 응답을 읽지 못함: {comment_id}") from e

    # --- 제안 PR (DESIGN.md F10) ---

    def identity(self) -> tuple[str, str]:
        """제안 커밋의 작성자: 로그인한 계정 이름과 GitHub noreply 주소.

        개인 메일 주소를 쓰지 않는다.
        """
        out = self._run(["api", "user", "--jq", "[.id, .login] | @tsv"], None)
        user_id, login = out.strip().split("\t")
        return login, f"{user_id}+{login}@users.noreply.github.com"

    def open_pr_for_branch(self, repo: str, branch: str) -> int | None:
        owner = repo.split("/")[0]
        out = self._run(
            ["api", f"repos/{repo}/pulls?state=open&head={owner}:{branch}",
             "--jq", ".[0].number // empty"],
            None,
        )  # fmt: skip
        return int(out.strip()) if out.strip() else None

    def create_pr(self, repo: str, base: str, head: str, title: str, body: str) -> int:
        payload = json.dumps({"title": title, "head": head, "base": base, "body": body})
        out = self._run(
            ["api", "-X", "POST", f"repos/{repo}/pulls", "--input", "-", "--jq", ".number"],
            payload,
        )
        return int(out.strip())

    def update_pr(self, repo: str, number: int, title: str, body: str) -> None:
        payload = json.dumps({"title": title, "body": body})
        self._run(
            ["api", "-X", "PATCH", f"repos/{repo}/pulls/{number}", "--input", "-",
             "--jq", ".number"],
            payload,
        )  # fmt: skip

    def has_review(self, repo: str, number: int, marker: str) -> bool:
        """이 계정이 단, marker가 든 리뷰가 그 PR에 있는지. 저장한 기록이 아니라 GitHub을 본다."""
        jq = f'.[] | select(.body | contains("{marker}")) | [.id, .user.login] | @tsv'
        out = self._run(
            ["api", "--paginate", f"repos/{repo}/pulls/{number}/reviews", "--jq", jq], None
        )
        me = self.login()
        return any(line.partition("\t")[2] == me for line in out.splitlines())

    def create_review(
        self, repo: str, number: int, body: str, comments: Sequence[ReviewComment]
    ) -> int:
        """줄 리뷰 코멘트를 리뷰 하나로 한 번에 단다 (DESIGN.md 4.9). 줄은 PR의 새 쪽 줄 번호다."""
        payload = json.dumps({
            "body": body, "event": "COMMENT",
            "comments": [{"path": c.path, "line": c.line, "side": "RIGHT", "body": c.body}
                         for c in comments],
        })  # fmt: skip
        out = self._run(
            ["api", "-X", "POST", f"repos/{repo}/pulls/{number}/reviews", "--input", "-",
             "--jq", ".id"],
            payload,
        )  # fmt: skip
        return int(out.strip())

    def pull_status(self, repo: str, number: int) -> PullStatus:
        jq = '[.state, .merged, (.merge_commit_sha // "")] | @tsv'
        out = self._run(["api", f"repos/{repo}/pulls/{number}", "--jq", jq], None)
        state, merged, commit = (out.rstrip("\n").split("\t") + [""])[:3]
        return PullStatus(
            open=state == "open", merged=merged == "true", merge_commit=commit or None
        )

    def close_pr(self, repo: str, number: int, reason: str) -> None:
        """이유를 코멘트로 남기고 닫는다."""
        payload = json.dumps({"body": f"{REPLY_MARKER}\n{reason}"})
        self._run(
            ["api", f"repos/{repo}/issues/{number}/comments", "--input", "-", "--jq", ".id"],
            payload,
        )
        self._run(
            ["api", "-X", "PATCH", f"repos/{repo}/pulls/{number}", "--input", "-",
             "--jq", ".number"],
            json.dumps({"state": "closed"}),
        )  # fmt: skip

    def delete_branch(self, repo: str, branch: str) -> None:
        """파이프라인 브랜치를 지운다. 이미 없으면 넘어간다."""
        try:
            self._run(["api", "-X", "DELETE", f"repos/{repo}/git/refs/heads/{branch}"], None)
        except GitHubError as e:
            if not any(code in str(e) for code in _BRANCH_GONE):
                raise

    def reply(self, repo: str, pr_number: int, body: str) -> int:
        """명령에 답하는 새 코멘트. 결과 코멘트와 따로 단다."""
        payload = json.dumps({"body": f"{REPLY_MARKER}\n{body}"})
        out = self._run(
            ["api", f"repos/{repo}/issues/{pr_number}/comments", "--input", "-", "--jq", ".id"],
            payload,
        )
        return int(out.strip())

    # --- PR 코멘트 (Copilot 리뷰, 사람의 리뷰) ---

    def review_threads(self, repo: str, pr_number: int) -> list[ReviewThread]:
        """줄 리뷰 코멘트의 스레드 (GraphQL). 해결됨·낡음 표시와 스레드의 코멘트를 같이 읽는다."""
        owner, _, name = repo.partition("/")
        out = self._run(
            ["api", "graphql", "-f", f"query={THREADS_QUERY}", "-F", f"owner={owner}",
             "-F", f"name={name}", "-F", f"number={pr_number}"],
            None,
        )  # fmt: skip
        try:
            data = json.loads(out)
            if data.get("errors"):
                raise GitHubError(f"스레드 조회 실패: {repo}#{pr_number}: {data['errors']}")
            nodes = data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
            return [
                ReviewThread(
                    id=str(node["id"]),
                    resolved=bool(node["isResolved"]),
                    outdated=bool(node["isOutdated"]),
                    path=node.get("path") or "",
                    line=node.get("line"),
                    original_line=node.get("originalLine"),
                    comments=tuple(
                        ThreadComment(
                            id=int(c["databaseId"]),
                            login=(c.get("author") or {}).get("login") or "",
                            association=c.get("authorAssociation") or "",
                            body=c.get("body") or "",
                            original_commit=(c.get("originalCommit") or {}).get("oid") or "",
                        )
                        for c in node["comments"]["nodes"]
                    ),
                )
                for node in nodes
            ]
        except (ValueError, KeyError, TypeError) as e:
            raise GitHubError(f"스레드 조회 응답을 읽지 못함: {repo}#{pr_number}") from e

    def reviews(self, repo: str, pr_number: int) -> list[ReviewBody]:
        """리뷰 본문. 본문이 빈 리뷰(줄 코멘트만 단 것)는 뺀다."""
        keep = 'select((.body // "") != "")'
        return [
            ReviewBody(**fields)
            for fields in self._rest_comments(repo, f"pulls/{pr_number}/reviews", keep)
        ]

    def issue_comments(self, repo: str, pr_number: int) -> list[PullComment]:
        """PR의 일반 코멘트."""
        return [
            PullComment(**fields)
            for fields in self._rest_comments(repo, f"issues/{pr_number}/comments", "select(true)")
        ]

    def _rest_comments(self, repo: str, path: str, keep: str) -> list[dict[str, object]]:
        jq = (
            f'.[] | {keep} | {{id, login: (.user.login // ""), '
            'association: (.author_association // ""), body: (.body // "")} | @json'
        )
        out = self._run(["api", "--paginate", f"repos/{repo}/{path}", "--jq", jq], None)
        try:
            return [json.loads(line) for line in out.splitlines() if line.strip()]
        except ValueError as e:
            raise GitHubError(f"코멘트 조회 응답을 읽지 못함: {repo}/{path}") from e

    def reply_to_review_comment(self, repo: str, pr_number: int, comment_id: int, body: str) -> int:
        """줄 리뷰 코멘트의 스레드에 답글을 단다. 본문 앞에 파이프라인 표시를 붙인다."""
        payload = json.dumps({"body": f"{FEEDBACK_MARKER}\n{body}"})
        out = self._run(
            ["api", "-X", "POST", f"repos/{repo}/pulls/{pr_number}/comments/{comment_id}/replies",
             "--input", "-", "--jq", ".id"],
            payload,
        )  # fmt: skip
        return int(out.strip())

    def feedback_reply(self, repo: str, pr_number: int, body: str) -> int:
        """리뷰 본문과 일반 코멘트에 일반 코멘트로 답한다(둘에는 스레드가 없다)."""
        payload = json.dumps({"body": f"{FEEDBACK_MARKER}\n{body}"})
        out = self._run(
            ["api", f"repos/{repo}/issues/{pr_number}/comments", "--input", "-", "--jq", ".id"],
            payload,
        )
        return int(out.strip())

    def resolve_thread(self, repo: str, thread_id: str, reason: str | None = None) -> None:
        """리뷰 스레드를 해결됨으로 바꾼다 (GraphQL). 이미 해결된 스레드여도 같다(사유는 덮어쓴다).

        reason은 Copilot 리뷰 스레드의 해결 사유다: `ADDRESSED`, `WONT_FIX`, `INVALID`
        (`feedback_pure.resolution_reason`). 사람의 스레드에는 주지 않는다.
        """
        args = ["api", "graphql", "-f", f"query={RESOLVE_MUTATION}", "-f", f"id={thread_id}"]
        if reason is not None:
            args = ["api", "graphql", "-f", f"query={RESOLVE_WITH_REASON_MUTATION}",
                    "-f", f"id={thread_id}", "-f", f"reason={reason}"]  # fmt: skip
        out = self._run(args, None)
        try:
            errors = json.loads(out).get("errors")
        except ValueError as e:
            raise GitHubError(f"스레드 해결 응답을 읽지 못함: {repo} {thread_id}") from e
        if errors:
            raise GitHubError(f"스레드 해결 실패: {repo} {thread_id}: {errors}")

    def result_comment(self, repo: str, pr_number: int) -> ResultComment | None:
        """이 계정이 단, 파이프라인 표시가 있는 마지막 결과 코멘트의 ID와 첫 줄(표시).

        다른 계정의 코멘트는 보지 않는다. 표시는 누구나 흉내 낼 수 있어, 다른 사람의 글이 이 서버를
        양보하게 만들지 못하게 한다.
        """
        jq = (
            f'.[] | select(.body | contains("{COMMENT_MARKER}")) '
            '| [.id, .user.login, (.body | split("\\n") | .[0])] | @tsv'
        )
        out = self._run(
            ["api", "--paginate", f"repos/{repo}/issues/{pr_number}/comments", "--jq", jq], None
        )
        me, last = self.login(), None
        for line in out.splitlines():
            comment_id, author, marker = (line.split("\t") + ["", ""])[:3]
            if author == me:
                last = ResultComment(int(comment_id), marker)
        return last

    def find_comment(self, repo: str, pr_number: int) -> int | None:
        """이 계정이 단, 파이프라인 표시가 있는 코멘트의 ID."""
        found = self.result_comment(repo, pr_number)
        return found.id if found is not None else None

    def marker(self, head_sha: str) -> str:
        """결과 코멘트의 첫 줄: 이 서버의 id와 판, 코멘트가 말하는 커밋을 실은 표시."""
        if self.server is None:
            return COMMENT_MARKER
        return result_marker(self.server.id, self.server.version, head_sha)

    def upsert_comment(
        self,
        repo: str,
        pr_number: int,
        body: str,
        comment_id: int | None,
        *,
        head_sha: str,
        search: bool = True,
        status: CommitStatus | None = None,
    ) -> int:
        """코멘트를 고치거나, 없으면 단다. 본문 앞에 이 서버와 head_sha를 실은 표시를 붙인다.

        search가 False면 comment_id가 없거나 지워졌을 때 GitHub에서 다시 찾지 않고 새로 단다(방금
        `result_comment`로 찾아 본 경우). status는 head_sha에 다는 상태이고 누르면 이 코멘트로 간다.
        """
        comment_id = self._write_comment(repo, pr_number, body, comment_id, head_sha, search)
        if status is not None:
            self.set_status(repo, pr_number, head_sha, status, comment_id)
        return comment_id

    def set_status(
        self, repo: str, pr_number: int, sha: str, status: CommitStatus,
        comment_id: int | None = None,
    ) -> None:  # fmt: skip
        """커밋에 검사 상태를 단다. PR의 머지 화면에 보인다. 이 객체가 방금 단 것과 같으면 다시 달지
        않는다. GitHub이 받지 않는 상태는 로그에만 적고 검사를 이어 간다."""
        if self._statuses.get((repo, sha)) == status:
            return
        url = f"https://github.com/{repo}/pull/{pr_number}"
        payload = {
            "state": status.state, "context": STATUS_CONTEXT,
            "description": status.description[:MAX_STATUS_CHARS],
            "target_url": f"{url}#issuecomment-{comment_id}" if comment_id else url,
        }  # fmt: skip
        try:
            self._run(
                ["api", f"repos/{repo}/statuses/{sha}", "--input", "-", "--jq", ".id"],
                json.dumps(payload),
            )
        except GitHubError as e:
            if not any(text in str(e) for text in _STATUS_REFUSED):
                raise
            log.warning("커밋 상태를 달지 못함 %s#%s %s (토큰에 Commit statuses 쓰기 권한이 "
                        "있는지 확인): %s", repo, pr_number, sha[:7], e)  # fmt: skip
        self._statuses[repo, sha] = status

    def statuses(self, repo: str, sha: str) -> list[CommitStatus]:
        """이 계정이 커밋에 단 검사 상태, 최근 것부터. 읽지 못하면 빈 목록이다."""
        jq = (
            f'.[] | select(.context == "{STATUS_CONTEXT}") '
            '| [.state, .creator.login, (.description // "")] | @tsv'
        )
        try:
            out = self._run(
                ["api", "--paginate", f"repos/{repo}/commits/{sha}/statuses", "--jq", jq], None
            )
        except GitHubError as e:
            if not any(text in str(e) for text in _STATUS_REFUSED):
                raise
            return []
        me, found = self.login(), []
        for line in out.splitlines():
            state, author, text = (line.split("\t") + ["", ""])[:3]
            if author == me and state in get_args(CommitState):
                found.append(CommitStatus(cast(CommitState, state), text))
        if found:  # 다른 워커가 단 것이 이 객체가 단 것보다 새로울 수 있다
            self._statuses[repo, sha] = found[0]
        return found

    def _write_comment(
        self, repo: str, pr_number: int, body: str, comment_id: int | None, head_sha: str,
        search: bool,
    ) -> int:  # fmt: skip
        payload = json.dumps({"body": f"{self.marker(head_sha)}\n{body}"})
        if comment_id is not None and self._patch(repo, comment_id, payload):
            return comment_id
        # 저장한 ID가 없거나 코멘트가 지워졌으면 다시 찾고, 그래도 없으면 새로 단다
        comment_id = self.find_comment(repo, pr_number) if search else None
        if comment_id is not None and self._patch(repo, comment_id, payload):
            return comment_id
        out = self._run(
            ["api", f"repos/{repo}/issues/{pr_number}/comments", "--input", "-", "--jq", ".id"],
            payload,
        )
        return int(out.strip())

    def _patch(self, repo: str, comment_id: int, payload: str) -> bool:
        """코멘트를 고친다. 코멘트가 없으면(404) False, 다른 실패는 GitHubError."""
        try:
            self._run(
                ["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{comment_id}",
                 "--input", "-", "--jq", ".id"],
                payload,
            )  # fmt: skip
        except GitHubError as e:
            if "Not Found" in str(e) or "404" in str(e):
                return False
            raise
        return True
