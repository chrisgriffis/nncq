"""This install's running nncq processes: each long-running one (server in any mode, relay, embedding worker, the
sample's preparation) registers itself in cache/run/<pid>.json under the install folder, whatever home it serves.
`nncq stop --all` stops exactly these, never another install's (a second clone, another user's) or an unrelated
process that reused a pid: an entry counts only while its pid runs with the start time it registered."""
from __future__ import annotations

import atexit
import json
import os
import sys
import time
from pathlib import Path

from nncq import config, sysutil

ROOT = Path(os.environ.get("NNCQ_PROCS_ROOT") or config.ROOT)     # the install folder; NNCQ_PROCS_ROOT: tests only
RUN_DIR = ROOT / "cache" / "run"


def _file(pid: int) -> Path:
    return RUN_DIR / f"{pid}.json"


def register(role: str) -> None:
    """This process, until it exits (a hard kill leaves the file; list() drops it once the pid is gone or reused)."""
    pid = os.getpid()
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        _file(pid).write_text(json.dumps({"pid": pid, "start": sysutil.proc_start(pid), "role": role,
                                          "home": str(config.HOME.resolve()), "since": time.time(),
                                          "cmd": " ".join(sys.argv[1:])[:300]}), encoding="utf-8")
    except OSError:
        return
    atexit.register(unregister)


def set_role(role: str) -> None:
    """A relay that took over the port is the server now."""
    f = _file(os.getpid())
    try:
        e = json.loads(f.read_text(encoding="utf-8"))
        e["role"] = role
        f.write_text(json.dumps(e), encoding="utf-8")
    except (OSError, ValueError):
        pass


def unregister() -> None:
    try:
        _file(os.getpid()).unlink()
    except OSError:
        pass


def running() -> list[dict]:
    """The registered processes still running (stale entries are removed)."""
    out = []
    for f in sorted(RUN_DIR.glob("*.json")) if RUN_DIR.is_dir() else []:
        try:
            e = json.loads(f.read_text(encoding="utf-8"))
            pid = int(e["pid"])
        except (OSError, ValueError, KeyError, TypeError):
            f.unlink(missing_ok=True)
            continue
        if pid == os.getpid():
            continue
        cur = sysutil.proc_start(pid)
        if not cur or (e.get("start") and cur != e["start"]):
            f.unlink(missing_ok=True)
            continue
        out.append(e)
    return out


def strays(known: set[int] | None = None) -> list[dict]:
    """Processes running an executable from inside this install folder that did not register (an nncq from before
    the registry; on Windows the nncq.exe and venv launchers above each Python, a tool unpacked under cache/): what
    keeps the folder from being deleted. Never this process or the ones above it (the command running now)."""
    ps = sysutil.processes()
    mine = sysutil.ancestors(ps)
    root = os.path.normcase(str(ROOT.resolve())) + os.sep
    return [{"pid": pid, "start": sysutil.proc_start(pid), "role": "unregistered", "home": "", "cmd": exe,
             "since": time.time()}
            for pid, _, exe in ps
            if exe and pid not in mine and pid not in (known or set())
            and os.path.normcase(os.path.abspath(exe)).startswith(root)]


ORDER = {"unregistered": 0, "relay": 0, "stdio": 1, "http": 1, "background": 1, "demo": 2, "prepare": 2, "worker": 3}


def stop_all(dry_run: bool = False, log=print) -> int:
    """Stop every running process of this install (relays first, so none takes the port over from a stopped server).
    Returns how many were (or, with dry_run, would be) stopped."""
    reg = running()
    ps = sorted(reg + strays({e["pid"] for e in reg}), key=lambda e: ORDER.get(e.get("role", ""), 9))
    if not ps:
        log("no nncq process of this install is running")
        return 0
    for e in ps:
        age = time.time() - e.get("since", time.time())
        log(f"{'would stop' if dry_run else 'stopping'}  pid {e['pid']:<7} {e.get('role', '?'):<12} "
            + (f"up {_age(age):<6} home {e.get('home', '?')}  ({e.get('cmd', '')})" if e.get("home")
               else f"runs {e.get('cmd', '')}"))
    if dry_run:
        return len(ps)
    for e in ps:
        sysutil.kill(int(e["pid"]))
    end = time.time() + 10
    left = ps
    while left and time.time() < end:
        time.sleep(0.3)
        left = [e for e in left if sysutil.proc_start(int(e["pid"])) == e.get("start")]
    for e in left:                              # POSIX: SIGTERM ignored or slow (a GPU batch): SIGKILL
        sysutil.kill(int(e["pid"]), hard=True)
    for e in ps:
        _file(int(e["pid"])).unlink(missing_ok=True)
    log(f"stopped {len(ps)} process{'es' if len(ps) != 1 else ''}" + (f" ({len(left)} forcibly)" if left else ""))
    return len(ps)


def _age(s: float) -> str:
    return f"{s:.0f}s" if s < 120 else f"{s / 60:.0f}m" if s < 7200 else f"{s / 3600:.0f}h"
