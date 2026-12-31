"""Kernel-side helpers for the tamtsit MCP host (NOT part of upstream rlm).

Imported by the bootstrap cell. Keeps the upstream package untouched: compat
shims for the old run_cmd/spawn_cmd API, a CodeGraph helper, and small state
helpers built on rlm's own snapshot/variables code.
"""
from __future__ import annotations

import asyncio
import bisect
import builtins
import dataclasses
import gc
import html
import inspect
import io
import os
import json
import math
import pickle
import re
import shlex
import shutil
import stat
import sys
import tempfile
import threading
import time
import types
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import warnings
from array import array
from pathlib import Path
from xml.etree import ElementTree

import dill
import uhx_secrets
from rlm import repl as _repl
from rlm import variables as _variables
from rlm.bash import BashHandle as _BashHandle
from rlm.bash import bash as _bash

__all__ = ["CmdResult", "run_cmd", "spawn_cmd", "cg", "state", "memory", "save", "load", "delete", "reset", "last_output", "view", "edit", "wait", "passages", "papers"]

# This process has read them at start: they are not for the commands it runs, where `uhx` and `rlm` would hide a project's own.
os.environ.pop("MallocLargeCache", None)
_python_path = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != str(Path(__file__).parent)]
if _python_path:
    os.environ["PYTHONPATH"] = os.pathsep.join(_python_path)
else:
    os.environ.pop("PYTHONPATH", None)

_STATE_DIR = Path(os.environ.get("UHX_STATE_DIR") or Path.home() / ".claude" / "state")
_SAVE_DIR = Path(os.environ.get("UHX_SAVE_DIR") or _STATE_DIR)  # without a session id: shared by the servers of a folder


class ExitBlocked(RuntimeError):
    pass


def _blocked_exit(*_args, **_kwargs):
    # Upstream lets SystemExit escape the event loop and end the kernel (state lost): fail the cell instead.
    raise ExitBlocked("sys.exit()/exit()/quit() are disabled in this REPL: they would stop the kernel and lose its state")


sys.exit = _blocked_exit
builtins.exit = builtins.quit = _blocked_exit


class _NeedsDill(Exception):
    pass


class _FastPickler(pickle.Pickler):
    """C pickler for plain data. Anything made in a cell must go by value, which only dill does."""

    def reducer_override(self, obj):
        owner = obj if isinstance(obj, (type, types.FunctionType)) else type(obj)
        if getattr(owner, "__module__", None) not in (None, "__main__"):
            return NotImplemented
        if owner not in _class_blobs:
            _class_blobs[owner] = dill.dumps(owner) if isinstance(owner, type) and _plain_class(owner) else None
        if _class_blobs[owner] is None:
            raise _NeedsDill
        # A class made in a cell: by value once, then its instances at C speed.
        return (_load_class, (_class_blobs[owner],)) if obj is owner else NotImplemented


_class_blobs: dict = {}  # while a snapshot runs: class -> its pickle, None if only dill can save its instances
_INERT = (str, int, float, bool, bytes, type(None), types.MemberDescriptorType, types.GetSetDescriptorType)
_GENERATED = {"__annotations__", "__annotations_cache__", "__annotate_func__", "__annotate__", "__slotnames__", "__dataclass_params__"}


def _plain_class(cls) -> bool:
    """Whether a copy of the class made on its own loses nothing: no cell class or mutable object behind it."""
    def alone(x) -> bool:
        if isinstance(x, tuple):
            return all(map(alone, x))
        if isinstance(x, types.FunctionType):  # its globals are found in the namespace; its defaults and closure are its own
            held = [*(x.__defaults__ or ()), *(x.__kwdefaults__ or {}).values()]
            for cell in x.__closure__ or ():
                try:
                    held.append(cell.cell_contents)
                except ValueError:
                    pass
            return all(map(alone, held))
        if isinstance(x, property):
            return alone((x.fget, x.fset, x.fdel))
        if isinstance(x, (staticmethod, classmethod)):
            return alone(x.__func__)
        if isinstance(x, dataclasses.Field):
            return alone((x.default, x.default_factory)) and (not isinstance(x.type, type) or alone(x.type))
        return x is cls or isinstance(x, _INERT) or type(x).__module__ == "dataclasses" or isinstance(x, type) and x.__module__ != "__main__"

    if type(cls) is not type or any(b.__module__ == "__main__" for b in cls.__mro__[1:]):
        return False
    return all(name in _GENERATED or alone(tuple(value.values()) if name == "__dataclass_fields__" else value)
               for name, value in vars(cls).items())


def _load_class(blob: bytes) -> type:
    return dill.loads(blob)


class HoldsSecret(Exception):
    """The variable stays in memory only: a snapshot is a readable file. The host knows this name."""


_secret_ids: set[int] = set()  # while a snapshot runs: see uhx_secrets.find
_secret_values: set[bytes] = set()


def _fast_dump(value, file, _dill_dump=dill.dump) -> None:
    """dill.dump for snapshots, 10 to 40x faster on lists and dicts; dill.load reads both formats."""
    buffer = io.BytesIO()
    if id(value) in _secret_ids:
        raise HoldsSecret
    fast = True
    try:
        pickler = _FastPickler(_repl._CappedWriter(buffer, file._limit), protocol=5)
        pickler.dump(value)
    except _repl._SnapshotSizeLimitExceeded:
        raise
    except Exception:
        fast, buffer = False, io.BytesIO()
        pickler = dill.Pickler(_repl._CappedWriter(buffer, file._limit), dill.settings["protocol"])
        pickler.dump(value)
    if uhx_secrets.holds(buffer.getvalue(), _secret_values):
        raise HoldsSecret
    file.write(buffer.getbuffer())
    if not fast:
        objects = len(pickler.memo)
    else:
        objects = buffer.getvalue().count(pickle.MEMOIZE) if _parts is not None and type(value) not in _BY_VALUE else 0
    if _parts is not None:
        _parts.append((value, _identities(value, pickler, objects), objects > _SHARE_MAX))


# ---- objects that several variables share: rlm saves each variable alone, which would come back as copies ----
_SHARE_MAX = 200_000  # objects of a variable searched in full (each costs ~150 bytes and 0.3 µs meanwhile)
_GROUPS_MAX = 64 << 20  # bytes of all the groups of a snapshot, written on top of the variables themselves
_BY_VALUE = frozenset({str, bytes, int, float, complex, bool, type(None), tuple, frozenset, range, types.BuiltinFunctionType, types.ModuleType,
             types.CodeType, types.FunctionType, types.CellType})
_links_failed: list = []
_parts: list | None = None  # while a snapshot runs: (value, {id: object} it holds, whether it was too large to search)


def _identities(value, pickler, objects) -> dict:
    """The objects of `value` whose identity can be observed. A function finds its globals in the namespace: not searched."""
    if isinstance(value, types.FunctionType) and not value.__closure__ and not value.__defaults__ and not value.__kwdefaults__:
        return {}
    if type(value) in (str, bytes, int, float, bool, type(None)):
        return {}
    if objects > _SHARE_MAX:
        return {id(value): value}
    memo = pickler.memo if isinstance(pickler.memo, dict) else pickler.memo.copy()
    # the objects are kept alive until the end: a freed one could give its id to another
    found = {key: obj for key, (_, obj) in memo.items() if type(obj) not in _BY_VALUE}
    for key in [k for k, obj in found.items() if isinstance(obj, type) and obj.__module__ != "__main__"]:
        del found[key]
    if type(value) not in _BY_VALUE:
        found[id(value)] = value
    return found


def _groups(names: dict[int, list[str]]) -> list[list[tuple[str, object]]]:
    """Variables linked by at least one object they share."""
    root = list(range(len(_parts)))

    def find(i):
        while root[i] != i:
            root[i] = root[root[i]]
            i = root[i]
        return i

    owner: dict[int, int] = {}
    for i, (_, ids, _) in enumerate(_parts):
        for key in owner.keys() & ids.keys():
            root[find(i)] = find(owner[key])
        owner.update(dict.fromkeys(ids, i))
    members: dict[int, dict[str, object]] = {}
    for i, (value, ids, _) in enumerate(_parts):
        if ids:
            members.setdefault(find(i), {}).update({n: value for n in names.get(id(value), ())})
    return [list(m.items()) for m in members.values() if len(m) > 1]


def _save_groups(path: Path, manifest: Path, ns: dict, saved: list[str]) -> None:
    """Write each group in one pickle, next to the snapshot it completes. The manifest keeps the names, to say at the
    next restart which links are lost."""
    global _parts
    names: dict[int, list[str]] = {}
    for n in saved:
        names.setdefault(id(ns[n]), []).append(n)
    blobs, left = [], _GROUPS_MAX
    groups = _groups(names)
    unsearched = sorted({n for value, _, big in _parts if big for n in names.get(id(value), ())})
    if len(saved) == len(unsearched) == 1 or not any(ids for _, ids, big in _parts if not big) and len({id(ns[n]) for n in unsearched}) < 2:
        unsearched = []  # nothing else could share its objects
    _parts = None  # from here on, dumps are of groups
    for group in groups:
        buffer = io.BytesIO()
        try:
            _fast_dump(dict(group), _repl._CappedWriter(buffer, left))
        except Exception:
            continue  # its variables come back as copies, and the restore says so
        blobs.append(buffer.getvalue())
        left -= len(blobs[-1])
    described = json.loads(manifest.read_text())
    if blobs:
        _write_private(path, pickle.dumps({"stamp": described["timestamp"], "groups": blobs}))
    else:
        path.unlink(missing_ok=True)
    if groups or unsearched:
        described["links"] = {"names": sorted(n for g in groups for n, _ in g), "unsearched": unsearched}
        _write_private(manifest, json.dumps(described).encode())


def _write_private(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _restore_groups(path: Path, manifest: Path, ns: dict, restored: list[str]) -> dict[str, list[str]]:
    """Replace the copies by the objects saved together. Any doubt leaves the copies in place; returns what to say of it."""
    linked: set[str] = set()
    try:
        described = json.loads(manifest.read_text())
        links = described.get("links") or {"names": [], "unsearched": []}
    except (OSError, ValueError):
        return {}
    try:
        data = pickle.loads(path.read_bytes()) if links["names"] else {"stamp": None}
        blobs = data["groups"] if data["stamp"] == described["timestamp"] else []  # else of another snapshot
    except Exception:
        blobs = []
    unhook = _repl._hook_restore_unpickling(dill, ns, [])
    try:
        for blob in blobs:
            try:
                group, memo = dill.loads(blob), {}
                group = {n: _repl._revive_with_live_globals(v, ns, None, memo) for n, v in group.items()}
            except Exception:
                continue
            if group.keys() <= set(restored):
                ns.update(group)
                linked.update(group)
    finally:
        unhook()
    said = {"copies": [n for n in links["names"] if n in restored and n not in linked],
            "unsearched": [n for n in links["unsearched"] if n in restored]}
    return {k: v for k, v in said.items() if v}


_dill_restore_state = _repl._restore_state


def _restore_state(ns, path, *args, **kwargs):
    result = _dill_restore_state(ns, path, *args, **kwargs)
    if result.get("restored"):
        path = Path(path)
        busy = Path(f"{path}.busy")
        if busy.exists() and path.stat().st_mtime_ns >= busy.stat().st_mtime_ns:  # a new snapshot, with files of the previous one
            result["cut"] = True
            return result
        manifest = path.with_name("state.manifest.json") if path.name == "state.snap" else Path(f"{path}.manifest.json")
        result.update(_restore_groups(path.with_name(path.name + ".shared"), manifest, ns, result["restored"]))
    return result


_repl._restore_state = _restore_state
_dill_snapshot_state = _repl._snapshot_state


def _snapshot_state(ns, *args, **kwargs):
    global _parts, _secret_ids, _secret_values
    # A helper is defined again at each start; a user variable that took its name is saved like any other.
    kept = {k: v for k, v in ns.items() if v is not _HELPERS.get(k, _NOTHING)}
    args = (kept, *args)
    _secret_ids, _secret_values = uhx_secrets.find(kept, os.environ)
    hidden = {n for n, v in kept.items() if id(v) in _secret_ids}
    original, globalvars = dill.dump, dill.detect.globalvars
    dill.dump = _fast_dump
    # A function is saved with the globals it uses: without the secret ones, which it finds again in the namespace.
    dill.detect.globalvars = lambda *a, **k: {n: v for n, v in globalvars(*a, **k).items() if n not in hidden}
    _parts = []
    busy = Path(args[1] + ".busy")  # there until the last file is written: a kernel killed in between leaves files of two states
    try:
        _write_private(busy, b"")
    except OSError:
        pass  # the snapshot will say why
    try:
        with warnings.catch_warnings():  # what is not saved is named at the next restart
            warnings.simplefilter("ignore")
            result = _dill_snapshot_state(*args, **kwargs)
            if "error" not in result:
                try:
                    _save_groups(Path(args[1] + ".shared"), Path(args[2]), kept, result["saved"])
                except Exception as exc:  # the snapshot itself is complete
                    if not _links_failed:
                        _links_failed.append(exc)  # said once
                        print(f"[liens entre variables non enregistrés: {exc!r}]", file=sys.__stderr__)
    finally:
        dill.dump, dill.detect.globalvars = original, globalvars
        _secret_ids, _secret_values = set(), set()
        _parts = None
        _class_blobs.clear()
    if "error" not in result and os.path.basename(args[1]) == "state.snap":
        _save_extra(Path(args[1]).with_name("state.extra.json"), ns)
    if "error" not in result:
        busy.unlink(missing_ok=True)
    return result


_ENV_AT_START = dict(os.environ)
_PATH_AT_START = list(sys.path)


def _never_saved(ns: dict) -> list[str]:
    """User variables that rlm leaves out of every snapshot because of their name."""
    return sorted(n for n, v in list(ns.items()) if isinstance(n, str) and n != "_" and not n.startswith(("__", "_uhx_"))
                  and (n.startswith("_") or n in _repl._ALWAYS_SKIP) and v is not _RESERVED.get(n, _NOTHING))


def _save_extra(path: Path, ns: dict) -> None:
    """What a snapshot does not hold: the cwd, and the names (never the values: secrets) of changed env variables
    and of the variables it leaves out."""
    try:
        env = sorted(k for k in {*os.environ, *_ENV_AT_START} if os.environ.get(k) != _ENV_AT_START.get(k))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cwd": os.getcwd(), "env": env, "unsaved": _never_saved(ns),
                                   "path": [[i, p] for i, p in enumerate(sys.path) if p not in _PATH_AT_START]}))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


_repl._snapshot_state = _snapshot_state


class CmdResult:
    """Old run_cmd result shape on top of rlm's BashResult (stdout and stderr are merged)."""

    def __init__(self, result) -> None:
        self.returncode = self.exit_code = result.exit_code
        self.stdout = self.output = result.output
        self.stderr = ""
        self.duration = result.duration

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def tail(self, lines: int = 30, stream: str = "combined") -> str:
        parts = self.stdout.splitlines()
        return "\n".join(parts[-lines:]) if lines > 0 else self.stdout

    def __repr__(self) -> str:
        return f"CmdResult(rc={self.returncode}, dur={self.duration:.2f}s, output={self.stdout[-600:]!r})"


def _wrap(command: str, cwd: str | None, env_extra: dict[str, str] | None) -> str:
    pre = ""
    if cwd:
        pre += f"cd {shlex.quote(cwd)} || exit 1\n"
    if env_extra:
        pre += "export " + " ".join(f"{k}={shlex.quote(v)}" for k, v in env_extra.items()) + "\n"
    return pre + command


async def run_cmd(command: str, timeout: float | None = 600.0, cwd: str | None = None, env_extra: dict[str, str] | None = None) -> CmdResult:
    """Compat: `await run_cmd(cmd)`; prefer `await bash(cmd)`."""
    return CmdResult(await _bash(_wrap(command, cwd, env_extra), timeout=timeout))


async def spawn_cmd(command: str, timeout: float | None = 600.0, cwd: str | None = None, env_extra: dict[str, str] | None = None):
    """Compat: `h = await spawn_cmd(cmd)`; prefer `h = bash(cmd)`."""
    return _bash(_wrap(command, cwd, env_extra), timeout=timeout)


def _codegraph_root(start: str | None = None) -> Path | None:
    cur = Path(start or os.getcwd()).resolve()
    for candidate in (cur, *cur.parents):
        if (candidate / ".codegraph").is_dir():
            return candidate
    return None


_cg_lock = asyncio.Lock()
_cg_synced: dict[Path, float] = {}  # root -> start of its last successful sync


async def _cg_sync(root: Path) -> bool:
    """Index the files as they are now. Parallel callers share a sync, if it started after they asked."""
    asked = time.monotonic()  # one parser: 40 % less memory at the peak of a large update, a little slower
    async with _cg_lock:
        for attempt in range(4):
            if _cg_synced.get(root, 0.0) >= asked:
                return True
            started = time.monotonic()
            res = await _bash(_wrap("CODEGRAPH_PARSE_WORKERS=${CODEGRAPH_PARSE_WORKERS:-1} codegraph sync -q", str(root), None), timeout=60)
            if res.exit_code == 0:
                _cg_synced[root] = started
                return True
            await asyncio.sleep(0.5 * (attempt < 3))  # another session may hold the index lock
    return False


_CG_FILE = re.compile(r"^\*\*`([^`\n]*[./][^`\n]*)`\*\* — ", re.M)
_CG_DEF = re.compile(r"^\*\*`[^`\n]+`\*\* \([^)\n]*\) — defined at ", re.M)  # opens the part of a file when one name is asked for
_CG_SKIP = (".git", ".codegraph", "node_modules", ".venv", "venv", "__pycache__")


def _cg_project(root: Path, start: str | None) -> str:
    """The repository we are in, when the index covers a folder of several: its path in the index, or ''."""
    cur = Path(start or os.getcwd()).resolve()
    return next((str(d.relative_to(root)) for d in (cur, *cur.parents) if d != root and root in d.parents and (d / ".git").exists()), "")


def _cg_names(query: str) -> list[str]:
    """The words of the query that can only be names of code: with an underscore, inner capitals or all in capitals."""
    return [t for t in dict.fromkeys(re.findall(r"[A-Za-z_]\w{2,}", query)) if "_" in t or re.search(r"[a-z][A-Z]", t) or (t.isupper() and len(t) > 3)]


async def _cg_text(names: list[str], root: Path, place: str) -> dict[str, list[str]]:
    """Lines of the files under root/place with these names: what the index does not hold (scripts, settings, documents)."""
    words = " ".join(f"-e {shlex.quote(n)}" for n in names)
    where = shlex.quote(f"./{place}" if place else ".")
    if shutil.which("rg"):
        skip = " ".join(f"-g '!{d}'" for d in _CG_SKIP)
        cmd = f"rg -n --no-heading --color never --hidden --no-ignore-vcs -F -w -m 5 {skip} -g '!.env*' {words} {where}"
    else:
        cmd = f"grep -rnIFw -m 5 {' '.join(f'--exclude-dir={d}' for d in _CG_SKIP)} --exclude='.env*' {words} {where}"
    res = await _bash(_wrap(f"{cmd} 2>/dev/null | head -n 300 | cut -c1-250", str(root), None), timeout=20)
    lines = [uhx_secrets.masked(line.removeprefix("./")) for line in _lines(res.output)]
    return {n: [line for line in lines if re.search(rf"(?<!\w){n}(?!\w)", line.split(":", 2)[-1])][:8] for n in names}


async def cg(query: str, cwd: str | None = None, timeout: float = 30.0, within: str | None = None, limit: int | None = 9000) -> str:
    """CodeGraph `explore` text for `query`: only the files under `within` (relative to the index) if given, else those of the
    project we are in if it has any, and whole files up to `limit` characters (None: everything). A name that this code does not
    hold is searched in the text of all files. Empty-handed message if no .codegraph/ index."""
    root = _codegraph_root(cwd)
    if root is None:
        return "[no .codegraph/ index found in current or parent directories]"
    # explore never syncs by itself, and no MCP daemon watches the files any more
    stale = "" if await _cg_sync(root) else "[index not synced: results may be stale]\n"
    res = await run_cmd(f"codegraph explore {shlex.quote(query)}", timeout=timeout, cwd=str(root))
    if not res.ok:
        return f"{stale}[codegraph error rc={res.returncode}]\n{res.tail(40)}"
    text, marks = res.stdout, list(_CG_FILE.finditer(res.stdout))
    end = text.find("\n**Not shown above", marks[-1].start()) if marks else 0
    starts = [max([m.start() for m in _CG_DEF.finditer(text, last, mark.start())] or [mark.start()])
              for last, mark in zip([0] + [m.end() for m in marks], marks)]
    ends = starts[1:] + [end if end >= 0 else len(text)]
    files = [(m[1], text[start:stop].rstrip() + "\n") for m, start, stop in zip(marks, starts, ends)]
    head, tail = (text[:starts[0]], text[ends[-1]:]) if marks else (text, "")
    project = os.path.normpath(os.path.relpath(within, root) if os.path.isabs(within) else within) if within else _cg_project(root, cwd)
    own = [(p, body) for p, body in files if p == project or p.startswith(project + "/")] if project else files
    if within and marks and not own:
        return f"{stale}[index: {root}; no file of the answer is under {project}: {', '.join(m[1] for m in marks)}]"
    also = ""
    if within:
        files, head, tail = own, "", ""
    elif own and len(own) < len(files):  # the copies of a project say the same thing again
        others = list(dict.fromkeys(p for p, _ in files if not p.startswith(project + "/")))
        also = f"[also in: {', '.join(others[:6])}{'…' if len(others) > 6 else ''}; to see one: within=path]\n"
        files, tail = own, ""
        head = "\n".join(dict.fromkeys(line for line in head.split("\n") if not (m := re.match(r"- `[^`]+` \(([^():]+/[^():]+):\d+\)", line))
                                       or m[1].startswith(project + "/")))
    missing = [n for n in _cg_names(query) if not any(re.search(rf"(?<!\w){n}(?!\w)", body) for _, body in files)]
    found = await _cg_text(missing, root, project) if missing else {}
    plain = "".join(f"[{n}: not shown by CodeGraph, found as text in {project or root}]\n" + "\n".join(lines) + "\n" for n, lines in found.items() if lines)
    if nowhere := [n for n, lines in found.items() if not lines]:
        plain += f"[nowhere in {project or root}: {', '.join(nowhere)}]\n"
    if missing and not [w for w in query.split() if w not in missing and "." not in w]:
        return f"{stale}[index: {root}]\n{plain}"  # only names, none of which this code holds: it would be about something else
    if not files:
        return f"{stale}[index: {root}]\n{plain}{text}"
    folders = dict.fromkeys(os.path.dirname(p) or "." for p, _ in files)
    out, left = [f"{stale}[index: {root}; code of: {', '.join(folders)}]\n{also}{plain}{head}"], []
    room = float("inf") if limit is None else limit - len(out[0])
    for i, (p, body) in enumerate(files):
        if len(body) > room and (i or len(files) > 1 and room < 2000):
            left.append(p)
            continue
        if len(body) > room:  # the best match alone is too long: its beginning
            body = body[:body.rfind("\n", 0, int(room))] + f"\n[{p}: cut here, the rest with view()]\n"
        out.append(body)
        room -= len(body)
    if left:
        out.append(f"[not shown: {', '.join(left)}; one of them: cg(query, within=path), all: limit=None]\n")
    elif len(tail) <= room:
        out.append(tail)
    return "\n".join(out)


def state() -> str:
    """One line per variable you made (name, type, size/shape/value)."""
    rows = _variables.describe(_repl._user_ns, _repl._ALWAYS_SKIP)
    lines = []
    for row in rows:
        extra = row.get("value") or (f"len={row['len']} {row.get('unit', '')}".strip() if "len" in row else "") or (
            f"shape={row['shape']}" if "shape" in row else "") or row.get("signature", "")
        shown = uhx_secrets.masked(f"{row['name']}={extra}")[len(row["name"]) + 1:] if row.get("value") else extra
        lines.append(f"- {row['name']}: {row['type']} {shown}".rstrip())
    return "\n".join(lines) or "No user variables yet."


def memory(top: int = 5) -> str:
    """Memory of this server now, the kernel's peak and the `top` largest variables. Measured only when called."""
    import uhx_memory  # here: a session that never asks does not load it
    mib = lambda n: f"{n / (1 << 20):.1f} MiB"
    kernel, server = uhx_memory.footprint(os.getpid()), uhx_memory.footprint(os.getppid())
    peak = uhx_memory.peak(os.getpid())  # before the estimate below
    commands = uhx_memory.group_footprint([h.pid for h in list(_bash_module._live_handles) if h.running])
    ns = {n: v for n, v in list(_repl._user_ns.items()) if _variables._listed(n, v, _repl._ALWAYS_SKIP)}
    sizes = {n: min(size, kernel or size) for n, size in uhx_memory.sizes(ns).items()}
    data = min(sum(sizes.values()), kernel)
    warn = int(os.environ.get("REPL_MEMORY_WARN_MB", "1536")) << 20
    level = "high" if warn and max(kernel, commands) > warn else "normal"
    lines = [f"Memory: {mib(server + kernel + commands)} ({level}); kernel peak {mib(peak)}",
             f"- server: {mib(server)}",
             f"- Python, libraries, caches: {mib(kernel - data)}",
             f"- variables: ~{mib(data)}",
             f"- running commands: {mib(commands)}"] if kernel else ["Memory of the processes: unknown on this system."]
    largest = sorted((n for n in sizes if sizes[n]), key=sizes.get, reverse=True)[:max(top, 0)]
    if largest:
        lines.append("Largest variables (estimated, a shared object counts once):")
        lines += [f"- {n}: {type(ns[n]).__name__} ~{mib(sizes[n])}" for n in largest]
    return "\n".join(lines)


def _paths(path: str | None) -> tuple[str, str]:
    snap = path or str(_SAVE_DIR / "manual.snap")
    return snap, snap + ".manifest.json"


def save(path: str | None = None) -> dict:
    """Snapshot the namespace now (dill; 16 MiB per variable, 256 MiB total; no secrets)."""
    snap, man = _paths(path)
    return _repl._snapshot_state(_repl._user_ns, snap, man, _repl.DEFAULT_SNAPSHOT_MAX_BYTES,
                                 _repl.DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES, False)


def load(path: str | None = None) -> dict:
    """Restore a snapshot made by save(). Without one, names the automatic snapshots of earlier servers, if any."""
    if path is None and not (_SAVE_DIR / "manual.snap").exists():
        found = sorted(((p.stat().st_mtime, str(p)) for p in _SAVE_DIR.glob("p-*/state.snap") if p.parent != _STATE_DIR), reverse=True)
        if found:
            shown = ", ".join(f"load({p!r}) ({(time.time() - t) / 60:.0f} min ago)" for t, p in found[:3])
            return {"restored": [], "failed": [], "reason": f"no save() here; earlier servers of this folder left: {shown}"}
    return _repl._restore_state(_repl._user_ns, _paths(path)[0])


def _restore_helpers() -> None:
    for n, helper in _HELPERS.items():
        _repl._user_ns.setdefault(n, helper)


def delete(*names: str) -> str:
    """Delete variables by name and free memory."""
    ns = _repl._user_ns
    gone = [n for n in names if n in ns]
    for n in gone:
        value = ns.pop(n)
        if ns.get("_") is value:  # the last result shown: it would keep the object alive
            del ns["_"]
        del value
    _restore_helpers()
    gc.collect()
    return f"Deleted: {', '.join(gone) or 'nothing'}"


def _still_running() -> list[str]:
    """What the user's cells started and that goes on: tasks, threads, commands."""
    in_cell = lambda code: getattr(code, "co_filename", "").startswith("<cell-")
    tasks = [t.get_coro() for t in asyncio.all_tasks() if not t.done()]
    targets = [getattr(t, "_target", None) for t in threading.enumerate()]
    return ([f"task {c.__qualname__}()" for c in tasks if in_cell(getattr(c, "cr_code", None))]
            + [f"thread {f.__qualname__}()" for f in targets if in_cell(getattr(f, "__code__", None))]
            + [f"command {uhx_secrets.masked(h.command[:80])!r} (pid {h.pid})" for h in list(_bash_module._live_handles) if h.running])


def reset() -> str:
    """Delete every user variable, function and import: the namespace is as at start. What still runs is named, not stopped."""
    ns = _repl._user_ns
    names = [n for n in ns if n != "_" and n not in _HELPERS and n not in _FRESH]
    for n in [*names, "_"]:
        ns.pop(n, None)
    ns.update(_FRESH)  # names of the start that a cell had reused
    ns.update(_HELPERS)
    gc.collect()
    left = _still_running()
    return f"Reset {len(names)} variables." + (f" Still running, with the objects they use: {', '.join(left)}." if left else "")


def last_output(n: int | None = None) -> str:
    """Full text of truncated py_run output number `n` (the number its notice gives); the latest one by default."""
    folder = _STATE_DIR / "outputs"
    kept = sorted(int(p.stem) for p in folder.glob("*.txt") if p.stem.isdigit())
    if n is None:
        if not kept:
            return ""
        n = kept[-1]
    if n not in kept:
        raise ValueError(f"output {n} is not kept; available: {', '.join(map(str, kept)) or 'none'}")
    return (folder / f"{n}.txt").read_text(encoding="utf-8")


def _lines(text: str) -> list[str]:
    """Lines as grep, wc and editors count them: str.splitlines also cuts at form feeds, U+2028 and the like."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


async def wait(*handles, timeout: float = 110.0, tail: int = 20) -> str:
    """State and last lines of background commands, as soon as all have ended or after `timeout` s (they then go on)."""
    async def ended(h):
        await h

    for h in handles:
        h.poll()  # from here on the command is not tied to an await: a timeout or an interrupt leaves it running
        h._result_consumed = True  # reported here: no [bash terminé] line on top
    tasks = [asyncio.ensure_future(ended(h)) for h in handles]
    try:
        await asyncio.wait(tasks, timeout=timeout)
    finally:
        for t in tasks:
            t.cancel()
        for h in handles:
            h._result_consumed = h._done.is_set()
    blocks = []
    for h in handles:
        res, lines = h.poll(), [line.rsplit("\r", 1)[-1] for line in _lines(h.output())]  # a progress bar: its last state
        state_ = f"code {res.exit_code}, {res.duration:.1f} s" if res else f"en cours, {time.monotonic() - h._started:.1f} s"
        if len(lines) > tail:
            state_ += f", {tail} dernières lignes sur {len(lines)}"
        name = f" {h.command[:80]!r}" if len(handles) > 1 else ""
        blocks.append("\n".join([f"[{state_}]{name}", *lines[max(0, len(lines) - tail):]]))
    return "\n".join(blocks)


def view(path: str, start: int = 1, n: int = 80, encoding: str = "utf-8") -> str:
    """Lines start..start+n-1 of a text file, numbered like Read (`<n>\\t<line>`)."""
    data = Path(path).expanduser().read_bytes()
    try:
        text, bad = data.decode(encoding), ""
    except UnicodeDecodeError as exc:
        text, bad = data.decode(encoding, "replace"), f"\n[{_not_encoded(data, exc)}: shown with \\ufffd, try encoding='latin-1']"
    lines = _lines(text)
    start = max(start, 1)
    end = min(len(lines), start - 1 + n)
    body = "\n".join(f"{i}\t{lines[i - 1]}" for i in range(start, end + 1))
    return body + (f"\n[... {len(lines) - end} more lines]" if end < len(lines) else "") + bad


def _not_encoded(data: bytes, exc: UnicodeDecodeError) -> str:
    return f"not valid {exc.encoding} (line {data.count(b'\n', 0, exc.start) + 1})"


def _why_not_found(text: str, old: str) -> str:
    if "\r\n" in text and "\n" in old and old.replace("\r\n", "\n").replace("\n", "\r\n") in text:
        return "; the file has CRLF line ends: write \\r\\n in `old` and `new`"
    wanted = [" ".join(line.split()) for line in old.strip().split("\n")]
    lines = [" ".join(line.split()) for line in text.split("\n")]
    same = [i + 1 for i in range(len(lines) - len(wanted) + 1) if lines[i:i + len(wanted)] == wanted] if any(wanted) else []
    if same:
        return f"; same text with other whitespace at line {', '.join(map(str, same[:5]))}: view() shows it"
    first = next((w for w in wanted if w), "")
    near = [i + 1 for i, line in enumerate(lines) if first and first in line]
    return f"; its first line alone is at line {', '.join(map(str, near[:5]))}" if near else ""


def edit(path: str, old: str, new: str, count: int = 1, encoding: str = "utf-8") -> str:
    """Replace `old` by `new`; refuses (file untouched) unless `old` occurs exactly `count` times."""
    p = Path(path).expanduser()
    data = p.read_bytes()
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError(f"{p}: {_not_encoded(data, exc)}; file unchanged, give its encoding=, for example 'latin-1'") from None
    found = text.count(old) if old else 0
    if found != count:
        where, at = [], text.find(old) if old else -1
        while at >= 0 and len(where) < 10:
            where.append(str(text.count("\n", 0, at) + 1))
            at = text.find(old, at + len(old))
        why = f" (lines {', '.join(where)}{', ...' if found > 10 else ''})" if where else _why_not_found(text, old)
        raise ValueError(f"{p}: expected {count} occurrence(s) of `old`, found {found}{why}; file unchanged")
    _replace_file(p, text.replace(old, new).encode(encoding))
    return f"{p}: {count} replacement(s)"


def _replace_file(path: Path, data: bytes) -> None:
    """Write it whole or not at all; a link stays a link. A file with several names is written in place, to keep them one."""
    path = path.resolve()
    if path.stat().st_nlink > 1 or not os.access(path.parent, os.W_OK):
        path.write_bytes(data)
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        shutil.copystat(path, tmp)
        os.utime(tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---- floods of small prints: grouped, or each write costs a protocol frame on both sides ----
_EAGER_WRITES = 200  # a cell's first writes leave at once: nothing of an ordinary output waits in the kernel
_GROUP_CHARS = 32_768
_GROUP_SECONDS = 0.02
_group_lock = threading.RLock()
_group: dict = {"key": None, "parts": [], "size": 0, "cell": None, "writes": 0}
_group_waiting = threading.Event()
_raw_send = _repl._send


def _flush_group() -> None:
    with _group_lock:
        parts, _group["parts"], _group["size"] = _group["parts"], [], 0
        if parts:
            stream, cell = _group["key"]
            _raw_send({"event": stream, "id": cell, "text": "".join(parts)})


def _send_in_order(event) -> None:
    with _group_lock:
        _flush_group()
        _raw_send(event)


def _flush_late_groups() -> None:
    while True:
        _group_waiting.wait()
        time.sleep(_GROUP_SECONDS)
        _group_waiting.clear()
        _flush_group()


_tagged_write = _repl._TaggedWriter.write


def _grouped_write(self, text) -> int:
    cell = _repl._current_cell.get()
    with _group_lock:  # always taken before the writer's own lock
        if not isinstance(text, str) or len(text) >= _GROUP_CHARS:
            return _tagged_write(self, text)
        if cell != _group["cell"]:
            _group["cell"], _group["writes"] = cell, 0
        _group["writes"] += 1
        if _group["writes"] <= _EAGER_WRITES:
            return _tagged_write(self, text)
        if _group["key"] != (self._stream, cell):
            _flush_group()
            _group["key"] = (self._stream, cell)
        _group["parts"].append(text)
        _group["size"] += len(text)
        if _group["size"] >= _GROUP_CHARS:
            _flush_group()
        elif not _group_waiting.is_set():
            _group_waiting.set()
    return len(text)


_repl._send = _send_in_order
_repl._TaggedWriter.write = _grouped_write
_repl._TaggedWriter.flush = lambda self: _flush_group()
threading.Thread(target=_flush_late_groups, daemon=True).start()


# ---- a command killed with its interrupted cell: show what it had printed ----
PARTIAL_CAP = 3000
_wait = _BashHandle._wait


def _say_incomplete(self) -> None:
    """Said once: a count or a parse of an output with a hole in it would be wrong."""
    if self._buffer._dropped and not getattr(self, "_hole_said", False):
        self._hole_said = True
        print(f"[bash incomplet] {self.command[:200]!r}: {self._buffer._dropped} octets perdus au milieu de la sortie (2 Mo gardés). "
              "Écris-la dans un fichier pour la traiter.")


async def _wait_shown(self):
    try:
        result = await _wait(self)
        if _in_cell(self):
            _say_incomplete(self)
            if result.__dict__["exit_code"]:  # not through the attribute, which marks it as read
                _failed.append((self.command, result))
        return result
    except asyncio.CancelledError:
        # Harness interrupt of a one-shot command (a cancel made by the cell itself stays silent). Printed before the
        # kill: gather() ends the cell as soon as its first command is dead.
        if self._owned and _repl._active["interrupted"]:
            text = self._buffer.text().rstrip()
            cut = f"[... {len(text) - PARTIAL_CAP} chars cut ...]\n" if len(text) > PARTIAL_CAP else ""
            print(f"[bash interrompu] {self.command[:200]!r}, sortie partielle:\n{cut}{text[-PARTIAL_CAP:] or '(aucune)'}")
        raise


_BashHandle._wait = _wait_shown
_output = _BashHandle.output


def _output_checked(self) -> str:
    _say_incomplete(self)
    return _output(self)


_BashHandle.output = _output_checked


# ---- around each cell: exits, redirected stdout, failures nobody looked at ----
_bash_module = sys.modules["rlm.bash"]
_BashResult = _bash_module.BashResult
_bash_module._ACTIVITY_HISTORY_CAP = 1  # finished commands kept with their output for a panel this host does not have
_failed: list = []  # (command, result) of the commands that this cell awaited and that failed
_shown = None  # the result that ends the cell: its output is printed, its repr is only the code
_QUIET_1 = re.compile(r"\b(?:[ef]?grep|rg|pgrep|lsof|diff|cmp|test|which)\b|\[ ")  # code 1: nothing found, or different
_result_repr = _BashResult.__repr__
_stdout, _stderr = sys.stdout, sys.stderr


_init_handle = _BashHandle.__init__


def _init_checked(self, *args, **kwargs):
    try:
        os.getcwd()
    except FileNotFoundError:
        raise FileNotFoundError("bash(): the current folder no longer exists: os.chdir() to another one") from None
    _init_handle(self, *args, **kwargs)


_BashHandle.__init__ = _init_checked

# A task that fails while nobody awaits it says so only when it is collected, which a variable prevents.
_tasks_done: list = []


def _remember_failure(task) -> None:
    if not task.cancelled() and getattr(task, "_log_traceback", False):
        _tasks_done.append(task)


def _task_factory(loop, coro, **kwargs):
    task = asyncio.Task(coro, loop=loop, **kwargs)
    if getattr(getattr(coro, "cr_code", None), "co_filename", "").startswith("<cell-"):
        task.add_done_callback(_remember_failure)
    return task


asyncio.get_running_loop().set_task_factory(_task_factory)


def _say_failed_tasks() -> None:
    for task in _tasks_done:
        if task._log_traceback:  # False once somebody has read the exception
            task._log_traceback = False
            exc = task.exception()
            print(f"[tâche de fond en échec] {task.get_coro().__qualname__}(): {type(exc).__name__}: {exc}")
    _tasks_done.clear()


# A module of the user edited after its import: a second `import` gives the old version again.
_modules_seen: dict[str, tuple[str, int]] = {}
_modules_count = 0


def _user_modules() -> None:
    global _modules_count
    if len(sys.modules) == _modules_count:
        return
    _modules_count = len(sys.modules)
    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if name not in _modules_seen and isinstance(file, str) and file.endswith(".py"):
            file = os.path.abspath(file)
            if file.startswith(_ROOTS) and not file.startswith(_NOISE) and "/site-packages/" not in file:
                _modules_seen[name] = (file, _mtime(file))


def _mtime(file: str) -> int:
    try:
        return os.stat(file).st_mtime_ns
    except OSError:
        return 0


def _say_stale_modules(codes) -> None:
    names = {n for code in codes for n in code.co_names}
    for name, (file, seen) in list(_modules_seen.items()):
        if (now := _mtime(file)) == seen or not now:
            continue
        if "reload" in names or name not in sys.modules:
            _modules_seen[name] = (file, now)
        elif name.split(".")[-1] in names or name in names:
            _modules_seen[name] = (file, now)
            print(f"[module {name} modifié sur le disque depuis son import: importlib.reload({name}) pour la nouvelle version]")


def _in_cell(handle) -> bool:
    """The cell itself waits for the command (not rlm's own watcher, which waits for all of them)."""
    task = asyncio.current_task()
    return task is not None and "_notify_background_completion" not in getattr(task.get_coro(), "__qualname__", "")


def _result_getattribute(self, name):
    if name in ("exit_code", "output"):
        object.__getattribute__(self, "__dict__")["_read"] = True
    return object.__getattribute__(self, name)


def _repr_result(self) -> str:
    return f"[exit {self.exit_code}]" if self is _shown else _result_repr(self)


_BashResult.__getattribute__ = _result_getattribute
_BashResult.__repr__ = _repr_result
_repl._TaggedWriter.close = lambda self: None  # closed, it would silence every later cell
_run_codes = _repl._run_codes


async def _run_codes_checked(codes, ns):
    global _shown
    _failed.clear()
    _say_failed_tasks()  # since the last cell
    try:
        value = await _run_codes(codes, ns)
        if inspect.iscoroutine(value) and inspect.getcoroutinestate(value) == inspect.CORO_CREATED:
            print(f"[await oublié] {value.__qualname__}() n'a pas été exécuté: écris `await {value.__qualname__}(...)`")
            if not any(v is value for v in list(ns.values())):
                value.close()  # or Python would complain of it in a later cell
        for result in value if isinstance(value, (list, tuple)) else (value,):
            if isinstance(result, _BashResult):
                result.exit_code  # about to be shown
        if isinstance(value, _BashResult):
            _shown = value
            print(value.output, end="" if value.output.endswith("\n") or not value.output else "\n")
        return value
    except SystemExit as exc:
        raise ExitBlocked(f"SystemExit({'' if exc.code is None else repr(exc.code)}): the cell stops here, the REPL goes on") from exc
    finally:
        moved = [n for n, own in (("stdout", _stdout), ("stderr", _stderr)) if getattr(sys, n) is not own]
        sys.stdout, sys.stderr = _stdout, _stderr
        if moved:
            print(f"[{' et '.join(moved)} rétabli: la cellule l'avait remplacé, ce qu'elle a écrit ailleurs n'est pas affiché]")
        _say_failed_tasks()
        _say_stale_modules(codes)
        _user_modules()
        for command, result in _failed:
            if not result.__dict__.get("_read") and not (result.__dict__["exit_code"] == 1 and _QUIET_1.search(command)):
                print(f"[bash: code {result.__dict__['exit_code']}, non lu] {command[:200]!r}")
        _failed.clear()


_repl._run_codes = _run_codes_checked


# ---- documents: extracts that contain given words ----
_PLAIN = str.maketrans({"’": "'", "‘": "'", "‐": "-", "‑": "-"})


def _fold(text: str) -> tuple[str, array | None]:
    """Without accents nor capitals, and the position of each character in `text` (None: the same)."""
    text = text.translate(_PLAIN)
    table = {}
    for c in set(text):
        if not c.isascii():
            table[ord(c)] = "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x)).lower()
        elif c.isupper():
            table[ord(c)] = c.lower()
    folded = text.translate(table)
    if all(len(v) == 1 for v in table.values()):
        return folded, None
    return folded, array("I", (i for i, c in enumerate(text) for _ in table.get(ord(c), c)))  # 4 bytes each, a list takes 40


def _word_pattern(word: str) -> re.Pattern:
    """Start of a word, whatever the line breaks and hyphenation: "contest" finds "contes-\ntation", on two pages too."""
    parts = _fold(word)[0].split()
    body = r"\s+".join("(?:-\n{1,2}|\xad\n{0,2})?".join(map(re.escape, p)) for p in parts)
    first, last = parts[0][0], parts[-1][-1]
    return re.compile((r"(?<!\w)" if first.isascii() and first.isalnum() else "") + body + (r"(?!\d)" if last.isdigit() else ""))


def _pptx_pages(path: str) -> tuple[list[str], bool]:
    import pptx
    skipped = False

    def texts(shapes):
        nonlocal skipped
        for s in shapes:
            if s.shape_type == 6:  # group
                yield from texts(s.shapes)
            elif s.has_text_frame:
                yield s.text_frame.text
            elif getattr(s, "has_table", False) and s.has_table:
                yield from (" | ".join(c.text for c in row.cells) for row in s.table.rows)
            else:
                skipped = True
    pages = []
    for slide in pptx.Presentation(path).slides:
        t = list(texts(slide.shapes))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            t.append("Notes : " + slide.notes_slide.notes_text_frame.text)
        pages.append("\n".join(t))
    return pages, skipped


def _doc_pages(doc) -> tuple[list[str], str, list[str]]:
    """Texts, what each one is ("p." page, "diapo" slide, "l." line), warnings."""
    if hasattr(doc, "page_count") and hasattr(doc, "load_page"):
        return [p.get_text() for p in doc], "p.", []
    if isinstance(doc, str) and ("\n" in doc or len(doc) > 1000):
        return doc.splitlines(), "l.", []
    path = Path(doc).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"{path} (a text to search instead of a path needs at least one line break)")
    kind = path.suffix.lower()
    if kind == ".pptx":
        pages, skipped = _pptx_pages(str(path))
        return pages, "diapo", ["images et graphiques non cherchés"] if skipped else []
    if kind in (".pdf", ".docx", ".epub", ".xps"):
        import pymupdf
        with pymupdf.open(path) as d:
            if d.needs_pass:
                raise ValueError(f"{path}: password needed")
            return [p.get_text() for p in d], "p.", ["pages calculées ici, pas celles du fichier d'origine"] if kind in (".docx", ".epub") else []
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        raise ValueError(f"{path}: not a text, PDF, PPTX, DOCX or EPUB file")
    text = data.decode("utf-8", "replace")
    return text.splitlines(), "l.", [f"{text.count(chr(0xFFFD))} caractères illisibles (pas de l'UTF-8)"] if "\ufffd" in text else []


def _ranges(numbers) -> str:
    out: list[list[int]] = []
    for n in sorted(set(numbers)):
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in out)


class Pieces(list):
    """Header, extracts, warnings: shown as one text, and complete too when a cell loops over it."""

    def __repr__(self) -> str:
        return "\n".join(self)


def passages(doc, words, context: int = 250, limit: int | None = 8) -> Pieces:
    """Extracts of a document (path, pymupdf document or text) around words, with their page (line for a text).

    words: a string (each word is searched, "quoted words" as a phrase) or a list of words and phrases. Accents, capitals and word
    endings are ignored. The extracts with the most words, rare ones first, are chosen; they are shown in the document's order.
    """
    if isinstance(words, str):
        terms = [a or b for a, b in re.findall(r'"([^"]+)"|([^\s"]+)', words)]
        terms = [t for t in terms if len(t) > 2 or not t.isascii() or not t.isalpha()] or terms
    else:
        terms = list(words)
    terms = list(dict.fromkeys(t.strip() for t in terms if re.search(r"\w", t)))
    if not terms:
        raise ValueError("no word to search")
    pages, unit, notes = _doc_pages(doc)
    starts, size = [], 0
    for p in pages:
        starts.append(size)
        size += len(p) + 1
    text = "\n".join(pages)
    folded, where = _fold(text)
    if unit != "l." and (empty := [i for i, p in enumerate(pages, 1) if not p.strip()]):
        notes.append(f"sans texte, donc non cherchées (scan ou image ?) : {unit} {_ranges(empty)}")
    hits = []
    for t in terms:
        for m in _word_pattern(t).finditer(folded):
            hits.append((where[m.start()], where[m.end() - 1] + 1, t) if where else (m.start(), m.end(), t))
    hits.sort()
    number = {t: sum(h[2] == t for h in hits) for t in terms}
    counts = ", ".join(f"{t} {n}" for t, n in number.items())
    whole = f"{len(pages)} {'lignes' if unit == 'l.' else 'diapos' if unit == 'diapo' else 'pages'}"
    notes = "".join(f"[{n}]\n" for n in notes)
    if not hits:
        return Pieces([f"[aucun résultat dans {whole} : {counts}. Essaie d'autres mots : le texte peut dire la même chose autrement]\n{notes}"])
    blocks = []  # [start, end, words found, first and last position of a word: they give the page]
    for a, b, t in hits:
        if blocks and a - context <= blocks[-1][1] and b - blocks[-1][0] <= 3 * context:
            blocks[-1][1] = max(blocks[-1][1], b + context)
            blocks[-1][2].add(t)
            blocks[-1][4] = b - 1
        else:
            blocks.append([max(0, a - context), b + context, {t}, a, b - 1])
    page = lambda pos: bisect.bisect_right(starts, pos)
    best = sorted(range(len(blocks)), key=lambda i: (-sum(math.log(1 + len(hits) / number[t]) for t in blocks[i][2]), i))
    shown = sorted(best[:limit])
    out = [f"[{len(hits)} occurrences dans {whole} : {counts}. {len(shown)} extraits affichés sur {len(blocks)}]\n{notes}"]
    for i in shown:
        a, b, _, first, last = blocks[i]
        b = min(b, len(text))
        while a and not text[a - 1].isspace():
            a -= 1
        while b < len(text) and not text[b].isspace():
            b += 1
        p, q = page(first), page(last)
        body = re.sub(r"\n\s*\n+", "\n", text[a:b].strip())
        out.append(f"--- {unit} {p if p == q else f'{p}-{q}'}\n{'… ' if a else ''}{body}{' …' if b < len(text) else ''}\n")
    if left := [i for i in range(len(blocks)) if i not in set(shown)]:
        out.append(f"[LISTE COUPÉE, {len(left)} extraits non affichés : {unit} {_ranges(page(blocks[i][3]) for i in left)} ; tous : limit=None]")
    out.append("[extraits seulement : une exception ou une définition peut être ailleurs, avec d'autres mots. Pour résumer le document, le lire en entier, par sections]")
    return Pieces(out)


# ---- literature: PubMed, arXiv, Crossref ----
# Requests carry the question only: no e-mail, no name, no identifier. Pauses: the limits these services publish for anonymous use.
_PAUSE = {"eutils.ncbi.nlm.nih.gov": 0.4, "export.arxiv.org": 3.0, "api.crossref.org": 1.1}
_last_call: dict[str, float] = {}
_http_lock = threading.Lock()
_ATOM = {"a": "http://www.w3.org/2005/Atom", "o": "http://a9.com/-/spec/opensearch/1.1/", "x": "http://arxiv.org/schemas/atom"}


def _http(url: str, **params) -> bytes:
    host = urllib.parse.urlsplit(url).netloc
    full = f"{url}?{urllib.parse.urlencode(params)}"
    with _http_lock:
        for attempt in (1, 2):
            time.sleep(max(0.0, _last_call.get(host, 0) + _PAUSE[host] - time.monotonic()))
            try:
                with urllib.request.urlopen(full, timeout=40) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if attempt == 2 or e.code not in (429, 500, 502, 503, 504):
                    detail = " ".join(re.sub(r"<[^>]+>", " ", e.read(2000).decode("utf-8", "replace")).split())[:300]
                    raise RuntimeError(f"{host}: HTTP {e.code} {detail}") from None
                wait_s = e.headers.get("Retry-After", "")
                time.sleep(min(int(wait_s), 15) if wait_s.isdigit() else 4)
            except (urllib.error.URLError, TimeoutError) as e:
                raise RuntimeError(f"{host}: {getattr(e, 'reason', e)}") from None
            finally:
                _last_call[host] = time.monotonic()


class Papers(list):
    """Results of papers(): a list of dicts (title, year, authors, journal, doi, url, abstract, notice); .total, .notes."""

    def __init__(self, items=(), source="", query="", total=0, notes=()):
        super().__init__(items)
        self.source, self.query, self.total, self.notes = source, query, total, list(notes)

    def __reduce__(self):
        return Papers, (list(self), self.source, self.query, self.total, self.notes)

    def __repr__(self) -> str:
        out = [f"[{self.source} : {len(self)} articles affichés sur {self.total} trouvés pour : {self.query}]"] + [f"[{n}]" for n in self.notes]
        if not self.total:
            return "\n".join(out + ["[aucun résultat : cela ne prouve pas qu'il n'existe rien. Essaie d'autres mots ou une autre source]"])
        for i, p in enumerate(self):
            flags = "".join(f" [{x}]" for x in ([p["notice"]] if p["notice"] else []) + ([] if p["abstract"] else ["sans résumé"]))
            out.append(f"{i}. {p['title']} ({p['year'] or 'année ?'}) {p['doi'] or p['url']}{flags}")
        return "\n".join(out + ["[un titre sert à trier, pas à conclure : lire [i]['abstract'] de chaque article retenu, et le texte pour un chiffre ou un point "
                                "contesté ; chercher aussi les résultats contraires]"])


def _clean(text) -> str:
    return " ".join(html.unescape(text or "").split())


def _flat(node) -> str:
    return "" if node is None else " ".join("".join(node.itertext()).split())


def _pubmed(question: str, n: int) -> Papers:
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
    found = json.loads(_http(base + "esearch.fcgi", db="pubmed", retmode="json", sort="relevance", retmax=n, term=question), strict=False)["esearchresult"]
    if "ERROR" in found:
        raise RuntimeError(f"PubMed: {found['ERROR']}")
    notes, bad = [], found.get("errorlist") or {}
    if missing := (bad.get("phrasesnotfound") or []) + (bad.get("fieldsnotfound") or []):
        notes.append(f"mots IGNORÉS par PubMed, car introuvables : {', '.join(missing)}")
    if warn := (found.get("warninglist") or {}).get("outputmessages"):
        notes.append(" ; ".join(warn))
    ids, items = found.get("idlist") or [], []
    if ids:
        root = ElementTree.fromstring(_http(base + "efetch.fcgi", db="pubmed", retmode="xml", id=",".join(ids)))
        for a in root:
            pmid = a.findtext(".//PMID")
            if not pmid or a.tag not in ("PubmedArticle", "PubmedBookArticle"):
                continue
            art = a.find(".//Article") if a.tag == "PubmedArticle" else a.find(".//BookDocument")
            abstract = "\n".join(f"{x.get('Label')}: {_flat(x)}" if x.get("Label") else _flat(x) for x in art.findall("./Abstract/AbstractText"))
            date = art.find(".//JournalIssue/PubDate" if a.tag == "PubmedArticle" else ".//PubDate")
            year = None if date is None else re.search(r"(?:1[89]|20)\d\d", date.findtext("Year") or date.findtext("MedlineDate") or "")
            kinds = {_flat(x) for x in art.iter("PublicationType")}
            refs = {x.get("RefType") for x in a.iter("CommentsCorrections")}
            flags = [t for t, yes in (("RÉTRACTÉ", "Retracted Publication" in kinds or "RetractionIn" in refs), ("avis d'inquiétude publié", "ExpressionOfConcernIn" in refs),
                                      ("erratum publié", "ErratumIn" in refs), ("protocole", "Clinical Trial Protocol" in kinds)) if yes]
            doi = next((_flat(x) for x in a.findall("./PubmedData/ArticleIdList/ArticleId") + a.findall("./PubmedBookData/ArticleIdList/ArticleId") if x.get("IdType") == "doi"), None)
            items.append(dict(title=_flat(art.find("ArticleTitle")) or _flat(art.find(".//BookTitle")) or "(sans titre)", year=int(year[0]) if year else None,
                              authors=[" ".join(filter(None, (x.findtext("LastName"), x.findtext("Initials")))) or _flat(x.find("CollectiveName")) for x in art.findall("./AuthorList/Author")],
                              journal=_flat(art.find("./Journal/Title")) or None, doi=doi, url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/", abstract=abstract, notice=", ".join(flags)))
        if len(items) < len(ids):
            notes.append(f"{len(ids) - len(items)} notices non reçues de PubMed")
    return Papers(items, "PubMed", question, int(found["count"]), notes)


def _arxiv(question: str, n: int) -> Papers:
    query = question
    if not re.search(r"\b(?:ti|au|abs|co|jr|cat|rn|id|all):|\b(?:AND|OR|ANDNOT)\b", question):
        query = " AND ".join(f"all:{w}" for w in re.findall(r'"[^"]+"|[^\s"]+', question))
    root = ElementTree.fromstring(_http("https://export.arxiv.org/api/query", search_query=query, max_results=n, sortBy="relevance"))
    items = []
    for e in root.findall("a:entry", _ATOM):
        url = e.findtext("a:id", "", _ATOM)
        if "/api/errors" in url:
            raise RuntimeError(f"arXiv: {_flat(e.find('a:summary', _ATOM))}")
        ident = re.sub(r"v\d+$", "", url.split("/abs/")[-1])
        comment = e.findtext("x:comment", "", _ATOM)
        items.append(dict(title=_flat(e.find("a:title", _ATOM)), year=int(e.findtext("a:published", "0", _ATOM)[:4]) or None,
                          authors=[_flat(x) for x in e.findall("a:author/a:name", _ATOM)], journal=e.findtext("x:journal_ref", None, _ATOM),
                          doi=e.findtext("x:doi", None, _ATOM) or f"10.48550/arXiv.{ident}", url=url, abstract=_flat(e.find("a:summary", _ATOM)),
                          notice="RETIRÉ" if re.search(r"(?i)\bwithdrawn\b", comment) else ""))
    return Papers(items, "arXiv", query, int(root.findtext("o:totalResults", "0", _ATOM)), ["prépublications, souvent sans relecture par des pairs"] if items else [])


def _crossref(question: str, n: int) -> Papers:
    got = json.loads(_http("https://api.crossref.org/works", **{"query.bibliographic": question, "rows": n,
                           "select": "DOI,title,issued,abstract,author,container-title,type,updated-by,URL"}))["message"]
    items = []
    for w in got["items"]:
        year = ((w.get("issued") or {}).get("date-parts") or [[None]])[0]
        updates = {x.get("type", "") for x in w.get("updated-by") or []}
        flags = [t for t, yes in (("RÉTRACTÉ", updates & {"retraction", "removal", "withdrawal"}), ("avis d'inquiétude publié", "expression_of_concern" in updates),
                                  ("erratum publié", updates & {"erratum", "correction", "corrigendum"})) if yes]
        items.append(dict(title=_clean(re.sub(r"<[^>]+>", "", " ".join(w.get("title") or []))) or "(sans titre)", year=year[0] if year else None,
                          authors=[" ".join(filter(None, (a.get("family") or a.get("name"), a.get("given")))) for a in w.get("author") or []],
                          journal=_clean(" ".join(w.get("container-title") or [])) or None, doi=w["DOI"], url=w.get("URL"),
                          abstract=_clean(re.sub(r"<[^>]+>", " ", w.get("abstract") or "")), notice=", ".join(flags)))
    return Papers(items, "Crossref", question, got["total-results"], ["total : articles qui ont AU MOINS UN des mots ; résumés souvent absents"] if items else [])


async def papers(question: str, source: str = "pubmed", n: int = 15) -> Papers:
    """Search the literature: shows titles, years, DOI and the total; the abstracts stay in the result (`p[0]["abstract"]`).

    source: "pubmed" (English keywords or PubMed syntax), "arxiv" (all words, or arXiv syntax) or "crossref" (any word, all fields of science).
    """
    search = {"pubmed": _pubmed, "arxiv": _arxiv, "crossref": _crossref}.get(source.lower())
    if not search:
        raise ValueError(f"unknown source {source!r}: pubmed, arxiv or crossref")
    if not question.strip():
        raise ValueError("empty question")
    return await asyncio.to_thread(search, question.strip(), max(1, min(int(n), 100)))


# ---- activity journal: what a cell really did (bash, files), read by the host after each cell ----
_ACT = os.environ.get("UHX_ACTIONS")
_ROOTS = tuple(str(p) + "/" for p in (Path.home(), "/tmp", "/private/tmp", "/private/var/folders", "/var/folders", "/Volumes"))
_NOISE = tuple(str(p) + "/" for p in {sys.prefix, sys.base_prefix, os.path.realpath(sys.base_prefix), Path(__file__).parent,
                                      Path.home() / ".claude" / "state", Path.home() / "Library" / "Caches"})


def _emit(**action) -> None:
    if "c" in action:
        action["c"] = uhx_secrets.masked(action["c"])
    os.write(_act_fd, (json.dumps(action, ensure_ascii=False) + "\n").encode("utf-8", "replace"))


def _user_path(raw) -> str | None:
    if not isinstance(raw, (str, bytes, os.PathLike)):
        return None  # already a file descriptor
    p = os.path.abspath(os.fsdecode(raw))
    if not p.startswith(_ROOTS) or p.startswith(_NOISE) or "/site-packages/" in p or p.endswith(".pyc"):
        return None
    return p


def _audit(event: str, args: tuple) -> None:
    try:
        if event == "open":
            p = _user_path(args[0])
            if not p:
                return
            if (args[2] or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                _emit(k="write", p=p)
            else:
                st = os.stat(p)
                if stat.S_ISREG(st.st_mode):
                    _emit(k="read", p=p, n=st.st_size)
        elif event in ("os.remove", "os.rmdir", "shutil.rmtree"):
            # rmtree deletes its content through a dir_fd: those names are not relative to the cwd, and the tree is logged
            if event != "shutil.rmtree" and args[1] != -1:
                return
            if p := _user_path(args[0]):
                _emit(k="delete", p=p)
        elif event in ("os.rename", "shutil.move"):
            if p := _user_path(args[1]):
                _emit(k="write", p=p)
        elif event == "subprocess.Popen":
            f = sys._getframe(1)
            while f:  # rlm's own shell and ps: the command itself is logged by _finalize_logged
                if f.f_code.co_filename.endswith("/rlm/bash.py"):
                    return
                f = f.f_back
            cmd = args[1]
            _emit(k="bash", c=(cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))[:300], n=0)
    except Exception:
        pass  # a journal must never break the cell


if _ACT:
    tempfile.gettempdir()  # its one-off probe file must not show up as an action

    _act_fd = os.open(_ACT, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    _finalize = _BashHandle._finalize

    def _finalize_logged(self, exit_code, output=None):
        try:  # before the original: the awaiting cell may end as soon as it returns
            if not self._done.is_set():
                _emit(k="bash", c=self.command[:300], x=exit_code, s=round(time.monotonic() - self._started, 1),
                      n=len(self._buffer.text() if output is None else output))
        except Exception:
            pass
        return _finalize(self, exit_code, output)

    _BashHandle._finalize = _finalize_logged
    sys.addaudithook(_audit)


# ---- names: the helpers of the namespace, and what the reserved names mean at start ----
_NOTHING = object()
_FRESH = {n: v for n, v in _repl._user_ns.items() if n != "_"}  # what the kernel and the bootstrap put there before this module
_HELPERS = {"bash": _bash, **{n: globals()[n] for n in __all__ if n != "CmdResult"}}
_RESERVED = {**{n: _repl._user_ns.get(n, _NOTHING) for n in _repl._ALWAYS_SKIP}, "bash": _bash, "asyncio": asyncio, "rlm": sys.modules["rlm"]}
