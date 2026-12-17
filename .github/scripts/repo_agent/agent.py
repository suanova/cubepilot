"""Run the headless Claude Code CLI with a sanitized environment."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile

from .gitutil import BOT_EMAIL, BOT_NAME

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["success", "answered", "needs_clarification", "failed"],
        },
        "summary": {"type": "string"},
        "answer": {"type": "string"},
        "pr_title": {"type": "string"},
        "pr_body": {"type": "string"},
        "action": {"type": "string", "enum": ["task", "cherrypick"]},
        "target_branch": {"type": "string"},
        "clarification": {"type": "string"},
        "resolved_files": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "summary"],
}


class AgentError(RuntimeError):
    pass


def _clean_child_env(base_url: str, api_key: str, model: str, claude_bin: str) -> tuple[dict[str, str], str]:
    home = tempfile.mkdtemp(prefix="repo-agent-home-")
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    bindir = os.path.dirname(os.path.abspath(claude_bin))
    if bindir and bindir not in path.split(":"):
        path = f"{bindir}:{path}"
    env = {
        "PATH": path,
        "HOME": home,
        "LANG": "C.UTF-8",
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_AUTH_TOKEN": api_key,
        "ANTHROPIC_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "GIT_AUTHOR_NAME": BOT_NAME,
        "GIT_AUTHOR_EMAIL": BOT_EMAIL,
        "GIT_COMMITTER_NAME": BOT_NAME,
        "GIT_COMMITTER_EMAIL": BOT_EMAIL,
        "GIT_TERMINAL_PROMPT": "0",
    }
    return env, home


def _extract_structured(stdout: str) -> dict:
    try:
        payload = json.loads(stdout.strip())
    except json.JSONDecodeError as exc:
        raise AgentError(f"Claude CLI returned non-JSON output: {stdout[-1000:]}") from exc
    if isinstance(payload, dict):
        if payload.get("is_error"):
            raise AgentError(f"Claude CLI error: {payload.get('result') or payload}")
        structured = payload.get("structured_output")
        if isinstance(structured, dict):
            return structured
        result_text = payload.get("result")
        if isinstance(result_text, dict):
            return result_text
        if isinstance(result_text, str):
            return _parse_json_text(result_text)
    if isinstance(payload, list):
        for item in reversed(payload):
            if isinstance(item, dict) and isinstance(item.get("structured_output"), dict):
                return item["structured_output"]
            if isinstance(item, dict) and item.get("type") == "result" and isinstance(item.get("result"), str):
                try:
                    return _parse_json_text(item["result"])
                except AgentError:
                    continue
    raise AgentError("Claude CLI output did not contain a structured result")


def _parse_json_text(text: str) -> dict:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise AgentError("could not parse structured JSON from agent response")
        try:
            value = json.loads(stripped[start : end + 1])
        except json.JSONDecodeError as exc:
            raise AgentError("could not parse structured JSON from agent response") from exc
    if not isinstance(value, dict):
        raise AgentError("agent structured result is not an object")
    return value


def validate_result(result: dict) -> dict:
    status = result.get("status")
    if status not in ("success", "answered", "needs_clarification", "failed"):
        raise AgentError(f"agent returned invalid status: {status!r}")
    if not isinstance(result.get("summary"), str):
        raise AgentError("agent result is missing a summary")
    for key in ("answer", "clarification", "pr_title", "pr_body", "target_branch"):
        value = result.get(key)
        if value is not None and not isinstance(value, str):
            raise AgentError(f"agent result field {key!r} must be a string")
    action = result.get("action")
    if action is not None and action not in ("task", "cherrypick"):
        raise AgentError(f"agent returned invalid action: {action!r}")
    resolved = result.get("resolved_files")
    if resolved is not None and (
        not isinstance(resolved, list) or not all(isinstance(path, str) for path in resolved)
    ):
        raise AgentError("agent result field 'resolved_files' must be a list of strings")
    return result


def run_agent(
    prompt: str,
    cwd: str,
    claude_bin: str,
    model: str,
    base_url: str,
    api_key: str,
    timeout: int = 1200,
) -> dict:
    if not model:
        raise AgentError("AGENT_LLM_MODEL is not configured")
    if not base_url:
        raise AgentError("AGENT_LLM_BASE_URL is not configured")
    if not api_key:
        raise AgentError("AGENT_LLM_API_KEY is not configured")
    if not claude_bin or not os.path.exists(claude_bin):
        raise AgentError("Claude Code CLI is not installed")

    env, home = _clean_child_env(base_url, api_key, model, claude_bin)
    cmd = [
        claude_bin,
        "-p",
        "--model",
        model,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(RESULT_SCHEMA, separators=(",", ":")),
        "--tools",
        "Read,Edit,Write,Glob,Grep",
        "--allowedTools",
        "Read,Edit,Write,Glob,Grep",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--restricted",
        "--safe-mode",
    ]
    proc = None
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            raise AgentError(f"could not start Claude CLI: {exc}") from exc
        try:
            stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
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
            raise AgentError(f"Claude CLI timed out after {timeout}s") from exc
    finally:
        shutil.rmtree(home, ignore_errors=True)

    if proc.returncode != 0:
        err = (stderr or "").strip()[-2000:]
        out = (stdout or "").strip()[-2000:]
        raise AgentError(f"Claude CLI exited with {proc.returncode}: {err or out}")
    try:
        result = _extract_structured(stdout or "")
    except AgentError:
        if stderr:
            raise AgentError(f"{stderr.strip()[-2000:]}")
        raise
    return validate_result(result)
