"""The bundled sample codebase (demo/orbitkit, a fictional ground-station toolkit) for the guided tour.

Every home shows it read-only on the demo home's index (repos.sample). demo/run.py --prepare builds that index and
seeds its model; `nncq install` starts it in the background right after the parsers are in place, and the server that
owns the dashboard starts it too when the sample is still missing (an install that predates it). It runs quietly:
no window, output in demo/cache/logs/prepare.log.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

from nncq import config, repos, sysutil

LOCK_S = 600            # a prepare run that has not finished in this long is taken as dead
LOG = config.DEMO / "cache" / "logs" / "prepare.log"


def _db_dir() -> Path:
    return config.DEMO / "cache" / "db" / repos.SAMPLE


def lock_file() -> Path:
    """Written by demo/run.py while it indexes and seeds (its mtime is the start)."""
    return _db_dir() / "preparing"


def preparing() -> bool:
    try:
        return time.time() - lock_file().stat().st_mtime < LOCK_S
    except OSError:
        return False


def ready() -> bool:
    return (_db_dir() / "index.db").is_file() and not preparing()


def prepare() -> bool:
    """Start demo/run.py --prepare in the background unless the sample is ready, being prepared, or not needed here.
    True when started."""
    if config.HOME.resolve() == config.DEMO.resolve() or not (config.DEMO / repos.SAMPLE).is_dir():
        return False
    if (_db_dir() / "demo-seeded").is_file() or preparing():
        return False
    log = LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("NNCQ_")}    # demo/.env, not this home's settings
    kw: dict = {"start_new_session": True}
    if os.name == "nt":
        kw = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} preparing the sample codebase\n")
        f.flush()
        lock_file().parent.mkdir(parents=True, exist_ok=True)
        lock_file().write_text(str(os.getpid()), encoding="utf-8")      # run.py rewrites it, and removes it when done
        cmd = [sys.executable, str(config.DEMO / "run.py"), "--prepare", "--no-browser"]
        try:
            try:                # Windows: out of the server's job (sysutil.own_children): it finishes on its own
                subprocess.Popen(cmd, cwd=config.DEMO, env=env, stdin=subprocess.DEVNULL, stdout=f,
                                 stderr=subprocess.STDOUT, **({**kw, "creationflags": kw["creationflags"] |
                                                               sysutil.BREAKAWAY} if os.name == "nt" else kw))
            except OSError:     # an outer job that forbids breakaway: it goes with the server, the next one retries
                if os.name != "nt":
                    raise
                subprocess.Popen(cmd, cwd=config.DEMO, env=env, stdin=subprocess.DEVNULL, stdout=f,
                                 stderr=subprocess.STDOUT, **kw)
        except OSError as e:
            f.write(f"!! could not start: {e}\n")
            lock_file().unlink(missing_ok=True)
            return False
    return True
