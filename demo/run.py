"""Run the bundled demo: index demo/orbitkit, seed the model once, serve it read-only, open the dashboard.

    demo\\demo.cmd            Windows: double-click (first run sets up ..\\.venv)
    demo/demo.sh             Linux / macOS
    python demo/run.py [--fresh] [--no-seed] [--no-browser] [--prepare]

Before indexing it runs the asset step of `nncq install` (tree-sitter parsers, the pinned sha256-verified Mermaid build
for the dashboard's diagrams), which only touches the network when they are missing.

demo/ is an nncq home of its own: every nncq command below runs with `--home demo`, so the profile
(demo/profiles/orbitkit), settings (demo/.env: lite mode, port 16628), index and logs (demo/cache) all stay in this
folder and never touch the main install's profiles or indexes. Ctrl+C, or closing the window, stops the server.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = "orbitkit"
# dashboard state to open on: Model explorer on the class view of python/orbitkit_tools/frames.py, Symbol explorer on
# DecodeResult in Decoder.h, the guided tour's question in the ask box, symbol tab, panes synced (the default)
START = ("#m=%2Fuml%2Fview%2Fview%253Aclass%253A*%257Cpath%253Dpython%252Forbitkit_tools%252Fframes.py"
         "&s=orbitkit%3A%3Atelemetry%3A%3ADecodeResult"
         "&p=libs%2Ftelemetry%2Finclude%2Forbitkit%2Ftelemetry%2FDecoder.h&q=where+are+frames+with+a+bad+CRC+dropped&v=sym")


def nncq(*args: str) -> list[str]:
    return [sys.executable, "-m", "nncq", "--home", str(HERE), *args]


def health(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url + "health", timeout=2) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fresh", action="store_true", help="re-parse everything and seed the model again")
    ap.add_argument("--no-seed", action="store_true", help="skip the generated diagrams / agent-made items")
    ap.add_argument("--no-browser", action="store_true", help="don't open the dashboard")
    ap.add_argument("--prepare", action="store_true", help="index and seed, then stop (container image build)")
    a = ap.parse_args()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))      # killed: still stop the server (finally below)
    from nncq import config
    config.use_home(HERE)
    url = f"http://127.0.0.1:{config.settings().port}/"
    lock = config.DATA_DIR / REPO / "preparing"     # other homes show the sample once this is gone (nncq.sample)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(str(os.getpid()), encoding="utf-8")
    try:
        return run(a, url, config)
    finally:
        lock.unlink(missing_ok=True)


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve(url: str, **env: str) -> subprocess.Popen | None:
    """nncq serve, once it answers on url; None when it exits or doesn't answer within 60 s."""
    srv = subprocess.Popen(nncq("serve"), env={**os.environ, **env})
    for _ in range(120):
        if health(url):
            return srv
        if srv.poll() is not None:
            print("!! server exited; see the messages above")
            return None
        time.sleep(0.5)
    print("!! server did not answer within 60 s")
    stop(srv)
    return None


def stop(srv: subprocess.Popen) -> None:
    if srv.poll() is None:
        srv.terminate()
        try:
            srv.wait(10)
        except subprocess.TimeoutExpired:
            srv.kill()


def run(a, url: str, config) -> int:
    lock = config.DATA_DIR / REPO / "preparing"
    h = None if a.prepare else health(url)
    if h and REPO in h.get("repos", []):
        print(f"== demo already running: {url}")
        if not a.no_browser:
            webbrowser.open(url + START)
        return 0

    from nncq import install
    install.assets()           # parsers + pinned Mermaid build (what `nncq install` fetches); no-op once present
    print(f"== indexing {HERE / REPO}")
    if subprocess.call(nncq("index", "--name", REPO, "--no-embed", *(["--fresh"] if a.fresh else []))):
        return 1

    # The demo serves read-only (nncq.repos.locked): the model is seeded through a server of its own, on any free
    # port, the only one allowed to write (NNCQ_DEMO_SEED). A demo already running keeps its port.
    marker = config.DATA_DIR / REPO / "demo-seeded"
    if not a.no_seed and (a.fresh or not marker.exists()):
        print("== seeding the model (generated diagrams, one agent-made view and composition)")
        port = free_port()
        seeder = serve(f"http://127.0.0.1:{port}/", NNCQ_PORT=str(port), NNCQ_DEMO_SEED="1")
        if seeder is None:
            return 1
        try:
            import seed_model
            if asyncio.run(seed_model.main(f"http://127.0.0.1:{port}/mcp", config.CACHE / "seed-out")) == 0:
                marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        finally:
            stop(seeder)
    lock.unlink(missing_ok=True)
    if a.prepare:
        return 0

    os.environ.setdefault("NNCQ_START", START)     # a bare URL opens the tour too (the hosted demo)
    print(f"== starting the demo server on {url}  (Ctrl+C stops it)")
    srv = serve(url)
    if srv is None:
        return 1
    try:
        print(f"== demo ready: {url}{START}")
        if not a.no_browser:
            webbrowser.open(url + START)
        return srv.wait()
    except KeyboardInterrupt:
        return 0
    finally:
        stop(srv)


if __name__ == "__main__":
    raise SystemExit(main())
