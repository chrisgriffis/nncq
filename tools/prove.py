"""Proof that a commit works: on GitHub's runners (.github/workflows/prove.yml) or on your own machine. Runs the checks, prints a report,
and with --post puts the results on GitHub as commit statuses (and the report as a comment on the commit's pull
requests). The deploy workflow only ships a tree that carries the required ones (.github/workflows/deploy.yml).

    python tools/prove.py                    tests, demo, container (required for a deploy; a few minutes)
    python tools/prove.py --post             ... and post them (needs a clean tree, pushed)
    python tools/prove.py --install --post   ... plus the install check (opt-in: ~20 min; for installer changes)
    python tools/prove.py --only tests,demo  some of: tests, demo, container, install

  bvt/tests           pytest                                                                   required
  bvt/demo            tools/bvt.py on the bundled demo (this checkout, a free port)            required
  bvt/container       the image the deploy ships: docker build, run, tools/bvt.py against it   required
  bvt/install-lite    tools/bvt_install.py: install.ps1 -Lite in a fresh clone                    opt-in
  bvt/install-cpu     ... upgraded in place to full on CPU torch                               opt-in
  bvt/install-gpu     ... a fresh full install on CUDA (needs an NVIDIA GPU)                   opt-in

Token for --post: GH_TOKEN or GITHUB_TOKEN, else git's credential helper (the one that pushes)."""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
STEPS = ("tests", "demo", "container", "install")
INSTALL = ("lite", "cpu", "gpu")
LOGS = Path(tempfile.gettempdir()) / "nncq-prove"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def scrub(s: str) -> str:
    """Local paths out of anything posted."""
    for p, r in ((str(ROOT), "."), (tempfile.gettempdir(), "$TMP"), (str(Path.home()), "~")):
        s = s.replace(p, r).replace(p.replace("\\", "/"), r)
    return s


def run(name: str, cmd: list[str], env: dict | None = None, timeout: float = 3600) -> tuple[int, str]:
    LOGS.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{name}.log"
    print(f"== {name}: {' '.join(cmd[:4])} ... (log: {log})", flush=True)
    with open(log, "w", encoding="utf-8") as f:
        try:
            rc = subprocess.run(cmd, cwd=ROOT, env=dict(os.environ, PYTHONIOENCODING="utf-8", **(env or {})),
                                stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            rc = -1
    out = log.read_text(encoding="utf-8", errors="replace")
    return rc, out + (f"\ntimed out after {timeout / 60:.0f} min" if rc == -1 else "")


def bvt_summary(rc: int, out: str) -> str:
    fails = [ln[5:] for ln in out.splitlines() if ln.startswith("FAIL ")]
    oks = sum(ln.startswith("OK ") for ln in out.splitlines())
    if rc == 0:
        return f"{oks} checks passed"
    return "; ".join(fails[:3]) + (f" (+{len(fails) - 3} more)" if len(fails) > 3 else "") or out.strip()[-300:]


def step_tests() -> dict:
    t0 = time.time()
    rc, out = run("tests", [PY, "-m", "pytest", "tst", "-q", "-p", "no:cacheprovider",
                            "--basetemp", str(LOGS / "pytest")])
    last = next((ln.strip("= ") for ln in reversed(out.splitlines()) if re.search(r"\d+ (passed|failed)", ln)), "")
    return {"bvt/tests": (rc == 0, last or out.strip()[-300:], time.time() - t0)}


def step_demo() -> dict:
    t0 = time.time()
    rc, out = run("demo", [PY, "-u", "tools/bvt.py"], env={"NNCQ_PORT": str(free_port())})
    return {"bvt/demo": (rc == 0, bvt_summary(rc, out), time.time() - t0)}


def step_container() -> dict:
    t0, tag, name, port = time.time(), "nncq-bvt:latest", f"nncq-bvt-{os.getpid()}", free_port()
    rc, out = run("container-build", ["docker", "build", "-q", "-t", tag, "."], timeout=1800)
    if rc:
        return {"bvt/container": (False, "docker build failed: " + out.strip()[-300:], time.time() - t0)}
    try:
        rc, out = run("container-run", ["docker", "run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8080", tag])
        end, logs = time.time() + 900, ""
        while rc == 0 and time.time() < end and "== demo ready" not in logs:
            time.sleep(3)
            p = subprocess.run(["docker", "logs", name], capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            logs = p.stdout + p.stderr
            if "Exited" in subprocess.run(["docker", "ps", "-a", "--filter", f"name={name}", "--format",
                                           "{{.Status}}"], capture_output=True, text=True).stdout:
                break
        if "== demo ready" not in logs:
            return {"bvt/container": (False, "the container did not get ready: " + (logs or out).strip()[-300:],
                                      time.time() - t0)}
        rc, out = run("container", [PY, "-u", "tools/bvt.py", "--url", f"http://127.0.0.1:{port}/"])
        return {"bvt/container": (rc == 0, bvt_summary(rc, out), time.time() - t0)}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def step_install(modes: tuple[str, ...] = INSTALL) -> dict:
    t0 = time.time()
    js = LOGS / "install.json"
    js.unlink(missing_ok=True)
    rc, out = run("install", [PY, "-u", "tools/bvt_install.py", "--modes", ",".join(modes), "--json", str(js)],
                  timeout=4 * 3600)
    dt = time.time() - t0
    try:
        res = json.loads(js.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {f"bvt/install-{m}": (False, "did not finish: " + out.strip()[-300:], dt) for m in modes}
    shared = [r for r in res["results"] if r["scenario"] == "all"]
    got = {}
    for m in modes:
        rs = [r for r in res["results"] if r["scenario"] == m]
        if m not in res["modes"]:
            got[f"bvt/install-{m}"] = (False, re.search(rf"SKIP \[{m}\] (.*)", out) and
                                       re.search(rf"SKIP \[{m}\] (.*)", out).group(1) or "skipped", dt)
            continue
        bad = [r["check"] for r in rs + shared if not r["ok"]]
        s = sum(r["s"] or 0 for r in rs)
        got[f"bvt/install-{m}"] = (bool(rs) and not bad, ("failed: " + "; ".join(bad[:4])) if bad else
                                   f"{len(rs) + len(shared)} checks passed" if rs else "did not run", s)
    return got


def report(sha: str, res: dict) -> str:
    gpu = ""
    try:
        gpu = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True,
                             text=True, timeout=20).stdout.strip().splitlines()[0]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        pass
    rows = [f"| {'✅' if ok else '❌'} | `{ctx}` | {dt / 60:.0f} min | {scrub(msg).replace('|', '/')} |"
            for ctx, (ok, msg, dt) in res.items()]
    return (f"### Build verification: {sha[:9]}\n\n| | check | time | |\n|---|---|---|---|\n" + "\n".join(rows)
            + f"\n\n{platform.system()} {platform.release()}, Python {platform.python_version()}"
            + (f", {gpu}" if gpu else "") + ". Run with `python tools/prove.py --post`.")


def token(repo: str) -> str:
    t = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if t:
        return t
    users = [""]                # with several GitHub accounts stored the helper needs one: configured, else the owner
    for k in ("credential.https://github.com.username", "credential.username"):
        try:
            users.append(git("config", "--get", k))
        except subprocess.CalledProcessError:
            pass
    for u in [*users, repo.split("/")[0]]:
        p = subprocess.run(["git", "credential", "fill"], capture_output=True, text=True,
                           input="protocol=https\nhost=github.com\n" + (f"username={u}\n" if u else "") + "\n",
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never"))
        m = re.search(r"^password=(.+)$", p.stdout, re.M)
        if m:
            return m.group(1).strip()
    raise SystemExit("no GitHub token: set GH_TOKEN, or push once so git's credential helper has one")


def api(tok: str, method: str, path: str, body: dict | None = None):
    req = urllib.request.Request("https://api.github.com" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nncq-prove"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def github_repo(sha: str) -> str:
    """owner/name of a GitHub remote that has this commit."""
    remotes = {}
    for ln in git("remote", "-v").splitlines():
        name, url = ln.split()[:2]
        m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$", url)
        if m:
            remotes[name] = m.group(1)
    for ref in git("branch", "-r", "--contains", sha).split():
        if ref.split("/")[0] in remotes:
            return remotes[ref.split("/")[0]]
    raise SystemExit(f"{sha[:9]} isn't on a GitHub remote yet: push it first")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--only", help="comma-separated: " + ", ".join(STEPS) + " (default: all but install)")
    ap.add_argument("--install", action="store_true", help="add the install check (~20 min)")
    ap.add_argument("--post", action="store_true", help="post the results to GitHub (commit statuses, PR comment)")
    a = ap.parse_args()
    steps = [s.strip() for s in (a.only or "tests,demo,container").split(",") if s.strip()]
    if a.install and "install" not in steps:
        steps.append("install")
    if unknown := set(steps) - set(STEPS):
        raise SystemExit(f"unknown: {', '.join(unknown)}; one of {', '.join(STEPS)}")
    sha = git("rev-parse", "HEAD")
    if a.post:
        if git("status", "--porcelain"):
            raise SystemExit("--post proves a commit: commit or stash your changes first")
        repo = github_repo(sha)
        tok = token(repo)
    res: dict = {}
    for s in steps:
        if s == "install" and os.name != "nt":
            print("SKIP install: install.ps1 is Windows-only")
            continue
        got = globals()[f"step_{s}"]()
        for ctx, (ok, msg, dt) in got.items():
            print(f"{'OK  ' if ok else 'FAIL'} {ctx} ({dt / 60:.1f} min): {msg}", flush=True)
        res.update(got)
    text = report(sha, res)
    print("\n" + text)
    if a.post:
        if git("rev-parse", "HEAD") != sha or git("status", "--porcelain"):
            raise SystemExit("the checkout changed while the checks ran: not posting")
        for ctx, (ok, msg, _) in res.items():
            api(tok, "POST", f"/repos/{repo}/statuses/{sha}", {"state": "success" if ok else "failure", "context": ctx,
                                                                "description": scrub(msg)[:139]})
        prs = [p["number"] for p in api(tok, "GET", f"/repos/{repo}/commits/{sha}/pulls") or []
               if p.get("state") == "open"]
        for n in prs:
            api(tok, "POST", f"/repos/{repo}/issues/{n}/comments", {"body": text})
        print(f"== posted {len(res)} statuses on {sha[:9]}" + (f" and the report on #{', #'.join(map(str, prs))}"
                                                                 if prs else ""))
    return 0 if all(ok for ok, _, _ in res.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
