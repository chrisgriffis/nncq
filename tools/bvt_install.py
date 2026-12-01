"""Install verification: install.ps1 for real, in throwaway clones of the committed HEAD, the way a new user runs it.

    python tools/bvt_install.py                      lite, then upgrade it in place to CPU full, then a fresh GPU
                                                     full install (skipped without an NVIDIA GPU)
    python tools/bvt_install.py --modes lite         just some of them: lite, cpu, gpu
    python tools/bvt_install.py --no-shim            download everything, as on a new machine

Shims (unless --no-shim): this install's pip cache is linked into each clone and its models are passed as
-SeedModels, so only what this machine has never fetched is downloaded. Agents are set up in a fake home
(NNCQ_AGENT_HOME); your own agent configs, ports and indexes are never touched (checked at the end).

Per install: init's exit code, .env, doctor, the agents' configs, indexing a workspace whose path has spaces and
non-ASCII letters, an MCP client over stdio (what an agent does: handshake, tools, ask; the server exits with it),
the HTTP server (start, a second start, a second serve, the dashboard tour and play-through via tools/bvt.py, status
from another folder, stop), a port held by another program, re-running init, and removing the folder (nothing left
running). Windows only (install.ps1); the Linux side is the container (tools/prove.py).
Exit code 0 when everything passes; --json writes the results."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV0 = {k: v for k, v in os.environ.items()
        if not k.startswith("NNCQ_") and k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
REPO = "orbit-kit"           # the name nncq derives from the workspace folder "Orbit Kit"
QUESTION = "where are frames with a bad CRC dropped"
results: list[dict] = []


def check(scn: str, what: str, ok: bool, detail: str = "", t0: float | None = None) -> bool:
    dt = round(time.time() - t0, 1) if t0 else None
    results.append({"scenario": scn, "check": what, "ok": bool(ok), "detail": detail[:600], "s": dt})
    print(f"{'OK  ' if ok else 'FAIL'} [{scn}] {what}" + (f" ({dt}s)" if dt is not None else "")
          + (f": {detail[:300]}" if detail and not ok else ""), flush=True)
    return bool(ok)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def wait(cond, timeout: float, step: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(step)
    return None


class Install:
    def __init__(self, name: str, work: Path, home: Path, shim: bool):
        self.name, self.dir, self.home, self.shim = name, work / f"nncq {name}", home, shim
        self.port = free_port()
        self.env = dict(ENV0, NNCQ_AGENT_HOME=str(home), NNCQ_PORT=str(self.port), PYTHONIOENCODING="utf-8")
        self.nncq = self.dir / ".venv" / "Scripts" / "nncq.exe"
        self.py = self.dir / ".venv" / "Scripts" / "python.exe"

    def clone(self) -> None:
        sha = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        subprocess.check_call(["git", "clone", "-q", "--no-checkout", str(ROOT), str(self.dir)])
        subprocess.check_call(["git", "-C", str(self.dir), "checkout", "-q", sha])
        pip = ROOT / "cache" / "tools" / "pip"
        if self.shim and pip.is_dir():
            (self.dir / "cache" / "tools").mkdir(parents=True)
            subprocess.check_call(["cmd", "/c", "mklink", "/J", str(self.dir / "cache" / "tools" / "pip"), str(pip)],
                                  stdout=subprocess.DEVNULL)

    def run(self, args: list[str], timeout: float = 600, cwd: Path | None = None, env: dict | None = None):
        try:
            p = subprocess.run(args, cwd=cwd or self.dir, env=env or self.env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except subprocess.TimeoutExpired as e:
            return -1, f"timed out after {timeout:.0f}s: {(e.stdout or b'')[-400:]!r}"

    def init(self, *flags: str, timeout: float = 3600, start: bool = False):
        """install.ps1 with flags; -NoStart unless start (the checks below start servers themselves)."""
        seed = ROOT / "cache" / "models" / "hf"
        if self.shim and "-Lite" not in flags and seed.is_dir():
            flags = (*flags, "-SeedModels", str(seed))
        if not start:
            flags = (*flags, "-NoStart")
        return self.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(self.dir / "install.ps1"),
                         *flags], timeout=timeout)

    def cli(self, *args: str, timeout: float = 600, cwd: Path | None = None):
        return self.run([str(self.nncq), *args], timeout=timeout, cwd=cwd)

    def env_file(self) -> dict:
        f = self.dir / ".env"
        if not f.is_file():
            return {}
        return dict(ln.split("#")[0].strip().split("=", 1) for ln in f.read_text(encoding="utf-8").splitlines()
                    if "=" in ln.split("#")[0])

    def own_port(self) -> None:
        """Belt and braces: NNCQ_PORT is in every child's environment, but anything started without it (an agent
        with a minimal environment) would read .env's default, which may be your real install's port."""
        f = self.dir / ".env"
        f.write_text(re.sub(r"(?m)^NNCQ_PORT=.*$", f"NNCQ_PORT={self.port}", f.read_text(encoding="utf-8")),
                     encoding="utf-8")

    def worker(self) -> dict:
        rc, out = self.cli("status", "--repo", REPO)
        i = out.find("{")
        try:
            return json.loads(out[i:]).get("worker") or {} if i >= 0 else {}
        except ValueError:
            return {}

    def processes(self) -> list[int]:
        """Processes still running from this folder."""
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_Process | ? { $_.CommandLine -and $_.CommandLine.Contains($env:BVT_DIR) }"
                              " | % { $_.ProcessId }"], capture_output=True, text=True,
                             env=dict(os.environ, BVT_DIR=str(self.dir))).stdout
        return [int(x) for x in out.split() if x.isdigit()]

    def remove(self) -> bool:
        self.cli("stop", "--force", timeout=60)
        wait(lambda: not self.processes(), 60, 1)      # the sample index init starts in the background, workers
        left = self.processes()
        for pid in left:
            subprocess.call(["taskkill", "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
        j = self.dir / "cache" / "tools" / "pip"
        if j.is_junction():
            os.rmdir(j)                                  # the link only; this install's pip cache stays
        try:
            shutil.rmtree(self.dir)
            return not left
        except OSError:
            return False


def mcp_stdio(ins: Install, full: bool) -> None:
    """An agent's view: launch `nncq serve --stdio`, handshake, list tools, ask; the server must go when we do."""
    scn = ins.name
    code = r"""
import asyncio, json, os, sys, time, urllib.request
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
def health(port):
    for _ in range(20):
        try:
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3).read())
        except Exception as e:
            err = str(e)
        time.sleep(0.5)
    return {"error": err}
async def main():
    exe, repo, q, port = sys.argv[1:5]
    out = {}
    # the agent's environment, as Copilot CLI / Claude Code pass theirs (the SDK's default is a minimal one)
    async with stdio_client(StdioServerParameters(command=exe, args=["serve", "--stdio"], env=dict(os.environ))) as (r, w):
        async with ClientSession(r, w) as s:
            t0 = time.time(); await s.initialize(); out["init_s"] = round(time.time() - t0, 2)
            out["tools"] = sorted(t.name for t in (await s.list_tools()).tools)
            t0 = time.time(); res = await s.call_tool("ask", {"question": q, "repo": repo}); out["ask_s"] = round(time.time() - t0, 2)
            out["error"] = res.isError
            out["text"] = "".join(getattr(c, "text", "") for c in res.content)[:6000]
            out["health"] = health(port)
    print("@@" + json.dumps(out))
asyncio.run(main())
"""
    t0 = time.time()
    rc, out = ins.run([str(ins.py), "-c", code, str(ins.nncq), REPO, QUESTION, str(ins.port)], timeout=900)
    m = re.search(r"^@@(.*)$", out, re.M)
    if not check(scn, "MCP over stdio: handshake, tools, ask", rc == 0 and m is not None, out[-800:], t0):
        return
    r = json.loads(m.group(1))
    need = {"ask", "expand", "call_trace", "called_by", "impact", "depends"}
    check(scn, "MCP tools listed", need <= set(r["tools"]) and any(t.startswith("uml_") for t in r["tools"]),
          f"missing {sorted(need - set(r['tools']))}; {len(r['tools'])} tools")
    check(scn, "MCP ask answers from the workspace", not r["error"] and re.search(r"crc", r["text"], re.I) is not None,
          r["text"][:400])
    want = "rerank" if full else "unrated"
    check(scn, f"MCP ask strength says {want!r}", want in r["text"], re.search(r'"strength":\s*"[^"]*"', r["text"])
          and re.search(r'"strength":\s*"[^"]*"', r["text"]).group(0) or r["text"][:300])
    check(scn, "dashboard up alongside the stdio server", (r.get("health") or {}).get("mode") == "stdio",
          json.dumps(r.get("health"))[:300])
    check(scn, "server exits with its MCP client", wait(lambda: health(ins.port) is None, 20) is not None)


def handoff(ins: Install, full: bool) -> None:
    """What install leaves running: `nncq serve --handoff` in the background, dashboard up. An agent starting nncq over
    stdio must take the port over from it (mcp_stdio then sees mode stdio) and the background server must exit."""
    scn = ins.name
    bg = subprocess.Popen([str(ins.nncq), "serve", "--handoff"], cwd=ins.dir, env=ins.env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        h = wait(lambda: health(ins.port), 120) or {}
        if not check(scn, "background server (install's) up", h.get("mode") == "background", json.dumps(h)[:300]):
            return
        mcp_stdio(ins, full)                     # its "dashboard up alongside the stdio server" check is the takeover
        check(scn, "background server left for the agent's copy", wait(lambda: bg.poll() is not None, 20) is not None)
    finally:
        if bg.poll() is None:
            bg.kill()


def http_server(ins: Install, slow: float) -> None:
    scn = ins.name
    t0 = time.time()
    rc, out = ins.cli("start", timeout=120)
    h = health(ins.port)
    if not check(scn, "nncq start", rc == 0 and h is not None and h.get("mode") == "http", out[-500:], t0):
        return
    rc, out = ins.cli("start", timeout=60)
    check(scn, "a second start reports the running one", rc == 0 and "already running" in out, out[-300:])
    t0 = time.time()
    rc, out = ins.cli("serve", timeout=60)
    check(scn, "a second serve refuses the port, and says so", rc != 0 and str(ins.port) in out, out[-300:], t0)
    rc, out = ins.cli("status", cwd=ins.dir.parent, timeout=120)
    check(scn, "status from another folder", rc == 0 and REPO in out and "server: http" in out, out[-400:])
    t0 = time.time()
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "bvt.py"), "--url", f"http://127.0.0.1:{ins.port}/",
                        "--slow", str(slow)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"), timeout=1800)
    fails = [ln for ln in p.stdout.splitlines() if ln.startswith("FAIL")]
    check(scn, "dashboard: tour and play-through (tools/bvt.py)", p.returncode == 0,
          "; ".join(fails) or (p.stdout + p.stderr)[-500:], t0)
    rc, out = ins.cli("stop", timeout=60)
    check(scn, "nncq stop", rc == 0 and wait(lambda: health(ins.port) is None, 20) is not None, out[-300:])


def foreign_port(ins: Install) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        t0 = time.time()
        rc, out = ins.run([str(ins.nncq), "serve"], env=dict(ins.env, NNCQ_PORT=str(port)), timeout=60)
    check(ins.name, "a port held by another program: serve stops and says it isn't nncq",
          rc not in (0, -1) and str(port) in out and "not nncq" in out, out[-300:], t0)


def index_workspace(ins: Install, ws: Path, full: bool) -> None:
    scn = ins.name
    t0 = time.time()
    rc, out = ins.cli("index", str(ws), timeout=900)
    check(scn, "index a workspace (path with spaces and non-ASCII)", rc == 0, out[-500:], t0)
    if full:
        t0 = time.time()
        w = wait(lambda: (lambda w: w if w.get("state") == "done" or not w.get("alive", True) else None)(ins.worker()),
                 3600, 5)
        check(scn, "embedding worker finishes", bool(w) and w.get("state") == "done", json.dumps(w), t0)


def doctor(ins: Install, mode: str) -> None:
    rc, out = ins.cli("doctor", timeout=300)
    want = {"lite": "lite", "cpu": "cuda=False", "gpu": "cuda=True"}[mode]
    check(ins.name, f"doctor passes ({want})", rc == 0 and want in out and (mode == "lite" or "models: present" in out),
          out[-600:])


def agents(ins: Install) -> None:
    h, exe = ins.home, str(ins.nncq)
    try:
        cp = json.loads((h / ".copilot" / "mcp-config.json").read_text(encoding="utf-8"))["mcpServers"]["nncq"]
        vs = json.loads((h / ".mcp.json").read_text(encoding="utf-8"))["servers"]["nncq"]
        ok = cp["command"] == exe and vs["command"] == exe and "--stdio" in cp["args"] and \
            all((h / d / "skills" / s / "SKILL.md").is_file() for d in (".copilot", ".claude")
                for s in ("nncq-user", "nncq-uml-modeler"))
        detail = json.dumps(cp)
    except (OSError, ValueError, KeyError) as e:
        ok, detail = False, repr(e)
    check(ins.name, "agents: Copilot CLI, Claude Code and VS configs and skills point at this install", ok, detail)


def real_home() -> dict:
    u = Path.home()
    return {str(p): (p.stat().st_mtime if p.exists() else None) for p in
            (u / ".copilot" / "mcp-config.json", u / ".copilot" / "skills" / "nncq-user" / "SKILL.md",
             u / ".claude" / "skills" / "nncq-user" / "SKILL.md", u / ".mcp.json", u / ".cache" / "huggingface")}


def scenario_lite(ins: Install, ws: Path) -> bool:
    ins.name = scn = "lite"
    t0 = time.time()
    rc, out = ins.init("-Lite", "-Yes", "-Agents", "copilot,claude,vs")
    if not check(scn, "install.ps1 -Lite (fresh clone)", rc == 0, out[-1500:], t0):
        return False
    e = ins.env_file()
    check(scn, ".env written: lite, default port", e.get("NNCQ_MODE") == "lite" and e.get("NNCQ_PORT") == "16627",
          json.dumps(e))
    ins.own_port()
    doctor(ins, "lite")
    agents(ins)
    rc, out = ins.init("-Lite", "-Yes", "-Agents", "copilot,claude,vs", timeout=600)
    check(scn, "install.ps1 again: keeps .env, agents already configured", rc == 0 and "keeping" in out
          and "already configured" in out, out[-800:])
    rc, out = ins.init("-Lite", "-Yes", "-Python", str(ins.dir / "no such python.exe"), timeout=120)
    check(scn, "install.ps1 with a Python that isn't there fails", rc != 0, out[-400:])
    # a py launcher without the wanted versions writes to stderr and exits non-zero; under Windows PowerShell 5.1
    # with ErrorActionPreference=Stop that used to kill init.ps1 before it looked at PATH
    shim = ins.dir / "cache" / "tmp" / "pyshim"
    shim.mkdir(parents=True, exist_ok=True)
    (shim / "py.cmd").write_text("@echo No suitable Python runtime found 1>&2\r\n@exit /b 103\r\n", encoding="ascii")
    rc, out = ins.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ins.dir / "init.ps1"),
                       "-Lite", "-Yes", "-EnvOnly"], timeout=600,     # the old name: forwards to install.ps1
                      env=dict(ins.env, PATH=f"{shim}{os.pathsep}{Path(getattr(sys, '_base_executable', sys.executable)).parent}{os.pathsep}{ins.env.get('PATH', '')}"))
    check(scn, "init.ps1 (-> install.ps1) survives a py launcher without 3.11-3.13 (falls back to PATH)",
          rc == 0 and "== base python" in out, out[-800:])
    index_workspace(ins, ws, False)
    mcp_stdio(ins, False)
    handoff(ins, False)
    http_server(ins, 3)
    foreign_port(ins)
    return True


def scenario_full(ins: Install, ws: Path, mode: str, upgrade: bool) -> bool:
    ins.name = scn = mode
    t0 = time.time()
    flags = ("-Cpu",) if mode == "cpu" else ()
    if upgrade:
        rc, out = ins.cli("status", "--repo", REPO)
        before = re.search(r'"indexed_at":\s*"([^"]*)"', out)
        wait(lambda: not ins.processes(), 120, 2)      # pip can't replace files a running nncq holds
    rc, out = ins.init(*flags, "-Yes")
    what = f"install.ps1 {' '.join(flags) or '(full, CUDA)'}" + (" over the lite install (upgrade in place)" if upgrade
                                                              else " (fresh clone)")
    if not check(scn, what, rc == 0, out[-1500:], t0):
        return False
    e = ins.env_file()
    check(scn, ".env says full", e.get("NNCQ_MODE") == "full", json.dumps(e))
    ins.own_port()
    doctor(ins, mode)
    if upgrade:
        t0 = time.time()
        rc, out = ins.cli("resume", timeout=120)
        w = wait(lambda: (lambda w: w if w.get("state") == "done" or not w.get("alive", True) else None)(ins.worker()),
                 3600, 5)
        check(scn, "the existing index gets embedded", bool(w) and w.get("state") == "done", json.dumps(w), t0)
        rc, out = ins.cli("status", "--repo", REPO)
        after = re.search(r'"indexed_at":\s*"([^"]*)"', out)
        check(scn, "nothing re-parsed by the upgrade", before and after and before.group(1) == after.group(1),
              f"{before and before.group(1)} -> {after and after.group(1)}")
    else:
        index_workspace(ins, ws, True)
    mcp_stdio(ins, True)
    http_server(ins, 30 if mode == "cpu" else 3)
    t0 = time.time()
    rc, out = ins.init(*flags, "-Yes", timeout=900)
    check(scn, "install.ps1 again: nothing to download", rc == 0 and "models: present" in out, out[-600:], t0)
    return True


def gpu() -> bool:
    try:
        return subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--modes", default="lite,cpu,gpu", help="comma-separated: lite, cpu, gpu (default: all)")
    ap.add_argument("--work", type=Path, help="where the clones go (default: a temp folder whose path has a space "
                                              "and a non-ASCII letter)")
    ap.add_argument("--no-shim", action="store_true", help="download everything, as on a new machine")
    ap.add_argument("--keep", action="store_true", help="leave the clones (default: removed, which is checked)")
    ap.add_argument("--json", type=Path, help="write the results here")
    a = ap.parse_args()
    if os.name != "nt":
        raise SystemExit("install.ps1 is Windows-only; on Linux the container is the install (tools/prove.py)")
    modes = [m.strip() for m in a.modes.split(",") if m.strip()]
    if "gpu" in modes and not gpu():
        print("SKIP [gpu] no NVIDIA GPU here (nvidia-smi)")
        modes.remove("gpu")
    work = a.work or Path(tempfile.gettempdir()) / "nncq bvt é"
    shutil.rmtree(work, ignore_errors=True)
    home, ws = work / "home", work / "wörk space" / "Orbit Kit"
    home.mkdir(parents=True)
    shutil.copytree(ROOT / "demo" / "orbitkit", ws)
    before = real_home()
    t_all = time.time()
    try:
        if "lite" in modes or "cpu" in modes:
            ins = Install("lite then cpu" if {"lite", "cpu"} <= set(modes) else modes[0], work, home, not a.no_shim)
            ins.clone()
            try:
                if "lite" in modes:
                    ok = scenario_lite(ins, ws)
                    if "cpu" in modes and ok:
                        scenario_full(ins, ws, "cpu", upgrade=True)
                elif "cpu" in modes:
                    scenario_full(ins, ws, "cpu", upgrade=False)
            finally:
                if not a.keep:
                    check(ins.name, "remove the install: nothing left running, folder deleted", ins.remove())
        if "gpu" in modes:
            ins = Install("gpu", work, home, not a.no_shim)
            ins.clone()
            try:
                scenario_full(ins, ws, "gpu", upgrade=False)
            finally:
                if not a.keep:
                    check(ins.name, "remove the install: nothing left running, folder deleted", ins.remove())
        after = real_home()
        check("all", "your own agent configs and model cache untouched", before == after,
              json.dumps({k: [before[k], after[k]] for k in before if before[k] != after[k]}))
    finally:
        if not a.keep:
            shutil.rmtree(work, ignore_errors=True)
    bad = [r for r in results if not r["ok"]]
    print(f"== install BVT {'FAILED: ' + str(len(bad)) + ' problem(s)' if bad else 'passed'} "
          f"({len(results)} checks, {(time.time() - t_all) / 60:.0f} min; modes: {', '.join(modes)})")
    if a.json:
        a.json.parent.mkdir(parents=True, exist_ok=True)
        a.json.write_text(json.dumps({"modes": modes, "results": results}, indent=1), encoding="utf-8")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
