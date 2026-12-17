import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from repo_agent import gitutil
from repo_agent.resolve import failed_targets


class GitTestBase(unittest.TestCase):
    def setUp(self):
        self.old_home = os.environ.get("HOME")
        self.home = tempfile.mkdtemp(prefix="repo-agent-home-test-")
        os.environ["HOME"] = self.home
        self.repo = tempfile.mkdtemp(prefix="repo-agent-test-")
        gitutil.git(self.repo, "init", "-q")
        gitutil.git(self.repo, "config", "user.name", "Test")
        gitutil.git(self.repo, "config", "user.email", "test@example.com")
        self.write("file.txt", "line1\nline2\nline3\n")
        gitutil.git(self.repo, "add", "file.txt")
        gitutil.git(self.repo, "commit", "-q", "-m", "base")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)
        shutil.rmtree(self.home, ignore_errors=True)
        if self.old_home is not None:
            os.environ["HOME"] = self.old_home

    def write(self, name, content):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def commit(self, message):
        gitutil.git(self.repo, "add", "-A")
        gitutil.git(self.repo, "commit", "-q", "-m", message)
        return gitutil.git(self.repo, "rev-parse", "HEAD").stdout.strip()


class ValidationTests(GitTestBase):
    def test_validate_branch_name(self):
        self.assertTrue(gitutil.validate_branch_name("release-2.0", self.repo))
        self.assertFalse(gitutil.validate_branch_name("bad name", self.repo))
        self.assertFalse(gitutil.validate_branch_name("-evil", self.repo))
        self.assertFalse(gitutil.validate_branch_name("", self.repo))

    def test_is_main_or_release_branch(self):
        self.assertTrue(gitutil.is_main_or_release_branch("main"))
        self.assertTrue(gitutil.is_main_or_release_branch("release-2.1"))
        self.assertFalse(gitutil.is_main_or_release_branch("feature-x"))
        self.assertFalse(gitutil.is_main_or_release_branch("mainline"))
        self.assertFalse(gitutil.is_main_or_release_branch("release-notes"))
        self.assertFalse(gitutil.is_main_or_release_branch("release-"))

    def test_scan_secrets(self):
        fake_gh = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
        fake_sk = "sk-" + "123456789012345678901234"
        self.assertTrue(gitutil.scan_secrets(f"diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n+token = {fake_gh}\n"))
        fake_key_header = "-----BEGIN " + "RSA PRIVATE KEY-----"
        self.assertTrue(gitutil.scan_secrets(f"diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n+{fake_key_header}\n"))
        self.assertFalse(gitutil.scan_secrets("diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n+normal code line\n+return value\n"))
        self.assertFalse(gitutil.scan_secrets(f"diff --git a/f b/f\n+++ b/f\n@@ -1 +0,0 @@\n-token = {fake_gh}\n"))
        self.assertTrue(gitutil.scan_secrets(f'diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n++++token = "{fake_sk}"\n'))
        high_conf_diff = f"diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n+{fake_gh}\n"
        self.assertTrue(gitutil.scan_secrets(high_conf_diff, {"f": {fake_gh}}))

    def test_scan_secret_warnings(self):
        def diff(line):
            return f"diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1 @@\n+{line}\n"

        self.assertTrue(gitutil.scan_secret_warnings(diff('api_key = "' + "a" * 30 + '"')))
        generic_line = 'api_key = "' + "abcdefghijklmnopqrstuvwxyz123456" + '"'
        self.assertEqual(gitutil.scan_secret_warnings(diff(generic_line), {"f": {generic_line}}), [])
        self.assertTrue(gitutil.scan_secret_warnings(diff("password = 123456789012345678901234")))
        self.assertTrue(gitutil.scan_secret_warnings(diff("token = abcdefghijklmnopqrstuvwxyz")))
        self.assertTrue(gitutil.scan_secret_warnings(diff('"api_key": "abcdefghijklmnopqrstuvwxyz123456"')))
        self.assertTrue(gitutil.scan_secret_warnings(diff("PASSWORD=abcdefghijklmnopqrstuvwxyz123456")))
        self.assertTrue(gitutil.scan_secret_warnings(diff('secret_key = "abcdefghijklmnopqrstuvwxyz123456"')))
        self.assertFalse(gitutil.scan_secret_warnings(diff("token = get_session_token_for_user(request)")))
        self.assertFalse(gitutil.scan_secret_warnings(diff("token = getSessionTokenV2ForUser + fallback")))
        self.assertTrue(
            gitutil.scan_secret_warnings(
                "diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1,2 @@\n+password:\n+  \"" + "a" * 30 + "\""
            )
        )
        self.assertTrue(
            gitutil.scan_secret_warnings(
                "diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1,2 @@\n+password:\n+  abcdefghijklmnopqrstuvwxyz123456"
            )
        )
        allowed = {"  password:", '    "abcdefghijklmnopqrstuvwxyz123456"'}
        diff_allowed = (
            "diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1,2 @@\n"
            "+  password:\n+    \"abcdefghijklmnopqrstuvwxyz123456\""
        )
        self.assertEqual(gitutil.scan_secret_warnings(diff_allowed, {"f": allowed}), [])

    def test_diff_has_conflict_markers(self):
        self.write("file.txt", "line1\n<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> abc\nline3\n")
        sha = self.commit("conflict markers")
        bad = gitutil.diff_has_conflict_markers(self.repo, f"{sha}~1")
        self.assertTrue(bad)

    def test_markdown_underline_is_not_conflict(self):
        self.write("doc.md", "Heading\n=======\n")
        sha = self.commit("docs")
        self.assertEqual(gitutil.diff_has_conflict_markers(self.repo, f"{sha}~1"), [])

    def test_changed_files(self):
        self.write("file.txt", "changed\n")
        sha = self.commit("change")
        self.assertEqual(gitutil.changed_files(self.repo, f"{sha}~1"), ["file.txt"])


class CherryPickTests(GitTestBase):
    def test_conflict_continue_keeps_x_and_trailer(self):
        branch = gitutil.git(self.repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        self.write("file.txt", "line1\ntarget\nline3\n")
        target_sha = self.commit("target change")

        gitutil.git(self.repo, "checkout", "-q", "-b", "feature", f"{target_sha}~1")
        self.write("file.txt", "line1\nsource\nline3\n")
        source_sha = self.commit("source change")

        wt = gitutil.worktree_add(self.repo, target_sha)
        try:
            conflict, skipped = gitutil.cherry_pick(wt, [source_sha])
            self.assertTrue(conflict)
            self.assertFalse(skipped)
            self.assertEqual(gitutil.unmerged_files(wt), ["file.txt"])
            self.assertTrue(gitutil.has_text_conflict_markers(wt, ["file.txt"]))
            with open(os.path.join(wt, "file.txt"), "w", encoding="utf-8") as fh:
                fh.write("line1\nresolved\nline3\n")
            gitutil.git(wt, "add", "file.txt")
            self.assertFalse(gitutil.has_unmerged_entries(wt))
            gitutil.continue_cherry_pick(wt)
            gitutil.amend_with_assisted_by(wt)
            message = gitutil.commit_message(wt, "HEAD")
            self.assertIn(f"(cherry picked from commit {source_sha})", message)
            self.assertIn("Assisted-by: Claude Code", message)
        finally:
            gitutil.worktree_remove(self.repo, wt)

    def test_clean_cherry_pick_is_not_skipped(self):
        self.write("file.txt", "line1\nnew\nline3\n")
        source_sha = self.commit("source change")
        wt = gitutil.worktree_add(self.repo, f"{source_sha}~1")
        try:
            before = gitutil.git(wt, "rev-parse", "HEAD").stdout.strip()
            conflict, skipped = gitutil.cherry_pick(wt, [source_sha])
            self.assertFalse(conflict)
            self.assertFalse(skipped)
            after = gitutil.git(wt, "rev-parse", "HEAD").stdout.strip()
            self.assertNotEqual(before, after)
            self.assertIn("new", gitutil.git(wt, "show", "HEAD:file.txt").stdout)
        finally:
            gitutil.worktree_remove(self.repo, wt)

    def test_already_applied_commit_is_skipped(self):
        self.write("file.txt", "line1\nnew\nline3\n")
        source_sha = self.commit("source change")
        wt = gitutil.worktree_add(self.repo, "HEAD")
        try:
            conflict, skipped = gitutil.cherry_pick(wt, [source_sha])
            self.assertFalse(conflict)
            self.assertTrue(skipped)
        finally:
            gitutil.worktree_remove(self.repo, wt)


class RedactionTests(unittest.TestCase):
    def test_redact_secrets(self):
        fake_gh = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
        redacted = gitutil.redact_secrets(f"leak {fake_gh} end")
        self.assertNotIn("ghp_" + "1234567890", redacted)
        self.assertIn("[REDACTED]", redacted)


class TrailerRangeTests(GitTestBase):
    def test_add_assisted_by_to_range(self):
        self.write("file.txt", "first\n")
        first = self.commit("first")
        self.write("file.txt", "second\n")
        second = self.commit("second")
        gitutil.add_assisted_by_to_range(self.repo, f"{first}~1")
        new_first = gitutil.git(self.repo, "rev-parse", "HEAD~1").stdout.strip()
        first_msg = gitutil.commit_message(self.repo, new_first)
        second_msg = gitutil.commit_message(self.repo, "HEAD")
        self.assertIn("Assisted-by: Claude Code", first_msg)
        self.assertIn("Assisted-by: Claude Code", second_msg)
        self.assertEqual(len(gitutil.rev_list(self.repo, f"{first}~1..HEAD")), 2)
        self.assertNotEqual(new_first, first)
        self.assertNotEqual(gitutil.git(self.repo, "rev-parse", "HEAD").stdout.strip(), second)


class AlreadyAppliedTests(GitTestBase):
    def test_ancestor_commit_is_already_applied(self):
        head = gitutil.git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.assertTrue(gitutil.commit_already_applied(self.repo, "HEAD", head))

    def test_equivalent_patch_is_already_applied(self):
        self.write("file.txt", "changed\n")
        source = self.commit("source")
        gitutil.git(self.repo, "checkout", "-q", "-b", "target", f"{source}~1")
        gitutil.git(self.repo, "cherry-pick", source)
        self.assertTrue(gitutil.commit_already_applied(self.repo, "HEAD", source))


class FakeApi:
    def __init__(self, pulls=None, commits=None):
        self._pulls = pulls or {}
        self._commits = commits or []

    def get_commit_pulls(self, sha):
        return self._pulls.get(sha, [])

    def list_pull_commits(self, number):
        return self._commits


class PrCommitsTests(GitTestBase):
    def test_squash_commit(self):
        self.write("file.txt", "squashed\n")
        squash_sha = self.commit("feat: squashed (#1)")
        api = FakeApi(pulls={squash_sha: [{"number": 1}]})
        commits = gitutil.pr_commits_for_cherrypick(
            api, self.repo, {"number": 1, "merge_commit_sha": squash_sha, "commits": 1}
        )
        self.assertEqual(commits, [squash_sha])

    def test_merge_commit(self):
        main_branch = gitutil.git(self.repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
        gitutil.git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("file.txt", "feature\n")
        feature_sha = self.commit("feature change")
        gitutil.git(self.repo, "checkout", "-q", main_branch)
        self.write("other.txt", "main\n")
        self.commit("main change")
        gitutil.git(self.repo, "merge", "-q", "--no-ff", "feature", "-m", "Merge feature")
        merge_sha = gitutil.git(self.repo, "rev-parse", "HEAD").stdout.strip()
        commits = gitutil.pr_commits_for_cherrypick(
            FakeApi(), self.repo, {"number": 2, "merge_commit_sha": merge_sha, "commits": 1}
        )
        self.assertEqual(commits, [feature_sha])

    def test_move_commit_uses_rebase_range(self):
        gitutil.git(self.repo, "checkout", "-q", "-b", "feature")
        self.write("a.txt", "a\n")
        first_sha = self.commit("a")
        self.write("b.txt", "b\n")
        tip_sha = self.commit("b")
        api = FakeApi(pulls={first_sha: [{"number": 3}], tip_sha: [{"number": 3}]})
        commits = gitutil.pr_commits_for_cherrypick(
            api,
            self.repo,
            {"number": 3, "merge_commit_sha": tip_sha, "commits": 2},
        )
        self.assertEqual(commits, [first_sha, tip_sha])


class ResolveParseTests(unittest.TestCase):
    def test_failed_targets(self):
        raw = "release-2.0=false\nrelease-2.1=true\nrelease/2.2=false"
        self.assertEqual(failed_targets(raw), ["release-2.0", "release/2.2"])

    def test_failed_targets_with_equals_in_name(self):
        raw = "branch=weird=false\nother=true"
        self.assertEqual(failed_targets(raw), ["branch=weird"])

    def test_failed_targets_success_branch_containing_false(self):
        raw = "foo=false=true\nbar=false=false"
        self.assertEqual(failed_targets(raw), ["bar=false"])


if __name__ == "__main__":
    unittest.main()
