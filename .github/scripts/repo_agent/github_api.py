"""Minimal GitHub REST API client using only the Python standard library."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API error {status}: {message}")
        self.status = status
        self.message = message


class GitHub:
    def __init__(self, token: str, repo: str, api_url: str = "https://api.github.com"):
        self.token = token
        self.repo = repo
        self.api_url = api_url.rstrip("/")

    def request(self, method: str, path: str, body=None, quiet_404: bool = False):
        url = f"{self.api_url}{path}" if path.startswith("/") else path
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "suanova-repo-agent")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                msg = json.loads(raw).get("message", raw)
            except Exception:
                msg = raw
            if quiet_404 and exc.code == 404:
                return None
            raise GitHubError(exc.code, str(msg)) from exc
        except urllib.error.URLError as exc:
            raise GitHubError(0, str(exc.reason)) from exc

    def _paginate(self, path: str, per_page: int = 100, max_pages: int | None = 20):
        items = []
        page = 1
        while max_pages is None or page <= max_pages:
            sep = "&" if "?" in path else "?"
            batch = self.request("GET", f"{path}{sep}per_page={per_page}&page={page}")
            if not batch:
                break
            items.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return items

    def get_permission(self, actor: str) -> str:
        encoded = urllib.parse.quote(actor, safe="")
        data = self.request(
            "GET",
            f"/repos/{self.repo}/collaborators/{encoded}/permission",
            quiet_404=True,
        )
        return (data or {}).get("permission", "none")

    def get_repo(self):
        return self.request("GET", f"/repos/{self.repo}")

    def get_issue(self, number: int):
        return self.request("GET", f"/repos/{self.repo}/issues/{number}")

    def get_pull(self, number: int):
        return self.request("GET", f"/repos/{self.repo}/pulls/{number}")

    def list_issue_comments(self, number: int, max_pages: int | None = 20):
        return self._paginate(f"/repos/{self.repo}/issues/{number}/comments", max_pages=max_pages)

    def post_comment(self, number: int, body: str):
        return self.request(
            "POST",
            f"/repos/{self.repo}/issues/{number}/comments",
            {"body": body},
        )

    def update_comment(self, comment_id: int, body: str):
        return self.request(
            "PATCH",
            f"/repos/{self.repo}/issues/comments/{comment_id}",
            {"body": body},
        )

    def create_pull(self, head: str, base: str, title: str, body: str, draft: bool = True):
        return self.request(
            "POST",
            f"/repos/{self.repo}/pulls",
            {"head": head, "base": base, "title": title, "body": body, "draft": draft},
        )

    def list_pull_files(self, number: int):
        return self._paginate(f"/repos/{self.repo}/pulls/{number}/files", max_pages=5)

    def list_pull_commits(self, number: int):
        return self._paginate(f"/repos/{self.repo}/pulls/{number}/commits")

    def get_commit_pulls(self, sha: str):
        return self.request("GET", f"/repos/{self.repo}/commits/{sha}/pulls") or []

    def list_check_runs(self, ref: str):
        data = self.request(
            "GET", f"/repos/{self.repo}/commits/{ref}/check-runs?per_page=50", quiet_404=True
        )
        return (data or {}).get("check_runs", [])

    def list_check_annotations(self, check_run_id: int):
        return self._paginate(
            f"/repos/{self.repo}/check-runs/{check_run_id}/annotations", per_page=50, max_pages=2
        )

    def find_pulls_for_branch(self, branch: str):
        owner = self.repo.split("/", 1)[0]
        q = urllib.parse.urlencode({"state": "all", "head": f"{owner}:{branch}", "per_page": 10})
        return self.request("GET", f"/repos/{self.repo}/pulls?{q}") or []
