"""Seatbelt profile of the kernel: what a manipulated agent must neither read nor change (NOT part of upstream rlm).

Everything else stays allowed, network included. The kernel and all its commands inherit it, and cannot leave it.
Known limits: .git/config and programs of /opt/homebrew stay writable, and what is readable can be sent.
"""
import json
import os
from pathlib import Path

SANDBOX = "/usr/bin/sandbox-exec"
NO_READ = (  # credentials and browser data; relative to the home folder
    ".ssh", ".aws", ".gnupg", ".kube", ".azure", ".config/gcloud", ".docker/config.json", ".netrc", ".git-credentials", ".pypirc",
    ".zsh_history", ".bash_history", ".claude/.credentials.json",
    "Library/Keychains", "Library/Cookies", "Library/Safari", "Library/Containers/com.apple.Safari",
    "Library/Application Support/Google/Chrome", "Library/Application Support/Firefox", "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft Edge", "Library/Application Support/Arc", "Library/Application Support/Chromium",
)
NO_WRITE = (  # what runs, or decides what may run, outside this sandbox
    ".claude.json", ".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude/RTK.md", ".claude/hooks",
    ".claude/mcp_tamtsit.py", ".claude/rlm_vendor", ".claude/repl-venv", ".claude/plugins", ".claude/skills", ".claude/agents",
    ".claude/commands", ".claude/mods", ".claude/tamtsit-unprotected.txt", ".local/bin", "Library/Application Support/Claude/claude_desktop_config.json",
    "Library/LaunchAgents", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".bashrc", ".bash_profile", ".profile", ".gitconfig",
    ".config/git",
)
# Of the project the session is open in. Not of every folder: `git clone` could no longer write what a repository contains.
IN_PROJECT = (".claude/settings.json", ".claude/settings.local.json", ".claude/hooks", ".claude/commands", ".claude/agents", ".claude/skills",
              ".mcp.json", ".git/hooks")


def profile(home: str, project: str) -> str:
    home, project = os.path.realpath(home), os.path.realpath(project)

    def both(path: str) -> list[str]:  # the path itself and, if it is a link, its target
        return list(dict.fromkeys([path, os.path.realpath(path)]))

    no_read = [p for rel in NO_READ for p in both(os.path.join(home, rel))]
    no_write = [p for root, rels in ((home, NO_WRITE), (project, IN_PROJECT)) for rel in rels for p in both(os.path.join(root, rel))]
    parents = {str(a) for p in (*no_read, *no_write) for a in Path(p).parents if a.is_relative_to(home) or a.is_relative_to(project)}

    def rule(kind: str, paths) -> str:
        return " ".join(f"({kind} {json.dumps(p, ensure_ascii=False)})" for p in sorted(paths))

    return f"""(version 1)
(allow default)
(deny file-read* file-write* {rule("subpath", no_read)})
(deny file-write* {rule("subpath", no_write)})
; moving a parent folder would move what it protects
(deny file-write-unlink {rule("literal", parents)})
; ways to have something run outside
(deny appleevent-send)
(deny lsopen)
(deny job-creation)
; setuid, refused in a sandbox; rlm needs it to recognise its own processes
(allow process-exec (literal "/bin/ps") (with no-sandbox))
"""


def wanted(home: str, cwd: str) -> bool:
    """Read by the host, outside the sandbox: only the user can lift it, by REPL_PROTECT=0 or a folder of the list."""
    if os.environ.get("REPL_PROTECT") == "0":
        return False
    try:
        lines = Path(home, ".claude/tamtsit-unprotected.txt").read_text().splitlines()
    except (OSError, ValueError):
        return True
    folders = [os.path.realpath(os.path.expanduser(line.strip())) for line in lines if line.strip() and not line.lstrip().startswith("#")]
    return not any(Path(os.path.realpath(cwd)).is_relative_to(f) for f in folders)
