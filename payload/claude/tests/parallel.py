"""Run the classes of test_tamtsit.py in a few processes at once: about 2 min 30 instead of 6. Each has its own temporary home.

Run:  cd ~/.claude/tests && ~/.claude/repl-venv/bin/python parallel.py [--jobs 3] [Class ...]
"""
import argparse
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
LONGEST = ["OutputAndPersistence", "StateFolder", "Memory", "Resilience", "Links", "SafeStart", "Subprocesses", "Stress"]  # first, to end together


def run(name: str) -> tuple[str, float, int, int, str]:
    start = time.time()
    r = subprocess.run([sys.executable, "-m", "unittest", f"test_tamtsit.{name}"], cwd=HERE, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    ran = re.search(r"^Ran (\d+) tests?", r.stdout, re.M)
    return name, time.time() - start, r.returncode, int(ran[1]) if ran else 0, r.stdout


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--jobs", type=int, default=3)  # more would upset the tests that measure time and memory
    p.add_argument("classes", nargs="*")
    a = p.parse_args()
    known = re.findall(r"^class (\w+)\(unittest\.", (HERE / "test_tamtsit.py").read_text(), re.M)
    if unknown := set(a.classes) - set(known):
        p.error(f"unknown: {', '.join(sorted(unknown))}; known: {', '.join(known)}")
    names = sorted(a.classes or known, key=lambda n: LONGEST.index(n) if n in LONGEST else len(LONGEST))
    start, total, failed = time.time(), 0, []
    with ThreadPoolExecutor(a.jobs) as pool:
        for name, seconds, code, ran, out in pool.map(run, names):
            total += ran
            print(f"{'ok  ' if code == 0 else 'FAIL'} {name} ({ran} tests, {seconds:.0f} s)", flush=True)
            if code or not ran:
                failed.append(name)
                print(out)
    print(f"Ran {total} tests in {time.time() - start:.0f} s: {'FAILED: ' + ', '.join(failed) if failed else 'OK'}")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
