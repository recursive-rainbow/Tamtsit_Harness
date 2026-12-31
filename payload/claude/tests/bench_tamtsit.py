"""Banc d'essai répétable de Tamtsit, par MCP stdio réel. Graine fixe ; écrit un JSON comparable d'une exécution à l'autre.

  ~/.claude/repl-venv/bin/python bench_tamtsit.py exact  [--n 25]      exactitude : chaque réponse comparée à un oracle indépendant
  ~/.claude/repl-venv/bin/python bench_tamtsit.py soak   [--ops 1500 --sessions 3]  endurance : pannes, annulations, état comparé à un modèle
  ~/.claude/repl-venv/bin/python bench_tamtsit.py limits              cas limites chiffrés
  ~/.claude/repl-venv/bin/python bench_tamtsit.py mesures [--racine DOSSIER]  temps, mémoire, processeur, disque (~40 s) ; DOSSIER : une copie, p. ex. payload/claude
  ~/.claude/repl-venv/bin/python bench_tamtsit.py eco                 coût en tokens des mêmes tâches, trois méthodes (fixtures de bench_ab.py)
Options : --seed 1  --out resultat.json
"""
import argparse, asyncio, contextlib, hashlib, json, os, random, re, shutil, statistics, subprocess, sys, tempfile, time
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HOME = Path.home()
PY, SRV = str(HOME / ".claude/repl-venv/bin/python"), str(HOME / ".claude/mcp_tamtsit.py")
ROOT = Path(os.path.realpath(tempfile.mkdtemp(prefix="tamtsit-bench-")))
NOTE = re.compile(r"\A(?:\[(?:noyau redémarré|restauré|non restaurées|perdu|dossier courant|variables d'env|bash terminé|snapshot échoué|mémoire|sortie hors appel|bash interrompu)[^\n]*\n?)+")


@contextlib.asynccontextmanager
async def server(name, **env):
    cwd = ROOT / name; cwd.mkdir(exist_ok=True)
    env = {**os.environ, "UHX_LOG": str(ROOT / "log.jsonl"), "CTX_REPLACE_TRIGGER_BYTES": "12000",
           "CLAUDE_CODE_SESSION_ID": f"bench-{name}-{time.time()}", **env}
    params = StdioServerParameters(command=PY, args=[SRV], env=env, cwd=str(cwd))
    try:
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize(); s.cwd = cwd
            yield s
    finally:
        shutil.rmtree(HOME / ".claude/state/kernels" / hashlib.sha1(str(cwd).encode()).hexdigest()[:12], ignore_errors=True)


async def run(s, code, timeout=60, wait=120):
    r = await asyncio.wait_for(s.call_tool("py_run", {"code": code, "timeout": timeout}), wait)
    return "\n".join(getattr(c, "text", "") for c in r.content)


# ---- exactitude ----
WORDS = "alpha béta 日本 emoji🙂 tab\tx 'q' \"dq\" \\n $HOME `cmd` a=b;c [noyau] %s {x} \x0b \u2028 é".split(" ")


def rnd_text(rng, lines, plain=False):
    pool = [w for w in WORDS if not plain or w.isascii() and "\x0b" not in w]
    return "\n".join(" ".join(rng.choice(pool) for _ in range(rng.randint(1, 9))) + "|" for _ in range(lines))


def cases(rng, d: Path):
    """(famille, code, sortie attendue) ; l'attendu est calculé ici, sans Tamtsit."""
    t = rnd_text(rng, rng.randint(1, 30))
    yield "print texte", f"print({t!r})", t
    yield "resultat str", f"{'x' + t!r}", "x" + t
    n = [rng.randint(-10**12, 10**12) for _ in range(20)]
    yield "calcul", f"sum({n}), sorted({n})[3]", repr((sum(n), sorted(n)[3]))
    big = rnd_text(rng, 1500)
    yield "grande sortie relue", f"print({big!r})\n", ("RELIRE", big)
    f = d / f"f{rng.random()}.txt"; body = rnd_text(rng, 60, plain=True); f.write_text(body + "\n")
    out = subprocess.run(["/bin/bash", "-c", f"sort {f} | uniq -c | head -20; wc -l < {f}"], capture_output=True, text=True).stdout
    yield "bash sortie", f"r = await bash('sort {f} | uniq -c | head -20; wc -l < {f}')\nprint(r.output)", out.strip("\r\n").rstrip()
    c = rng.randint(0, 120)
    yield "bash code", f"(await bash('exit {c}')).exit_code", str(c)
    a = rng.randint(1, 50)
    want = "".join(f"{i}\t{l}\n" for i, l in enumerate(body.split("\n"), 1) if a <= i < a + 5).rstrip()
    yield "view", f"print(view({str(f)!r}, {a}, 5).split('\\n[...')[0])", want.lstrip("\r\n")
    ff = d / f"ff{rng.random()}.txt"; raw = "a\nb\x0cc\nd\u2028e\nfin\n"; ff.write_text(raw)
    yield "view (caracteres speciaux)", f"view({str(ff)!r}).split('\\t')[-1], view({str(ff)!r}).count('\\t')", repr(("fin", 4))
    e = d / f"e{rng.random()}.py"; src = f"x = {a}\ny = 'é'\n\tz = 3\r\n"; e.write_text(src, newline="")
    yield "edit", f"edit({str(e)!r}, 'x = {a}', 'x = 0'); open({str(e)!r}, newline='').read()", src.replace(f"x = {a}", "x = 0")
    yield "edit refuse", f"try: edit({str(e)!r}, 'absent', '')\nexcept ValueError as x: print('refus', open({str(e)!r}, newline='').read().count('y ='))", "refus 1"
    ks = [rng.randint(1, 9) for _ in range(12)]
    yield "parallele", f"print([r.output for r in await asyncio.gather(*[bash(f'sleep 0.0{{k}}; echo {{k}}') for k in {ks}])])", repr([f"{k}\n" for k in ks])
    yield "erreur", f"d = {{}}\nd['k{a}']", ("CONTIENT", f"KeyError: 'k{a}'")
    yield "persistance", f"v{a} = {n[:5]}\nv{a}[-1]", str(n[4])
    j = {"n": n[:3], "t": t[:40]}
    yield "json", f"import json; print(json.dumps({j!r}, ensure_ascii=False))", json.dumps(j, ensure_ascii=False)
    q = f"it's \"{a}\" $(echo {a}) `echo b`"
    yield "guillemets shell", f"import shlex; print((await bash('printf %s ' + shlex.quote({q!r}))).output)", q
    yield "nom de fichier invalide", "import os; print('avant', os.fsdecode(b'caf\\xe9'))", ("CONTIENT", "avant")
    yield "echec bash non lu", "r = await bash('cat /nope/x')\nprint('suite')", ("CONTIENT", "1")
    yield "None affiche", "{}.get('x')", "None"


async def exact(a):
    stats, bad = {}, []
    async with server("exact") as s:
        rng = random.Random(a.seed); lat = []
        for i in range(a.n):
            for fam, code, want in cases(rng, s.cwd):
                t = time.perf_counter(); got = await run(s, code); lat.append((time.perf_counter() - t) * 1e3)
                if isinstance(want, tuple) and want[0] == "RELIRE":
                    m = re.search(r"last_output\((\d+)\)", got)
                    p = s.cwd / "relu"; await run(s, f"open({str(p)!r}, 'w', newline='').write(last_output({m[1]}))" if m else "0")
                    ok = bool(m) and p.read_text(newline="") == want[1]
                elif isinstance(want, tuple): ok = want[1] in got
                else: ok = got.rstrip() == want.rstrip()
                g = stats.setdefault(fam, [0, 0]); g[0] += ok; g[1] += 1
                if not ok and sum(b[0] == fam for b in bad) < 1: bad.append((fam, str(want)[:160], got[:160]))
    lat.sort()
    return {"familles": stats, "exacts": sum(g[0] for g in stats.values()), "total": sum(g[1] for g in stats.values()),
            "ms_p50": round(lat[len(lat) // 2], 1), "ms_p99": round(lat[int(len(lat) * .99)], 1), "ecarts": bad}


# ---- endurance ----
def children(pid):
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,rss=,command="], capture_output=True, text=True).stdout
    return [(int(p), int(pp), int(r), c) for p, pp, r, c in (l.split(None, 3) for l in out.splitlines() if len(l.split(None, 3)) == 4) if int(pp) == pid]


async def soak_one(k, a, res):
    rng = random.Random(a.seed * 100 + k); model = {}; hist = {}
    c = dict(ops=0, faux=0, perte_dite=0, perte_muette=0, tues=0, delais=0, annules=0, erreurs_outil=0); lat = []; faults = []; mem = []
    async with server(f"soak{k}") as s:
        kpid = int(await run(s, "import os, time, signal; os.getpid()")); spid = int(await run(s, "os.getppid()"))
        for i in range(a.ops):
            r = rng.random(); name = f"v{rng.randint(0, 25)}"; c["ops"] += 1; t = time.perf_counter()
            try:
                if r < .35:
                    val = rng.choice([rng.randint(0, 10**9), "s" * rng.randint(0, 5000) + str(i), [i] * rng.randint(0, 2000), {"i": i, "l": [1, 2]}])
                    out = await run(s, f"{name} = {val!r}\nlen(repr({name}))"); want = str(len(repr(val)))
                    model[name] = val; hist.setdefault(name, []).append(val)
                elif r < .60 and model:
                    name = rng.choice(sorted(model)); out = await run(s, f"import hashlib; hashlib.md5(repr({name}).encode()).hexdigest()"); want = hashlib.md5(repr(model[name]).encode()).hexdigest()
                elif r < .85:
                    n = rng.randint(1, 400); out = await run(s, f"print((await bash('seq {n} | tail -1; echo é >&2')).output)"); want = f"{n}\né"
                elif r < .90:
                    out = await run(s, f"h = bash('sleep 0.05; echo {i}'); h.pid; (await wait(h)).splitlines()[-1]"); want = str(i)
                elif r < .95:
                    out = await run(s, f"print('ligne {i}\\n' * 3000)\n1/0"); want = None
                    if "ZeroDivisionError" not in out or "last_output" not in out: c["faux"] += 1; faults.append((i, "coupe", out[-150:]))
                elif r < .97:
                    out = await run(s, "await bash('sleep 30')", timeout=.3); want = None; c["delais"] += 1
                    if "[timeout]" not in out: c["faux"] += 1; faults.append((i, "delai", out[:150]))
                elif r < .985:
                    job = asyncio.ensure_future(run(s, "await asyncio.sleep(30)")); await asyncio.sleep(.1); job.cancel(); c["annules"] += 1
                    with contextlib.suppress(asyncio.CancelledError, Exception): await job
                    want = None
                else:
                    c["tues"] += 1; await run(s, "os.kill(os.getpid(), signal.SIGKILL)")
                    out = await run(s, "import json; print('@@' + json.dumps({n: globals()[n] for n in sorted(globals()) if n[0] == 'v' and n[1:].isdigit()}))\nopen('etat.json','w').write(json.dumps({n: globals()[n] for n in sorted(globals()) if n[0] == 'v' and n[1:].isdigit()}))")
                    got = json.loads((s.cwd / "etat.json").read_text()); want = None
                    diff = [n for n in model if n not in got or got[n] != model[n]]
                    if diff:
                        said = "[perdu" in out or "non restaurées" in out or "perdu" in out
                        c["perte_dite" if said else "perte_muette"] += len(diff)
                        if not said: faults.append((i, "perte muette", out[:200]))
                        if any(n in got and got[n] not in hist[n] for n in diff): c["faux"] += 1; faults.append((i, "valeur inventee", ""))
                    model = got; kpid = int((await run(s, "import os, time, signal; os.getpid()")).splitlines()[-1])
                if want is not None:
                    clean = NOTE.sub("", out).rstrip()
                    if clean != want: c["faux"] += 1; faults.append((i, want[:80], out[:200]))
            except Exception as exc:
                c["erreurs_outil"] += 1; faults.append((i, type(exc).__name__, str(exc)[:150]))
            if r < .85: lat.append((time.perf_counter() - t) * 1e3)
            if i % max(1, a.ops // 10) == 0:
                ps = {p: rss for p, _, rss, _ in children(spid)}; host = subprocess.run(["ps", "-o", "rss=", "-p", str(spid)], capture_output=True, text=True).stdout.strip()
                fds = await run(s, "len(os.listdir('/dev/fd')), __import__('threading').active_count()")
                mem.append({"op": i, "noyau_Mo": round(ps.get(kpid, 0) / 1024), "hote_Mo": round(int(host or 0) / 1024), "fd_threads": NOTE.sub("", fds)})
        left = [x for x in children(kpid) if "ps -axo" not in x[3]]
    d = len(lat) // 5; q = lambda L, p: round(sorted(L)[int(len(L) * p)], 1)
    res[k] = {**c, "ms_debut_p50_p95": [q(lat[:d], .5), q(lat[:d], .95)], "ms_fin_p50_p95": [q(lat[-d:], .5), q(lat[-d:], .95)],
              "ms_max": round(max(lat)), "memoire": mem, "enfants_restants": len(left), "ecarts": faults[:8]}


async def soak(a):
    res = {}; t = time.time()
    await asyncio.gather(*[soak_one(k, a, res) for k in range(a.sessions)])
    left = subprocess.run(["pgrep", "-fl", str(ROOT)], capture_output=True, text=True).stdout
    return {"duree_s": round(time.time() - t), "sessions": res, "processus_restants": left.count("\n")}


# ---- cas limites ----
async def limits(a):
    out = {}
    async with server("limits") as s:
        for n in (50, 100, 300):
            t = time.perf_counter(); r = await run(s, f"rs = await asyncio.gather(*[bash('echo '+str(i)) for i in range({n})], return_exceptions=True)\nsum(getattr(r,'output','')==f'{{i}}\\n' for i,r in enumerate(rs)), next((repr(r)[:90] for r in rs if isinstance(r,Exception)), None)")
            out[f"{n} bash paralleles"] = [r[-140:], round(time.perf_counter() - t, 2)]
        k = int(await run(s, "import os, gc, asyncio; os.getpid()")); rss = lambda: round(int(subprocess.run(["ps", "-o", "rss=", "-p", str(k)], capture_output=True, text=True).stdout) / 1024)
        m0 = rss(); await run(s, "for _ in range(64): r = await bash('yes 12345678 | head -c 2000000')\ndel r; gc.collect()"); m1 = rss()
        await run(s, "for _ in range(70): await bash('true')\ngc.collect()"); out["memoire apres 64 sorties de 2 Mo (Mo: avant, apres, apres 70 petites)"] = [m0, m1, rss()]
        await run(s, "_cache = {'a': 1}; visible = 2"); await asyncio.sleep(6); await run(s, "3"); await asyncio.sleep(6)
        await run(s, "import signal; os.kill(os.getpid(), signal.SIGKILL)"); r = await run(s, "'_cache' in globals(), 'visible' in globals()")
        out["variable _cache apres redemarrage"] = [r.splitlines()[-1], "_cache" in r.replace("'_cache'", "")]
        for n in (3, 5, 20):
            r = await run(s, f"for _ in range({n}): pass\nraise ValueError('meme erreur')"); out.setdefault("meme erreur repetee : avis ?", []).append("ValueError" in r and len(r))
        t = time.perf_counter(); await run(s, "big = ['x'*100]*5_000_000; sum(1 for _ in big)"); out["liste 5 M (s)"] = round(time.perf_counter() - t, 2)
        r = await run(s, "import os\ndata = bytearray(3_300_000_000)\nfor i in range(0, len(data), 4096): data[i] = 1\n'fini'", timeout=60) if a.mem else "non lance"
        out["3,3 Go"] = r[-200:]
    return out


# ---- économie : mêmes tâches, trois méthodes, sorties réellement produites ----
CPT = 2.2           # caractères par token, mesuré sur 315 requêtes réelles (2,0 à 2,4 selon le modèle)
FIXE = 1839 / CPT  # description et instructions de Tamtsit, présentes dans chaque requête


async def eco(a):
    """Coût en équivalent tokens d'entrée : écriture x5, texte neuf x1,25, contexte relu x0,1 à chaque aller-retour."""
    import importlib.util
    src = (Path(__file__).parent / "bench_ab.py").read_text().split("async def main")[0]; ns = {}; exec(src, ns)
    d = ROOT / "fx"; ans = ns["fixtures"](d); num = lambda p, x=1, n=2000: "".join(f"{i}\t{l}\n" for i, l in enumerate((d / p).read_text().split("\n")[x - 1:x - 1 + n], x))
    sh = lambda c: subprocess.run(["/bin/bash", "-c", c], cwd=d, capture_output=True, text=True).stdout[:30000]
    L = "import re,collections\nE=collections.Counter(); T=[]\nfor l in open('app.log'):\n    p=l.split(); E[p[2]]+=p[1]=='ERROR'; T.append((int(p[4][4:-2]),p[3][3:]))\n"
    C = "import csv,collections\nP={r['client']:r['pays'] for r in csv.DictReader(open('clients.csv'))}; S=collections.Counter()\nfor r in csv.DictReader(open('ventes.csv')): S[P[r['client']]]+=int(r['centimes'])\n"
    A = "import ast,glob\nF=set()\nfor f in glob.glob('src/*.py'):\n    for n in ast.walk(ast.parse(open(f).read())):\n        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and any(isinstance(c,ast.Call) and getattr(c.func,'id','')=='_signal_group' for c in ast.walk(n)): F.add(n.name)\n"
    py = lambda c: f"python3 - <<'E'\n{c}E"
    ren = "grep -rl calc_total lib | xargs sed -i '' 's/calc_total/sum_items/g' && python3 test_all.py"
    # methode -> liste d'allers-retours (texte écrit, texte reçu)
    B = lambda c: (c, sh(c))
    plans = {"petit": {"outils": [("config.ini", num("config.ini"))], "bash": [B("grep cle17 config.ini")], "py_run": ["print(re.search(r'cle17.*', open('config.ini').read())[0])" ]},
      "log": {"outils": [("ERROR app.log", sh("grep -n ERROR app.log | head -250")), B("for s in auth cart mail pay search; do grep -c \"ERROR $s\" app.log; done"), B("sort -t= -k3 -n -r app.log | head -3"), B("sed 's/.*id=//;s/dur=//' app.log | sort -k2 -n -r | head -3")], "bash": [B(py(L + "print(dict(E),sorted(T)[-3:])\n"))], "py_run": [L + "print(dict(E),sorted(T)[-3:])"]},
      "code": {"outils": [("_signal_group src", sh("grep -n _signal_group -r src"))] + [("bash.py %d" % x, num("src/bash.py", x, 40)) for x in (410, 460, 600, 885, 925, 1305)], "bash": [B(py(A + "print(sorted(F))\n"))], "py_run": [A + "print(sorted(F))"]},
      "csv": {"outils": [B("head -3 ventes.csv clients.csv"), B("join -t, <(sort ventes.csv) <(sort clients.csv) | awk -F, '{t[$4]+=$3} END{for(p in t) print p,t[p]}'")], "bash": [B(py(C + "print(S)\n"))], "py_run": [C + "print(S)"]},
      "suite": {"outils": [B("grep -c ERROR app.log"), B("sed 's/.*id=//;s/dur=//' app.log | sort -k2 -n -r | head -1"), B("join -t, <(sort ventes.csv) <(sort clients.csv) | awk -F, '$4==\"BE\"{t+=$3} END{print t}'"), ("_signal_group", sh("grep -n _signal_group -r src"))] + [("bash.py %d" % x, num("src/bash.py", x, 40)) for x in (410, 460, 600, 885, 925, 1305)],
                "bash": [B(py(L + "print(sum(E.values()))\n")), B(py(L + "print(max(T))\n")), B(py(C + "print(S['BE'])\n")), B(py(A + "print(len(F))\n"))], "py_run": [L + "print(sum(E.values()))", "print(max(T))", C + "print(S['BE'])", A + "print(len(F))"]},
      "edit": {"outils": [("calc_total", sh("grep -rl calc_total lib"))] + [(f"m{i}.py", num(f"lib/m{i}.py")) for i in range(8)] + [("Edit calc_total sum_items replace_all", "The file has been updated successfully.")] * 9 + [("python3 test_all.py", "64")], "bash": [(ren, "64")],
               "py_run": ["import glob\nfor f in glob.glob('lib/*.py'):\n    t=open(f).read(); open(f,'w').write(t.replace('calc_total','sum_items'))\nprint((await bash('python3 test_all.py')).output)"]}}
    out = {}
    async with server("eco") as s:
        await run(s, f"import os, re; os.chdir({str(d)!r})")
        for t, m in plans.items():
            m["py_run"] = [(c, await run(s, c)) for c in m["py_run"]]
            assert t == "suite" or str(ans[t] if t in ("petit", "edit") else "")[:5] in m["py_run"][-1][1], (t, m["py_run"])
            for k, tr in m.items():
                w = sum(len(x) + 60 for x, _ in tr) / CPT; r = sum(len(y) for _, y in tr) / CPT; n = len(tr)
                extra = FIXE if k == "py_run" else 0
                out.setdefault(t, {})[k] = {"allers_retours": n, "ecrit": round(w), "recu": round(r), **{f"cout_ctx_{c//1000}k": round(5 * w + 1.25 * (r + w) + .1 * n * (c + extra)) for c in (20000, 160000)}}
    return {"taches": out, "fixe_tokens": round(FIXE)}


# ---- mesures ----
def usage(pid):
    """Mo occupés, pic en Mo, ms de processeur (utilisateur + système) depuis le départ."""
    import ctypes
    b, tb = (ctypes.c_uint64 * 64)(), (ctypes.c_uint32 * 2)(); lib = ctypes.CDLL(None)
    lib.proc_pid_rusage(int(pid), 4, ctypes.byref(b)); lib.mach_timebase_info(ctypes.byref(tb))
    return b[9] / 2**20, b[30] / 2**20, (b[2] + b[3]) * tb[0] / tb[1] / 1e6


def dist(xs):
    xs = sorted(xs); return {"n": len(xs), "p50": round(xs[len(xs) // 2], 2), "p95": round(xs[int(len(xs) * .95)], 2), "max": round(xs[-1], 2)}


async def mesures(a):
    sh = lambda c: subprocess.run(c, shell=True, capture_output=True, text=True).stdout.strip()
    out = {"machine": {"mac": sh("sysctl -n machdep.cpu.brand_string"), "ram_go": round(int(sh("sysctl -n hw.memsize")) / 2**30), "macos": sh("sw_vers -productVersion"), "python": sys.version.split()[0],
                       "commit": sh(f"git -C '{Path(SRV).parent}' rev-parse --short HEAD 2>/dev/null"), "charge": round(os.getloadavg()[0], 1)},
           "disque_mo": {"venv": int(sh(f"du -sm '{Path(PY).parent.parent}' | cut -f1") or 0), "code": round(sum(p.stat().st_size for p in [Path(SRV), *(Path(SRV).parent / "rlm_vendor").rglob("*.py")]) / 2**20, 2)},
           "paquets": dict(l.split("==") for l in sh(f"uv pip freeze -p '{PY}' 2>/dev/null").splitlines() if l.split("==")[0] in ("mcp", "dill", "pymupdf", "numpy", "duckdb"))}
    boots = []
    for i in range(5):
        t = time.perf_counter()
        async with server(f"boot{i}") as s: await run(s, "1"); boots.append(time.perf_counter() - t)
    out["demarrage_s"] = dist(boots)
    async with server("base") as s:
        k, h = eval(await run(s, "import os; (os.getpid(), os.getppid())")); xs = []
        for _ in range(200):
            t = time.perf_counter(); await run(s, "1+1"); xs.append(1000 * (time.perf_counter() - t))
        out["appel_simple_ms"] = dist(xs); await asyncio.sleep(6)  # le snapshot est passé
        a0 = usage(k), usage(h); await asyncio.sleep(10); a1 = usage(k), usage(h)
        out["repos"] = {"noyau_mo": round(a1[0][0], 1), "serveur_mo": round(a1[1][0], 1), "processeur_ms_en_10s": round(sum(y[2] - x[2] for x, y in zip(a0, a1)), 1)}
    async with server("snap", CLAUDE_CODE_SESSION_ID="mesures") as s:
        k = await run(s, "import os; os.getpid()"); await run(s, "x = {i: os.urandom(8 << 20) for i in range(1)}\nfor i in range(10): globals()[f'b{i}'] = os.urandom(8 << 20)")
        plein = usage(k)[0]; await asyncio.sleep(8); out["snapshot_88_mo"] = {"noyau_mo": round(plein), "pic_mo": round(usage(k)[1])}
        t = time.perf_counter(); await run(s, "os._exit(1)"); r = await run(s, "import os; len(b9), os.getpid()")
        out["reprise_88_mo"] = {"s": round(time.perf_counter() - t, 2), "complete": "(8388608," in r, "pic_mo": round(usage(re.search(r"(\d+)\)\s*$", r)[1])[1])}
    return out


def main():
    global SRV
    p = argparse.ArgumentParser(); p.add_argument("mode", choices=["exact", "soak", "limits", "mesures", "eco"]); p.add_argument("--n", type=int, default=25)
    p.add_argument("--ops", type=int, default=1500); p.add_argument("--sessions", type=int, default=3); p.add_argument("--seed", type=int, default=1)
    p.add_argument("--mem", action="store_true"); p.add_argument("--out"); p.add_argument("--racine", default=str(HOME / ".claude")); a = p.parse_args()
    SRV = str(Path(a.racine).expanduser().resolve() / "mcp_tamtsit.py")
    try: r = {"mode": a.mode, "seed": a.seed, "date": time.strftime("%F %T"), "version": hashlib.sha1(Path(SRV).read_bytes() + (Path(SRV).parent / "rlm_vendor/uhx.py").read_bytes()).hexdigest()[:10], **asyncio.run({"exact": exact, "soak": soak, "limits": limits, "mesures": mesures, "eco": eco}[a.mode](a))}
    finally: shutil.rmtree(ROOT, ignore_errors=True)
    s = json.dumps(r, ensure_ascii=False, indent=1); print(s)
    if a.out: Path(a.out).write_text(s)


if __name__ == "__main__":
    main()
