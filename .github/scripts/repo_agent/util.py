"""Shared helpers for agent flows."""

from __future__ import annotations

import os
import time


def job_deadline(max_seconds: int = 3000) -> float:
    started = os.environ.get("JOB_STARTED_EPOCH")
    try:
        remaining = float(started) + max_seconds - time.time() if started else max_seconds
    except ValueError:
        remaining = max_seconds
    return time.monotonic() + max(0.0, remaining)


def tail(text: str, limit: int = 2000) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "...(truncated)...\n" + text[-limit:]


def run_url() -> str:
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return ""


def pr_link(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/pull/{number}"


def issue_link(repo: str, number: int) -> str:
    return f"https://github.com/{repo}/issues/{number}"
