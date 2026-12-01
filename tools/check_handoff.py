"""Handoff check: the server `nncq install` leaves running (`nncq serve --handoff`) must give the port to the first agent
that starts nncq over stdio, and that copy must serve the dashboard.

    python tools/check_handoff.py [--home DIR] [--start]

--start launches the background server itself (otherwise one must already be running on NNCQ_PORT / .env's port).
Exit code 0 when: a background server answers, an MCP stdio client gets the tools, the dashboard then reports the
stdio owner, and the background server has exited."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def health(port: int) -> dict:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": str(e)}


def until(f, timeout: float):
    end = time.time() + timeout
    while time.time() < end:
        v = f()
        if v:
            return v
        time.sleep(0.5)
    return None


async def agent(home: list[str], port: int) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    out: dict = {}
    params = StdioServerParameters(command=sys.executable, args=["-m", "nncq", *home, "serve", "--stdio"],
                                   env=dict(os.environ))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            out["tools"] = len((await s.list_tools()).tools)
            out["health"] = until(lambda: (h := health(port)).get("mode") == "stdio" and h, 40) or health(port)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", default="")
    ap.add_argument("--start", action="store_true")
    a = ap.parse_args()
    home = ["--home", a.home] if a.home else []
    sys.path.insert(0, str(ROOT / "src"))
    from nncq import config
    if a.home:
        config.use_home(Path(a.home))
    port = config.settings().port
    bg = None
    if a.start:
        bg = subprocess.Popen([sys.executable, "-m", "nncq", *home, "serve", "--handoff"], stdin=subprocess.DEVNULL)
    fails = []
    try:
        h = until(lambda: (x := health(port)).get("pid") and x, 120) or {}
        print("before:", h)
        if h.get("mode") != "background":
            fails.append(f"no background server on port {port}: {h}")
            return 1
        pid = h["pid"]
        r = asyncio.run(agent(home, port))
        print("agent:", r)
        if not r.get("tools"):
            fails.append("the MCP client got no tools")
        if (r.get("health") or {}).get("mode") != "stdio" or r["health"].get("pid") == pid:
            fails.append(f"the agent's copy did not take the port over: {r.get('health')}")
        gone = until(lambda: health(port).get("pid") != pid, 20)
        if not gone:
            fails.append(f"the background server (pid {pid}) is still answering")
        return 1 if fails else 0
    finally:
        if bg is not None and bg.poll() is None:
            bg.kill()
        for f in fails:
            print("FAIL:", f)
        print("handoff:", "FAIL" if fails else "ok")


if __name__ == "__main__":
    sys.exit(main())
