#!/usr/bin/env python3
"""PreToolUse(Bash) nudge: multi-step shell work belongs in the persistent REPL (`py_run`).

Non-blocking and fail-open: prints an additionalContext hint for compound commands,
at most once per RATE_SECONDS, and otherwise stays silent. Never denies or rewrites.
"""
import json
import re
import sys
import time
from pathlib import Path

RATE_SECONDS = 90
STATE = Path.home() / ".claude" / "state" / "prefer_py_run.last"
HINT = (
    "Hint: this is multi-step shell work. Prefer one `py_run` call "
    "(persistent REPL: `await bash(...)`, asyncio.gather, variables) over chained Bash."
)
COMPOUND = re.compile(r"&&|\|\||;|\|\s*(grep|rg|sed|awk|head|tail|sort|uniq|wc|xargs|jq|cut|tr)\b|\bfor\b.+\bdo\b|\bwhile\b|\$\(")
READERS = re.compile(r"^\s*(cat|grep|rg|find|head|tail|sed|awk)\b")


def main() -> None:
    try:
        data = json.load(sys.stdin)
        if data.get("tool_name") != "Bash":
            return
        cmd = (data.get("tool_input") or {}).get("command", "")
        if not (COMPOUND.search(cmd) or (READERS.match(cmd) and len(cmd.split()) > 4)):
            return
        now = time.time()
        if STATE.exists() and now - STATE.stat().st_mtime < RATE_SECONDS:
            return
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.touch()
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": HINT}}))
    except Exception:
        return  # fail open


if __name__ == "__main__":
    main()
