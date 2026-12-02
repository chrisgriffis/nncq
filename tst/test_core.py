"""Focused tests: chunking, deltas (incl. vector reuse), graph views, degradation notes. No GPU / models needed."""
from __future__ import annotations

import json

import numpy as np
import pytest

from nncq import answers, chunker, config, graph, health, indexer
from nncq.repos import Repo
from nncq.store import Store

CPP = """#include "billing.h"
namespace acct {
struct Account { double balance, rate; };

void
accrue(Account& a, double days)
{
    a.balance += a.rate * days;
}

void
accrueAll(Account* accounts, int n, double days)
{
    for (int i = 0; i < n; ++i)
        accrue(accounts[i], days);
}

int
runBatch()
{
    Account a[4] = {};
    accrueAll(a, 4, 30.0);
    return 0;
}
}
"""

LUA = """local M = {}

local function clamp(v, lo, hi)
  if v < lo then return lo end
  return v
end

function M.open(pool, kind)
  local c = pool:create(kind)
  M.applyDefaults(c)
  return c
end

function M.applyDefaults(c)
  c.retries = clamp(c.retries, 0, 10)
end

return M
"""


def test_namespace_is_split_into_functions_with_full_signatures():
    r = chunker.process("billing.cpp", CPP.encode(), "cpp")
    syms = {c.symbol for c in r.chunks}
    assert {"acct::accrue", "acct::accrueAll", "acct::runBatch", "acct::Account"} <= syms
    assert "acct" not in syms                     # no header-only / punctuation chunks for the namespace
    lines = [(c.start_line, c.end_line) for c in r.chunks]
    assert len(lines) == len(set(lines))          # nothing duplicated
    sig = {s.qualname: s.signature for s in r.symbols}
    assert sig["acct::accrue"] == "void accrue(Account& a, double days)"


def test_lua_methods_and_calls():
    r = chunker.process("pool.lua", LUA.encode(), "lua")
    kinds = {s.qualname: (s.kind, s.parent) for s in r.symbols}
    assert kinds["M.open"] == ("method", "M")
    assert ("M.open", "applyDefaults") in {(e.src, e.dst) for e in r.edges if e.kind == "call"}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "db")
    monkeypatch.setenv("NNCQ_INDEX_PROCS", "1")
    monkeypatch.setenv("NNCQ_DATA", "false")
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "src" / "billing.cpp").write_text(CPP, encoding="utf-8")
    (root / "scripts" / "pool.lua").write_text(LUA, encoding="utf-8")
    r = Repo("t", root)
    indexer.update(r, log=lambda m: None)
    return r


def _store(r):
    return Store(r.db, cache_mb=8)


def test_call_trace_and_called_by(repo):
    st = _store(repo)
    try:
        t = graph.call_trace(st, "accrue")
        assert [f.split()[1] for f in t["stacks"][0]] == ["accrue", "acct::accrueAll", "acct::runBatch"]
        rel = graph.call_trace(st, "clamp", frm="M.open")
        assert rel["from_reaches_to"]
        assert [x.split()[0] for x in graph.called_by(st, "applyDefaults")["callers"]] == ["M.open"]
    finally:
        st.close()


def test_delta_reuses_vectors_and_updates_graph(repo):
    st = _store(repo)
    try:
        ids = dict(st.q("SELECT c.symbol, c.id FROM chunks c"))
        with st.tx() as db:                      # pretend the worker embedded everything
            for cid in ids.values():
                db.execute("UPDATE chunks SET tier=2 WHERE id=?", (cid,))
                db.execute("INSERT INTO vecs(chunk_id, tier, v) VALUES(?,?,?)",
                           (cid, 2, np.ones(4, np.float16).tobytes()))
    finally:
        st.close()
    p = repo.root / "src" / "billing.cpp"
    p.write_text(CPP.replace("int\nrunBatch()", "void\naccrueOne(Account& a, double days)\n{\n    accrue(a, days);\n}\n\n"
                             "int\nrunBatch()"), encoding="utf-8")
    res = indexer.update_paths(repo, ["src/billing.cpp"], log=lambda m: None)
    assert res["changed"] == 1
    st = _store(repo)
    try:
        tiers = dict(st.q("SELECT c.symbol, c.tier FROM chunks c"))
        assert tiers["acct::accrue"] == 2 and tiers["acct::accrueAll"] == 2   # unchanged text: vector kept
        assert tiers["acct::accrueOne"] == 0                                 # new code: pending
        assert any("acct::accrueOne" in c for c in graph.called_by(st, "accrue")["callers"])
        st_, _ = health.compute(st, 2)
        assert any("not embedded yet" in d and "src/billing.cpp" in d for d in st_["degraded"])
        out = health.annotate({}, st, ["src/billing.cpp"], 2, semantic=True)
        assert "1 of 1" in out["index_state"]["affects_these_results"]
        assert "index_state" not in health.annotate({}, st, None, 2, semantic=False)
    finally:
        st.close()


PP = """namespace app {
#if HAS_FEATURE(NEW_PATH)
void Server::onRequest(int a)
#else
void Server::onRequest(int a, int b)
#endif
{
    reply(a);
#if 0
    legacyReply();
#elif defined(USE_TLS)
    tlsReply();
#endif
}

void Server::onClose() { close(); }
}
"""


def test_preprocessor_branches_keep_one_parse_and_recover_the_rest():
    r = chunker.process("server.cpp", PP.encode(), "cpp")
    ext = {s.qualname: (s.start_line, s.end_line) for s in r.symbols}
    assert ext["app::Server::onRequest"] == (3, 14)        # not swallowing onClose
    assert ext["app::Server::onClose"] == (16, 16)
    calls = {(e.src, e.dst) for e in r.edges if e.kind == "call"}
    assert ("app::Server::onRequest", "reply") in calls
    assert ("app::Server::onRequest", "tlsReply") in calls    # from the branch the parser did not see
    assert not any(e.src == "" for e in r.edges if e.kind == "call")


def test_callers_stay_in_the_language_family(repo):
    (repo.root / "scripts" / "jobs.lua").write_text("function nightly(a)\n  accrue(a, 1)\nend\n", encoding="utf-8")
    indexer.update_paths(repo, ["scripts/jobs.lua"], log=lambda m: None)
    st = _store(repo)
    try:
        assert [c.split()[0] for c in graph.called_by(st, "accrue")["callers"]] == ["acct::accrueAll"]
        assert graph.called_by(st, "accrue", caller_path="nothing/here")["callers"] == []
    finally:
        st.close()


def test_shared_names_resolve_to_the_callers_own_class(repo):
    (repo.root / "src" / "shared.cpp").write_text(
        "void A::update() {}\nvoid A::refresh() { update(); }\nvoid B::update() {}\nvoid B::run() { update(); }\n"
        "void Test_A::update() {}\nvoid TEST_F() { A a; a.update(); }\nvoid C::poke(A* a) { a->update(); }\n"
        "void A::flush() { m_child->update(); }\n",
        encoding="utf-8")
    indexer.update_paths(repo, ["src/shared.cpp"], log=lambda m: None)
    st = _store(repo)
    try:
        assert graph.calls(st, "A::refresh")["calls"][0].split(" -> ")[1].startswith("A::update")
        assert "(ambiguous)" in graph.calls(st, "A::flush")["calls"][0]          # m_child->update(): not ours
        rows = graph.called_by(st, "A::update")["callers"]
        names = [r.split()[0] for r in rows]
        assert names[0] == "A::refresh" and set(names[1:3]) == {"A::flush", "C::poke"} and names[3] == "TEST_F"
        assert "[same class]" in rows[0] and not any("[same class]" in r for r in rows[1:])   # flush: m_child->
        assert rows[-1].endswith("(test)")
    finally:
        st.close()


def test_long_answers_are_paged_and_ask_is_served_from_a_larger_k(monkeypatch):
    monkeypatch.setenv("NNCQ_CACHE_MINUTES", "5")
    big = {"tree": "\n".join(f"line {i} " + "x" * 60 for i in range(400)), "note": "n"}
    out = answers.fit(big, "call_tree", 4096)
    assert answers.size(out) <= 4096 and "tree" in out["paged"]
    lines, nxt = out["tree"].split("\n"), out
    while "paged" in nxt:
        nxt = answers.more(nxt["paged"]["tree"].split("'")[1])
        lines += nxt["tree"].split("\n")
    assert lines == big["tree"].split("\n")

    hits = [{"ref": f"c{i}"} for i in range(8)]
    full = {"hits": hits, "links": ["c1 f calls c7 g (line 3)", "c0 f calls c1 g (line 2)"],
            "portfolio": {"shown": "8 of 30 distinct", "areas": ["A: 2 (c0, c1)", "B: 1 (c7)"]}}
    args = {"question": "q", "k": 8, "path": "", "lang": "", "repo": ""}
    key = answers.key("ask", args)
    answers.put(key, args, full)
    small = answers.get(key, {**args, "k": 3})
    assert [h["ref"] for h in small["hits"]] == ["c0", "c1", "c2"]
    assert small["links"] == ["c0 f calls c1 g (line 2)"] and small["portfolio"]["areas"] == ["A: 2 (c0, c1)"]
    assert answers.get(key, {**args, "k": 12}) is None
    answers.bump()
    assert answers.get(key, args) is None


def test_env_inline_comments(tmp_path):
    f = tmp_path / ".env"
    f.write_text('A=1          # port\nB="x # y"\nC=\n# D=4\n', encoding="utf-8")
    assert config.read_env_file(f) == {"A": "1", "B": "x # y", "C": ""}


def test_lite_profile_never_touches_models_and_reports_no_degradation(repo, monkeypatch):
    import sys
    from nncq import ask as asker, search
    monkeypatch.setenv("NNCQ_MODE", "lite")
    monkeypatch.setenv("NNCQ_EMBED_TIER", "2")           # ignored under lite
    s = config.settings()
    assert s.lite and s.embed_tier == 0 and not s.rerank
    monkeypatch.setattr(search, "_model", lambda name: pytest.fail("lite loaded a model"))
    st = _store(repo)
    try:
        out = asker.ask(st, repo.root, "accrue interest on accounts", 5)
        assert "acct::accrue" in [h["sym"] for h in out["hits"]]
        assert out["portfolio"]["strength"].startswith("unrated (lite")
        assert out["interpreted"]["meaning"].startswith("off (lite")
        assert "note" not in out                          # no "no vectors yet" noise in lite
        assert health.compute(st, s.embed_tier) == (None, [])
    finally:
        st.close()
    assert "torch" not in sys.modules and "transformers" not in sys.modules


def test_an_explicit_name_leads_with_its_exact_match_and_a_question_does_not(repo, monkeypatch):
    from nncq import ask as asker
    monkeypatch.setenv("NNCQ_MODE", "lite")
    st = _store(repo)
    try:
        for q, what, at in (("acct::accrueAll", "symbol", "billing.cpp"), ("accrueAll", "symbol", "billing.cpp"),
                            ("M.applyDefaults", "symbol", "pool.lua"), ("pool.lua", "file", "pool.lua"),
                            ("scripts\\pool.lua", "file", "pool.lua")):
            h = asker.ask(st, repo.root, q, 5)["hits"]
            assert (h[0].get("exact"), h[0]["rel"]) == (what, 1.0) and at in h[0]["at"], q
            assert not any(x.get("exact") for x in h[1:]) and len(h) > 1, q      # the ranked hits follow
        for q in ("accrue interest on accounts", "accrue", "nosuchName", "src/pool.lua"):
            out = asker.ask(st, repo.root, q, 5)
            assert "exact" not in out.get("interpreted", {}) and not any(x.get("exact") for x in out["hits"]), q
    finally:
        st.close()


def test_the_bundled_sample_cannot_be_added_as_a_writable_codebase(tmp_path, monkeypatch):
    from nncq import repos
    demo = tmp_path / "demo"
    (demo / "orbitkit" / "src").mkdir(parents=True)
    monkeypatch.setattr(config, "DEMO", demo)
    monkeypatch.setattr(config, "HOME", tmp_path / "home")
    for root in (demo, demo / "orbitkit", demo / "orbitkit" / "src"):
        with pytest.raises(SystemExit, match="read-only"):
            repos.add(root, "mine")


def test_hit_relevance_comes_from_raw_scores_not_rank():
    from nncq.ask import _relevance
    shown = [{"cid": i, "score": 0.0} for i in (1, 2, 3)]
    _relevance(shown, {1: -8.0, 2: -8.0, 3: -2.0}, {}, False)      # BM25: lower is better
    assert [it["rel"] for it in shown] == [1.0, 1.0, 0.25]       # ties stay ties, a weak hit stays weak
    shown = [{"cid": i, "score": s} for i, s in ((1, 8.3), (2, 6.6), (3, 2.1))]
    _relevance(shown, {}, {}, True)                               # reranker logits: strong hits must not all read 100%
    assert shown[0]["rel"] == 1.0 and 0.4 < shown[1]["rel"] < 0.8 and shown[2]["rel"] < 0.2


def test_agents_setup_merges_configs_and_installs_skill(tmp_path, monkeypatch):
    import json
    from nncq import agents
    monkeypatch.setenv("NNCQ_AGENT_HOME", str(tmp_path))
    cfg = tmp_path / ".copilot" / "mcp-config.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"other": {"type": "local", "command": "x"}}}), encoding="utf-8")
    assert agents.run(["copilot", "claude", "vs"], ask=False) == 0
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "nncq"} and data["mcpServers"]["nncq"]["args"] == ["-m", "nncq", "serve", "--stdio"]
    assert (cfg.parent / "mcp-config.json.bak-nncq").exists()
    assert json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))["servers"]["nncq"]["type"] == "stdio"
    for d in (".copilot", ".claude"):
        skill = (tmp_path / d / "skills" / "nncq-user" / "SKILL.md").read_text(encoding="utf-8")
        assert skill.startswith("---\nname: nncq-user\n")
    assert "already configured" in agents.setup("copilot")[0]     # idempotent
    assert agents.run(["nope"], ask=False) == 1

# ---------------------------------------------------------------- codebase profiles

PROFILE = """name = 'acme'
[workspace]
roots = ['{root}']
markers = ['build.txt']
dirs = []
ignore = ['vendor/**']

[[dsl]]
lang = 'idl'
extensions = ['.idl']

[[xref]]
name = 'flows'
glob = '*.flow'
instance = '<step type="(?P<type>[A-Za-z_]+)"'
reference = 'next="(?P<ref>[^"]+)"'
type_suffix = 'Data'
label = 'flow'
"""


@pytest.fixture
def prof(tmp_path, monkeypatch):
    from nncq import profiles
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "db")
    monkeypatch.setattr(config, "PROFILES_DIR", tmp_path / "profiles")
    monkeypatch.setattr(config, "REPOS_FILE", tmp_path / "db" / "repos.json")
    monkeypatch.setenv("NNCQ_INDEX_PROCS", "1")
    monkeypatch.setenv("NNCQ_DATA", "true")
    ws = tmp_path / "acme"
    (ws / "src").mkdir(parents=True)
    (ws / "vendor").mkdir()
    (ws / "build.txt").write_text("", encoding="utf-8")
    (ws / "src" / "order.cpp").write_text("struct Order { void submit(); };\nvoid Order::submit() {}\n", encoding="utf-8")
    (ws / "src" / "order.idl").write_text("struct OrderData {\n  bool paid;\n}\n", encoding="utf-8")
    (ws / "vendor" / "lib.cpp").write_text("void vendored() {}\n", encoding="utf-8")
    (ws / "a.flow").write_text('<step type="OrderData" next="b"/>\n', encoding="utf-8")
    (ws / "b.flow").write_text('<step type="OrderData"/>\n', encoding="utf-8")
    d = config.PROFILES_DIR / "acme"
    d.mkdir(parents=True)
    (d / "profile.toml").write_text(PROFILE.format(root=ws.as_posix()), encoding="utf-8")
    return ws


def test_profile_links_its_workspace_and_drives_dsl_ignore_and_data_rules(prof, tmp_path):
    from nncq import datarefs, profiles, repos, search
    p = profiles.get("acme")
    assert p.root == prof.resolve()
    assert "missing marker" in p.accepts(tmp_path)
    assert "overlaps" in p.accepts(config.ROOT)
    r = repos.get("acme")
    indexer.update(r, log=lambda m: None)
    st = Store(r.db, cache_mb=8)
    try:
        paths = set(st.file_stats())
        assert "src/order.idl" in paths and "vendor/lib.cpp" not in paths
        d = search.find_symbol(st, "OrderData", "", "")
        assert d["match"] == "exact" and "order.idl" in d["definitions"][0]
        uses = json.dumps(datarefs.data_for_code(st, "Order", 10))
        assert "a.flow" in uses and "b.flow" in uses
        assert "a.flow" in json.dumps(datarefs.data_file(st, "b.flow", 10))
    finally:
        st.close()


def test_profile_vcs_field_and_detection(prof, tmp_path):
    from nncq import profiles, repos, vcs
    p = profiles.get("acme")
    assert p.vcs == "" and repos.get("acme").vcs == "none"                   # not set: detected (plain folder)
    f = p.path
    f.write_text(f.read_text(encoding="utf-8").replace("[workspace]\n", "[workspace]\nvcs = 'p4'\n", 1), encoding="utf-8")
    assert profiles.parse(f).vcs == "p4" and repos.get("acme").vcs == "p4"
    assert vcs.for_root(prof, "p4").kind == "p4" and vcs.for_root(prof, "none").kind == "none"
    f.write_text(f.read_text(encoding="utf-8").replace("vcs = 'p4'", "vcs = 'svn'"), encoding="utf-8")
    with pytest.raises(ValueError):
        profiles.parse(f)
    g = tmp_path / "gitws"
    (g / ".git").mkdir(parents=True)
    assert vcs.detect(g) == "git" and vcs.detect(tmp_path / "acme") == "none"
    out = profiles.write("acme3", prof, [], [], vcs="git")
    assert profiles.parse(out).vcs == "git"


def test_profile_export_import_round_trip(prof):
    from nncq import profiles
    f = profiles.export("acme")
    assert f.parent == config.PROFILES_DIR / "archive" and f.suffix == profiles.ARCHIVE_EXT
    with pytest.raises(ValueError):
        profiles.import_(f)
    dst = profiles.import_(f, "acme2")
    assert profiles.get("acme2").root == prof.resolve()
    assert "name = 'acme2'" in (dst / "profile.toml").read_text(encoding="utf-8")


def _answers(monkeypatch, *xs):
    it = iter(xs)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)


def test_init_new_profile_takes_a_pasted_quoted_path_and_asks_for_its_name(prof, tmp_path, monkeypatch):
    from nncq import install as init, profiles
    _answers(monkeypatch, str(tmp_path / "nope"), f'  "{prof}"  ', "acme", "bad name!", "ws1", "Acme game", "", "", "")
    r = init.profile_wizard("", "", ask=True)
    p = profiles.get("ws1")
    assert r.name == "ws1" and p.root == prof.resolve() and p.description == "Acme game"


def test_init_imports_an_exported_profile_and_asks_where_its_workspace_is(prof, tmp_path, monkeypatch):
    import shutil
    import types
    from nncq import install as init, profiles
    src = config.PROFILES_DIR / "acme" / "profile.toml"
    src.write_text(src.read_text(encoding="utf-8").replace(prof.as_posix(), "Z:/elsewhere/acme"), encoding="utf-8")
    f = profiles.export("acme")
    shutil.rmtree(src.parent)
    _answers(monkeypatch, f'"{f}"', str(tmp_path), str(prof))      # import; wrong folder (no marker); right one
    a = types.SimpleNamespace(yes=False, profile="", name="", workspace="", dirs=None)
    r = init._workspace(a)
    assert r.name == "acme" and r.root == prof.resolve()
    assert profiles.get("acme").roots[0] == str(prof.resolve()).replace("\\", "/")


def test_demo_is_a_self_contained_home(tmp_path, monkeypatch):
    from nncq import profiles, repos
    monkeypatch.delenv("NNCQ_WORKSPACE_ORBITKIT", raising=False)
    monkeypatch.delenv("NNCQ_PORT", raising=False)
    monkeypatch.delenv("NNCQ_MODE", raising=False)
    monkeypatch.delenv("NNCQ_TOUR", raising=False)
    try:
        config.use_home(config.DEMO)
        assert config.home_args() == ["--home", str(config.DEMO.resolve())]
        assert config.PROFILES_DIR == config.DEMO / "profiles" and config.DATA_DIR == config.DEMO / "cache" / "db"
        assert config.settings().lite and config.settings().port == 16628           # from demo/.env
        assert config.settings().tour == "refresh"
        r = repos.get()
        assert r.name == "orbitkit" and r.root == (config.DEMO / "orbitkit").resolve()   # relative to the home
        assert r.db == config.DEMO / "cache" / "db" / "orbitkit" / "index.db"
        assert "overlaps" in r.profile.accepts(config.DEMO)              # only workspaces below demo/ are allowed
        assert profiles.archive_dir() == config.DEMO / "profiles" / "archive"
    finally:
        config.use_home(config.ROOT)
    assert config.home_args() == [] and "orbitkit" not in profiles.load_all()


def test_guided_tour_replays_on_hard_refresh_only_when_set(monkeypatch):
    from nncq import dashboard
    hard, soft = {"cache-control": "no-cache", "pragma": "no-cache"}, {"cache-control": "max-age=0"}
    monkeypatch.setenv("NNCQ_TOUR", "refresh")
    s = config.settings()
    assert dashboard.page_cfg(s, hard)["hard"] and not dashboard.page_cfg(s, soft)["hard"]
    for v in ("first", "off", "bogus"):
        monkeypatch.setenv("NNCQ_TOUR", v)
        s = config.settings()
        assert s.tour == ("first" if v == "bogus" else v) and not dashboard.page_cfg(s, hard)["hard"]


def test_shared_link_previews_point_at_the_public_host():
    from starlette.requests import Request
    from nncq import dashboard

    def req(*headers):
        return Request({"type": "http", "scheme": "http", "server": ("127.0.0.1", 8080), "path": "/", "query_string": b"",
                        "headers": [(k.encode(), v.encode()) for k, v in (("host", "127.0.0.1:8080"), *headers)]})
    assert 'og:image" content="http://127.0.0.1:8080/og.jpg"' in dashboard.share_meta(req())
    behind = dashboard.share_meta(req(("x-forwarded-proto", "https"), ("x-forwarded-host", "demo.example")))
    assert 'og:url" content="https://demo.example/"' in behind and 'content="https://demo.example/og.jpg"' in behind
    assert "<script" not in dashboard.share_meta(req(("x-forwarded-host", '"><script>x</script>')))


@pytest.mark.parametrize("body, nncq", [(b'{"ok": true, "pid": 42, "mode": "stdio"}', True), (b"<html>", False)])
def test_a_port_held_by_another_program_is_not_called_another_nncq(body, nncq):
    import http.server
    import threading
    from nncq import server

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        who = server._holder(srv.server_address[1])
    finally:
        srv.shutdown()
    assert who.startswith("another nncq (pid 42") if nncq else who == "another program, not nncq"


def test_results_citing_files_changed_on_disk_are_flagged(repo):
    st = _store(repo)
    try:
        assert health.divergence(st, repo.root, ["src/billing.cpp"]) == []
        (repo.root / "src" / "billing.cpp").write_text(CPP + "\n// edited\n", encoding="utf-8")
        (repo.root / "scripts" / "pool.lua").unlink()
        div = health.divergence(st, repo.root, health.result_paths(
            {"results": [{"path": "src/billing.cpp"}, {"file": "scripts/pool.lua"}]}))
        assert [d["path"] for d in div] == ["src/billing.cpp", "scripts/pool.lua"]
        assert div[1]["state"] == "missing on disk"
    finally:
        st.close()


def test_public_mode_is_read_only(monkeypatch):
    import asyncio
    from nncq import server
    monkeypatch.setenv("NNCQ_PUBLIC", "1")
    mcp = server.build()
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names and "ask" in names and "uml_view" in names and not names & server.PUBLIC_DROP
    assert asyncio.run(server.web_tool("uml_build", {}))["error"].startswith("not available")
    assert server.control("pause")["error"] and not server.worker.paused()


def test_sample_codebase_is_reachable_by_name_and_read_only(prof, tmp_path, monkeypatch):
    import asyncio
    from nncq import dashboard, repos, server
    monkeypatch.setattr(repos, "_sample", {})
    monkeypatch.delenv("NNCQ_PUBLIC", raising=False)
    s = repos.get(repos.SAMPLE)
    assert s.sample and s.db == config.DEMO / "cache" / "db" / "orbitkit" / "index.db"
    assert repos.SAMPLE not in repos.load() and repos.sample_name() == "orbitkit"       # not a default, not watched
    cfg = dashboard.page_cfg(config.settings(), {})
    assert cfg["sample"] == "orbitkit" and cfg["add"]
    mcp = server.build()
    for tool, args in (("update_index", {"mode": "delta"}), ("uml_upsert", {"spec": {}}), ("uml_delete", {"key": "x"})):
        out = asyncio.run(mcp.call_tool(tool, {"repo": "orbitkit", **args}))
        assert repos.READ_ONLY in json.dumps(out[-1] if isinstance(out, tuple) else [c.text for c in out]), tool
    other = tmp_path / "orbitkit"
    other.mkdir()
    with pytest.raises(SystemExit, match="sample"):
        repos.add(other)
    with pytest.raises(SystemExit, match="bad name"):
        repos.add(prof, "a b")


def test_the_demo_home_turns_down_writes_except_to_its_seeder(monkeypatch):
    import asyncio
    from nncq import repos, server
    monkeypatch.delenv("NNCQ_PUBLIC", raising=False)
    monkeypatch.delenv("NNCQ_DEMO_SEED", raising=False)
    monkeypatch.delenv("NNCQ_WORKSPACE_ORBITKIT", raising=False)
    try:
        config.use_home(config.DEMO)
        assert repos.locked() and repos.get().read_only == repos.DEMO_READ_ONLY     # uml_upsert / delete, save, vcs
        mcp = server.build()
        for tool, args in (("update_index", {"mode": "delta"}), ("update_index", {"mode": "pause"}),
                           ("uml_build", {}), ("export_index", {}), ("import_index", {"file": "x.nncqindex"}),
                           ("index_repo", {"path": str(config.DEMO / "orbitkit")})):
            out = asyncio.run(mcp.call_tool(tool, args))
            assert repos.DEMO_READ_ONLY in json.dumps(out[-1] if isinstance(out, tuple) else [c.text for c in out]), tool
        assert server.control("pause")["error"] == repos.DEMO_READ_ONLY and not server.worker.paused()
        monkeypatch.setenv("NNCQ_DEMO_SEED", "1")
        assert not repos.locked() and not repos.get().read_only
    finally:
        config.use_home(config.ROOT)
    assert not repos.locked()


def test_without_the_demo_folder_nothing_breaks_and_there_is_no_tour(prof, tmp_path, monkeypatch):
    from nncq import dashboard, repos, sample, server
    monkeypatch.setattr(config, "DEMO", tmp_path / "no-demo")
    monkeypatch.setattr(repos, "_sample", {})
    monkeypatch.delenv("NNCQ_PUBLIC", raising=False)
    monkeypatch.setenv("NNCQ_TOUR", "refresh")
    assert repos.sample() is None and repos.sample_name() == "" and not sample.prepare()
    cfg = dashboard.page_cfg(config.settings(), {"cache-control": "no-cache"})
    assert cfg["sample"] == "" and cfg["add"] and not cfg["demo"]       # no sample: the page hides Tour, never starts it
    with pytest.raises(KeyError):
        repos.get(repos.SAMPLE)
    snap = server.snapshot()
    assert "acme" in [r["name"] for r in snap["repos"]] and not any(r.get("sample") for r in snap["repos"])
    repos.add(tmp_path / "acme")                                          # adding codebases is unaffected


def test_add_a_codebase_probe_counts_code_and_spots_an_added_folder(prof, tmp_path):
    from nncq import repos, server
    ws = tmp_path / "proj"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "b.cpp").write_text("int b() { return 2; }\n", encoding="utf-8")
    (ws / "notes.txt").write_text("not code\n", encoding="utf-8")
    j = server.probe(f'"{ws}"')
    assert j["name"] == "proj" and j["files"] == 2 and set(j["langs"]) == {"python", "cpp"} and "src" in j["folders"]
    assert server.probe(str(tmp_path / "nope"))["error"].startswith("not a folder")
    repos.add(ws)
    assert server.probe(str(ws))["exists"]


SHARE_SRC = '''"""Module {i} of the share test codebase."""


def compute_{i}(value, factor={i}):
    """Scale a value; ZEBRA_QUOKKA_{i} marks this text."""
    total = value * factor
    for step in range(3):
        total += step
    return total


class Worker{i}:
    def run(self, items):
        return [compute_{i}(x) for x in items]
'''


@pytest.fixture
def shared(prof, tmp_path, monkeypatch):
    """An indexed codebase 'proj' (10 anchor-sized files), its export, and a teammate's copy of the code."""
    import shutil
    from nncq import repos, share
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setenv("NNCQ_MODE", "lite")
    ws = tmp_path / "proj"
    (ws / "pkg").mkdir(parents=True)
    for i in range(10):
        (ws / "pkg" / f"mod{i}.py").write_text(SHARE_SRC.format(i=i), encoding="utf-8")
    r = repos.add(ws, "proj")
    indexer.update(r, log=lambda m: None)
    out = share.export(r, ["uml"], tmp_path / "out", log=lambda m: None)
    mate = tmp_path / "mate" / "proj"
    shutil.copytree(ws, mate)
    return r, mate, out


def _facts(name, q="quokka"):
    from nncq import repos, search
    st = Store(repos.get(name).db, cache_mb=8)
    try:
        hits = [(h["path"], h["symbol"], h["code"]) for h in search.search(st, q, 20)["results"]]
        return hits, sorted(st.q("SELECT f.path, s.qualname, s.signature FROM symbols s JOIN files f ON f.id=s.file_id"))
    finally:
        st.close()


def test_index_export_carries_no_source_and_imports_into_the_same_code(shared, tmp_path):
    from nncq import share
    r, mate, out = shared
    f = __import__("pathlib").Path(out["file"])
    assert out["anchors"] == 10 and out["need"] == 8 and f.suffix == share.EXT
    hdr, raw, off = share.read_header(f)
    _, key = share._anchors(hdr, mate)
    db = tmp_path / "inner.db"
    with open(f, "rb") as fh:
        fh.seek(off)
        share._unpack(fh, key, bytes.fromhex(hdr["nonce"]), __import__("hashlib").sha256(raw).digest(), db)
    for blob in (f.read_bytes(), db.read_bytes()):
        assert b"ZEBRA_QUOKKA" not in blob and b"value * factor" not in blob and str(r.root).encode() not in blob
    chk = share.check(f, str(mate), "proj2")
    assert chk["ok"] and chk["anchors"] == "10/10 anchors match (need 8)" and not chk["has_index"]
    res = share.import_(f, str(mate), "proj2", log=lambda m: None)
    assert res["reparse"] == 0 and res["update"]["changed"] == 0
    assert _facts("proj2") == _facts("proj") and _facts("proj")[0]
    with pytest.raises(ValueError, match="already has an index"):
        share.import_(f, str(mate), "proj2", log=lambda m: None)
    with pytest.raises(ValueError, match="sample"):
        share.import_(f, name="orbitkit", log=lambda m: None)


def test_index_import_needs_most_anchor_files_and_reparses_what_differs(shared):
    from nncq import repos, search, share
    r, mate, out = shared
    (mate / "pkg" / "mod3.py").write_text(SHARE_SRC.format(i=3) + "\n\ndef brand_new_fn():\n    return 7\n",
                                          encoding="utf-8")
    res = share.import_(out["file"], str(mate), "proj2", log=lambda m: None)
    assert res["reparse"] == 1 and res["update"]["changed"] == 1
    st = Store(repos.get("proj2").db, cache_mb=8)
    try:
        assert search.find_symbol(st, "brand_new_fn")["match"] == "exact"
    finally:
        st.close()
    for i in (5, 6):
        (mate / "pkg" / f"mod{i}.py").write_text(SHARE_SRC.format(i=i).replace("range(3)", "range(4)"),
                                                 encoding="utf-8")
    chk = share.check(out["file"], str(mate), "proj3")
    assert not chk["ok"] and chk["match"] == 7 and "only 7 of 10" in chk["error"]
    with pytest.raises(ValueError, match="only 7 of 10"):
        share.import_(out["file"], str(mate), "proj3", log=lambda m: None)
