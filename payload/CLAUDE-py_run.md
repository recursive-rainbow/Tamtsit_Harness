<!-- py_run-kit:start -->
## Execution & token economy (`py_run` first)

Minimize round trips and keep raw data out of the context window by defaulting to **`py_run`** (MCP `tamtsit`: a persistent Python REPL; top-level `await`, `await bash(cmd)` -> `.exit_code/.output`, `h = bash(cmd)` for background work, `state()` after a context compaction).

- **Hard rule**: any task needing 2+ steps (reads, searches, edits, shell) starts with `py_run`; Bash only for one trivial command.
- **One call instead of many**: combine multi-file reads, searches, loops, filtering and parallel shell commands (`await asyncio.gather(bash(...), ...)`) into a single `py_run` call.
- **Variables over context**: keep file contents, search hits, logs and parsed data in named Python variables and reuse them across turns. Print only counts, summaries or small slices, never raw multi-hundred-line output (full text of truncated output number n: `last_output(n)`).
- **Tool routing**: `py_run` by default; `Read`/`Edit` only for a targeted look at one file or a surgical 1–3 file edit where a visual diff helps; `view(path, start, n)` and `edit(path, old, new, count=1)` inside the REPL otherwise.
- **Documents (PDF/PPTX)**: never `Read` a whole document; open it from its path in `py_run` (`pymupdf`/`pymupdf4llm` for PDF, `python-pptx` for PPTX), print only the outline and the passages needed. Create PDF/PPTX with code in `py_run`. Look only at the rendered slides/pages where layout matters (`deckcraft-cli render deck.pptx --all --scale 1 OUTDIR`).
- **Memory hygiene**: `delete("var")` or `reset()` after heavy data phases.
<!-- py_run-kit:end -->
