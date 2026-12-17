"""Validate a comment command and emit parsed outputs for the workflow."""

from __future__ import annotations

import base64
import json
import os
import re
import sys

from .commands import CHERRYPICK_COMMANDS, CommandError, parse_comment
from .github_api import GitHub, GitHubError
from .gitutil import branch_exists_remote, is_main_or_release_branch, validate_branch_name


def _write_outputs(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        for key, value in values.items():
            print(f"{key}={value}")
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            if "\n" in value:
                raise ValueError(f"output {key} contains a newline")
            fh.write(f"{key}={value}\n")


_QUEUE_MARKER_RE = re.compile(r"<!-- repo-agent-queue: ([A-Za-z0-9+/=]+) -->")
_BOT_LOGINS = ("github-actions[bot]", "suanova-bot[bot]")


def _encode_queue_marker(comment_id: int, targets: list[str], author: str) -> str:
    payload = json.dumps(
        {"comment_id": comment_id, "targets": targets, "author": author},
        separators=(",", ":"),
    ).encode("utf-8")
    return f"<!-- repo-agent-queue: {base64.b64encode(payload).decode('ascii')} -->"


def _decode_queue_markers(comments: list[dict]) -> list[dict]:
    by_id: dict[int, dict] = {}
    for comment in comments:
        comment_id = comment.get("id")
        if isinstance(comment_id, int):
            by_id[comment_id] = comment
    entries: list[dict] = []
    for comment in comments:
        user = comment.get("user") or {}
        if user.get("type") != "Bot" or user.get("login") not in _BOT_LOGINS:
            continue
        if not comment.get("body", "").startswith("Cherry-pick queued:"):
            continue
        for match in _QUEUE_MARKER_RE.finditer(comment.get("body", "")):
            try:
                data = json.loads(base64.b64decode(match.group(1)).decode("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(data, dict):
                continue
            target_list = data.get("targets")
            if not isinstance(target_list, list) or not all(isinstance(t, str) for t in target_list):
                continue
            author = str(data.get("author", ""))
            # Trust a marker only if the referenced user comment is an actual matching /cherrypick.
            source_id = data.get("comment_id")
            source = by_id.get(source_id) if isinstance(source_id, int) else None
            if source is None:
                continue
            source_user = source.get("user") or {}
            if source_user.get("type") == "Bot" or source_user.get("login") != author:
                continue
            try:
                command = parse_comment(source.get("body", ""))
            except CommandError:
                continue
            if command is None or command.kind != "cherrypick" or command.targets != target_list:
                continue
            entries.append(
                {
                    "comment_id": source_id,
                    "targets": target_list,
                    "author": author,
                    "marker_comment_id": comment.get("id"),
                    "marker_body": comment.get("body", ""),
                }
            )
    return entries


def _consume_marker(api: GitHub, marker_id: int, marker_body: str) -> bool:
    body = _QUEUE_MARKER_RE.sub("", marker_body).rstrip()
    if body:
        body += "\n\n"
    body += "_(queued cherry-pick processed)_"
    try:
        api.update_comment(marker_id, body)
    except GitHubError as exc:
        print(f"could not mark queued comment consumed: {exc}", file=sys.stderr)
        return False
    return True


def _handle_merge_event(api: GitHub, repo: str, token: str, workspace: str, pr: dict) -> int:
    if not pr.get("merged"):
        return 0
    number = int(pr["number"])
    try:
        comments = api.list_issue_comments(number, max_pages=None)
    except GitHubError as exc:
        message = f"Cherry-pick queued request could not run: could not list PR comments: {exc}"
        print(message)
        try:
            api.post_comment(number, message)
        except GitHubError:
            pass
        return 1
    entries = _decode_queue_markers(comments)
    if not entries:
        return 0
    base = (pr.get("base") or {}).get("ref") or ""
    if not is_main_or_release_branch(base):
        message = (
            f"Cherry-pick queued request skipped: PR was merged into `{base}`, "
            "not `main` or a `release-*` branch."
        )
        print(message)
        try:
            api.post_comment(number, message)
        except GitHubError as exc:
            print(f"could not post queue skip comment: {exc}", file=sys.stderr)
        for entry in entries:
            marker_id = entry.get("marker_comment_id")
            if marker_id:
                _consume_marker(api, int(marker_id), entry.get("marker_body", ""))
        return 0
    head = (pr.get("head") or {}).get("ref", "")

    targets: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    permissions: dict[str, str] = {}
    consumed: dict[int, dict] = {}
    for entry in entries:
        author = entry["author"]
        entry_targets = [str(t) for t in entry["targets"]]
        entry_error = False
        if not author:
            skipped.append(f"queued request #{entry['comment_id']}: missing author")
        elif author not in permissions:
            try:
                permissions[author] = api.get_permission(author)
            except GitHubError as exc:
                errors.append(
                    f"`{', '.join(entry_targets)}`: could not check permission for {author}: {exc}"
                )
                entry_error = True
        if not entry_error and author:
            if permissions.get(author) not in ("admin", "maintain", "write"):
                skipped.append(
                    f"`{', '.join(entry_targets)}`: {author} no longer has write access"
                )
            else:
                for target in entry_targets:
                    if target in targets:
                        continue
                    if not validate_branch_name(target, workspace):
                        skipped.append(f"`{target}`: invalid branch name")
                        continue
                    if target == base:
                        skipped.append(f"`{target}`: cannot cherry-pick into the PR's base branch")
                        continue
                    if target == head:
                        skipped.append(f"`{target}`: matches this PR's head branch")
                        continue
                    try:
                        exists = branch_exists_remote(repo, token, target)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"could not verify target branch `{target}`: {exc}")
                        entry_error = True
                        continue
                    if not exists:
                        skipped.append(f"`{target}`: branch does not exist")
                        continue
                    targets.append(target)
        marker_id = entry.get("marker_comment_id")
        if not entry_error and marker_id:
            consumed.setdefault(int(marker_id), entry)

    # Do not report a skip for a target that another request runs successfully.
    skipped = [
        line
        for line in dict.fromkeys(skipped)
        if not any(f"`{target}`".lower() in line.lower() for target in targets)
    ]
    if errors or skipped:
        lines = ["Cherry-pick queued request report:"]
        lines.extend(f"- ERROR: {item}" for item in errors)
        lines.extend(f"- SKIPPED: {item}" for item in skipped)
        if errors:
            lines.append("Re-comment `/cherrypick <target>` after the PR is merged to retry failed targets.")
        message = "\n".join(lines)
        print(message)
        try:
            api.post_comment(number, message)
        except GitHubError as exc:
            print(f"could not post queue report comment: {exc}", file=sys.stderr)
    if not targets:
        # No dispatch will run, so terminal skips can be consumed now; failed entries stay retryable.
        for marker_id, entry in consumed.items():
            _consume_marker(api, marker_id, entry.get("marker_body", ""))
        return 1 if errors else 0
    _write_outputs(
        {
            "command": "cherrypick",
            "trigger": "cherrypick",
            "targets": " ".join(targets),
            "instruction_b64": "",
            "base_branch": base,
        }
    )
    # Dispatch is deferred to the cherrypick job; its cleanup step consumes the markers.
    return 0


def consume_queued() -> int:
    token = os.environ.get("GH_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    number_raw = os.environ.get("PR_NUMBER", "")
    if not token or not repo or not number_raw.isdigit():
        print("missing GH_TOKEN, GITHUB_REPOSITORY, or PR_NUMBER", file=sys.stderr)
        return 1
    api = GitHub(token, repo)
    try:
        comments = api.list_issue_comments(int(number_raw), max_pages=None)
    except GitHubError as exc:
        print(f"could not list PR comments: {exc}", file=sys.stderr)
        return 1
    ok = True
    for entry in _decode_queue_markers(comments):
        marker_id = entry.get("marker_comment_id")
        if marker_id and not _consume_marker(api, int(marker_id), entry.get("marker_body", "")):
            ok = False
    return 0 if ok else 1


def _reject(api: GitHub, number: int, body: str) -> None:
    print(body)
    try:
        api.post_comment(number, body)
    except GitHubError as exc:
        print(f"could not post rejection comment: {exc}", file=sys.stderr)


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    workspace = os.environ.get("GITHUB_WORKSPACE", os.getcwd())
    if not token or not repo or not event_path:
        print("missing GH_TOKEN, GITHUB_REPOSITORY, or GITHUB_EVENT_PATH", file=sys.stderr)
        return 1

    with open(event_path, encoding="utf-8") as fh:
        event = json.load(fh)
    if "pull_request" in event and "comment" not in event:
        if event.get("action") != "closed":
            return 0
        return _handle_merge_event(GitHub(token, repo), repo, token, workspace, event["pull_request"])
    issue = event.get("issue", {})
    comment = event.get("comment", {})
    user = comment.get("user", {})
    actor = user.get("login", "")
    if not actor or user.get("type") == "Bot" or actor.endswith("[bot]"):
        return 0
    number = int(issue.get("number") or comment.get("issue_url", "").rsplit("/", 1)[-1])
    body = comment.get("body", "")
    is_pr = "pull_request" in issue

    api = GitHub(token, repo)
    parse_error: CommandError | None = None
    command = None
    try:
        command = parse_comment(body)
    except CommandError as exc:
        parse_error = exc
    if parse_error is None and command is None:
        return 0

    try:
        permission = api.get_permission(actor)
    except GitHubError as exc:
        print(f"permission lookup failed for {actor}: {exc}", file=sys.stderr)
        return 0
    if permission not in ("admin", "maintain", "write"):
        return 0
    if parse_error is not None:
        prefix = (
            "Cherry-pick skipped"
            if body.lstrip("\ufeff \t\r\n").startswith(CHERRYPICK_COMMANDS)
            else "Task skipped"
        )
        _reject(api, number, f"{prefix}: {parse_error}")
        return 0
    assert command is not None

    if command.kind == "cherrypick":
        if not is_pr:
            _reject(api, number, "Cherry-pick skipped: only PR comments can be cherry-picked.")
            return 0
        try:
            pr = api.get_pull(number)
        except GitHubError as exc:
            _reject(api, number, f"Cherry-pick skipped: could not load PR #{number}: {exc}")
            return 0
        base = (pr.get("base") or {}).get("ref") or ""
        if not is_main_or_release_branch(base):
            _reject(
                api,
                number,
                f"Cherry-pick skipped: only PRs merged into main or a release-* branch can be "
                f"cherry-picked (this one targets '{base}').",
            )
            return 0
        head = (pr.get("head") or {}).get("ref", "")
        for target in command.targets:
            if not validate_branch_name(target, workspace):
                _reject(api, number, f"Cherry-pick skipped: '{target}' is not a valid branch name")
                return 0
            if target == base:
                _reject(
                    api,
                    number,
                    f"Cherry-pick skipped: cannot cherry-pick into the PR's base branch '{base}'",
                )
                return 0
            if target == head:
                _reject(
                    api,
                    number,
                    f"Cherry-pick skipped: '{target}' matches this PR's head branch; "
                    "the cherry-pick action would skip it.",
                )
                return 0
            try:
                exists = branch_exists_remote(repo, token, target)
            except Exception as exc:  # noqa: BLE001
                _reject(api, number, f"Cherry-pick skipped: could not verify target branch '{target}': {exc}")
                return 0
            if not exists:
                _reject(api, number, f"Cherry-pick skipped: target branch '{target}' does not exist.")
                return 0
        if not pr.get("merged_at"):
            if pr.get("state") == "open":
                marker = _encode_queue_marker(
                    int(comment.get("id") or 0), command.targets, actor
                )
                message = (
                    f"Cherry-pick queued: will run after PR #{number} is merged "
                    f"(targets: {', '.join(command.targets)}).\n\n{marker}"
                )
                print(message)
                try:
                    api.post_comment(number, message)
                except GitHubError as exc:
                    print(f"could not post queued comment: {exc}", file=sys.stderr)
                    return 1
                return 0
            _reject(api, number, f"Cherry-pick skipped: PR #{number} is not merged.")
            return 0
        _write_outputs(
            {
                "command": "cherrypick",
                "trigger": "cherrypick",
                "targets": " ".join(command.targets),
                "instruction_b64": "",
                "base_branch": base,
            }
        )
        return 0

    # @suanova-bot mention
    llm_base_url = os.environ.get("LLM_BASE_URL", "")
    llm_model = os.environ.get("LLM_MODEL", "")
    llm_api_key_set = os.environ.get("LLM_API_KEY_SET")
    if llm_api_key_set is None:
        llm_api_key_set = "true" if os.environ.get("LLM_API_KEY") else "false"
    if not (llm_base_url and llm_model and llm_api_key_set == "true"):
        _reject(
            api,
            number,
            "Task skipped: LLM is not configured "
            "(set repository variables AGENT_LLM_BASE_URL and AGENT_LLM_MODEL and secret AGENT_LLM_API_KEY).",
        )
        return 0
    base_branch = "main"
    try:
        if is_pr:
            pr = api.get_pull(number)
            base_branch = (pr.get("base") or {}).get("ref") or "main"
        else:
            base_branch = api.get_repo().get("default_branch") or "main"
    except GitHubError as exc:
        _reject(api, number, f"Task skipped: could not load repo context: {exc}")
        return 0
    _write_outputs(
        {
            "command": "task",
            "trigger": command.trigger,
            "targets": "",
            "instruction_b64": base64.b64encode(command.instruction.encode("utf-8")).decode("ascii"),
            "base_branch": base_branch,
        }
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
