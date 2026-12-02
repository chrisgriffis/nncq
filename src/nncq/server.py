"""MCP server: search, graph, data and index tools over stdio (an agent launches it) or streamable HTTP.

Lifecycle: the process that holds NNCQ_PORT "owns" the workspace indexes and runs, per registered repo:
  - a start-up catch-up delta (picks up pulls / syncs made while nothing was running)
  - a file watcher (debounced path deltas) when NNCQ_WATCH is on
  - a supervisor that starts the GPU embedding worker when chunks lack vectors (not while paused)
  - the status dashboard on http://127.0.0.1:NNCQ_PORT/
stdio (`nncq serve --stdio`, what Copilot launches): the first copy binds the port and becomes the owner. Until
someone opens the page, the port is a bare listening socket; the first request starts the web app in-process on
that socket. Everything lives in the MCP process: when the client exits (stdin closes) the server stops its
worker and exits, taking the dashboard with it; the worker also exits by itself if its parent disappears.
Other stdio copies of the same install and home are relays: they forward every tool call to the owner (its /mcp
endpoint, on the port) instead of answering it themselves, so the models are loaded once, by the owner; the
first relay to find the port free (the owner exited or was killed) becomes the owner and the others relay to it.
A copy facing another install's nncq, or a program that is not nncq, answers queries itself (standby).
HTTP (`nncq serve` / `nncq start`): a standalone server for several clients; MCP at /mcp, dashboard at /.
Background (`nncq serve --handoff`, what `nncq install` starts at the end): an HTTP server that keeps the dashboard
up until an agent starts nncq over stdio; that stdio copy asks it to leave (POST /handoff) and takes the port over.

Every tool runs in a worker thread with its own read connection, so a slow query never blocks others,
and every answer passes through health.annotate (index_state appears only when something is degraded).
Read-only on the workspace: nothing here writes outside cache/ (an index export goes where it is asked to).
"""
from __future__ import annotations

import collections
import contextvars
import io
import json
import os
import select
import socket
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP

from nncq import answers, ask as asker, config, datarefs, graph, health, indexer, repos, search, share, sysutil, worker
from nncq.store import Store
from nncq.uml import tools as uml_tools

INSTRUCTIONS = """Local code index (nothing leaves this machine). Start with ask for any question: it returns a short,
generated map (how the question was read, what the hits cover, one line of facts per hit, how hits call each
other) with refs; then expand(refs) for exact code or structure. search_code gives raw code blocks;
use find_symbol / file_outline / read_code to zoom in; the graph tools (symbol_context, called_by, calls,
call_tree, call_trace, impact, type_hierarchy, depends, file_context, hotspots) answer structural questions without
reading files. Graph links are by name (static, no build): ambiguity is reported. If a result has index_state, part of the index is still catching up:
it says what, where and since when; keyword and graph results are still valid. Long answers are trimmed to
stay readable: `paged` names each cut field and the more(cursor) call that returns the rest. Repeating a
call is free (answers are cached until the index changes). A `divergent` field lists cited files that changed on
disk since they were indexed (re-indexing is queued): re-ask or expand before relying on those lines.
Use it as an investigation, not a lookup: split the user's question into a few narrow asks (in parallel), follow
the best hits with graph tools, expand only the refs your conclusion rests on, then answer the user directly
and briefly, without narrating tool use; give path:line detail when it helps or is asked for. A weak strength
means re-ask in the code's own words (interpreted vocabulary), not a bigger k. Name-only graph edges are leads
until expanded."""

DATA_NOTE = """Data cross-reference (workspaces with data rules): data_for_code (which data files use this code type),
code_for_data (the code behind a data file's types), data_file (what a data file instantiates, references and is
referenced by; any path suffix), hot_data (most referenced data files)."""


def instructions(rs: "list[repos.Repo] | None" = None) -> str:
    """Base instructions + the data tools when a workspace has data rules + each profile's notes."""
    rs = list(repos.load().values()) if rs is None else rs
    out = [INSTRUCTIONS]
    if any(r.xrefs for r in rs):
        out.append(DATA_NOTE)
    for r in rs:
        p = r.profile
        if p is not None and (p.description or p.mcp_notes):
            out.append(f"Workspace {r.name} (repo={r.name}): " + " ".join(x for x in (p.description, p.mcp_notes) if x))
    return "\n\n".join(out)


_local = threading.local()
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_workers: dict[str, object] = {}
_watchers: dict[str, object] = {}
_owner = threading.Event()               # this process holds the port: it indexes, watches, embeds
_stop = threading.Event()
_info = {"mode": "stdio", "started": time.time(), "mcp_url": "", "dashboard": ""}
_events: deque = deque(maxlen=300)        # (time, message) for the dashboard
_calls: deque = deque(maxlen=60)
_tool_stats: dict[str, dict] = {}
_ARG_KEYS = ("question", "query", "refs", "name", "to", "pattern", "path", "file", "type_name", "what", "cursor")
_from_web = contextvars.ContextVar("nncq_from_web", default=False)   # dashboard: full answers, no paging


def _log(msg: str) -> None:
    _events.append((time.time(), msg))
    print(msg, flush=True)


def _watch(r: repos.Repo) -> None:
    if not config.settings().watch or r.name in _watchers:
        return
    try:
        _watchers[r.name] = _Watch(r)
    except Exception as e:
        _log(f"[{r.name}] watcher not started: {e}")


def _repo(name: str) -> repos.Repo:
    try:
        return repos.get(name)
    except KeyError as e:
        raise ValueError(str(e).strip("'\"")) from None


def _store(r: repos.Repo) -> Store:
    d = getattr(_local, "stores", None)
    if d is None:
        d = _local.stores = {}
    s = d.get(r.name)
    if s is None:
        if not r.db.exists():
            raise ValueError(f"repo '{r.name}' has no index yet: call index_repo or run `nncq index`")
        s = d[r.name] = Store(r.db, cache_mb=64)
    return s


async def _run(fn, *a, **k):
    """Every tool call: answer cache, worker thread, call log/stats, response budget (answers.py)."""
    caller = sys._getframe(1)              # the tool coroutine: its name and arguments feed the dashboard
    tool = caller.f_code.co_name
    args = {n: v for n, v in caller.f_locals.items() if isinstance(v, (str, int, float, bool))}
    arg = next((str(args[x]) for x in _ARG_KEYS if args.get(x)), "")
    if args.get("repo"):
        arg += f"  (repo {args['repo']})"
    t = time.time()
    ck = answers.key(tool, args)

    def call():
        try:
            return fn(*a, **k)
        except ValueError as e:
            return {"error": str(e)}
        except Exception as e:
            traceback.print_exc()
            return {"error": f"{type(e).__name__}: {e}"}
    out = answers.get(ck, args)
    if out is None:
        out = await anyio.to_thread.run_sync(call)
        answers.put(ck, args, out)
    else:
        arg += "  (cached)"
    out = answers.public(out)
    if not _from_web.get():
        if isinstance(out, dict):              # structured rows are for the dashboard; agents read the text form
            out = {k_: v for k_, v in out.items() if not k_.endswith("_list")
                   and not (tool == "type_hierarchy" and k_ == "derived")}
        out = answers.fit(out, tool)
    ms = round((time.time() - t) * 1000)
    err = isinstance(out, dict) and "error" in out
    s = _tool_stats.setdefault(tool, {"n": 0, "errors": 0, "ms_total": 0, "last_ms": 0, "last_at": 0})
    s["n"] += 1
    s["errors"] += err
    s["ms_total"] += ms
    s["last_ms"], s["last_at"] = ms, time.time()
    _calls.append({"at": time.time(), "tool": tool, "arg": arg[:200], "ms": ms,
                   **({"error": str(out["error"])[:200]} if err else {})})
    return out


_refreshing: set[tuple[str, str]] = set()


def _refresh(r: repos.Repo, paths: list[str]) -> None:
    """Re-index files a result found divergent, once per file at a time, off the request thread."""
    todo = [p for p in paths if (r.name, p) not in _refreshing]
    if not todo:
        return
    _refreshing.update((r.name, p) for p in todo)

    def go():
        try:
            indexer.update_paths(r, todo, log=_log, source="divergent on read")
            answers.bump()
        except Exception:
            traceback.print_exc()
        finally:
            _refreshing.difference_update((r.name, p) for p in todo)
    threading.Thread(target=go, daemon=True, name=f"refresh-{r.name}").start()


def _with(repo: str, fn, paths_of=None, semantic: bool = False):
    r = _repo(repo)
    st = _store(r)
    out = fn(r, st)
    if isinstance(out, dict) and "error" not in out and not r.sample:
        paths = paths_of(out) if paths_of else None
        health.annotate(out, st, paths, config.settings().embed_tier, semantic=semantic)
        div = health.divergence(st, r.root, paths or health.result_paths(out))
        if div:
            out["divergent"] = {"files": div, "note": "these files changed since they were indexed: "
                                "line numbers/text above may be off; re-indexing now, repeat the call for fresh results"}
            _refresh(r, [d["path"] for d in div])
    return out


# ------------------------------------------------------------------ background jobs (HTTP mode)

def _job(r: repos.Repo, kind: str, fn) -> dict:
    with _jobs_lock:
        j = _jobs.get(r.name)
        if j and j["state"] == "running":
            return {"started": False, "reason": f"{j['kind']} already running since "
                                                 f"{time.strftime('%H:%M:%S', time.localtime(j['started']))}"}
        j = _jobs[r.name] = {"kind": kind, "state": "running", "started": time.time(), "log": []}

    def log(msg):
        j["log"] = (j["log"] + [f"{time.strftime('%H:%M:%S')} {msg}"])[-30:]
        _log(msg if msg.startswith(f"[{r.name}]") else f"[{r.name}] {msg}")

    def go():
        try:
            j["result"] = fn(log)
            j["state"] = "done"
        except Exception as e:
            traceback.print_exc()
            j["state"] = f"failed: {type(e).__name__}: {e}"
        j["finished"] = time.time()
        answers.bump()
    threading.Thread(target=go, daemon=True, name=f"job-{r.name}").start()
    return {"started": True, "job": kind, "repo": r.name, "progress": "call index_status"}


def _not_owner() -> dict | None:
    if _owner.is_set():
        return None
    if _info.get("holder", "").startswith("another program"):
        return {"error": f"port {config.settings().port} is held by another program, not nncq, so this nncq can't "
                         "index or serve the dashboard; queries work. Free the port or set NNCQ_PORT in .env"}
    return {"error": "another nncq process owns indexing for these workspaces "
                     f"({_owner_desc()}); queries work here, indexing requests go to it"}


def add_repo(path: str, name: str = "", dirs: str = "", fresh: bool = False) -> dict:
    """index_repo, and the dashboard's Add a codebase: register the workspace, then build its index in the background."""
    if config.HOME.resolve() == config.DEMO.resolve():
        return {"error": repos.DEMO_READ_ONLY}
    if (o := _not_owner()) is not None:
        return o
    try:
        r = repos.add(Path(path.strip().strip("\"'")), name.strip(),
                      [d for d in dirs.split(",") if d.strip()] if dirs else None)
    except SystemExit as e:
        return {"error": str(e)}
    first = not r.db.exists()

    def go(log):
        res = indexer.update(r, full=fresh, log=log)
        _watch(r)
        log(f"embedding worker: {_ensure_worker(r)}")
        return res
    return {"repo": r.name, "root": str(r.root), "dirs": r.dirs,
            **_job(r, "full build" if first or fresh else "delta", go)}


def probe(path: str, dirs: str = "") -> dict:
    """What Add a codebase would index at path (read-only): the name it would get (a profile that recognises the
    folder lends its name and settings), the code files found, top folders to pick from, or why it can't."""
    from nncq import profiles, walk
    p = Path(os.path.expandvars(path.strip().strip("\"'"))).expanduser()
    if not path.strip():
        return {"error": "type the folder of a codebase"}
    if not p.is_dir():
        return {"error": f"not a folder: {p}"}
    root = p.resolve()
    if profiles.nested(root):
        return {"error": f"{root} is inside the nncq folder; a codebase lives outside it"}
    have = repos.load()
    for r in have.values():
        if r.root.resolve() == root:
            return {"root": str(root), "name": r.name, "exists": True, "note": f"already added as '{r.name}'"}
    prof = next((x for x in profiles.load_all().values() if x.markers and not x.accepts(root)), None)
    name = prof.name if prof is not None and prof.name not in have else repos.default_name(root)
    use = [d.strip() for d in dirs.split(",") if d.strip()] or (list(prof.dirs) if prof is not None else [])
    tmp = repos.Repo(name, root, use, prof)
    m = indexer.ext_map(tmp)
    try:
        files = [f for f in walk.list_files(root, indexer.globs(m, tmp), walk.code_ignore(config.settings().ignore, prof), use)
                 if indexer.lang_of(f, m, tmp)]
    except (OSError, RuntimeError) as e:
        return {"error": f"cannot list {root}: {e}"}
    langs: dict[str, int] = {}
    for f in files:
        lg = indexer.lang_of(f, m, tmp) or "?"
        langs[lg] = langs.get(lg, 0) + 1
    sg = profiles.suggest(root)
    return {"root": str(root), "name": name, "profile": prof.name if prof is not None else "", "dirs": use,
            "folders": sg["all"], "files": len(files), "langs": dict(sorted(langs.items(), key=lambda x: -x[1])[:6])}


_BROWSE = threading.Lock()
_BROWSE_PY = r"""
import sys, tkinter as tk
from tkinter import filedialog
w = tk.Tk(); w.withdraw(); w.attributes("-topmost", True)
if sys.argv[2:] == ["file"]:
    print(filedialog.askopenfilename(parent=w, initialdir=sys.argv[1] or None, title="Import an index: pick the file",
                                     filetypes=[("nncq index export", "*.nncqindex"), ("all files", "*.*")]) or "")
else:
    print(filedialog.askdirectory(parent=w, initialdir=sys.argv[1] or None, mustexist=True,
                                  title="Add a codebase: pick its root folder") or "")
"""


def browse(start: str = "", kind: str = "folder") -> dict:
    """Add a codebase's (and Import's) Browse: the OS folder or file dialog on this machine (the page can't read
    local paths). A child process, since Tk wants its own main thread; {"path": ""} when cancelled."""
    import subprocess
    what = "file" if kind == "file" else "folder"
    if not _BROWSE.acquire(blocking=False):
        return {"error": f"a {what} dialog is already open"}
    try:
        p = Path(os.path.expandvars(start.strip().strip("\"'"))).expanduser() if start.strip() else (
            share.exports_dir() if what == "file" else Path.home())
        while not p.is_dir() and p != p.parent:
            p = p.parent
        r = subprocess.run([sys.executable, "-c", _BROWSE_PY, str(p) if p.is_dir() else "", what], capture_output=True,
                           text=True, timeout=900, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode:
            return {"error": f"no {what} dialog here: type the {what} instead"}
        out = r.stdout.strip()
        return {"path": str(Path(out)) if out else ""}
    except (OSError, subprocess.TimeoutExpired):
        return {"error": f"no {what} dialog here: type the {what} instead"}
    finally:
        _BROWSE.release()


def export_repo(repo: str = "", parts: str = "", out: str = "") -> dict:
    """export_index, and the dashboard's Export."""
    if repos.locked():
        return {"error": repos.DEMO_READ_ONLY}
    try:
        r = _repo(repo)
        dest = os.path.expanduser(os.path.expandvars(out.strip().strip("\"'"))) if out.strip() else None
        return share.export(r, parts, dest, log=_log)
    except (ValueError, KeyError, OSError) as e:
        return {"error": str(e).strip("'\"")}


def import_check(file: str, path: str = "", name: str = "") -> dict:
    """The Import dialog's precheck (and import_index check=true): nothing is written."""
    try:
        return share.check(file, path, name)
    except (ValueError, OSError, RuntimeError) as e:
        return {"error": str(e)}


def import_repo(file: str, path: str = "", name: str = "", overwrite: bool = False) -> dict:
    """import_index, and the dashboard's Import: precheck now, then unpack and catch up in the background."""
    if repos.locked():
        return {"error": repos.DEMO_READ_ONLY}
    if (o := _not_owner()) is not None:
        return o
    chk = import_check(file, path, name)
    if chk.get("error"):
        return chk
    if chk["has_index"] and not overwrite:
        return {**chk, "error": f"'{chk['name']}' already has an index: pass overwrite=true to replace it"}

    def go(log):
        res = share.import_(file, path, name, overwrite, log=log)
        r = repos.get(res["repo"])
        _watch(r)
        log(f"embedding worker: {_ensure_worker(r)}")
        return res
    return {"repo": chk["name"], "root": chk["root"], "anchors": chk["anchors"],
            **_job(repos.Repo(chk["name"], Path(chk["root"])), "import", go)}


def _ensure_worker(r: repos.Repo) -> str:
    s = config.settings()
    if s.embed_tier <= 0:
        return "embedding disabled (NNCQ_EMBED_TIER=0)"
    if worker.paused():
        return "paused (resume with update_index mode=resume or `nncq resume`)"
    ws = worker.read_status(r)
    if ws and ws["alive"]:
        return f"running (pid {ws['pid']})"
    if not r.db.exists():
        return "no index yet"
    st = Store(r.db, cache_mb=8)
    try:
        p = worker.pending(st, s.embed_tier)
    finally:
        st.close()
    if not (p["cards_pending"] or p["full_pending"]):
        return "idle (all chunks embedded)"
    proc = sysutil.spawn([sys.executable, "-m", "nncq", *config.home_args(), "work", "--repo", r.name, "--parent", str(os.getpid())],
                         config.LOG_DIR / f"worker-{r.name}.log", detach=False)
    _workers[r.name] = proc
    _log(f"[{r.name}] embedding worker started (pid {proc.pid})")
    return f"started (pid {proc.pid})"


def _supervisor():
    while not _stop.wait(20):
        _gpu()
        for r in repos.load().values():
            try:
                _ensure_worker(r)                  # also during a build: it embeds what T0 has committed so far
                ws = worker.read_status(r)
                if ws and ws.get("alive"):         # keep the dashboard charts filled even when nobody watches
                    _sample("rate:" + r.name, ws.get("updated") or time.time(), ws.get("chunks_per_s"))
            except Exception:
                traceback.print_exc()


class _Watch:
    """watchdog observer per repo; paths are debounced and applied as one update_paths delta."""

    def __init__(self, r: repos.Repo):
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
        self.r = r
        self.exts = set(indexer.ext_map(r)) | {"." + x.glob.rsplit(".", 1)[-1].lower() for x in r.xrefs if "." in x.glob}
        self.pending: set[str] = set()
        self.last = 0.0
        self.lock = threading.Lock()
        root = os.path.normcase(str(r.root.resolve())) + os.sep
        me = self

        class H(FileSystemEventHandler):
            def on_any_event(self, ev):
                if ev.is_directory:
                    return
                for p in (getattr(ev, "src_path", ""), getattr(ev, "dest_path", "")):
                    if not p:
                        continue
                    p = os.fsdecode(p)
                    if os.path.splitext(p)[1].lower() not in me.exts:
                        continue
                    n = os.path.normcase(p)
                    if n.startswith(root):
                        with me.lock:
                            me.pending.add(p[len(root):].replace("\\", "/"))
                            me.last = time.time()
        self.obs = Observer()
        self.obs.schedule(H(), str(r.root), recursive=True)
        self.obs.daemon = True
        self.obs.start()
        threading.Thread(target=self._loop, daemon=True, name=f"watch-{r.name}").start()

    def _loop(self):
        deb = config.settings().watch_debounce
        while True:
            time.sleep(1)
            with self.lock:
                if not self.pending or time.time() - self.last < deb:
                    continue
                batch, self.pending = sorted(self.pending), set()
            j = _jobs.get(self.r.name)
            if j and j["state"] == "running":
                with self.lock:
                    self.pending.update(batch)      # a build/sync is applying; retry after it
                continue
            try:
                st = Store(self.r.db, cache_mb=32)
                try:
                    res = indexer.update_paths(self.r, batch, st, log=lambda m: None, source="file changes")
                finally:
                    st.close()
                if res.get("changed") or res.get("removed") or res.get("data_files"):
                    answers.bump()
                    _log(f"[{self.r.name}] watcher: {len(batch)} paths -> {res}")
            except Exception:
                traceback.print_exc()


# ------------------------------------------------------------------ tools

def build(stdio: bool = False) -> FastMCP:
    s = config.settings()
    loaded = list(repos.load().values())
    mcp = FastMCP("nncq", instructions=instructions(loaded) + "\n" + uml_tools.INSTRUCTIONS, host=s.host, port=s.port, stateless_http=True,
                  json_response=True, log_level="WARNING")
    if not config.is_loopback(s.host):
        from mcp.server.transport_security import TransportSecuritySettings
        mcp.settings.transport_security = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    global _mcp
    _mcp = mcp
    paths_of_results = lambda o: [x["path"] for x in o.get("results", [])]

    @mcp.tool()
    async def ask(question: str, k: int = 8, path: str = "", lang: str = "", repo: str = "") -> dict:
        """Start here for any question about the code ("how does X work", "where is Y decided").
        Returns a compact map, not code: how the question was interpreted (terms, stems, the code's own
        vocabulary for it), what the result set covers (areas, kinds, match strength, which search channel found
        what), one line of facts per hit (signature, doc comment, meaningful calls, callers, best-matching lines,
        why it ranked) and how the hits call each other. Dig in with expand(refs) using the hits' refs.
        A question that is just one name (FramedDecoder::decode, DecodeResult, Decoder.h, net/Socket.cpp) puts the
        exact symbol or file matches first (hits marked exact), then the ranked hits.
        path: substring/glob filter on file path. lang: e.g. 'cpp,csharp'."""
        return await _run(_with, repo, lambda r, st: asker.ask(st, r.root, question, k, path, lang),
                          lambda o: [h["at"].replace(" / ", "/").rsplit(":", 1)[0] for h in o.get("hits", [])],
                          True)

    @mcp.tool()
    async def expand(refs: str, what: str = "code", repo: str = "") -> dict:
        """Dig into hits from ask. refs: comma-separated refs (c123), symbol names, or path:start-end.
        what: code (exact current lines) | context (symbol card) | callers | callees | outline (file symbols)."""
        return await _run(_with, repo, lambda r, st: asker.expand(r, st, refs, what))

    @mcp.tool()
    async def more(cursor: str) -> dict:
        """The next part of an answer that was trimmed to fit: pass a cursor from its `paged` field."""
        return await _run(lambda: answers.more(cursor))

    @mcp.tool()
    async def search_code(query: str, k: int = 10, path: str = "", lang: str = "", repo: str = "") -> dict:
        """Raw hybrid code search (keywords + meaning + reranker): whole functions/classes as code blocks.
        Prefer ask for questions; use this when you want the code text of the top matches directly.
        path: substring or glob filter on file path (e.g. 'src/net' or '*.idl'). lang: e.g. 'cpp,csharp'."""
        return await _run(_with, repo, lambda r, st: search.search(st, query, k, path, lang), paths_of_results,
                          True)

    @mcp.tool()
    async def grep_code(pattern: str, glob: str = "", fixed: bool = False, ignore_case: bool = False,
                        max_results: int = 100, repo: str = "") -> dict:
        """Exact text / regex search with ripgrep over the repo (honours .gitignore / .p4ignore). glob: e.g. '*.cpp,*.h'."""
        return await _run(lambda: search.grep_code(_repo(repo), pattern, glob, fixed, ignore_case, max_results))

    @mcp.tool()
    async def find_symbol(name: str, kind: str = "", path: str = "", repo: str = "") -> dict:
        """Where a class/function/method/etc. is defined. name: short or qualified (ns::Foo::bar, pkg.Module.Class).
        kind: optional filter, e.g. 'class,struct' or 'type' or 'method'."""
        return await _run(_with, repo, lambda r, st: search.find_symbol(st, name, kind, path))

    @mcp.tool()
    async def file_outline(path: str, repo: str = "") -> dict:
        """The symbols in a file with line ranges and signatures, without reading the file. Path suffix is enough."""
        return await _run(_with, repo, lambda r, st: search.file_outline(st, path))

    @mcp.tool()
    async def find_references(name: str, path: str = "", limit: int = 80, repo: str = "") -> dict:
        """Every line mentioning an identifier (exact word), plus call-site and subclass counts."""
        return await _run(_with, repo, lambda r, st: search.find_references(st, name, path, limit))

    @mcp.tool()
    async def read_code(path: str, start: int = 1, end: int = 0, repo: str = "") -> dict:
        """Exact lines from disk (numbered). end=0 means to end of file (max 400 lines per call)."""
        return await _run(lambda: search.read_code(_repo(repo), path, start, end))

    @mcp.tool()
    async def symbol_context(name: str, path: str = "", repo: str = "") -> dict:
        """One-call card for a symbol: definition, bases/derived/members (types) or callers/callees/overrides
        (functions), data types that use it (profiles with data rules), how widely it is mentioned."""
        return await _run(_with, repo, lambda r, st: graph.symbol_context(st, name, path))

    @mcp.tool()
    async def calls(name: str, path: str = "", repo: str = "") -> dict:
        """'Calls From': everything a function calls, in source order, resolved to definitions when unique."""
        return await _run(_with, repo, lambda r, st: graph.calls(st, name, path))

    @mcp.tool()
    async def called_by(name: str, path: str = "", caller_path: str = "", limit: int = 60, repo: str = "") -> dict:
        """'Calls To': every caller with file:line, ranked (same class > mentions the class > name only).
        path picks which definition (when the name is shared); caller_path keeps callers in matching files only.
        Callers are limited to the definition's language family."""
        return await _run(_with, repo, lambda r, st: graph.called_by(st, name, path, limit, caller_path))

    @mcp.tool()
    async def call_tree(name: str, direction: str = "in", depth: int = 3, path: str = "", repo: str = "") -> dict:
        """Callers (direction='in') or callees ('out') as an indented tree, N levels."""
        return await _run(_with, repo, lambda r, st: graph.call_tree(st, name, direction, depth, path=path))

    @mcp.tool()
    async def call_trace(to: str, frm: str = "", max_depth: int = 8, repo: str = "") -> dict:
        """Static 'how does execution get here': debugger-style pseudo call stacks ending in `to`, walked back to
        entry points. With frm: how two functions relate (frm reaches to, to reaches frm, or shared callers)."""
        return await _run(_with, repo, lambda r, st: graph.call_trace(st, to, frm, max_depth))

    @mcp.tool()
    async def impact(name: str, depth: int = 3, repo: str = "") -> dict:
        """Blast radius of changing a function: transitive callers summarised by folder and file."""
        return await _run(_with, repo, lambda r, st: graph.impact(st, name, depth))

    @mcp.tool()
    async def depends(name: str, direction: str = "both", depth: int = 1, limit: int = 40, mode: str = "type",
                        repo: str = "") -> dict:
        """Dependency graph around a type (mode=type; a member: its owner type) or a file (mode=include; name = path).
        Nodes + edges {from, to, kind, n, path, line}: type kinds inherits / composes / aggregates / associates /
        depends (member, parameter, return types) / instantiates / var; file kinds include / import.
        direction: out (what it depends on) | in (what depends on it) | both; depth = hops (1-3), limit = per node
        ('+N' in more_out / more_in). An edge back onto its own path is a cycle: cycle: true, not expanded; cycles = count."""
        fn = graph.file_deps if mode in ("include", "file", "import") else graph.type_deps
        return await _run(_with, repo, lambda r, st: fn(st, name, direction, max(1, min(depth, 3)), max(1, min(limit, 200))))

    @mcp.tool()
    async def type_hierarchy(name: str, repo: str = "") -> dict:
        """Base chain(s) up and derived-type tree down for a class/struct/interface (or DSL) type."""
        return await _run(_with, repo, lambda r, st: graph.type_hierarchy(st, name))

    @mcp.tool()
    async def file_context(path: str, repo: str = "") -> dict:
        """A file's outline, includes / included-by, and which files it calls into / is called from."""
        return await _run(_with, repo, lambda r, st: graph.file_context(st, path))

    @mcp.tool()
    async def hotspots(what: str = "called", under: str = "", k: int = 30, repo: str = "") -> dict:
        """Static top-N tables. what: called | derived | fanout | included | largest | uncalled.
        under: path prefix restricting where the symbols are defined."""
        return await _run(_with, repo, lambda r, st: graph.hotspots(st, what, under, k))

    if any(r.xrefs for r in loaded):     # data tools only exist when a profile declares [[xref]] rules
        @mcp.tool()
        async def data_for_code(name: str, k: int = 15, repo: str = "") -> dict:
            """Which data types / data files use this code type (naming convention Foo -> FooData and
            subclasses included)."""
            return await _run(_with, repo, lambda r, st: datarefs.data_for_code(st, name, k))

        @mcp.tool()
        async def code_for_data(file: str, k: int = 8, repo: str = "") -> dict:
            """The code that defines and implements the types a data file (or data type) uses."""
            return await _run(_with, repo, lambda r, st: datarefs.code_for_data(st, file, k))

        @mcp.tool()
        async def data_file(file: str, k: int = 25, repo: str = "") -> dict:
            """What a data file instantiates, what it references and what references it. Any path suffix."""
            return await _run(_with, repo, lambda r, st: datarefs.data_file(st, file, k))

        @mcp.tool()
        async def hot_data(k: int = 50, under: str = "", group_depth: int = 0, repo: str = "") -> dict:
            """Most-referenced data files (static inbound refs); group_depth > 0 rolls up to folders."""
            return await _run(_with, repo, lambda r, st: {"files": datarefs.hot_data(st, k, under, group_depth)})

    @mcp.tool()
    async def index_status(repo: str = "") -> dict:
        """Index freshness: files/chunks/symbols, embedding progress and ETA, running jobs, degraded areas."""
        def f():
            names = [repo] if repo else list(repos.load())
            out = {}
            for n in names:
                r = _repo(n)
                st = indexer.status(r)
                ws = worker.read_status(r)
                if ws:
                    st["embedding"] = {k: v for k, v in ws.items() if k not in ("repo",)}
                st["embedding_paused"] = worker.paused()
                j = _jobs.get(r.name)
                if j:
                    st["job"] = {"kind": j["kind"], "state": j["state"],
                                 "started": time.strftime("%H:%M:%S", time.localtime(j["started"])),
                                 "log": j["log"][-8:], **({"result": j["result"]} if "result" in j else {})}
                if r.db.exists():
                    s2 = Store(r.db, cache_mb=8)
                    try:
                        hs, _ = health.compute(s2, config.settings().embed_tier)
                    finally:
                        s2.close()
                    if hs:
                        hs.pop("_sync", None)
                        st["index_state"] = hs
                out[n] = st
            return out if not repo else out[repo]
        return await _run(f)

    _owned = _not_owner

    @mcp.tool()
    async def update_index(repo: str = "", mode: str = "delta") -> dict:
        """Bring the index up to date or control embedding. Returns immediately; poll index_status.
        mode: delta (re-index files changed on disk, e.g. after a pull or sync) | embed (start the GPU worker now) |
        pause (stop embedding, free VRAM) | resume. Never writes to the workspace."""
        def f():
            r = _repo(repo)
            if repos.locked():
                return {"error": repos.DEMO_READ_ONLY}
            if r.sample and mode in ("delta", "embed"):
                return {"error": repos.READ_ONLY}
            if mode == "pause":
                worker.set_paused(True)
                return {"paused": True, "note": "the worker finishes its batch and exits"}
            if mode not in ("delta", "embed", "resume"):
                return {"error": f"unknown mode {mode!r} (delta | embed | pause | resume)"}
            if mode == "resume":
                worker.set_paused(False)
            if (o := _owned()) is not None:
                return {**o, "paused": False} if mode == "resume" else o
            if mode == "delta":
                return _job(r, "delta", lambda log: indexer.update(r, log=log))
            return {"paused": worker.paused(), "worker": _ensure_worker(r)}
        return await _run(f)

    @mcp.tool()
    async def index_repo(path: str, name: str = "", dirs: str = "", fresh: bool = False) -> dict:
        """Register a workspace and build (or refresh) its index in the background: parsing, symbols, graph
        and the data cross-reference first (CPU, minutes), then embeddings on the GPU. Read-only on the workspace.
        A workspace with a profile (profiles/<name>) is indexed as the profile says; name it to use the profile.
        dirs: comma-separated subfolders to index for code (e.g. 'src,tools'); empty = everything."""
        return await _run(add_repo, path, name, dirs, fresh)

    @mcp.tool()
    async def export_index(repo: str = "", parts: str = "", out: str = "") -> dict:
        """Experimental. Export this codebase's index for a teammate who has the same code, so they skip indexing.
        Encrypted, no source text: it opens only next to ~75% of the same files. parts (comma-separated, optional):
        cards, full (vectors), xref, uml, views, or all; the profile and the keyword + graph index always go. out:
        file or folder (default ~/Downloads). Read the result's note before sharing the file."""
        res = await _run(export_repo, repo, parts, out)
        return res if res.get("error") else {**res, "note": share.EXPERIMENTAL}

    @mcp.tool()
    async def import_index(file: str, path: str = "", name: str = "", overwrite: bool = False,
                           check: bool = False) -> dict:
        """Import an exported index (.nncqindex) into a codebase already on this machine instead of indexing it.
        path: its folder (not needed when it is registered); name: register it as. check: only report how many
        anchor files match, write nothing. overwrite: replace an existing index. Files that differ from the
        exporter's are re-parsed after the import. Runs in the background: poll index_status."""
        return await _run(import_check, file, path, name) if check else await _run(import_repo, file, path, name,
                                                                                   overwrite)

    uml_tools.register(mcp, _run, _with, _job, _owned)
    if s.public:
        for name in PUBLIC_DROP:
            mcp.remove_tool(name)
    return mcp


# ------------------------------------------------------------------ dashboard state

_gpu_cache: dict = {"at": 0.0}
_mcp: FastMCP | None = None
WEB_TOOLS = {"ask", "expand", "search_code", "grep_code", "find_symbol", "file_outline", "find_references", "read_code",
             "symbol_context", "calls", "called_by", "call_tree", "call_trace", "impact", "type_hierarchy",
             "depends", "file_context", "hotspots", "data_for_code", "code_for_data", "data_file", "hot_data"}
WEB_TOOLS |= uml_tools.WEB_TOOLS


PUBLIC_DROP = {"update_index", "index_repo", "uml_upsert", "uml_delete", "uml_build",    # writes: gone in public mode
               "export_index", "import_index"}


async def web_tool(name: str, args: dict) -> dict:
    """The dashboard's search / symbol pages call the same (read-only) MCP tools agents use."""
    if name not in WEB_TOOLS or _mcp is None or (name in PUBLIC_DROP and config.settings().public):
        return {"error": f"not available from the web page: {name}"}
    tok = _from_web.set(True)
    try:
        return await _mcp._tool_manager.call_tool(name, args)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        _from_web.reset(tok)
_repo_cache: dict[str, tuple[float, dict]] = {}
_LIVE_N = 600                                     # ~15 min of live samples at the page's poll rate
_hist: dict[str, collections.deque] = {}          # rolling series for the dashboard charts: [(t, value), ...]
HIST_KEEP_S = 7 * 86400
_hist_min: dict[str, list] = {}                   # key -> [minute, sum, count] being averaged
_hist_long: dict[str, collections.deque] = {}     # key -> per-minute averages [(t, v)], up to HIST_KEEP_S
_hist_lock = threading.Lock()
_hist_loaded = False


def _hist_file() -> Path:
    """Charts survive restarts: samples are averaged per minute into a small CSV (t,key,value), reloaded at start."""
    return config.DATA_DIR / "history.csv"


def _long(key: str) -> collections.deque:
    return _hist_long.setdefault(key, collections.deque(maxlen=HIST_KEEP_S // 60))


def _hist_buckets(win_s: int = 86400, n: int = 240) -> dict[str, list]:
    """Per-minute history (plus the minute in progress) averaged into n buckets over the last win_s."""
    now = time.time()
    w = win_s / n
    out = {}
    with _hist_lock:
        for key, d in _hist_long.items():
            pts = [p for p in d if p[0] >= now - win_s]
            m = _hist_min.get(key)
            if m and m[2]:
                pts.append((m[0] * 60 + 30, m[1] / m[2]))
            b: dict[int, list] = {}
            for t, v in pts:
                s = b.setdefault(int((t - (now - win_s)) // w), [0.0, 0])
                s[0] += v
                s[1] += 1
            if b:
                out[key] = [(round(now - win_s + (i + .5) * w), round(s / c, 2)) for i, (s, c) in sorted(b.items())]
    return out


def _hist_load() -> None:
    """Seed the charts with the saved per-minute averages and drop rows older than HIST_KEEP_S."""
    global _hist_loaded
    with _hist_lock:
        if _hist_loaded:
            return
        _hist_loaded = True
        try:
            rows = _hist_file().read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        cut, keep = time.time() - HIST_KEEP_S, []
        for line in rows:
            try:
                t, key, v = line.split(",", 2)
                t, v = float(t), float(v)
            except ValueError:
                continue
            if t >= cut:
                keep.append(line)
                _long(key).append((t, v))
        for key, d in _hist_long.items():            # low-fi seed so the short charts show the time before a restart
            live = _hist.setdefault(key, collections.deque(maxlen=_LIVE_N))
            for p in d:
                if p[0] >= time.time() - 1800:
                    live.append(p)
        if len(keep) < len(rows):
            tmp = _hist_file().with_suffix(".tmp")
            tmp.write_text("".join(x + "\n" for x in keep), encoding="utf-8", newline="\n")
            os.replace(tmp, _hist_file())


def _sample(key: str, t: float, v) -> None:
    if not _hist_loaded:
        _hist_load()
    d = _hist.setdefault(key, collections.deque(maxlen=_LIVE_N))
    if v is None or (d and d[-1][0] >= t):
        return
    d.append((round(t, 1), v))
    minute = int(t // 60)
    with _hist_lock:
        m = _hist_min.get(key)
        if m and m[0] != minute and m[2]:
            avg = float(f"{m[1] / m[2]:.4g}")
            _long(key).append((m[0] * 60 + 30, avg))
            try:
                with open(_hist_file(), "a", encoding="utf-8", newline="\n") as f:
                    f.write(f"{m[0] * 60 + 30},{key},{avg:g}\n")
            except OSError:
                pass
        if not m or m[0] != minute:
            _hist_min[key] = m = [minute, 0.0, 0]
        m[1] += float(v)
        m[2] += 1


def _owner_desc() -> str:
    try:
        s = json.loads(config.SERVER_FILE.read_text(encoding="utf-8"))
        return f"pid {s['pid']}, {s.get('mode', 'http')}, dashboard {s.get('dashboard', '')}"
    except (OSError, ValueError, KeyError):
        return "it holds port %d" % config.settings().port


def _holder(port: int) -> str:
    """Who holds the port: another nncq answers /health with its pid and mode; anything else is some other program."""
    h = _health_of(port)
    if h:
        return f"another nncq (pid {h['pid']}, {h['mode']}, dashboard http://127.0.0.1:{port}/)"
    return "another program, not nncq"


def _gpu() -> dict:
    if time.time() - _gpu_cache["at"] > 3:
        _gpu_cache.update(sysutil.gpu_info() or {}, at=time.time())
        g = _gpu_cache
        if g.get("mem_total"):
            _sample("gpu_util", g["at"], g.get("util"))
            _sample("gpu_mem", g["at"], round(g["mem_used"] / g["mem_total"] * 100, 1))
    return {k: v for k, v in _gpu_cache.items() if k != "at"}


def _repo_snapshot(r: repos.Repo) -> dict:
    """Index counts are cached briefly (they scan big tables); worker/job state is always fresh."""
    hit = _repo_cache.get(r.name)
    busy = (_jobs.get(r.name) or {}).get("state") == "running"
    if not hit or time.time() - hit[0] > (5 if busy else 15):
        st = indexer.status(r)
        if r.db.exists():
            s2 = Store(r.db, cache_mb=8)
            try:
                st["chunks_by_tier"] = {str(k): v for k, v in
                                        s2.q("SELECT tier, COUNT(*) FROM chunks GROUP BY tier")}
                hs, _ = health.compute(s2, config.settings().embed_tier)
                try:
                    st["parse"] = json.loads(s2.meta("sync") or "null")
                except ValueError:
                    st["parse"] = None
            finally:
                s2.close()
            if hs:
                hs.pop("_sync", None)
                st["index_state"] = hs
        hit = _repo_cache[r.name] = (time.time(), st)
    st = dict(hit[1])
    out = {"name": r.name, "status": st, "paused": worker.paused(), "vcs": r.vcs}
    ws = worker.read_status(r)
    if ws:
        out["embedding"] = {k: v for k, v in ws.items() if k != "repo"}
        if ws.get("alive"):
            _sample("rate:" + r.name, ws.get("updated") or time.time(), ws.get("chunks_per_s"))
        if ws.get("alive") and ws.get("total"):       # live tier split from the worker between count refreshes
            t2 = ws["total"] - ws.get("full_pending", 0)
            t1 = ws.get("full_pending", 0) - ws.get("cards_pending", 0)
            st["chunks_by_tier"] = {"1": t1, "2": t2, "0": ws.get("cards_pending", 0)}
            st["chunks"] = ws["total"]
    j = _jobs.get(r.name)
    if j:
        out["job"] = {"kind": j["kind"], "state": j["state"],
                      "started": time.strftime("%H:%M:%S", time.localtime(j["started"])), "log": j["log"][-5:]}
    w = _watchers.get(r.name)
    if w:
        out["watcher"] = {"pending": len(w.pending)}
    return out


def snapshot() -> dict:
    models = {}
    for key, label in (("embed", "embedder (queries)"), ("rerank", "reranker")):
        m = search._models.get(key)
        loaded = bool(m is not None and m.model is not None)
        models[label] = {"loaded": loaded, "device": getattr(m, "device", None) if loaded else None,
                         "last_used": getattr(m, "last_used", 0) or None,
                         "unload_in_s": max(0, m.idle - (time.time() - m.last_used)) if loaded and m.idle else None}
    proc = {}
    if "torch" in sys.modules:
        torch = sys.modules["torch"]
        try:
            if torch.cuda.is_available() and torch.cuda.is_initialized():
                proc["cuda_mb"] = round(torch.cuda.memory_reserved() / 2**20)
        except Exception:
            pass
    out_repos = []
    sp = repos.sample()
    for r in [*repos.load().values(), *([sp] if sp else [])]:
        try:
            out_repos.append(_repo_snapshot(r))
        except Exception as e:
            out_repos.append({"name": r.name, "status": {"root": str(r.root), "indexed": False}, "error": str(e)})
    if sp is not None or repos.sample_name():
        from nncq import sample
        for x in out_repos:
            if x["name"] == repos.SAMPLE:
                x.update(sample=True, ready=sample.ready() if sp is not None else True)
    return {"public": config.settings().public,
            "server": {"pid": os.getpid(), "mode": _info["mode"], "owner": _owner.is_set(),
                       "uptime_s": round(time.time() - _info["started"]), "mcp_url": _info["mcp_url"]},
            "paused": worker.paused(), "repos": out_repos, "gpu": _gpu(), "models": models, "process": proc,
            "tools": _tool_stats, "calls": [] if config.settings().public else list(_calls), "events": list(_events)[-80:],
            "history": {k: list(v) for k, v in _hist.items()}, "history_24h": _hist_buckets()}


def control(action: str, repo: str = "", args: dict | None = None) -> dict:
    if action == "readme":                    # the dashboard's README link: README.md rendered, read-only
        from nncq import readme
        return readme.page()
    if config.settings().public:
        return {"error": "read-only public demo"}
    if repos.locked():
        return {"error": repos.DEMO_READ_ONLY}
    a = args or {}
    if action in ("probe", "add"):            # the dashboard's Add a codebase
        f = probe if action == "probe" else add_repo
        return f(str(a.get("path", "")), **({"name": str(a.get("name", ""))} if action == "add" else {}),
                 dirs=str(a.get("dirs", "")))
    if action == "browse":
        return browse(str(a.get("path", "")), str(a.get("kind", "folder")))
    if action == "export":                     # the dashboard's Export / Import
        return export_repo(repo, str(a.get("parts", "")), str(a.get("out", "")))
    if action in ("icheck", "import"):
        f, p, n = str(a.get("file", "")), str(a.get("path", "")), str(a.get("name", ""))
        return import_check(f, p, n) if action == "icheck" else import_repo(f, p, n, bool(a.get("overwrite")))
    if action == "pause":
        worker.set_paused(True)
        _log("embedding paused from the dashboard")
        return {"paused": True}
    if action == "resume":
        worker.set_paused(False)
        _log("embedding resumed from the dashboard")
        if _owner.is_set():
            for r in ([repos.get(repo)] if repo else repos.load().values()):
                if r.db.exists():
                    _ensure_worker(r)
        return {"paused": False}
    return {"error": f"unknown action {action!r}"}


# ------------------------------------------------------------------ ownership, lifecycle

def _bind(host: str, port: int) -> socket.socket | None:
    """The listening socket doubles as the single-owner lock (exclusive on Windows, no SO_REUSEADDR)."""
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(fam, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    elif os.name != "nt":
        # POSIX: a port whose last owner just left (handoff) is in TIME_WAIT for a minute and bind would fail; this
        # still refuses a second listener, so the socket stays the single-owner lock. (On Windows it would not.)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(128)
    except OSError:
        sock.close()
        return None
    sock.set_inheritable(False)
    return sock


def _token_gate(app, token: str):
    if not token:
        return app
    from starlette.responses import JSONResponse

    async def gated(scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            hdr = dict(scope.get("headers") or [])
            q = scope.get("query_string", b"").decode()
            if hdr.get(b"authorization", b"").decode() != f"Bearer {token}" and f"token={token}" not in q:
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await app(scope, receive, send)
    return gated


def _health_route():
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def health_route(request):
        return JSONResponse({"ok": True, "pid": os.getpid(), "mode": _info["mode"], "owner": _owner.is_set(),
                             "repos": list(repos.load()),
                             **({} if config.settings().public else {"home": str(config.HOME.resolve())})})
    return Route("/health", health_route)


def _handoff_route():
    """Background mode only: a stdio MCP server that wants the port asks this one to leave."""
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    async def handoff(request):
        if (request.client.host if request.client else "") not in ("127.0.0.1", "::1", "localhost"):
            return JSONResponse({"error": "loopback only"}, status_code=403)
        # a custom header: a web page can't send it cross-origin without a CORS preflight, which this never answers
        if request.headers.get("x-nncq-handoff") != "1":
            return JSONResponse({"error": "missing X-NNCQ-Handoff"}, status_code=400)

        def leave():
            time.sleep(0.3)                     # let the answer go out first
            _log(f"handoff: an MCP client's nncq takes over port {config.settings().port}; exiting (pid {os.getpid()})")
            _shutdown()
            os._exit(0)
        threading.Thread(target=leave, daemon=True, name="handoff").start()
        return JSONResponse({"ok": True, "pid": os.getpid()})
    return Route("/handoff", handoff, methods=["POST"])


def _health_of(port: int) -> dict:
    """Another nncq's /health on this port, {} when there is none."""
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        with urllib.request.urlopen(req, timeout=5) as r:
            h = json.loads(r.read())
        return h if isinstance(h, dict) and "pid" in h and "mode" in h else {}
    except Exception:
        return {}


def _ask_handoff(port: int) -> bool:
    """stdio: the port is held by a background nncq (started by `nncq install`): ask it to leave. True when it agreed."""
    import urllib.request
    tok = config.settings().token
    req = urllib.request.Request(f"http://127.0.0.1:{port}/handoff", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", "X-NNCQ-Handoff": "1",
                                          **({"Authorization": f"Bearer {tok}"} if tok else {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return bool(json.loads(r.read()).get("ok"))
    except Exception:
        return False


def _uvicorn(app, sock: socket.socket) -> None:
    import uvicorn
    cfg = uvicorn.Config(app, log_level="warning", lifespan="on")      # on: /mcp's session manager
    uvicorn.Server(cfg).run(sockets=[sock])


def _web_app(handoff: bool = False):
    """Everything on the port, in every mode: MCP over HTTP at /mcp (agents of `nncq start`, and relays), /health,
    the dashboard and the Model explorer."""
    from nncq import dashboard
    from nncq.uml import web as uml_web
    app = _mcp.streamable_http_app()
    app.router.routes.extend([_health_route(), *([_handoff_route()] if handoff else []), *uml_web.routes(web_tool),
                              *dashboard.routes(snapshot, control, web_tool)])
    return app


def _lazy_dashboard(sock: socket.socket) -> None:
    """Hold the port with a bare socket; start the web app on it at the first connection (in this process)."""
    while not _stop.is_set():
        r, _, _ = select.select([sock], [], [], 1.0)
        if r:
            break
    else:
        return
    _log(f"dashboard: first request, starting web server on {_info['dashboard']} (and /mcp for relays)")
    app = _token_gate(_web_app(), config.settings().token)
    try:
        _uvicorn(app, sock)
    except Exception:
        traceback.print_exc()


def _become_owner(sock: socket.socket | None) -> None:
    s = config.settings()
    if _info.get("relay"):
        _log(f"relay: the owner is gone; taking the port over (pid {os.getpid()})")
    _owner.set()
    _info["relay"] = False
    if _info["mode"] == "stdio":
        from nncq import procs
        procs.set_role("stdio")
    host = "127.0.0.1" if s.host in ("0.0.0.0", "::") else s.host
    _info["dashboard"] = f"http://{host}:{s.port}/"
    config.SERVER_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.SERVER_FILE.write_text(json.dumps({"pid": os.getpid(), "mode": _info["mode"], "url": _info["mcp_url"],
                                              "dashboard": _info["dashboard"], "started": time.time()}),
                                  encoding="utf-8")
    for r in repos.load().values():
        if r.db.exists():
            _job(r, "catch-up", lambda log, r=r: indexer.update(r, log=log))
            _watch(r)
    try:
        from nncq import sample
        if sample.prepare():
            _log("preparing the bundled sample codebase in the background (demo/cache/logs/prepare.log)")
    except Exception:
        traceback.print_exc()
    threading.Thread(target=_supervisor, daemon=True, name="supervisor").start()
    if sock is not None:
        threading.Thread(target=_lazy_dashboard, args=(sock,), daemon=True, name="dashboard").start()
    _log(f"owner (pid {os.getpid()}, {_info['mode']}): indexing, watcher, embedding; dashboard {_info['dashboard']}")


def _claim_loop() -> None:
    """stdio: become the owner now if the port is free; relay to this install's owner while it holds it; else stand
    by. Takes over whenever the port frees up (a relay checks every 2 s)."""
    s = config.settings()
    announced = False
    while not _stop.is_set():
        if _try_own():
            return
        h = _health_of(s.port)
        if h.get("mode") in ("stdio", "http") and h.get("home") == str(config.HOME.resolve()) and h.get("owner"):
            if not _info.get("relay"):
                _info["relay"] = True
                _info["holder"] = f"pid {h['pid']}, {h['mode']}"
                from nncq import procs
                procs.set_role("relay")
                _log(f"relay: tool calls go to the owner (pid {h['pid']}, {h['mode']}) on port {s.port}; "
                     "this copy takes over if it goes away")
            _stop.wait(2)
            continue
        if _info.get("relay"):
            _info["relay"] = False
            announced = False
        if h.get("mode") == "background" and h.get("home") == str(config.HOME.resolve()) and _ask_handoff(s.port):
            _log(f"handoff: the background nncq (pid {h['pid']}) is leaving port {s.port}; taking over")
            for _ in range(60):                 # it exits within a second; give it 30 s
                if _stop.wait(0.5):
                    return
                if _try_own():
                    return
            _log(f"handoff: port {s.port} still held after 30 s")
        if not announced:
            who = _info["holder"] = _holder(s.port)
            if who.startswith("another nncq"):
                _log(f"standby: port {s.port} is held by {who}; answering queries only")
            else:
                _log(f"standby: port {s.port} is held by {who}; answering queries only, no dashboard until it frees "
                     "the port. To move nncq, set NNCQ_PORT in .env")
            announced = True
        _stop.wait(15)


_own_lock = threading.Lock()


def _try_own() -> bool:
    """Bind the port and become the owner (once; the claim loop and a relay's failed call may race to it)."""
    with _own_lock:
        if _owner.is_set():
            return True
        sock = _bind(config.settings().host, config.settings().port)
        if sock is None:
            return False
        _become_owner(sock)
        return True


class _OwnerGone(Exception):
    pass


async def _forward(name: str, args: dict):
    """A relay's tool call, answered by the owner's /mcp: the agent gets exactly what the owner returns."""
    import datetime

    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    s = config.settings()
    url = f"http://127.0.0.1:{s.port}/mcp"
    hdr = {"Authorization": f"Bearer {s.token}"} if s.token else None
    try:
        async with streamablehttp_client(url, headers=hdr, timeout=10, sse_read_timeout=1800) as (rd, wr, _):
            async with ClientSession(rd, wr) as cs:
                await cs.initialize()
                return await cs.call_tool(name, args, read_timeout_seconds=datetime.timedelta(seconds=1800))
    except Exception as e:
        h = await anyio.to_thread.run_sync(_health_of, s.port)
        if not (h.get("home") == str(config.HOME.resolve()) and h.get("owner")):
            raise _OwnerGone(str(e)) from None
        raise


def _relay(mcp: FastMCP) -> None:
    """Route tool calls to the owner while this copy is a relay; if the owner is gone, the first relay to bind the
    port owns it and answers itself (the rest relay to it); a relay that can't reach any owner for 30 s answers
    itself too."""
    from mcp import types as T
    srv = mcp._mcp_server
    local = srv.request_handlers[T.CallToolRequest]

    async def call(req):
        end = time.time() + 30
        while _info.get("relay") and not _owner.is_set() and time.time() < end:
            try:
                return T.ServerResult(await _forward(req.params.name, req.params.arguments or {}))
            except _OwnerGone as e:
                _log(f"relay: a call to the owner failed ({str(e)[:120]}): the owner is gone")
                if await anyio.to_thread.run_sync(_try_own):
                    break
                await anyio.sleep(1)            # another relay won it: relay to that one
            except Exception as e:
                traceback.print_exc()
                return T.ServerResult(T.CallToolResult(content=[T.TextContent(
                    type="text", text=f"error: relaying {req.params.name} to the nncq owner failed: "
                                      f"{type(e).__name__}: {e}")], isError=True))
        return await local(req)
    srv.request_handlers[T.CallToolRequest] = call


def _shutdown() -> None:
    _stop.set()
    from nncq import procs
    procs.unregister()                  # the exits below are os._exit: no atexit
    for name, proc in list(_workers.items()):
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
    for w in list(_watchers.values()):
        try:
            w.obs.stop()
        except Exception:
            pass
    try:
        cur = json.loads(config.SERVER_FILE.read_text(encoding="utf-8"))
        if cur.get("pid") == os.getpid():
            config.SERVER_FILE.unlink()
    except (OSError, ValueError):
        pass


# ------------------------------------------------------------------ entry points

def _child_stdin_nul() -> None:
    """Windows: a child process (the parser pool's workers, subprocesses) gets this process's standard input handle,
    under stdio MCP the client's pipe. This process always has a read pending on it, and a child's Python start-up
    (sizing up its stdin) blocks until that read completes, i.e. until the next MCP message: the pool never starts
    and an update sits at 0 files. Children get NUL instead; MCP keeps reading fd 0 (the C runtime's own handle)."""
    if os.name != "nt":
        return
    import ctypes
    import msvcrt
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetStdHandle.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    _info["nul_fd"] = fd = os.open(os.devnull, os.O_RDWR)        # stays open for the process's life
    if not k32.SetStdHandle(0xFFFFFFF6, msvcrt.get_osfhandle(fd)):          # STD_INPUT_HANDLE
        _log(f"stdin for child processes not redirected (error {ctypes.get_last_error()})")


def _serve_stdio(mcp: FastMCP) -> None:
    """MCP owns the real stdout; anything else printed (ours, libraries, C code) goes to the log file."""
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    proto = os.fdopen(os.dup(1), "wb")
    logf = open(sysutil.append_fd(config.LOG_DIR / "server.log"), "w", encoding="utf-8", buffering=1)  # shared
    os.dup2(logf.fileno(), 1)          # on Windows this also makes the log children's standard output
    sys.stdout = logf
    _log(f"--- nncq stdio MCP server, pid {os.getpid()}")
    _child_stdin_nul()
    from nncq import models
    _log(f"ML stack loaded in {models.preload():.1f}s")       # before any other thread exists: see models.preload
    _relay(mcp)
    threading.Thread(target=_claim_loop, daemon=True, name="claim").start()

    async def main():
        from mcp.server.stdio import stdio_server
        out = anyio.wrap_file(io.TextIOWrapper(proto, encoding="utf-8"))
        async with stdio_server(stdout=out) as (rd, wr):
            await mcp._mcp_server.run(rd, wr, mcp._mcp_server.create_initialization_options())
    try:
        anyio.run(main)
    finally:
        _log(f"MCP client went away: shutting down (pid {os.getpid()})")
        _shutdown()
        logf.flush()
        os._exit(0)                 # daemon threads, watchers, the web server: all gone with the process


def serve(stdio: bool = False, handoff: bool = False) -> None:
    """handoff: background mode (`nncq install` starts it): yields the port to the first stdio MCP server that asks."""
    s = config.settings()
    if not config.is_loopback(s.host) and not s.token and not s.public:
        raise SystemExit("NNCQ_TOKEN is required when NNCQ_HOST is not loopback (or NNCQ_PUBLIC=1 for a read-only demo)")
    if handoff and (stdio or not config.is_loopback(s.host) or s.public):
        raise SystemExit("--handoff is for a local HTTP server only (not --stdio, NNCQ_PUBLIC or a non-loopback host)")
    _info["mode"] = "stdio" if stdio else "background" if handoff else "http"
    from nncq import procs
    procs.register(_info["mode"])                   # `nncq stop --all`
    _info["children"] = sysutil.own_children()      # workers, parsers, rg: gone with this process, even a hard kill
    mcp = build(stdio)
    if stdio:
        _serve_stdio(mcp)
        return
    sock = _bind(s.host, s.port)
    if sock is None:
        raise SystemExit(f"port {s.port} is in use by {_holder(s.port)}. Stop that first, or set NNCQ_PORT.")
    host = "127.0.0.1" if s.host in ("0.0.0.0", "::") else s.host
    _info["mcp_url"] = f"http://{host}:{s.port}/mcp"
    from nncq import models
    models.preload()                # before any other thread exists: see models.preload
    _become_owner(None)
    app = _web_app(handoff)
    print(f"nncq MCP server on {_info['mcp_url']}, dashboard {_info['dashboard']}", flush=True)
    try:
        _uvicorn(_token_gate(app, s.token), sock)
    finally:
        _shutdown()
