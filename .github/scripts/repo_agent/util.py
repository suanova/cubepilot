"""Shared helpers for agent flows."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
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


def run_verify_command(cwd: str, command: str, timeout: int = 900) -> tuple[bool, str]:
    if not command or not command.strip():
        return True, ""
    home = tempfile.mkdtemp(prefix="repo-agent-verify-")
    orig_home = os.environ.get("HOME", "/tmp")
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": home,
        "LANG": "C.UTF-8",
    }
    for key in (
        "GOROOT",
        "GOPATH",
        "GOMODCACHE",
        "GOCACHE",
        "GOTOOLCHAIN",
        "GOPROXY",
        "GOSUMDB",
        "NPM_CONFIG_CACHE",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    env.setdefault("GOPATH", os.path.join(orig_home, "go"))
    env.setdefault("GOMODCACHE", os.path.join(env["GOPATH"], "pkg", "mod"))
    env.setdefault("GOCACHE", os.path.join(orig_home, ".cache", "go-build"))
    env.setdefault("NPM_CONFIG_CACHE", os.path.join(orig_home, ".npm"))
    proc = None
    try:
        try:
            proc = subprocess.Popen(
                ["sh", "-c", command],
                cwd=cwd,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            return False, f"could not start verification command: {exc}"
        try:
            out, _ = proc.communicate(timeout=timeout)
            return proc.returncode == 0, tail(out or "", 4000)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            return False, f"verification command timed out after {timeout}s"
    finally:
        shutil.rmtree(home, ignore_errors=True)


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
