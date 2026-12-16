"""Git helpers for the repo agent scripts."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import tempfile

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "github-actions[bot]@users.noreply.github.com"
ASSISTED_BY = "Assisted-by: Claude Code"

SECRET_PATTERNS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(r"(?i)(?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"][A-Za-z0-9_\-]{24,}['\"]"),
]


class GitError(RuntimeError):
    pass


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.quotePath",
        "GIT_CONFIG_VALUE_0": "false",
    }
    if extra:
        env.update(extra)
    return env


def git(
    cwd: str,
    *args: str,
    env: dict[str, str] | None = None,
    check: bool = True,
    binary: bool = False,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_clean_env(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=not binary,
        encoding=None if binary else "utf-8",
        errors=None if binary else "replace",
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr if proc.stderr else ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        raise GitError(f"git {' '.join(args)} failed ({proc.returncode}): {stderr.strip()}")
    return proc


def repo_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def auth_env(token: str, repo: str) -> dict[str, str]:
    """Git env that authenticates HTTPS fetches/pushes without persisting the token."""
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "core.quotePath",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {auth}",
    }


def identity_args() -> list[str]:
    return [
        "-c",
        f"user.name={BOT_NAME}",
        "-c",
        f"user.email={BOT_EMAIL}",
        "-c",
        "core.hooksPath=/dev/null",
    ]


def identity_env() -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": BOT_NAME,
        "GIT_AUTHOR_EMAIL": BOT_EMAIL,
        "GIT_COMMITTER_NAME": BOT_NAME,
        "GIT_COMMITTER_EMAIL": BOT_EMAIL,
    }


def validate_branch_name(branch: str, cwd: str) -> bool:
    if not branch or branch.startswith("-"):
        return False
    proc = git(cwd, "check-ref-format", "--branch", branch, check=False)
    return proc.returncode == 0


def branch_exists_remote(repo: str, token: str, branch: str) -> bool:
    url = repo_url(repo)
    proc = git(
        os.getcwd(),
        "ls-remote",
        "--exit-code",
        "--heads",
        url,
        f"refs/heads/{branch}",
        env=auth_env(token, repo),
        check=False,
    )
    return proc.returncode == 0


def fetch_refs(workspace: str, repo: str, token: str, pr_number: int | None = None) -> None:
    url = repo_url(repo)
    env = auth_env(token, repo)
    proc = git(
        workspace,
        "fetch",
        url,
        "+refs/heads/*:refs/remotes/origin/*",
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(f"could not fetch branches: {proc.stderr.strip()}")
    if pr_number:
        git(
            workspace,
            "fetch",
            url,
            f"+refs/pull/{pr_number}/head:refs/remotes/origin/pr/{pr_number}/head",
            env=env,
            check=False,
        )


def resolve_ref(workspace: str, ref: str) -> bool:
    proc = git(workspace, "rev-parse", "--verify", "--quiet", ref, check=False)
    return proc.returncode == 0


def worktree_add(workspace: str, ref: str) -> str:
    path = tempfile.mkdtemp(prefix="repo-agent-wt-")
    os.rmdir(path)
    git(workspace, "worktree", "add", "--detach", path, ref)
    return path


def worktree_remove(workspace: str, path: str) -> None:
    git(workspace, "worktree", "remove", "--force", path, check=False)
    if os.path.exists(path):
        shutil.rmtree(path, ignore_errors=True)
    git(workspace, "worktree", "prune", check=False)


def unmerged_files(wt: str) -> list[str]:
    proc = git(wt, "diff", "--name-only", "--diff-filter=U")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def has_unmerged_entries(wt: str) -> bool:
    proc = git(wt, "ls-files", "-u")
    return bool(proc.stdout.strip())


def in_progress_operation(wt: str) -> str | None:
    git_dir = os.path.join(wt, ".git")
    if os.path.isfile(git_dir):
        with open(git_dir, encoding="utf-8") as fh:
            git_dir = fh.read().strip()
            if git_dir.startswith("gitdir:"):
                git_dir = git_dir[len("gitdir:") :].strip()
            if not os.path.isabs(git_dir):
                git_dir = os.path.normpath(os.path.join(wt, git_dir))
    for name in ("CHERRY_PICK_HEAD", "MERGE_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        if os.path.exists(os.path.join(git_dir, name)):
            return name
    return None


_LENIENT_MARKER = re.compile(r"^(<{7}|\|{7}|>{7})(\s|$)")


def _files_have_marker(wt: str, files: list[str], marker: re.Pattern) -> bool:
    for path in files:
        full = os.path.join(wt, path)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if marker.match(line):
                        return True
        except OSError:
            continue
    return False


def has_text_conflict_markers(wt: str, files: list[str]) -> bool:
    return _files_have_marker(wt, files, _LENIENT_MARKER)


def staged_file_has_conflict_markers(wt: str, files: list[str]) -> bool:
    return _files_have_marker(wt, files, _LENIENT_MARKER)


def diff_has_conflict_markers(wt: str, base_ref: str) -> list[str]:
    proc = git(wt, "diff", "--unified=0", f"{base_ref}...HEAD")
    bad = []
    for line in proc.stdout.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            content = line[1:]
            if _LENIENT_MARKER.match(content):
                bad.append(content)
    return bad


def _spec_separator_count(wt: str, spec: str) -> int:
    proc = git(wt, "show", spec, check=False, binary=True)
    if proc.returncode != 0:
        return 0
    text = proc.stdout.decode("utf-8", "ignore")
    return sum(1 for line in text.splitlines() if line.rstrip("\r\n") == "=======")


def _commit_added_separator_count(wt: str, sha: str, path: str) -> int:
    proc = git(
        wt,
        "diff",
        "--unified=0",
        f"{sha}^..{sha}",
        "--",
        path,
        check=False,
        binary=True,
    )
    if proc.returncode != 0:
        return 0
    text = proc.stdout.decode("utf-8", "ignore")
    return sum(1 for line in text.splitlines() if line == "+=======")


def unauthorized_separator_files(
    wt: str, files: list[str], base_ref: str, incoming_refs: list[str]
) -> list[str]:
    bad = []
    for path in files:
        full = os.path.join(wt, path)
        if not os.path.isfile(full):
            continue
        try:
            with open(full, encoding="utf-8", errors="ignore") as fh:
                work_count = sum(1 for line in fh if line.rstrip("\r\n") == "=======")
        except OSError:
            continue
        if work_count == 0:
            continue
        added = 0
        for ref in dict.fromkeys(incoming_refs):
            added += _commit_added_separator_count(wt, ref, path)
        allowed = _spec_separator_count(wt, f"{base_ref}:{path}") + added
        if work_count > allowed:
            bad.append(path)
    return bad


def _is_diff_header(line: str) -> bool:
    return (
        line.startswith("+++ b/")
        or line.startswith('+++ "b/')
        or line.startswith("+++ /dev/null")
    )


def scan_secrets(diff_text: str) -> list[str]:
    added = "\n".join(
        line[1:] for line in diff_text.splitlines()
        if line.startswith("+") and not _is_diff_header(line)
    )
    hits = []
    for pattern in SECRET_PATTERNS:
        if pattern.search(added):
            hits.append(pattern.pattern)
    return hits


def add_assisted_by_to_range(wt: str, base_ref: str) -> None:
    """Append the Assisted-by trailer to every commit in base_ref..HEAD."""
    commits = rev_list(wt, f"{base_ref}..HEAD")
    if not commits:
        return
    script = tempfile.NamedTemporaryFile("w", delete=False, suffix=".sh")
    try:
        script.write(
            "#!/bin/sh\n"
            "msg=$(git log -1 --format=%B)\n"
            'case "$msg" in\n'
            '  *"Assisted-by: Claude Code"*) ;;\n'
            f"  *) git -c user.name='{BOT_NAME}' -c user.email='{BOT_EMAIL}' commit --amend --no-verify --no-edit -m \"$msg\n\nAssisted-by: Claude Code\" ;;\n"
            "esac\n"
        )
        script.close()
        os.chmod(script.name, 0o755)
        env = identity_env()
        env["GIT_SEQUENCE_EDITOR"] = "true"
        env["GIT_EDITOR"] = "true"
        git(wt, *identity_args(), "rebase", "--exec", script.name, base_ref, env=env)
    finally:
        try:
            os.unlink(script.name)
        except OSError:
            pass


def redact_secrets(text: str) -> str:
    redacted = text
    for pattern in SECRET_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted


def commit_already_applied(wt: str, base_ref: str, sha: str) -> bool:
    if is_ancestor(wt, sha, base_ref):
        return True
    proc = git(wt, "cherry", base_ref, sha, check=False)
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] == "-" and sha.startswith(parts[1]):
            return True
    return False


def delete_remote_branch(wt: str, repo: str, token: str, branch: str) -> None:
    git(
        wt,
        *identity_args(),
        "push",
        "--no-verify",
        repo_url(repo),
        f":refs/heads/{branch}",
        env=auth_env(token, repo),
        check=False,
    )


def changed_files(wt: str, base_ref: str) -> list[str]:
    proc = git(wt, "diff", "--name-only", f"{base_ref}...HEAD")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def is_ancestor(wt: str, ancestor: str, rev: str = "HEAD") -> bool:
    proc = git(wt, "merge-base", "--is-ancestor", ancestor, rev, check=False)
    return proc.returncode == 0


def rev_list(wt: str, rev_range: str) -> list[str]:
    proc = git(wt, "rev-list", rev_range)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def commit_subject(wt: str, sha: str) -> str:
    return git(wt, "log", "-1", "--format=%s", sha).stdout.strip()


def commit_message(wt: str, sha: str) -> str:
    return git(wt, "log", "-1", "--format=%B", sha).stdout.strip()


def amend_with_assisted_by(wt: str, sha: str | None = None) -> None:
    rev = sha or "HEAD"
    message = commit_message(wt, rev)
    if ASSISTED_BY in message:
        return
    new_message = f"{message}\n\n{ASSISTED_BY}"
    if sha:
        raise GitError("amending non-HEAD commits is not supported")
    git(wt, *identity_args(), "commit", "--amend", "--no-verify", "-m", new_message)


def untracked_or_modified(wt: str) -> list[str]:
    proc = git(wt, "status", "--porcelain")
    return [line for line in proc.stdout.splitlines() if line.strip()]


def has_tracked_changes(wt: str) -> bool:
    unstaged = git(wt, "diff", "--quiet", check=False).returncode != 0
    staged = git(wt, "diff", "--cached", "--quiet", check=False).returncode != 0
    return unstaged or staged


def stage_all_and_commit(wt: str, message: str) -> bool:
    proc = git(wt, "status", "--porcelain")
    if not proc.stdout.strip():
        return False
    git(wt, "add", "-A")
    if not git(wt, "diff", "--cached", "--name-only").stdout.strip():
        return False
    git(wt, *identity_args(), "commit", "--no-verify", "-m", message)
    return True


def push_branch(wt: str, repo: str, token: str, remote_branch: str) -> None:
    git(
        wt,
        *identity_args(),
        "push",
        "--no-verify",
        repo_url(repo),
        f"HEAD:refs/heads/{remote_branch}",
        env=auth_env(token, repo),
        check=True,
    )


def cherry_pick(wt: str, shas: list[str]) -> tuple[bool, bool]:
    """Replay commits with -x.

    Returns (conflict, skipped_all). Stops at the first conflict.
    """
    applied = 0
    skipped = 0
    for sha in shas:
        proc = git(
            wt,
            *identity_args(),
            "cherry-pick",
            "-x",
            sha,
            env=identity_env(),
            check=False,
        )
        if proc.returncode == 0:
            applied += 1
            continue
        conflicting = unmerged_files(wt)
        if conflicting:
            return True, False
        if in_progress_operation(wt):
            # Empty/already-applied commit: skip it and continue.
            skip = git(
                wt,
                *identity_args(),
                "cherry-pick",
                "--skip",
                env=identity_env(),
                check=False,
            )
            if skip.returncode == 0:
                skipped += 1
                continue
            git(wt, "cherry-pick", "--abort", check=False)
            return False, False
        return False, False
    return False, applied == 0 and skipped > 0


def continue_cherry_pick(wt: str) -> None:
    env = identity_env()
    env["GIT_EDITOR"] = "true"
    git(wt, *identity_args(), "cherry-pick", "--continue", env=env)


def abort_cherry_pick(wt: str) -> None:
    git(wt, "cherry-pick", "--abort", env=identity_env(), check=False)


def reset_worktree(wt: str, ref: str) -> None:
    git(wt, "reset", "--hard", ref)
    git(wt, "clean", "-fd")


def cherry_pick_refs_in_commits(wt: str, base_ref: str) -> set[str]:
    proc = git(wt, "log", "--format=%B", f"{base_ref}..HEAD")
    return set(re.findall(r"cherry picked from commit ([0-9a-f]{7,40})", proc.stdout))


def pr_commits_for_cherrypick(api, workspace: str, pr: dict) -> list[str]:
    """Resolve commits to cherry-pick using backport-action's auto strategy."""
    pr_number = pr.get("number")
    merge_sha = pr.get("merge_commit_sha")
    if not merge_sha:
        raise GitError("merged PR has no merge_commit_sha")
    if not resolve_ref(workspace, f"{merge_sha}^{{commit}}"):
        raise GitError(f"merge commit {merge_sha} is not available locally")
    parents_line = git(workspace, "rev-list", "--parents", "-n", "1", merge_sha).stdout.strip()
    parents = parents_line.split()[1:]
    if len(parents) > 1:
        out = git(workspace, "rev-list", "--reverse", "--no-merges", f"{merge_sha}^1..{merge_sha}^2").stdout
        merge_commits = [line.strip() for line in out.splitlines() if line.strip()]
        if merge_commits:
            return merge_commits
        raise GitError("merged PR contains only merge commits; cherry-pick it manually")

    pull_commit_count = int(pr.get("commits") or 0)
    if pull_commit_count <= 1:
        return [merge_sha]

    def associated(sha: str) -> bool:
        return any(p.get("number") == pr_number for p in api.get_commit_pulls(sha))

    if parents:
        first_parent = parents[0]
        if associated(first_parent) and associated(merge_sha):
            out = git(workspace, "rev-list", "--reverse", f"{merge_sha}~{pull_commit_count}..{merge_sha}").stdout
            commits = [line.strip() for line in out.splitlines() if line.strip()]
            if commits:
                return commits
        if not associated(first_parent) and associated(merge_sha):
            return [merge_sha]

    commits = []
    missing = []
    for item in api.list_pull_commits(pr_number):
        sha = item.get("sha")
        if not sha:
            continue
        if resolve_ref(workspace, f"{sha}^{{commit}}"):
            commits.append(sha)
        else:
            missing.append(sha)
    if missing:
        raise GitError("PR commits are not available locally: " + ", ".join(missing))
    if commits:
        return commits
    raise GitError("could not determine commits to cherry-pick for this PR")
