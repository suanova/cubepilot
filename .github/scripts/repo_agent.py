#!/usr/bin/env python3
"""Entry point for the repo agent workflow scripts."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: repo_agent.py <prepare|consume-queue|resolve|task>", file=sys.stderr)
        return 2
    command = sys.argv[1]
    if command == "prepare":
        from repo_agent.prepare import main as run
    elif command == "consume-queue":
        from repo_agent.prepare import consume_queued as run
    elif command == "resolve":
        from repo_agent.resolve import main as run
    elif command == "task":
        from repo_agent.task import main as run
    else:
        print(f"unknown command: {command}", file=sys.stderr)
        return 2
    return run()


if __name__ == "__main__":
    sys.exit(main())
