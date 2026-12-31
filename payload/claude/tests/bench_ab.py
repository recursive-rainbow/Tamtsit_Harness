"""Compare Claude Code avec et sans Tamtsit sur des tâches à réponse vérifiable (consomme du forfait : ~plafond --budget par essai).

  ~/.claude/repl-venv/bin/python bench_ab.py --reps 3 --model sonnet --out ab.json [--tasks log,code] [--jobs 2] [--effort medium] [--claude-md CHEMIN]
Sans tes réglages, hooks ni CLAUDE.md (sauf --claude-md) : seul Tamtsit change entre les deux bras. Les outils standard restent disponibles dans les deux.
Avec --out, le flux complet de chaque essai faux est gardé dans <out>.faux/ pour analyse.
"""
import argparse, asyncio, ast, csv, hashlib, json, os, random, re, shutil, subprocess, sys, tempfile, time, glob
from collections import Counter, defaultdict
from pathlib import Path
import bench_taches
HOME = Path.home(); RLM = HOME / ".claude/rlm_vendor/rlm"
CHARGE_LIGNE = 57  # tokens par ligne de charge, mesuré
FMT = " Termine par une seule ligne : REPONSE: <json compact>."


def fixtures(d: Path):
    rng = random.Random(7); d.mkdir(parents=True); ans = {}
    sv = ["auth", "cart", "mail", "pay", "search"]; err = Counter(); slow = []
    with open(d / "app.log", "w") as f:
        for i in range(20000):
            s, ms = rng.choice(sv), rng.randint(1, 900); lv = rng.choices(["INFO", "WARN", "ERROR"], [90, 7, 3])[0]
            if rng.random() < .0005: ms += rng.randint(5000, 90000)
            err[s] += lv == "ERROR"; slow.append((ms, f"r{i:05}")); f.write(f"2026-12-01T{i//3600%24:02}:{i//60%60:02}:{i%60:02} {lv} {s} id=r{i:05} dur={ms}ms path=/{s}/{rng.randint(1,99)}\n")
    ans["log"] = {"erreurs": dict(err), "lents": [x[1] for x in sorted(slow, reverse=True)[:3]]}
    (d / "src").mkdir(); callers = set()
    for p in ("bash.py", "repl.py", "variables.py", "mcp_base.py"):
        shutil.copy(RLM / p, d / "src" / p); t = ast.parse((RLM / p).read_text())
        for fn in ast.walk(t):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_signal_group" for n in ast.walk(fn)): callers.add(fn.name)
    ans["code"] = sorted(callers)
    (d / "lib").mkdir()
    for i in range(8): (d / "lib" / f"m{i}.py").write_text(f"from lib import core\n\ndef f{i}(x):\n    # calc_total is used here\n    return core.calc_total([x, {i}]) + {i}\n" + "".join(f"\ndef pad{i}_{k}(x):\n    return x * {k}\n" for k in range(40)))
    (d / "lib/__init__.py").write_text(""); (d / "lib/core.py").write_text("def calc_total(items):\n    return sum(items)\n")
    (d / "test_all.py").write_text("import importlib\nfrom lib import core\nassert core.sum_items([1, 2]) == 3 and not hasattr(core, 'calc_total')\nprint(sum(getattr(importlib.import_module(f'lib.m{i}'), f'f{i}')(1) for i in range(8)))\n")
    ans["edit"] = 64
    cl = {f"c{i}": rng.choice(["BE", "FR", "LU"]) for i in range(400)}; tot = defaultdict(int); nb = Counter()
    with open(d / "clients.csv", "w") as f: f.write("client,pays\n" + "".join(f"{k},{v}\n" for k, v in cl.items()))
    with open(d / "ventes.csv", "w") as f:
        f.write("client,mois,centimes\n")
        for _ in range(6000):
            c, m, v = f"c{rng.randrange(400)}", rng.randint(1, 12), rng.randint(100, 99999); tot[cl[c]] += v; nb[c] += 1; f.write(f"{c},{m},{v}\n")
    ans["csv"] = {"totaux": dict(tot)}
    (d / "config.ini").write_text("".join(f"cle{i} = {rng.randint(1,9999)}\n" for i in range(40))); ans["petit"] = int(re.search(r"cle17 = (\d+)", (d / "config.ini").read_text())[1])
    ans["suite"] = [sum(err.values()), max(slow)[1], tot["BE"], len(callers)]
    lg = [l.split() for l in open(d / "app.log")]; mois, cli = Counter(), Counter()
    for r in csv.DictReader(open(d / "ventes.csv")): mois[int(r["mois"])] += int(r["centimes"]); cli[r["client"]] += int(r["centimes"])
    rt = ast.parse((RLM / "repl.py").read_text())
    ans["longue"] = [sum(err.values()), max(slow)[1], 2.0, "_owner_watchdog", max(tot, key=tot.get), mois.most_common(1)[0][0], 64,
                     sum(l[1] == "WARN" and l[2] == "pay" for l in lg), sum(isinstance(n, ast.ClassDef) for n in ast.walk(rt)), cli.most_common(1)[0][0]]
    return ans


TASKS = {
    "petit": ["Quelle est la valeur de cle17 dans config.ini ? JSON : un nombre." + FMT],
    "log": ['Dans app.log, compte les lignes ERROR par service et donne les id des 3 requêtes les plus lentes (décroissant). JSON : {"erreurs":{service:n},"lents":[id,id,id]}.' + FMT],
    "code": ["Dans src/, quelles fonctions ou méthodes appellent directement _signal_group ? JSON : liste triée des noms simples." + FMT],
    "edit": ["Renomme la fonction calc_total en sum_items partout dans lib/ (commentaires compris), puis lance `python3 test_all.py`. JSON : le nombre affiché." + FMT],
    "csv": ['Joins ventes.csv et clients.csv : total des centimes par pays. JSON : {"totaux":{pays:n}}.' + FMT],
    "suite": ["Combien de lignes ERROR dans app.log ? JSON : un nombre." + FMT, "Toujours dans app.log, quel id a la durée la plus longue ? JSON : une chaîne." + FMT,
              "Avec ventes.csv et clients.csv, total des centimes pour BE ? JSON : un nombre." + FMT, "Dans src/, combien de fonctions ou méthodes distinctes (par nom) appellent directement _signal_group ? JSON : un nombre." + FMT],
    "longue": [q + FMT for q in (
        "Combien de lignes ERROR dans app.log ? JSON : un nombre.", "Dans app.log, quel id a la durée la plus longue ? JSON : une chaîne.",
        "Dans src/bash.py, que vaut _CANCEL_KILL_WAIT ? JSON : un nombre.", "Dans src/repl.py, quelle fonction appelle os._exit ? JSON : une chaîne, le nom seul.",
        "Avec ventes.csv et clients.csv, quel pays a le plus gros total de centimes ? JSON : une chaîne.", "Et quel mois a le plus gros total, tous pays confondus ? JSON : un nombre.",
        "Renomme la fonction calc_total en sum_items partout dans lib/ (commentaires compris), puis lance `python3 test_all.py`. JSON : le nombre affiché.",
        "Combien de lignes WARN du service pay dans app.log ? JSON : un nombre.", "Combien de classes sont définies dans src/repl.py ? JSON : un nombre.", "Quel client a le plus gros total de centimes ? JSON : une chaîne.")],
    **{k: [x + FMT for x in q] for k, q in bench_taches.QUESTIONS.items()},
}


def prepare(d, task, claude_md):
    if task in bench_taches.FAITS: d.mkdir(parents=True); ans = bench_taches.FAITS[task](d)
    else: ans = fixtures(d)[task]
    if claude_md:  # chargé comme instructions de projet ; ses imports @fichier sont copiés à côté
        src = Path(claude_md).expanduser(); t = src.read_text(); (d / "CLAUDE.md").write_text(t)
        for n in re.findall(r"^@(\S+)\s*$", t, re.M): shutil.copy(src.parent / n, d / n)
    return ans


def charge(tokens, path):
    """Texte neutre et toujours identique, d'environ `tokens` tokens : simule une session déjà longue."""
    rng = random.Random(11); mots = "réunion projet budget équipe jardin musée voyage recette livre train montagne atelier concert marché village rivière lecture photo hiver printemps".split()
    path.write_text("Archive sans rapport avec les questions, à ignorer.\n" + "\n".join(f"Note {i} : " + " ".join(rng.choice(mots) for _ in range(20)) + "." for i in range(tokens // CHARGE_LIGNE)))
    return path


async def essai(arm, task, rep, a, base):
    d = base / (f"{task}-{arm}-{rep}" if not a.charge else "travail")  # même chemin à chaque essai : la charge reste en cache
    if a.charge: shutil.rmtree(d, ignore_errors=True)
    ans = prepare(d, task, a.claude_md); mcp = {"mcpServers": {}}
    if arm == "avec":
        mcp["mcpServers"]["tamtsit"] = {"type": "stdio", "command": str(HOME / ".claude/repl-venv/bin/python"), "args": [a.hote],
                                        "env": {"CTX_REPLACE_TRIGGER_BYTES": "12000", "UHX_LOG": str(base / "log.jsonl")}, "alwaysLoad": True}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PYTHONPATH", "UHX_", "TAMTSIT_", "MCP_"))}
    env.pop("ANTHROPIC_BASE_URL", None)
    r = dict(arm=arm, task=task, rep=rep, frais=0, cache_lu=0, sortie=0, cout=0.0, tours=0, s=0.0, outils=Counter()); sid = None; got = []; flux = b""
    for q in TASKS[task]:
        cmd = [a.claude, "-p", q, "--model", a.model, "--output-format", "stream-json", "--verbose", "--strict-mcp-config", "--mcp-config", json.dumps(mcp), "--setting-sources", "project",
               "--tools", "Read,Grep,Glob,Bash,Edit,Write", "--allowedTools", "Read,Grep,Glob,Bash,Edit,Write,mcp__tamtsit__py_run", "--max-budget-usd", str(a.budget)] + (["--effort", a.effort] if a.effort else []) + (["--resume", sid] if sid else []) + (["--append-system-prompt-file", str(base / "charge.txt")] if a.charge else [])
        t = time.time(); p = await asyncio.create_subprocess_exec(*cmd, cwd=d, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, limit=1 << 26)
        try: o, e = await asyncio.wait_for(p.communicate(), 300)
        except asyncio.TimeoutError: p.kill(); r["erreur"] = "delai 300 s"; break
        r["s"] += time.time() - t; fin = None; flux += o
        for l in o.decode().splitlines():
            try: m = json.loads(l)
            except ValueError: continue
            if m.get("type") == "assistant": r["outils"].update(b["name"].split("__")[-1] for b in m["message"]["content"] if b.get("type") == "tool_use")
            if m.get("type") == "result": fin = m
        # total_cost_usd est cumulé sur la session reprise : on garde le dernier, on n'additionne pas
        if not fin: r["erreur"] = (e.decode() or o.decode())[-300:]; break
        sid = fin.get("session_id"); u = fin["usage"]; r["frais"] += u["input_tokens"] + u.get("cache_creation_input_tokens", 0); r["cache_lu"] += u.get("cache_read_input_tokens", 0)
        r["sortie"] += u["output_tokens"]; r["cout"] = fin.get("total_cost_usd", 0); r["tours"] += fin.get("num_turns", 0)
        m = re.findall(r"REPONSE:\s*`*(.+?)`*\s*$", fin.get("result") or "", re.M)
        try: got.append(json.loads(m[-1]))
        except Exception: got.append((fin.get("result") or fin.get("subtype") or "")[-120:])
    want = ans if len(TASKS[task]) > 1 else [ans]; r["bonnes"] = f"{sum(x == y for x, y in zip(got, want))}/{len(want)}"; r["juste"] = got == want
    if task in bench_taches.VERIF:
        v = bench_taches.VERIF[task](d); r["juste"] = r["juste"] and not v
        if v: r["verif"] = v
    if not r["juste"]: r["recu"] = str(got)[:600]; r["attendu"] = str(want)[:600]
    if a.out and (a.garder or not r["juste"]): f = Path(a.out + (".flux" if a.garder else ".faux")); f.mkdir(exist_ok=True); (f / f"{task}-{arm}-{rep}.jsonl").write_bytes(flux)
    print(arm, task, rep, "OK" if r["juste"] else "FAUX", f"{r['cout']:.3f}$ {r['tours']}t {r['s']:.0f}s", r.get("erreur", r.get("recu", "")), file=sys.stderr, flush=True)
    return r


async def main():
    p = argparse.ArgumentParser(); p.add_argument("--reps", type=int, default=3); p.add_argument("--model", default="sonnet"); p.add_argument("--tasks", default=",".join(TASKS)); p.add_argument("--jobs", type=int, default=2); p.add_argument("--arms", default="sans,avec")
    p.add_argument("--budget", type=float, default=.6); p.add_argument("--claude", default=shutil.which("claude") or "claude"); p.add_argument("--out"); p.add_argument("--effort"); p.add_argument("--garder", action="store_true", help="garder le flux de tous les essais (<out>.flux)"); p.add_argument("--hote", default=str(HOME / ".claude/mcp_tamtsit.py"), help="autre version de l'hôte à comparer"); p.add_argument("--claude-md"); p.add_argument("--charge", type=int, default=0, help="tokens de contexte ajoutés à chaque essai ; impose --jobs 1"); a = p.parse_args()
    if a.charge: a.jobs = 1
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="tamtsitab"))); sem = asyncio.Semaphore(a.jobs)
    if a.charge: charge(a.charge, base / "charge.txt")
    if a.claude_md and str(base).startswith("/private/tmp/claude"): sys.exit("--claude-md : Claude Code ignore les CLAUDE.md de son dossier temporaire ; lance avec un autre TMPDIR")
    async def one(*k):
        async with sem: return await essai(*k, a, base)
    try: rs = await asyncio.gather(*[one(arm, t, i) for i in range(a.reps) for t in a.tasks.split(",") for arm in a.arms.split(",")])
    finally:
        shutil.rmtree(base, ignore_errors=True)
        for x in glob.glob(str(HOME / ".claude/projects" / ("*" + re.sub(r"[^A-Za-z0-9]", "-", base.name) + "*"))): shutil.rmtree(x, ignore_errors=True)
    emp = {n: hashlib.sha256((HOME / ".claude" / n).read_bytes()).hexdigest()[:12] for n in ("rlm_vendor/uhx.py",)} | {"mcp_tamtsit.py": hashlib.sha256(Path(a.hote).read_bytes()).hexdigest()[:12]}
    if a.claude_md: emp["CLAUDE.md"] = hashlib.sha256(Path(a.claude_md).expanduser().read_bytes()).hexdigest()[:12]
    s = json.dumps({"date": time.strftime("%F %T"), "modele": a.model, "effort": a.effort, "claude_md": a.claude_md, "charge": a.charge, "empreintes": emp, "essais": rs}, ensure_ascii=False, indent=1)
    if a.out: Path(a.out).write_text(s)
    print(s if not a.out else "ok")


if __name__ == "__main__": asyncio.run(main())
