"""Build verification: the bundled demo, driven end to end in a headless Edge / Chrome / Chromium.

    python tools/bvt.py                               start the bundled demo (demo/run.py), test it, stop it
    python tools/bvt.py --url http://127.0.0.1:16627/ test a server that's already running: an install, a container
    python tools/bvt.py --shots out/                 also save a screenshot of every tour step

1. The guided tour: forward through every step (only Export / Import may be skipped, where sharing is off), Back all
   the way (each step looks as it did going forward), a double click is one step, Restart goes back to the opening card.
2. A play-through in whatever codebase is picked: asks, a hit, every Symbol explorer mode, symbol hops, every stored
   diagram, Markdown and Preview, ROI, the quick reference, the README, a reload. Anything over 3 s (--slow) is reported.
It runs in its own headless browser profile, so it leaves your browser's settings alone.
Exit code 0 when all of it passes, 1 otherwise."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import screens  # noqa: E402

ROOT = screens.ROOT
ENV = dict(os.environ, PYTHONUNBUFFERED="1")   # before nncq is imported: that loads the main .env, whose port the demo must not inherit
FR = "document.querySelector('#mframe').contentDocument"
fails: list[str] = []
SLOW = 3.0


def bad(msg: str) -> None:
    fails.append(msg)
    print(f"FAIL {msg}")


def health(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url + "health", timeout=2) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def start_demo() -> tuple[str, subprocess.Popen | None]:
    """demo/run.py, until it says the demo is ready (the first run indexes and seeds: a few minutes).
    A demo that's already running is used as is, and left running."""
    p = subprocess.Popen([sys.executable, str(ROOT / "demo" / "run.py"), "--no-browser"], cwd=ROOT, env=ENV,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                         **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                            else {"start_new_session": True}))
    ready: list[str] = []

    def pump():
        for line in p.stdout:
            print("   demo| " + line.rstrip())
            if line.startswith(("== demo ready: ", "== demo already running: ")):
                ready.append(line)
    threading.Thread(target=pump, daemon=True).start()
    end = time.time() + 900
    while not ready and p.poll() is None and time.time() < end:
        time.sleep(0.5)
    if not ready:
        stop_demo(p)
        raise SystemExit("the demo did not start")
    url = ready[0].split(": ", 1)[1].strip().split("?")[0].split("#")[0]
    url = url if url.endswith("/") else url + "/"
    if "orbitkit" not in (health(url) or {}).get("repos", []):
        stop_demo(p)
        raise SystemExit(f"something other than the demo answers on {url}")
    return url, None if "already" in ready[0] else p


def stop_demo(p: subprocess.Popen) -> None:
    """run.py and the server it started, and nothing else."""
    if os.name == "nt":
        subprocess.call(["taskkill", "/T", "/F", "/PID", str(p.pid)], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL)
    else:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            pass
    try:
        p.wait(20)
    except subprocess.TimeoutExpired:
        p.kill()


def key(b: screens.Browser, k: str, code: int) -> None:
    for kind in ("keyDown", "keyUp"):
        b.call("Input.dispatchKeyEvent", type=kind, key=k, code=k, windowsVirtualKeyCode=code)


def dblclick(b: screens.Browser, sel: str) -> None:
    x, y = b.js(f"(()=>{{const r=document.querySelector({json.dumps(sel)}).getBoundingClientRect();"
                "return [r.x+r.width/2,r.y+Math.min(r.height/2,12)]})()")
    for n in (1, 2):
        b.mouse(x, y, "mousePressed", "left", n)
        b.mouse(x, y, "mouseReleased", "left", n)


STATE = """(()=>{let m='';try{m=document.querySelector('#mframe').contentWindow.location.hash}catch(e){}
 const h=new URLSearchParams(location.hash.slice(1));h.sort();
 return {i:TOUR.i,h:(document.querySelector('#tcard h3')||{}).textContent,hash:String(h),view,c:JSON.stringify(PS.c),m,
  sym:TOUR.sym&&TOUR.sym.s}})()"""


def tour(b: screens.Browser, url: str, shots: Path | None) -> None:
    b.goto(url + "?tour=1", settle=0.5)
    if b.until("typeof CFG!=='undefined'", 30) and not b.js("CFG.sample"):
        return print("SKIP tour: this server has no sample to tour")
    if not b.until("typeof TOUR!=='undefined'&&TOUR.on&&!document.querySelector('#tcard button.pri').disabled", 120):
        return bad("tour: the opening card never became ready")
    n = b.js("STEPS.length")
    may_skip = set(b.js("STEPS.map((s,i)=>s.prep&&String(s.prep).includes('TOUR.share=true')"
                        "&&(!CFG.add||last&&last.public)?i:-1).filter(i=>i>=0)"))
    seen, fwd = [], {}
    for _ in range(n + 5):
        if not b.until("!TOUR.busy", 60):
            return bad(f"tour: stuck after step {seen[-1] if seen else 0}")
        time.sleep(0.45)
        s = b.js(STATE)
        fwd[s["i"]] = s
        seen.append(s["i"])
        print(f"OK   tour step {s['i']:2}/{n - 1}  {s['h']}")
        if shots:
            screens.OUT = shots
            b.shot(f"tour_{s['i']:02}")
        if s["i"] >= n - 1:
            break
        key(b, "ArrowRight", 39)
    skipped = [i for i in range(n) if i not in seen]
    if set(skipped) - may_skip:
        bad(f"tour: skipped steps {sorted(set(skipped) - may_skip)}")
    for _ in range(n + 5):
        key(b, "ArrowLeft", 37)
        time.sleep(0.1)
        b.until("!TOUR.busy", 60)
        time.sleep(0.45)
        s = b.js(STATE)
        if s["i"] == 0:
            break
        f = fwd.get(s["i"])
        diff = [k for k in ("hash", "view", "c", "m", "sym") if not f or s[k] != f[k]]
        if diff:
            bad(f"tour: Back to step {s['i']} differs from going forward in {diff}")
    if b.js("TOUR.i") != 0:
        bad("tour: Back did not reach the opening card")
    for sel in ("#tcard p", "#tcard button.pri"):
        time.sleep(0.5)
        a = b.js("TOUR.i")
        dblclick(b, sel)
        time.sleep(0.3)
        b.until("!TOUR.busy", 60)
        if b.js("TOUR.i") != a + 1:
            bad(f"tour: a double click on {sel} at step {a} went to {b.js('TOUR.i')}")
    for _ in range(3):
        time.sleep(0.5)
        key(b, "ArrowRight", 39)
        b.until("!TOUR.busy", 60)
    time.sleep(0.5)
    b.js("document.querySelector('#tcard [data-tb=restart]').click()")
    time.sleep(0.3)
    if not b.until("!TOUR.busy&&TOUR.i===0&&document.querySelector('#tcard .thero')", 30):
        bad("tour: Restart did not go back to the opening card")
    else:
        print("OK   tour Restart -> the opening card")
    key(b, "Escape", 27)


def play(b: screens.Browser, url: str) -> None:
    def t(label, act, cond, limit=8.0, slow=3.0):
        slow, limit = max(slow, SLOW), max(limit, SLOW * 3)
        if act:
            b.js(act)
        t0 = time.time()
        ok = b.until(cond, limit)
        dt = time.time() - t0
        if not ok:
            bad(f"play: {label}: no response in {limit:.0f}s")
        elif dt > slow:
            bad(f"play: {label}: slow, {dt:.1f}s")
        else:
            print(f"OK   {dt:5.2f}s  {label}")

    b.goto(url + "?tour=0", settle=0.5)
    sample = b.until("last", 30) and b.js("!!((last.repos||[]).find(r=>r.name===sel)||{}).sample")
    if sample:
        t("bare URL -> start view", None, f"document.querySelector('#scard .t')&&{FR}&&{FR}.querySelector('#out svg')", 30)
        asks = ("how are telemetry frames downlinked", "Scheduler", "crc", "zzqqx nothing matches this",
                "where are frames with a bad CRC dropped")
    else:
        asks = ("zzqqx nothing matches this", "main", "where is the configuration loaded",
                "how are errors handled and reported")
    for n, q in enumerate(asks):
        b.js("window.__a=document.querySelector('#answer').textContent")
        b.js(f"{{const i=document.querySelector('#q');i.value={json.dumps(q)};i.dispatchEvent(new Event('input'))}}")
        t(f"ask {q!r}", "document.querySelector('.askb').click()",
          "document.querySelector('#answer').textContent!==window.__a&&!document.querySelector('#answer .spin')",
          30 + 3 * SLOW if n == 0 else 20, 27 + SLOW if n == 0 else 3)     # the first ask may load the model
    hops = b.js("ans&&ans._syms?ans._syms.slice(0,3).map(h=>[h.sym,fullPath(h.at)]):[]") or []
    if not hops:
        return bad(f"play: the last ask ({asks[-1]!r}) found no symbols")
    t("a symbol hit -> Symbol explorer", "document.querySelector('#answer .frow[data-hs]').click()",
      "location.hash.includes('s=') && document.querySelector('#scard').textContent.length>20")
    for m in ("outline", "callers", "callees", "depends", "outline"):
        t(f"mode {m}", f"document.querySelector('#tmode a[data-m={m}]').click()",
          f"document.querySelector('#tmode a[data-m={m}]').classList.contains('on')&&!document.querySelector('#tree .spin')")
    for sym, path in hops:
        t(f"symbol {sym}", f"history.pushState(null,'','#v=sym&s='+encodeURIComponent({json.dumps(sym)})"
                           f"+'&p='+encodeURIComponent({json.dumps(path)}));applyHash()",
          f"((document.querySelector('#scard .t')||{{}}).textContent||'').includes(lastName({json.dumps(sym)}))")
    b.js(f"{{const a={FR}.querySelector('#lmode a[data-m=filtered]');if(a&&!a.classList.contains('on'))a.click()}}")
    b.until(f"{FR}.querySelector('#list .vi[data-k]')", 10 if sample else 3)
    keys = b.js(f"[...{FR}.querySelectorAll('#list .vi[data-k]')].map(x=>x.dataset.k)") or []
    if not keys:
        (bad if sample else print)("play: no stored diagrams in the Model explorer")
    for k in keys:
        b.js(f"{{const o={FR}.querySelector('#out svg');if(o)o.dataset.old='1'}}")
        t(f"diagram {k[:60]}", f"{FR}.querySelector('#list .vi[data-k='+JSON.stringify({json.dumps(k)})+']').click()",
          f"(()=>{{const o={FR}.querySelector('#out svg');return o&&!o.dataset.old}})()"
          f"||/Draw it/.test({FR}.querySelector('#out').textContent.slice(0,200))", 15)
    t("diagram .md", f"{FR}.querySelector('#bmd').click()", f"{FR}.querySelector('#mview').textContent.length>50", 10)
    t("diagram Preview", f"{FR}.querySelector('#bpv').click()", f"{FR}.querySelector('#mview').textContent.length>50", 10)
    t("ROI open", "document.querySelector('.hl a.roil').click()", "!document.querySelector('#roi').hidden", 3)
    t("ROI close", "document.querySelector('#roi').click()", "document.querySelector('#roi').hidden", 3)
    t("quick reference open", "document.querySelector('#hbtn').click()", "!document.querySelector('#help').hidden", 3)
    t("quick reference close", "document.querySelector('#help').click()", "document.querySelector('#help').hidden", 3)
    b.js("window.__rd=null;fetch('api/readme',{method:'POST',headers:H}).then(r=>r.json()).then(j=>window.__rd=j)"
         ".catch(e=>window.__rd={error:String(e)})")
    b.until("window.__rd", 120)
    rd = b.js("window.__rd") or {}
    if not rd.get("html"):
        bad(f"play: the README did not render: {rd.get('error')}")
    else:
        print("OK          README renders")
    was = b.js("(document.querySelector('#scard .t')||{}).textContent")
    b.js("location.reload()")
    time.sleep(0.5)
    t("reload keeps the state", None, f"(document.querySelector('#scard .t')||{{}}).textContent==={json.dumps(was)}", 15)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", help="a running nncq serving the sample (default: start the bundled demo)")
    ap.add_argument("--shots", type=Path, help="save a screenshot of every tour step here")
    ap.add_argument("--slow", type=float, default=3.0, help="seconds after which a step counts as slow (default 3; "
                                                            "CPU-only installs rerank on the CPU)")
    a = ap.parse_args()
    global SLOW
    SLOW = a.slow
    from nncq import readme
    exe = readme.browser()
    if not exe:
        raise SystemExit("needs Edge, Chrome or Chromium")
    demo = None
    url = a.url and (a.url if a.url.endswith("/") else a.url + "/")
    if not url:
        url, demo = start_demo()
    if a.shots:
        a.shots.mkdir(parents=True, exist_ok=True)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    prof = Path(tempfile.mkdtemp(prefix="nncq-bvt-"))
    b = screens.Browser(exe, port, prof, 1600, 900, 1)
    try:
        b.call("Page.addScriptToEvaluateOnNewDocument", source=(
            "localStorage.setItem('nncq.tourauto','off');window.__errs=[];"
            "addEventListener('error',e=>__errs.push(String(e.message)));"
            "addEventListener('unhandledrejection',e=>__errs.push('rejected: '+String(e.reason)))"))
        print(f"== tour on {url}")
        tour(b, url, a.shots)
        errs = b.js("window.__errs") or []
        print(f"== play on {url}")
        play(b, url)
        errs += b.js("window.__errs") or []
        for e in errs:
            bad(f"page error: {e}")
    finally:
        b.close()
        shutil.rmtree(prof, ignore_errors=True)
        if demo:
            stop_demo(demo)
    print(f"== BVT {'FAILED: ' + str(len(fails)) + ' problem(s)' if fails else 'passed'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
