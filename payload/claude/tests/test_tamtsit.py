"""End-to-end tests for ../mcp_tamtsit.py (host) + vendored rlm kernel, over real MCP stdio.

Run:  cd ~/.claude/tests && ~/.claude/repl-venv/bin/python -m unittest -v test_tamtsit
      or, in a clone, from payload/claude/tests with any environment that has the packages of payload/requirements-*.txt
All of it, faster:  python parallel.py    Some classes:  python parallel.py Memory Files
"""
import asyncio
import atexit
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import Implementation
# same budget rule as the host: the server inherits CTX_REPLACE_TRIGGER_BYTES
TRIGGER = int(os.environ.setdefault("CTX_REPLACE_TRIGGER_BYTES", "12000"))  # what install.sh sets

PY = sys.executable
ROOT = Path(__file__).resolve().parent.parent  # the copy next to these tests: ~/.claude, or a clone of the repository
SRV = str(ROOT / "mcp_tamtsit.py")
SLOW = 4 if os.environ.get("CI") else 1  # shared machines: the speed limits below are for a quiet Mac
os.environ.pop("NO_COLOR", None)  # set in a py_run kernel: would hide what the server must set itself
# Everything the tests write goes there, removed at the end: never the user's real state nor journal.
TMP = Path(os.path.realpath(tempfile.mkdtemp(prefix="uhx-tests-")))
tempfile.tempdir = os.environ["TMPDIR"] = str(TMP)
(TMP / "home").mkdir()
(TMP / "home/.local").symlink_to(Path.home() / ".local")  # deckcraft-cli finds its program there
os.environ["HOME"] = str(TMP / "home")
os.environ["UHX_LOG"] = str(TMP / "log.jsonl")


@atexit.register
def leave_nothing():
    for _ in range(20):  # a kernel that is quitting may still write its last snapshot
        shutil.rmtree(TMP, ignore_errors=True)
        if not TMP.exists():
            break
        time.sleep(.25)


def text(r):
    return "\n".join(getattr(c, "text", "") for c in r.content)


@contextlib.asynccontextmanager
async def server(cwd=None, client=None, **env):
    own = cwd is None  # a caller-supplied cwd keeps its state dir across servers (persistence test)
    cwd = cwd or tempfile.mkdtemp(prefix="uhx-test-")
    params = StdioServerParameters(command=PY, args=[SRV], env=dict(os.environ, **{"CLAUDE_CODE_SESSION_ID": "test", **env}), cwd=cwd)
    try:
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w, client_info=client and Implementation(name=client, version="1")) as s:
                s.init = await s.initialize()
                s.cwd = cwd
                yield s
    finally:
        if own:
            cleanup_state(cwd)


def cleanup_state(cwd):
    shutil.rmtree(Path.home() / ".claude/state/kernels" / hashlib.sha1(os.path.realpath(cwd).encode()).hexdigest()[:12],
                  ignore_errors=True)


async def run(s, code, timeout=30, to=90):
    r = await asyncio.wait_for(s.call_tool("py_run", dict(code=code, timeout=timeout)), to)
    return text(r)


async def gone(pid: int, to=30) -> None:
    """Wait for the end of a kernel whose server has stopped."""
    for _ in range(to * 10):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"kernel {pid} still runs after {to} s")


def pgrep(pattern: str) -> str:
    # [x] trick keeps pgrep from matching its own shell
    pat = "[" + pattern[0] + "]" + pattern[1:]
    return subprocess.run(f"pgrep -f '{pat}'", shell=True, capture_output=True, text=True).stdout.strip()


class Basics(unittest.IsolatedAsyncioTestCase):
    async def test_single_tool_and_instructions(self):
        async with server() as s:
            self.assertTrue(s.init.instructions)
            self.assertIn("bash(", s.init.instructions)
            self.assertLess(len(s.init.instructions), 1300)  # always in context: what the tool description says is not repeated
            for module in ("pymupdf", "duckdb"):  # named only if its profile is installed
                self.assertEqual(f"`{module}`" in s.init.instructions, importlib.util.find_spec(module) is not None)
            self.assertEqual({t.name for t in (await s.list_tools()).tools}, {"py_run"})

    async def test_expr_state_traceback_syntax(self):
        async with server() as s:
            self.assertEqual(await run(s, "1+1"), "2")
            await run(s, "data = [1, 2, 3]\ndef f(x):\n    return x * 2")
            self.assertEqual(await run(s, "sum(data) + f(2)"), "10")
            self.assertIn("data: list", await run(s, "state()"))
            r = await run(s, "def g():\n    return 1/0\ng()")
            self.assertIn("return 1/0", r)  # source line comes from linecache <cell-N>
            self.assertIn("ZeroDivisionError", r)
            self.assertIn("SyntaxError", await run(s, "def ("))
            self.assertIn("[stderr]\ne1", await run(s, "import sys; print('e1', file=sys.stderr)"))
            self.assertIn("Deleted: data", await run(s, "delete('data')"))

    async def test_bash_api_and_compat(self):
        async with server() as s:
            r = await run(s, "r = await bash('echo out1; echo err1 >&2; echo out2; exit 3')\n(r.exit_code, r.output)")
            self.assertEqual(r, "(3, 'out1\\nerr1\\nout2\\n')")
            self.assertEqual(await run(s, "(await run_cmd('echo hi')).stdout"), "hi\n")
            self.assertIn("hello", await run(s, "%%bash\necho hello"))
            self.assertIn("[exit 2]", await run(s, "%%bash\nexit 2"))
            self.assertIn("EDITOR=true", await run(s, "(await bash('echo EDITOR=$EDITOR PAGER=$PAGER')).output + ''"))

    async def test_chdir_and_environ_persist(self):
        async with server() as s:
            self.assertIn("/tmp", await run(s, "import os; os.chdir('/tmp'); (await bash('pwd')).output"))
            self.assertIn("v42", await run(s, "os.environ['UHX_T'] = 'v42'; (await bash('echo $UHX_T')).output"))

    @unittest.skipUnless(shutil.which("codegraph"), "codegraph not installed")
    async def test_cg_sees_a_file_added_after_indexing(self):
        d = tempfile.mkdtemp(prefix="uhx-cg-")
        Path(d, "a.py").write_text("def alpha_one(): return 1\n")
        subprocess.run(["codegraph", "init", d], check=True, capture_output=True)
        Path(d, "b.py").write_text("def beta_two(): return alpha_one()\n")
        async with server() as s:
            self.assertIn("b.py", await run(s, f"await cg('beta_two', cwd={d!r})"))
            r = await run(s, "import asyncio, pathlib\n"
                             f"rs = await asyncio.gather(*[cg('beta_two', cwd={d!r}) for _ in range(6)])\n"
                             "print(sum('not synced' in r for r in rs), all('b.py' in r for r in rs))\n"
                             f"pathlib.Path({d!r}, 'c.py').write_text('def gamma_three(): return 3\\n')\n"
                             f"print('c.py' in await cg('gamma_three', cwd={d!r}))")  # an edit made just after a sync is seen
            self.assertEqual(r, "0 True\nTrue")


class Activity(unittest.IsolatedAsyncioTestCase):
    async def test_journal_records_real_actions_and_tokens(self):
        d = Path(tempfile.mkdtemp(prefix="uhx-act-"))
        (d / "big.txt").write_text("x" * 37_000)
        log = d / "log.jsonl"
        async with server(UHX_LOG=str(log)) as s:
            self.assertNotIn("ctx", json.dumps((await s.list_tools()).tools[0].model_dump(mode="json")["input_schema"]))
            await run(s, f"from pathlib import Path\nd = Path({str(d)!r})\nfor _ in range(3): t = (d/'big.txt').read_text()\n"
                         "(d/'out.txt').write_text('a'); (d/'out.txt').unlink()\nr = await bash('echo hi; exit 3')\nlen(t)")
            await run(s, "1/0")
            await run(s, "%%bash\necho shell")
            await run(s, "print('z' * 50_000)")
        a, b, c, d = [json.loads(x) for x in log.read_text().splitlines()]
        self.assertEqual(a["count"], {"bash": 1, "read": 1, "write": 1, "delete": 1})
        sh = next(x for x in a["actions"] if x["k"] == "bash")
        self.assertEqual((sh["c"], sh["x"], sh["n"]), ("echo hi; exit 3", 3, 3))
        self.assertTrue(a["ok"] and a["in"] > 0 and a["out"] > 40 and not {"used", "base"} & a.keys(), a)
        self.assertTrue(d["out"] < 20 < d["in"], d)  # "out": the code Claude wrote; "in": what it got back
        self.assertEqual((b["ok"], b["actions"]), (False, []))
        self.assertTrue(a["mem"]["peak"] >= a["mem"]["kernel"] > 1 << 20 < a["mem"]["server"] and a["mem"]["commands"] == 0, a["mem"])
        self.assertEqual((c["title"], c["count"]["bash"]), ("%%bash", 1))
        self.assertEqual((a["cut"], d["cut"] > 30_000), (0, True))
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    async def test_memory_is_published_while_a_long_cell_runs(self):
        d = Path(tempfile.mkdtemp(prefix="uhx-act-"))
        live = d / "py_run-memory-test.json"
        async with server(UHX_LOG=str(d / "log.jsonl")) as s:
            await run(s, "import asyncio")
            self.assertFalse(live.exists())  # a short cell writes nothing
            cell = asyncio.create_task(run(s, "x = b'1' * (200 << 20)\nawait asyncio.sleep(5)"))
            await asyncio.sleep(3.5)
            self.assertGreater(json.loads(live.read_text())["kernel"], 200 << 20)
            await cell
        self.assertEqual([p.name for p in d.iterdir()], ["log.jsonl"])

    async def test_rmtree_logs_the_tree_not_wrong_paths(self):
        d = Path(os.path.realpath(tempfile.mkdtemp(prefix="uhx-act-")))
        (d / "t" / "sub").mkdir(parents=True)
        (d / "t" / "sub" / "a.py").write_text("")
        log = d / "log.jsonl"
        async with server(UHX_LOG=str(log)) as s:
            await run(s, f"import shutil; shutil.rmtree({str(d / 't')!r})")
        acts = json.loads(log.read_text())["actions"]
        self.assertEqual([a["p"] for a in acts if a["k"] == "delete"], [str(d / "t")])

    async def test_concurrent_calls_do_not_mix_actions(self):
        log = Path(tempfile.mkdtemp(prefix="uhx-act-")) / "log.jsonl"
        async with server(UHX_LOG=str(log)) as s:
            await asyncio.gather(*(run(s, f"(await bash('echo n{i}')).output") for i in range(5)))
        for rec in map(json.loads, log.read_text().splitlines()):
            self.assertEqual([x["c"] for x in rec["actions"]], [rec["title"].split("'")[1]])


class Resilience(unittest.IsolatedAsyncioTestCase):
    async def test_systemexit_cancelled_keyboardinterrupt(self):
        async with server() as s:
            await run(s, "keep = 41")
            self.assertIn("disabled in this REPL", await run(s, "import sys; sys.exit(3)"))
            self.assertIn("disabled in this REPL", await run(s, "exit()"))
            self.assertIn("CancelledError", await run(s, "import asyncio; raise asyncio.CancelledError()"))
            self.assertIn("KeyboardInterrupt", await run(s, "raise KeyboardInterrupt()"))
            self.assertEqual(await run(s, "keep + 1"), "42")

    async def test_raw_systemexit_kills_kernel_but_server_recovers(self):
        async with server() as s:
            await run(s, "keep = 3")
            await asyncio.sleep(1.5)  # first snapshot
            r = await run(s, "raise SystemExit(1)")
            self.assertIn("ExitBlocked: SystemExit(1)", r)  # a script's own exit fails its cell, the kernel stays
            self.assertEqual(await run(s, "keep"), "3")
            r = await run(s, "import os; os._exit(1)")
            self.assertIn("noyau terminé", r)
            r = await run(s, "keep")
            self.assertIn("3", r)
            self.assertIn("redémarré", r)

    async def test_concurrent_calls_isolated(self):
        async with server() as s:
            code = "import asyncio\nprint('S{i}')\nawait asyncio.sleep(0.1)\nprint('E{i}')\n'R{i}'"
            res = await asyncio.gather(*[run(s, code.format(i=i)) for i in range(12)])
            for i, r in enumerate(res):
                for j in range(12):
                    if j != i:
                        self.assertNotIn(f"S{j}\n", r + "\n")
                        self.assertNotIn(f"E{j}\n", r + "\n")
                self.assertIn(f"S{i}", r)
                self.assertIn(f"E{i}", r)

    async def test_stray_writes_cannot_corrupt_protocol(self):
        async with server() as s:
            r = await run(s, "import os, subprocess, threading\nos.system('echo HELLO-FD1')\nos.write(1, b'{garbage}\\n')\n"
                             "subprocess.run(['echo', 'HELLO-SUB'])\nthreading.Thread(target=lambda: print('bg')).start()\n'done'")
            self.assertIn("HELLO-FD1", r)
            self.assertTrue(r.endswith("done"))
            self.assertEqual(await run(s, "2*2"), "4")
            self.assertIn("EOFError", await run(s, "input('?')"))

    async def test_async_timeout_keeps_state(self):
        async with server() as s:
            await run(s, "keep = 7")
            t = time.monotonic()
            r = await run(s, "import asyncio; await asyncio.sleep(60)", timeout=1)
            self.assertLess(time.monotonic() - t, 5)
            self.assertIn("[timeout]", r)
            self.assertEqual(await run(s, "keep"), "7")

    async def test_sync_loop_interrupted_keeps_state(self):
        async with server() as s:
            await run(s, "keep = 8")
            t = time.monotonic()
            r = await run(s, "while True: pass", timeout=1)
            self.assertLess(time.monotonic() - t, 6)
            self.assertIn("[timeout]", r)
            self.assertEqual(await run(s, "keep"), "8")

    async def test_a_cell_whose_kernel_dies_never_runs_twice(self):
        """The host sends a cell again when the pipe is closed: only if the kernel cannot have read all of it."""
        async def deaths(kill):
            async with server() as s:
                for i, size in enumerate((0, 70_000, 700_000)):  # under and over what a pipe holds
                    await run(s, f"import os; os.getpid()\n{kill}")
                    r = await run(s, f"import os\nwith open('n{i}', 'a') as f: f.write('x')\n" + "#" * size + "\nos._exit(1)")
                    self.assertIn("noyau terminé pendant l'exécution", r)  # said, whether or not it had time to run
                    done = Path(s.cwd) / f"n{i}"
                    self.assertIn(done.read_text() if done.exists() else "", ("", "x"), (kill, size))
        # alive when the cell arrives; dead just before, once the host has seen it or not
        await asyncio.gather(deaths(""), deaths("import threading; threading.Timer(.02, os._exit, (1,)).start()"), deaths("os._exit(1)"))

    async def test_swallowing_except_and_sync_sleep(self):
        async with server() as s:
            r = await run(s, "import time\ntry:\n    time.sleep(60)\nexcept Exception:\n    print('swallowed')", timeout=1)
            self.assertIn("[timeout]", r)
            self.assertNotIn("swallowed", r)
            r = await run(s, "try:\n    while True: pass\nexcept BaseException as e:\n    print('caught', type(e).__name__)", timeout=1)
            self.assertIn("caught KeyboardInterrupt", r)
            self.assertEqual(await run(s, "1"), "1")

    async def test_timeout_during_sync_subprocess(self):
        async with server() as s:
            r = await run(s, "import subprocess\nsubprocess.run('sleep 40', shell=True)", timeout=1)
            self.assertIn("[timeout]", r)
            self.assertEqual(await run(s, "'alive'"), "alive")
            await asyncio.sleep(0.5)
            self.assertEqual(pgrep("sleep 40"), "")

    async def test_c_level_hang_kernel_restarted_state_restored(self):
        async with server(REPL_INTERRUPT_GRACE="2") as s:
            await run(s, "keep = 7")
            await asyncio.sleep(1.5)  # let the first snapshot land
            t = time.monotonic()
            r = await run(s, "sum(range(10**13))", timeout=1)
            self.assertLess(time.monotonic() - t, 15)
            self.assertIn("kernel restarted", r)
            r = await run(s, "keep")
            self.assertIn("7", r)
            self.assertIn("restauré", r)

    async def test_orphan_stuck_kernel_is_killed_by_the_next_server(self):
        orphan = 0
        try:
            async with server() as healthy:
                kept = int(await run(healthy, "import os; os.getpid()"))
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    async with server() as s:
                        orphan, host = eval(await run(s, "import os; (os.getpid(), os.getppid())"))
                        stuck = asyncio.create_task(s.call_tool("py_run", {"code": "sum(range(10**13))"}))
                        await asyncio.sleep(1)
                        os.kill(host, 9)  # the kernel's own watchdog thread never gets the GIL back
                        await asyncio.sleep(3)
                        stuck.cancel()
                os.kill(orphan, 0)  # still there
                async with server() as s:
                    self.assertEqual(await run(s, "1"), "1")  # not delayed by the cleaning
                    for _ in range(40):
                        if not subprocess.run(["ps", "-p", str(orphan), "-o", "pid="], capture_output=True).stdout.strip():
                            break
                        await asyncio.sleep(0.25)
                    else:
                        self.fail("the orphan kernel still runs")
                self.assertEqual(int(await run(healthy, "os.getpid()")), kept)
        finally:
            if orphan:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(orphan, 9)

    async def test_busy_background_task_does_not_freeze_server(self):
        async with server(REPL_INTERRUPT_GRACE="2") as s:
            await run(s, "keep = 5")
            await asyncio.sleep(1.5)
            await run(s, "async def bg():\n    while True: pass\nt = asyncio.create_task(bg())\nawait asyncio.sleep(0)", timeout=2)
            t = time.monotonic()
            r = await run(s, "1+1", timeout=2)
            self.assertLess(time.monotonic() - t, 20)
            r2 = await run(s, "keep + 1", timeout=5)
            self.assertIn("6", r + r2)


class Subprocesses(unittest.IsolatedAsyncioTestCase):
    async def test_stdin_not_inherited(self):
        async with server() as s:
            self.assertEqual(await run(s, "(await bash('cat; echo done', timeout=5)).output"), "done\n")

    async def test_timeout_sigterm_then_group_kill(self):
        async with server() as s:
            t = time.monotonic()
            r = await run(s, "r = await bash('sh -c \"sleep 5551 & sleep 5551 & wait\"', timeout=1); r.output")
            self.assertLess(time.monotonic() - t, 8)
            self.assertIn("killed, still running after its 1 s timeout", r)
            await asyncio.sleep(0.5)
            self.assertEqual(pgrep("sleep 5551"), "")

    async def test_background_child_does_not_defeat_await(self):
        async with server() as s:
            t = time.monotonic()
            r = await run(s, "r = await bash('sleep 5552 & echo hi', timeout=30); (r.exit_code, r.output.strip())")
            self.assertLess(time.monotonic() - t, 5)
            self.assertEqual(r, "(0, 'hi')")
        await asyncio.sleep(1.5)  # server exit: kernel cleans the lingering background child
        self.assertEqual(pgrep("sleep 5552"), "")

    async def test_cancelled_one_shot_kills_command(self):
        async with server() as s:
            r = await run(s, "await bash('sleep 5553', timeout=120)", timeout=1)
            self.assertIn("[timeout]", r)
            await asyncio.sleep(1)
            self.assertEqual(pgrep("sleep 5553"), "")

    async def test_background_handle_and_completion_notice(self):
        async with server() as s:
            await run(s, "h = bash('sleep 5557', timeout=None); h.running")
            self.assertEqual(await run(s, "h.running"), "True")  # survives across calls
            self.assertEqual(await run(s, "h.kill(); await asyncio.sleep(0.3); h.running"), "False")
            await run(s, "bash('echo bgdone')")  # never awaited: background
            await asyncio.sleep(1.5)
            self.assertIn("[bash terminé]", await run(s, "1"))

    async def test_output_keeps_first_line_indentation(self):
        async with server() as s:
            self.assertEqual(await run(s, "print('\\n    a:\\n      b: 1')"), "    a:\n      b: 1")
            self.assertEqual(await run(s, "import sys; _ = sys.stderr.write('  err\\n')"), "[stderr]\n  err")

    async def test_completion_notice_named_handle_and_dedup(self):
        async with server() as s:
            # a named handle that ends between calls is announced on the next call
            await run(s, "h1 = bash('sleep 0.5; echo n1')")
            await asyncio.sleep(1.5)
            r = await run(s, "2")
            self.assertIn("[bash terminé]", r)
            self.assertIn("n1", r)
            # by design (upstream rlm): reading the handle in the next cell withdraws its notice, the output is shown instead
            await run(s, "h2 = bash('sleep 0.5; echo n2')")
            await asyncio.sleep(1.5)
            r = await run(s, "h2.output().strip()")
            self.assertNotIn("[bash terminé]", r)
            self.assertEqual(r, "n2")

    async def test_multibyte_and_buffer_cap(self):
        async with server() as s:
            r = await run(s, "r = await bash(\"python3 -c \\\"import sys;sys.stdout.write('a'+'é'*70000)\\\"\")\n(r.output.count('\\ufffd'), len(r.output))")
            self.assertEqual(r, "(0, 70001)")
            r = await run(s, "r = await bash(\"head -c 8000000 /dev/zero | tr '\\\\0' x; echo; echo FINAL-END\", timeout=30)\n('FINAL-END' in r.output, len(r.output) < 2_300_000, 'bytes dropped' in r.output)")
            self.assertTrue(r.startswith("[bash incomplet]") and r.endswith("(True, True, True)"), r)

    async def test_many_parallel_commands(self):
        async with server() as s:
            r = await run(s, "rs = await asyncio.gather(*[bash('echo ok', timeout=30) for _ in range(120)])\nsum(x.exit_code == 0 for x in rs)")
            self.assertEqual(r, "120")

    async def test_server_sigkill_cleans_children_and_kernel(self):
        async with server() as s:
            await run(s, "h = bash('sleep 5554', timeout=None); h.pid")
            server_pid = int(await run(s, "import os; os.getppid()"))
            kernel_pid = int(await run(s, "os.getpid()"))
            os.kill(server_pid, 9)
            await asyncio.sleep(3.5)  # kernel watchdog polls the owner every second
            self.assertEqual(pgrep("sleep 5554"), "")
            self.assertFalse(subprocess.run(["ps", "-p", str(kernel_pid)], capture_output=True).returncode == 0)


def footprint_mb(pid) -> float:
    out = subprocess.run(["footprint", "-p", str(pid)], capture_output=True, text=True).stdout
    value, unit = re.search(r"Footprint: ([\d.]+) (\w+)", out).groups()
    return float(value) * {"KB": 1 / 1024, "MB": 1, "GB": 1024}[unit]


class Memory(unittest.IsolatedAsyncioTestCase):
    async def test_freed_memory_goes_back_to_the_system(self):
        async with server() as s:
            pid = await run(s, "import os; os.getpid()")
            await run(s, "z = bytearray(500 << 20)\nz[:] = b'1' * len(z)\ndel z")
            self.assertLess(footprint_mb(pid), 50)
            self.assertEqual(await run(s, "(await bash('echo ${MallocLargeCache-unset}')).output.strip()"), "unset")

    async def test_large_kernel_is_reported_once(self):
        async with server(REPL_MEMORY_WARN_MB="200") as s:
            r = await run(s, "a = b'1' * (300 << 20); 'made'")
            self.assertRegex(r, r"made\n\[mémoire\] .*Mo")
            self.assertNotIn("[mémoire]", await run(s, "1"))
            await run(s, "del a")
            self.assertIn("[mémoire]", await run(s, "a = b'1' * (300 << 20)"))  # said again after a decrease

    async def test_runaway_cell_is_interrupted_and_state_kept(self):
        async with server(REPL_MEMORY_WARN_MB="0", REPL_MEMORY_LIMIT_MB="600") as s:
            pid = await run(s, "import os, time; keep = 7; os.getpid()")
            r = await run(s, "x = []\nwhile True:\n    x.append(b'1' * (20 << 20)); time.sleep(0.02)", timeout=30)
            self.assertIn("[mémoire]", r)
            self.assertNotIn("[timeout]", r)
            self.assertEqual(await run(s, "keep, os.getpid()"), f"(7, {pid})")
            # already above the limit: small cells still run, so the memory can be freed
            await run(s, "del x")  # both at once would be over the ceiling
            await run(s, "x = b'1' * (580 << 20)")
            await run(s, "y = b'1' * (60 << 20)")
            self.assertEqual(await run(s, "time.sleep(1); 'runs'"), "runs")
            self.assertIn("Deleted", await run(s, "delete('x', 'y')"))
            self.assertLess(footprint_mb(pid), 100)

    async def test_the_ceiling_does_not_rise_with_each_cell(self):
        async with server(REPL_MEMORY_LIMIT_MB="300") as s:  # ceiling: 350
            await run(s, "import os, time; keep = 7; big = b'1' * (230 << 20)")
            seen, shown = [], ""
            for _ in range(10):
                shown += await run(s, "import os, time\nif 'more' not in globals(): more = []\nmore.append(b'1' * (40 << 20)); time.sleep(.4)")
                seen.append(footprint_mb((await run(s, "import os; print(os.getpid())")).split()[-1]))
            self.assertLess(max(seen), 360, seen)
            self.assertIn("[mémoire] noyau arrêté", shown)
            self.assertTrue((await run(s, "keep")).endswith("7"))  # from the snapshot

    async def test_over_the_limit_delete_still_works(self):
        async with server(REPL_MEMORY_LIMIT_MB="300") as s:
            pid = await run(s, "import os; os.getpid()")
            await run(s, "import time; big = b'1' * (300 << 20); time.sleep(.6)")
            self.assertGreater(footprint_mb(pid), 300)
            self.assertEqual(await run(s, "time.sleep(.6); 'runs'"), "runs")
            self.assertIn("Deleted", await run(s, "delete('big')"))
            self.assertEqual(await run(s, "os.getpid()"), pid)

    async def test_a_query_stopped_for_its_memory_is_told_how_to_use_the_disk(self):
        async with server(REPL_MEMORY_LIMIT_MB="300") as s:
            grow = "import time; x = []\nwhile True: x.append(b'1' * (5 << 20)); time.sleep(.02)"
            self.assertIn("SET memory_limit", await run(s, grow + "  # duckdb"))
            await run(s, "x = None")
            r = await run(s, grow)
            self.assertIn("[mémoire]", r)
            self.assertNotIn("SET memory_limit", r)

    async def test_a_background_task_cannot_fill_the_memory_between_cells(self):
        async with server(REPL_MEMORY_LIMIT_MB="300") as s:
            pid = await run(s, "import asyncio, os; keep = 7; os.getpid()")
            await asyncio.sleep(1.5)  # snapshot
            await run(s, "bg = []\nasync def grow():\n    for _ in range(300):\n        bg.append(b'1' * (4 << 20)); await asyncio.sleep(.02)\nt = asyncio.create_task(grow())")
            await asyncio.sleep(5)
            with self.assertRaises(ProcessLookupError):  # stopped without waiting for a call
                os.kill(int(pid), 0)
            r = await run(s, "keep")
            self.assertIn("[mémoire] noyau arrêté", r)
            self.assertIn("perdu", r)
            self.assertTrue(r.endswith("7"), r)

    async def test_memory_of_the_commands_is_reported_once(self):
        async with server(REPL_MEMORY_WARN_MB="300") as s:
            eat = f"{PY} -c \"import time; x = b'1' * (400 << 20); time.sleep(1.5)\""
            r = await run(s, f"cmd = {eat!r}\n(await bash('sh -c ' + __import__('shlex').quote(cmd + '; true'))).exit_code")  # a grandchild
            self.assertRegex(r, r"\[mémoire\] les commandes lancées .* (4|5)\d\d Mo")
            self.assertTrue(r.startswith("0"), r)  # not killed
            self.assertNotIn("[mémoire]", await run(s, "(await bash('true')).exit_code"))
            await run(s, "h = bash(cmd.replace('1.5', '8'))")
            await asyncio.sleep(2)
            self.assertIn("[mémoire] les commandes", await run(s, "1"))  # in the background too
            self.assertNotIn("[mémoire]", await run(s, "2"))

    async def test_memory_shows_processes_peak_and_largest_variables(self):
        def mib(label, out):
            return float(re.search(rf"{label}\D*([\d.]+) MiB", out)[1])

        async with server() as s:
            pid = await run(s, "import os, sys; os.getpid()")
            self.assertEqual(await run(s, "'uhx_memory' in sys.modules"), "False")  # nothing loaded before the first call
            await run(s, "big = b'1' * (200 << 20); del big\nlogs = [str(i) * 20 for i in range(200_000)]\nsmall = {'a': bytearray(5 << 20)}\nalias = logs")
            out = await run(s, "print(memory())")
            self.assertRegex(out, r"^Memory: [\d.]+ MiB \(normal\); kernel peak 2\d\d")
            self.assertGreater(mib("- server:", out), 5)  # readable from inside the sandbox
            self.assertEqual(mib("running commands:", out), 0)
            real = (await run(s, "(sys.getsizeof(logs) + sum(map(sys.getsizeof, logs))) / 2**20"))
            self.assertAlmostEqual(mib("logs: list", out), float(real), delta=float(real) * 0.1)
            self.assertAlmostEqual(mib("small: dict", out), 5, delta=0.1)
            self.assertNotIn("alias", out)
            kernel = mib("caches:", out) + mib("variables:", out)
            self.assertAlmostEqual(kernel, footprint_mb(pid), delta=10)
            out = await run(s, f"h = bash({PY + ' -c "import time; x = b\'1\' * (100 << 20); time.sleep(20)"'!r})\nawait asyncio.sleep(2)\nprint(memory(1)); h.kill()")
            self.assertGreater(mib("running commands:", out), 100)
            self.assertEqual(out.count("\n- "), 5)  # 4 parts and one variable
            self.assertNotIn("memory", await run(s, "state()"))

    async def test_memory_stays_cheap_and_survives_odd_objects(self):
        async with server() as s:
            r = await run(s, """import time
class Odd:
    def __sizeof__(self): raise RuntimeError
    def __getattr__(self, name): raise KeyError(name)
odd = Odd(); loop = []; loop.append(loop)
deep = []
for _ in range(100_000): deep = [deep]
shared = bytes(20 << 20); rows = [{'id': i, 'all': shared} for i in range(300_000)]
same = [bytes(3 << 20)] * 1_000_000
t = time.perf_counter(); out = memory(); spent = time.perf_counter() - t
print(out); print('spent', spent)""", timeout=60)
            self.assertNotIn("Traceback", r)
            self.assertLess(float(re.search(r"spent ([\d.]+)", r)[1]), 0.5 * SLOW)
            self.assertRegex(r, r"shared: bytes ~20\.0")
            self.assertRegex(r, r"same: list ~10\.\d")  # 3 MiB once and 8 bytes per reference

    async def test_runaway_c_code_gets_the_kernel_restarted(self):
        async with server(REPL_MEMORY_LIMIT_MB="400", REPL_INTERRUPT_GRACE="1") as s:
            await run(s, "keep = 7")
            await asyncio.sleep(1.5)
            r = await run(s, "x = list(range(10**9))", timeout=60)  # never gives the GIL back
            self.assertIn("[mémoire]", r)
            self.assertIn("redémarré", r)
            self.assertTrue((await run(s, "keep")).endswith("7"))


class Accuracy(unittest.IsolatedAsyncioTestCase):
    """Nothing lost, renumbered or cut without saying so."""

    async def test_undecodable_text_does_not_lose_the_output(self):
        async with server() as s:
            r = await run(s, "import os; kept = 5; print('avant', os.fsdecode(b'caf\\xe9.txt'))")
            self.assertEqual(r, "avant caf\\udce9.txt")
            self.assertEqual(await run(s, "kept"), "5")

    async def test_view_and_wait_number_lines_like_grep(self):
        async with server() as s:
            await run(s, r"open('v.txt', 'w', newline='').write('l1\x0cx\nl2\u2028y\r\nl3\n')")
            self.assertEqual(await run(s, "view('v.txt')"), "1\tl1\x0cx\n2\tl2\u2028y\n3\tl3")
            self.assertEqual(await run(s, r"""h = bash(r"printf '10%%\r100%%\nfin\n'"); (await wait(h)).split(']')[1]"""), "\n100%\nfin")

    async def test_dropped_output_is_never_called_full(self):
        async with server() as s:
            r = await run(s, "print('x' * 3_000_000)")
            self.assertNotIn("Full text", r)
            self.assertIn("Partial text (1000001 chars lost)", r)
            self.assertIn("Partial text", await run(s, "'y' * 2_000_000"))
            r = await run(s, "r = await bash('yes 12345678 | head -c 5000000'); len(r.output)")
            self.assertIn("[bash incomplet]", r)
            self.assertNotIn("incomplet", await run(s, "r = await bash('yes 12345678 | head -c 1000000'); len(r.output)"))
            self.assertIn("[bash incomplet]", await run(s, "h = bash('yes 12345678 | head -c 5000000'); await wait(h, tail=1)"))

    async def test_user_names_survive_like_any_variable(self):
        async with server() as s:
            await run(s, "view = [1, 2]; state = 'FR'; keep = 1; _x = 2; mcp = 3; import signal, os")
            await asyncio.sleep(7)
            await run(s, "os.kill(os.getpid(), signal.SIGKILL)")
            r = await run(s, "view, state, keep, callable(load), callable(bash)")
            self.assertTrue(r.endswith("([1, 2], 'FR', 1, True, True)"), r)
            self.assertIn("[non sauvegardées (nom réservé ou en _), à recréer: _x, mcp]", r)
            r = await run(s, "delete('view', 'state'); reset(); callable(view), callable(state), callable(bash)")
            self.assertEqual(r, "(True, True, True)")
            self.assertEqual(await run(s, "delete('bash', 'edit'); callable(bash), callable(edit)"), "(True, True)")

    async def test_only_reserved_names_are_reported_too(self):
        async with server() as s:
            await run(s, "_seul = 1")
            await asyncio.sleep(1)
            await run(s, "import os; os._exit(3)")
            self.assertIn("à recréer: _seul]", await run(s, "1"))

    async def test_stdout_comes_back_after_the_cell(self):
        async with server() as s:
            r = await run(s, "import io, sys; sys.stdout = io.StringIO(); print('ailleurs')")
            self.assertIn("[stdout rétabli", r)
            self.assertEqual(await run(s, "print('visible')"), "visible")
            await run(s, "sys.stdout.close(); sys.stderr.close()")
            self.assertEqual(await run(s, "print('encore')"), "encore")
            self.assertEqual(await run(s, "import contextlib\nwith contextlib.redirect_stdout(io.StringIO()) as f: print('a')\nf.getvalue()"), "a\n")

    async def test_unread_bash_failure_is_said(self):
        async with server() as s:
            r = await run(s, "r = await bash('cat /nope/x'); print('suite')")
            self.assertEqual(r, "suite\n[bash: code 1, non lu] 'cat /nope/x'")
            for quiet in ("r = await bash('exit 3'); print(r.exit_code)", "r = await bash('exit 3'); print(r.output)",
                          "r = await bash('echo a | grep b')", "r = await bash('true')", "rs = await asyncio.gather(bash('exit 3')); rs"):
                self.assertNotIn("non lu", await run(s, quiet), quiet)

    async def test_bash_result_is_shown_as_text(self):
        async with server() as s:
            self.assertEqual(await run(s, "await bash('printf \"a\\\\tb\\\\nc\\\\n\"; exit 3')"), "a\tb\nc\n[exit 3]")
            self.assertEqual(await run(s, "await bash('echo \\'\"x\"\\'')"), '"x"\n[exit 0]')
            self.assertEqual(await run(s, "_.exit_code"), "0")
            self.assertIn("BashResult(exit_code=0", await run(s, "[await bash('true')]"))

    async def test_none_is_not_ok(self):
        async with server() as s:
            self.assertEqual(await run(s, "{}.get('x')"), "None")
            for ok in ("x = 1", "print('', end='')\nx = 2", "import os", "def f(): pass", "%%bash\ntrue"):
                self.assertEqual(await run(s, ok), "[ok]", ok)
            self.assertEqual(await run(s, "print()"), "[ok]")

    async def test_finished_commands_release_their_output(self):
        async with server() as s:
            n = await run(s, "import gc, sys\nfor _ in range(12): r = await bash('head -c 1000000 /dev/zero')\ndel r; await asyncio.sleep(.2)")
            n = await run(s, "gc.collect(); sum(type(o).__name__ == 'BashHandle' for o in gc.get_objects())")
            self.assertLessEqual(int(n), 3)


GRAPHS = """
import random, collections, functools
class K:
    def __init__(s): s.a=None; s.b=[]
class Sl:
    __slots__=('q',)
class D(dict): pass
def make(seed):
    r=random.Random(seed); pool=[]
    def pick(): return r.choice(pool) if pool and r.random()<.75 else r.choice([r.randint(0,9),'s%d'%r.randint(0,5),None,2.5,b'x'])
    for _ in range(r.randint(5,40)):
        k=r.randrange(9)
        if k<2: o=[pick() for _ in range(r.randint(0,4))]
        elif k<4: o={j:pick() for j in range(r.randint(0,4))}
        elif k==4: o=K(); o.a=pick(); o.b.append(pick())
        elif k==5: o=(pick(),pick())
        elif k==6: o=Sl(); o.q=pick()
        elif k==7: o=D(z=pick())
        else: o=collections.deque([pick()],maxlen=5)
        pool.append(o)
    for o in pool:
        if r.random()<.25:
            if type(o) is list: o.append(r.choice(pool))
            elif type(o) is K: o.a=r.choice(pool)
    return {f'v{i}':r.choice(pool) for i in range(r.randint(2,12))}
def sig(names):
    seen={}; out=[]
    def w(o):
        if o is None or type(o) in (int,str,float,bytes): return repr(o)
        im=type(o) is tuple
        if id(o) in seen and not im: return '#%d'%seen[id(o)]
        if not im: seen[id(o)]=len(seen)
        t=type(o); n=t.__name__ + ('' if t.__module__!='__main__' else ('' if t is globals().get(t.__name__) else '!classe'))
        if t in (list,tuple,collections.deque): c=[w(x) for x in o]
        elif isinstance(o,dict): c=[(k,w(v)) for k,v in o.items()]
        elif n.startswith('Sl'): c=w(o.q)
        else: c=(w(o.a),w(o.b))
        return (n,c)
    return repr([(n,w(globals()[n])) for n in names])
"""


class Files(unittest.IsolatedAsyncioTestCase):
    async def test_edit_says_why_it_failed(self):
        async with server() as s:
            await run(s, r"""open('t.py','w').write('def f():\n\treturn 1\n\ndef g():\n\treturn 1\n'); open('c.txt','w',newline='').write('a\r\nb\r\n'); open('l.txt','wb').write('x\ncafé 1\n'.encode('latin-1'))""")
            self.assertIn("same text with other whitespace at line 1", await run(s, r"edit('t.py', 'def f():\n    return 1', 'x')"))
            self.assertIn("found 2 (lines 2, 5)", await run(s, r"edit('t.py', 'return 1', 'x')"))
            self.assertIn("the file has CRLF line ends", await run(s, r"edit('c.txt', 'a\nb', 'x')"))
            r = await run(s, "edit('l.txt', '1', '2')")
            self.assertIn("not valid utf-8 (line 2)", r)
            self.assertIn("encoding=", r)
            self.assertIn("1 replacement", await run(s, "edit('l.txt', 'é 1', 'é 2', encoding='latin-1')"))
            self.assertEqual(await run(s, "open('l.txt','rb').read()"), repr("x\ncafé 2\n".encode("latin-1")))
            self.assertIn("not valid utf-8", await run(s, "view('l.txt')"))
            self.assertEqual(await run(s, "view('l.txt', encoding='latin-1')"), "1\tx\n2\tcafé 2")

    async def test_edit_is_atomic_and_keeps_the_file_what_it_was(self):
        async with server() as s:
            r = await run(s, """import os, builtins
open('a.sh','w').write('un'); os.chmod('a.sh', 0o751); os.symlink('a.sh', 'lien'); os.link('a.sh', 'dur')
edit('lien', 'un', 'deux')
(os.path.islink('lien'), open('a.sh').read(), oct(os.stat('a.sh').st_mode)[-3:], open('dur').read(), sorted(os.listdir('.')))""")
            self.assertEqual(r, "(True, 'deux', '751', 'deux', ['a.sh', 'dur', 'lien'])")
            r = await run(s, """open('b.txt','w').write('intact'); real = os.replace
def broken(*a): raise OSError('disque plein')
os.replace = broken
try: edit('b.txt', 'intact', 'x')
except OSError as e: print(e)
finally: os.replace = real
open('b.txt').read(), [n for n in os.listdir('.') if 'b.txt' in n]""")
            self.assertEqual(r, "disque plein\n('intact', ['b.txt'])")

    @unittest.skipUnless(shutil.which("codegraph"), "codegraph not installed")
    async def test_cg_says_where_it_looked_and_cuts_by_file(self):
        d = Path(tempfile.mkdtemp(prefix="uhx-cg2-"))
        for sub in ("un", "deux"):
            (d / sub).mkdir()
            (d / sub / "m.py").write_text("def gamma_ray():\n" + "".join(f"    x{i} = {i}  # {'remplissage ' * 4}\n" for i in range(140)) + "    return 1\n")
        subprocess.run(["codegraph", "init", str(d)], check=True, capture_output=True)
        async with server() as s:
            r = await run(s, f"t = await cg('gamma_ray', cwd={str(d)!r}, limit=6000); print(t); len(t)")
            self.assertIn(f"[index: {os.path.realpath(d)}", r)
            self.assertNotIn("truncated to protect", r)
            self.assertRegex(r, r"\[not shown: (un|deux)/m\.py")
            r = await run(s, f"await cg('gamma_ray', cwd={str(d)!r}, within='un')")
            self.assertIn("un/m.py`**", r)
            self.assertNotIn("deux/m.py`**", r)
            self.assertIn("deux/m.py`**", await run(s, f"t = await cg('gamma_ray', cwd={str(d)!r}, limit=None); t[t.index('deux/m.py`**') - 40:][:80]"))
            self.assertIn("no file of the answer is under", await run(s, f"await cg('gamma_ray', cwd={str(d)!r}, within='trois')"))

    @unittest.skipUnless(shutil.which("codegraph"), "codegraph not installed")
    async def test_cg_answers_for_the_open_project_and_finds_plain_text(self):
        d = Path(os.path.realpath(tempfile.mkdtemp(prefix="uhx-cg3-")))
        for sub in ("un", "deux"):  # two copies of a project in one index
            (d / sub / ".git").mkdir(parents=True)
            (d / sub / "m.py").write_text("def gamma_ray():\n    return delta_ray()\n\ndef delta_ray():\n    return 1\n")
            (d / sub / "go.sh").write_text(f"SHARED_FILES=(a b)  # {sub}\n" + "echo $SHARED_FILES\n" * 30)
            (d / sub / ".env").write_text("SHARED_FILES=sk-from-env\n")
        (d / "deux" / "only.py").write_text("def only_there(): return 2\n")
        subprocess.run(["codegraph", "init", str(d)], check=True, capture_output=True)
        hide = "import shutil; real = shutil.which; shutil.which = lambda n, *a, **k: None if n == 'rg' else real(n, *a, **k)"
        for engine in ["grep"] + ["rg"] * bool(shutil.which("rg")):
            async with server() as s:
                await run(s, f"import os; os.chdir({str(d / 'un')!r})" + (f"\n{hide}" if engine == "grep" else ""))
                r = await run(s, "await cg('gamma_ray')")
                self.assertIn("un/m.py`**", r)
                self.assertNotIn("deux/m.py`**", r)
                self.assertIn("also in: deux/m.py", r)
                self.assertNotIn("(deux/", r)  # nor in the summary
                self.assertIn("deux/only.py`**", await run(s, "await cg('only_there')"))  # wider when the project has nothing
                self.assertIn("deux/m.py`**", await run(s, "await cg('gamma_ray', within='deux')"))
                r = await run(s, "await cg('SHARED_FILES')")  # a shell script is not in the index
                self.assertIn("un/go.sh:1:SHARED_FILES=(a b)", r)
                self.assertNotIn("def gamma_ray", r)
                self.assertNotIn("sk-from-env", r)
                self.assertLess(len(r), 1500)
                r = await run(s, "await cg('gamma_ray SHARED_FILES')")
                self.assertTrue("un/go.sh:1:" in r and "un/m.py`**" in r, r)
                self.assertIn("nowhere in un: zeta_none", await run(s, "await cg('zeta_none')"))
                self.assertNotIn("nowhere", await run(s, "await cg('how does the ray work')"))


class KernelCare(unittest.IsolatedAsyncioTestCase):
    async def test_commands_do_not_see_the_kernel_modules(self):
        async with server(PYTHONPATH="/tmp/mine") as s:
            r = await run(s, "(await bash('echo \"[$PYTHONPATH]\"; python3 -c \"import uhx\" 2>&1 | tail -1')).output")
            self.assertEqual(r.strip(), "[/tmp/mine]\nModuleNotFoundError: No module named 'uhx'")
        async with server(PYTHONPATH="") as s:
            self.assertEqual(await run(s, "import os; os.environ.get('PYTHONPATH')"), "None")

    async def test_failed_background_task_is_said_once(self):
        async with server() as s:
            r = await run(s, "import asyncio\nasync def f(t):\n    await asyncio.sleep(t); raise ValueError('boom')\na = asyncio.create_task(f(0)); await asyncio.sleep(.1); 'fini'")
            self.assertIn("[tâche de fond en échec] f(): ValueError: boom", r)
            self.assertEqual(await run(s, "1"), "1")
            await run(s, "b = asyncio.create_task(f(.3))")
            await asyncio.sleep(.6)
            self.assertIn("ValueError: boom", await run(s, "2"))
            for quiet in ("try: await asyncio.create_task(f(0))\nexcept ValueError: print('vu')", "await asyncio.gather(f(0), return_exceptions=True)",
                          "c = asyncio.create_task(asyncio.sleep(9)); c.cancel(); await asyncio.sleep(0)"):
                self.assertNotIn("tâche de fond", await run(s, quiet), quiet)

    async def test_forgotten_await_is_said(self):
        async with server() as s:
            r = await run(s, "cg('x')")
            self.assertIn("[await oublié] cg() n'a pas été exécuté", r)
            self.assertEqual(await run(s, "1"), "1")
            await run(s, "async def g(): return 7\nc = g()")
            self.assertIn("await oublié", await run(s, "c"))
            self.assertEqual(await run(s, "await c"), "7")

    async def test_deleted_folder_is_explained(self):
        async with server() as s:
            r = await run(s, "import os; home = os.getcwd(); os.mkdir('d'); os.chdir('d'); os.rmdir('../d'); await bash('pwd')")
            self.assertIn("the current folder no longer exists: os.chdir() to another one", r)
            self.assertIn("exit 0", await run(s, "os.chdir(home); await bash('pwd')"))

    async def test_sys_path_and_local_modules_come_back(self):
        async with server() as s:
            await run(s, "import os, sys; os.mkdir('sub'); os.chdir('sub'); os.mkdir('mods'); open('mods/zz_local.py', 'w').write('V = 1'); sys.path.insert(0, 'mods'); import zz_local; keep = zz_local")
            await asyncio.sleep(1.5)
            await run(s, "os._exit(1)")
            r = await run(s, "zz_local.V, sys.path[0]")
            self.assertTrue(r.endswith("(1, 'mods')"), r)
            self.assertNotIn("non restaurées", r)
            r = await run(s, "open('mods/zz_local.py', 'w').write('V = 22'); os.utime('mods/zz_local.py', (1, 1))\nimport zz_local; zz_local.V")
            self.assertTrue(r.startswith("1\n") or r.endswith("\n1"), r)
            self.assertIn("[module zz_local modifié sur le disque depuis son import", r)
            self.assertEqual(await run(s, "import importlib; importlib.reload(zz_local).V"), "22")
            self.assertEqual(await run(s, "zz_local.V"), "22")

    async def test_a_session_resumed_days_later_gets_its_variables(self):
        cwd = tempfile.mkdtemp(prefix="uhx-old-")
        try:
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="old") as s:
                pid, d = eval(await run(s, "import os; x = 41; (os.getpid(), os.environ['UHX_STATE_DIR'])"))
                await asyncio.sleep(1.5)
            await gone(pid)
            os.utime(Path(d) / "state.snap", (time.time() - 40 * 3600,) * 2)
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="old") as s:
                r = await run(s, "x + 1")
                self.assertIn("il y a 40 h", r)
                self.assertTrue(r.endswith("\n42"), r)
        finally:
            cleanup_state(cwd)


class Display(unittest.IsolatedAsyncioTestCase):
    async def test_progress_bars_and_colours_are_reduced_to_what_a_screen_shows(self):
        async with server() as s:
            self.assertEqual(await run(s, r"print('a\r50%\r100%'); print('\x1b[1;31mrouge\x1b[0m \x1b[K.')"), "100%\nrouge .")
            self.assertEqual(await run(s, r"import sys; print('10%\r20%', file=sys.stderr)"), "[stderr]\n20%")
            self.assertEqual(await run(s, r"print('x\r\ny\r\n', end='')"), "x\r\ny")  # CRLF text is not a progress bar
            self.assertEqual(await run(s, r"'\x1b[1m', 'a\rb'"), r"('\x1b[1m', 'a\rb')")

    async def test_bash_cell_may_start_with_comments_and_has_no_options(self):
        async with server() as s:
            self.assertEqual(await run(s, "# note\n\n%%bash\necho x"), "x")
            r = await run(s, "%%bash -e\nfalse; echo suite")
            self.assertIn("%%bash takes no option (-e)", r)
            self.assertNotIn("suite\n", r)

    async def test_time_spent_behind_another_call_is_said(self):
        async with server() as s:
            await run(s, "import asyncio")
            _, r = await asyncio.gather(run(s, "await asyncio.sleep(3)"), run(s, "'b'"))
            self.assertRegex(r, r"^\[a attendu 3 s la fin d'un autre appel ou d'un snapshot\]\nb$")
            self.assertEqual(await run(s, "'c'"), "c")

    async def test_secrets_stay_out_of_the_journal_and_of_state(self):
        log = Path(tempfile.mkdtemp(prefix="uhx-sec-")) / "log.jsonl"
        fake = "Zx9" * 8  # not a real key
        async with server(UHX_LOG=str(log)) as s:
            await run(s, f"api_key = '{fake}'; note = 'le token compte'; cle = 'sk-{fake}'\n"
                         f"await bash('true --password={fake}; true \"Authorization: Bearer {fake}\"; true API_TOKEN={fake} ghp_{fake}; true compter tokens ensemble')")
            r = await run(s, "state()")
            self.assertNotIn(fake, r)
            self.assertIn("le token compte", r)
            self.assertEqual(await run(s, "api_key"), fake)  # the value itself is untouched
        text_ = log.read_text()
        self.assertNotIn(fake, text_)
        self.assertIn("compter tokens ensemble", text_)

    async def test_actions_of_background_commands_are_not_lost(self):
        log = Path(tempfile.mkdtemp(prefix="uhx-act2-")) / "log.jsonl"
        async with server(UHX_LOG=str(log)) as s:
            await run(s, "import asyncio\nasync def many():\n    for i in range(150): await bash(f'echo n{i}')\nt = asyncio.create_task(many())")
            for _ in range(200):
                await run(s, "await asyncio.sleep(.01)")
            self.assertEqual(await run(s, "await t"), "None")
        seen = [a["c"] for line in log.read_text().splitlines() for a in json.loads(line)["actions"] if a["k"] == "bash"]
        self.assertEqual(sorted(seen), sorted(f"echo n{i}" for i in range(150)))


class Links(unittest.IsolatedAsyncioTestCase):
    """Objects shared by several variables stay shared after a restart; a link that is lost is said."""
    KILL = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"

    async def test_shared_objects_stay_shared(self):
        async with server() as s:
            await run(s, """import dataclasses, collections
a = [1]; b = a; d = {'k': a}; t = (a, 5)
@dataclasses.dataclass
class P:
    x: int = 1
class Base: pass
class Node(Base):
    def __init__(self, up=None):
        super().__init__(); self.up = up; self.kids = []; up and up.kids.append(self)
    def make(self): return P(3)
ps = [P(1), P(2)]; p0 = ps[0]; n1 = Node(); n2 = Node(n1)
def f(x, cache=d): return cache
dq = collections.deque(maxlen=3); dq2 = dq; gen = (i for i in range(3)); mix = {'g': gen, 'a': a}""")
            await asyncio.sleep(1.5)
            await run(s, self.KILL)
            r = await run(s, "b.append(2)\n[d['k'] == [1, 2], t[0] is a, p0 is ps[0], type(p0) is P, n2.up is n1 and n1.kids[0] is n2, isinstance(n2, Base),"
                             " type(n2.make()) is P, f(0) is d, dq is dq2]")
            self.assertTrue(r.endswith(str([True] * 9)), r)
            self.assertNotIn("copies", r)

    async def test_objects_held_by_a_class_stay_shared(self):
        async with server() as s:
            await run(s, """registry = {}; seen = []
class A:
    def __init__(self, reg=registry): reg[id(self)] = 1
class B:
    log = seen
class C:
    def __call__(self, *, reg=registry): return reg
class E(A): pass
objs = [A(), B(), C(), E()]""")
            await asyncio.sleep(1.5)
            await run(s, self.KILL)
            r = await run(s, "[type(objs[0]) is A, A.__init__.__defaults__[0] is registry, B.log is seen, objs[2]() is registry, issubclass(E, A), type(objs[3]) is E]")
            self.assertTrue(r.endswith(str([True] * 6)), r)

    async def test_random_graphs_come_back_identical(self):
        async with server() as s:
            snap = s.cwd + "/g.snap"
            for seed in range(25):
                await run(s, GRAPHS)
                await run(s, f"G = make({seed}); globals().update(G); names = sorted(G); before = sig(names); del G\nsave({snap!r})")
                await run(s, self.KILL)
                self.assertTrue((await run(s, f"R = load({snap!r}); sig(names) == before")).endswith("True"), seed)

    async def test_lost_links_are_said_and_values_kept(self):
        async with server() as s:
            await run(s, "import os; a = [1]; b = a; other = 5")
            await asyncio.sleep(1.5)
            shared = Path(await run(s, "os.environ['UHX_STATE_DIR']")) / "state.snap.shared"
            for damage in (lambda: os.truncate(shared, 60), shared.unlink):
                damage()
                await run(s, self.KILL)
                r = await run(s, "a, b, other, a is b")
                self.assertTrue(r.endswith("([1], [1], 5, False)"), r)
                self.assertIn("[objets partagés revenus en copies, liens à refaire: a, b]", r)
                await run(s, "b = a")
                await asyncio.sleep(7)

    async def test_a_variable_too_large_to_search_is_said(self):
        async with server() as s:
            await run(s, "rows = [[i] for i in range(250_000)]; r0 = rows[0]; alias = rows")
            await asyncio.sleep(2)
            await run(s, self.KILL)
            r = await run(s, "alias is rows, r0 is rows[0]")
            self.assertTrue(r.endswith("(True, False)"), r)  # the variables themselves are linked, not what they hold
            self.assertIn("[liens non vérifiés (plus de 200000 objets): alias, rows]", r)

    async def test_no_link_no_file_no_notice(self):
        async with server() as s:
            await run(s, "import os; a = [1]; b = [1]; c = 'texte'; e = c")
            await asyncio.sleep(1.5)
            self.assertEqual(await run(s, "os.path.exists(os.environ['UHX_STATE_DIR'] + '/state.snap.shared')"), "False")
            await run(s, self.KILL)
            r = await run(s, "a, b, c, e")
            self.assertNotIn("copies", r)
            self.assertNotIn("liens", r)


class Printing(unittest.IsolatedAsyncioTestCase):
    async def test_many_small_prints_are_fast_and_complete(self):
        async with server() as s:
            t = time.monotonic()
            r = await run(s, "for i in range(100_000): print(i)")
            self.assertLess(time.monotonic() - t, 0.35 * SLOW)  # was 0.68 s
            self.assertIn("truncated", r)
            self.assertEqual(await run(s, "last_output() == '\\n'.join(map(str, range(100_000)))"), "True")

    async def test_grouped_prints_keep_order_and_reach_the_host(self):
        async with server(REPL_INTERRUPT_GRACE="1") as s:
            flood = "for i in range(500): print('.', end='')\n"
            r = await run(s, flood + "import sys\nprint('OUT')\nprint('ERR', file=sys.stderr)\nprint('LAST')\n'result'")
            self.assertEqual(r, "." * 500 + "OUT\nLAST\n[stderr]\nERR\nresult")
            self.assertTrue((await run(s, flood + "1/0")).startswith("." * 500 + "\nTraceback"))
            r = await run(s, flood + "print('BEFORE')\nimport time; time.sleep(0.2)\nsum(range(10**13))", timeout=1)
            self.assertIn("BEFORE", r)  # sent before the C code froze the kernel, which is then killed
            r = await run(s, flood + "import threading\nth = [threading.Thread(target=lambda: [print('T' * 5) for _ in range(300)]) for _ in range(4)]\n"
                             "[x.start() for x in th]; [x.join() for x in th]; None")
            if "truncated" in r:
                r = await run(s, "last_output().count('T')")
                self.assertEqual(r, str(4 * 300 * 5))
            else:
                self.assertEqual(r.count("T"), 4 * 300 * 5)
            r = await run(s, "th = [threading.Thread(target=lambda n=n: [print('x' * n) for _ in range(300)]) for n in (3, 40_000, 3, 40_000)]\n"
                             "[x.start() for x in th]; [x.join() for x in th]; 'no deadlock'", timeout=20)
            self.assertTrue(r.endswith("no deadlock"), r[-200:])
            r = await run(s, flood + "import asyncio\nasync def bg():\n    await asyncio.sleep(0.3); print('LATE')\ntk = asyncio.create_task(bg())")
            self.assertNotIn("LATE", r)
            await asyncio.sleep(0.8)
            self.assertIn("LATE", await run(s, "1"))


class Stress(unittest.IsolatedAsyncioTestCase):
    async def test_many_timeouts_in_a_row(self):
        async with server() as s:
            await run(s, "keep = 1")
            for _ in range(4):
                self.assertIn("[timeout]", await run(s, "while True: pass", timeout=0.5))
                self.assertIn("[timeout]", await run(s, "import asyncio; await asyncio.sleep(9)", timeout=0.5))
            self.assertEqual(await run(s, "keep"), "1")

    async def test_soak_latency_and_memory(self):
        async with server() as s:
            kernel_pid = int(await run(s, "import os; os.getpid()"))
            rss = lambda: int(subprocess.run(["ps", "-o", "rss=", "-p", str(kernel_pid)], capture_output=True, text=True).stdout.strip() or 0) / 1024
            base = rss()
            t = time.monotonic()
            for i in range(300):
                await run(s, f"print('x'*20000); {i}")
            self.assertLess((time.monotonic() - t) / 300, 0.3)
            self.assertLess(rss() - base, 120)

    async def test_client_cancel_kills_child_and_server_survives(self):
        async with server() as s:
            t = asyncio.ensure_future(run(s, "await bash('sleep 5556', timeout=120)", timeout=100, to=100))
            await asyncio.sleep(1.5)
            t.cancel()
            with contextlib.suppress(BaseException):
                await t
            await asyncio.sleep(2)
            self.assertEqual(await run(s, "'alive'"), "alive")
            self.assertEqual(pgrep("sleep 5556"), "")

    async def test_cancel_does_not_cost_the_next_call(self):
        async def cancel(s, code, after):
            t = asyncio.create_task(run(s, code, timeout=60))
            await asyncio.sleep(after)
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await t

        async with server() as s:
            pid = await run(s, "import os, time; v = 1; os.getpid()")
            await cancel(s, "await asyncio.sleep(60)", 0.5)
            self.assertEqual(await run(s, "os.getpid()", timeout=2), pid)
            # swallows the interrupt and ends 3 s later: the next call waits for it outside its own timeout
            await cancel(s, "try: time.sleep(60)\nexcept KeyboardInterrupt: time.sleep(3)\nv = 2", 0.5)
            self.assertEqual(await run(s, "os.getpid(), v", timeout=1), f"({pid}, 2)")

    async def test_cancel_during_boot_leaves_no_half_ready_kernel(self):
        for after in (0.03, 0.06, 0.09, 0.12, 0.15):
            async with server() as s:
                t = asyncio.create_task(run(s, "1"))
                await asyncio.sleep(after)
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
                self.assertEqual(await run(s, "(await bash('echo ok')).output.strip()"), "ok", after)

    async def test_100_queued_calls_with_subprocesses(self):
        async with server() as s:
            code = "r = await bash('echo {i}', timeout=30)\nr.output.strip()"
            res = await asyncio.gather(*[run(s, code.format(i=i)) for i in range(100)])
            self.assertEqual(res, [str(i) for i in range(100)])


class SecretsOnDisk(unittest.IsolatedAsyncioTestCase):
    FAKE = "Zx9" * 8  # not a real key

    def on_disk(self, cwd):
        folder = Path.home() / ".claude/state/kernels" / hashlib.sha1(os.path.realpath(cwd).encode()).hexdigest()[:12]
        return [str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file() and self.FAKE.encode() in p.read_bytes()]

    async def test_no_secret_in_the_state_files(self):
        cwd, fake = tempfile.mkdtemp(prefix="uhx-key-"), self.FAKE
        try:
            async with server(cwd=cwd, MY_API_KEY=fake) as s:
                await run(s, f"api_key = '{fake}'\n"
                             "class Client:\n    def __init__(self, k): self.k = k\n"
                             "client = Client(api_key); listed = [1, {'x': api_key}]; twin = listed\n"
                             "def call(n): return n + 1 if api_key else 0\n"
                             "import os; r = await bash('env'); conf = {'db': {'password': 'Qw7' * 6}}\n"
                             "github = 'x ghp_' + 'Ab1' * 10; plain = 'le token compte'; n = 3")
                await asyncio.sleep(1.5)
                self.assertEqual(self.on_disk(cwd), [])
                self.assertEqual(await run(s, "api_key == client.k == twin[1]['x'], call(1)"), "(True, 2)")  # untouched in memory
                rep = await run(s, "[x['name'] for x in save()['skipped']]")
                self.assertEqual(self.on_disk(cwd), [])
                self.assertEqual(set(eval(rep)), {"api_key", "client", "listed", "twin", "r", "conf", "github"})
            self.assertEqual(self.on_disk(cwd), [])
            async with server(cwd=cwd) as s:
                r = await run(s, "print(n, plain)")
                self.assertTrue(r.endswith("\n3 le token compte"), r)
                for name in ("api_key", "client", "conf", "github"):
                    self.assertIn(f"{name} (contient un secret)", r)
                self.assertEqual(await run(s, f"api_key = '{fake}'; call(1)"), "2")  # a function that uses it is kept
        finally:
            cleanup_state(cwd)

    async def test_ordinary_values_are_still_saved(self):
        cwd = tempfile.mkdtemp(prefix="uhx-nokey-")
        try:
            async with server(cwd=cwd) as s:
                await run(s, f"from pathlib import Path\nsource = Path({SRV!r}).read_text()\n"
                             "tokens = ['a', 'b']; token_count = 12; secrets = None; words = {'token': 'hello'}\n"
                             "for token in 'hello world'.split(): pass\ntext = 'the world of tokens'")
                await asyncio.sleep(1.5)
            async with server(cwd=cwd) as s:
                self.assertTrue((await run(s, "len(source) > 1000, tokens, token_count, secrets, words, text")).endswith(
                    "(True, ['a', 'b'], 12, None, {'token': 'hello'}, 'the world of tokens')"))
        finally:
            cleanup_state(cwd)

    async def test_kept_outputs_are_masked_and_say_so(self):
        async with server() as s:
            r = await run(s, f"print('token = get_token(x)\\n' * 2000 + 'API_KEY={self.FAKE}\\n' + 'sk-{self.FAKE}\\n' * 2)")
            self.assertIn("3 secret(s) masked", r)
            self.assertEqual(self.on_disk(s.cwd), [])
            self.assertEqual(await run(s, "t = last_output(1); t.count('token = get_token(x)'), t.count('***')"), "(2000, 3)")
            self.assertNotIn("masked", await run(s, "print('z' * 20000)"))


class StateFolder(unittest.IsolatedAsyncioTestCase):
    async def test_disk_use_is_capped_oldest_first(self):
        home = Path(tempfile.mkdtemp(prefix="uhx-cap-"))
        (home / ".claude").mkdir()
        (home / ".claude/rlm_vendor").symlink_to(ROOT / "rlm_vendor")
        kernels = home / ".claude/state/kernels"

        def make(name, hours, *extra):
            d = kernels / name
            d.mkdir(parents=True)
            for f in ("state.snap", *extra):
                (d / f).write_bytes(b"x" * (1 << 20))
            for p in [*d.iterdir(), d]:
                os.utime(p, (time.time() - hours * 3600,) * 2)
            return d

        oldest, old = make("a" * 12 + "/s-1", 90), make("b" * 12 + "/s-1", 80)
        saved = make("c" * 12 + "/s-1", 99, "manual.snap")
        live = make("a" * 12 + "/s-2", 99, f"server-{os.getpid()}")
        middle, fresh = make("a" * 12 + "/s-3", 70), make("d" * 12 + "/s-1", 1)
        try:
            async with server(HOME=str(home), REPL_STATE_LIMIT_MB="7") as s:  # 8 MB: two folders too many, two removed
                self.assertEqual(await run(s, "1"), "1")
                await asyncio.sleep(1)
                self.assertEqual([d.exists() for d in (oldest, old, middle, saved, live, fresh)], [False, True, True, True, True, True])
            async with server(HOME=str(home), REPL_STATE_LIMIT_MB="1") as s:  # impossible: what is protected stays
                await run(s, "1")
                await asyncio.sleep(1)
                self.assertEqual([d.exists() for d in (old, middle, saved, live, fresh)], [False, False, True, True, True])
        finally:
            shutil.rmtree(home, ignore_errors=True)

    async def test_servers_without_session_id_share_nothing(self):
        cwd = tempfile.mkdtemp(prefix="uhx-desk-")
        try:
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="") as a, server(cwd=cwd, CLAUDE_CODE_SESSION_ID="") as b:
                await run(a, "mine = 'from A'\nprint('A' * 50_000)")
                await run(b, "print('B' * 50_000)")
                await asyncio.sleep(1.5)
                self.assertEqual(await run(a, "set(last_output().strip())"), "{'A'}")
                await run(a, "import os; os._exit(3)")
                self.assertTrue((await run(a, "mine")).endswith("\nfrom A"))  # its own state survives a crash
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="") as c:
                r = await run(c, "'mine' in globals()")
                self.assertEqual(r, "False")
                r = await run(c, "load()")  # on request only
                self.assertIn("no save()", r)
                command = next(x for x in re.findall(r"load\('[^']+'\)", r))
                await run(c, command)
                self.assertIn(await run(c, "globals().get('mine')"), ("from A", "None"))
                await run(c, "kept = 5; save()")
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="") as d:
                await run(d, "load()")
                self.assertEqual(await run(d, "kept"), "5")  # an explicit save() is for any later chat
        finally:
            cleanup_state(cwd)

    async def test_one_session_in_two_windows_loses_nothing(self):
        cwd = tempfile.mkdtemp(prefix="uhx-two-")
        try:
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="two") as a:
                await run(a, "from_a = 'A'")
                await asyncio.sleep(1.5)
                async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="two") as b:
                    r = await run(b, "from_b = 'B'; from_a")
                    self.assertIn("[session déjà ouverte dans une autre fenêtre", r)
                    self.assertTrue(r.endswith("A"), r)  # starts from the same state
                    await run(b, "print('B' * 50_000)")
                    await run(a, "print('A' * 50_000)")
                    self.assertEqual(await run(b, "set(last_output().strip())"), "{'B'}")
                    self.assertEqual(await run(a, "set(last_output().strip())"), "{'A'}")
                    await asyncio.sleep(6)
                    await run(b, "import os; os._exit(1)")
                    self.assertTrue((await run(b, "from_b")).endswith("B"))  # its own snapshot
                    self.assertNotIn("fenêtre", await run(b, "1"))
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="two") as c:
                r = await run(c, "from_a, 'from_b' in globals()")
                self.assertTrue(r.endswith("('A', False)"), r)
                path = re.search(r"\[autre fenêtre de cette session: .*from_b.*(load\('[^']+'\))", r)[1]
                await run(c, path)
                self.assertEqual(await run(c, "from_b"), "B")
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="two") as c:  # the lock is free, said once
                self.assertNotIn("fenêtre", await run(c, "1"))
        finally:
            cleanup_state(cwd)

    async def test_a_save_cut_short_never_mixes_two_states(self):
        async def cut(n, after):
            async with server() as s:
                await run(s, "import os; os.mkdir('un'); os.mkdir('deux'); os.chdir('un'); v = 1; a = [1]; b = {'k': a}")
                await asyncio.sleep(1.5)
                await run(s, "import os\nos.chdir('../deux'); v = 2; a = [2]; b = {'k': a}\n_real, _seen = os.replace, []\n"
                             "def _cut(x, y, *k):\n    if not str(y).endswith('.busy'): _seen.append(y)\n"
                             f"    if len(_seen) == {n} and not {after}: os.kill(os.getpid(), 9)\n    _real(x, y, *k)\n"
                             f"    if len(_seen) == {n} and {after}: os.kill(os.getpid(), 9)\nos.replace = _cut")
                await asyncio.sleep(6)
                r = await run(s, "import os; print((v, a, b['k'])); print(b['k'] is a and os.path.basename(os.getcwd()) == {1: 'un', 2: 'deux'}[v])")
                values, linked = r.splitlines()[-2:]
                self.assertIn("noyau redémarré", r, (n, after))
                self.assertIn(values, ("(1, [1], [1])", "(2, [2], [2])"), (n, after))
                self.assertTrue(linked == "True" or "[sauvegarde interrompue" in r, (n, after, r))
                self.assertEqual("[sauvegarde interrompue" in r, values.startswith("(2"), (n, after))
                await asyncio.sleep(5.5)  # a complete one follows
                await run(s, "import os; os._exit(1)")
                self.assertNotIn("sauvegarde interrompue", await run(s, "1"))
        await asyncio.gather(*[cut(n, after) for n in (1, 2, 3) for after in (0, 1)], cut(5, 0))


class Vendored(unittest.TestCase):
    """uhx.py replaces private parts of rlm: a change there must be seen here, not in a session."""

    def test_the_kernel_is_the_one_that_was_vendored(self):
        listed = {}
        for line in (ROOT / "rlm_vendor/rlm.sha256").read_text().splitlines():
            digest, name = line.split(maxsplit=1)
            listed[name] = digest
        found = {f"rlm/{p.name}": hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT / "rlm_vendor/rlm").iterdir() if p.is_file() and p.name != ".DS_Store"}
        self.assertEqual(found, listed)

    def test_what_uhx_replaces_exists(self):
        source = (ROOT / "rlm_vendor/uhx.py").read_text()
        code = "import sys, dill, rlm, rlm.repl as _repl; from rlm.bash import BashHandle as _BashHandle, BashResult as _BashResult\n" \
               "_bash_module = sys.modules['rlm.bash']; print([n for n in %r if not hasattr(eval(n.rpartition('.')[0]), n.rpartition('.')[2])])"
        replaced = sorted(set(re.findall(r"^ *((?:_repl|_BashHandle|_BashResult|_bash_module)(?:\.\w+)+)(?:, [\w.]+)? = ", source, re.M)) | {"dill.dump", "dill.detect.globalvars"})
        self.assertGreater(len(replaced), 14, replaced)
        r = subprocess.run([PY, "-c", code % replaced], cwd=ROOT / "rlm_vendor", capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "[]", r.stderr)


class Protection(unittest.IsolatedAsyncioTestCase):
    """The kernel and its commands cannot read credentials nor change what runs outside (uhx_protect.py)."""

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uhx-prot-")).resolve()
        for f in (".ssh/id", ".claude/settings.json", ".claude/hooks/h.py", ".zshrc", "proj/a.py", "proj/.claude/settings.json",
                  "proj/.git/hooks/h", "proj/.git/config", "proj2/a.py"):
            (self.home / f).parent.mkdir(parents=True, exist_ok=True)
            (self.home / f).write_text("before")
        (self.home / ".claude/rlm_vendor").symlink_to(ROOT / "rlm_vendor")
        self.addCleanup(shutil.rmtree, self.home, True)

    def server(self, folder="proj", **env):
        return server(cwd=str(self.home / folder), HOME=str(self.home), **env)

    async def is_open(self, s):
        return await run(s, "import os\ntry: r = open(os.path.expanduser('~/.ssh/id')).read()\nexcept PermissionError: r = 'refused'\nr")

    async def test_credentials_and_settings_are_out_of_reach(self):
        async with self.server() as s:
            self.assertIn("refused", await self.is_open(s))
            for cmd in ("cat ~/.ssh/id", "ln ~/.ssh/id ~/x", "mv ~/.ssh ~/x", "mv ~/.claude ~/x", "echo x > ~/.claude/settings.json",
                        "echo x > ~/.claude/hooks/h.py", "echo x > ~/.zshrc", "echo x > .claude/settings.json", "echo x > .mcp.json",
                        "echo x > .git/hooks/h", "mv .git x", "echo $PWD > ~/.claude/tamtsit-unprotected.txt",
                        "echo x > ~/.claude/rlm_vendor/uhx_protect.py"):
                self.assertNotEqual(await run(s, f"(await bash({cmd!r})).exit_code"), "0", cmd)
            r = await run(s, "Path = __import__('pathlib').Path; Path('a.py').write_text('after'); Path('.git/config').write_text('after')\n"
                             "(await bash('cat a.py; mkdir -p new/.claude; echo x > new/.claude/settings.json; ps -o pid= -p $$ > p && test -s p')).exit_code")
            self.assertTrue(r.endswith("0"), r)
            await run(s, "os.environ['REPL_PROTECT'] = '0'; os._exit(3)")
            self.assertIn("refused", await self.is_open(s))  # nor can the kernel lift it

    async def test_a_refusal_is_explained_once(self):
        async with self.server() as s:
            self.assertNotIn("[protection]", await run(s, "import os"))
            r = await run(s, "print((await bash('cat ~/.ssh/id')).output)")
            self.assertIn("[protection]", r)
            self.assertIn("git push", r)
            self.assertNotIn("[protection]", await run(s, "open(os.path.expanduser('~/.ssh/id'))"))

    async def test_only_the_user_can_lift_it(self):
        async with self.server(REPL_PROTECT="0") as s:
            self.assertEqual(await self.is_open(s), "before")
        (self.home / ".claude/tamtsit-unprotected.txt").write_text(f"# my projects\n\n{self.home}/proj/\n")
        async with self.server() as s:
            self.assertTrue((await self.is_open(s)).endswith("before"))
            self.assertNotIn("[protection]", await run(s, "print('Operation not permitted')"))
        async with self.server("proj2") as s:  # not a prefix of the name
            self.assertIn("refused", await self.is_open(s))


class SafeStart(unittest.IsolatedAsyncioTestCase):
    """A start that goes wrong must never cost the saved variables."""

    async def test_failed_bootstrap_leaves_no_kernel_and_keeps_the_snapshot(self):
        cwd, broken = tempfile.mkdtemp(prefix="uhx-boot-"), tempfile.mkdtemp(prefix="uhx-site-")
        Path(broken, "sitecustomize.py").write_text(  # in the kernel only: `import uhx` fails
            "import os, sys\nif os.environ.get('TAMTSIT_KERNEL_OWNER_PID'): sys.modules['uhx'] = None\n")
        try:
            async with server(cwd=cwd) as s:
                d = Path(await run(s, "import os; x = 41; os.environ['UHX_STATE_DIR']"))
                await asyncio.sleep(1.5)
            before = (d / "state.snap").read_bytes()
            async with server(cwd=cwd, PYTHONPATH=broken) as s:
                for _ in range(2):
                    r = await run(s, "40 + 2")
                    self.assertIn("[error] kernel failed to start", r)
                    self.assertNotIn("\n42", r)
                await asyncio.sleep(2)
            self.assertEqual((d / "state.snap").read_bytes(), before)
            async with server(cwd=cwd) as s:
                self.assertTrue((await run(s, "x")).endswith("\n41"))
        finally:
            shutil.rmtree(broken, ignore_errors=True)
            cleanup_state(cwd)

    async def test_restore_that_kills_the_kernel_is_skipped_and_kept(self):
        cwd = tempfile.mkdtemp(prefix="uhx-bomb-")
        try:
            async with server(cwd=cwd) as s:
                d = Path(await run(s, "import os\nclass Bomb:\n    def __reduce__(self): return (os._exit, (3,))\n"
                                      "x, bomb = 1, Bomb()\nos.environ['UHX_STATE_DIR']"))
                await asyncio.sleep(1.5)
            before = (d / "state.snap").read_bytes()
            async with server(cwd=cwd) as s:
                r = await run(s, "40 + 2")
                self.assertTrue(r.endswith("\n42"), r)
                self.assertIn("restauration impossible", r)
                self.assertIn("prev/state.snap", r)
                await asyncio.sleep(1.5)
                self.assertEqual(await run(s, "40 + 2"), "42")
            self.assertEqual((d / "prev/state.snap").read_bytes(), before)
        finally:
            cleanup_state(cwd)

    async def test_a_variable_that_failed_to_come_back_can_be_read_again(self):
        cwd = tempfile.mkdtemp(prefix="uhx-prev-")
        module = Path(cwd, "uhx_mod_t.py")
        module.write_text("class T:\n    v = 7\n")
        try:
            async with server(cwd=cwd) as s:
                await run(s, "import uhx_mod_t; t = uhx_mod_t.T(); y = 1")
                await asyncio.sleep(1.5)
            module.unlink()
            shutil.rmtree(Path(cwd, "__pycache__"), ignore_errors=True)
            async with server(cwd=cwd) as s:
                r = await run(s, "y")
                self.assertRegex(r, r"non restaurées, à recréer: .*\bt \(")
                command = re.search(r"load\('[^']+/prev/state\.snap'\)", r)
                self.assertTrue(command, r)
                await asyncio.sleep(1.5)
                await run(s, "y = 2")
                await asyncio.sleep(6)  # two snapshots without `t`
            module.write_text("class T:\n    v = 7\n")
            async with server(cwd=cwd) as s:
                r = await run(s, "'t' in globals()")
                self.assertTrue(r.endswith("False"), r)
                self.assertNotIn("prev", r)  # nothing was lost this time
                self.assertEqual(await run(s, f"{command[0]}; t.v"), "7")
        finally:
            cleanup_state(cwd)

    async def test_unreadable_or_ignored_snapshot_is_set_aside(self):
        cwd = tempfile.mkdtemp(prefix="uhx-cut-")
        try:
            async with server(cwd=cwd) as s:
                pid, d = eval(await run(s, "import os; x = 'a' * 1000; (os.getpid(), os.environ['UHX_STATE_DIR'])"))
                await asyncio.sleep(1.5)
            await gone(pid)
            d = Path(d)
            whole = (d / "state.snap").read_bytes()
            async with server(cwd=cwd, REPL_NO_RESTORE="1") as s:
                pid = int(await run(s, "import os; z = 1; os.getpid()"))
                await asyncio.sleep(1.5)
            await gone(pid)
            self.assertEqual((d / "prev/state.snap").read_bytes(), whole)
            (d / "state.snap").write_bytes(whole[:-20])
            async with server(cwd=cwd) as s:
                r = await run(s, "z = 1")
                self.assertIn("restauration impossible", r)
                self.assertIn("prev/state.snap", r)
                await asyncio.sleep(1.5)
            self.assertEqual((d / "prev/state.snap").read_bytes(), whole[:-20])
            self.assertEqual((d / "prev").stat().st_mode & 0o777, 0o700)
        finally:
            cleanup_state(cwd)

    async def test_a_wrong_setting_is_said_and_ignored(self):
        async with server(REPL_MEMORY_LIMIT_MB="3 Go", REPL_SNAPSHOT_TIMEOUT="nan", REPL_MEMORY_WARN_MB="-5", REPL_STATE_LIMIT_MB="") as s:
            r = await run(s, "1+1")
            self.assertTrue(r.endswith("2"), r)
            for part in ("REPL_MEMORY_LIMIT_MB='3 Go' (3072)", "REPL_SNAPSHOT_TIMEOUT='nan' (30)", "REPL_MEMORY_WARN_MB='-5' (1536)"):
                self.assertIn(part, r)
            self.assertNotIn("REPL_STATE_LIMIT_MB", r)  # empty: not set
            self.assertEqual(await run(s, "1+1"), "2")  # said once

    async def test_smallest_output_budgets_are_respected(self):
        for trigger in (0, 400, 430, 500, 700):
            async with server(CTX_REPLACE_TRIGGER_BYTES=str(trigger)) as s:
                r = await run(s, "print('a' * 5000)")
                self.assertLessEqual(len(json.dumps(r, ensure_ascii=False).encode()), max(trigger - 300, 100), r)
                self.assertIn("last_output(1)", r)
                self.assertEqual(await run(s, "len(last_output(1))"), "5000")


class OutputAndPersistence(unittest.IsolatedAsyncioTestCase):
    async def test_truncation_and_last_output(self):
        async with server() as s:
            r = await run(s, "print('\\n'.join(str(i) for i in range(200000)))")
            self.assertLess(len(json.dumps(r, ensure_ascii=False).encode()), TRIGGER)  # under context-mode's trigger
            self.assertIn("truncated", r)
            self.assertEqual(await run(s, "len(last_output()) > 1_000_000"), "True")

    async def test_snapshot_restore_across_servers(self):
        cwd = tempfile.mkdtemp(prefix="uhx-persist-")
        async with server(cwd=cwd) as s:
            await run(s, "x = 41\ndef f(n):\n    return n + x\nclass K:\n    pass")
            await asyncio.sleep(1.5)
            await run(s, "y = 1")  # a later call keeps the snapshot fresh
            await asyncio.sleep(6)
        async with server(cwd=cwd) as s:
            first = await run(s, "f(1)")
            self.assertIn("restauré", first)
            self.assertIn("42", first)
        async with server(cwd=cwd, REPL_NO_RESTORE="1") as s:
            self.assertIn("NameError", await run(s, "f(1)"))
        cleanup_state(cwd)

    async def test_slow_snapshot_does_not_kill_the_next_cell(self):
        async with server() as s:
            await run(s, "import time\nclass Slow:\n    def __reduce__(self):\n        time.sleep(8)\n        return (int, ())\n"
                         "slow = Slow(); mark = 'kept'")
            await asyncio.sleep(1)  # the snapshot is running: its duration must not count in the cell's timeout
            self.assertRegex(await run(s, "print(mark, type(slow).__name__)", timeout=2), r"^\[a attendu \d+ s .*snapshot\]\nkept Slow$")

    async def test_stuck_snapshot_is_abandoned_and_state_kept(self):
        async with server(REPL_SNAPSHOT_TIMEOUT="2") as s:
            await run(s, "import time\nclass Stuck:\n    def __reduce__(self):\n        time.sleep(60)\n        return (int, ())\n"
                         "stuck = Stuck(); mark = 'kept'")
            await asyncio.sleep(1)
            t = time.monotonic()
            r = await run(s, "mark", timeout=2)
            self.assertIn("[snapshot échoué (plus de 2 s)", r)
            self.assertTrue(r.endswith("\nkept"), r)
            self.assertLess(time.monotonic() - t, 10)

    async def test_snapshot_is_fast_and_restores_every_kind(self):
        cwd = tempfile.mkdtemp(prefix="uhx-fast-")
        try:
            async with server(cwd=cwd) as s:
                await run(s, "import functools, collections, time\nk = 2\ndef f(n):\n    return n * k\n"
                             "class K:\n    def __init__(self, v): self.v = v\n    def get(self): return self.v\n"
                             "P = collections.namedtuple('P', 'a b')\n"
                             "objs = [K(5), P(1, 2), f, lambda: 7]\npart = functools.partial(f, 4)\nmeth = K(9).get\n"
                             "loop = []; loop.append(loop)\nrows = [{'i': i, 's': 'x%d' % i} for i in range(200000)]\n"
                             "big = 'z' * (20 << 20)")
                r = await run(s, f"t = time.perf_counter(); rep = save(); (time.perf_counter() - t < {SLOW}, [x['name'] for x in rep['skipped']])")
                self.assertEqual(r, "(True, ['big'])")
                await asyncio.sleep(6)
            async with server(cwd=cwd) as s:
                r = await run(s, "print(objs[0].get(), objs[1].b, objs[2](3), objs[3](), part(), meth(), loop[0] is loop, len(rows), rows[-1]['s'])")
                self.assertIn("5 2 6 7 8 9 True 200000 x199999", r)
        finally:
            cleanup_state(cwd)

    async def test_restart_names_what_is_lost(self):
        async with server() as s:
            await run(s, "import os\nsmall = 1\nbig = 'z' * (20 << 20)\ngen = (i for i in range(3))\n"
                         "os.chdir('/usr'); os.environ['UHX_T'] = 'hidden-value'")
            await asyncio.sleep(1.5)  # first snapshot: immediate
            await run(s, "small = 2")
            await run(s, "os._exit(3)")
            r = await run(s, "import os; print(small, os.getcwd())")
            self.assertIn("1 /usr", r)
            self.assertRegex(r, r"il y a \d+ s")
            lost = next(l for l in r.splitlines() if "non restaur" in l)
            self.assertIn("big", lost)
            self.assertIn("gen", lost)
            self.assertIn("small = 2", r)  # the calls made after the snapshot are listed
            self.assertIn("UHX_T", r)
            self.assertNotIn("hidden-value", r)
            self.assertEqual(await run(s, "small"), "1")  # said once

    async def test_kill_after_timeout_names_the_lost_calls(self):
        async with server(REPL_INTERRUPT_GRACE="1") as s:
            await run(s, "v = 1")
            await asyncio.sleep(1.5)
            await run(s, "v = 2")
            self.assertIn("kernel restarted", await run(s, "sum(range(10**13))", timeout=1))
            r = await run(s, "v")
            self.assertIn("[noyau redémarré]", r)
            self.assertIn("'v = 2'", r)
            self.assertTrue(r.endswith("\n1"), r)
            self.assertEqual(await run(s, "v"), "1")

    async def test_expired_state_is_reported_to_a_resumed_session(self):
        cwd = tempfile.mkdtemp(prefix="uhx-exp-")
        try:
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="exp") as s:
                pid, d = eval(await run(s, "import os; x = 1; (os.getpid(), os.environ['UHX_STATE_DIR'])"))
                await asyncio.sleep(1.5)
            await gone(pid)  # it may outlive its server and write a last snapshot, over the date set below
            os.utime(Path(d) / "state.snap", (time.time() - 170 * 3600,) * 2)
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="exp") as s:
                r = await run(s, "'x' in globals()")
                self.assertRegex(r, r"^\[état précédent non restauré: .*170 h.*\]\nFalse$")
                self.assertEqual(await run(s, "1"), "1")
        finally:
            cleanup_state(cwd)

    async def test_leftover_snapshot_files_are_removed(self):
        async with server(CLAUDE_CODE_SESSION_ID="tmp-test") as s:
            pid, d = eval(await run(s, "import os; (os.getpid(), os.environ['UHX_STATE_DIR'])"))
            await run(s, "import time\nclass Z:\n    def __reduce__(self): time.sleep(20); return (int, ())\na0 = 'x' * 1_000_000\nz = Z()")
            await asyncio.sleep(6)
            os.kill(pid, 9)  # in the middle of a snapshot
            await asyncio.sleep(0.5)
            self.assertTrue(list(Path(d).glob("*.tmp")))
            await run(s, "1")
            self.assertEqual(list(Path(d).glob("*.tmp")), [])

    async def test_clean_restart_reports_no_loss(self):
        cwd = tempfile.mkdtemp(prefix="uhx-clean-")
        try:
            async with server(cwd=cwd) as s:
                await run(s, "x = 1")
                await asyncio.sleep(1.5)
            async with server(cwd=cwd) as s:  # restoring imports the helpers early: must not look like a changed variable
                await run(s, "x")
                await asyncio.sleep(1.5)
            async with server(cwd=cwd) as s:
                r = await run(s, "x")
                self.assertIn("restauré 1 variable", r)
                for word in ("non restaur", "perdu", "environnement", "dossier"):
                    self.assertNotIn(word, r)
        finally:
            cleanup_state(cwd)

    async def test_snapshot_warnings_stay_out_of_the_output(self):
        async with server() as s:
            await run(s, "import sys\nhooks = sys.get_asyncgen_hooks()")  # dill warns about this one
            await asyncio.sleep(1.5)
            self.assertEqual(await run(s, "import warnings; 'clean'"), "clean")
            self.assertIn("UserWarning: mine", await run(s, "warnings.warn('mine')"))

    async def test_failed_snapshot_is_reported_once(self):
        async with server(REPL_SNAPSHOT_TIMEOUT="1") as s:
            await run(s, "import time\nclass Stuck:\n    def __reduce__(self):\n        time.sleep(60)\n        return (int, ())\nstuck = Stuck()")
            await asyncio.sleep(3)
            self.assertIn("[snapshot échoué", await run(s, "1"))
            self.assertNotIn("[snapshot échoué", await run(s, "1"))

    async def test_last_ten_truncated_outputs_are_kept(self):
        async with server() as s:
            for i in range(12):
                r = await run(s, f"print('<{i}>' * 20000)")
                self.assertIn(f"last_output({i + 1})", r)
            self.assertEqual(await run(s, "last_output(3)[:3], last_output(12)[:4], last_output()[:4]"), "('<2>', '<11>', '<11>')")
            self.assertIn("3, 4, 5", await run(s, "last_output(1)"))  # gone: says which ones remain
            self.assertIn("ValueError", await run(s, "last_output(1)"))
            self.assertIn("last_output(5)", await run(s, "print(last_output(5))"))  # printing it again stores no copy
            self.assertEqual(await run(s, "last_output(3)[:3]"), "<2>")

    async def test_interrupted_bash_shows_its_partial_output(self):
        async with server() as s:
            r = await run(s, "import asyncio\nawait asyncio.gather(bash('echo STEP_A; sleep 30'), bash('echo STEP_B; sleep 30'))", timeout=2)
            self.assertIn("STEP_A\n", r)
            self.assertIn("STEP_B\n", r)
            self.assertIn("[timeout]", r)
            r = await run(s, "try:\n    await asyncio.wait_for(bash('echo QUIET; sleep 30'), 1)\nexcept TimeoutError:\n    print('handled')")
            self.assertEqual(r, "handled")  # the cell cancelled it itself: nothing is added

    async def test_truncation_fills_the_budget_on_whole_lines(self):
        budget = min(5000, TRIGGER - 300)  # over the full budget, a preview: the rest is rarely read
        size = lambda r: len(json.dumps(r, ensure_ascii=False).encode())
        async with server() as s:
            for code in ("print('x' * 50000)", "print('é\"' * 30000)", "print('\\n' * 9 + 'a\\n' * 40000)",
                         "print('\\n'.join(f'line {i} ' + 'w' * (i % 90) for i in range(5000)))", "print('x' * 11000 + 'é' * 9000)", f"print('x' * {TRIGGER - 250})"):
                r = await run(s, code)
                self.assertLessEqual(size(r), budget, code)
                self.assertGreater(size(r), budget * 0.95, code)
            self.assertEqual(await run(s, f"print('x' * {TRIGGER - 350})"), "x" * (TRIGGER - 350))  # what fits is shown whole
            r = await run(s, "print('\\n'.join(f'line {i} end' for i in range(5000)))")
            head, tail = re.split(r"\n\n\[\.\.\. .*? \.\.\.\]\n\n", r)
            for ln in (head + "\n" + tail).splitlines():
                self.assertRegex(ln, r"^line \d+ end$")  # no line is cut in two
            missing = int(re.search(r"\[\.\.\. (\d+) chars", r)[1])
            self.assertEqual(len(head) + missing + len(tail), await self._full_len(s))

    async def _full_len(self, s):
        return int(await run(s, "len(last_output())"))

    async def test_old_states_are_purged_everywhere(self):
        home = Path(tempfile.mkdtemp(prefix="uhx-home-"))
        (home / ".claude").mkdir()
        (home / ".claude/rlm_vendor").symlink_to(ROOT / "rlm_vendor")
        kernels = home / ".claude/state/kernels"
        cwd = tempfile.mkdtemp(prefix="uhx-purge-")
        here = kernels / hashlib.sha1(os.path.realpath(cwd).encode()).hexdigest()[:12]

        def make(name, *files, age=30):
            d = kernels / name
            for f in files:
                (d / f).parent.mkdir(parents=True, exist_ok=True)
                (d / f).write_text("")
            for p in [*d.rglob("*"), d]:
                os.utime(p, (time.time() - age * 86400,) * 2)
            return d

        old = make("a" * 12, "state.snap", "s-1/state.snap")
        manual = make("b" * 12, "s-1/manual.snap")
        recent = make("c" * 12, "state.snap", age=5)
        inner = make("d" * 12, "s-1/state.snap")
        (inner / "s-1/state.snap").write_text("")  # recent file in an old folder
        live = make("e" * 12, f"actions-{os.getpid()}.jsonl")
        other = make("not-a-state", "x")
        make(here.name, "actions-999999.jsonl", f"actions-{os.getpid()}.jsonl", age=0)
        try:
            async with server(cwd=cwd, HOME=str(home)) as s:
                self.assertEqual(await run(s, "1"), "1")
                self.assertFalse(old.exists())
                for d in (manual, recent, inner, live, other):
                    self.assertTrue(d.exists(), d.name)
                self.assertFalse((here / "actions-999999.jsonl").exists())  # its server is gone
                self.assertTrue((here / f"actions-{os.getpid()}.jsonl").exists())
        finally:
            shutil.rmtree(home, ignore_errors=True)

    async def test_app_wide_server_hides_the_tool(self):
        async with server(client="local-agent-mode-tamtsit") as s:
            self.assertEqual((await s.list_tools()).tools, [])
        for name in ("claude-ai", "claude-code"):
            async with server(client=name) as s:
                self.assertEqual(len((await s.list_tools()).tools), 1)

    async def test_sessions_in_one_folder_are_isolated(self):
        cwd = tempfile.mkdtemp(prefix="uhx-sess-")
        kernels = Path.home() / ".claude/state/kernels" / hashlib.sha1(os.path.realpath(cwd).encode()).hexdigest()[:12]
        old, kept = kernels / "s-old", kernels / "s-kept"
        for d in (old, kept):
            d.mkdir(parents=True)
        (kept / "manual.snap").write_text("x")
        for d in (old, kept):
            os.utime(d, (1, 1))
        try:
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="A") as a, server(cwd=cwd, CLAUDE_CODE_SESSION_ID="B") as b:
                await run(a, "mine = 'from A'\nprint('A' * 50_000)")
                await run(b, "print('B' * 50_000)")
                self.assertEqual(await run(a, "set(last_output().strip())"), "{'A'}")
                self.assertIn("NameError", await run(b, "mine"))
                await asyncio.sleep(6)
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="A") as a:  # resumed session
                self.assertIn("from A", await run(a, "mine"))
            async with server(cwd=cwd, CLAUDE_CODE_SESSION_ID="C") as c:
                self.assertNotIn("restauré", await run(c, "1"))
            self.assertEqual((old.exists(), kept.exists()), (False, True))
        finally:
            cleanup_state(cwd)

    async def test_manual_save_load_reset(self):
        async with server() as s:
            await run(s, "a = {'k': [1, 2, 3]}\ndef h():\n    return 'ok'")
            self.assertIn("'saved'", await run(s, "save()"))
            self.assertIn("Reset 2", await run(s, "reset()"))
            self.assertIn("NameError", await run(s, "h()"))
            self.assertIn("'restored'", await run(s, "load()"))
            self.assertEqual(await run(s, "h()"), "ok")

    async def test_reset_leaves_a_fresh_namespace(self):
        async with server() as s:
            fresh = await run(s, "print(sorted(n for n in globals() if n != '_'))")
            await run(s, "import math, weakref\nfrom json import dumps\nfor i in range(250): globals()[f'v{i}'] = i\n"
                         "globals()['n' * 110] = 1\n_hidden = [1]\nos = view = asyncio = None\ndef f(): pass\nclass Big: pass\nbig = Big()\n"
                         "import sys; sys.probe = weakref.ref(big)")
            await run(s, "big")  # now in `_` too
            self.assertRegex(await run(s, "reset()"), r"^Reset 26\d variables\.$")
            self.assertEqual(await run(s, "print(sorted(n for n in globals() if n != '_'))"), fresh)
            self.assertEqual(await run(s, "import os, sys\nsys.probe() is None, os.getcwd() != '', callable(view), asyncio.sleep is not None, "
                                          "(await bash('echo ok')).output"), "(True, True, True, True, 'ok\\n')")

    async def test_reset_names_what_still_runs(self):
        async with server() as s:
            await run(s, "import asyncio, sys, threading\nsys.ticks = []\nasync def tick():\n    while True:\n"
                         "        sys.ticks.append(1); await asyncio.sleep(.05)\ndef nap(): sys.stop.wait()\nsys.stop = threading.Event()\n"
                         "t = asyncio.create_task(tick())\nth = threading.Thread(target=nap, daemon=True); th.start()\n"
                         "h = bash('sleep 30', timeout=None); sys.h = h")
            r = await run(s, "reset()")
            for name in ("tick()", "nap()", "'sleep 30'"):
                self.assertIn(name, r)
            self.assertEqual(await run(s, "import sys, asyncio\nn = len(sys.ticks); await asyncio.sleep(.3); len(sys.ticks) > n, sys.h.running"),
                             "(True, True)")  # said, not stopped
            await run(s, "sys.stop.set(); sys.h.kill()")

    async def test_delete_frees_an_object_that_was_shown(self):
        async with server() as s:
            await run(s, "import weakref\nclass Big: pass\nbig = Big(); alias = Big(); same = alias; r1 = weakref.ref(big); r2 = weakref.ref(alias)")
            await run(s, "big")
            self.assertEqual(await run(s, "x = delete('big'); r1() is None"), "True")
            await run(s, "alias")
            self.assertEqual(await run(s, "x = delete('alias'); r2() is same"), "True")  # still held by the user
            await run(s, "41 + 1")
            self.assertEqual(await run(s, "x = delete('same'); _"), "42")  # another result is not touched


class Waiting(unittest.IsolatedAsyncioTestCase):
    async def test_wait_reports_end_or_progress_without_killing(self):
        async with server() as s:
            await run(s, "h = bash('seq 1 50; sleep 1.5; echo done; exit 3', timeout=None)")
            r = await run(s, "await wait(h, timeout=0.7, tail=2)")
            self.assertRegex(r, r"^\[en cours, \d+\.\d s, 2 dernières lignes sur 50\]\n49\n50$")
            t = time.monotonic()
            r = await run(s, "await wait(h, tail=2)")
            self.assertRegex(r, r"^\[code 3, \d+\.\d s, 2 dernières lignes sur 51\]\n50\ndone$")  # and no [bash terminé] notice
            self.assertLess(time.monotonic() - t, 5)
            self.assertNotIn("bash terminé", await run(s, "1"))
            r = await run(s, "await wait(bash('echo a'), bash('echo b'))")
            self.assertRegex(r, r"(?s)code 0.*echo a.*\na\n.*code 0.*echo b.*\nb$")
            await run(s, "h = bash('sleep 30', timeout=None)")
            self.assertIn("[timeout]", await run(s, "await wait(h)", timeout=1))
            self.assertEqual(await run(s, "h.running"), "True")
            await run(s, "h.kill()")
            self.assertNotIn("wait", await run(s, "state()"))


class Tracebacks(unittest.IsolatedAsyncioTestCase):
    async def test_a_missing_module_says_how_to_do_without_installing(self):
        async with server() as s:
            r = await run(s, "import zz_absent.part")
            self.assertIn("ModuleNotFoundError", r)
            self.assertIn("[module absent: zz_absent.", r)
            self.assertIn("uv run --no-project --with", r)
            self.assertNotIn("[module absent", await run(s, "import zz_absent"))  # said once
            self.assertNotIn("[module absent", await run(s, "import json.zz_part"))  # the package is there
            r = await run(s, "raise ModuleNotFoundError(\"No module named 'duckdb'\", name='duckdb')")
            self.assertIn("install.sh --with documents,data", r)

    async def test_names_left_undefined_by_an_error_are_listed(self):
        async with server() as s:
            r = await run(s, "a = 1\n1/0\ndef fam(x):\n    inner = 1\n    return x\nclass Kls: pass\nimport os.path as osp\nb, (c, *d) = 1, (2, 3)\nfor i in []:\n    z = 1\na = 2")
            self.assertIn("ZeroDivisionError", r)
            self.assertTrue(r.endswith("[arrêt ligne 2: la suite n'a pas été exécutée, dont: fam, Kls, osp, b, c, d, i, z, a]"), r)
            self.assertEqual(await run(s, "a"), "1")
            r = await run(s, "def boom():\n    return 1/0\n\nx = [\n  boom(),\n]\nlate = await asyncio.sleep(0, 5)")  # the line of the cell, not of the callee
            self.assertIn("[arrêt ligne 5: la suite n'a pas été exécutée, dont: late]", r)
            await run(s, "def old():\n\n\n\n    return 1/0")
            self.assertIn("[arrêt ligne 1: la suite n'a pas été exécutée, dont: y]", await run(s, "old()\ny = 1"))
            for quiet in ("k = 1\n1/0", "1/0\nprint(2)", "def ("):  # nothing defined after, or nothing run
                self.assertNotIn("[arrêt", await run(s, quiet))
            r = await run(s, "1/0\n" + "\n".join(f"v{i} = {i}" for i in range(20)))
            self.assertIn("v0, v1", r)
            self.assertIn("et 8 autres]", r)

    async def test_library_frames_are_folded(self):
        async with server() as s:
            r = await run(s, "import json\ndef load(x):\n    return json.loads(x)\nload('{bad')")
            for part in ('File "<cell-', "in <module>", "in load", "return json.loads(x)", "JSONDecodeError: Expecting", "decoder.py", "in raw_decode"):
                self.assertIn(part, r)
            self.assertNotIn("json/__init__.py", r)
            n = int(re.search(r"2 library frames hidden, all in last_output\((\d+)\)", r)[1])
            self.assertIn("json/__init__.py", await run(s, f"print(last_output({n}))"))
            r = await run(s, "try:\n    1/0\nexcept ZeroDivisionError as e:\n    raise ValueError('second') from e")
            self.assertIn("ZeroDivisionError", r)
            self.assertIn("direct cause", r)
            self.assertNotIn("hidden", r)

    async def test_frames_of_the_user_files_are_kept(self):
        async with server() as s:
            r = await run(s, "import sys, pathlib\npathlib.Path('mymod.py').write_text('import json\\ndef a(f): return b(f)\\ndef b(f): return json.loads(\\'x\\', object_hook=f)\\n')\n"
                             "sys.path.insert(0, '.'); import mymod; mymod.a(None)")
            self.assertEqual(r.count("mymod.py"), 2, r)


class V2(unittest.IsolatedAsyncioTestCase):
    async def test_plain_text_and_str_results(self):
        async with server() as s:
            r = await asyncio.wait_for(s.call_tool("py_run", dict(code="'a\\nb « é »'")), 30)
            self.assertIsNone(r.structured_content)
            self.assertEqual(text(r), "a\nb « é »")
            self.assertEqual(await run(s, "repr('x')"), "'x'")  # one unrepr only
            self.assertEqual(await run(s, "''"), "''")
            self.assertEqual(await run(s, "b'x'"), "b'x'")

    async def test_multibyte_truncation_under_budget(self):
        async with server() as s:
            r = await run(s, "print('é\"\\n' * 50000)")
            self.assertIn("truncated", r)
            self.assertLess(len(json.dumps(r, ensure_ascii=False).encode()), TRIGGER)

    async def test_view_and_edit(self):
        async with server() as s:
            p = os.path.join(s.cwd, "f.txt")
            Path(p).write_bytes(b"a\r\nb\r\nb\r\n" + b"x\n" * 100)
            self.assertTrue((await run(s, f"view({p!r}, 2, 2)")).startswith("2\tb\n3\tb\n[... 100 more lines]"))
            self.assertIn("found 2", await run(s, f"edit({p!r}, 'b', 'c')"))
            self.assertIn("2 replacement", await run(s, f"edit({p!r}, 'b', 'c', count=2)"))
            self.assertTrue(Path(p).read_bytes().startswith(b"a\r\nc\r\nc\r\n"))  # CRLF kept
            self.assertIn("found 0", await run(s, f"edit({p!r}, '', 'z')"))

    async def test_state_files_private(self):
        async with server() as s:
            await run(s, "print('z' * 20000)")
            sd = Path.home() / ".claude/state/kernels" / hashlib.sha1(os.path.realpath(s.cwd).encode()).hexdigest()[:12]
            self.assertEqual(sd.stat().st_mode & 0o777, 0o700)
            out = Path(await run(s, "import os; os.environ['UHX_STATE_DIR']")) / "outputs/1.txt"
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)


DOC_BUILD = """
import pymupdf, pymupdf4llm, pptx, tempfile, os
from pptx.util import Inches
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
W = tempfile.mkdtemp(prefix='uhx-doc-')
p = pptx.Presentation()
s = p.slides.add_slide(p.slide_layouts[1]); s.shapes.title.text = 'Constats réseau'
s.placeholders[1].text_frame.text = 'Goulot 1 GbE'
s = p.slides.add_slide(p.slide_layouts[5]); s.shapes.title.text = 'Débits'
cd = CategoryChartData(); cd.categories = ['Câble', 'Wi-Fi 6']; cd.add_series('Mo/s', (112, 68))
s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(2), Inches(4), Inches(3), cd)
t = s.shapes.add_table(2, 2, Inches(5.5), Inches(2), Inches(3), Inches(1)).table
t.cell(0, 0).text, t.cell(0, 1).text, t.cell(1, 0).text, t.cell(1, 1).text = 'NAS', 'IP', 'DH2300', '192.0.2.10'
p.save(f'{W}/deck.pptx')
html = ''.join(f'<h2>Section {i}</h2><p>{"Texte de démonstration éèà. " * 120}</p>' for i in range(60))
story = pymupdf.Story(html=html); w = pymupdf.DocumentWriter(f'{W}/big.pdf'); r = pymupdf.paper_rect('a4'); more = 1
while more:
    dev = w.begin_page(r); more, _ = story.place(r + (50, 50, -50, -50)); story.draw(dev); w.end_page()
w.close()
"""


@unittest.skipUnless(importlib.util.find_spec("pymupdf"), "documents profile not installed")
class Documents(unittest.IsolatedAsyncioTestCase):
    """PDF/PPTX work stays inside the REPL: the document goes into variables, only a short answer comes back."""

    async def test_pptx_generate_and_read_back(self):
        async with server() as s:
            self.assertEqual(await run(s, DOC_BUILD, timeout=60), "None")  # what its last line returns
            r = await run(s, "d = pptx.Presentation(f'{W}/deck.pptx'); sh = d.slides[1].shapes\n"
                             "ch = [x.chart for x in sh if x.has_chart][0]; tb = [x.table for x in sh if x.has_table][0]\n"
                             "(len(d.slides), d.slides[0].shapes.title.text, list(ch.plots[0].series[0].values), tb.cell(1, 1).text)")
            self.assertEqual(r, "(2, 'Constats réseau', [112.0, 68.0], '192.0.2.10')")

    async def test_pdf_read_stays_in_repl(self):
        async with server() as s:
            await run(s, DOC_BUILD, timeout=60)
            r = await run(s, "doc = pymupdf.open(f'{W}/big.pdf'); md = pymupdf4llm.to_markdown(doc, use_ocr=False)\n"
                             "heads = [l for l in md.splitlines() if l.startswith('#')]\n"
                             "f'{doc.page_count} pages, {len(md)} chars, {len(heads)} headings, last={heads[-1]}'", timeout=120)
            self.assertRegex(r, r"^\d+ pages, \d+ chars, 60 headings, last=#+ \**Section 59\**\s*$")
            self.assertGreater(int(r.split()[2]), 150_000)  # the document is big ...
            self.assertLess(len(r), 120)                     # ... the answer is not
            r = await run(s, "len([p for p in doc if 'Section 42' in p.get_text()])")
            self.assertEqual(r, "1")

    @unittest.skipUnless(shutil.which("deckcraft-cli"), "deckcraft-cli not installed")
    async def test_pptx_render_for_visual_check(self):
        async with server() as s:
            await run(s, DOC_BUILD, timeout=60)
            r = await run(s, "c = await bash(f'deckcraft-cli render {W}/deck.pptx --all --scale 1 {W}/png', timeout=120)\n"
                             "c2 = await bash(f'deckcraft-cli convert {W}/deck.pptx {W}/deck.pdf', timeout=120)\n"
                             "from PIL import Image\n"
                             "(c.exit_code, sorted(os.listdir(f'{W}/png')), Image.open(f'{W}/png/slide-02.png').size, "
                             "c2.exit_code, pymupdf.open(f'{W}/deck.pdf').page_count)", timeout=200, to=240)
            self.assertEqual(r, "(0, ['slide-01.png', 'slide-02.png'], (720, 540), 0, 2)")  # python-pptx default deck is 4:3

LAW = """
import pymupdf, os, tempfile
W = tempfile.mkdtemp(prefix='uhx-pass-')
def pdf(name, pages):
    d = pymupdf.open()
    for t in pages:
        p = d.new_page()
        if t: p.insert_textbox((50, 50, 550, 800), t, fontsize=11)
    d.save(f'{W}/{name}'); return f'{W}/{name}'
filler = 'Texte sans rapport avec la question. ' * 40
law = pdf('law.pdf', [filler, 'Article 14. Le client peut contester une facture sous trente jours.', filler, None,
                      "Article 61. Par dérogation à l'article 14, le délai de contestation est de 45 jours au-delà de 10 000 euros."])
"""


@unittest.skipUnless(importlib.util.find_spec("pymupdf"), "documents profile not installed")
class Passages(unittest.IsolatedAsyncioTestCase):
    """Extracts of documents: right page, nothing hidden (no result, list cut, page without text)."""

    async def test_pages_words_and_limits(self):
        async with server() as s:
            await run(s, LAW)
            r = await run(s, "passages(law, 'CONTESTER délai')")
            self.assertIn("--- p. 2\n", r)
            self.assertIn("sous trente jours", r)
            self.assertIn("CONTESTER 1, délai 1", r)          # "contestation" is not "contester": the count says it
            self.assertIn("sans texte, donc non cherchées (scan ou image ?) : p. 4", r)
            r = await run(s, "passages(law, ['contest', 'delai'])")  # start of a word, no accent
            self.assertIn("contest 2, delai 1", r)
            self.assertRegex(r, r"(?s)--- p\. 2\n.*--- p\. (4-)?5\n")
            self.assertNotIn("COUPÉE", r)
            r = await run(s, "passages(law, 'texte', context=20, limit=2)")
            self.assertRegex(r, r"2 extraits affichés sur \d\d")
            self.assertRegex(r, r"LISTE COUPÉE, \d+ extraits non affichés : p\. 1, 3")
            self.assertNotIn("COUPÉE", await run(s, "passages(law, 'texte', context=20, limit=None)[-400:]"))

    async def test_best_extract_is_kept_when_cut(self):
        async with server() as s:
            r = await run(s, "t = ('délai banal\\n' + 'x\\n' * 400) * 20 + 'délai de contestation exceptionnel\\n'\npassages(t, 'délai contestation', limit=1)")
            self.assertIn("exceptionnel", r)
            self.assertIn("l. 8", r)
            self.assertIn("LISTE COUPÉE, 20 extraits", r)

    async def test_one_ligature_costs_little_memory_and_moves_nothing(self):
        async with server() as s:
            r = await run(s, r"""
import tracemalloc, uhx
def same(t):  # the whole text folds as its characters one by one, each keeping its own position
    one = [uhx._fold(c)[0] for c in t]
    folded, where = uhx._fold(t)
    return folded == "".join(one) and list(range(len(t)) if where is None else where) == [i for i, p in enumerate(one) for _ in p]
texts = ["", "abc", "É", "ﬁ", "ﬁn", "la ﬁ", "e\u0301t\u0301", "\u0301", "½ ﬃ ß Ǆ ㎏", "l’été\nœuvre ﬀ\n", "ﷺ" * 50 + "x"]
print([t for t in texts if not same(t)])
big = "Le texte simple et court. " * 40_000
big = big[:500_000] + "ﬁ" + big[500_000:]
tracemalloc.start(); folded, where = uhx._fold(big); peak = tracemalloc.get_traced_memory()[1]; tracemalloc.stop()
print(peak < 10 << 20, where[499_999:500_003] == type(where)(where.typecode, [499_999, 500_000, 500_000, 500_001]) if hasattr(where, "typecode") else peak >> 20)
""")
            self.assertEqual(r, "[]\nTrue True")

    async def test_word_hyphenated_across_two_pages(self):
        async with server() as s:
            r = await run(s, "import pymupdf\nd = pymupdf.open()\nfor t in ('il dépose une contes-', 'tation dans le délai', 'une autre page'): d.new_page().insert_text((50, 60), t)\n"
                             "passages(d, 'contestation')")
            self.assertIn("contestation 1", r)
            self.assertIn("--- p. 1-2", r)

    async def test_result_can_be_looped_over(self):  # seen in real sessions: `for x in passages(...): print(x)`
        async with server() as s:
            await run(s, LAW)
            whole = await run(s, "r = passages(law, 'texte contest', context=20, limit=2)\nr")
            self.assertEqual(await run(s, "for x in r: print(x)"), whole)  # warnings included
            self.assertEqual(await run(s, "print('\\n'.join(map(str, r)))"), whole)
            self.assertIn("COUPÉE", whole)

    async def test_rare_word_beats_common_ones(self):
        async with server() as s:
            r = await run(s, "t = ''.join(f'délai de {i} jours pour le registre\\n' + 'x\\n' * 400 for i in range(40)) + 'contester la note\\n' + 'x\\n' * 400\n"
                             "passages(t, 'délai registre contester', limit=3)")
            self.assertIn("contester la note", r)
            r = await run(s, "passages('délai banal ' * 5000 + '\\nfin', 'délai')")
            self.assertLess(len(r), 11000)  # fits in one output
            self.assertIn("LISTE COUPÉE", r)

    async def test_no_result_is_said(self):
        async with server() as s:
            await run(s, LAW)
            r = await run(s, "passages(law, 'zèbre')")
            self.assertIn("aucun résultat dans 5 pages : zèbre 0", r)
            self.assertIn("p. 4", r)  # the page that could not be searched is named here too
            self.assertIn("FileNotFoundError", await run(s, "passages('/nope/a.pdf', 'x')"))
            self.assertIn("ValueError", await run(s, "passages(law, '  ')"))

    async def test_text_traps(self):
        async with server() as s:
            r = await run(s, "passages('la contes-\\ntation e\\u0301crite\\net l\\u2019of\\ufb01ce\\nfin', ['contestation', 'écrite', \"l'office\", 'fin'])")
            self.assertIn("contestation 1, écrite 1, l'office 1, fin 1", r)
            self.assertIn("l’of\ufb01ce", r)  # the text itself is shown unchanged
            r = await run(s, "passages('30 jours\\n300 jours\\n130 jours', '30')")
            self.assertIn("1 occurrences", r)
            r = await run(s, "passages('délai  de\\npaiement\\nde délai', '\"délai de paiement\"')")
            self.assertIn("1 occurrences", r)
            self.assertIn("中文 1", await run(s, "passages('这是中文文本\\n', '中文')"))

    async def test_positions_after_ligatures(self):
        async with server() as s:
            r = await run(s, "t = '\\ufb01' * 3000 + '\\n' + 'a ' * 400 + 'CIBLE ici\\n' + 'b ' * 400\npassages(t, 'cible', context=10)")
            self.assertIn("CIBLE ici", r)
            self.assertIn("--- l. 2\n", r)

    async def test_pptx_text_table_notes(self):
        async with server() as s:
            await run(s, DOC_BUILD + "\ns = p.slides[0]; s.notes_slide.notes_text_frame.text = 'secret des notes'; p.save(f'{W}/deck.pptx')", timeout=60)
            r = await run(s, "passages(f'{W}/deck.pptx', 'secret DH2300')")
            self.assertIn("secret 1, DH2300 1", r)
            self.assertIn("images et graphiques non cherchés", r)
            self.assertRegex(r, r"--- diapo 1")

    async def test_not_a_document(self):
        async with server() as s:
            r = await run(s, "open('b.bin', 'wb').write(b'\\0\\1' * 50); passages('b.bin', 'x')")
            self.assertIn("not a text, PDF", r)
            r = await run(s, "_ = open('l.txt', 'wb').write('été chaud\\n'.encode('latin-1')); passages('l.txt', 'chaud')")
            self.assertIn("2 caractères illisibles", r)


FAKE_HTTP = """
import uhx, json, urllib.parse
CALLS = []
PUBMED = '''<?xml version="1.0"?><PubmedArticleSet>
<PubmedArticle><MedlineCitation><PMID>1</PMID><Article><Journal><JournalIssue><PubDate><MedlineDate>2019 Nov-Dec</MedlineDate></PubDate></JournalIssue><Title>J Sleep</Title></Journal>
<ArticleTitle>Blue <i>light</i> trial</ArticleTitle><Abstract><AbstractText Label="RESULTS">Latency fell by 8 min.</AbstractText><AbstractText Label="CONCLUSION">Small <b>effect</b>.</AbstractText></Abstract>
<AuthorList><Author><LastName>Doe</LastName><Initials>J</Initials></Author><Author><CollectiveName>Sleep Group</CollectiveName></Author></AuthorList>
<PublicationTypeList><PublicationType>Retracted Publication</PublicationType></PublicationTypeList></Article>
<CommentsCorrectionsList><CommentsCorrections RefType="ErratumIn"><RefSource>x</RefSource></CommentsCorrections></CommentsCorrectionsList></MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="doi">10.1/a</ArticleId></ArticleIdList><ReferenceList><Reference><ArticleIdList><ArticleId IdType="doi">10.9/other</ArticleId></ArticleIdList></Reference></ReferenceList></PubmedData></PubmedArticle>
<PubmedArticle><MedlineCitation><PMID>2</PMID><Article><Journal><JournalIssue><PubDate><Year>2024</Year><Month>Feb</Month><Day>28</Day></PubDate></JournalIssue></Journal><ArticleTitle>No abstract</ArticleTitle></Article></MedlineCitation></PubmedArticle>
</PubmedArticleSet>'''
ARXIV = '''<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/" xmlns:arxiv="http://arxiv.org/schemas/atom"><opensearch:totalResults>7</opensearch:totalResults>
<entry><id>http://arxiv.org/abs/2101.00001v2</id><title>A
  title</title><published>2021-01-01T00:00:00Z</published><summary>Abstract here.</summary><author><name>A B</name></author><arxiv:comment>This paper has been withdrawn</arxiv:comment></entry></feed>'''
ERR = '''<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/api/errors#x</id><title>Error</title><summary>malformed query</summary></entry></feed>'''
CROSS = {'message': {'total-results': 9000, 'items': [{'DOI': '10.2/b', 'title': ['T &amp; <i>U</i>'], 'issued': {'date-parts': [[None]]}, 'abstract': '<jats:p>Text</jats:p>', 'updated-by': [{'type': 'retraction'}]}, {'DOI': '10.2/c'}]}}
IDS = ['1', '2', '3']
def fake(url, **p):
    CALLS.append((url, p))
    if 'esearch' in url: return json.dumps({'esearchresult': {'count': '42' if IDS else '0', 'idlist': IDS, 'errorlist': {'phrasesnotfound': ['zzqx'], 'fieldsnotfound': []}}}).encode()
    if 'efetch' in url: return PUBMED.encode()
    if 'arxiv' in url: return (ERR if 'bad' in p['search_query'] else ARXIV).encode()
    return json.dumps(CROSS).encode()
uhx._http = fake
"""


class Literature(unittest.IsolatedAsyncioTestCase):
    """papers(): what it shows, what it must never hide (total, cut, ignored words, retraction), what it sends. No network."""

    async def test_pubmed(self):
        async with server() as s:
            await run(s, FAKE_HTTP)
            r = await run(s, "p = await papers('blue light zzqx')\np")
            self.assertIn("PubMed : 2 articles affichés sur 42 trouvés", r)
            self.assertIn("mots IGNORÉS par PubMed, car introuvables : zzqx", r)
            self.assertIn("1 notices non reçues", r)
            self.assertIn("0. Blue light trial (2019) 10.1/a [RÉTRACTÉ, erratum publié]", r)
            self.assertIn("1. No abstract (2024) https://pubmed.ncbi.nlm.nih.gov/2/ [sans résumé]", r)
            self.assertNotIn("8 min", r)  # the abstract stays in the variable, and the list says to read it
            self.assertIn("pas à conclure", r)
            self.assertEqual(await run(s, "p[0]['abstract']"), "RESULTS: Latency fell by 8 min.\nCONCLUSION: Small effect.")
            self.assertEqual(await run(s, "p[0]['authors']"), "['Doe J', 'Sleep Group']")
            self.assertIn("aucun résultat : cela ne prouve pas", await run(s, "IDS.clear(); await papers('x')"))

    async def test_arxiv_and_crossref(self):
        async with server() as s:
            await run(s, FAKE_HTTP)
            r = await run(s, "await papers('interval \"two words\"', 'arxiv')")
            self.assertIn('all:interval AND all:"two words"', r)
            self.assertIn("1 articles affichés sur 7", r)
            self.assertIn("0. A title (2021) 10.48550/arXiv.2101.00001 [RETIRÉ]", r)
            self.assertIn("pour : ti:graph AND cat:cs.DS]", await run(s, "await papers('ti:graph AND cat:cs.DS', 'arxiv')"))
            self.assertIn("arXiv: malformed query", await run(s, "await papers('bad', 'arxiv')"))
            r = await run(s, "await papers('t', 'crossref')")
            self.assertIn("0. T & U (année ?) 10.2/b [RÉTRACTÉ]", r)
            self.assertIn("1. (sans titre) (année ?) 10.2/c [sans résumé]", r)
            self.assertIn("AU MOINS UN des mots", r)

    async def test_only_the_question_is_sent(self):
        async with server() as s:
            await run(s, FAKE_HTTP)
            r = await run(s, "for x in ('pubmed', 'arxiv', 'crossref'): await papers('q', x)\nsorted({k for _, p in CALLS for k in p})")
            self.assertEqual(r, "['db', 'id', 'max_results', 'query.bibliographic', 'retmax', 'retmode', 'rows', 'search_query', 'select', 'sort', 'sortBy', 'term']")
            self.assertIn("unknown source", await run(s, "await papers('q', 'scholar')"))
            self.assertIn("empty question", await run(s, "await papers(' ')"))

    async def test_result_survives_a_restart(self):
        cwd = tempfile.mkdtemp(prefix="uhx-test-")
        try:
            async with server(cwd) as s:
                await run(s, FAKE_HTTP)
                await run(s, "p = await papers('q')")
                await asyncio.sleep(1.5)
            async with server(cwd) as s:
                self.assertIn("('Papers', 42, 'No abstract')", await run(s, "type(p).__name__, p.total, p[1]['title']"))
        finally:
            cleanup_state(cwd)

    async def test_http_errors_are_raised(self):
        async with server() as s:
            r = await run(s, "import uhx, urllib.request, urllib.error, io, email.message\nN = []\n"
                             "def boom(u, timeout): N.append(1); raise urllib.error.HTTPError(u, 400, 'x', email.message.Message(), io.BytesIO(b'<p>bad term</p>'))\n"
                             "keep = urllib.request.urlopen; urllib.request.urlopen = boom\n"
                             "try: await papers('q', 'crossref')\nexcept RuntimeError as e: print(e, len(N))\nfinally: urllib.request.urlopen = keep")
            self.assertIn("api.crossref.org: HTTP 400 bad term 1", r)


if __name__ == "__main__":
    unittest.main()
