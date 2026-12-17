"""Resolve failed cherry-pick targets (with agent conflict resolution) and open draft PRs."""

from __future__ import annotations

import os
import re
import sys
import time
from collections import Counter

from .agent import AgentError, run_agent
from .github_api import GitHub, GitHubError
from .gitutil import (
    abort_cherry_pick,
    allowed_lines_for_files,
    commit_already_applied,
    amend_with_assisted_by,
    branch_exists_remote,
    changed_files,
    cherry_pick_refs_in_commits,
    commit_subject,
    delete_remote_branch,
    diff_has_conflict_markers,
    fetch_branch,
    fetch_refs,
    git,
    git_pointer_changed,
    has_conflict_stages,
    has_text_conflict_markers,
    has_unmerged_entries,
    identity_args,
    in_progress_operation,
    is_ancestor,
    is_ignored,
    pr_commits_for_cherrypick,
    push_branch,
    redact_secrets,
    resolve_ref,
    rev_list,
    scan_commit_history_secrets,
    scan_secret_warnings,
    scan_secrets,
    snapshot_git_pointer,
    split_z,
    staged_file_has_conflict_markers,
    unmerged_files,
    worktree_add,
    worktree_remove,
)
from .prompts import conflict_prompt
from .util import job_deadline, pr_link, run_url, tail


def failed_targets(raw: str) -> list[str]:
    targets = []
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped.endswith("=false"):
            continue
        target = stripped[: -len("=false")]
        if target and target not in targets:
            targets.append(target)
    return targets


def shas_from_action_comment(api: GitHub, pr_number: int, run_url_value: str) -> list[str]:
    if not run_url_value:
        return []
    comments = api.list_issue_comments(pr_number)
    candidates = [
        c for c in comments
        if (c.get("user") or {}).get("login") == "suanova-bot[bot]"
        and run_url_value in (c.get("body") or "")
    ]
    for comment in reversed(candidates):
        body = comment.get("body") or ""
        match = re.search(r"git cherry-pick -x ([0-9a-f ]+)", body)
        if match:
            return match.group(1).split()
    return []


def _skip_or_abort(wt: str) -> bool:
    if not in_progress_operation(wt):
        return False
    skip = git(wt, *identity_args(), "cherry-pick", "--skip", check=False)
    if skip.returncode == 0:
        return True
    abort_cherry_pick(wt)
    return False


def _clip(text: str, limit: int = 60000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...(truncated)"


def _staged_snapshot(wt: str) -> dict[str, list[str]]:
    snap: dict[str, list[str]] = {}
    for entry in split_z(git(wt, "ls-files", "-s", "-z").stdout):
        meta, sep, path = entry.partition("\t")
        if not sep or not path:
            continue
        snap.setdefault(path, []).append(meta)
    return {path: sorted(entries) for path, entries in snap.items()}


def _incoming_dropped(wt: str, path: str, sha: str) -> bool:
    full = os.path.join(wt, path)
    head_proc = git(wt, "show", f"HEAD:{path}", check=False, binary=True)
    incoming_proc = git(wt, "show", f"{sha}:{path}", check=False, binary=True)
    if not os.path.isfile(full):
        return incoming_proc.returncode == 0
    try:
        with open(full, encoding="utf-8", errors="ignore") as fh:
            resolved = fh.read().splitlines()
    except OSError:
        return False
    diff = git(
        wt, "--literal-pathspecs", "diff", "--text", "--unified=0", f"{sha}^", sha, "--", path, check=False
    ).stdout
    if not diff.strip():
        return False
    head_lines = (
        head_proc.stdout.decode("utf-8", "ignore").splitlines()
        if head_proc.returncode == 0
        else []
    )
    head_counts = Counter(head_lines)
    resolved_counts = Counter(resolved)
    hunks: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] | None = None
    for line in diff.splitlines():
        if line.startswith("@@"):
            current = []
            hunks.append(current)
            continue
        if current is None:
            continue
        if line.startswith("+"):
            current.append(("+", line[1:]))
        elif line.startswith("-"):
            current.append(("-", line[1:]))
    for hunk in hunks:
        added = [line for op, line in hunk if op == "+"]
        removed = [line for op, line in hunk if op == "-"]
        if added:
            required = Counter(added)
            present_resolved = all(resolved_counts[line] >= count for line, count in required.items())
            present_head = all(head_counts[line] >= count for line, count in required.items())
            if not (present_resolved or present_head):
                return True
        elif removed:
            if all(resolved_counts[line] >= 1 and head_counts[line] >= 1 for line in removed):
                return True
    return False


def _file_matches_ref(wt: str, path: str, ref: str) -> bool | None:
    proc = git(wt, "show", f"{ref}:{path}", check=False, binary=True)
    if proc.returncode != 0:
        return None
    full = os.path.join(wt, path)
    if not os.path.isfile(full):
        return False
    try:
        with open(full, "rb") as fh:
            actual = fh.read()
    except OSError:
        return False
    return actual == proc.stdout


def _attempt(
    workspace: str,
    repo: str,
    target: str,
    shas: list[str],
    pr_number: int,
    pr_title: str,
    claude_bin: str,
    llm: dict[str, str],
    feedback: str,
    token: str = "",
    deadline: float | None = None,
) -> tuple[bool, str, str, str, list[str]]:
    """Try one replay/resolution attempt; returns (ok, state, worktree, summary, resolved_files)."""
    target_ref = f"refs/remotes/origin/{target}"
    if token:
        try:
            fetch_branch(workspace, repo, token, target)
        except Exception as exc:  # noqa: BLE001
            return False, f"could not refresh target branch '{target}': {exc}", "", "", []
    if not resolve_ref(workspace, target_ref):
        return False, f"target branch '{target}' is not available locally", "", "", []
    base_sha = git(workspace, "rev-parse", target_ref).stdout.strip()
    wt = ""
    success = False
    resolved_files: set[str] = set()
    summaries: list[str] = []
    encountered_conflict = False
    skipped_shas: set[str] = set()
    try:
        wt = worktree_add(workspace, target_ref)
        for sha in shas:
            proc = git(wt, *identity_args(), "cherry-pick", "-x", sha, check=False)
            if proc.returncode == 0:
                continue
            conflicting = unmerged_files(wt)
            if not conflicting:
                if in_progress_operation(wt):
                    if not commit_already_applied(wt, target_ref, sha):
                        return False, f"empty cherry-pick for {sha} but the change is not in the target", "", "", []
                    if not _skip_or_abort(wt):
                        return False, f"could not skip/abort cherry-pick for {sha}", "", "", []
                    skipped_shas.add(sha)
                    continue
                return False, f"git cherry-pick failed for {sha}: {tail(proc.stderr, 500)}", "", "", []
            encountered_conflict = True
            resolved_files.update(conflicting)
            if not (llm.get("base_url") and llm.get("model") and llm.get("api_key")):
                return False, "auto-resolution is not configured (AGENT_LLM_BASE_URL / AGENT_LLM_MODEL / AGENT_LLM_API_KEY)", "", "", []
            bad_conflicts = [
                path for path in conflicting
                if not has_conflict_stages(wt, path) or not has_text_conflict_markers(wt, [path])
            ]
            if bad_conflicts:
                return (
                    False,
                    "conflict includes non-text or modify/delete entries that need manual resolution: "
                    + ", ".join(bad_conflicts),
                    "", "", [],
                )
            pre_staged_snap = _staged_snapshot(wt)
            pre_staged_new = set(
                split_z(
                    git(
                        wt, "diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=A"
                    ).stdout
                )
            )
            subjects = {}
            for commit_sha in shas:
                if git(wt, "cat-file", "-e", f"{commit_sha}^{{commit}}", check=False).returncode == 0:
                    subjects[commit_sha] = commit_subject(wt, commit_sha)
            prompt = conflict_prompt(
                repo=repo,
                target_branch=target,
                pr_number=pr_number,
                pr_title=pr_title,
                commits=shas,
                conflicted_files=conflicting,
                commit_subjects=subjects,
                feedback=feedback,
            )
            remaining = (deadline - time.monotonic()) if deadline is not None else 480
            if remaining < 30:
                return False, "time budget exceeded before conflict resolution", "", "", []
            git_snapshot = snapshot_git_pointer(wt)
            try:
                result = run_agent(
                    prompt,
                    wt,
                    claude_bin,
                    llm["model"],
                    llm["base_url"],
                    llm["api_key"],
                    timeout=min(480, int(remaining)),
                )
            except AgentError as exc:
                return False, f"agent failed: {exc}", "", "", []
            if git_pointer_changed(wt, git_snapshot):
                return False, "agent modified worktree .git metadata", "", "", []
            if result.get("status") != "success":
                reason = result.get("summary") or result.get("clarification") or result.get("status")
                return False, f"agent did not resolve the conflict: {reason}", "", "", []
            summaries.append(redact_secrets(result.get("summary", "")))
            allowed_markers = allowed_lines_for_files(wt, conflicting, [target_ref, *shas])
            if staged_file_has_conflict_markers(wt, conflicting, allowed_markers):
                return False, "conflict markers remain after agent resolution", "", "", []
            dropped = [path for path in conflicting if _incoming_dropped(wt, path, sha)]
            if dropped:
                summaries.append(
                    "warning: resolution may have dropped incoming changes for: "
                    + ", ".join(sorted(dropped))
                )
            unstaged_edited = set(split_z(git(wt, "diff", "--name-only", "-z").stdout))
            staged_after_snap = _staged_snapshot(wt)
            staged_changed = {
                path
                for path in set(pre_staged_snap) | set(staged_after_snap)
                if pre_staged_snap.get(path) != staged_after_snap.get(path)
            }
            resolved_files.update(unstaged_edited | staged_changed | set(conflicting))
            # Stage tracked resolutions plus new files the agent explicitly listed.
            declared: set[str] = set()
            for rel in result.get("resolved_files") or []:
                rel = str(rel).strip()
                if not rel:
                    continue
                norm = os.path.normpath(rel)
                if os.path.isabs(rel) or norm == ".." or norm.startswith(".." + os.sep):
                    continue
                if norm == ".git" or norm.startswith(".git" + os.sep):
                    return False, f"resolved_files must not include git metadata: {rel}", "", "", []
                full = os.path.join(wt, norm)
                if (os.path.isdir(full) and not os.path.islink(full)) or norm == ".":
                    return False, f"resolved_files must list files, not directories: {rel}", "", "", []
                if os.path.isfile(full) or os.path.islink(full):
                    if is_ignored(wt, norm):
                        return False, f"resolved_files lists gitignored path: {rel}", "", "", []
                    declared.add(norm)
            staged_new = split_z(
                git(
                    wt, "diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=A"
                ).stdout
            )
            undeclared_staged = [
                path for path in staged_new
                if path not in declared and path not in pre_staged_new
            ]
            if undeclared_staged:
                return (
                    False,
                    "agent staged new files not listed in resolved_files: " + ", ".join(undeclared_staged[:20]),
                    "", "", [],
                )
            git(wt, "add", "-u")
            for norm in sorted(declared):
                git(wt, "--literal-pathspecs", "add", "--", norm)
                resolved_files.add(norm)
            untracked = split_z(git(wt, "ls-files", "--others", "--exclude-standard", "-z").stdout)
            if untracked:
                return (
                    False,
                    "agent left untracked files not part of the resolution: "
                    + ", ".join(untracked[:20])
                    + " (list intended new files in resolved_files or remove scratch files)",
                    "", "", [],
                )
            if has_unmerged_entries(wt):
                return False, "unmerged index entries remain after agent resolution", "", "", []
            staged_empty = git(wt, "diff", "--cached", "--quiet", check=False).returncode == 0
            cont = git(
                wt,
                *identity_args(),
                "cherry-pick",
                "--continue",
                check=False,
                env={"GIT_EDITOR": "true"},
            )
            if cont.returncode != 0:
                if staged_empty and not has_unmerged_entries(wt):
                    if not commit_already_applied(wt, target_ref, sha):
                        return False, f"conflict resolution for {sha} produced an empty change and dropped the incoming edit", "", "", []
                    skip = git(wt, *identity_args(), "cherry-pick", "--skip", check=False)
                    if skip.returncode == 0:
                        skipped_shas.add(sha)
                        continue
                return False, f"git cherry-pick --continue failed: {tail(cont.stderr, 500)}", "", "", []
            amend_with_assisted_by(wt)

        base = target_ref
        if not is_ancestor(wt, base, "HEAD"):
            return False, "target branch is not an ancestor of the generated commits", "", "", []
        if not rev_list(wt, f"{base}..HEAD"):
            return False, "nothing to cherry-pick (target may already contain the change)", "", "", []
        refs = cherry_pick_refs_in_commits(wt, base)
        missing = [
            sha for sha in shas
            if sha not in skipped_shas
            and not any(ref == sha or sha.startswith(ref) or ref.startswith(sha) for ref in refs)
        ]
        if missing:
            return False, "cherry-pick commits are missing from the generated branch: " + ", ".join(missing), "", "", []
        files = changed_files(wt, base)
        if not files:
            return False, "nothing to cherry-pick (empty net change)", "", "", []
        allowed = allowed_lines_for_files(wt, files, [base, *shas])
        if staged_file_has_conflict_markers(wt, files, allowed):
            return False, "conflict markers remain in the generated changes", "", "", []
        if diff_has_conflict_markers(wt, base, allowed):
            return False, "conflict markers remain in the diff", "", "", []
        diff_text = git(wt, "diff", "--text", "--unified=0", f"{base}...HEAD").stdout
        if scan_secrets(diff_text, allowed) or scan_commit_history_secrets(wt, base):
            return False, "possible secret detected in generated changes; refusing to push", "", "", []
        if scan_secret_warnings(diff_text, allowed):
            summaries.append(
                "warning: possible hardcoded credential patterns detected; review carefully"
            )
        if token:
            try:
                fetch_branch(workspace, repo, token, target)
            except Exception as exc:  # noqa: BLE001
                return False, f"could not refresh target branch '{target}': {exc}", "", "", []
            if git(workspace, "rev-parse", target_ref).stdout.strip() != base_sha:
                return False, "target branch moved during cherry-pick; retry", "", "", []
        summary = "; ".join(filter(None, summaries)) or (
            "conflicts resolved by agent" if encountered_conflict else "cherry-pick applied cleanly"
        )
        state = "resolved" if encountered_conflict else "clean"
        success = True
        return True, state, wt, summary, sorted(resolved_files)
    except Exception as exc:  # noqa: BLE001 - convert into a user-facing failure
        return False, f"unexpected error: {exc}", "", "", []
    finally:
        if not success and wt:
            worktree_remove(workspace, wt)


def _try_attempt(
    workspace: str,
    repo: str,
    target: str,
    shas: list[str],
    pr_number: int,
    pr_title: str,
    claude_bin: str,
    llm: dict[str, str],
    deadline: float | None = None,
    token: str = "",
) -> tuple[bool, str, str, str, list[str]]:
    feedback = ""
    last: tuple[bool, str, str, str, list[str]] = (False, "time budget exceeded", "", "", [])
    for attempt in range(1, 3):
        if deadline is not None and time.monotonic() >= deadline:
            return last
        last = _attempt(
            workspace,
            repo,
            target,
            shas,
            pr_number,
            pr_title,
            claude_bin,
            llm,
            feedback,
            token,
            deadline,
        )
        if last[0]:
            return last
        print(f"attempt {attempt} to {target} failed: {redact_secrets(last[1])}")
        retryable = last[1].startswith((
            "agent ",
            "conflict markers remain",
            "conflict resolution for ",
            "resolved_files lists gitignored path",
            "target branch moved during cherry-pick",
            "resolved_files must list files",
            "unmerged index entries remain",
            "git cherry-pick --continue failed",
            "unexpected error",
        ))
        if not retryable:
            return last
        feedback = last[1]
    return last


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    workspace = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
    raw_targets = os.environ.get("TARGETS", "")
    run_url_value = os.environ.get("RUN_URL", "") or run_url()
    claude_bin = os.environ.get("CLAUDE_BIN", "")
    llm = {
        "base_url": os.environ.get("LLM_BASE_URL", ""),
        "model": os.environ.get("LLM_MODEL", ""),
        "api_key": os.environ.get("LLM_API_KEY", ""),
    }
    pr_number = int(os.environ.get("PR_NUMBER", "0"))
    if not token or not repo or not pr_number:
        print("missing GH_TOKEN, GITHUB_REPOSITORY, or PR_NUMBER", file=sys.stderr)
        return 1

    targets = failed_targets(raw_targets)
    if not targets:
        print("no failed cherry-pick targets to process")
        return 0

    api = GitHub(token, repo)
    try:
        fetch_refs(workspace, repo, token, pr_number)
        try:
            shas = shas_from_action_comment(api, pr_number, run_url_value)
        except Exception as exc:  # noqa: BLE001
            print(f"could not read action comment: {redact_secrets(str(exc))}; resolving commits from PR")
            shas = []
        pr = api.get_pull(pr_number)
        pr_title = pr.get("title") or f"PR #{pr_number}"
        if not shas:
            print("no commit list in action comment; resolving commits from PR")
            shas = pr_commits_for_cherrypick(api, workspace, pr)
    except Exception as exc:  # noqa: BLE001
        print(f"could not prepare cherry-pick resolution: {redact_secrets(str(exc))}", file=sys.stderr)
        message = f"Cherry-pick conflict resolution could not start: {redact_secrets(str(exc))}"
        if run_url_value:
            message += f"\nRun: {run_url_value}"
        try:
            api.post_comment(pr_number, redact_secrets(message))
        except Exception:  # noqa: BLE001
            pass
        return 1

    deadline = job_deadline(3000)
    for target in targets:
        branch = f"cherrypick-{pr_number}-to-{target}"
        if time.monotonic() >= deadline:
            try:
                api.post_comment(
                    pr_number,
                    f"Cherry-pick to `{target}` skipped: time budget exceeded before finishing."
                    + (f"\nRun: {run_url_value}" if run_url_value else ""),
                )
            except Exception:  # noqa: BLE001
                pass
            continue
        try:
            if branch_exists_remote(repo, token, branch):
                existing = api.find_pulls_for_branch(branch)
                link = pr_link(repo, existing[0]["number"]) if existing else f"`{branch}`"
                api.post_comment(
                    pr_number,
                    f"Cherry-pick to `{target}` already has branch `{branch}`; see {link}.",
                )
                continue
        except Exception as exc:  # noqa: BLE001
            try:
                api.post_comment(
                    pr_number,
                    redact_secrets(f"Cherry-pick to `{target}` could not check existing branch: {exc}")
                    + (f"\nRun: {run_url_value}" if run_url_value else ""),
                )
            except Exception:  # noqa: BLE001
                pass
            continue
        print(f"resolving cherry-pick to {target} (commits: {' '.join(shas)})")
        try:
            ok, state, wt, summary, resolved_list = _try_attempt(
                workspace,
                repo,
                target,
                shas,
                pr_number,
                pr_title,
                claude_bin,
                llm,
                deadline,
                token,
            )
        except Exception as exc:  # noqa: BLE001
            ok, state, wt, summary, resolved_list = False, f"unexpected error: {exc}", "", "", []
        state = redact_secrets(state)
        summary = redact_secrets(summary)
        pr_title = redact_secrets(pr_title)
        if not ok and state.startswith("nothing to cherry-pick"):
            try:
                api.post_comment(
                    pr_number,
                    f"Cherry-pick to `{target}` not needed: the change is already present on `{target}`.",
                )
            except Exception as exc:  # noqa: BLE001
                print(f"could not post no-op comment: {redact_secrets(str(exc))}", file=sys.stderr)
            continue
        if not ok:
            files: list[str] = []
            try:
                tmp = worktree_add(workspace, f"refs/remotes/origin/{target}")
                try:
                    for sha in shas:
                        proc = git(tmp, *identity_args(), "cherry-pick", "-x", sha, check=False)
                        if proc.returncode == 0:
                            continue
                        files = unmerged_files(tmp)
                        if files:
                            break
                        if in_progress_operation(tmp):
                            _skip_or_abort(tmp)
                finally:
                    worktree_remove(workspace, tmp)
            except Exception:  # noqa: BLE001
                files = []
            lines = [f"Cherry-pick to `{target}` failed; conflicting files:"] if files else [
                f"Cherry-pick to `{target}` failed."
            ]
            if files:
                lines.append("")
                lines.extend(f"- `{path}`" for path in files)
            lines.append("")
            lines.append(f"Reason: {state}")
            if run_url_value:
                lines.append(f"Run: {run_url_value}")
            try:
                api.post_comment(pr_number, _clip(redact_secrets("\n".join(lines))))
            except Exception as exc:  # noqa: BLE001
                print(f"could not post failure comment: {redact_secrets(str(exc))}", file=sys.stderr)
            continue

        branch = f"cherrypick-{pr_number}-to-{target}"
        try:
            if branch_exists_remote(repo, token, branch):
                existing = api.find_pulls_for_branch(branch)
                link = pr_link(repo, existing[0]["number"]) if existing else f"`{branch}`"
                api.post_comment(
                    pr_number,
                    f"Cherry-pick to `{target}` was resolved but branch `{branch}` already exists; "
                    f"not overwriting it. See {link}.",
                )
                worktree_remove(workspace, wt)
                continue
            if not is_ancestor(wt, f"refs/remotes/origin/{target}", "HEAD"):
                raise RuntimeError("target branch is not an ancestor of generated commits")
            if not cherry_pick_refs_in_commits(wt, f"refs/remotes/origin/{target}"):
                raise RuntimeError("generated commits do not contain a cherry-pick reference")
            push_branch(wt, repo, token, branch)
            if state == "resolved":
                banner = (
                    "> [!WARNING]\n"
                    "> Conflicts in this cherry-pick were auto-resolved by the repository agent. "
                    "Review the diff carefully before merging.\n"
                )
            else:
                banner = (
                    "> [!NOTE]\n"
                    "> This cherry-pick was replayed by the repository agent after the backport action failed.\n"
                )
            changed = changed_files(wt, f"refs/remotes/origin/{target}")
            workflow_touched = [f for f in changed if f.startswith(".github/workflows/")]
            body_lines = [banner]
            if workflow_touched:
                body_lines.append(
                    "> [!CAUTION]\n> This change touches GitHub Actions workflow files: "
                    + ", ".join(f"`{p}`" for p in workflow_touched)
                    + "\n"
                )
            body_lines.extend([
                f"Cherry-picked from #{pr_number} onto `{target}`.",
                "",
                f"- Source PR: {pr_link(repo, pr_number)}",
                f"- Commits: `{' '.join(shas)}`",
                f"- Summary: {summary}",
            ])
            if state == "resolved":
                body_lines.append(f"- Model: `{llm.get('model', '')}`")
            if resolved_list:
                body_lines.append("- Auto-resolved files:")
                body_lines.extend(f"  - `{p}`" for p in resolved_list)
            if run_url_value:
                body_lines.append(f"- Run: {run_url_value}")
            if state == "resolved":
                body_lines.append("")
                body_lines.append("Assisted-by: Claude Code")
            try:
                created = api.create_pull(
                    head=branch,
                    base=target,
                    title=redact_secrets(f"[cherrypick {target}] {pr_title}")[:256],
                    body=_clip(redact_secrets("\n".join(body_lines))),
                    draft=True,
                )
            except Exception as exc:
                rolled_back = delete_remote_branch(wt, repo, token, branch)
                if rolled_back:
                    raise
                raise RuntimeError(
                    f"{exc}; rollback failed, branch `{branch}` may remain and need cleanup"
                ) from exc
            pr_html = created.get("html_url") or pr_link(repo, created.get("number", 0))
            if state == "resolved":
                comment = (
                    f"Cherry-pick to `{target}` had conflicts that were auto-resolved by the agent; "
                    f"opened draft PR: {pr_html}\n\nResolved files:\n"
                    + "\n".join(f"- `{p}`" for p in resolved_list)
                    + f"\n\nSummary: {summary}"
                )
            else:
                comment = f"Cherry-pick to `{target}` opened draft PR: {pr_html}\n\nSummary: {summary}"
            if run_url_value:
                comment += f"\nRun: {run_url_value}"
            try:
                api.post_comment(pr_number, _clip(redact_secrets(comment)))
            except Exception as exc:  # noqa: BLE001
                print(f"could not post success comment: {redact_secrets(str(exc))}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"failed to open PR for {target}: {redact_secrets(str(exc))}", file=sys.stderr)
            try:
                api.post_comment(
                    pr_number,
                    redact_secrets(
                        f"Cherry-pick to `{target}` could not open a PR: {exc}"
                        + (f"\nRun: {run_url_value}" if run_url_value else "")
                    ),
                )
            except GitHubError:
                pass
        finally:
            worktree_remove(workspace, wt)
    return 0


if __name__ == "__main__":
    sys.exit(main())
