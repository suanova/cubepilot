"""Parse comment commands for the repo agent workflow."""

from __future__ import annotations

from dataclasses import dataclass, field
import shlex

CHERRYPICK_COMMANDS = ("/cherrypick", "/cherry-pick")
TASK_COMMAND = "/task"
# @suanova-bot is the canonical handle; @suanova-agent is accepted as an alias.
MENTIONS = ("@suanova-bot", "@suanova-agent")

MAX_INSTRUCTION_CHARS = 16000


class CommandError(ValueError):
    """The comment looks like a command but is malformed."""


@dataclass
class Command:
    kind: str  # "cherrypick" or "task"
    trigger: str  # "cherrypick", "task", or "mention"
    targets: list[str] = field(default_factory=list)
    instruction: str = ""


def _parse_quoted(text: str) -> tuple[str, str]:
    quote = text[0]
    out: list[str] = []
    i = 1
    while i < len(text):
        ch = text[i]
        if quote == '"' and ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in ('"', "\\"):
                out.append(nxt)
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if ch == quote:
            return "".join(out), text[i + 1 :]
        out.append(ch)
        i += 1
    raise CommandError("unterminated quoted instruction")


def _parse_instruction(after: str, label: str) -> str:
    after = after.lstrip(" \t")
    if not after:
        raise CommandError(f"expected an instruction after {label}")
    if after[0] in ('"', "'"):
        instruction, trailing = _parse_quoted(after)
        if trailing.strip():
            raise CommandError("unexpected text after the closing quote")
    else:
        instruction = after.strip()
    if not instruction:
        raise CommandError(f"expected an instruction after {label}")
    if len(instruction) > MAX_INSTRUCTION_CHARS:
        raise CommandError(f"instruction is too long (max {MAX_INSTRUCTION_CHARS} characters)")
    return instruction


def _first_token(first_line: str) -> str:
    token = first_line.split(None, 1)[0] if first_line.strip() else ""
    return token


def parse_comment(body: str) -> Command | None:
    """Return the parsed command, or None when the comment is not a command."""
    text = body.lstrip("﻿")
    if not text:
        return None

    first_line, _, _ = text.partition("\n")
    first_line = first_line.rstrip("\r")
    token = _first_token(first_line)

    if token in CHERRYPICK_COMMANDS:
        rest_line = first_line[len(token) :]
        try:
            parts = shlex.split(rest_line, posix=True)
        except ValueError as exc:
            raise CommandError(f"could not parse target branches: {exc}") from exc
        if not parts:
            raise CommandError("expected '/cherrypick <target-branch>...' or '/cherry-pick <target-branch>...' on the first line")
        targets: list[str] = []
        for branch in parts:
            if not branch:
                continue
            if branch.startswith("-"):
                raise CommandError(f"'{branch}' is not a valid branch name")
            if branch not in targets:
                targets.append(branch)
        if not targets:
            raise CommandError("expected '/cherrypick <target-branch>...' or '/cherry-pick <target-branch>...' on the first line")
        return Command(kind="cherrypick", trigger="cherrypick", targets=targets)

    if token == TASK_COMMAND:
        instruction = _parse_instruction(text[len(token) :], TASK_COMMAND)
        return Command(kind="task", trigger="task", instruction=instruction)

    for mention in MENTIONS:
        if text.startswith(mention) and (
            len(text) == len(mention) or text[len(mention)].isspace() or text[len(mention)] in (":", ",")
        ):
            after = text[len(mention) :]
            after = after.lstrip(" \t")
            if after.startswith((":", ",")):
                after = after[1:].lstrip(" \t")
            instruction = _parse_instruction(after, mention)
            return Command(kind="task", trigger="mention", instruction=instruction)

    # A malformed command that still matched the workflow trigger prefix.
    if first_line.startswith(CHERRYPICK_COMMANDS) or first_line.startswith(MENTIONS):
        raise CommandError(
            "expected '/cherrypick <target-branch>...', '/cherry-pick <target-branch>...', "
            "'/task \"<instruction>\"' or '@suanova-bot <instruction>'"
        )
    if first_line.startswith(TASK_COMMAND):
        raise CommandError(f"expected '{TASK_COMMAND} \"<instruction>\"'")
    return None
