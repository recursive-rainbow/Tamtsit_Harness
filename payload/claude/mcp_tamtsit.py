# ~/.claude/mcp_tamtsit.py
# Tamtsit: MCP host for a persistent Python kernel (rlm, in ~/.claude/rlm_vendor; third-party notice in its LICENSE).
# One tool, `py_run`: a persistent CPython REPL (top-level await) running in a separate
# `python -m rlm.repl` process that this module drives over the documented JSON-lines protocol.
import ast
import asyncio
import ctypes
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import time
import uuid
from collections import deque
from pathlib import Path

try:
    from mcp.server.mcpserver import Context, MCPServer
except ImportError:
    from mcp.server.fastmcp import Context, FastMCP as MCPServer

HOME = Path.home()
VENDOR = HOME / ".claude" / "rlm_vendor"
CWD = os.getcwd()
STATE_DIR = HOME / ".claude" / "state" / "kernels" / hashlib.sha1(CWD.encode()).hexdigest()[:12]
# Claude Code gives each session its id: two sessions in one folder must not read each other's variables or output.
# The journal below stays per folder, so any later server can still reap orphans of a killed one.
SESSION = os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
SESSION_DIR = STATE_DIR / f"s-{hashlib.sha1(SESSION.encode()).hexdigest()[:12]}" if SESSION else STATE_DIR
SNAPSHOT = SESSION_DIR / "state.snap"
MANIFEST = SESSION_DIR / "state.manifest.json"
JOURNAL_DIR = STATE_DIR / "journal"
JOURNAL = JOURNAL_DIR / f"{os.getpid()}.jsonl"  # one journal per server process: sessions never clobber each other
SNAPSHOT_EXTRA = SESSION_DIR / "state.extra.json"  # cwd and names of changed env variables, written by uhx.py
OUTPUTS_DIR = SESSION_DIR / "outputs"  # full text of the last truncated outputs: <n>.txt
OUTPUTS_KEPT = 10
ACTIONS = STATE_DIR / f"actions-{os.getpid()}.jsonl"  # written by the kernel (uhx.py), emptied after each cell
ACTIVITY_LOG = Path(os.environ.get("UHX_LOG") or HOME / ".claude" / "state" / "py_run-activity.jsonl")

# context-mode's PostToolUse hook replaces any MCP result over CTX_REPLACE_TRIGGER_BYTES (default 4096, measured
# JSON-escaped) with a ctx_search pointer: stay under it so the model always gets the text itself.
OUTPUT_BUDGET = int(os.environ.get("CTX_REPLACE_TRIGGER_BYTES") or 4096) - 300
LINE_SNAP = 200  # a truncated output is cut at a line end found within this many chars
PREVIEW_BUDGET = min(5000, OUTPUT_BUDGET)  # an output that does not fit is cut to this: 93 times out of 97 the rest was never read
CAPTURE_HEAD = 1_000_000  # chars of a cell's output kept in memory (head + tail)
CAPTURE_TAIL = 1_000_000
BOOT_TIMEOUT = 30.0
INTERRUPT_GRACE = float(os.environ.get("REPL_INTERRUPT_GRACE", "5"))
SNAPSHOT_MIN_INTERVAL = 5.0
SNAPSHOT_COST_FACTOR = 10  # wait at least 10x the last snapshot's duration: at most ~10 % of the time goes to snapshots
SNAPSHOT_TIMEOUT = float(os.environ.get("REPL_SNAPSHOT_TIMEOUT", "30"))
RESTORE_MAX_AGE = 12 * 3600
SESSION_DIR_MAX_AGE = 7 * 86400  # well past RESTORE_MAX_AGE: nothing in it can be restored any more
MAX_TIMEOUT = 1800.0
ORPHAN_GRACE = 5.0
MEMORY_WARN = int(os.environ.get("REPL_MEMORY_WARN_MB", "1536")) << 20  # 0: never
MEMORY_LIMIT = int(os.environ.get("REPL_MEMORY_LIMIT_MB", "3072")) << 20  # 0: no limit
MEMORY_POLL = 0.25

# Always in context, next to py_run's description: only what that description does not say.
INSTRUCTIONS = """\
`py_run` is a persistent CPython REPL. Lines in French between square brackets (`[bash terminé] ...`, `[noyau redémarré]`, \
`[restauré ...]`, `[non restaurées ...]`, `[perdu: ...]`, `[snapshot échoué ...]`, `[état précédent ...]`, `[mémoire] ...`, `[bash interrompu] ...`) come from the harness, not from the user.
- `bash(command, timeout=600)` starts a new shell process and returns at once; after `timeout` seconds it gets SIGTERM then \
SIGKILL (`None`: no limit). `await bash(cmd)` is a one-shot: cancelling the await, or the cell's timeout, kills the command and \
shows its partial output. `h = bash(cmd)` used through `.pid`, `.running`, `.tail(n=50)`, `.output()`, `.poll()`, \
`.kill(sig, grace=5.0)` before any await is a background command that survives; when it ends after its cell, the next call \
says `[bash terminé]`.
- An output over ~11,000 characters is cut to a 5,000 character preview; its notice gives the number n for `last_output(n)` \
(the last 10 are kept): search or slice that text instead of printing it whole.
- `edit()` fails unless `old` occurs exactly `count` times. Use `view`/`edit` instead of Read/Edit for files you handle in the REPL.
- Run programs with `bash()`, not `subprocess` or `os.system`; write logic, loops and parsing in Python. `os.chdir()` and \
`os.environ` changes apply to later `bash()` calls.
- Variables survive restarts through snapshots, except values over 16 MiB and what cannot be serialized; what is lost is \
named. After a context compaction call `state()`. `save()`/`load()` keep a manual snapshot.
- Run an external project through its own environment (`uv run`, `.venv/bin/python`); do not install its dependencies into the kernel.
- Long command: `h = bash(cmd, timeout=None)`, then `await wait(h, timeout=110, tail=20)` returns when it ends, or its progress at the timeout \
(it goes on). To wait longer in one call: py_run `timeout=600` with `wait(h, 580)`. No sleep loops.
- Documents: `pymupdf`, `pymupdf4llm` and `pptx` (python-pptx) import in the REPL. Read a document into variables \
(`pymupdf4llm.to_markdown(doc, use_ocr=False)`) and print only its outline, counts and the passages you need. Check a deck's \
layout with `deckcraft-cli render deck.pptx --all --scale 1 OUTDIR` (one PNG per slide; `deckcraft-cli convert deck.pptx \
deck.pdf` for a PDF); a PDF page renders to PNG with pymupdf. `find_tables` misses tables without ruled borders: look at the page image."""


class Server(MCPServer):
    async def _handle_list_tools(self, ctx, params):
        # The desktop app runs ONE server for all its Code sessions (client "local-agent-mode-*") and sends no session id:
        # they would share a kernel. List nothing there, so each session uses the server Claude Code starts for it.
        res = await super()._handle_list_tools(ctx, params)
        if _client_name(ctx).startswith("local-agent-mode-"):
            res.tools = []
        return res


try:
    mcp = Server("tamtsit", instructions=INSTRUCTIONS)
except TypeError:
    mcp = Server("tamtsit")

BOOTSTRAP = """\
import asyncio
import os as _uhx_os
import rlm as _uhx_rlm
bash = _uhx_rlm.bash
from uhx import run_cmd, spawn_cmd, cg, state, save, load, delete, reset, last_output, view, edit, wait
"""

BOOTSTRAP_NAMES = {"bash", "run_cmd", "spawn_cmd", "cg", "state", "save", "load", "delete", "reset", "last_output", "view", "edit", "wait"}

BASH_MAGIC = re.compile(r"\A(?:[ \t]*\r?\n)*[ \t]*%%bash\b[^\r\n]*(?:\r?\n|\Z)")


class Capped:
    """Head + rolling tail of a text stream, so a runaway print cannot exhaust server memory."""

    def __init__(self, head: int = CAPTURE_HEAD, tail: int = CAPTURE_TAIL) -> None:
        self._head_cap, self._tail_cap = head, tail
        self._head: list[str] = []
        self._head_len = 0
        self._tail: deque[str] = deque()
        self._tail_len = 0
        self.dropped = 0

    def add(self, text: str) -> None:
        if self._head_len < self._head_cap:
            take = self._head_cap - self._head_len
            self._head.append(text[:take])
            self._head_len += min(len(text), take)
            text = text[take:]
        if not text:
            return
        self._tail.append(text)
        self._tail_len += len(text)
        while self._tail_len > self._tail_cap and self._tail:
            excess = self._tail_len - self._tail_cap
            first = self._tail[0]
            if len(first) <= excess:
                self._tail.popleft()
                self._tail_len -= len(first)
                self.dropped += len(first)
            else:
                self._tail[0] = first[excess:]
                self._tail_len -= excess
                self.dropped += excess

    def text(self) -> str:
        head = "".join(self._head)
        tail = "".join(self._tail)
        if not self.dropped:
            return head + tail
        return f"{head}\n[... {self.dropped} chars dropped ...]\n{tail}"


def _drain_actions() -> list[dict]:
    try:
        raw = ACTIONS.read_text(errors="replace")
        os.truncate(ACTIONS, 0)
        return [json.loads(line) for line in raw.splitlines()]
    except (OSError, ValueError):
        return []


# Low estimate of the same work with Read/Bash: chars/3.7 per token, ~30 tokens to write a tool call, each Bash output
# capped at 30k chars. What would not have entered the context counts for 0: data files (a program parses them), files
# over Read's size limit, and a file or output already counted in this session. Saved round trips count for 0 too.
CHARS_PER_TOKEN = 3.7
READ_CAP = 92_500  # chars of one call's reads (Read's 25k tokens)
READ_MAX_FILE = 256 * 1024
BASH_CAP = 30_000
NOT_READ = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic", ".zip", ".gz", ".pptx", ".docx", ".xlsx", ".db",
            ".sqlite", ".snap", ".pkl", ".mp4", ".mov", ".mp3", ".ttf", ".otf", ".woff2",
            ".json", ".jsonl", ".csv", ".tsv", ".log", ".lock", ".svg", ".xml"}
_counted: set[tuple] = set()


def _first_time(*key) -> bool:
    if key in _counted:
        return False
    _counted.add(key)
    return True


def _estimate(actions: list[dict], code: str, text: str) -> tuple[int, int]:
    """(tokens this call cost, tokens the standard tools would have cost)."""
    used = (len(code) + len(text)) / CHARS_PER_TOKEN
    reads = [a["n"] for a in actions if a["k"] == "read" and Path(a["p"]).suffix.lower() not in NOT_READ
             and a["n"] <= READ_MAX_FILE and _first_time(a["p"], a["n"])]
    shells = [a for a in actions if a["k"] == "bash" and _first_time(a["c"], a["n"])]
    writes = {a["p"] for a in actions if a["k"] == "write"}
    if not any(a["k"] in ("read", "bash", "write") for a in actions):
        return round(used), round(used)  # pure computation: nothing to compare with
    chars = min(sum(reads), READ_CAP) + sum(min(a["n"], BASH_CAP) + len(a["c"]) for a in shells)
    calls = min(len(reads), 25) + len(shells) + len(writes)
    return round(used), round(chars / CHARS_PER_TOKEN + 30 * calls)


def _log_activity(ex: "Execution", flag: str, code: str, text: str, started: float, app: str, cut: int) -> None:
    try:
        seen, actions = set(), []
        for a in ex.actions:  # one line per file and kind, every bash
            key = (a["k"], a.get("p"))
            if a["k"] == "bash" or key not in seen:
                seen.add(key)
                actions.append(a)
        used, base = _estimate(actions, code, text)
        count = {k: sum(a["k"] == k for a in actions) for k in ("bash", "read", "write", "delete")}
        title = next((ln.strip() for ln in code.splitlines() if ln.strip()), "")[:120]
        rec = {"id": ex.rid[:12], "t": round(started * 1000), "ms": round((time.time() - started) * 1000), "app": app,
               "session": SESSION, "cwd": CWD, "title": title, "ok": not flag and ex.error is None, "used": used, "base": base, "cut": cut,
               "count": count, "actions": sorted(actions, key=lambda a: a["k"] == "read")[:40]}
        ACTIVITY_LOG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if ACTIVITY_LOG.exists() and ACTIVITY_LOG.stat().st_size > 2_000_000:
            os.replace(ACTIVITY_LOG, f"{ACTIVITY_LOG}.old")
        fd = os.open(ACTIVITY_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except Exception as exc:  # a journal must never break the call
        print(f"activity log: {exc!r}", file=sys.stderr)


def _client_name(ctx: Context) -> str:
    try:
        return ctx.session.client_params.client_info.name  # "claude-code" or "claude-ai" (Desktop chat)
    except Exception:
        return ""


class Execution:
    def __init__(self) -> None:
        self.rid = uuid.uuid4().hex
        self.out = Capped()
        self.err = Capped()
        self.result: str | None = None
        self.error: dict | None = None
        self.status: str | None = None
        self.extra: dict = {}
        self.actions: list[dict] = []
        self.memory = 0  # kernel footprint when the cell went over MEMORY_LIMIT
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.died = False


class KernelError(RuntimeError):
    pass


def _mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


def _footprint(pid: int) -> int:
    """Physical memory of a process in bytes, swapped and compressed pages included (0 if unknown)."""
    try:
        info = (ctypes.c_uint64 * 64)()
        # rusage_info_v0: a 16-byte uuid, then 64-bit fields, ri_phys_footprint being the 8th
        return info[9] if ctypes.CDLL(None).proc_pid_rusage(pid, 0, ctypes.byref(info)) == 0 else 0
    except (AttributeError, OSError):
        return 0


def _mb(n: int) -> str:
    return f"{n >> 20} Mo"


def _manifest() -> dict:
    try:
        data = json.loads(MANIFEST.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _age(seconds: float) -> str:
    s = max(0, round(seconds))
    return f"{s} s" if s < 120 else f"{s // 60} min" if s < 7200 else f"{s // 3600} h"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _killpg(pgid: int, sig: int = signal.SIGKILL) -> None:
    if pgid <= 1 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def reap_journal(dead_kernel: int | None = None) -> int:
    """Kill bash process groups journaled by kernels that no longer exist (identity-checked)."""
    if not JOURNAL_DIR.is_dir():
        return 0
    if str(VENDOR) not in sys.path:
        sys.path.insert(0, str(VENDOR))
    try:
        from rlm.bash import _process_start_id
    except Exception:
        return 0
    killed = 0
    for jf in JOURNAL_DIR.glob("*.jsonl"):
        try:
            owner = int(jf.stem)
            lines = jf.read_text().splitlines()
        except (ValueError, OSError):
            continue
        last: dict[int, dict] = {}
        for line in lines:
            try:
                rec = json.loads(line)
                last[int(rec["pid"])] = rec
            except (ValueError, KeyError, TypeError):
                continue
        for pid, rec in last.items():
            kernel = rec.get("kernelPid")
            if not rec.get("active") or not isinstance(kernel, int):
                continue
            if _alive(kernel) and kernel != dead_kernel:
                continue  # its kernel still runs and cleans up after itself
            start_id = rec.get("processStartId")
            if start_id and _process_start_id(pid) == start_id:
                _killpg(pid)
                killed += 1
        try:
            if not _alive(owner):
                jf.unlink()
            elif owner == os.getpid() and dead_kernel is not None:
                jf.write_text("")
        except OSError:
            pass
    return killed


async def _orphan_kernels() -> set[int]:
    """Our kernels whose server is gone: reparented to launchd, and carrying the variable this host sets."""
    async def ps(*args: str) -> str:
        proc = await asyncio.create_subprocess_exec("/bin/ps", *args, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        return (await proc.communicate())[0].decode("utf-8", "replace")

    found = set()
    for line in (await ps("-xwwo", "pid=,ppid=,command=")).splitlines():
        pid, ppid, command = (line.split(None, 2) + ["", "", ""])[:3]
        if ppid == "1" and command.endswith(" -m rlm.repl") and "TAMTSIT_KERNEL_OWNER_PID=" in await ps("eww", "-p", pid):
            found.add(int(pid))
    return found


async def kill_orphan_kernels() -> None:
    """A kernel stuck in C code never runs its own watchdog, and would burn a core until the next reboot."""
    try:
        if seen := await _orphan_kernels():
            await asyncio.sleep(ORPHAN_GRACE)  # a healthy one exits by itself, after its final snapshot
            for pid in seen & await _orphan_kernels():
                _killpg(pid)
    except (OSError, ValueError) as exc:
        print(f"orphan kernels: {exc!r}", file=sys.stderr)


def _newest_mtime(folder: Path) -> float:
    newest = folder.stat().st_mtime
    for p in folder.rglob("*"):
        try:
            newest = max(newest, p.lstat().st_mtime)
        except OSError:
            pass
    return newest


def _served(folder: Path) -> bool:
    """A server still runs for this folder."""
    pids = [p.stem.removeprefix("actions-") for p in folder.glob("actions-*.jsonl")]
    return any(pid.isdigit() and _alive(int(pid)) for pid in pids)


def purge_old_states() -> None:
    """Drop the states untouched for SESSION_DIR_MAX_AGE: old sessions here, and whole folders elsewhere."""
    sessions = [d for d in STATE_DIR.glob("s-*") if d != SESSION_DIR]
    others = [d for d in STATE_DIR.parent.glob("*") if re.fullmatch(r"[0-9a-f]{12}", d.name) and d != STATE_DIR]
    for d in sessions + others:
        try:
            if (not d.is_dir() or d.is_symlink() or time.time() - _newest_mtime(d) <= SESSION_DIR_MAX_AGE
                    or any(d.rglob("manual.snap"))  # an explicit save() is the user's to delete
                    or _served(d)):
                continue
            shutil.rmtree(d, ignore_errors=True)
        except OSError:
            continue
    for f in STATE_DIR.glob("actions-*.jsonl"):  # emptied after each cell: worthless once its server is gone
        pid = f.stem.removeprefix("actions-")
        if pid.isdigit() and not _alive(int(pid)):
            f.unlink(missing_ok=True)


class Kernel:
    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.ready: asyncio.Future | None = None
        self.write_lock = asyncio.Lock()
        self.exec_lock = asyncio.Lock()
        self.current: Execution | None = None
        self.waiters: dict[str, Execution] = {}
        self.cancelled: deque[str] = deque(maxlen=20)  # cells the client gave up on: their late output is dropped
        self.bg = Capped(100_000, 100_000)
        self.pids: set[int] = set()
        self.notices: list[dict] = []
        self.notes: list[str] = []
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self._tasks: list[asyncio.Task] = []
        self.snap_task: asyncio.Task | None = None
        self.orphan_task: asyncio.Task | None = None
        self.pending: asyncio.Task | None = None  # a start or a stop: goes on when its caller is cancelled
        self.last_snapshot = 0.0
        self.snapshot_cost = 0.0
        self.snapshot_ok = True
        self.snapshot_mtime = 0  # of the last snapshot this host saw succeed
        self.memory_said = False
        self.unsaved: list[str] = []  # first line of each cell run since that snapshot
        self.restarts = 0

    # ---- lifecycle -------------------------------------------------------
    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def ensure_running(self) -> None:
        if self.running:
            return
        self.proc = None
        self.pending = asyncio.get_running_loop().create_task(self.start(crashed=self.restarts > 0))
        await asyncio.shield(self.pending)
        self.pending = None

    async def _settle(self) -> None:
        """Wait for the start or stop that a cancelled call left running. The caller holds exec_lock."""
        if self.pending is not None:
            try:
                await asyncio.shield(self.pending)
            except Exception:
                pass  # ensure_running() starts again if need be
            self.pending = None

    async def start(self, crashed: bool = False) -> None:
        JOURNAL_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        SESSION_DIR.mkdir(exist_ok=True, mode=0o700)
        for d in (STATE_DIR.parent, STATE_DIR, SESSION_DIR):  # snapshots and outputs may hold secrets
            os.chmod(d, 0o700)
        purge_old_states()
        for f in SESSION_DIR.glob("state.*.tmp"):  # left by a kernel killed while it wrote a snapshot
            # another live kernel may be writing one: a folder without session id is shared, a quitting kernel saves last
            if (crashed and SESSION) or time.time() - _mtime(f) / 1e9 > 60:
                f.unlink(missing_ok=True)
        reap_journal()
        self.orphan_task = asyncio.get_running_loop().create_task(kill_orphan_kernels())
        env = dict(os.environ)
        env["PYTHONPATH"] = str(VENDOR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["TAMTSIT_KERNEL_OWNER_PID"] = str(os.getpid())
        env["TAMTSIT_INTERNAL_ORPHAN_PROCESS_JOURNAL"] = str(JOURNAL)
        env["UHX_STATE_DIR"] = str(SESSION_DIR)
        env["NO_COLOR"] = "1"
        env.setdefault("MallocLargeCache", "0")  # macOS keeps freed large blocks otherwise: 500 MB deleted left 1.5 GB in use
        env["UHX_ACTIONS"] = str(ACTIONS)
        self.ready = asyncio.get_running_loop().create_future()
        self.pids.clear()
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "rlm.repl",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=CWD, env=env, start_new_session=True, limit=1 << 28,
        )
        loop = asyncio.get_running_loop()
        self._tasks = [loop.create_task(self._read_loop(self.proc)), loop.create_task(self._drain_stderr(self.proc))]
        try:
            await asyncio.wait_for(asyncio.shield(self.ready), BOOT_TIMEOUT)
        except BaseException as exc:
            await self.kill()
            tail = "\n".join(self.stderr_tail)[-1500:]
            raise KernelError(f"kernel failed to start ({type(exc).__name__}). {tail}") from None
        note = "[noyau redémarré] " if crashed else ""
        restored = await self._restore(crashed)
        await self._internal(BOOTSTRAP)
        if restored:
            restored += await self._restore_extra()
        if crashed or restored:
            self.notes.append(note + (restored or "état précédent perdu (aucun snapshot récent)"))
        if crashed and self.unsaved and _mtime(SNAPSHOT) == self.snapshot_mtime:  # else the kernel saved a later one itself
            shown = "; ".join(repr(t) for t in self.unsaved[-8:])
            self.notes.append(f"[perdu: les changements de {len(self.unsaved)} appel(s) faits depuis ce snapshot, à refaire si besoin: "
                              f"{'… ' if len(self.unsaved) > 8 else ''}{shown}]")
        self.unsaved.clear()
        self.restarts += 1

    async def _restore(self, crashed: bool) -> str:
        if os.environ.get("REPL_NO_RESTORE") or not SNAPSHOT.exists():
            return ""
        age = time.time() - SNAPSHOT.stat().st_mtime
        if age > RESTORE_MAX_AGE and not crashed:  # after a crash it is this very server's last state, however old
            names = [n for n in _manifest().get("savedNames", []) if n not in BOOTSTRAP_NAMES]
            if SESSION and names:
                self.notes.append(f"[état précédent non restauré: snapshot vieux de {_age(age)} (limite {RESTORE_MAX_AGE // 3600} h), "
                                  f"{len(names)} variable(s) à recréer: {', '.join(names[:12])}{'…' if len(names) > 12 else ''}]")
            return ""
        ex = await self._request({"type": "restore", "path": str(SNAPSHOT)}, 60)
        if ex.status != "ok":
            return f"[restauration impossible: {ex.extra.get('reason', ex.status)}]"
        # Helpers from BOOTSTRAP are pickled by reference and re-imported anyway: not user variables.
        names = [n for n in ex.extra.get("restored") or [] if n not in BOOTSTRAP_NAMES]
        lost = {f["name"]: "restauration en échec" for f in ex.extra.get("failed") or []}
        for sk in _manifest().get("skipped", []):
            lost[sk["name"]] = "trop volumineuse" if "size cap" in sk["reason"] else sk["reason"].split(":")[0]
        if not names and not lost:
            return ""
        age = _age(time.time() - SNAPSHOT.stat().st_mtime)
        msg = f"[restauré {len(names)} variable(s) depuis le snapshot d'il y a {age}: {', '.join(names[:12])}{'…' if len(names) > 12 else ''}]"
        if lost:
            msg += (f"\n[non restaurées, à recréer: {', '.join(f'{n} ({why})' for n, why in list(lost.items())[:12])}"
                    f"{f' et {len(lost) - 12} autre(s)' if len(lost) > 12 else ''}]")
        return msg

    async def _restore_extra(self) -> str:
        """Go back to the snapshot's cwd; name (never show) the environment variables that are gone."""
        try:
            extra = json.loads(SNAPSHOT_EXTRA.read_text())
            cwd, env = extra["cwd"], extra["env"]
        except (OSError, ValueError, KeyError, TypeError):
            return ""
        msg = ""
        if cwd != os.path.realpath(CWD):
            try:
                await self._internal(f"_uhx_os.chdir({cwd!r})")
                msg += f"\n[dossier courant rétabli: {cwd}]"
            except KernelError:
                msg += f"\n[dossier courant non rétabli: {cwd}; maintenant {CWD}]"
        if env:
            msg += f"\n[variables d'environnement modifiées avant le redémarrage, à redéfinir: {', '.join(env[:12])}{'…' if len(env) > 12 else ''}]"
        return msg

    async def kill(self) -> None:
        proc = self.proc
        if proc is None:
            return
        pid = proc.pid
        _killpg(pid)
        for p in list(self.pids):
            _killpg(p)
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except Exception:
            pass
        reap_journal(dead_kernel=pid)
        self.pids.clear()
        self.proc = None

    # ---- protocol ---------------------------------------------------------
    async def send(self, obj: dict) -> None:
        if not self.running:
            raise KernelError("kernel is not running")
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode()
        try:
            async with self.write_lock:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, AttributeError) as exc:
            raise KernelError(f"kernel pipe closed ({type(exc).__name__})") from None

    async def _drain_stderr(self, proc) -> None:
        try:
            while line := await proc.stderr.readline():
                self.stderr_tail.append(line.decode("utf-8", "replace").rstrip())
        except Exception:
            pass

    async def _read_loop(self, proc) -> None:
        ready = self.ready
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    self._dispatch(ev)
        except Exception as exc:  # oversized frame etc.: treat as a dead kernel
            self.stderr_tail.append(f"protocol reader failed: {exc!r}")
        finally:
            for ex in list(self.waiters.values()) if self.proc in (proc, None) else []:
                ex.died = True
                if not ex.done.done():
                    ex.done.set_result(None)
            if ready is not None and not ready.done():
                ready.set_exception(KernelError("kernel exited before ready"))

    def _dispatch(self, ev: dict) -> None:
        kind = ev.get("event")
        rid = ev.get("id")
        if kind == "ready":
            if self.ready is not None and not self.ready.done():
                self.ready.set_result(None)
        elif kind in ("stdout", "stderr"):
            ex = self.waiters.get(rid) or (self.current if rid is None else None)
            text = ev.get("text", "")
            if ex is not None:
                (ex.out if kind == "stdout" else ex.err).add(text)
            elif rid not in self.cancelled:
                self.bg.add(text)
        elif kind == "result":
            ex = self.waiters.get(rid)
            if ex is not None:
                ex.result = ev.get("text")
        elif kind == "error":
            ex = self.waiters.get(rid)
            if ex is not None:
                ex.error = ev
            else:
                self.stderr_tail.append(f"{ev.get('ename')}: {ev.get('evalue')}")
        elif kind == "done":
            ex = self.waiters.get(rid)
            if ex is not None:
                ex.status = ev.get("status")
                ex.extra = {k: v for k, v in ev.items() if k not in ("event", "id", "status")}
                if not ex.done.done():
                    ex.done.set_result(None)
        elif kind == "display":
            act = (ev.get("data") or {}).get("application/vnd.tamtsit.bash-activity+json")
            if isinstance(act, dict) and isinstance(act.get("pid"), int):
                (self.pids.add if act.get("active") else self.pids.discard)(act["pid"])
        elif kind == "host_request":
            self._host_request(ev)

    def _host_request(self, ev: dict) -> None:
        data = ev.get("data") or {}
        rtype = data.get("type")
        if rtype == "bash.consumed":  # fire-and-forget withdrawal of a pending notice
            self.notices = [n for n in self.notices if not (n["pid"] == data.get("pid") and n["command"] == data.get("command"))]
            return
        if rtype == "bash.completed":
            self.notices.append({"pid": data.get("pid"), "command": data.get("command", ""), "code": data.get("exitCode"),
                                 "timeout": data.get("timeoutSeconds")})
            reply = {"status": "ok", "result": {}}
        else:
            reply = {"status": "error", "error": f'host request type "{rtype}" is not available in this session'}
        async def answer() -> None:
            try:
                await self.send({"type": "host_reply", "id": ev.get("id"), "data": reply})
            except KernelError:
                pass

        self._tasks.append(asyncio.get_running_loop().create_task(answer()))
        self._tasks = [t for t in self._tasks if not t.done()]

    async def _request(self, payload: dict, timeout: float) -> Execution:
        ex = Execution()
        self.waiters[ex.rid] = ex
        try:
            await self.send({**payload, "id": ex.rid})
            await asyncio.wait_for(asyncio.shield(ex.done), timeout)
        finally:
            self.waiters.pop(ex.rid, None)
        if ex.died:
            raise KernelError("kernel died during request")
        return ex

    async def _internal(self, code: str) -> None:
        ex = await self._request({"type": "execute", "code": code}, 30)
        if ex.status != "ok":
            detail = "".join((ex.error or {}).get("traceback") or []) or str(ex.error)
            raise KernelError(f"bootstrap failed: {detail[-1200:]}")

    # ---- cells -------------------------------------------------------------
    async def run(self, code: str, timeout: float) -> tuple[Execution, str]:
        """Run one cell. Returns (execution, flag) with flag in {'', 'timeout', 'killed'}."""
        async with self.exec_lock:
            await self._settle()
            await self.ensure_running()
            ex = Execution()
            self.waiters[ex.rid] = ex
            self.current = ex
            flag = ""
            try:
                try:
                    await self.send({"type": "execute", "id": ex.rid, "code": code})
                except KernelError:  # the kernel died between calls: restart once and resend
                    await self.kill()
                    await self.ensure_running()
                    await self.send({"type": "execute", "id": ex.rid, "code": code})
                self.unsaved.append(next((ln.strip() for ln in code.splitlines() if ln.strip()), "")[:80])
                flag = await self._wait_cell(ex, timeout)
                if flag:
                    flag = await self._stop_cell(ex, flag)
            except asyncio.CancelledError:
                # The MCP server cancels every further await here: the stop needs its own task (see _settle).
                self.cancelled.append(ex.rid)
                self.pending = asyncio.get_running_loop().create_task(self._stop_cancelled(ex))
                raise
            finally:
                self.current = None
                if ex.rid not in self.cancelled:
                    self.waiters.pop(ex.rid, None)
            if ex.died and not flag:
                flag = "died"
            ex.actions = _drain_actions()  # under exec_lock, so the next cell's actions cannot mix in
            return ex, flag

    async def _wait_cell(self, ex: Execution, timeout: float) -> str:
        """Wait for the end of the cell: '', or why it must be stopped. Runs here, not in the kernel, whose GIL may be held."""
        deadline = time.monotonic() + timeout
        # A kernel already near or over the limit must still be able to run delete(): only a growth stops the cell.
        limit = MEMORY_LIMIT and max(MEMORY_LIMIT, _footprint(self.proc.pid) + MEMORY_LIMIT // 6)
        while (left := deadline - time.monotonic()) > 0:
            await asyncio.wait({ex.done}, timeout=min(left, MEMORY_POLL) if limit else left)
            if ex.done.done():
                return ""
            if limit and self.proc is not None and (used := _footprint(self.proc.pid)) > limit:
                ex.memory = used
                return "memory"
        return "timeout"

    def memory_notice(self) -> str:
        """Said once, until the kernel goes back under MEMORY_WARN."""
        used = _footprint(self.proc.pid) if MEMORY_WARN and self.running else 0
        said, self.memory_said = self.memory_said, used > MEMORY_WARN
        if not self.memory_said or said:
            return ""
        return f"[mémoire] le noyau occupe {_mb(used)}: delete() les gros objets devenus inutiles (state() les liste)."

    async def _stop_cancelled(self, ex: Execution) -> None:
        try:
            await self._stop_cell(ex, "cancel")
        finally:
            self.waiters.pop(ex.rid, None)
            _drain_actions()

    async def _stop_cell(self, ex: Execution, flag: str) -> str:
        try:
            await self.send({"type": "interrupt", "id": ex.rid})
            await asyncio.wait_for(asyncio.shield(ex.done), INTERRUPT_GRACE)
            return flag
        except Exception:
            await self.kill()  # e.g. blocking C call: the kernel cannot be interrupted
            return "killed"

    # ---- snapshots ----------------------------------------------------------
    def schedule_snapshot(self) -> None:
        if self.snap_task is not None and not self.snap_task.done():
            return
        self.snap_task = asyncio.get_running_loop().create_task(self._snapshot())

    async def _snapshot(self) -> None:
        interval = max(SNAPSHOT_MIN_INTERVAL, SNAPSHOT_COST_FACTOR * self.snapshot_cost)
        wait = interval - (time.monotonic() - self.last_snapshot)
        if wait > 0:
            await asyncio.sleep(wait)
        # The kernel runs one request at a time: under exec_lock, a cell sent meanwhile starts (and starts its
        # timeout) after the snapshot, instead of being killed while it waits behind it.
        async with self.exec_lock:
            await self._settle()
            if not self.running:
                return
            started = time.monotonic()
            was_ok, why = self.snapshot_ok, ""
            ex = Execution()
            self.waiters[ex.rid] = ex
            try:
                await self.send({"type": "snapshot", "id": ex.rid, "path": str(SNAPSHOT), "manifest_path": str(MANIFEST)})
                try:
                    await asyncio.wait_for(asyncio.shield(ex.done), SNAPSHOT_TIMEOUT)
                except asyncio.TimeoutError:  # give up on it (the previous snapshot stays), never on the kernel
                    await self.send({"type": "interrupt", "id": ex.rid})
                    await asyncio.wait_for(asyncio.shield(ex.done), INTERRUPT_GRACE)
                self.snapshot_ok = ex.status == "ok" and not ex.died
                why = str(ex.extra.get("reason") or "")
            except Exception as exc:
                self.snapshot_ok, why = False, type(exc).__name__
            finally:
                self.waiters.pop(ex.rid, None)
            self.last_snapshot = time.monotonic()
            self.snapshot_cost = self.last_snapshot - started
            if self.snapshot_ok:
                self.snapshot_mtime = _mtime(SNAPSHOT)
                self.unsaved.clear()
            elif was_ok and not ex.died:  # said once, until one succeeds again
                why = f"plus de {SNAPSHOT_TIMEOUT:g} s" if why == "interrupted" else why
                self.notes.append(f"[snapshot échoué ({why}): les variables restent en mémoire, mais un redémarrage du noyau perdrait "
                                  "les changements récents. Mets sur disque ce qui compte, ou delete() les gros objets.]")


KERNEL = Kernel()


# --------------------------------------------------------------------------- #
# Output formatting
# --------------------------------------------------------------------------- #
def _fits(text: str, budget: int = OUTPUT_BUDGET) -> bool:
    return len(json.dumps(text, ensure_ascii=False).encode()) <= budget


def _store_output(text: str) -> int | None:
    """Keep the full text of a truncated output; its number stays valid until OUTPUTS_KEPT newer ones exist."""
    try:
        OUTPUTS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        kept = sorted(int(p.stem) for p in OUTPUTS_DIR.glob("*.txt") if p.stem.isdigit())
        data = text.encode("utf-8", "replace")
        for n in kept:  # last_output(n) printed again: same number, no copy
            p = OUTPUTS_DIR / f"{n}.txt"
            if p.stat().st_size == len(data) and p.read_bytes() == data:
                return n
        n = kept[-1] + 1 if kept else 1
        fd = os.open(OUTPUTS_DIR / f"{n}.txt", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        for old in kept[: max(0, len(kept) + 1 - OUTPUTS_KEPT)]:
            (OUTPUTS_DIR / f"{old}.txt").unlink(missing_ok=True)
        return n
    except OSError:
        return None


def _bound_output(text: str) -> str:
    if _fits(text):
        return text
    n = _store_output(text)
    where = f"Full text: `last_output({n})` in the REPL" if n else "Full text could not be saved"

    def cut(half: int) -> str:
        head, tail = text[:half], text[len(text) - half:]
        # end and start on whole lines, unless that would waste a long one
        if (i := head.rfind("\n", -LINE_SNAP)) > 0:
            head = head[:i]
        if text[len(text) - half - 1] != "\n" and (i := tail.find("\n", 0, LINE_SNAP)) >= 0:
            tail = tail[i + 1:]
        return (f"{head}\n\n[... {len(text) - len(head) - len(tail)} chars truncated to protect context. "
                f"{where} (len={len(text)}) ...]\n\n{tail}")

    low, high = 0, min(len(text) - 1, PREVIEW_BUDGET) // 2
    while low < high:  # largest half that fits
        mid = (low + high + 1) // 2
        low, high = (mid, high) if _fits(cut(mid), PREVIEW_BUDGET) else (low, mid - 1)
    return cut(low)


LIBRARY_FRAME = re.compile(r'  File "(?:<frozen |[^"]*(?:/site-packages/|/lib/python3|/rlm_vendor/))')


def _short_traceback(entries: list[str]) -> str:
    """Fold runs of library frames to their last one; the frames of cells and of the user's files all stay."""
    kept: list[str] = []
    run: list[str] = []
    hidden = 0
    for entry in [*entries, ""]:
        if LIBRARY_FRAME.match(entry):
            run.append(entry)
            continue
        if len(run) > 1:
            hidden += len(run) - 1
            kept.append(f"  [... {len(run) - 1} library frames hidden, all in last_output(#)]\n")
        kept += run[-1:]
        run = []
        kept.append(entry)
    if hidden and (n := _store_output("".join(entries).strip())):
        return "".join(kept).replace("all in last_output(#)", f"all in last_output({n})").strip()
    return "".join(entries).strip()


def _unrepr(text: str) -> str:
    """Show a str result as its text, not its repr (no quotes, real newlines)."""
    if text[:1] in ("'", '"') and len(text) > 2:
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError, MemoryError, RecursionError):
            return text
        if isinstance(value, str):
            return value
    return text


def _format(ex: Execution, flag: str, timeout: float) -> str:
    parts: list[str] = []
    parts.extend(KERNEL.notes)
    KERNEL.notes.clear()
    pending = KERNEL.notices
    KERNEL.notices = []
    for n in pending:
        extra = f" · timeout {n['timeout']:g}s" if n.get("timeout") else ""
        parts.append(f"[bash terminé] pid {n['pid']} · code {n['code']}{extra} · {str(n['command'])[:200]!r}")
    bg = KERNEL.bg.text().strip()
    if bg:
        parts.append("[sortie hors appel]\n" + bg[-1500:])
        KERNEL.bg = Capped(100_000, 100_000)
    out = ex.out.text().lstrip("\r\n").rstrip()  # keep the first line's indentation (YAML, code, diffs)
    if out:
        parts.append(out)
    err = ex.err.text().lstrip("\r\n").rstrip()
    if err:
        parts.append(f"[stderr]\n{err}")
    if ex.result is not None:
        parts.append(_unrepr(ex.result))
    if flag == "timeout":
        parts.append(f"[timeout] Execution exceeded {timeout:g}s and was interrupted (state kept).")
    elif flag == "died":
        parts.append("[noyau terminé pendant l'exécution (SystemExit levé directement, crash ou mémoire): il sera "
                     "relancé au prochain appel, variables restaurées depuis le dernier snapshot.]")
    elif flag == "memory":
        parts.append(f"[mémoire] cellule interrompue: le noyau atteignait {_mb(ex.memory)} (limite {_mb(MEMORY_LIMIT)}). L'état est gardé, "
                     "objets créés compris: delete() ce qui ne sert plus, et traite les données par morceaux.")
    elif flag == "killed" and ex.memory:
        parts.append(f"[mémoire] le noyau atteignait {_mb(ex.memory)} (limite {_mb(MEMORY_LIMIT)}) et ne répondait pas: il est redémarré "
                     "(les variables reviennent du dernier snapshot au prochain appel). Traite les données par morceaux.")
    elif flag == "killed":
        parts.append(f"[timeout] Execution exceeded {timeout:g}s and could not be interrupted: kernel restarted "
                     "(variables come back from the last snapshot on the next call).")
    elif ex.error is not None:
        tb = _short_traceback(ex.error.get("traceback") or [])
        parts.append(tb or f"{ex.error.get('ename')}: {ex.error.get('evalue')}")
    if not ex.memory and (notice := KERNEL.memory_notice()):
        parts.append(notice)
    return "\n".join(parts) if parts else "[ok]"


@mcp.tool(structured_output=False)  # plain text: a JSON wrapper escapes every newline and quote
async def py_run(code: str, ctx: Context, timeout: float = 130.0) -> str:
    """
    Persistent CPython REPL with top-level `await`: the DEFAULT tool for work on this computer.
    HARD RULE, in Claude Desktop chat as in Claude Code: any task on local files, code, data, documents or shell
    that needs 2+ steps goes through py_run ONLY, without waiting for the user to name it. Do not use
    Bash/Read/Grep/Glob, another filesystem/terminal tool or a cloud code sandbox for it (a sandbox cannot see the
    user's files). Combine the steps into one call (multi-file reads/searches, loops, filtering, batched or parallel
    shell commands, verified bulk edits, log/test triage). Exceptions: one trivial command, or what only another
    tool can do (web, connectors).
    In scope: `bash(cmd, timeout=600)` -> BashHandle (`await bash(cmd)` -> BashResult .exit_code .output .duration;
    stdout+stderr merged), `await cg(query)` (CodeGraph), `state()`, `delete()`, `reset()`, `last_output(n)`,
    `view(path, start, n)` (numbered lines), `edit(path, old, new, count=1)` (verified replacement).
    Variables persist across calls and restarts: keep data in variables, print only summaries.
    The last expression is returned (a str as plain text). A first line `%%bash` runs the cell as one shell command.
    Calls run in order; `timeout` (default 130 s) interrupts the cell, state is kept.
    """
    timeout = min(max(float(timeout), 0.1), MAX_TIMEOUT)
    if not isinstance(code, str) or not code.strip():
        return "[ok]"
    source, started = code, time.time()
    magic = BASH_MAGIC.match(code)
    if magic:
        body = code[magic.end():]
        code = (f"_uhx_r = await bash({body!r})\nprint(_uhx_r.output, end='')\n"
                "if _uhx_r.exit_code: print(f'\\n[exit {_uhx_r.exit_code}]')\ndel _uhx_r")
    try:
        ex, flag = await KERNEL.run(code, timeout)
    except KernelError as exc:
        return f"[error] {exc}"
    full = _format(ex, flag, timeout)
    text = _bound_output(full)
    _log_activity(ex, flag, source, text, started, _client_name(ctx), max(0, len(full) - len(text)))
    if flag != "killed":
        KERNEL.schedule_snapshot()
    return text


if __name__ == "__main__":
    mcp.run()
