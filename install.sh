#!/bin/bash
# Installe le serveur MCP py_run (tamtsit) et ses composants pour Claude Code et Claude Desktop.
# Usage : ./install.sh          (demande avant chaque modification de config)
#         ./install.sh --yes    (sans questions ; py_run demandera confirmation à chaque appel)
#         ./install.sh --yes --allow-py-run   (autorise aussi py_run sans confirmation)
#         ./install.sh --no-tests
set -euo pipefail

KIT="$(cd "$(dirname "$0")" && pwd)"
YES=""; ALLOW=""; TESTS=1
for a in "$@"; do
  case "$a" in --yes) YES="--yes" ;; --allow-py-run) ALLOW="--allow-py-run" ;; --no-tests) TESTS=0 ;; *) echo "option inconnue: $a"; exit 2 ;; esac
done
CL="$HOME/.claude"
STAMP="$(date +%Y%m%d-%H%M%S)"
step() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗ %s\033[0m\n' "$*"; exit 1; }
ask()  { [ -n "$YES" ] && return 0; read -r -p "  $1 [o/N] " r; [[ "$r" =~ ^[oOyY] ]]; }

step "1. Prérequis"
[ "$(uname)" = Darwin ] || die "ce kit est prévu pour macOS"
if pgrep -xq Claude || pgrep -qf '(^|/)claude( |$)'; then
  echo "  Claude est ouvert : quitte l'app Claude et toute session « claude » avant de continuer"
  echo "  (sinon Claude peut réécrire ~/.claude.json par-dessus nos changements)."
  ask "Claude est bien fermé ?" || die "installation annulée"
fi
command -v brew >/dev/null || die "Homebrew manquant : installe-le depuis https://brew.sh puis relance ./install.sh"
missing=()
brew list --versions python@3.14 >/dev/null 2>&1 || missing+=(python@3.14)
command -v uv >/dev/null || missing+=(uv)
if [ ${#missing[@]} -gt 0 ]; then
  ask "Installer avec Homebrew : ${missing[*]} ?" || die "prérequis manquants: ${missing[*]}"
  brew install "${missing[@]}"
fi
PY314="$(brew --prefix python@3.14)/bin/python3.14"
[ -x "$PY314" ] || die "python3.14 introuvable ($PY314)"
ok "$("$PY314" --version), uv $(uv --version | awk '{print $2}')"

step "2. Fichiers du serveur dans ~/.claude"
mkdir -p "$CL/hooks" "$CL/tests"
for f in mcp_tamtsit.py rlm_vendor hooks/prefer_py_run.py tests/test_tamtsit.py tests/bench_tokens.py tests/bench_tamtsit.py tests/bench_ab.py tests/bench_taches.py; do
  if [ -e "$CL/$f" ] && ! diff -rq -x __pycache__ "$KIT/payload/claude/$f" "$CL/$f" >/dev/null 2>&1; then
    mv "$CL/$f" "$CL/$f.bak-$STAMP"; echo "  ancienne version gardée: $f.bak-$STAMP"
  fi
  rm -rf "${CL:?}/$f"; cp -R "$KIT/payload/claude/$f" "$CL/$f"
done
ok "serveur, noyau rlm, hook et tests copiés"

step "3. Environnement Python (~/.claude/repl-venv)"
[ -x "$CL/repl-venv/bin/python" ] || uv venv --quiet --python "$PY314" "$CL/repl-venv"
uv pip install --quiet --require-hashes --python "$CL/repl-venv/bin/python" -r "$KIT/payload/requirements.txt"
"$CL/repl-venv/bin/python" -c "import mcp, dill, pymupdf, pymupdf4llm, pptx" || die "import des bibliothèques impossible"
ok "mcp, dill, pymupdf, pymupdf4llm, python-pptx importables"

step "4. deckcraft-cli (facultatif, rendu des slides)"
if command -v deckcraft-cli >/dev/null; then
  ok "$(deckcraft-cli --version)"
else
  echo "  absent : py_run fonctionne sans lui, sauf l'aperçu des présentations."
  echo "  Pour l'ajouter plus tard : https://github.com/storytold/deckcraft/releases"
fi

step "5. Configuration de Claude Code et Claude Desktop"
"$CL/repl-venv/bin/python" "$KIT/payload/merge_config.py" "$HOME" $YES $ALLOW

step "6. Vérification"
cd "$HOME" && REPL_NO_RESTORE=1 "$CL/repl-venv/bin/python" - "$CL" <<'PY' || die "le serveur ne répond pas correctement à py_run"
import asyncio, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
async def main():
    p = StdioServerParameters(command=f"{sys.argv[1]}/repl-venv/bin/python", args=[f"{sys.argv[1]}/mcp_tamtsit.py"])
    async with stdio_client(p) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        out = (await s.call_tool("py_run", {"code": "40+2"})).content[0].text
        assert out.strip().endswith("42"), out
asyncio.run(asyncio.wait_for(main(), 90))
PY
ok "le serveur répond (py_run 40+2 → 42)"
if [ "$TESTS" = 1 ]; then
  echo "  suite de tests e2e (≈ 3 min)…"
  (cd "$CL/tests" && "$CL/repl-venv/bin/python" -m unittest test_tamtsit 2>&1 | tail -3)
fi

step "Terminé"
echo "  Ouvre Claude : l'outil py_run (serveur « tamtsit ») doit apparaître dans /mcp (Claude Code)"
echo "  et dans Réglages > Développeur (Claude Desktop)."
