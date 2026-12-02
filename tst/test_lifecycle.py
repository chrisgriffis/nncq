"""Process lifecycle: relays (one owner loads the models, other agents' copies forward to it and the first of them
takes over when it dies), `nncq stop --all` (this install's processes only) and children that die with a killed
parent."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from nncq import sysutil


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(port: int, path: str) -> dict:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
            return json.loads(r.read())
    except Exception:
        return {}


def _until(f, timeout: float = 60):
    end = time.time() + timeout
    while time.time() < end:
        v = f()
        if v:
            return v
        time.sleep(0.3)
    return None


def _hard_kill(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.call(["taskkill", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        os.kill(pid, signal.SIGKILL)


@pytest.fixture
def env(tmp_path):
    port = _free_port()
    (tmp_path / ".env").write_text(f"NNCQ_PORT={port}\nNNCQ_MODE=lite\nNNCQ_WATCH=false\n", encoding="utf-8")
    e = {k: v for k, v in os.environ.items() if not k.startswith("NNCQ_")}
    e["NNCQ_PROCS_ROOT"] = str(tmp_path / "install")   # never the real install's registry or processes
    return tmp_path, port, e


def _serve(home, e, *args, stdin=subprocess.DEVNULL):
    return subprocess.Popen([sys.executable, "-m", "nncq", "--home", str(home), "serve", *args], env=e, stdin=stdin,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_a_second_agents_copy_relays_to_the_owner_and_takes_over_when_it_is_killed(env):
    home, port, e = env
    owner = _serve(home, e, "--stdio", stdin=subprocess.PIPE)       # an agent's copy: stdin stays open
    try:
        h = _until(lambda: (x := _get(port, "/health")).get("owner") and x)
        assert h and h["mode"] == "stdio"

        async def agent():
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            p = StdioServerParameters(command=sys.executable, args=["-m", "nncq", "--home", str(home), "serve", "--stdio"],
                                      env=e)
            async with stdio_client(p) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    log = home / "cache" / "logs" / "server.log"
                    assert await asyncio.to_thread(_until, lambda: "relay: tool calls go to the owner" in
                                                   log.read_text(encoding="utf-8"), 30), log.read_text(encoding="utf-8")
                    r1 = await s.call_tool("index_status", {})
                    assert not r1.isError
                    st = await asyncio.to_thread(_get, port, "/api/status")
                    assert st["server"]["pid"] == h["pid"] and st["tools"]["index_status"]["n"] == 1   # the owner ran it
                    _hard_kill(h["pid"])
                    r2 = await s.call_tool("index_status", {})                 # the relay takes the port over
                    assert not r2.isError, r2.content
                    h2 = await asyncio.to_thread(_until, lambda: (x := _get(port, "/health")).get("owner") and x, 30)
                    assert h2 and h2["pid"] != h["pid"] and h2["mode"] == "stdio"
                    txt = log.read_text(encoding="utf-8")
                    took = txt.find(f"relay: the owner is gone; taking the port over (pid {h2['pid']})")
                    assert 0 < txt.find("relay: tool calls go to the owner") < took, f"{h} -> {h2}; server.log:\n{txt}"
        asyncio.run(agent())
    finally:
        if owner.poll() is None:
            owner.kill()


def test_stop_all_stops_this_installs_processes_and_nothing_else(env):
    home, port, e = env
    bg = _serve(home, e, "--handoff")
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        assert _until(lambda: _get(port, "/health").get("owner"))
        run = home / "install" / "cache" / "run"
        (run / f"{other.pid}.json").write_text(json.dumps({"pid": other.pid, "start": "an earlier process",
                                                          "role": "http"}), encoding="utf-8")  # a reused pid
        cli = [sys.executable, "-m", "nncq", "--home", str(home), "stop", "--all"]
        dry = subprocess.run([*cli, "--dry-run"], env=e, capture_output=True, text=True, timeout=60)
        assert "would stop" in dry.stdout and "background" in dry.stdout and dry.stdout.count("would stop") == 1, dry.stdout
        assert _get(port, "/health").get("owner")                                     # a dry run stops nothing
        out = subprocess.run(cli, env=e, capture_output=True, text=True, timeout=60)
        assert "stopped 1 process" in out.stdout, out.stdout + out.stderr
        assert bg.wait(15) is not None and not _get(port, "/health")
        assert other.poll() is None                                                   # not ours: left alone
        assert not list(run.glob("*.json"))
    finally:
        for p in (bg, other):
            if p.poll() is None:
                p.kill()


# real pids printed by the processes themselves: on Windows a venv's python.exe is a launcher over the interpreter
CHILD = ("import os, sys, time; from nncq import sysutil; sysutil.exit_with_parent(int(sys.argv[1])); "
         "print(os.getpid(), flush=True); time.sleep(120)")
PARENT = f"""import os, subprocess, sys, time
from nncq import sysutil
sysutil.own_children()
print(os.getpid(), flush=True)
c = subprocess.Popen([sys.executable, "-c", {CHILD!r}, str(os.getpid())])
time.sleep(120)
"""


def test_children_die_with_a_hard_killed_parent():
    parent = subprocess.Popen([sys.executable, "-c", PARENT], stdout=subprocess.PIPE, text=True)
    try:
        pid, child = int(parent.stdout.readline()), int(parent.stdout.readline())
        assert sysutil.pid_alive(child)
        _hard_kill(pid)
        assert _until(lambda: not sysutil.pid_alive(child), 10), "the child outlived its killed parent"
    finally:
        if parent.poll() is None:
            parent.kill()


WRITER = """import os, sys
from pathlib import Path
from nncq import sysutil
f = open(sysutil.append_fd(Path(sys.argv[1])), "w", encoding="utf-8", buffering=1)
for i in range(3000):
    f.write(f"{sys.argv[2]} {i:05d} " + "x" * 60 + "\\n")
"""


def test_processes_sharing_a_log_lose_no_lines(tmp_path):
    """The owner, its relays and a background server all write cache/logs/server.log."""
    log = tmp_path / "server.log"
    ps = [subprocess.Popen([sys.executable, "-c", WRITER, str(log), w]) for w in ("a", "b", "c")]
    assert all(p.wait(60) == 0 for p in ps)
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 9000 and all(len(x) == 2 + 6 + 60 for x in lines)


SHOW = """import ctypes, sys
k = ctypes.windll.kernel32
k.GetConsoleWindow.restype = ctypes.c_void_p
h = k.GetConsoleWindow()
ctypes.windll.user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
open(sys.argv[1], "w").write("visible" if h and ctypes.windll.user32.IsWindowVisible(h) else "hidden")
"""


@pytest.mark.skipif(sys.platform != "win32", reason="console windows are a Windows thing")
def test_a_background_process_opens_no_console_window(tmp_path):
    """install starts the server in the background: no empty console window may appear (closing it would kill it)."""
    old = subprocess.Popen([sys.executable, "-c", SHOW, str(tmp_path / "old")], creationflags=subprocess.CREATE_NO_WINDOW
                           | subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
    old.wait(60)
    import warnings                                      # shown in the run's summary: the cause, on this machine
    warnings.warn(f"the old flags (DETACHED_PROCESS, through the venv launcher): {(tmp_path / 'old').read_text()}")
    p = sysutil.spawn([sys.executable, "-c", SHOW, str(tmp_path / "new")], tmp_path / "log.txt", detach=True)
    assert p.wait(60) == 0
    assert (tmp_path / "new").read_text() == "hidden"


def test_stop_all_also_stops_unregistered_processes_running_from_the_install_folder(tmp_path):
    """What keeps the folder from being deleted: an nncq from before the registry, the nncq.exe / venv launchers."""
    import shutil
    src = shutil.which("ping" if sys.platform == "win32" else "sleep")
    inst = tmp_path / "install"
    (inst / "bin").mkdir(parents=True)
    exe = inst / "bin" / Path(src).name
    shutil.copy2(src, exe)
    outside = subprocess.Popen([src, *(["-n", "120", "127.0.0.1"] if sys.platform == "win32" else ["120"])],
                               stdout=subprocess.DEVNULL)
    inside = subprocess.Popen([str(exe), *(["-n", "120", "127.0.0.1"] if sys.platform == "win32" else ["120"])],
                              stdout=subprocess.DEVNULL)
    e = {**os.environ, "NNCQ_PROCS_ROOT": str(inst)}
    try:
        time.sleep(0.5)
        cli = [sys.executable, "-m", "nncq", "stop", "--all"]
        dry = subprocess.run([*cli, "--dry-run"], env=e, capture_output=True, text=True, timeout=60).stdout
        assert f"pid {inside.pid} " in dry and "unregistered" in dry and f"pid {outside.pid} " not in dry, dry
        out = subprocess.run(cli, env=e, capture_output=True, text=True, timeout=60).stdout
        assert "stopped 1 process" in out, out
        assert inside.wait(15) is not None and outside.poll() is None
    finally:
        for p in (inside, outside):
            if p.poll() is None:
                p.kill()
