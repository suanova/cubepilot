import base64
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from repo_agent import prepare
from repo_agent.github_api import GitHub, GitHubError


class FakeGitHub:
    def __init__(
        self, permission="write", pull=None, issue=None, repo=None, comments=None, update_error=False
    ):
        self.permission = permission
        self.pull = pull or {}
        self.issue = issue or {}
        self.repo = repo or {"default_branch": "main"}
        self.comments = []
        self.issue_comments = comments or []
        self.update_error = update_error

    def get_permission(self, actor):
        if isinstance(self.permission, dict):
            return self.permission.get(actor, "none")
        return self.permission

    def get_pull(self, number):
        return self.pull

    def get_repo(self):
        return self.repo

    def list_issue_comments(self, number, max_pages=20):
        return self.issue_comments

    def post_comment(self, number, body):
        self.comments.append(body)

    def update_comment(self, comment_id, body):
        if self.update_error:
            raise GitHubError(502, "bad gateway")
        for comment in self.issue_comments:
            if comment.get("id") == comment_id:
                comment["body"] = body
                return


def queued(marker):
    return f"Cherry-pick queued: will run after PR #7 is merged.\n\n{marker}"


def source(comment_id, author, body):
    return {"id": comment_id, "user": {"login": author, "type": "User"}, "body": body}


class PrepareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="repo-agent-prepare-test-")
        self.event_path = os.path.join(self.tmp, "event.json")
        self.output_path = os.path.join(self.tmp, "output.txt")
        self.env_backup = os.environ.copy()
        os.environ.update(
            {
                "GH_TOKEN": "token",
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_EVENT_PATH": self.event_path,
                "GITHUB_OUTPUT": self.output_path,
                "GITHUB_WORKSPACE": self.tmp,
                "LLM_BASE_URL": "",
                "LLM_MODEL": "",
                "LLM_API_KEY": "",
            }
        )

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.env_backup)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_event(self, body, is_pr=True, issue_overrides=None):
        issue = {"number": 7, "title": "T"}
        if is_pr:
            issue["pull_request"] = {}
        if issue_overrides:
            issue.update(issue_overrides)
        event = {
            "issue": issue,
            "comment": {"id": 99, "body": body, "user": {"login": "alice", "type": "User"}},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump(event, fh)

    def outputs(self):
        if not os.path.exists(self.output_path):
            return {}
        out = {}
        with open(self.output_path, encoding="utf-8") as fh:
            for line in fh:
                if "=" in line:
                    key, value = line.rstrip("\n").split("=", 1)
                    out[key] = value
        return out

    def run_prepare(self, fake_gh, branch_exists=True):
        with mock.patch.object(prepare, "GitHub", return_value=fake_gh), mock.patch.object(
            prepare, "branch_exists_remote", return_value=branch_exists
        ):
            rc = prepare.main()
        return rc

    def test_cherrypick_alias_quotes_outputs_targets(self):
        self.write_event('/cherry-pick "release-2.0" release-2.1')
        gh = FakeGitHub(
            pull={
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "main"},
                "head": {"ref": "feature-x"},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        out = self.outputs()
        self.assertEqual(out["command"], "cherrypick")
        self.assertEqual(out["targets"], "release-2.0 release-2.1")

    def test_cherrypick_unmerged_closed_rejected(self):
        self.write_event("/cherrypick release-2.0")
        gh = FakeGitHub(
            pull={"merged_at": None, "state": "closed", "base": {"ref": "main"}, "head": {"ref": "f"}}
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("not merged", gh.comments[0])

    def test_cherrypick_open_pr_queued(self):
        self.write_event("/cherrypick release-2.0")
        gh = FakeGitHub(
            pull={"merged_at": None, "state": "open", "base": {"ref": "main"}, "head": {"ref": "f"}}
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("queued", gh.comments[0])
        self.assertIn("repo-agent-queue:", gh.comments[0])

    def test_merge_event_collects_queued_targets(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        alice_marker = prepare._encode_queue_marker(
            11, ["release-2.0", "main"], "alice"
        )
        bob_marker = prepare._encode_queue_marker(12, ["release-2.1"], "bob")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.0 main"),
            source(12, "bob", "/cherrypick release-2.1"),
            {
                "id": 21,
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "body": queued(alice_marker),
            },
            {
                "id": 22,
                "user": {"login": "github-actions[bot]", "type": "Bot"},
                "body": queued(bob_marker),
            },
            {
                "user": {"login": "alice", "type": "User"},
                "body": "/cherrypick release-2.2",
            },
        ]
        gh = FakeGitHub(permission={"alice": "write", "bob": "read"}, comments=issue_comments)
        self.assertEqual(self.run_prepare(gh), 0)
        out = self.outputs()
        self.assertEqual(out["command"], "cherrypick")
        self.assertEqual(out["targets"], "release-2.0")
        self.assertTrue(any("release-2.1" in c for c in gh.comments))
        self.assertTrue(any("cannot cherry-pick into the PR's base branch" in c for c in gh.comments))
        self.assertIn("repo-agent-queue:", issue_comments[2]["body"])
        self.assertIn("repo-agent-queue:", issue_comments[3]["body"])

    def test_merge_event_transient_error_posts_and_fails(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        gh = FakeGitHub(
            permission={"alice": "write"},
            comments=[
                source(11, "alice", "/cherrypick release-2.0"),
                {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)},
            ],
        )
        with mock.patch.object(prepare, "GitHub", return_value=gh), mock.patch.object(
            prepare, "branch_exists_remote", side_effect=RuntimeError("network down")
        ):
            rc = prepare.main()
        self.assertEqual(rc, 1)
        self.assertEqual(self.outputs(), {})
        self.assertTrue(any("could not verify target branch" in c for c in gh.comments))
        self.assertIn("repo-agent-queue:", gh.issue_comments[1]["body"])

    def test_unauthorized_silent(self):
        self.write_event("/cherrypick release-2.0")
        gh = FakeGitHub(permission="read", pull={"merged_at": "x", "base": {"ref": "main"}})
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertEqual(gh.comments, [])

    def test_task_without_llm_rejected(self):
        self.write_event("@suanova-bot why?", is_pr=False)
        gh = FakeGitHub()
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("LLM is not configured", gh.comments[0])

    def test_mention_with_llm_outputs_instruction(self):
        self.write_event("@suanova-bot explain this PR")
        os.environ.update({"LLM_BASE_URL": "https://llm", "LLM_MODEL": "m", "LLM_API_KEY": "k"})
        gh = FakeGitHub(pull={"base": {"ref": "release-1.0"}})
        self.assertEqual(self.run_prepare(gh), 0)
        out = self.outputs()
        self.assertEqual(out["command"], "task")
        self.assertEqual(out["trigger"], "mention")
        self.assertEqual(out["base_branch"], "release-1.0")
        self.assertEqual(base64.b64decode(out["instruction_b64"]).decode(), "explain this PR")

    def test_fork_head_name_still_rejected(self):
        self.write_event("/cherrypick release-2.0")
        gh = FakeGitHub(
            pull={
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "main"},
                "head": {"ref": "release-2.0", "repo": {"full_name": "fork/repo"}},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("matches this PR's head branch", gh.comments[0])

    def test_merge_event_fork_head_name_skipped(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "release-2.0", "repo": {"full_name": "fork/repo"}},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        gh = FakeGitHub(
            permission={"alice": "write"},
            comments=[
                source(11, "alice", "/cherrypick release-2.0"),
                {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)},
            ],
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertTrue(any("matches this PR's head branch" in c for c in gh.comments))
        self.assertNotIn("repo-agent-queue:", gh.issue_comments[1]["body"])

    def test_merge_event_interrupted_keeps_markers(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        first = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        second = prepare._encode_queue_marker(12, ["release-2.1"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.0"),
            source(12, "alice", "/cherrypick release-2.1"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(first)},
            {"id": 22, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(second)},
        ]
        gh = FakeGitHub(permission={"alice": "write"}, comments=issue_comments)
        with mock.patch.object(prepare, "GitHub", return_value=gh), mock.patch.object(
            prepare, "branch_exists_remote", side_effect=[True, KeyboardInterrupt()]
        ):
            with self.assertRaises(KeyboardInterrupt):
                prepare.main()
        self.assertIn("repo-agent-queue:", issue_comments[2]["body"])
        self.assertIn("repo-agent-queue:", issue_comments[3]["body"])

    def test_merge_event_branch_error_keeps_valid_targets(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.0", "release-2.1"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.0 release-2.1"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)},
        ]
        gh = FakeGitHub(permission={"alice": "write"}, comments=issue_comments)
        with mock.patch.object(prepare, "GitHub", return_value=gh), mock.patch.object(
            prepare, "branch_exists_remote", side_effect=[True, RuntimeError("boom")]
        ):
            rc = prepare.main()
        self.assertEqual(rc, 0)
        self.assertEqual(self.outputs()["targets"], "release-2.0")
        self.assertTrue(any("release-2.1" in c for c in gh.comments))
        self.assertIn("repo-agent-queue:", issue_comments[1]["body"])

    def test_consume_queue_marks_markers_processed(self):
        marker = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.0"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)},
        ]
        gh = FakeGitHub(comments=issue_comments)
        os.environ["PR_NUMBER"] = "7"
        with mock.patch.object(prepare, "GitHub", return_value=gh):
            self.assertEqual(prepare.consume_queued(), 0)
        self.assertNotIn("repo-agent-queue:", issue_comments[1]["body"])
        self.assertIn("processed", issue_comments[1]["body"])

    def test_consume_queue_failure_reports_error(self):
        marker = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.0"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)},
        ]
        gh = FakeGitHub(comments=issue_comments, update_error=True)
        os.environ["PR_NUMBER"] = "7"
        with mock.patch.object(prepare, "GitHub", return_value=gh):
            self.assertEqual(prepare.consume_queued(), 1)
        self.assertIn("repo-agent-queue:", issue_comments[1]["body"])

    def test_merge_event_rejects_unbacked_marker(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        gh = FakeGitHub(
            permission={"alice": "write"},
            comments=[
                {"id": 11, "user": {"login": "alice", "type": "User"}, "body": "@suanova-bot explain"},
                {"id": 12, "user": {"login": "bob", "type": "User"}, "body": "/cherrypick release-2.0"},
                {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)},
            ],
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})

    def test_merge_event_ignores_unprefixed_marker(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "main"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.0"], "alice")
        issue_comments = [
            {
                "id": 21,
                "user": {"login": "suanova-bot[bot]", "type": "Bot"},
                "body": f"Cherry-pick to `release-2.0` failed.\n\n- `{marker}`",
            }
        ]
        gh = FakeGitHub(permission={"alice": "write"}, comments=issue_comments)
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})

    def test_merge_event_release_base_dispatches_cross_release(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "release-2.0"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.1"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.1"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)}
        ]
        gh = FakeGitHub(permission={"alice": "write"}, comments=issue_comments)
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs()["targets"], "release-2.1")
        self.assertIn("repo-agent-queue:", issue_comments[1]["body"])

    def test_merge_event_release_base_dispatches_to_main(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "release-2.1"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["main"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick main"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)}
        ]
        gh = FakeGitHub(permission={"alice": "write"}, comments=issue_comments)
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs()["targets"], "main")

    def test_merge_event_unsupported_base_consumes_markers(self):
        pr = {
            "number": 7,
            "merged": True,
            "base": {"ref": "feature-base"},
            "head": {"ref": "feature"},
        }
        with open(self.event_path, "w", encoding="utf-8") as fh:
            json.dump({"action": "closed", "pull_request": pr}, fh)
        marker = prepare._encode_queue_marker(11, ["release-2.1"], "alice")
        issue_comments = [
            source(11, "alice", "/cherrypick release-2.1"),
            {"id": 21, "user": {"login": "github-actions[bot]", "type": "Bot"}, "body": queued(marker)}
        ]
        gh = FakeGitHub(permission={"alice": "write"}, comments=issue_comments)
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertNotIn("repo-agent-queue:", issue_comments[1]["body"])
        self.assertIn("processed", issue_comments[1]["body"])
        self.assertTrue(any("`release-*`" in c for c in gh.comments))

    def test_cherrypick_from_release_to_main(self):
        self.write_event("/cherrypick main")
        gh = FakeGitHub(
            pull={
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "release-2.1"},
                "head": {"ref": "feature-x"},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs()["targets"], "main")

    def test_cherrypick_between_releases(self):
        self.write_event("/cherrypick release-2.2")
        gh = FakeGitHub(
            pull={
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "release-2.1"},
                "head": {"ref": "feature-x"},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs()["targets"], "release-2.2")

    def test_cherrypick_into_base_branch_rejected(self):
        self.write_event("/cherrypick release-2.1")
        gh = FakeGitHub(
            pull={
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "release-2.1"},
                "head": {"ref": "feature-x"},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("base branch", gh.comments[0])

    def test_cherrypick_from_feature_base_rejected(self):
        self.write_event("/cherrypick main")
        gh = FakeGitHub(
            pull={
                "merged_at": "2026-01-01T00:00:00Z",
                "base": {"ref": "feature-base"},
                "head": {"ref": "feature-x"},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("release-* branch", gh.comments[0])

    def test_cherrypick_open_release_pr_to_main_queued(self):
        self.write_event("/cherry-pick main")
        gh = FakeGitHub(
            pull={
                "merged_at": None,
                "state": "open",
                "base": {"ref": "release-2.1"},
                "head": {"ref": "feature-x"},
            }
        )
        self.assertEqual(self.run_prepare(gh), 0)
        self.assertEqual(self.outputs(), {})
        self.assertIn("queued", gh.comments[0])
        self.assertIn("repo-agent-queue:", gh.comments[0])

    def test_permission_404_is_none(self):
        api = GitHub("token", "owner/repo")
        error = urllib.error.HTTPError(
            "https://api.github.com", 404, "Not Found", {}, io.BytesIO(b'{"message":"Not Found"}')
        )
        with mock.patch("urllib.request.urlopen", side_effect=error):
            self.assertEqual(api.get_permission("ghost"), "none")

    def test_list_issue_comments_can_read_all_pages(self):
        api = GitHub("token", "owner/repo")

        def fake_request(method, url, *args, **kwargs):
            page = int(url.rsplit("page=", 1)[1])
            return [{"id": page}] * 100 if page <= 21 else []

        with mock.patch.object(api, "request", side_effect=fake_request):
            self.assertEqual(len(api.list_issue_comments(7)), 2000)
            self.assertEqual(len(api.list_issue_comments(7, max_pages=None)), 2100)

    def test_issue_mention_uses_default_branch(self):
        self.write_event("@suanova-bot do the thing", is_pr=False)
        os.environ.update({"LLM_BASE_URL": "https://llm", "LLM_MODEL": "m", "LLM_API_KEY": "k"})
        gh = FakeGitHub(repo={"default_branch": "trunk"})
        self.assertEqual(self.run_prepare(gh), 0)
        out = self.outputs()
        self.assertEqual(out["base_branch"], "trunk")
        self.assertEqual(out["trigger"], "mention")


if __name__ == "__main__":
    unittest.main()
