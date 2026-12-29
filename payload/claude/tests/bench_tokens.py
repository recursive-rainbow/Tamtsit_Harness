"""POC: estimated context tokens of 5 common tasks, standard tools vs py_run.

Each workflow is replayed for real on real files: the baseline rebuilds the exact text the
standard tools would return (Read = cat -n, Grep = path:line:text capped at 250 lines,
PDF/PNG = Anthropic page/image token rules), the py_run side runs the code and keeps what
it would print. Tokens ~= chars / 3.7 (no Claude tokenizer offline; the ratio cancels in %).
Run: ~/.claude/repl-venv/bin/python ~/.claude/tests/bench_tokens.py
"""
import ast, collections, glob, io, json, os, re, shutil, subprocess, tempfile
from contextlib import redirect_stdout
from pathlib import Path

import pymupdf
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches, Pt

HOME = Path.home()
HOST = HOME / ".claude/mcp_tamtsit.py"
VEND = HOME / ".claude/rlm_vendor"
DOCS = VEND / "rlm"  # any folder of .md files
CODE = [HOST, VEND / "uhx.py", *sorted((VEND / "rlm").glob("*.py"))]
CHARS_PER_TOKEN = 3.7
PDF_PAGE_TOKENS = 2000      # Anthropic: ~1.5k-3k tokens per PDF page (text + page image)
GREP_CAP = 250              # Claude Code Grep default head_limit
CTX = 40_000                # assumed live context re-read (cache) on every extra round trip
CACHE_READ = 0.1            # cache-read price relative to fresh input

tok = lambda s: round(len(s) / CHARS_PER_TOKEN)
img_tok = lambda w, h: round(w * h / 750)   # Anthropic image token rule


def read_tool(path, offset=1, limit=2000):
    lines = Path(path).read_text().splitlines()[offset - 1: offset - 1 + limit]
    return "".join(f"{i:>6}\t{l[:2000]}\n" for i, l in enumerate(lines, offset))


def grep_tool(pattern, paths, mode="content"):
    rx, out = re.compile(pattern), []
    for p in paths:
        for i, l in enumerate(Path(p).read_text().splitlines(), 1):
            if rx.search(l):
                out.append(str(p) if mode == "files" else f"{p}:{i}:{l}")
    if mode == "files":
        out = list(dict.fromkeys(out))
    return "\n".join(out[:GREP_CAP])


def call(name, **inp):  # tokens the model writes to make the call
    return tok(json.dumps({"tool": name, **inp}, ensure_ascii=False))


def captured(fn):
    buf = io.StringIO()
    with redirect_stdout(buf):
        fn()
    return buf.getvalue()


class W:
    def __init__(self):
        self.result = self.written = self.trips = 0

    def add(self, written, result_text="", result_tokens=None):
        self.written += written
        self.result += tok(result_text) if result_tokens is None else result_tokens
        self.trips += 1


rows = []


def task(label, base, py, note=""):
    rows.append((label, base, py, note))


# 1. Understand code ---------------------------------------------------------
def t_understand():
    b = W()
    pat = r"_restore|owner_watchdog|_resolve_owner_pid|RESTORE_MAX_AGE"
    b.add(call("Grep", pattern=pat, path="~/.claude", output_mode="content", n=True), grep_tool(pat, CODE))
    b.add(call("Read", file_path=str(HOST)), read_tool(HOST))
    b.add(call("Read", file_path=str(VEND / "rlm/repl.py"), offset=1600, limit=160), read_tool(VEND / "rlm/repl.py", 1600, 160))
    want = {"_restore", "start", "_owner_watchdog", "_resolve_owner_pid"}
    code = '''import ast
for f in [HOST, VEND/"rlm/repl.py"]:
    s = open(f).read()
    for n in ast.walk(ast.parse(s)):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in want:
            print(f"# {f.name}:{n.lineno}"); print(ast.get_source_segment(s, n))'''
    p = W()
    p.add(call("py_run", code=code), captured(lambda: exec(code, {"HOST": HOST, "VEND": VEND, "want": want})))
    task("Comprendre du code (2 fichiers, 2 400 lignes)", b, p)


# 2. Modify code (rename across files) ---------------------------------------
def t_modify():
    work = Path(tempfile.mkdtemp(prefix="bench-mod-"))
    copies = []
    for f in CODE:
        d = work / f.name; shutil.copy(f, d); copies.append(d)
    old, new = "BashResult", "ShellResult"
    hits = [f for f in copies if old in f.read_text()]
    b = W()
    b.add(call("Grep", pattern=old, path=str(work), output_mode="files_with_matches"), grep_tool(old, copies, "files"))
    for f in hits:
        b.add(call("Read", file_path=str(f)), read_tool(f))
        b.add(call("Edit", file_path=str(f), old_string=old, new_string=new, replace_all=True), f"The file {f} has been updated.")
    b.add(call("Bash", command=f"python -m py_compile {work}/*.py && grep -rc {new} {work}"), "\n".join(f"{f}:{f.read_text().count(old)}" for f in hits))
    code = f'''files = [f for f in glob.glob("{work}/*.py") if "{old}" in open(f).read()]
for f in files:
    s = open(f).read(); n = s.count("{old}"); open(f, "w").write(s.replace("{old}", "{new}"))
    print(f, n)
r = subprocess.run(f"python3 -m py_compile {work}/*.py", shell=True, capture_output=True, text=True)
print("compile ok" if r.returncode == 0 else r.stderr[-500:])'''
    p = W()
    p.add(call("py_run", code=code), captured(lambda: exec(code, {"glob": glob, "subprocess": subprocess})))
    shutil.rmtree(work)
    task(f"Modifier du code (renommer, {len(hits)} fichiers)", b, p)


# 3. Search: simple lookup and aggregation ------------------------------------
def t_search():
    pat = r"\bos\.killpg\("
    b = W(); b.add(call("Grep", pattern=pat, path="~/.claude", output_mode="content", n=True), grep_tool(pat, CODE))
    code = f'''import re
for f in CODE:
    for i, l in enumerate(open(f).read().splitlines(), 1):
        if re.search(r"{pat}", l): print(f"{{f}}:{{i}}:{{l.strip()}}")'''
    p = W(); p.add(call("py_run", code=code), captured(lambda: exec(code, {"CODE": CODE})))
    task("Recherche simple (trouver un appel)", b, p, "pas de gain attendu")

    pat = r"asyncio\.|async def "
    b = W(); b.add(call("Grep", pattern=pat, path="~/.claude", output_mode="content", n=True), grep_tool(pat, CODE))
    code = '''import re, collections
for f in CODE:
    s = open(f).read(); n = len(re.findall(r"asyncio\\.", s)); a = re.findall(r"async def (\\w+)", s)
    if n or a: print(f"{f.name}: {n} asyncio.*, {len(a)} async def ({', '.join(a[:5])}{'…' if len(a) > 5 else ''})")'''
    p = W(); p.add(call("py_run", code=code), captured(lambda: exec(code, {"CODE": CODE})))
    task("Recherche agrégée (compter par fichier)", b, p, "Grep plafonné à 250 lignes : résultat incomplet")


# 4. Read a document ----------------------------------------------------------
def t_read_doc():
    work = Path(tempfile.mkdtemp(prefix="bench-doc-"))
    pdf = work / "network.pdf"
    md = "\n\n".join(f.read_text() for f in sorted(DOCS.glob("*.md")))
    story = pymupdf.Story(html="<pre style='font-size:9pt;white-space:pre-wrap'>" +
                          md.replace("&", "&amp;").replace("<", "&lt;") + "</pre>")
    wr = pymupdf.DocumentWriter(str(pdf))
    more = True
    while more:
        dev = wr.begin_page(pymupdf.paper_rect("a4")); more, _ = story.place(pymupdf.paper_rect("a4") + (50, 50, -50, -50))
        story.draw(dev); wr.end_page()
    wr.close()
    doc = pymupdf.open(pdf); n = doc.page_count
    b = W()
    for start in range(1, n + 1, 20):  # Read: max 20 PDF pages per call
        b.add(call("Read", file_path=str(pdf), pages=f"{start}-{min(n, start + 19)}"), result_tokens=PDF_PAGE_TOKENS * len(range(start, min(n, start + 19) + 1)))
    text = "\n".join(pg.get_text() for pg in doc)
    c1 = '''heads = [(i + 1, l) for i, pg in enumerate(doc) for l in pg.get_text().splitlines() if l.startswith("## ")]
print(len(heads), "sections"); [print(p, h) for p, h in heads]'''
    c2 = '''import re
for key in ("Plan d'adressage", "3-2-1"):
    i = text.find(key); print(text[max(0, i - 200): i + 1500]); print("-----")'''
    p = W()
    p.add(call("py_run", code=c1), captured(lambda: exec(c1, {"doc": doc})))
    p.add(call("py_run", code=c2), captured(lambda: exec(c2, {"text": text})))
    shutil.rmtree(work)
    task(f"Lire un document (PDF {n} pages, 2 réponses)", b, p,
         f"texte seul du PDF ≈ {tok(text):,} tokens".replace(",", " "))


# 5. Create a document --------------------------------------------------------
def t_create_doc():
    work = Path(tempfile.mkdtemp(prefix="bench-deck-"))
    script = f'''from pptx import Presentation
from pptx.util import Inches, Pt
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
prs = Presentation()
titles = ["Réseau maison", "Matériel", "Adressage", "Sauvegarde 3-2-1", "Débit mesuré", "Prochaines étapes"]
for i, t in enumerate(titles):
    s = prs.slides.add_slide(prs.slide_layouts[5]); s.shapes.title.text = t
    if t == "Débit mesuré":
        cd = CategoryChartData(); cd.categories = ["Wi-Fi", "1 GbE", "2,5 GbE"]; cd.add_series("Mo/s", (60, 112, 280))
        s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(2), Inches(8), Inches(4.5), cd)
    else:
        tb = s.shapes.add_textbox(Inches(1), Inches(2), Inches(8), Inches(4)).text_frame
        for j in range(4):
            para = tb.add_paragraph(); para.text = f"Point {{j + 1}} de la diapositive {{i + 1}}"; para.font.size = Pt(20)
prs.save("{work}/deck.pptx")'''
    exec(script, {})
    r = subprocess.run(["deckcraft-cli", "render", f"{work}/deck.pptx", "--all", "--scale", "1", f"{work}/png"],
                       capture_output=True, text=True)
    pngs = sorted((work / "png").glob("*.png"))
    sizes = [pymupdf.Pixmap(str(p)) for p in pngs]
    b = W()
    b.add(call("Write", file_path=f"{work}/make_deck.py", content=script), "File created successfully.")
    b.add(call("Bash", command=f"python make_deck.py && deckcraft-cli render deck.pptx --all --scale 1 png"), r.stdout)
    for p, px in zip(pngs, sizes):
        b.add(call("Read", file_path=str(p)), result_tokens=img_tok(px.width, px.height))
    p = W()
    p.add(call("py_run", code=script + f'\nr = await bash("deckcraft-cli render deck.pptx --all --scale 1 png")\nprint(r.exit_code, r.output[-300:])'), r.stdout)
    p.add(call("Read", file_path=str(pngs[4])), result_tokens=img_tok(sizes[4].width, sizes[4].height))  # only the chart slide
    shutil.rmtree(work)
    task(f"Créer un document (deck {len(pngs)} slides)", b, p, "on ne regarde que la slide à mise en page")


for t in (t_understand, t_modify, t_search, t_read_doc, t_create_doc):
    t()

trip_cost = round(CTX * CACHE_READ)
print(f"| Tâche | Standard : tokens injectés | py_run | Gain résultats | Allers-retours std → py_run | Gain total* |")
print("|---|---|---|---|---|---|")
tb = tp = 0
for label, b, p, note in rows:
    sb = b.result + b.written + b.trips * trip_cost
    sp = p.result + p.written + p.trips * trip_cost
    tb += sb; tp += sp
    g = lambda x, y: f"{(1 - y / x) * 100:.0f} %" if x else "–"
    print(f"| {label} | {b.result:,} | {p.result:,} | {g(b.result, p.result)} | {b.trips} → {p.trips} | {g(sb, sp)} |"
          + (f" {note}" if note else ""))
print(f"\nTotal (*) : {tb:,} → {tp:,} tokens-équivalents, gain {(1 - tp / tb) * 100:.0f} %")
print(f"* total = résultats + tokens écrits par le modèle pour les appels + {trip_cost:,} par aller-retour "
      f"(contexte de {CTX:,} tokens relu depuis le cache à {CACHE_READ:.0%} du prix)")
