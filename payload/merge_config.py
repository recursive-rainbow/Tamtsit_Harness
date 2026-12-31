"""Add py_run to the config files of Claude Code and Claude Desktop. Idempotent; backs up every file it changes.

Usage: python merge_config.py HOME [--yes] [--allow-py-run]
--yes answers every question but one: running py_run without confirmation, which needs --allow-py-run.
Touches: ~/.claude.json (MCP server), ~/.claude/settings.json (permission, hook, env),
~/.claude/CLAUDE.md (usage rules),
~/Library/Application Support/Claude/claude_desktop_config.json (MCP server for the Desktop chat). Shows each change and asks before writing.
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

home = Path(sys.argv[1])
yes = "--yes" in sys.argv
allow_py_run = "--allow-py-run" in sys.argv
claude = home / ".claude"
py = str(claude / "repl-venv/bin/python")
stamp = time.strftime("%Y%m%d-%H%M%S")


def confirm(what: str) -> bool:
    if yes:
        return True
    return input(f"{what} [o/N] ").strip().lower() in ("o", "oui", "y", "yes")


def load(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        sys.exit(f"ERREUR: {path} n'est pas du JSON valide, rien n'a été modifié.")


def save(path: Path, data: dict, changes: list[str], agreed: bool = False) -> None:
    if not changes:
        print(f"= {path}: déjà configuré")
        return
    print(f"\n{path}:\n  - " + "\n  - ".join(changes))
    if not agreed and not confirm("Appliquer ces changements ?"):
        print("  ignoré")
        return
    if path.exists() and not Path(f"{path}.bak-{stamp}").exists():  # settings.json is written twice: keep the original
        shutil.copy2(path, f"{path}.bak-{stamp}")
    real = Path(os.path.realpath(path))  # a link to a dotfiles folder stays one
    part = real.with_name(f"{real.name}.part")
    part.touch(mode=0o600)
    part.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    if real.exists():
        shutil.copymode(real, part)
    os.replace(part, real)  # at once: a cut leaves the old file or the new one, never half of it
    print(f"  écrit (sauvegarde: {path.name}.bak-{stamp})" if Path(f"{path}.bak-{stamp}").exists() else "  écrit")


# 1. MCP server (user scope), alwaysLoad keeps py_run in every session's tool list
cj_path = home / ".claude.json"
cj = load(cj_path)
want = {"type": "stdio", "command": py, "args": [str(claude / "mcp_tamtsit.py")], "env": {}, "alwaysLoad": True}
servers = cj.setdefault("mcpServers", {})
changes = [] if servers.get("tamtsit") == want else ["serveur MCP 'tamtsit' (outil py_run)"]
servers["tamtsit"] = want
save(cj_path, cj, changes)

# 2. settings.json: Bash hook, output budget
st_path = claude / "settings.json"
st = load(st_path)
changes = []
hook_cmd = f"'{py}' '{claude / 'hooks/prefer_py_run.py'}'"
pre = st.setdefault("hooks", {}).setdefault("PreToolUse", [])
if not any("prefer_py_run.py" in h.get("command", "") for e in pre for h in e.get("hooks", [])):
    pre.append({"matcher": "Bash", "hooks": [{"type": "command", "command": hook_cmd}]})
    changes.append("hook PreToolUse(Bash) qui suggère py_run")
env = st.setdefault("env", {})  # also py_run's own output budget: without it, only 3,800 characters
if env.get("CTX_REPLACE_TRIGGER_BYTES") != "12000":
    env["CTX_REPLACE_TRIGGER_BYTES"] = "12000"; changes.append("budget de sortie de py_run : CTX_REPLACE_TRIGGER_BYTES=12000")
save(st_path, st, changes)

# 2b. Permission, on its own: refusing it must cost nothing else
st = load(st_path)  # as written: the changes above may have been refused
allow = st.setdefault("permissions", {}).setdefault("allow", [])
if "mcp__tamtsit__*" in allow:
    print("= py_run: déjà autorisé sans confirmation")
elif yes and not allow_py_run:
    print("= py_run: chaque appel demandera confirmation (--allow-py-run pour l'autoriser)")
else:
    allow.append("mcp__tamtsit__*")
    save(st_path, st, ["FACULTATIF : autoriser py_run SANS confirmation. Il exécute n'importe quel code avec vos droits "
                       "(fichiers, réseau, commandes)"], agreed=allow_py_run)

# 3. CLAUDE.md usage rules (between markers, so a re-run does not duplicate them)
md_path = claude / "CLAUDE.md"
rules = (Path(__file__).parent / "CLAUDE-py_run.md").read_text()
current = md_path.read_text() if md_path.exists() else ""
if "<!-- py_run-kit:start -->" in current:
    print(f"= {md_path}: règles déjà présentes")
else:
    print(f"\n{md_path}:\n  - ajouter la section « Execution & token economy (py_run first) »")
    if confirm("Appliquer ?"):
        if md_path.exists():
            shutil.copy2(md_path, f"{md_path}.bak-{stamp}")
        md_path.write_text(current + ("\n\n" if current and not current.endswith("\n\n") else "") + rules)
        print("  écrit")
    else:
        print("  ignoré")

# 4. Claude Desktop (chat). It starts servers in / with a minimal PATH, hence the cd and the env.
cd_path = home / "Library/Application Support/Claude/claude_desktop_config.json"
cd_path.parent.mkdir(parents=True, exist_ok=True)
cd = load(cd_path)
want = {
    "command": "/bin/bash",
    "args": ["-c", 'cd "$HOME" && exec "$0" "$1"', py, str(claude / "mcp_tamtsit.py")],
    "env": {"PATH": f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "CTX_REPLACE_TRIGGER_BYTES": "12000"},
}
servers = cd.setdefault("mcpServers", {})
changes = [] if servers.get("tamtsit") == want else ["Claude Desktop : serveur MCP 'tamtsit' (outil py_run)"]
servers["tamtsit"] = want
save(cd_path, cd, changes)
