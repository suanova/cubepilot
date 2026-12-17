"""Execute an @suanova-bot instruction and open a draft PR when needed."""

from __future__ import annotations

import base64
import os
import random
import string
import sys
import time

from .agent import AgentError, run_agent
from .github_api import GitHub, GitHubError
from .gitutil import (
    BOT_EMAIL,
    BOT_NAME,
    allowed_lines_for_files,
    branch_exists_remote,
    changed_files,
    delete_remote_branch,
    diff_has_conflict_markers,
    fetch_refs,
    git,
    git_pointer_changed,
    has_tracked_changes,
    identity_args,
    is_ancestor,
    is_ignored,
    pr_commits_for_cherrypick,
    push_branch,
    redact_secrets,
    resolve_ref,
    rev_list,
    scan_secret_warnings,
    scan_secrets,
    snapshot_git_pointer,
    split_z,
    validate_branch_name,
    worktree_add,
    worktree_remove,
)
from .prompts import task_prompt
from .resolve import _try_attempt
from .util import issue_link, job_deadline, pr_link, run_url, run_verify_command, tail


class TaskError(RuntimeError):
    pass


def _clean_title(*candidates: object) -> str:
    for candidate in candidates:
        if not candidate:
            continue
        for line in str(candidate).splitlines():
            line = line.strip()
            if line:
                return line[:200]
    return "Agent task"


def _declared_paths(wt: str, result: dict) -> set[str]:
    declared: set[str] = set()
    for rel in result.get("resolved_files") or []:
        rel = str(rel).strip()
        if not rel:
            continue
        norm = os.path.normpath(rel)
        if os.path.isabs(rel) or norm == ".." or norm.startswith(".." + os.sep):
            continue
        if norm == ".git" or norm.startswith(".git" + os.sep):
            raise TaskError(f"resolved_files must not include git metadata: {rel}")
        full = os.path.join(wt, norm)
        if norm == "." or os.path.isdir(full):
            raise TaskError(f"resolved_files must list files, not directories: {rel}")
        if os.path.isfile(full) or os.path.islink(full):
            if is_ignored(wt, norm):
                raise TaskError(f"resolved_files lists gitignored path: {rel}")
            declared.add(norm)
    return declared


def _stage_agent_changes(wt: str, result: dict) -> None:
    declared = _declared_paths(wt, result)
    git(wt, "add", "-u", check=True)
    for path in sorted(declared):
        git(wt, "--literal-pathspecs", "add", "--", path)
    staged_new = split_z(
        git(
            wt, "diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=A"
        ).stdout
    )
    undeclared = [path for path in staged_new if path not in declared]
    if undeclared:
        raise TaskError(
            "agent staged/committed new files not listed in resolved_files: " + ", ".join(undeclared[:20])
        )
    untracked = split_z(git(wt, "ls-files", "--others", "--exclude-standard", "-z").stdout)
    if untracked:
        raise TaskError(
            "agent left untracked files not listed in resolved_files: " + ", ".join(untracked[:20])
        )


def _clip(text: str, limit: int = 50000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...(truncated)"


def _source_markdown(
    api: GitHub,
    comment_api: GitHub,
    number: int,
    is_pr: bool,
    issue: dict,
    pr: dict | None,
    commits: list[str],
) -> str:
    lines = []
    labels = ", ".join((label.get("name") or "") for label in issue.get("labels", []))
    lines.append(f"Source: {'pull request' if is_pr else 'issue'} #{number}")
    lines.append(f"URL: {issue.get('html_url', '')}")
    lines.append(f"State: {issue.get('state', '')}")
    lines.append(f"Author: {(issue.get('user') or {}).get('login', '')}")
    lines.append(f"Title: {issue.get('title', '')}")
    if labels:
        lines.append(f"Labels: {labels}")
    if pr:
        lines.append(f"PR base: {(pr.get('base') or {}).get('ref', '')}")
        lines.append(f"PR head: {(pr.get('head') or {}).get('ref', '')}")
        lines.append(f"PR merged: {bool(pr.get('merged_at'))}")
        lines.append(f"PR merge commit: {pr.get('merge_commit_sha') or ''}")
        try:
            files = api.list_pull_files(number)
            names = [f.get("filename", "") for f in files if f.get("filename")]
            if names:
                lines.append("Changed files (from PR API):")
                lines.extend(f"- {name}" for name in names[:200])
                if len(names) > 200:
                    lines.append(f"- ... and {len(names) - 200} more")
            patch_budget = 40000
            patches = []
            for item in files:
                patch = item.get("patch") or ""
                if not patch or patch_budget <= 0:
                    continue
                piece = patch[:patch_budget]
                patches.append(f"--- {item.get('filename', '')}\n{piece}")
                patch_budget -= len(piece)
            if patches:
                lines.append("PR diff patches (truncated):")
                lines.extend(patches)
        except GitHubError as exc:
            lines.append(f"(could not list PR files: {exc})")
        head_sha = (pr.get("head") or {}).get("sha")
        if head_sha:
            try:
                runs = comment_api.list_check_runs(head_sha)
                if runs:
                    lines.append("CI check runs on the PR head (truncated):")
                    budget = 8000
                    for run in runs[:20]:
                        summary = (
                            f"- {run.get('name')}: status={run.get('status')} "
                            f"conclusion={run.get('conclusion')}"
                        )
                        output = run.get("output") or {}
                        title = output.get("title") or ""
                        text = (output.get("summary") or "")[:1000]
                        snippet = " | ".join(x for x in (title, text) if x)
                        if snippet:
                            summary += f" :: {snippet}"
                        if budget > 0:
                            piece = summary[:budget]
                            lines.append(piece)
                            budget -= len(piece)
                        run_id = run.get("id")
                        if run.get("conclusion") not in (None, "success") and run_id and budget > 0:
                            try:
                                annotations = comment_api.list_check_annotations(int(run_id))
                                for ann in annotations[:5]:
                                    if budget <= 0:
                                        break
                                    ann_text = (
                                        f"  annotation [{ann.get('annotation_level')}] "
                                        f"{ann.get('path')}:{ann.get('start_line')} "
                                        f"{ann.get('message')}"
                                    )
                                    piece = ann_text[:budget]
                                    lines.append(piece)
                                    budget -= len(piece)
                            except GitHubError:
                                pass
                        if budget <= 0:
                            break
            except GitHubError as exc:
                lines.append(f"(could not read CI check runs: {exc})")
    if commits:
        lines.append(f"Commits to cherry-pick: {' '.join(commits)}")
    body = issue.get("body") or ""
    lines.append("")
    lines.append("Description / body:")
    lines.append(body[:40000])
    if len(body) > 40000:
        lines.append("...(body truncated)")
    return _clip("\n".join(lines), 100000)


def _finish_cleanup(workspace: str, wt: str) -> None:
    if wt:
        worktree_remove(workspace, wt)


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    workspace = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
    number = int(os.environ.get("ISSUE_NUMBER", "0"))
    trigger = os.environ.get("TRIGGER", "mention")
    base_branch = os.environ.get("BASE_BRANCH", "main")
    instruction_b64 = os.environ.get("INSTRUCTION_B64", "")
    llm = {
        "base_url": os.environ.get("LLM_BASE_URL", ""),
        "model": os.environ.get("LLM_MODEL", ""),
        "api_key": os.environ.get("LLM_API_KEY", ""),
    }
    claude_bin = os.environ.get("CLAUDE_BIN", "")
    verify_command = os.environ.get("VERIFY_COMMAND", "")
    run_url_value = run_url()
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")

    if not token or not repo or not number or not instruction_b64:
        print("missing required environment for task flow", file=sys.stderr)
        return 1
    instruction = base64.b64decode(instruction_b64).decode("utf-8")
    api = GitHub(token, repo)
    comment_api = GitHub(os.environ.get("COMMENT_TOKEN") or token, repo)
    wt = ""

    def comment(body: str) -> None:
        try:
            comment_api.post_comment(number, _clip(redact_secrets(body), 60000))
        except GitHubError as exc:
            print(f"could not post comment: {redact_secrets(str(exc))}", file=sys.stderr)

    try:
        issue = comment_api.get_issue(number)
        is_pr = "pull_request" in issue
        pr = api.get_pull(number) if is_pr else None
        fetch_refs(workspace, repo, token, number if is_pr else None)

        base_ref = f"refs/remotes/origin/{base_branch}"
        if not resolve_ref(workspace, base_ref):
            raise TaskError(f"base branch '{base_branch}' was not found in the repository")

        commits_to_pick: list[str] = []
        if pr and pr.get("merged_at") and (pr.get("base") or {}).get("ref") == "main":
            try:
                commits_to_pick = pr_commits_for_cherrypick(api, workspace, pr)
            except Exception as exc:  # noqa: BLE001
                print(f"could not resolve PR commits for cherrypick context: {redact_secrets(str(exc))}")

        source = _source_markdown(api, comment_api, number, is_pr, issue, pr, commits_to_pick)
        start_ref = base_ref
        same_repo_open_pr = False
        if is_pr and pr and pr.get("state") == "open":
            head_repo = ((pr.get("head") or {}).get("repo") or {}).get("full_name")
            if head_repo == repo:
                pr_ref = f"refs/repo-agent/pr/{number}/head"
                if not resolve_ref(workspace, pr_ref):
                    raise TaskError("could not fetch the PR head ref for this open PR")
                start_ref = pr_ref
                same_repo_open_pr = True
        wt = worktree_add(workspace, start_ref)
        start_description = (
            f"the source PR head (refs/repo-agent/pr/{number}/head)"
            if same_repo_open_pr
            else f"origin/{base_branch}"
        )
        prompt = task_prompt(
            repo=repo,
            trigger=trigger,
            instruction=instruction,
            source_markdown=source,
            base_branch=base_branch,
            commits_to_cherry_pick=commits_to_pick,
            start_description=start_description,
        )
        task_deadline = job_deadline(3000)
        remaining = task_deadline - time.monotonic()
        if remaining < 30:
            raise TaskError("time budget exceeded before running the agent")
        git_snapshot = snapshot_git_pointer(wt)
        try:
            result = run_agent(
                prompt,
                wt,
                claude_bin,
                llm["model"],
                llm["base_url"],
                llm["api_key"],
                timeout=min(900, int(remaining)),
            )
        except AgentError as exc:
            comment(f"Task failed while running the agent: {exc}" + (f"\nRun: {run_url_value}" if run_url_value else ""))
            return 1
        if git_pointer_changed(wt, git_snapshot):
            raise TaskError("agent modified worktree .git metadata")

        status = result.get("status")
        if status == "answered":
            answer = result.get("answer") or result.get("summary") or "(no answer)"
            comment(answer)
            return 0
        if status == "needs_clarification":
            question = result.get("clarification") or result.get("summary") or "Could you clarify the request?"
            comment(question)
            return 0
        if status == "failed":
            comment("Task failed: " + (result.get("summary") or "agent reported failure"))
            return 0
        if status != "success":
            raise TaskError(f"unexpected agent status: {status!r}")

        action = result.get("action") or "task"
        resolved_files = [str(p) for p in (result.get("resolved_files") or [])]
        summary_text = result.get("summary", "")
        already_verified = False
        cherrypick_resolved = False
        if action == "cherrypick":
            if not is_pr or not pr:
                raise TaskError("cherry-pick action is only valid on a pull request comment")
            if not pr.get("merged_at"):
                raise TaskError(f"PR #{number} is not merged; cannot cherry-pick")
            pr_source_base = (pr.get("base") or {}).get("ref")
            if pr_source_base != "main":
                raise TaskError(
                    f"only PRs merged into main can be cherry-picked (this one targets '{pr_source_base}')"
                )
            target = str(result.get("target_branch") or "").strip()
            if not validate_branch_name(target, workspace):
                raise TaskError(f"agent returned an invalid target branch: {target!r}")
            if target == "main":
                raise TaskError("cannot cherry-pick into main")
            head_ref = (pr.get("head") or {}).get("ref")
            if target == head_ref:
                raise TaskError(f"target '{target}' matches this PR's head branch")
            target_ref = f"refs/remotes/origin/{target}"
            if not resolve_ref(workspace, f"{target_ref}^{{commit}}"):
                raise TaskError(f"target branch '{target}' does not exist")
            if not commits_to_pick:
                raise TaskError("could not determine commits to cherry-pick for this PR")
            if (
                has_tracked_changes(wt)
                or git(wt, "ls-files", "--others", "--exclude-standard", "-z").stdout.strip("\0")
            ):
                raise TaskError("agent modified files during a cherry-pick request; expected orchestration only")
            branch = f"cherrypick-{number}-to-{target}"
            if branch_exists_remote(repo, token, branch):
                existing = api.find_pulls_for_branch(branch)
                link = pr_link(repo, existing[0]["number"]) if existing else f"`{branch}`"
                comment(f"Task result not pushed: branch `{branch}` already exists. See {link}.")
                return 0
            source_title = pr.get("title") or f"PR #{number}"
            ok, state, new_wt, summary, resolved_list = _try_attempt(
                workspace,
                repo,
                target,
                commits_to_pick,
                number,
                source_title,
                claude_bin,
                llm,
                verify_command,
                task_deadline,
                token,
            )
            if not ok:
                if state.startswith("nothing to cherry-pick"):
                    comment(
                        f"Cherry-pick not needed: the change from #{number} is already present on `{target}`."
                    )
                    return 0
                raise TaskError(f"cherry-pick failed: {state}")
            worktree_remove(workspace, wt)
            wt = new_wt
            branch = f"cherrypick-{number}-to-{target}"
            pr_base = target
            pr_title = f"[cherrypick {target}] {source_title}"[:256]
            pr_body = result.get("pr_body") or ""
            base_for_diff = target_ref
            resolved_files = list(resolved_list) if state == "resolved" else []
            summary_text = summary
            already_verified = bool(verify_command)
            cherrypick_resolved = state == "resolved"
        else:
            if not is_ancestor(wt, start_ref, "HEAD"):
                raise TaskError("agent's commits are not based on the starting branch")
            ahead_commits = rev_list(wt, f"{start_ref}..HEAD")
            if ahead_commits:
                base_sha = git(wt, "rev-parse", start_ref).stdout.strip()
                first_line = git(wt, "rev-list", "--reverse", "--parents", f"{start_ref}..HEAD").stdout.splitlines()[0]
                first_parts = first_line.split()
                if len(first_parts) < 2 or first_parts[1] != base_sha:
                    raise TaskError("agent's commits are not directly based on the starting branch")
                if git(wt, "rev-list", "--merges", f"{start_ref}..HEAD").stdout.strip():
                    raise TaskError("generated branch contains merge commits")
                identities = git(wt, "log", "--format=%ae%x00%ce", f"{start_ref}..HEAD").stdout.splitlines()
                for identity in identities:
                    parts = identity.split("\x00")
                    if len(parts) != 2 or parts[0] != BOT_EMAIL or parts[1] != BOT_EMAIL:
                        raise TaskError("generated commits are not authored by the agent")
            suffix = (run_id or _random_suffix()) + (
                f"-{run_attempt}" if run_id and run_attempt else ""
            )
            base_for_diff = start_ref
            pr_base = base_branch
            if same_repo_open_pr:
                head_ref = (pr.get("head") or {}).get("ref")
                if head_ref:
                    pr_base = head_ref
            branch = f"task-{number}-{suffix}"
            pr_title = _clean_title(result.get("pr_title"), result.get("summary"), f"Agent task for #{number}")
            pr_body = result.get("pr_body") or result.get("summary") or ""
            ahead = rev_list(wt, f"{start_ref}..HEAD")
            if ahead:
                git(wt, "reset", "--soft", start_ref)
            _stage_agent_changes(wt, result)
            if not git(wt, "diff", "--cached", "--name-only").stdout.strip():
                raise TaskError("agent produced no changes")
            body_text = redact_secrets(pr_body).strip()
            if "assisted-by: claude code" not in body_text.lower():
                body_text = f"{body_text}\n\nAssisted-by: Claude Code".strip()
            bot_signoff = f"Signed-off-by: {BOT_NAME} <{BOT_EMAIL}>"
            if bot_signoff not in body_text.splitlines():
                body_text = f"{body_text}\n\n{bot_signoff}".strip()
            commit_msg = f"{redact_secrets(pr_title)}\n\n{body_text}"
            git(wt, *identity_args(), "commit", "--no-verify", "-m", commit_msg)

        files = changed_files(wt, base_for_diff)
        if not files:
            raise TaskError("agent produced no committable diff")
        incoming_refs = commits_to_pick if action == "cherrypick" else []
        allowed = allowed_lines_for_files(wt, files, [base_for_diff, *incoming_refs])
        if diff_has_conflict_markers(wt, base_for_diff, allowed):
            raise TaskError("generated diff contains conflict markers")
        diff_text = git(wt, "diff", "--unified=0", f"{base_for_diff}...HEAD").stdout
        hits = scan_secrets(diff_text, allowed)
        if hits:
            raise TaskError("possible secret detected in generated changes; refusing to push")
        if action != "cherrypick" and scan_secret_warnings(diff_text, allowed):
            summary_text = (
                f"{summary_text} (warning: possible hardcoded credential patterns; review carefully)"
            ).strip()
        if verify_command and not already_verified:
            remaining = task_deadline - time.monotonic()
            if remaining < 30:
                raise TaskError("time budget exceeded before verification")
            ok, output = run_verify_command(wt, verify_command, timeout=min(300, int(remaining)))
            if not ok:
                raise TaskError(f"verification command failed:\n{tail(output, 1500)}")

        if branch_exists_remote(repo, token, branch):
            existing = api.find_pulls_for_branch(branch)
            link = pr_link(repo, existing[0]["number"]) if existing else f"`{branch}`"
            comment(f"Task result not pushed: branch `{branch}` already exists. See {link}.")
            return 0

        push_branch(wt, repo, token, branch)
        workflow_touched = [f for f in files if f.startswith(".github/workflows/")]
        if action == "cherrypick" and cherrypick_resolved:
            banner = (
                "> [!WARNING]\n"
                "> Conflicts in this cherry-pick were auto-resolved by the repository agent. "
                "Review the diff carefully before merging.\n"
            )
        else:
            banner = (
                "> [!WARNING]\n"
                "> This PR was generated by the repository agent from a comment instruction. "
                "Review the changes carefully before merging.\n"
            )
        source_link = pr_link(repo, number) if is_pr else issue_link(repo, number)
        body_lines = [banner]
        if workflow_touched:
            body_lines.append(
                "> [!CAUTION]\n> This change touches GitHub Actions workflow files: "
                + ", ".join(f"`{p}`" for p in workflow_touched)
                + "\n"
            )
        body_lines.extend([
            f"Generated from {source_link} ({trigger}).",
            "",
            f"- Source: {source_link}",
            f"- Base branch: `{pr_base}`",
            f"- Model: `{llm.get('model', '')}`",
            f"- Summary: {summary_text}",
        ])
        body_lines.append(f"- Instruction: {instruction.splitlines()[0][:500]}")
        if resolved_files and action == "cherrypick":
            body_lines.append("- Auto-resolved files:")
            body_lines.extend(f"  - `{p}`" for p in resolved_files)
        if verify_command:
            body_lines.append(f"- Verification: `{verify_command}` passed")
        body_lines.append("- Changed files:")
        body_lines.extend(f"  - `{p}`" for p in files[:200])
        if len(files) > 200:
            body_lines.append(f"  - ... and {len(files) - 200} more")
        if pr_body:
            body_lines.extend(["", pr_body])
        if run_url_value:
            body_lines.append(f"\nRun: {run_url_value}")
        body_lines.append("\nAssisted-by: Claude Code")
        try:
            created = api.create_pull(
                head=branch,
                base=pr_base,
                title=redact_secrets(pr_title),
                body=_clip(redact_secrets("\n".join(body_lines)), 60000),
                draft=True,
            )
        except Exception:
            delete_remote_branch(wt, repo, token, branch)
            raise
        html = created.get("html_url") or pr_link(repo, created.get("number", 0))
        comment(
            f"Opened draft PR: {html}\n\nSummary: {summary_text}"
            + (f"\nRun: {run_url_value}" if run_url_value else "")
        )
        return 0
    except (TaskError, GitHubError, Exception) as exc:  # noqa: BLE001
        print(f"task failed: {redact_secrets(str(exc))}", file=sys.stderr)
        comment(f"Task failed: {exc}" + (f"\nRun: {run_url_value}" if run_url_value else ""))
        return 1
    finally:
        _finish_cleanup(workspace, wt)


def _random_suffix() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(random.choice(alphabet) for _ in range(8))


if __name__ == "__main__":
    sys.exit(main())
