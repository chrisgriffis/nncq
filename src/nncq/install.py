"""`nncq install` (install.cmd runs it once .venv exists): first-time setup, as a short questionnaire. Writes .env, puts the models in cache/models/hf (download or copy from
--seed-models), pre-fetches the tree-sitter parsers (so nothing touches the network afterwards), registers the
workspace to index as a codebase profile (profiles/<name>/profile.toml, see profiles.py) and sets up the agents on
this machine (MCP server + nncq-user skill, see agents.py). Ends by starting the server in the background (`nncq serve
--handoff`) and opening the dashboard; the first agent that starts nncq over stdio takes the port over from it.

Modes: full (default) = embeddings + reranker on an NVIDIA GPU; lite (--lite, NNCQ_MODE=lite) = no torch, no models,
no GPU: keyword search, symbol graph and data cross-reference only. An index built in lite works unchanged in full:
switch the mode, install the gpu extra, and the worker embeds what is already there."""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

from nncq import config

# (key, title, what it decides, [(value, meaning)], default). One line of context per question, no essays.
YES_NO = [("true", "yes"), ("false", "no")]
QUESTIONS = [
    ("NNCQ_MODE", "Search mode", "how nncq finds code for a question",
     [("full", "keywords + meaning (embeddings, reranker); needs an NVIDIA GPU"),
      ("lite", "keywords + symbol graph; any machine, no GPU")], "full"),
    ("NNCQ_PORT", "Port", "where the dashboard and the HTTP MCP endpoint listen (http://127.0.0.1:<port>/)",
     None, "16627"),
    ("NNCQ_EMBED_TIER", "Embedding depth", "how much code gets a meaning vector (more = better meaning search)",
     [("2", "summaries, then full code (best)"), ("1", "summaries only (faster to build)"),
      ("0", "none (keywords only)")], "2"),
    ("NNCQ_BG_WHEN", "When to embed", "when the GPU works on the index",
     [("always", "whenever there is work"), ("idle", "only while you are away from the keyboard")], "always"),
    ("NNCQ_GPU_MIN_FREE_MB", "GPU headroom", "leave the GPU alone below this much free VRAM, in MB (0 = never)",
     None, "0"),
    ("NNCQ_WATCH", "Watch for edits", "re-index files as you save them",
     [("true", "yes, keep the index current"), ("false", "no, only on `nncq update`")], "true"),
    ("NNCQ_UML", "UML / SysML model", "build class / component diagrams while indexing",
     [("true", "yes (one extra CPU pass)"), ("false", "no, later with `nncq uml init`")], "true"),
    ("NNCQ_DATA", "Data cross-reference", "link data files to code, for profiles that declare [[xref]] rules",
     YES_NO, "true"),
]
GPU_ONLY = {"NNCQ_EMBED_TIER", "NNCQ_BG_WHEN", "NNCQ_GPU_MIN_FREE_MB"}


def _interactive(yes: bool) -> bool:
    return not yes and sys.stdin.isatty()


def _question(n: int, of: int, title: str, why: str, choices: "list[tuple[str, str]] | None", dv: str,
        check=None) -> str:
    """One questionnaire item: '[n/of] Title', what it decides, numbered choices; Enter keeps the default.
    Accepts a choice's number or its value."""
    print(f"\n  [{n}/{of}] {title}: {why}")
    if choices:
        w = max(len(v) for v, _ in choices)
        for k, (v, meaning) in enumerate(choices, 1):
            print(f"        {k}) {v.ljust(w)}  {meaning}" + ("   <- default" if v == dv else ""))
    while True:
        a = input(f"      [{dv}]: ").strip()
        if not a:
            return dv
        if choices:
            vals = [v for v, _ in choices]
            if a.isdigit() and 1 <= int(a) <= len(vals):
                return vals[int(a) - 1]
            if a.lower() in vals:
                return a.lower()
            yn = {"y": "true", "yes": "true", "n": "false", "no": "false"}
            if set(vals) == {"true", "false"} and a.lower() in yn:     # yes / no questions take y / n too
                return yn[a.lower()]
            print(f"      pick 1-{len(vals)} or one of: {', '.join(vals)}")
            continue
        why_not = check(a) if check else ""
        if not why_not:
            return a
        print(f"      {why_not}")


def _port_ok(v: str) -> str:
    return "" if v.isdigit() and 1024 <= int(v) <= 65535 else "a number from 1024 to 65535"


def _port_default(cur: str) -> str:
    """The current port, unless something that is not nncq holds it: then the next free one."""
    import socket
    import urllib.request
    p = int(cur) if cur.isdigit() else 16627
    for q in range(p, p + 50):
        with socket.socket() as sk:
            try:
                sk.bind(("127.0.0.1", q))
                return str(q)
            except OSError:
                pass
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{q}/health", timeout=2) as r:
                if "pid" in json.loads(r.read()):
                    return str(q)               # an nncq already: its port is right
        except Exception:
            pass
    return str(p)


def _uml() -> None:
    """The pinned Mermaid build for the dashboard's diagrams (the only network step for UML)."""
    from nncq.uml import vendor
    vendor.fetch()


def _set_env(key: str, val: str) -> None:
    cur = config.read_env_file()
    if cur.get(key) == val:
        return
    lines = config.ENV_FILE.read_text(encoding="utf-8").splitlines() if config.ENV_FILE.exists() else []
    lines = [ln for ln in lines if not ln.strip().startswith(key + "=")] + [f"{key}={val}"]
    config.ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_env(yes: bool, lite: bool = False, full: bool = False) -> bool:
    """Ask (or default) the settings into .env. False when an existing .env was kept as is (--yes)."""
    cur = config.read_env_file()
    if config.ENV_FILE.exists() and yes:
        print(f"== keeping {config.ENV_FILE}")
        return False
    fixed = "lite" if lite else "full" if full else ""          # install.cmd decided it (-Lite / -Full, or asked)
    if not fixed and cur.get("NNCQ_MODE") != "full":
        from nncq import sysutil
        if sysutil.gpu_info() is None:                          # no NVIDIA GPU: full mode isn't offered
            fixed = "lite"
    mode = fixed or cur.get("NNCQ_MODE", cur.get("NNCQ_PROFILE", "full"))
    talk = _interactive(yes)
    if talk:
        print("== settings: Enter keeps the default; everything can be changed later in .env")
    qs = [q for q in QUESTIONS if not (q[0] == "NNCQ_MODE" and fixed)]
    vals = {"NNCQ_MODE": mode}
    def asked(rest):                            # the GPU questions drop out once the mode is lite
        return [q for q in rest if not (q[0] in GPU_ONLY and vals.get("NNCQ_MODE") == "lite")]
    i = 0
    for qi, (k, title, why, choices, d) in enumerate(qs):
        if k in GPU_ONLY and vals.get("NNCQ_MODE") == "lite":
            continue
        of = i + len(asked(qs[qi:]))
        dv = mode if k == "NNCQ_MODE" else cur.get(k, d)
        if k == "NNCQ_PORT":
            dv = _port_default(dv)
            if dv != cur.get(k, d):
                why += f"; {cur.get(k, d)} is taken by another program"
        i += 1
        vals[k] = _question(i, of, title, why, choices, dv, _port_ok if k == "NNCQ_PORT" else None) if talk else dv
    keep = {k: v for k, v in cur.items() if k not in vals and k != "NNCQ_PROFILE"}
    lines = ["# nncq settings (see .env.example for all options)"]
    lines += [f"{k}={v}" for k, v in {**vals, **keep}.items()]
    config.ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"   wrote {config.ENV_FILE}")
    return True


def _models(seed: str) -> bool:
    from nncq import models
    miss = models.models_present()
    if not miss:
        print("== models: present")
        return True
    hub = config.HF_HOME / "hub"
    if seed:
        src = Path(seed)
        src = src / "hub" if (src / "hub").is_dir() else src
        for name in miss:
            d = "models--" + name.replace("/", "--")
            if (src / d).is_dir():
                print(f"== copying {name} from {src}")
                shutil.copytree(src / d, hub / d, dirs_exist_ok=True)
        miss = models.models_present()
        if not miss:
            return True
        print(f"   not in seed: {miss}")
    print(f"== downloading {', '.join(miss)} (~5 GB, the only network step)")
    if models.fetch() != 0:
        print("!! model download failed; re-run `nncq install` or pass --seed-models <hf cache>")
        return False
    return not models.models_present()


def _parsers() -> bool:
    from nncq.langs import AST_LANG_BY_EXT
    import tree_sitter_language_pack as tslp
    tslp.configure(tslp.PackConfig(cache_dir=str(config.TS_CACHE)))
    bad = []
    for lang in sorted(set(AST_LANG_BY_EXT.values())):
        try:
            tslp.get_parser(lang)
        except Exception as e:
            bad.append(f"{lang} ({type(e).__name__})")
    print("== parsers: " + ("ready" if not bad else f"unavailable: {', '.join(bad)} (those files use line windows)"))
    return True


def assets() -> None:
    """Install-wide, non-interactive setup shared by every home: tree-sitter parsers and the pinned Mermaid build.
    Idempotent (present = no network). nncq install runs it; so does the bundled demo (demo/run.py) on every start."""
    _parsers()
    _uml()


def _sample() -> None:
    """Build the bundled sample codebase's index in the background, early, so the dashboard's tour is ready when it
    first opens (the rest of init carries on meanwhile). Skipped with --no-sample; the server retries on its start."""
    from nncq import sample
    try:
        if sample.prepare():
            print(f"== sample: preparing the orbitkit index in the background (log: {sample.LOG})")
    except Exception as e:
        print(f"!! sample: not prepared ({type(e).__name__}: {e}); the server retries when it starts")


def _split(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def _path(s: str) -> Path | None:
    """A typed or pasted path; surrounding quotes (Explorer's "Copy as path") and whitespace are dropped."""
    s = (s or "").strip().strip("\"'").strip()
    return Path(os.path.expandvars(s)).expanduser() if s else None


def _new_root(root: Path) -> str:
    """'' if root can be a new profile's workspace, else why not."""
    from nncq import profiles
    if not root.is_dir():
        return f"not a directory: {root}"
    if profiles.nested(root):
        return f"{root} overlaps {config.ROOT}: workspaces live outside the nncq folder"
    return ""


def _ask_dir(prompt: str, check) -> Path | None:
    """Ask until check(path) passes ('') or the answer is empty (skip)."""
    while True:
        root = _path(input(prompt))
        if root is None:
            return None
        why = check(root)
        if not why:
            return root
        print(f"    {why}  (Enter skips)")


def _ask_name(dv: str) -> str:
    from nncq import profiles
    while True:
        n = input(f"  Name for it in nncq (letters, digits, _ . -) [{dv}]: ").strip() or dv
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", n):
            print("    letters, digits, _ . - only")
        elif profiles.get(n) is not None:
            print(f"    profile '{n}' exists; pick another name")
        else:
            return n


def profile_wizard(name: str, path: str, ask: bool, dirs: str | None = None) -> "object | None":
    """Link a codebase profile to its workspace on this machine, creating the profile when there is none.
    A new profile gets the workspace part (roots, markers, git remote, dirs, ignores) filled in; DSLs, extra
    extensions and [[xref]] data rules are edited in profiles/<name>/profile.toml (the template documents them)."""
    from nncq import profiles, repos
    p = profiles.get(name) if name else None
    root = _path(path)
    if p is not None:
        if root is not None:
            why = p.accepts(root)
            if why:
                print(f"!! {root} is not the '{p.name}' workspace: {why}")
                root = _ask_dir(f"  Where is the '{p.name}' workspace on this machine? [skip]: ", p.accepts) if ask else None
                if root is None:
                    return None
        elif p.root is None and ask:
            print(f"   profile '{p.name}': workspace not found on this machine (looked in {', '.join(p.roots) or 'nowhere'})")
            root = _ask_dir(f"  Where is the '{p.name}' workspace on this machine? [skip]: ", p.accepts)
        if root is not None:
            if p.root is None or p.root != root.resolve():
                profiles.add_root(p, root.resolve())
                print(f"   remembered {root.resolve()} in {p.path}")
            p = profiles.get(p.name)
        if p.root is None:
            print(f"!! profile '{p.name}': workspace not found on this machine. Pass its path "
                  f"(nncq profile new {p.name} <path>) or set NNCQ_WORKSPACE_{p.name.upper()}")
            for c in p.roots:
                print(f"     {c}: {p.accepts(profiles.candidate(c))}")
            return None
        r = repos.get(p.name)
        print(f"== workspace: profile '{p.name}' -> {r.root}" + (f" [{', '.join(r.dirs)}]" if r.dirs else ""))
        return r
    if root is not None and _new_root(root):
        print(f"!! {_new_root(root)}")
        root = None
        if not ask:
            return None
    if root is None and ask:
        root = _ask_dir("  Folder of the codebase to index (read-only; Enter = skip, add one later in the dashboard): ",
                        _new_root)
    if root is None:
        print("== codebase: none yet (add one later: dashboard -> Add a codebase, or nncq index <path>)")
        return None
    sg = profiles.suggest(root)
    name = name or repos.default_name(root)
    desc = ""
    if ask:
        name = _ask_name(name)
        desc = input("  One-line description, shown to agents (optional): ").strip()
    dv = ",".join(sg["dirs"])
    if dirs is None:
        dirs = (input(f"  Folders to index, comma-separated (* = the whole tree) [{dv or '*'}]: ").strip() or dv) if ask else dv
        dirs = "" if dirs.strip() == "*" else dirs
    ig = ",".join(f"{s}/**" for s in sg["skipped"])
    ig = (input(f"  Skip these (globs, comma-separated; - = nothing) [{ig or '-'}]: ").strip() or ig) if ask else ig
    ig = "" if ig.strip() == "-" else ig
    from nncq import vcs as vcs_mod
    vc = vcs_mod.detect(root.resolve())
    if ask:
        while True:
            a = (input(f"  Version control, to notice pulls / syncs (git / p4 / none) [{vc}]: ").strip().lower() or vc)
            if a in vcs_mod.KINDS:
                vc = a
                break
            print("    git, p4 or none")
    dst = profiles.write(name, root.resolve(), _split(dirs), _split(ig), description=desc, markers=sg["markers"],
                         remote=sg["remote"], vcs=vc)
    print(f"== profile '{name}' written: {dst}\n   workspace {root.resolve()}"
          + (f" [{dirs}]" if dirs else " (everything)") + (f", ignoring {ig}" if ig else "") + f", vcs {vc}"
          + "\n   add file types, DSLs and [[xref]] data rules there (documented in profiles/_template/profile.toml)")
    return repos.get(name)


def _pick_profile(found: dict) -> str:
    """Ask for an existing profile, 'new', or an exported profile file to import; returns the profile name or ''."""
    from nncq import profiles
    archives = sorted(profiles.archive_dir().glob("*" + profiles.ARCHIVE_EXT)) if profiles.archive_dir().is_dir() else []
    if not found and not archives:
        return ""                               # nothing to choose from: straight to a new one
    if found:
        print("== profiles: " + ", ".join(f"{n} ({p.root or 'workspace not found'})" for n, p in found.items()))
    if archives:
        print("== exported profiles you can import: " + ", ".join(str(f) for f in archives))
    dv = next((n for n, p in found.items() if p.root), "") or "new"
    while True:
        ans = input(f"  Codebase profile to use, 'new' for another codebase, or a {profiles.ARCHIVE_EXT} file a "
                    f"teammate exported [{dv}]: ").strip() or dv
        if ans == "new":
            return ""
        if ans in found:
            return ans
        f = _path(ans)
        if f is not None and (f.is_file() or ans.lower().endswith(profiles.ARCHIVE_EXT)):
            try:
                dst = profiles.import_(f)
            except (OSError, ValueError, KeyError) as e:
                print(f"    cannot import {f}: {e}")
                continue
            print(f"   imported {dst}")
            return dst.name
        print(f"    no profile '{ans}'" + (f"; choose {', '.join(found)}, " if found else "; type ")
              + f"'new' or a {profiles.ARCHIVE_EXT} file")


def _workspace(a, ask: "bool | None" = None) -> "object | None":
    """Pick, import or create the codebase profile to index (read-only: nncq never writes into the workspace).
    ask: prompt (default: when interactive)."""
    from nncq import profiles
    ask = _interactive(a.yes) if ask is None else ask
    name = a.profile or a.name
    if not name and not a.workspace:
        found = profiles.load_all()
        if ask:
            name = _pick_profile(found)
        else:
            name = next((n for n, p in found.items() if p.root), "")
    return profile_wizard(name, a.workspace, ask, a.dirs)


def main(a) -> int:
    for d in (config.DATA_DIR, config.LOG_DIR, config.TOOLS_DIR, config.HF_HOME):
        d.mkdir(parents=True, exist_ok=True)
    assets()
    if not getattr(a, "no_sample", False):
        _sample()
    full = getattr(a, "full", False) and not a.lite
    asked = _write_env(a.yes, a.lite, full)
    if a.lite:
        _set_env("NNCQ_MODE", "lite")
    elif full and not asked:       # install.cmd -Full over a lite install: the upgrade (an answer stands)
        _set_env("NNCQ_MODE", "full")
    for k, v in config.read_env_file().items():     # what was just written; the real process environment still wins
        if v and (k not in os.environ or k in config._from_files):     # (config.py), values from files don't
            os.environ[k] = v
            config._from_files.add(k)
    lite = config.settings().lite
    if lite:
        print("== mode: lite (no torch, no models, no GPU): keyword search + symbol graph + data cross-reference;"
              " install.cmd -Full adds meaning search")
        ok = True
    else:
        ok = _models(a.seed_models)
    from nncq import profiles, repos
    start_it = not getattr(a, "no_start", False)
    # the dashboard's guided tour opens first and ends at Add a codebase: with a server and the sample, the first
    # codebase is added there, not asked here (--workspace / --profile / --name still pick one for scripted installs)
    via_tour = start_it and bool(repos.sample_name()) and not (a.workspace or a.profile or a.name)
    print("\n== codebase: the code nncq indexes (read-only: nothing is written into it)")
    archives = profiles.archive_dir().is_dir() and any(profiles.archive_dir().glob("*" + profiles.ARCHIVE_EXT))
    if via_tour and not archives and not any(p.root for p in profiles.load_all().values()):
        print("   added from the dashboard: it opens with a short guided tour that ends at Add a codebase")
        r = None
    else:                                       # a profile here already, or a teammate's export to import
        r = _workspace(a, _interactive(a.yes))
    from nncq import agents
    print("\n== agents: let your AI agents query the index (registers the nncq MCP server + a short skill)")
    targets = [t for t in (a.agents or "").split(",") if t.strip()] or (["copilot"] if a.copilot else None)
    agents.run(targets, ask=_interactive(a.yes))
    index = r is not None and not r.db.exists() and (a.index or (_interactive(a.yes) and input(
        f"  Index {r.name} now? It runs in the background; progress on the dashboard [Y/n]: ").strip().lower()
        in ("", "y", "yes")))
    if not start_it:
        if index:
            from nncq import cli
            cli.main(["index", "--name", r.name])
        _next(None)
        return 0 if ok else 1
    url = start(r if index else None)
    if url and _interactive(a.yes) and not getattr(a, "no_browser", False):
        import webbrowser
        # ?tour=1: the tour plays even where this browser finished it before (an earlier install, the same port)
        webbrowser.open(url + ("?tour=1" if via_tour and r is None else ""))
    _next(url)
    return 0 if ok else 1


def _api(url: str, path: str, body: "dict | None" = None, timeout: float = 10) -> dict:
    import urllib.request
    tok = config.settings().token
    req = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(),
                                 method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {tok}"} if tok else {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def start(r=None) -> str:
    """The server in the background (`nncq serve --handoff`), unless an nncq already holds the port (an agent's, or
    `nncq start`); then r is indexed there. Returns the dashboard URL; '' when no server came up (r is then indexed
    here, in the foreground)."""
    import time
    from nncq import cli, sysutil
    url = f"http://127.0.0.1:{config.settings().port}/"
    print("\n== server: keeps the dashboard and the index up; the first agent that starts nncq takes it over")
    s = cli._server()
    if s:
        print(f"   already running ({s.get('mode', 'http')}, pid {s['pid']})")
    else:
        home = str(config.HOME.resolve())
        p = sysutil.spawn([sys.executable, "-m", "nncq", *config.home_args(), "serve", "--handoff"],
                          config.LOG_DIR / "server.log", detach=True)
        h: dict = {}
        for _ in range(240):                    # full mode loads torch first: allow 2 min
            if p.poll() is not None:            # it left (port taken): whatever answers there is not ours
                h = {}
                break
            try:
                h = _api(url, "health", timeout=2)
                if h.get("pid") and h.get("home") == home:
                    break
                h = {}                          # another install's nncq on this port: wait for ours (or its exit)
            except Exception:
                pass
            time.sleep(0.5)
        if not h.get("pid"):
            print(f"!! the server did not start (log: {config.LOG_DIR / 'server.log'}); is port "
                  f"{config.settings().port} taken? Set NNCQ_PORT in {config.ENV_FILE}, then .\\nncq start")
            if r is not None:
                cli.main(["index", "--name", r.name])
            return ""
        print(f"   started in the background (pid {h['pid']}); log: {config.LOG_DIR / 'server.log'}")
    if r is not None:
        try:
            j = _api(url, "api/add", {"path": str(r.root), "name": r.name})
        except Exception as e:
            j = {"error": f"{type(e).__name__}: {e}"}
        if j.get("error"):
            print(f"!! the server could not index {r.name} ({j['error']}); indexing here instead")
            cli.main(["index", "--name", r.name])
        else:
            print(f"   indexing {r.name} in the background")
    return url


def _next(url: "str | None") -> None:
    print("\n== done")
    if url:
        print(f"   Dashboard   {url}   (running now; more codebases: its codebase picker -> Add a codebase)")
    else:
        print(f"   Dashboard   http://127.0.0.1:{config.settings().port}/   once a server runs "
              "(.\\nncq start, or start your agent)")
    print("   Agents      start Copilot / Claude Code as usual: they run nncq themselves"
          f"\n   Later       {config.ROOT / 'nncq.cmd'} status | stop | index <path> | agents | mcp-config")
