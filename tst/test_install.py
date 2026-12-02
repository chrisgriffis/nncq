"""`nncq install`: the questionnaire, the tour-first ending, and the background server's handoff to an agent's copy."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from nncq import config
from nncq import install as init

ROOT = Path(__file__).resolve().parents[1]


def _answers(monkeypatch, *xs):
    it = iter(xs)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k in ("NNCQ_PORT", "NNCQ_MODE", "NNCQ_WATCH", "NNCQ_UML", "NNCQ_DATA", "NNCQ_EMBED_TIER"):
        monkeypatch.delenv(k, raising=False)
    config.use_home(tmp_path)
    try:
        yield tmp_path
    finally:
        config.use_home(config.ROOT)


def test_question_takes_a_number_a_value_or_enter(monkeypatch, capsys):
    ch = [("full", "meaning"), ("lite", "keywords")]
    _answers(monkeypatch, "2", "FULL", "", "7", "lite")
    assert init._question(1, 3, "Mode", "how", ch, "full") == "lite"
    assert init._question(1, 3, "Mode", "how", ch, "full") == "full"
    assert init._question(1, 3, "Mode", "how", ch, "lite") == "lite"         # Enter: the default
    assert init._question(1, 3, "Mode", "how", ch, "full") == "lite"         # 7 is refused, then a value
    out = capsys.readouterr().out
    assert "[1/3] Mode: how" in out and "1) full" in out and "pick 1-2" in out


def test_settings_skip_what_lite_decided_and_check_the_port(home, monkeypatch, capsys):
    monkeypatch.setattr(init, "_port_default", lambda cur: cur)
    _answers(monkeypatch, "80", "17001", "2", "", "no")     # port refused, port, watch=false, uml, data
    assert init._write_env(False, lite=True)
    env = config.read_env_file()
    assert env["NNCQ_MODE"] == "lite" and env["NNCQ_PORT"] == "17001" and env["NNCQ_WATCH"] == "false"
    assert env["NNCQ_UML"] == "true" and env["NNCQ_DATA"] == "false"
    out = capsys.readouterr().out
    assert "Search mode" not in out and "Embedding depth" not in out and "[4/4]" in out and "1024 to 65535" in out


def test_install_ends_on_the_dashboard_tour_not_a_codebase_question(home, monkeypatch):
    """No profile yet and a sample to tour: the codebase is added from the dashboard; a changed port reaches the
    background server even though the old .env value was already in the environment."""
    (home / ".env").write_text("NNCQ_PORT=16999\n", encoding="utf-8")
    config.use_home(home)                                   # as at process start: the old value is in os.environ
    assert os.environ["NNCQ_PORT"] == "16999"
    monkeypatch.setattr(init, "assets", lambda: None)
    monkeypatch.setattr(init, "_sample", lambda: None)
    monkeypatch.setattr(init, "_port_default", lambda cur: cur)
    monkeypatch.setattr(init, "_workspace", lambda *a, **k: pytest.fail("asked for a codebase"))
    monkeypatch.setattr("nncq.repos.sample_name", lambda: "orbitkit")
    monkeypatch.setattr("nncq.agents.run", lambda targets, ask: 0)
    seen = {}
    monkeypatch.setattr(init, "start", lambda r=None: seen.update(r=r, port=os.environ.get("NNCQ_PORT")) or "http://x/")
    monkeypatch.setattr("webbrowser.open", lambda url: seen.update(opened=url))
    _answers(monkeypatch, "17002", "", "", "")               # port, watch, uml, data
    a = types.SimpleNamespace(yes=False, lite=True, full=False, seed_models="", workspace="", profile="", name="",
                              dirs=None, index=False, no_sample=True, no_start=False, no_browser=False, agents="",
                              copilot=False)
    assert init.main(a) == 0
    assert seen == {"r": None, "port": "17002", "opened": "http://x/?tour=1"}      # the tour even if this browser saw it


def _post(port: int, path: str, headers: dict) -> int:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_background_server_hands_the_port_to_an_agents_stdio_copy(tmp_path):
    port = _free_port()
    (tmp_path / ".env").write_text(f"NNCQ_PORT={port}\nNNCQ_MODE=lite\nNNCQ_WATCH=false\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("NNCQ_")}
    bg = subprocess.Popen([sys.executable, "-m", "nncq", "--home", str(tmp_path), "serve", "--handoff"], env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(120):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    h = json.loads(r.read())
                    if h.get("mode") == "background":
                        break
            except OSError:
                time.sleep(0.5)
        assert h["home"] == str(tmp_path.resolve())             # agents of another install on this port leave it be
        assert _post(port, "/handoff", {}) == 400               # a web page can't send the header cross-origin
        assert bg.poll() is None
        p = subprocess.run([sys.executable, str(ROOT / "tools" / "check_handoff.py"), "--home", str(tmp_path)],
                           env=env, capture_output=True, text=True, timeout=180)
        assert p.returncode == 0, p.stdout[-2000:] + p.stderr[-2000:]
        assert bg.wait(20) == 0
    finally:
        if bg.poll() is None:
            bg.kill()


def test_a_bare_url_opens_on_the_sample_view_until_there_is_a_codebase_of_ones_own(home, monkeypatch):
    from nncq import dashboard, repos
    monkeypatch.setattr(repos, "sample_name", lambda: repos.SAMPLE)
    monkeypatch.setattr(repos, "load", lambda: {})                       # a new install: the sample only
    assert dashboard.start_view(config.settings()) == dashboard.START
    monkeypatch.setattr(repos, "load", lambda: {repos.SAMPLE: None})     # the demo home: the sample is its profile
    assert dashboard.start_view(config.settings()) == dashboard.START
    monkeypatch.setattr(repos, "load", lambda: {"my-service": None})     # one of the user's: where they left off
    assert dashboard.start_view(config.settings()) == ""
    monkeypatch.setenv("NNCQ_START", "#v=sym")
    assert dashboard.start_view(config.settings()) == "#v=sym"


def test_without_an_nvidia_gpu_full_mode_is_not_offered(home, monkeypatch, capsys):
    monkeypatch.setattr("nncq.sysutil.gpu_info", lambda: None)
    monkeypatch.setattr(init, "_port_default", lambda cur: cur)
    _answers(monkeypatch, "", "", "", "")                    # port, watch, uml, data: no mode question first
    assert init._write_env(False)
    assert config.read_env_file()["NNCQ_MODE"] == "lite"
    assert "Search mode" not in capsys.readouterr().out
