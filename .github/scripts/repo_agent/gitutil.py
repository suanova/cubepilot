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

_KEY_CORE = (
    r"(?:api[_-]?keys?|secret[_-]?keys?|private[_-]?keys?|signing[_-]?keys?"
    r"|secrets?|tokens?|passwords?|passwds?)"
)
_KEY_SUFFIX = r"(?:[._/\-][A-Za-z0-9_]{1,32}){0,4}"
_KEY_FULL = _KEY_CORE + _KEY_SUFFIX
_KEY_NAMES = r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{0,64}" + _KEY_FULL
HIGH_CONFIDENCE_PATTERNS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),
    re.compile(
        r"""(?i:["']?authorization["']?[ \t]*[:=][ \t]*["']?(?:bearer|basic|digest|token)[ \t]+"""
        r"""(?![$<{])(?![A-Z0-9_]*_[A-Z0-9_]*(?:[ \t"']|$))[^\s"']{8,}["']?)"""
    ),
]
_KEY_PREFIX = r"(?i:[\"']?(?:" + _KEY_NAMES + r")[\"']?)[ \t]*[:=][ \t]*"
_VALUE_TOKEN = r"[A-Za-z0-9_\-+/=.~%@:!&|`]"
GENERIC_SECRET_PATTERNS = [
    re.compile(_KEY_PREFIX + r'"(?:[^"\\\n]|\\.){24,}"'),
    re.compile(_KEY_PREFIX + r"'(?:[^'\\\n]|\\.){24,}'"),
    re.compile(_KEY_PREFIX + r"`[^`\n]{24,}`"),
    re.compile(_KEY_PREFIX + _VALUE_TOKEN + r"{24,}[ \t]*(?:[,;}].*|#.*)?$"),
]
SECRET_PATTERNS = HIGH_CONFIDENCE_PATTERNS + GENERIC_SECRET_PATTERNS
SECRET_MULTILINE_PATTERNS = [
    re.compile(
        r"""(?i:["']?(?:""" + _KEY_NAMES + r""")["']?)[ \t]*:[ \t]*"""
        r"""(?:[|>](?:[-+]?[0-9]?|[0-9][-+]?)[ \t]*(?:#.*)?)?(?:\n[ \t]*(?:#.*)?)*\n"""
        r"""[ \t]*(?:["'][^"'\n]{24,}["']|"""
        + _VALUE_TOKEN
        + r"""{24,}[ \t]*(?:[,;]?[ \t]*(?:#.*)?)?$)""",
        re.MULTILINE,
    ),
]
_YAML_KEY_RE = re.compile(
    r"""(?i)^[ \t]*(?:-[ \t]+)?["']?[A-Za-z0-9_./\-]{0,64}""" + _KEY_FULL + r"""["']?[ \t]*:"""
)
_KEY_ASSIGN_RE = re.compile(r"""(?i:[\"']?(?:""" + _KEY_NAMES + r""")[\"']?)[ \t]*[:=][ \t]*""")
_TQ_D = chr(34) * 3
_TQ_S = chr(39) * 3
_PEM_COMPLETE_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----.*?-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----",
    re.DOTALL,
)


class GitError(RuntimeError):
    pass


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LANG": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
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
    input_text: str | None = None,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_clean_env(env),
        input=input_bytes if input_bytes is not None else input_text,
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


def is_main_or_release_branch(branch: str) -> bool:
    return branch == "main" or (branch.startswith("release-") and branch[8:9].isdigit())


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
    if proc.returncode == 0:
        return True
    if proc.returncode == 2:
        return False
    raise GitError(f"git ls-remote failed for {branch}: {proc.stderr.strip()}")


def fetch_branch(workspace: str, repo: str, token: str, branch: str) -> None:
    url = repo_url(repo)
    git(
        workspace,
        "fetch",
        "--quiet",
        url,
        f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
        env=auth_env(token, repo),
        check=True,
    )


def _worktree_gitdir(wt: str) -> str | None:
    path = os.path.join(wt, ".git")
    try:
        if not os.path.isfile(path):
            return None
        with open(path, encoding="utf-8") as fh:
            content = fh.read().strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        return None
    target = content[len("gitdir:") :].strip()
    if not os.path.isabs(target):
        target = os.path.normpath(os.path.join(wt, target))
    return target


def snapshot_git_pointer(wt: str) -> bytes | None:
    import hashlib

    digest = hashlib.sha256()
    pointer = os.path.join(wt, ".git")
    try:
        if os.path.isfile(pointer):
            with open(pointer, "rb") as fh:
                digest.update(fh.read())
        else:
            return None
    except OSError:
        return None
    gitdir = _worktree_gitdir(wt)
    if gitdir:
        dirs = [gitdir]
        commondir_file = os.path.join(gitdir, "commondir")
        if os.path.isfile(commondir_file):
            try:
                with open(commondir_file, "rb") as fh:
                    raw = fh.read()
                digest.update(b"commondir\0" + raw)
                common = raw.decode("utf-8", "ignore").strip()
                if not os.path.isabs(common):
                    common = os.path.normpath(os.path.join(gitdir, common))
                dirs.append(common)
            except OSError:
                pass
        for base in dirs:
            for name in ("HEAD", "config", "config.worktree", "index", "packed-refs"):
                full = os.path.join(base, name)
                if os.path.isfile(full):
                    try:
                        with open(full, "rb") as fh:
                            digest.update(full.encode() + b"\0" + fh.read())
                    except OSError:
                        pass
        for base in dirs:
            for subdir in ("refs", "info", "hooks"):
                tree_dir = os.path.join(base, subdir)
                if os.path.isdir(tree_dir):
                    for root, _dirs, files in os.walk(tree_dir):
                        for name in sorted(files):
                            full = os.path.join(root, name)
                            try:
                                with open(full, "rb") as fh:
                                    digest.update(full.encode() + b"\0" + fh.read())
                            except OSError:
                                pass
    return digest.digest()


def git_pointer_changed(wt: str, snapshot: bytes | None) -> bool:
    current = snapshot_git_pointer(wt)
    if snapshot is None:
        return os.path.exists(os.path.join(wt, ".git"))
    return current != snapshot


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
            "--quiet",
            url,
            f"+refs/pull/{pr_number}/head:refs/repo-agent/pr/{pr_number}/head",
            env=env,
            check=True,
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


def split_z(output: str) -> list[str]:
    return [item for item in output.split("\0") if item]


def unmerged_files(wt: str) -> list[str]:
    proc = git(wt, "diff", "--name-only", "-z", "--diff-filter=U")
    return split_z(proc.stdout)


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


def _files_have_marker(
    wt: str,
    files: list[str],
    marker: re.Pattern,
    allowed_lines: dict[str, set[str]] | None = None,
) -> bool:
    for path in files:
        full = os.path.join(wt, path)
        if not os.path.isfile(full):
            continue
        allowed = allowed_lines.get(path, set()) if allowed_lines else set()
        try:
            with open(full, encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if marker.match(line):
                        if line.rstrip("\r\n") in allowed:
                            continue
                        return True
        except OSError:
            continue
    return False


def has_conflict_stages(wt: str, path: str) -> bool:
    proc = git(wt, "--literal-pathspecs", "ls-files", "-u", "-z", "--", path)
    stages = set()
    for entry in split_z(proc.stdout):
        meta, sep, entry_path = entry.partition("\t")
        if not sep or entry_path != path:
            continue
        parts = meta.split()
        if len(parts) >= 3:
            stages.add(parts[2])
    return "2" in stages and "3" in stages


def has_text_conflict_markers(wt: str, files: list[str]) -> bool:
    return _files_have_marker(wt, files, _LENIENT_MARKER)


def staged_file_has_conflict_markers(
    wt: str, files: list[str], allowed_lines: dict[str, set[str]] | None = None
) -> bool:
    return _files_have_marker(wt, files, _LENIENT_MARKER, allowed_lines)


def diff_has_conflict_markers(
    wt: str, base_ref: str, allowed_lines: dict[str, set[str]] | None = None
) -> list[str]:
    import ast

    proc = git(wt, "diff", "--text", "--unified=0", f"{base_ref}...HEAD")
    bad = []
    current_file = ""
    in_hunk = False
    for line in proc.stdout.splitlines():
        if line.startswith("diff --git "):
            current_file = ""
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                spec = line[4:].strip()
                if spec.startswith('"'):
                    try:
                        decoded = ast.literal_eval(spec)
                    except Exception:
                        decoded = spec.strip('"')
                    current_file = decoded[2:] if decoded.startswith("b/") else decoded
                elif spec.startswith("b/"):
                    current_file = spec[2:]
            continue
        if line.startswith("+") and not line.startswith("+++"):
            content = line[1:]
            if _LENIENT_MARKER.match(content):
                allowed = allowed_lines.get(current_file, set()) if allowed_lines else set()
                if content.rstrip("\r") in allowed:
                    continue
                bad.append(content)
    return bad



def allowed_lines_for_files(wt: str, files: list[str], refs: list[str]) -> dict[str, set[str]]:
    allowed: dict[str, set[str]] = {}
    for ref in dict.fromkeys(refs):
        for path in files:
            proc = git(wt, "show", f"{ref}:{path}", check=False, binary=True)
            if proc.returncode != 0:
                continue
            text = proc.stdout.decode("utf-8", "ignore")
            allowed.setdefault(path, set()).update(
                line.rstrip("\r") for line in text.splitlines()
            )
    return allowed


def _added_lines_by_file(
    diff_text: str, allowed_lines: dict[str, set[str]] | None = None
) -> dict[str, list[tuple[str, bool]]]:
    import ast

    added_by_file: dict[str, list[tuple[str, bool]]] = {}
    current_file = ""
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            current_file = ""
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                spec = line[4:].strip()
                if spec == "/dev/null":
                    current_file = ""
                elif spec.startswith('"'):
                    try:
                        decoded = ast.literal_eval(spec)
                    except Exception:
                        decoded = spec.strip('"')
                    current_file = decoded[2:] if decoded.startswith("b/") else decoded
                elif spec.startswith("b/"):
                    current_file = spec[2:]
            continue
        if not line.startswith("+"):
            continue
        content = line[1:].rstrip("\r")
        allowed = allowed_lines.get(current_file, set()) if allowed_lines is not None else set()
        is_allowed = allowed_lines is not None and content in allowed
        added_by_file.setdefault(current_file, []).append((content, is_allowed))
    return added_by_file


def scan_secrets(diff_text: str, allowed_lines: dict[str, set[str]] | None = None) -> list[str]:
    added_by_file = _added_lines_by_file(diff_text, allowed_lines)
    all_lines = [line for lines in added_by_file.values() for line, _ in lines]
    hits = []
    for pattern in HIGH_CONFIDENCE_PATTERNS:
        if any(pattern.search(line) for line in all_lines):
            hits.append(pattern.pattern)
    return hits


def scan_secret_warnings(
    diff_text: str, allowed_lines: dict[str, set[str]] | None = None
) -> list[str]:
    added_by_file = _added_lines_by_file(diff_text, allowed_lines)
    hits: list[str] = []
    for lines in added_by_file.values():
        untrusted = [line for line, is_allowed in lines if not is_allowed]
        for pattern in GENERIC_SECRET_PATTERNS:
            if any(pattern.search(line) for line in untrusted):
                hits.append(pattern.pattern)
        allowed_flags = [is_allowed for _, is_allowed in lines]
        chunk = "\n".join(line for line, _ in lines)
        for pattern in SECRET_MULTILINE_PATTERNS:
            for match in pattern.finditer(chunk):
                start_line = chunk.count("\n", 0, match.start())
                end_line = chunk.count("\n", 0, max(match.start(), match.end() - 1))
                if all(allowed_flags[i] for i in range(start_line, end_line + 1)):
                    continue
                hits.append(pattern.pattern)
                break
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


def _flow_scan_line(
    line: str, depth: int, quote: str | None = None, escaped: bool = False
) -> tuple[int, str | None, bool]:
    idx = 0
    while idx < len(line):
        ch = line[idx]
        if quote:
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch == "#" and (idx == 0 or line[idx - 1] in " \t"):
            break
        elif ch in ('"', "'") and (
            idx == 0 or line[idx - 1] in " \t:[{,=("
        ):
            quote = ch
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        idx += 1
    return depth, quote, escaped


def _redact_pem(text: str) -> str:
    redacted = _PEM_COMPLETE_RE.sub("[REDACTED]", text)
    lines = redacted.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "-----BEGIN " in line and "PRIVATE KEY" in line:
            header = re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----", line)
            if not header:
                out.append(line)
                i += 1
                continue
            out.append(line[: header.start()] + "[REDACTED]" + line[len(line.rstrip("\r\n")) :])
            i += 1
            while i < len(lines):
                newline = lines[i][len(lines[i].rstrip("\r\n")) :]
                raw_line = lines[i].lstrip(" \t")
                if raw_line[:1] in "+-" and not raw_line.startswith("---"):
                    raw_line = raw_line[1:]
                stripped = raw_line.strip()
                if stripped.startswith("-----END ") and "PRIVATE KEY" in stripped:
                    out.append("[REDACTED]" + newline)
                    i += 1
                    break
                if (
                    stripped == ""
                    or re.match(
                        r"^(?:Version|Comment|Hash|MessageID|Proc-Type|DEK-Info|Charset): ",
                        stripped,
                    )
                    or re.match(r"^[A-Za-z0-9+/=]{4,}$", stripped)
                ):
                    out.append("[REDACTED]" + newline)
                    i += 1
                    continue
                break
            continue
        out.append(line)
        i += 1
    return "".join(out)


def _scan_quote_line(line: str, delim: str, escaped: bool = False) -> tuple[bool, bool]:
    if len(delim) == 3:
        return delim in line, False
    if delim == '"':
        idx = 0
        while idx < len(line):
            ch = line[idx]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                return True, False
            idx += 1
        return False, escaped
    idx = 0
    if delim == "`":
        return "`" in line, False
    while idx < len(line):
        if line[idx] == "'":
            if idx + 1 < len(line) and line[idx + 1] == "'":
                idx += 2
                continue
            return True, False
        idx += 1
    return False, False


def _scan_quoted(rest: str, delim: str) -> tuple[bool, str]:
    body = rest[len(delim) :]
    closed, _ = _scan_quote_line(body, delim, False)
    if not closed:
        return False, body
    idx = body.find(delim) if len(delim) == 3 else None
    if idx is None:
        if delim == '"':
            escaped = False
            pos = 0
            while pos < len(body):
                ch = body[pos]
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    idx = pos
                    break
                pos += 1
        else:
            pos = 0
            while pos < len(body):
                if body[pos] == delim:
                    if delim == "'" and pos + 1 < len(body) and body[pos + 1] == "'":
                        pos += 2
                        continue
                    idx = pos
                    break
                pos += 1
    return True, body[: idx or 0]


def _quote_state(rest: str) -> tuple[bool, str, bool]:
    for delim in (_TQ_D, _TQ_S, '"', "'"):
        if rest.startswith(delim):
            closed, escaped_end = _scan_quote_line(rest[len(delim) :], delim, False)
            return (not closed), delim, escaped_end
    return False, "", False


def _strip_yaml_prefix(rest: str) -> str:
    while rest[:1] in ("&", "!"):
        parts = rest.split(None, 1)
        if len(parts) < 2:
            break
        rest = parts[1]
    return rest


def _is_inside_quotes(line: str, pos: int) -> bool:
    quote: str | None = None
    escaped = False
    idx = 0
    while idx < pos and idx < len(line):
        ch = line[idx]
        if quote:
            if quote == '"' and escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
        elif ch == "#" and (idx == 0 or line[idx - 1] in " \t"):
            return False
        elif ch in ('"', "'") and (
            idx == 0 or line[idx - 1] in " \t:=,[{("
        ):
            quote = ch
        idx += 1
    return quote is not None


def _redact_line_secrets(line: str) -> str:
    newline = line[len(line.rstrip("\r\n")):]
    for match in _KEY_ASSIGN_RE.finditer(line):
        rest = _strip_yaml_prefix(line[match.end():].strip())
        if not rest:
            continue
        quote_delim = next((d for d in (_TQ_D, _TQ_S, '"', "'", "`") if rest.startswith(d)), "")
        if quote_delim:
            _, value = _scan_quoted(rest, quote_delim)
            if len(value) >= 24 or re.search(r"""["'][^"'\n]{24,}["']""", rest):
                return line[: match.start()] + "[REDACTED]" + newline
            continue
        candidate = rest.lstrip("([{")
        token_match = re.match(_VALUE_TOKEN + r"{1,}", candidate)
        if token_match:
            token = token_match.group(0)
            after = candidate[len(token):]
            if len(token) >= 24 and not after.startswith("("):
                return line[: match.start()] + "[REDACTED]" + newline
    return line


def redact_secrets(text: str) -> str:
    redacted = _redact_pem(text)
    for pattern in HIGH_CONFIDENCE_PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    lines = redacted.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped_line = line.rstrip("\r\n")
        yaml_match = _YAML_KEY_RE.match(stripped_line)
        if yaml_match:
            rest = _strip_yaml_prefix(stripped_line[yaml_match.end() :].strip())
            unterminated, quote_delim, quote_escaped = _quote_state(rest)
            is_flow = rest.startswith(("{", "["))
            block_like = (
                rest == ""
                or rest.startswith(("|", ">"))
                or unterminated
                or rest.startswith("#")
                or is_flow
                or bool(re.fullmatch(r"[&!]\S*", rest))
            )
            if block_like:
                key_match = _KEY_ASSIGN_RE.search(line)
                prefix = (
                    line[: key_match.start()]
                    if key_match
                    else line[: len(line) - len(line.lstrip(" \t"))]
                )
                newline = line[len(stripped_line) :]
                out.append(prefix + "[REDACTED]" + newline)
                indent = line[: len(line) - len(line.lstrip(" \t"))]
                after_indent = stripped_line[len(indent) :]
                key_col = len(indent)
                if after_indent.startswith("-") and (
                    len(after_indent) == 1 or after_indent[1] in " \t"
                ):
                    rest_after_dash = after_indent[1:]
                    key_col += 1 + len(rest_after_dash) - len(rest_after_dash.lstrip(" \t"))
                is_block_scalar = rest.startswith(("|", ">"))
                flow_depth, flow_quote, flow_escaped = (
                    _flow_scan_line(rest, 0) if is_flow else (0, None, False)
                )
                quote = quote_delim if unterminated else None
                escaped_state = quote_escaped
                j = i + 1
                while j < len(lines):
                    nxt = lines[j]
                    nxt_newline = nxt[len(nxt.rstrip("\r\n")) :]
                    if flow_depth > 0:
                        out.append("[REDACTED]" + nxt_newline)
                        flow_depth, flow_quote, flow_escaped = _flow_scan_line(
                            nxt, flow_depth, flow_quote, flow_escaped
                        )
                        j += 1
                        if flow_depth <= 0:
                            break
                        continue
                    if quote is not None:
                        out.append("[REDACTED]" + nxt_newline)
                        closed, _ = _scan_quote_line(nxt, quote, False)
                        if closed:
                            j += 1
                            break
                        j += 1
                        continue
                    if nxt.strip() == "":
                        out.append(nxt)
                        j += 1
                        continue
                    nxt_indent = len(nxt) - len(nxt.lstrip(" \t"))
                    nxt_body = nxt.lstrip(" \t").rstrip("\r\n")
                    if nxt_body.startswith("#") and not is_block_scalar:
                        out.append(_redact_line_secrets(nxt))
                        j += 1
                        continue
                    if nxt_indent == key_col and nxt_body == "-":
                        out.append(nxt)
                        j += 1
                        continue
                    if nxt_indent == key_col and nxt_body.startswith("- "):
                        out.append(nxt[:nxt_indent] + "[REDACTED]" + nxt_newline)
                        j += 1
                        continue
                    if nxt_indent <= key_col:
                        break
                    out.append(nxt[:nxt_indent] + "[REDACTED]" + nxt_newline)
                    j += 1
                i = j
                continue
        assign = _KEY_ASSIGN_RE.search(line)
        if assign and not _is_inside_quotes(line, assign.end()):
            rest = _strip_yaml_prefix(line[assign.end() :].strip())
            if rest.startswith(("{", "[")):
                newline = line[len(stripped_line) :]
                out.append(line[: assign.start()] + "[REDACTED]" + newline)
                flow_depth, flow_quote, flow_escaped = _flow_scan_line(rest, 0)
                j = i + 1
                while flow_depth > 0 and j < len(lines):
                    nxt = lines[j]
                    nxt_newline = nxt[len(nxt.rstrip("\r\n")) :]
                    out.append("[REDACTED]" + nxt_newline)
                    flow_depth, flow_quote, flow_escaped = _flow_scan_line(
                        nxt, flow_depth, flow_quote, flow_escaped
                    )
                    j += 1
                i = j
                continue
            unterminated, quote_delim, quote_escaped = _quote_state(rest)
            preceding = line[: assign.start()].rstrip()
            if preceding and preceding[-1] in "?&=/":
                unterminated = False
            if unterminated:
                newline = line[len(stripped_line) :]
                out.append(line[: assign.start()] + "[REDACTED]" + newline)
                escaped_state = quote_escaped
                j = i + 1
                while j < len(lines):
                    nxt = lines[j]
                    nxt_newline = nxt[len(nxt.rstrip("\r\n")) :]
                    out.append("[REDACTED]" + nxt_newline)
                    closed, _ = _scan_quote_line(nxt, quote_delim, False)
                    if closed:
                        j += 1
                        break
                    j += 1
                i = j
                continue
        out.append(_redact_line_secrets(line))
        i += 1
    return "".join(out)


def commit_already_applied(wt: str, base_ref: str, sha: str) -> bool:
    if is_ancestor(wt, sha, base_ref):
        return True
    # A single-parent source commit with no file changes has nothing to cherry-pick.
    parents = git(wt, "rev-list", "--parents", "-n", "1", sha, check=False).stdout.split()
    if len(parents) == 2:
        file_diff = git(wt, "diff", "--name-only", "-z", f"{sha}^", sha, check=False)
        if file_diff.returncode == 0 and not file_diff.stdout.strip("\0"):
            return True
    for ref in (base_ref, "HEAD"):
        proc = git(wt, "cherry", ref, sha, check=False)
        if proc.returncode == 0 and any(
            line.strip().startswith("- ")
            and (
                sha.startswith(line.strip().split()[-1])
                or line.strip().split()[-1].startswith(sha)
            )
            for line in proc.stdout.splitlines()
        ):
            return True
    # A combined/edited version of the change may not match patch-id; test whether
    # the incoming diff can be reverse-applied to the current worktree.
    patch = git(wt, "diff", "--binary", f"{sha}^", sha, check=False, binary=True)
    if patch.returncode == 0 and patch.stdout.strip():
        applied = git(
            wt,
            "apply",
            "--reverse",
            "--check",
            "--whitespace=nowarn",
            "-",
            input_bytes=patch.stdout,
            check=False,
            binary=True,
        )
        if applied.returncode == 0:
            return True
    return False


def delete_remote_branch(wt: str, repo: str, token: str, branch: str) -> bool:
    proc = git(
        wt,
        *identity_args(),
        "push",
        "--no-verify",
        repo_url(repo),
        f":refs/heads/{branch}",
        env=auth_env(token, repo),
        check=False,
    )
    return proc.returncode == 0


def scan_commit_history_secrets(wt: str, base_ref: str) -> list[str]:
    commits = rev_list(wt, f"{base_ref}..HEAD")
    hits: list[str] = []
    for sha in commits:
        diff = git(wt, "show", "--format=", "--text", "--unified=0", sha, check=False).stdout
        for hit in scan_secrets(diff):
            if hit not in hits:
                hits.append(hit)
    return hits


def is_ignored(wt: str, path: str) -> bool:
    proc = git(wt, "check-ignore", "-q", "--", path, check=False)
    return proc.returncode == 0


def changed_files(wt: str, base_ref: str) -> list[str]:
    proc = git(wt, "diff", "--name-only", "--no-renames", "-z", f"{base_ref}...HEAD")
    return split_z(proc.stdout)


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
        out_lines = git(workspace, "rev-list", "--parents", f"{merge_sha}^1..{merge_sha}^2").stdout.splitlines()
        if any(len(line.split()) > 2 for line in out_lines):
            raise GitError("PR branch contains merge commits; cherry-pick it manually")
        merge_commits = [
            line.split()[0] for line in out_lines if line.strip()
        ]
        if not merge_commits:
            raise GitError("merged PR contains only merge commits; cherry-pick it manually")
        return list(reversed(merge_commits))

    pull_commit_count = int(pr.get("commits") or 0)
    if pull_commit_count <= 1:
        return [merge_sha]

    def associated(sha: str) -> bool:
        return any(p.get("number") == pr_number for p in api.get_commit_pulls(sha))

    def pr_commits() -> tuple[list[str], list[str]]:
        found: list[str] = []
        missing: list[str] = []
        for item in api.list_pull_commits(pr_number):
            sha = item.get("sha")
            if not sha:
                continue
            if resolve_ref(workspace, f"{sha}^{{commit}}"):
                found.append(sha)
            else:
                missing.append(sha)
        return found, missing

    if parents:
        chain: list[str] = []
        current = merge_sha
        limit = max(pull_commit_count + 5, 50)
        while len(chain) < limit and associated(current):
            chain.append(current)
            parent_line = git(workspace, "rev-list", "--parents", "-n", "1", current).stdout.split()
            if len(parent_line) < 2:
                break
            current = parent_line[1]
        if chain:
            if len(chain) == 1 and not associated(parents[0]):
                return chain
            if pull_commit_count <= 1 or len(chain) == pull_commit_count:
                return list(reversed(chain))
            found, missing = pr_commits()
            if found and not missing:
                return found
            if missing:
                raise GitError(
                    "PR commits are not available locally: " + ", ".join(missing)
                    + "; cherry-pick it manually"
                )
            raise GitError("PR commit list is incomplete; cherry-pick it manually")
        if pull_commit_count <= 1:
            return [merge_sha]
        found, missing = pr_commits()
        if found and not missing:
            return found
        if missing:
            raise GitError("PR commits are not available locally: " + ", ".join(missing))
        return [merge_sha]

    found, missing = pr_commits()
    if missing:
        raise GitError("PR commits are not available locally: " + ", ".join(missing))
    if found:
        return found
    raise GitError("could not determine commits to cherry-pick for this PR")
