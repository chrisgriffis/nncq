"""Status dashboard: one self-contained page (no CDN, works air-gapped) that polls /api/status.

Served by the MCP server process itself (server.py), so it lives and dies with it: in stdio mode the owning
MCP process keeps a bare listening socket on NNCQ_PORT and starts this web app on the first request.
"""
from __future__ import annotations

import json

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from nncq import config

NO_STORE = {"Cache-Control": "no-store"}    # pages embed the server's code: a restarted server must never show a stale page
OG_IMG = config.ROOT / "docs" / "img" / "og.jpg"     # the link-preview picture (tools/banner.py)
SHARE_TITLE = "nncq · no-net-code-query"
SHARE_TEXT = ("Semantic search and model maker for your codebase: a locally indexed, air-gapped RAG + AST MCP server, "
              "with a UX.")


def share_meta(request: Request) -> str:
    """Open Graph / Twitter card tags, so a shared link to the dashboard previews with a title, a line and og.jpg.
    Image URLs must be absolute; behind a hosting proxy the scheme comes from X-Forwarded-Proto."""
    from html import escape
    h = request.headers
    proto = (h.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    base = f"{proto}://{h.get('x-forwarded-host') or h.get('host') or request.url.netloc}"
    tags = [("property", "og:type", "website"), ("property", "og:site_name", "nncq"),
            ("property", "og:title", SHARE_TITLE), ("property", "og:description", SHARE_TEXT),
            ("name", "description", SHARE_TEXT), ("property", "og:url", base + "/")]
    if OG_IMG.is_file():
        tags += [("property", "og:image", base + "/og.jpg"), ("property", "og:image:width", "1200"),
                 ("property", "og:image:height", "630"), ("property", "og:image:alt", "nncq: the dashboard on a sample codebase"),
                 ("name", "twitter:card", "summary_large_image")]
    return "".join(f'<meta {k}="{n}" content="{escape(v, quote=True)}">' for k, n, v in tags)


# the view a bare URL opens on while the sample is the only codebase (a new install, the demo): Model explorer on the
# class view of python/orbitkit_tools/frames.py, Symbol explorer on DecodeResult in Decoder.h, the guided tour's
# question in the ask box, symbol tab, panes synced. NNCQ_START replaces it.
START = ("#m=%2Fuml%2Fview%2Fview%253Aclass%253A*%257Cpath%253Dpython%252Forbitkit_tools%252Fframes.py"
         "&s=orbitkit%3A%3Atelemetry%3A%3ADecodeResult"
         "&p=libs%2Ftelemetry%2Finclude%2Forbitkit%2Ftelemetry%2FDecoder.h&q=where+are+frames+with+a+bad+CRC+dropped&v=sym")


def start_view(s: config.Settings) -> str:
    """NNCQ_START, else START while the sample is the only codebase; '' once there is one of the user's (a bare URL
    then opens where they left off)."""
    if s.start:
        return s.start
    from nncq import repos
    return START if repos.sample_name() and set(repos.load()) <= {repos.SAMPLE} else ""


def routes(snapshot, control, tool=None) -> list[Route]:
    """snapshot() -> dict for /api/status; control(action, repo) -> dict for POST /api/<action>;
    tool(name, args) -> awaitable dict for POST /api/tool/<name> (the search and symbol pages)."""
    async def page(request: Request):
        from nncq.codeview import codeview_js
        html = HTML.replace("/*__CODEVIEW__*/", codeview_js())
        s = config.settings()
        js = f"<script>window.NNCQ_CFG={json.dumps(page_cfg(s, request.headers))}</script>"
        if (sv := start_view(s)).startswith("#"):         # the view a bare URL opens on
            js += f"<script>if(!location.hash)history.replaceState(null,'',location.pathname+location.search+{json.dumps(sv)})</script>"
        html = html.replace("<title>nncq</title>", "<title>nncq</title>" + share_meta(request), 1)
        return HTMLResponse(html.replace("<style>", js + "<style>", 1), headers=NO_STORE)

    async def og_img(request: Request):
        if not OG_IMG.is_file():
            return Response("no preview image", status_code=404)
        return FileResponse(OG_IMG, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    async def status(request: Request):
        import anyio
        return JSONResponse(await anyio.to_thread.run_sync(snapshot))

    async def act(request: Request):
        import anyio
        action, repo = request.path_params["action"], request.query_params.get("repo", "")
        try:
            args = await request.json() if action in ("probe", "add", "browse", "export", "icheck", "import") else None
        except ValueError:
            args = None
        return JSONResponse(await anyio.to_thread.run_sync(control, action, repo, args if isinstance(args, dict) else None))

    async def call(request: Request):
        try:
            args = await request.json()
        except ValueError:
            args = {}
        if tool is None or not isinstance(args, dict):
            return JSONResponse({"error": "tools are not available"}, status_code=400)
        return JSONResponse(await tool(request.path_params["name"], args))

    return [Route("/", page), Route("/dashboard", page), Route("/og.jpg", og_img), Route("/api/status", status),
            Route("/api/tool/{name}", call, methods=["POST"]), Route("/api/{action}", act, methods=["POST"])]


def hard_refresh(headers) -> bool:
    """Ctrl+F5 / Ctrl+Shift+R: browsers send no-cache; a plain reload sends max-age=0, a first visit neither."""
    return any("no-cache" in headers.get(h, "").lower() for h in ("cache-control", "pragma"))


def page_cfg(s: config.Settings, headers) -> dict:
    """What the page needs from the server: the guided tour setting (NNCQ_TOUR), whether this load is a hard
    refresh that should replay it, lite mode (the tour then explains semantic search instead of showing it), the
    sample codebase the tour runs on and the view it ends on (START), and whether codebases can be added from the page (not in the demo home or a
    public demo: demo mode, which the title bar tags)."""
    from nncq import repos
    demo = s.public or config.HOME.resolve() == config.DEMO.resolve()
    return {"tour": s.tour, "hard": s.tour == "refresh" and hard_refresh(headers), "lite": s.lite,
            "sample": repos.sample_name(), "add": not demo, "demo": demo, "show": START}


def app(snapshot, control, tool=None, extra: list[Route] | None = None) -> Starlette:
    return Starlette(routes=routes(snapshot, control, tool) + (extra or []))


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>nncq</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#0d0f13;--panel:#151821;--panel2:#0b0d11;--line:#232733;--fg:#d7dae0;--dim:#7d8490;--acc:#5aa9ff;--ok:#4cc38a;
--warn:#e5a50a;--bad:#ef5b5b;--t0:#262b36;--t1:#3d7bd9;--t2:#4cc38a;font:13px/1.4 ui-sans-serif,Segoe UI,system-ui,sans-serif}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);height:100vh;display:flex;flex-direction:column;overflow:hidden}
button,select,input{font:inherit;color:var(--fg)}
button{background:#1d2230;border:1px solid var(--line);border-radius:6px;padding:4px 10px;cursor:pointer}button:hover{border-color:var(--acc)}
select{background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:4px 6px}
.dim{color:var(--dim)}.mono{font-family:ui-monospace,Cascadia Mono,Consolas,monospace;font-size:12px}.err{color:var(--bad)}
#banner{display:none;background:#3a1414;color:#ffb4b4;padding:7px 16px}
svg{display:block}
/* three panes: dashboard | Symbol explorer | Model explorer (iframe of /views?embed=1); collapsible, resizable */
#page{flex:1;min-height:0;display:flex;padding:8px 6px}
.xp{position:relative;display:flex;flex-direction:column;min-width:240px;min-height:0;overflow:hidden}
.xp.col{flex:0 0 28px!important;min-width:0;cursor:pointer;background:none!important;border:0!important}
.xp.col>:not(.strip){position:absolute!important;left:-99999px;top:0;width:900px;height:700px;visibility:hidden}
.strip{display:none;flex:1;writing-mode:vertical-rl;align-items:center;justify-content:flex-start;gap:8px;padding:10px 0;background:var(--panel);border:1px solid var(--line);
 border-radius:10px;color:var(--dim);font-size:12px;letter-spacing:.03em;user-select:none}.strip:before{content:'»';font-size:13px}
.xp.col>.strip{display:flex}.xp.col:hover>.strip{color:var(--fg);border-color:var(--acc)}
.xs{flex:0 0 8px;cursor:col-resize;position:relative}.xs:hover:after,.xs.on:after{content:'';position:absolute;left:3px;top:0;bottom:0;width:2px;background:var(--acc);border-radius:1px}
.xs.off{cursor:default;pointer-events:none}body.drag{cursor:col-resize;user-select:none}body.drag iframe{pointer-events:none}
.xc{padding:0 7px;line-height:18px;color:var(--dim);flex:none}.xc:hover{color:var(--fg)}
.cw{position:relative;display:flex;flex:1;min-width:0}.cw>input{flex:1;min-width:0;padding-right:26px!important}
.cx{position:absolute;right:6px;top:50%;transform:translateY(-50%);color:var(--dim);cursor:pointer;font-size:16px;line-height:1;display:none;padding:0 4px;user-select:none}.cx:hover{color:var(--fg)}
.pt{font-size:12px;font-weight:600;white-space:nowrap}
.tagl{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.hl{display:flex;gap:12px;font-size:12px;white-space:nowrap;padding-left:10px;margin-left:2px;border-left:1px solid var(--line)}.hl a{color:var(--acc);cursor:pointer;text-decoration:none}.hl a:hover{text-decoration:underline}a.rdme{color:var(--acc);cursor:pointer}
.hov{position:fixed;inset:0;z-index:1000;background:rgba(4,6,9,.72);display:flex;align-items:center;justify-content:center}.hov[hidden]{display:none}
.hbox{background:var(--panel);border:1px solid var(--line);border-radius:10px;width:min(780px,calc(100% - 40px));max-height:calc(100% - 60px);overflow:auto;padding:16px 22px 18px;font-size:13px;line-height:1.55;box-shadow:0 14px 44px #000b}
.hbox h2{font-size:16px;margin:0 0 4px}.hbox h3{font-size:13px;margin:14px 0 2px;color:var(--acc)}.hbox ul{margin:2px 0;padding-left:18px}.hbox p{margin:4px 0}.hbox .dim{color:var(--dim)}
.hbox kbd{font-family:Consolas,monospace;font-size:11px;padding:0 5px;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;background:var(--panel2)}
.hov{cursor:pointer}.hbox a,.hbox button{cursor:pointer}.htour{display:inline-block;margin:8px 0 2px;padding:5px 14px;border-radius:7px;background:#1d3a66;border:1px solid var(--acc);color:var(--fg);font-weight:600;text-decoration:none}.htour:hover{background:#24487e}.htour[hidden]{display:none}
#rsel{max-width:170px;padding:0 4px;font-size:12px;height:20px}#rsel[hidden]{display:none}#rsel option:disabled{color:#6b7280}
#demotag{margin-left:8px;font-size:12px;font-weight:800;letter-spacing:.1em;color:#9aa3b2;background:#262a33;border:1px solid #3a404c;border-radius:4px;padding:1px 6px;cursor:help;white-space:nowrap}#demotag[hidden]{display:none}
/* Add a codebase: a folder, checked by the server as you type (file count, languages, a matching profile) */
.rbox{position:relative;width:min(1180px,calc(100% - 40px));max-height:calc(100% - 40px);overflow:auto;padding:20px 26px 18px;border-radius:14px;font-size:13px;line-height:1.5;cursor:default;
 background:radial-gradient(1200px 260px at 0 0,#2dd4bf1c,transparent 60%),radial-gradient(900px 260px at 100% 0,#f472b61c,transparent 60%),radial-gradient(900px 300px at 50% 100%,#a78bfa14,transparent 70%),var(--panel);
 border:1px solid #2f3646;box-shadow:0 18px 60px #000c}
.rbox::before{content:"";position:absolute;left:0;right:0;top:0;height:3px;border-radius:14px 14px 0 0;background:linear-gradient(90deg,#2dd4bf,#5aa9ff,#4cc38a,#a78bfa,#f472b6,#e5a50a)}
.rhead{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}.rhead h2{margin:0;font-size:22px;letter-spacing:.2px}.rhead .dim{color:var(--dim);font-size:12px}
.rtag{align-self:center;font-weight:800;font-size:12px;letter-spacing:1.5px;padding:3px 9px;border-radius:6px;color:#0d0f13;background:linear-gradient(90deg,#2dd4bf,#a78bfa,#f472b6)}
.rlead{font-size:15px;margin:8px 0 14px;color:var(--fg)}.rlead b{background:linear-gradient(90deg,#5aa9ff,#a78bfa,#f472b6);-webkit-background-clip:text;background-clip:text;color:transparent}
.rcost{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:0 0 14px}
.rcost div{padding:9px 12px;border-radius:10px;border:1px solid color-mix(in srgb,var(--c) 45%,transparent);background:color-mix(in srgb,var(--c) 10%,transparent)}
.rcost b{display:block;font-size:20px;color:var(--c);font-family:Consolas,monospace}.rcost span{color:var(--dim);font-size:12px}
.rgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.rgrid section{padding:10px 14px 8px;border-radius:10px;border:1px solid #2a2f3d;border-top:3px solid var(--c);background:linear-gradient(180deg,color-mix(in srgb,var(--c) 13%,transparent),transparent 55%),var(--panel2)}
.rgrid h3{margin:0 0 4px;font-size:15px;color:var(--c);display:flex;align-items:center;gap:8px}
.rgrid h3 i{font-style:normal;font-size:11px;font-weight:800;width:20px;height:20px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;color:#0d0f13;background:var(--c)}
.rgrid ul{margin:0;padding-left:16px}.rgrid li{margin:3px 0}.rgrid li::marker{color:var(--c)}.rgrid li b{color:color-mix(in srgb,var(--c) 70%,#fff)}
.rfoot{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}.rfoot span{flex:1;min-width:300px}.rfoot span b{color:#e5a50a}.rfoot .htour{margin:0}.rfoot a{cursor:pointer}
.rbox kbd{font-family:Consolas,monospace;font-size:11px;padding:0 5px;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;background:var(--panel2)}
@media (max-width:900px){.rgrid{grid-template-columns:1fr 1fr}.rcost{grid-template-columns:repeat(3,1fr)}}
.dlg{cursor:default}.dlg .hbox{width:min(600px,calc(100% - 40px))}.dform label{display:block;margin:10px 0 0;font-weight:600;font-size:12px}
.dform input{display:block;width:100%;margin-top:4px;background:var(--panel2);border:1px solid var(--line);border-radius:6px;padding:6px 9px;font-weight:400}
.dform input:focus{outline:none;border-color:var(--acc)}.dform .arow{display:flex;gap:6px;margin-top:4px}.dform .arow input{flex:1;margin-top:0}#aprobe{min-height:20px;margin-top:6px;font-size:12px}#aprobe a{color:var(--acc);cursor:pointer;margin-right:7px}#aprobe a.on{font-weight:700;text-decoration:underline}
.dform .afoot{display:flex;align-items:center;gap:8px;margin-top:16px}.dform .afoot .err{flex:1;font-size:12px}.dform button.pri{background:#1d3a66;border-color:var(--acc);font-weight:600}.dform button:disabled{opacity:.5;cursor:default}
/* Export / Import an index: the parts as checkboxes, the import's anchor precheck */
.dform .xparts{display:grid;grid-template-columns:1fr 1fr;gap:0 16px;margin-top:8px}.dform label.ck{display:flex;align-items:center;gap:7px;margin:5px 0 0;font-weight:400;font-size:13px}
.dform label.ck input{display:inline-block;width:auto;margin:0}.xtag{display:inline-block;margin-left:8px;padding:1px 6px;border-radius:4px;background:#3a2d08;color:var(--warn);font-size:10px;font-weight:700;letter-spacing:.06em;vertical-align:middle;line-height:1.5}a.xtag{cursor:pointer;text-decoration:none}a.xtag:hover{background:#4a3a0c}.dlg .hx{float:right;background:none;border:0;color:var(--dim);font-size:20px;line-height:1;padding:0 2px;cursor:pointer}.dlg .hx:hover{color:var(--fg)}#sov ul{margin:8px 0;padding-left:18px}#sov li{margin:5px 0}.dform label.ck.off{opacity:.45}.dform label.ck[hidden]{display:none}#xres,#icheck{min-height:20px;margin-top:8px;font-size:12px;overflow-wrap:anywhere}
/* guided tour: a blurred shade with a spotlight hole (clip-path, evenodd) over the live UI, and a card beside it;
   a click anywhere (but a link / button / checkbox) advances */
#tour{position:fixed;inset:0;z-index:2000;cursor:pointer}#tour[hidden]{display:none}
#tsh{position:absolute;inset:0;background:rgba(6,8,12,.62);backdrop-filter:blur(1.5px) grayscale(.55);-webkit-backdrop-filter:blur(1.5px) grayscale(.55);transition:clip-path .45s ease,background .45s}
#tour.full #tsh{background:rgba(6,8,12,.45);backdrop-filter:blur(6px) grayscale(.7);-webkit-backdrop-filter:blur(6px) grayscale(.7)}
#tour.full.tease #tsh{background:rgba(6,8,12,.3);backdrop-filter:blur(2.5px);-webkit-backdrop-filter:blur(2.5px)}
#tour{--cc:var(--acc)}#tring{position:absolute;border:2px solid var(--cc);border-radius:10px;box-shadow:0 0 22px color-mix(in srgb,var(--cc) 33%,transparent);transition:left .45s ease,top .45s ease,width .45s ease,height .45s ease,opacity .3s;pointer-events:none}#tour.full #tring{opacity:0}#tour.pair #tring{animation:tpulse 1.2s ease-in-out infinite}   /* with a second spotlight, both throb together */
.tring2{position:absolute;border:2px solid var(--cc);border-radius:8px;pointer-events:none;animation:tpulse 1.2s ease-in-out infinite}#tour.full .tring2{display:none}
@keyframes tpulse{0%,100%{box-shadow:0 0 18px color-mix(in srgb,var(--cc) 67%,transparent)}50%{box-shadow:0 0 3px color-mix(in srgb,var(--cc) 20%,transparent);border-color:color-mix(in srgb,var(--cc) 47%,transparent)}}
#tmenu{position:absolute;background:var(--panel2);border:1px solid var(--acc);border-radius:6px;padding:3px 0;font-size:12px;box-shadow:0 8px 24px #000a;pointer-events:none}#tmenu[hidden]{display:none}
#tmenu div{padding:3px 14px 3px 10px;white-space:nowrap}#tmenu .on{background:#1d3a66}#tmenu .off{color:#6b7280}#tmenu .tx{padding:0}
#tcard{position:absolute;width:min(410px,calc(100vw - 32px));background:var(--panel);border:1px solid #2d4a77;border-radius:12px;padding:13px 18px 11px;box-shadow:0 18px 50px #000d;transition:left .45s ease,top .45s ease,opacity .2s;font-size:13px;line-height:1.55}
#tour.full #tcard{width:min(660px,calc(100vw - 32px));padding:26px 32px 18px;font-size:14px}
#tour.busy #tcard{opacity:.55}
#tcard .tk{font-size:11px;color:var(--dim);letter-spacing:.05em;text-transform:uppercase}
#tcard h3{margin:2px 0 6px;font-size:16px}#tour.full #tcard h3{font-size:24px;margin-bottom:10px}#tcard h3 small{font-size:13px;font-weight:400;color:var(--dim)}
#tcard p{margin:7px 0}#tcard ul{margin:6px 0;padding-left:18px}#tcard li{margin:3px 0}#tcard b{color:#fff}#tcard em{color:var(--acc);font-style:normal}
#tcard code{font-family:ui-monospace,Cascadia Mono,Consolas,monospace;font-size:12px;background:var(--panel2);border:1px solid var(--line);border-radius:4px;padding:0 5px}
#tcard .tlead{font-size:15px;line-height:1.6}#tcard .tpun{color:var(--fg);font-weight:600}
#tcard .tfoot{display:flex;align-items:center;gap:8px;margin-top:12px;flex-wrap:wrap}
#tcard .tdots{display:flex;gap:5px;margin-right:4px}#tcard .tdots i{width:7px;height:7px;border-radius:50%;background:var(--t0)}#tcard .tdots i.done{background:var(--dc);opacity:.45}#tcard .tdots i.on{background:var(--dc);box-shadow:0 0 0 2px color-mix(in srgb,var(--dc) 30%,transparent)}
#tcard{box-shadow:inset 3px 0 0 var(--cc),0 18px 50px #000d;border-color:color-mix(in srgb,var(--cc) 40%,#2d4a77)}#tour:not(.full) #tcard .tk{color:var(--cc)}
#tcard code{background:color-mix(in srgb,var(--cc) 10%,var(--panel2));border-color:color-mix(in srgb,var(--cc) 35%,var(--line))}
#tcard .thero{font-size:34px!important;display:flex;align-items:center;gap:12px;margin:0 0 2px!important;letter-spacing:-.01em}#tcard .thero small{font-size:17px!important;margin-top:8px}
#tcard .tdot{width:14px;height:14px;border-radius:50%;background:#4cc38a;box-shadow:0 0 0 4px #4cc38a33;flex:none}
#tcard .tsub{font-size:17px;color:var(--fg);margin:0 0 8px}
#tcard ul.tval{display:grid;grid-template-columns:max-content 1fr;gap:9px 12px;list-style:none;padding:0;margin:14px 0 12px;align-items:baseline}#tcard ul.tval li{display:contents}
#tcard .pill{justify-self:start;font-size:12px;font-weight:600;line-height:1.5;padding:1px 10px;border-radius:999px;color:var(--c);border:1px solid color-mix(in srgb,var(--c) 70%,transparent);background:color-mix(in srgb,var(--c) 14%,transparent);white-space:nowrap}
#tcard .hint{font-size:11px;color:var(--dim);margin-left:auto}#tcard button.pri{background:#1d3a66;border-color:var(--cc);font-weight:600}
#tcard .tagain{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--dim);cursor:pointer}#tcard .tagain input{accent-color:var(--acc);margin:0}
#tcard .tauto{margin-left:auto}#tcard .tprog{position:absolute;left:14px;right:14px;bottom:5px;height:2px;border-radius:2px;background:var(--acc);opacity:.55;transform-origin:left;transform:scaleX(0)}
#tcard .tprog{background:var(--cc)}#tour.auto #tcard .tprog{animation:tprog var(--td,4s) linear forwards}@keyframes tprog{to{transform:scaleX(1)}}
#tcard a.trm{color:var(--acc)}#tcard kbd{font-family:Consolas,monospace;font-size:11px;padding:0 5px;border:1px solid var(--line);border-bottom-width:2px;border-radius:4px;background:var(--panel2)}
:root{--hc:#ffffff;--hcfg:#000000}
.unf{display:none;font-size:11px;line-height:16px;padding:0 8px;border-radius:9px;background:var(--hc);color:var(--hcfg);border:0;font-weight:600;cursor:pointer;flex:none}.unf:hover{opacity:.85}
body.pf-on .unf{display:inline-block}body.pf-on #qpath{outline:2px solid var(--hc);outline-offset:-2px}body.pf-on .pf-aff{outline:2px solid var(--hc);outline-offset:-2px}
#right:not(.v-hits) #unf-hits{display:none!important}
#sform .cw{min-width:120px}.sside .cw{flex:1}#right>.ph{position:relative;padding-right:34px}#right>.ph>.xc{position:absolute;right:8px;top:9px}
.syncb{display:flex;align-items:center;gap:4px;font-size:11px;color:var(--dim);white-space:nowrap;cursor:pointer;flex:none}.syncb input{margin:0;accent-color:var(--acc)}.syncb:has(input:checked){color:var(--acc)}
#left{background:none}#left>.xh{display:flex;align-items:center;gap:8px;padding:3px 4px 7px 6px}#left>.xh .sp{flex:1}
#dashb{flex:1;min-height:0;overflow:auto;display:flex;flex-direction:column;gap:12px;padding:0 4px 4px 2px;container-type:inline-size}
#mpane{background:var(--panel);border:1px solid var(--line);border-radius:10px}#mpane.col{background:none;border:0}
#mframe{flex:1;border:0;width:100%;height:100%;background:var(--bg);border-radius:10px}
#dbg{position:fixed;left:0;bottom:0;max-width:60vw;max-height:30vh;overflow:auto;font:10px monospace;background:#000c;color:#9f9;z-index:99;white-space:pre-wrap}
@container (max-width:1040px){.sbar{flex-wrap:wrap}.sbar .qwrap{flex:1 1 calc(100% - 76px)}.sside{flex:1 1 100%}}
/* the GPU card is a narrow column at the right; on a narrow pane it goes under the codebases */
@container (min-width:861px){#status .gc{flex:0 0 228px}.gc .gb{flex-direction:column;gap:12px}.gc .gside{align-items:center}.gc .top{overflow:hidden}.gc .top .dim{overflow:hidden;text-overflow:ellipsis}}
@container (min-width:861px) and (max-width:1040px){.mid{min-width:180px}.stages{width:200px}}
@container (max-width:860px){#status{flex-wrap:wrap}#status .gc{flex:1 1 100%}}
@container (max-width:700px){.rb{flex-wrap:wrap}.stages{flex:1 1 200px}.mid{min-width:200px}}
.fill{width:0;min-width:100%}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 14px}
/* status */
#status{display:flex;gap:12px;align-items:stretch}
.rcol{display:flex;flex-direction:column;gap:12px;flex:1}.rcol>.rcard{flex:1;display:flex;flex-direction:column}.rcard>.rb{flex:1}
.rcard.pick{cursor:pointer}.rcard.sel{border-color:#3d6fb0;box-shadow:inset 3px 0 0 var(--acc)}
.scopet{margin-left:4px;font-size:9px;font-weight:800;letter-spacing:.08em;color:var(--acc);border:1px solid #2d4a77;border-radius:3px;padding:0 4px;line-height:13px;cursor:help}
.top{display:flex;align-items:center;gap:10px;margin-bottom:6px;white-space:nowrap}.top b{font-size:14px}.top .sp{flex:1}
.top .mono{color:var(--dim);overflow:hidden;text-overflow:ellipsis}
.dot{width:9px;height:9px;border-radius:50%;background:var(--ok);display:inline-block;box-shadow:0 0 6px var(--ok);flex:none}
.dot.off{background:var(--bad);box-shadow:0 0 6px var(--bad)}
.lt{display:inline-block;width:10px;height:10px;border-radius:50%;flex:none}
.ib{padding:0 7px;font-size:12px;line-height:20px;border-radius:5px}
.rb{display:flex;align-items:center;gap:20px}
.mid{display:flex;flex-direction:column;gap:8px;min-width:230px}
.bigs{display:flex;gap:22px;align-items:baseline;white-space:nowrap}.bigs b{font-size:26px;font-weight:600;font-variant-numeric:tabular-nums}
.bigs small{color:var(--dim);margin-left:6px;font-size:12px}
.stages{display:flex;flex-direction:column;gap:10px;width:220px}
.stage .lb{display:flex;justify-content:space-between;font-size:12px;margin-bottom:3px;white-space:nowrap;gap:10px}.stage .lb span:last-child{color:var(--dim)}
.stage .lb b{color:var(--fg)}
.track{height:10px;border-radius:5px;background:var(--t0);overflow:hidden}
.fill-b{height:100%;border-radius:inherit;transition:width .9s ease}
.active{background-image:repeating-linear-gradient(-45deg,rgba(255,255,255,.2) 0 6px,transparent 6px 12px);background-size:17px 17px;animation:mv .7s linear infinite}
@keyframes mv{to{background-position:17px 0}}
.ring circle{transition:stroke-dasharray .9s ease,stroke-dashoffset .9s ease}
.pulse{animation:pl 1.6s ease-in-out infinite}@keyframes pl{50%{opacity:.25}}
.gc{display:flex;flex-direction:column;gap:8px;align-items:center;flex:0 0 var(--side);box-sizing:border-box}.gc>.gb{flex:1}.gc .top{align-self:stretch}
.rings{display:flex;gap:14px}
.rg{display:flex;flex-direction:column;align-items:center;gap:3px}.cap{font-size:12px;color:var(--dim);white-space:nowrap;text-align:center}.cap b{color:var(--fg);font-weight:600}
.spark{display:flex;flex-direction:column;gap:2px}.chart .gl{stroke:#fff;stroke-opacity:.07}.chart .tk,.chart .ax{stroke:#fff;stroke-opacity:.3}.chart .tl{fill:#8b95a7;font-size:7.5px;font-family:ui-monospace,Consolas,monospace}.spark.ck{cursor:pointer}.spark.ck:hover .cap{color:var(--fg)}
.slab{display:flex;flex-direction:column;align-items:center;gap:5px}.lg{display:flex;gap:9px;font-size:11px;color:var(--dim)}.lg span{display:flex;align-items:center;gap:4px}.lg i{width:8px;height:8px;border-radius:50%;background:var(--t0);border:1px solid #3a4150}.sst{font-size:12px;font-weight:700;padding:2px 9px;border-radius:9px;letter-spacing:.02em;text-transform:uppercase;white-space:nowrap}
.sst.ok{background:#12351f;color:var(--ok)}.sst.warn{background:#3a2d08;color:var(--warn)}.sst.bad{background:#3a1414;color:#ff8a8a;animation:pl 1.6s ease-in-out infinite}
.sst.t1{background:#10283f;color:#7cc0ff}.sst.dim{background:var(--t0);color:var(--dim)}
.gb{display:flex;gap:18px;align-items:center;justify-content:center}.gside{display:flex;flex-direction:column;gap:12px}
.gc .mods{flex-direction:column;gap:5px}.md{width:9px;height:9px;border-radius:50%;border:1.5px solid #5a6375;box-sizing:border-box}.md.on{background:var(--ok);border-color:var(--ok);box-shadow:0 0 6px var(--ok)}.gc .mods small{color:#6b7486}.gc .mods span.on{color:var(--fg)}
.mods{display:flex;gap:14px;font-size:12px;color:var(--dim)}.mods span{display:flex;align-items:center;gap:5px}
#console{background:var(--panel2);border:1px solid var(--line);border-radius:10px;padding:8px 12px;height:180px;overflow:auto;font:12px/1.5 ui-monospace,Cascadia Mono,Consolas,monospace}
/* search */
:root{--side:390px}
.sbar{display:flex;gap:12px;align-items:stretch}.sbar>*,.sside>*{box-sizing:border-box;height:44px}
.sside{flex:0 0 var(--side);display:flex;gap:8px}.sside #qpath{flex:1;font-size:13px;padding:10px}.sside select{width:58px}.sbar .askb{flex:0 0 64px}
.sbar input[type=text]{flex:1;min-width:0;font-size:16px;padding:10px 14px;background:var(--panel);border:1px solid var(--line);border-radius:10px;outline:none}
.sbar input[type=text]:focus{border-color:var(--acc)}
.recent{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}.recent:empty{display:none}
.recent a{font-size:11px;padding:2px 8px;border-radius:10px;background:#1a1e28;color:var(--dim);cursor:pointer}.recent a:hover{color:var(--fg)}.recent a.cur{background:#1d2a44;color:var(--acc)}
.qwrap{flex:1;min-width:0;position:relative;display:flex}.qwrap input{flex:1}
#qscope{position:absolute;right:34px;top:50%;transform:translateY(-50%);max-width:40%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px;color:var(--dim);background:#162033;border:1px solid #2d4a77;border-radius:10px;padding:1px 9px;cursor:pointer}#qscope b{color:var(--acc);font-weight:600}#qscope[hidden]{display:none}
#qx{position:absolute;right:8px;top:50%;transform:translateY(-50%);color:var(--dim);cursor:pointer;font-size:18px;padding:0 6px;display:none}#qx:hover{color:var(--fg)}
.blk{margin-top:8px;background:var(--panel);border:1px solid var(--line);border-radius:10px}
.blk>summary{list-style:none;cursor:default;padding:7px 12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:12px}
.blk>summary::-webkit-details-marker{display:none}.blk:not([open])>summary>.tw{transform:rotate(-90deg)}
.blk>summary .h{font-weight:600;font-size:12px}
.bb{padding:2px 12px 10px;display:grid;grid-template-columns:auto 1fr;gap:6px 12px;font-size:12px;align-items:center}
.bb>.lab{color:var(--dim);font-size:11px;text-align:right;white-space:nowrap}
.st{font-size:11px;font-weight:600;padding:1px 8px;border-radius:9px;text-transform:uppercase}
.st.strong{background:#12351f;color:var(--ok)}.st.fair{background:#3a2d08;color:var(--warn)}.st.weak{background:#3a1414;color:#ff8a8a}
.tchip{font-size:11px;padding:2px 8px;border-radius:10px;background:#1a1e28;white-space:nowrap}.tchip i{font-style:normal;color:var(--dim)}
.tchip.ig{color:var(--dim);text-decoration:line-through;background:none;padding:2px 3px}
.tchip.v{cursor:pointer;color:var(--acc)}.tchip.v:hover{background:#1d2a44}
.fb{display:flex;height:10px;border-radius:5px;overflow:hidden;width:220px;background:var(--t0)}.fb i{display:block;height:100%}
.leg{display:flex;gap:12px;font-size:11px;color:var(--dim);flex-wrap:wrap}.leg b{color:var(--fg);font-weight:600}.leg i{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:4px}
.abar{display:grid;grid-template-columns:minmax(0,max-content) 1fr auto;gap:3px 8px;align-items:center;font-size:11px}
.abar .an{cursor:pointer;color:var(--fg);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;direction:rtl;text-align:left}.abar .an:hover{color:var(--acc)}
.abar .ab{height:7px;min-width:4px;display:flex;gap:2px}.abar .ab i{flex:1;background:var(--acc);border-radius:2px}
.lnk{font-size:11px;color:var(--dim);line-height:1.6}.lnk .r{color:var(--acc);cursor:pointer}.lnk .r:hover{text-decoration:underline}
.files{max-height:46vh;overflow:auto;border-top:1px solid var(--line)}
.frow{display:flex;gap:8px;align-items:center;padding:5px 12px;cursor:pointer;border-bottom:1px solid #1c2029;min-width:0;font-size:12px}
.frow:hover{background:#1b1f29}.frow.on{background:#1d2a44}
.frow .fn{font-weight:600;white-space:nowrap}.frow .fd{color:var(--dim);font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;direction:rtl;text-align:left;min-width:60px;flex:1 1 0}
.frow .fs{display:flex;gap:4px;flex:0 1 auto;min-width:0;overflow:hidden}.frow .fs span{font-size:11px;padding:0 6px;border-radius:8px;background:#232733;white-space:nowrap}
.frow .sq{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;flex:0 1 auto}
#scard .fh{display:block;font-size:13px;font-weight:600;color:var(--acc);cursor:pointer;margin-bottom:4px;word-break:break-all}#scard .fh:hover{text-decoration:underline}#scard .fh .dim{font-weight:400}
.cpd{position:fixed;z-index:50;font-size:11px;padding:1px 8px;border-radius:8px;background:#14301f;color:var(--ok);pointer-events:none}
.rk{width:44px;height:5px;background:var(--t0);border-radius:3px;overflow:hidden;flex:none}.rk i{display:block;height:100%;background:var(--ok)}
.rp{flex:none;width:24px;margin-left:-5px;font-size:9px;color:var(--dim);font-variant-numeric:tabular-nums}
.ex{flex:none;font-size:9px;font-weight:700;color:var(--ok);border:1px solid var(--ok);border-radius:3px;padding:0 3px;line-height:12px}
.hit{border-bottom:1px solid var(--line)}.tw:before{content:'';border-left:5px solid transparent;border-right:5px solid transparent;border-top:7px solid currentColor}.tw{color:#a9b0bc;font-size:0;flex:none;width:20px;height:20px;display:inline-flex;align-items:center;justify-content:center;border-radius:4px;cursor:pointer;transition:transform .15s;user-select:none;margin-left:-6px}.tw:hover{color:var(--fg);background:#1b1f29}.blk>summary>.tw{margin-right:-4px}
.hit.cl .tw{transform:rotate(-90deg)}.hit.cl>.facts,.hit.cl>pre,.hit.cl>.more{display:none}.hit.cl>.hh{padding-bottom:8px}
.rzh{position:absolute;left:0;right:0;bottom:0;height:8px;cursor:ns-resize;z-index:3}.rzh:hover,.rzh.on{background:linear-gradient(transparent 5px,var(--acc) 5px,var(--acc) 7px,transparent 7px)}
.rzh::after{content:'';position:absolute;right:3px;bottom:2px;width:9px;height:9px;background:linear-gradient(135deg,transparent 45%,#5a6375 45%,#5a6375 55%,transparent 55%,transparent 70%,#5a6375 70%,#5a6375 80%,transparent 80%)}
#s-symbols.idle{height:auto!important}#s-symbols.idle>.rzh{display:none}details:not([open])>.rzh{display:none}.bb{overflow:auto}.hit .hh{display:flex;gap:8px;align-items:center;padding:8px 12px 2px;flex-wrap:wrap}
.hit .hh .sym{font-weight:600;cursor:pointer}.hit .hh .sym:hover{color:var(--acc)}
.hit .facts{padding:2px 12px 6px;font-size:12px;display:grid;grid-template-columns:auto 1fr;gap:2px 10px}
.hit .facts .lab{color:var(--dim);font-size:11px;text-align:right}
.hit .sig{font-family:ui-monospace,Cascadia Mono,Consolas,monospace;font-size:12px;color:#b8c0cc;white-space:pre-wrap;word-break:break-word}
.why{display:flex;gap:4px;flex-wrap:wrap}.why span{font-size:10px;padding:0 6px;border-radius:8px;background:#232733;color:var(--dim);white-space:nowrap}
.pause{font-size:12px;padding:2px 10px;border-radius:6px;background:#2a2f3b;border:1px solid var(--line);color:var(--fg);cursor:pointer;white-space:nowrap}.pause:hover{border-color:var(--acc)}
.pause.p{background:#3a2d08;color:var(--warn)}
.res{margin-bottom:8px;background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
.rh{display:flex;gap:10px;align-items:center;padding:7px 12px;border-bottom:1px solid var(--line);min-width:0}
.rh .sym{font-weight:600;cursor:pointer;white-space:nowrap}.rh .sym:hover{color:var(--acc)}
.rh .path{color:var(--dim);font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;direction:rtl;text-align:left;flex:1}
.kind{font-size:10px;text-transform:uppercase;padding:1px 6px;border-radius:4px;background:#1d2a44;color:var(--acc);white-space:nowrap}
.score{width:70px;height:6px;background:var(--t0);border-radius:3px;overflow:hidden;flex:none}.score i{display:block;height:100%;background:var(--ok)}
.more{padding:4px 12px;font-size:11px;color:var(--acc);cursor:pointer;border-top:1px solid var(--line)}
pre.code{margin:0;padding:8px 0;overflow:auto;max-height:340px;font:12px/1.5 ui-monospace,Cascadia Mono,Consolas,monospace;background:var(--panel2);tab-size:4}
pre.code.tall{max-height:none}
.code span.l{display:block;padding-right:12px}.code span.l.hl{background:#2b2a14}
.code .ln{display:inline-block;width:56px;padding-right:12px;text-align:right;color:#475060;user-select:none}
/* element kinds: same hues as the Model explorer's diagrams */
.kind.k-class,.badge.k-class{background:#1b2a44;color:#7cc0ff}.kind.k-interface,.badge.k-interface,.kind.k-trait,.badge.k-trait{background:#2a1f44;color:#c9a8ff}
.kind.k-enum,.badge.k-enum{background:#3a2d10;color:#f0c050}.kind.k-struct,.badge.k-struct,.kind.k-union,.badge.k-union,.kind.k-record,.badge.k-record{background:#13332e;color:#5fd4c0}
.kind.k-function,.badge.k-function,.kind.k-method,.badge.k-method{background:#14301f;color:#6fdc9e}.kind.k-field,.badge.k-field,.kind.k-variable,.badge.k-variable,.kind.k-constant,.badge.k-constant,.kind.k-property,.badge.k-property{background:#2d2a18;color:#e0cc6e}
.dhead{display:flex;gap:8px;align-items:center;margin:2px 0 4px;font-size:11px}#dthumb{height:calc(100% - 32px);min-height:140px;display:flex;align-items:center;justify-content:center;background:var(--panel2);border:1px solid var(--line);border-radius:6px;cursor:zoom-in;overflow:hidden;padding:6px}
#dthumb:hover{border-color:var(--acc)}#dthumb svg{pointer-events:none}
.kind.k-file{background:#232a33;color:#b8c6d8}.kind.k-namespace,.badge.k-namespace,.kind.k-module,.badge.k-module{background:#262033;color:#c3a8f0}
.badge.bn{font-style:italic;background:none;border:1px dashed #3d4658}.badge.k-test{background:#262033;color:#c3a8f0}.tn .badge+.badge{margin-left:-2px}
.k{color:#c792ea}.s{color:#c3e88d}.c{color:#5f6b7a;font-style:italic}.n{color:#f78c6c}.pp{color:#89ddff}
/* symbols */
#s-symbols{height:min(300px,32vh);flex:none}#s-symbols.idle{height:auto}
#vsym>#s-symbols{border:0;border-bottom:1px solid var(--line);border-radius:0;background:none}
#vsym>.scard{flex:none;max-height:34vh;overflow:auto}#vsym>.cpath{flex:none}#vsym>.pb{min-height:80px}
#sform .recent{flex-basis:100%;margin-top:0}
#right>.vb{flex:1;min-height:0;display:flex;flex-direction:column}#right>.vb[hidden]{display:none}
.navb{display:flex}.navb a.off{opacity:.3;pointer-events:none}.rrow{display:flex;align-items:flex-start;gap:6px;margin-top:6px}.rrow .recent{margin-top:1px}.rrow .navb a{line-height:18px}.navb a{padding:0 8px;font-size:18px;line-height:22px;color:var(--dim);cursor:pointer;border-radius:5px}.navb a:hover{color:var(--fg);background:#1b1f29}
#vtitle a{color:var(--acc);cursor:pointer;text-decoration:none}#vtitle a:hover{text-decoration:underline}
#pmenu{position:fixed;z-index:50;background:var(--panel,#151821);border:1px solid var(--line,#232733);border-radius:6px;padding:4px 0;font-size:12px;box-shadow:0 6px 20px #0008}#pmenu a{display:block;padding:5px 14px;cursor:pointer;white-space:nowrap}#pmenu a:hover{background:#ffffff14}#pmenu .msg{padding:5px 14px;color:var(--dim,#7d8490)}
#vtitle{font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;direction:rtl;text-align:left;flex:1;min-width:0}
.pane{background:var(--panel);border:1px solid var(--line);border-radius:10px;display:flex;flex-direction:column;min-height:0;overflow:hidden}
.pane.l{flex:0 0 40%;min-width:0}.pane.r{flex:1;min-width:0}
.pane .ph{display:flex;gap:6px;padding:8px 10px;border-bottom:1px solid var(--line);align-items:center;flex-wrap:wrap}
.pane .pb{overflow:auto;flex:1;min-height:0;padding:6px 8px}
.pane input[type=text]{flex:1;min-width:120px;padding:6px 10px;background:var(--panel2);border:1px solid var(--line);border-radius:7px;outline:none}
.seg{display:flex;background:var(--panel2);border-radius:7px;padding:2px}.seg a{padding:3px 10px;border-radius:5px;color:var(--dim);cursor:pointer;font-size:12px}
.seg a.on{background:#1d2a44;color:var(--fg)}
ul.tree{list-style:none;margin:0;padding-left:16px}ul.tree.root{padding-left:0}
.tn{display:flex;align-items:center;gap:6px;padding:2px 5px;border-radius:5px;cursor:pointer;white-space:nowrap;min-width:0}
.tn:hover{background:#1b1f29}.tn.cur{background:#1d2a44}
.car{width:12px;flex:none;color:var(--dim);text-align:center;font-size:10px}
.tn .nm{overflow:hidden;text-overflow:ellipsis}.tn .nm b{font-weight:600}.tn .q{color:var(--dim)}
.tn .f{color:var(--dim);font-size:11px;margin-left:auto;padding-left:10px;overflow:hidden;text-overflow:ellipsis;direction:rtl;min-width:0}
.badge{font-size:10px;padding:0 6px;border-radius:8px;background:#232733;color:var(--dim);flex:none}
.badge.w{background:#3a2d08;color:var(--warn)}
.rr{color:var(--acc);opacity:0;flex:none;padding:0 3px}.tn:hover .rr{opacity:1}
.scard{padding:10px 12px;border-bottom:1px solid var(--line)}.scard:empty{display:none}.scard .t{font-size:15px;font-weight:600;word-break:break-all}
.scard .sig{font-family:ui-monospace,Cascadia Mono,Consolas,monospace;font-size:12px;color:#b8c0cc;margin:6px 0;white-space:pre-wrap}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}.chip{font-size:11px;padding:2px 8px;border-radius:10px;background:#1a1e28;color:var(--dim);cursor:pointer}
.chip:hover{color:var(--fg)}.chip b{color:var(--fg);font-weight:600}
.empty{padding:20px;color:var(--dim);text-align:center}
.spin{display:inline-block;width:12px;height:12px;border:2px solid var(--t0);border-top-color:var(--acc);border-radius:50%;animation:sp .7s linear infinite;vertical-align:-2px}
@keyframes sp{to{transform:rotate(360deg)}}
.cpath{padding:6px 12px;font-size:11px;color:var(--dim);border-bottom:1px solid var(--line);display:flex;gap:8px;align-items:center}.cpath .ced{color:var(--acc);cursor:pointer}.cpath .ced:hover{text-decoration:underline}
#sedit .nce{background:var(--panel2)}.pb[hidden]{display:none!important}.cpath:empty{display:none}
.pub .pause,.pub .ced{display:none}
</style></head><body>
<div id="banner"></div>
<div id="page">
 <section class="xp" id="left" data-pane="dash">
 <div class="xh"><b class="pt">Dashboard</b><span class="tagl" title="a locally indexed, air-gapped RAG + AST: nothing leaves this machine">semantic search and model maker for your codebase</span><span class="hl"><a id="hbtn" title="quick reference (h)">Help</a><a id="tbtn" title="the guided tour">Tour</a><a class="roil" title="the guided tour on one page">ROI</a><a class="rdme" title="the README, rendered from this install's README.md">README</a><a href="https://github.com/chrisgriffis/nncq" target="_blank" rel="noopener" title="nncq on GitHub: source, install and docs">GitHub</a></span><select id="rsel" title="index: which codebase the panes show" hidden></select><b id="demotag" hidden title="Demo mode: nncq runs on its bundled sample codebase only, so adding codebases (and anything else that writes) is off. Install nncq to index your own.">DEMO</b><span class="sp"></span><button class="xc" data-col="dash" title="collapse the dashboard (its strip expands it again)">–</button></div>
 <div id="dashb">
 <div id="status"><div class="card empty"><span class="spin"></span></div></div>

 <section class="fill" id="s-search">
  <form class="sbar" onsubmit="event.preventDefault();doSearch()">
   <button class="askb">Ask</button><div class="qwrap"><input type="text" id="q" placeholder="Ask about the code: how / where / why…, or an identifier   ( / )" autocomplete="off"><a id="qscope" hidden title="Ask searches this codebase only: click to switch"></a><a id="qx" title="clear (Esc)">×</a></div>
   <div class="sside"><input type="text" id="qpath" placeholder="path filter">
   <select id="qk" title="hits"><option>5</option><option selected>8</option><option>12</option><option>20</option></select></div></form>
  <div class="rrow"><span class="navb" id="asknav"><a id="aback" title="previous ask (Alt+← in the Ask panel)">‹</a><a id="afwd" title="next ask (Alt+→ in the Ask panel)">›</a></span><div class="recent" id="recent"></div></div><div id="answer"></div>
 </section>

 <section class="fill"><div id="console" data-rz="console" data-rzmin="60"></div></section>
 </div>
 <div class="strip" title="expand the dashboard">Dashboard</div>
 </section>
 <div class="xs" data-i="0" title="drag to resize · double-click to reset"></div>

 <section id="right" class="pane xp" data-pane="sym">
  <div class="ph"><b class="pt">Symbol explorer</b><span class="navb"><a onclick="history.back()" title="back (Alt+←, mouse back)">‹</a><a onclick="history.forward()" title="forward (Alt+→)">›</a></span><div class="seg" id="vtab"><a data-v="hits">Active search</a><a data-v="sym">Symbol</a></div><button class="unf" id="unf-hits">unfilter</button><a id="mlink" href="views" title="show this symbol / file in the Model explorer (UML / SysML diagrams; ctrl-click: on its own page)" style="font-size:12px;color:var(--acc);white-space:nowrap">Model explorer</a><span id="vtitle" class="mono"></span><label class="syncb" title="Sync views (on by default): symbol / file selections show their default diagram in the Model explorer, diagram selections reveal their code here, and Back / Forward restore both panes together. Untick to let each explorer navigate on its own."><input type="checkbox" id="csync">Sync views</label><button class="xc" data-col="sym" title="collapse the Symbol explorer (its strip expands it again)">–</button></div>
  <div class="vb pb" id="vhits" style="padding:0"><div class="empty">Ask something, then pick a file.</div></div>
  <div class="vb" id="vsym" hidden>
   <form class="ph" id="sform" onsubmit="event.preventDefault();findSym($('#sq').value)">
    <input type="text" id="sq" placeholder="Symbol: name or ns::Class::method" autocomplete="off"><button>Find</button>
    <div class="seg" id="tmode"><a data-m="outline">File outline</a><a data-m="callers">Callers</a><a data-m="callees">Callees</a><a data-m="depends" title="dependencies: of a type (a member: its owner type) or of a file (includes / imports), both ways">Depends</a></div>
    <div class="recent" id="srecent"></div></form>
   <div class="scard" id="scard"></div>
   <section class="pane idle" id="s-symbols" data-rz="symbols" data-rzmin="80"><div class="pb" id="tree"><div class="empty">Find a symbol, or click one in search hits.</div></div></section>
   <div class="cpath" id="cpath"></div><div class="pb" style="padding:0"><pre class="code tall" id="sview"></pre></div></div>
  <div class="strip" title="expand the Symbol explorer">Symbol explorer</div>
 </section>
 <div class="xs" data-i="1" title="drag to resize · double-click to reset"></div>

 <section class="xp" id="mpane" data-pane="model"><iframe id="mframe" title="Model explorer"></iframe><div class="strip" title="expand the Model explorer">Model explorer</div></section>
</div>
<div class="hov" id="help" hidden><div class="hbox" role="dialog" aria-modal="true" aria-label="nncq quick reference">
 <h2>nncq quick reference</h2><p class="dim">A local, semantic code index for your agents, and three panes to look through it yourself. Click anywhere or press <kbd>Esc</kbd> to close.</p>
 <a class="htour" id="htour">▶ Take the guided tour</a>
 <h3>Dashboard (left)</h3><ul>
  <li><b>Status</b>: each indexed codebase and its passes: parse (keyword + graph, CPU), card vectors (meaning, GPU), full vectors (fine ranking, GPU); background jobs and the GPU worker. The picker by the title chooses the codebase the panes show: yours, <b>orbitkit</b> (the read-only sample the tour runs on) and <b>➕ Add a codebase</b>. <b>⬆ Export this index</b> / <b>⬇ Import an index</b> (experimental) there hand a teammate who has the same code your index, so they skip indexing.</li>
  <li><b>Ask</b>: a question in plain words (how / where / why…) or an identifier. Hits are ranked by keyword and meaning together; the path filter and hit count narrow them. With several codebases, <b>in …</b> in the box (and the <b>ACTIVE SCOPE</b> card) shows which one you're asking. <kbd>‹</kbd> <kbd>›</kbd> step through earlier asks.</li>
  <li><b>Console</b>: what the server and its jobs are doing.</li></ul>
 <h3>Symbol explorer (middle)</h3><ul>
  <li><b>Active search</b>: the files behind the current ask; pick one to read its hits. A file's several hits arrive rolled up, and the first unrolls after a moment.</li>
  <li><b>Symbol</b>: find a name or <code>ns::Class::method</code>, then switch between File outline, Callers, Callees and Depends.</li></ul>
 <h3>Model explorer (right)</h3><ul>
  <li>UML / SysML diagrams built from the index: class, sequence, component, package, deployment, depends.</li>
  <li><b>All</b> (easy to miss) browses the whole model as a tree. <b>Filtered</b> lists stored diagrams; click a kind or origin tag to filter by it.</li>
  <li><b>Preview .md</b> / <b>Generate .md</b>: the open diagram as Markdown, on demand: Mermaid with every element linked to its code, for your docs.</li>
  <li>The queue under the minimap shows diagrams being generated: play, pause, stop, eject, or × one.</li></ul>
 <h3>Sync views</h3><p>On by default: picking a symbol or file shows its diagram, picking a diagram shows its code, and Back / Forward move both panes together. Untick it to let each explorer navigate on its own.</p>
 <h3>Keys</h3><ul>
  <li><kbd>h</kbd>, <kbd>/</kbd> or <kbd>?</kbd> this quick reference · <kbd>Esc</kbd> clear a field or close this</li>
  <li><kbd>Alt</kbd>+<kbd>←</kbd> / <kbd>→</kbd> back / forward (in Ask: previous / next ask)</li>
  <li>Drag the bars between panes to resize, double-click to reset; <kbd>–</kbd> collapses a pane to a strip.</li></ul>
 <p style="margin-top:14px"><a class="rdme" title="the README, rendered from this install's README.md">Full README</a> · <a class="roil" title="the guided tour on one page">ROI: nncq at a glance</a></p>
</div></div>
<div class="hov" id="roi" hidden><div class="rbox" role="dialog" aria-modal="true" aria-label="nncq at a glance">
 <div class="rhead"><span class="rtag">ROI</span><h2>nncq at a glance</h2><span class="dim">the guided tour on one page · click anywhere or <kbd>Esc</kbd> to close</span></div>
 <p class="rlead"><b>Search finds text; nncq maps structure.</b> A local index of your code for you and your AI assistant: answers that land on the right lines, a live model of how it all fits together, and nothing leaving the machine.</p>
 <div class="rcost">
  <div style="--c:#2dd4bf"><b>~150 MB</b><span>lite install, any machine, no GPU</span></div>
  <div style="--c:#5aa9ff"><b>minutes</b><span>to index; no build, no IDE</span></div>
  <div style="--c:#4cc38a"><b>a few KB</b><span>per agent answer, not file dumps</span></div>
  <div style="--c:#a78bfa"><b>file:line</b><span>behind every hit and every claim</span></div>
  <div style="--c:#f472b6"><b>0</b><span>services, cloud calls or LLMs inside</span></div></div>
 <div class="rgrid">
  <section style="--c:#2dd4bf"><h3><i>1</i>The index</h3><ul>
   <li><b>Parse</b> on the CPU: every file, symbol, call, include and type relation. Keyword and graph search work as soon as it's done.</li>
   <li><b>Vectors</b> on the GPU (full mode): search by meaning, sharper as they fill in. Changed files re-index as you work.</li>
   <li><b>A polite guest</b>: models load on demand, indexing yields to your searches and can wait for an idle machine.</li>
   <li><b>Many codebases</b>, one picker; <b>ACTIVE SCOPE</b> says which one you're asking.</li></ul></section>
  <section style="--c:#5aa9ff"><h3><i>2</i>Ask</h3><ul>
   <li>Ask like you'd ask a colleague and land on the code that answers it, even when it uses different words.</li>
   <li><b>Read as</b> shows how it understood you, plus the code's own vocabulary to ask with next.</li>
   <li>Ranked files and symbols, each a real file and line range, never a paraphrase.</li>
   <li>A bare name is an exact lookup; a path filter narrows any ask.</li></ul></section>
  <section style="--c:#4cc38a"><h3><i>3</i>Symbol explorer</h3><ul>
   <li><b>Every identifier is a link</b>: hop to its definition; Back and Forward retrace.</li>
   <li><b>Callers</b> up to the entry points, <b>Callees</b> resolved to definitions; tests and name-only matches tagged.</li>
   <li><b>Depends</b> for a type or a file, both ways, cycles marked, as an outline or a graph.</li></ul></section>
  <section style="--c:#a78bfa"><h3><i>4</i>Model explorer</h3><ul>
   <li><b>Live UML / SysML</b> from the code, no build: class, object, sequence, component, package, deployment, dependency.</li>
   <li>Click a part, land on its code; <b>Sync views</b> keeps both explorers in step.</li>
   <li><b>All</b> browses the whole model as a tree; <b>Filtered</b>, the stored diagrams.</li>
   <li>Never stale: changed code flags or regenerates the diagrams that show it.</li></ul></section>
  <section style="--c:#f472b6"><h3><i>5</i>Your assistant, over MCP</h3><ul>
   <li>Copilot, Claude Code, Visual Studio or any MCP client calls the same tools and gets answers sized for its context.</li>
   <li>Agents compose diagrams of their own, bound to real code and tagged <b>mcp-agent</b>.</li>
   <li>Explainers, whitepapers, root-cause analyses: every claim cited to a file and line.</li></ul></section>
  <section style="--c:#e5a50a"><h3><i>6</i>Docs, on demand</h3><ul>
   <li><b>Preview .md</b> / <b>Generate .md</b>: any open diagram as Markdown, Mermaid with every element linked to its live code.</li>
   <li>For a PR, a wiki or a design doc; an export opened after the code moved says so.</li>
   <li>Also ASCII, Mermaid and JSON, or <b>Open in VS Code</b> in one click.</li></ul></section></div>
 <div class="rfoot"><span><b>Nothing leaves the machine</b>: local code, local index, local server, no LLM inside nncq. You and your assistant are the intelligence.</span>
  <a class="htour" id="rtour">▶ Take the guided tour</a><a class="rdme">README</a></div>
</div></div>
<div class="hov dlg" id="addov" hidden><div class="hbox" role="dialog" aria-modal="true" aria-label="Add a codebase">
 <h2>Add a codebase</h2><p class="dim">nncq reads it and builds its index under its own cache folder. Nothing is written into the codebase and nothing leaves this machine.</p>
 <form id="aform" class="dform" autocomplete="off" onsubmit="event.preventDefault();addGo()">
  <label for="apath">Folder</label><div class="arow"><input id="apath" placeholder="the codebase's root folder" spellcheck="false"><button type="button" id="abrowse" title="pick the folder in a dialog">Browse…</button></div><div id="aprobe" class="dim"></div>
  <label>Name<input id="aname" placeholder="a short label: letters, digits, _ . -" spellcheck="false"></label>
  <label>Code folders <span class="dim" style="font-weight:400">optional, comma-separated; empty = everything</span><input id="adirs" spellcheck="false"></label>
  <div class="afoot"><span id="amsg" class="err"></span><button type="button" id="acancel">Cancel</button><button class="pri" id="ago" disabled>Add and index</button></div></form>
</div></div>
<div class="hov dlg" id="xov" hidden><div class="hbox" role="dialog" aria-modal="true" aria-label="Export this index">
 <h2>Export <span id="xname"></span>'s index<a class="xtag" data-xinfo tabindex="0" role="button" title="experimental: what an export reveals (click)">EXPERIMENTAL ⓘ</a></h2><p class="dim">For a teammate who has the same code: they import it and skip indexing. The file is encrypted, holds no source text and opens only next to most of the same files.</p>
 <form id="xform" class="dform" autocomplete="off" onsubmit="event.preventDefault();xGo()"><div class="xparts">
  <label class="ck"><input type="checkbox" checked disabled> Profile</label><label class="ck"><input type="checkbox" data-x="cards"> Card vectors</label>
  <label class="ck"><input type="checkbox" checked disabled> Index <span class="dim">keyword + graph</span></label><label class="ck"><input type="checkbox" data-x="full"> Full vectors</label>
  <label class="ck"><input type="checkbox" data-x="xref"> Data xref</label><label class="ck"><input type="checkbox" data-x="uml"> UML model</label>
  <label class="ck"><input type="checkbox" data-x="views"> Saved views</label><label class="ck off" title="the importer's own files fill it back in"><input type="checkbox" disabled> Source code: never included</label></div>
  <label>Save to <span class="dim" style="font-weight:400">optional, a folder or file; empty = your Downloads folder</span><input id="xout" spellcheck="false"></label><div id="xres" class="dim"></div>
  <label class="ck" title="see the EXPERIMENTAL tag above"><input type="checkbox" id="xack"> I understand what an export reveals</label>
  <div class="afoot"><span id="xmsg" class="err"></span><button type="button" id="xcancel">Close</button><button class="pri" id="xgo" disabled>Export</button></div></form>
</div></div>
<div class="hov dlg" id="iov" hidden><div class="hbox" role="dialog" aria-modal="true" aria-label="Import an index">
 <h2>Import an index<a class="xtag" data-xinfo tabindex="0" role="button" title="experimental: what an export reveals (click)">EXPERIMENTAL ⓘ</a></h2><p class="dim">A teammate's export of code you already have here. nncq checks it against your files first, fills the source back in from them and re-parses the files that differ, instead of indexing from scratch.</p>
 <form id="iform" class="dform" autocomplete="off" onsubmit="event.preventDefault();iGo()">
  <label for="ifile">Export file</label><div class="arow"><input id="ifile" placeholder="a .nncqindex file" spellcheck="false"><button type="button" id="ibrowse" title="pick the file in a dialog">Browse…</button></div>
  <label for="ipath">Your copy of the code <span class="dim" style="font-weight:400">its root folder; not needed when it's already one of your codebases</span></label><div class="arow"><input id="ipath" spellcheck="false"><button type="button" id="ipbrowse" title="pick the folder in a dialog">Browse…</button></div>
  <label>Name <span class="dim" style="font-weight:400">optional; empty = the exported name</span><input id="iname" spellcheck="false"></label>
  <div id="icheck" class="dim"></div><label class="ck" id="iowl" hidden><input type="checkbox" id="iover"> Replace its current index</label>
  <div class="afoot"><span id="imsg" class="err"></span><button type="button" id="icancel">Cancel</button><button class="pri" id="igo" disabled>Import</button></div></form>
</div></div>
<div class="hov dlg" id="sov" hidden><div class="hbox" role="dialog" aria-modal="true" aria-label="What an index export reveals">
 <button type="button" class="hx" id="sx" title="close (Esc)">×</button><h2>What an index export reveals<span class="xtag">EXPERIMENTAL</span></h2>
 <ul><li><b>Experimental.</b> The file format and the key scheme may change, and they have not been independently reviewed. Don't rely on it for anything sensitive.</li>
  <li><b>No source text is in the file.</b> The importer fills it back in from their own copy of the code.</li>
  <li><b>Readable without any code:</b> the export's name, date, parts and file count, and the anchor path hashes (someone who guesses a path can confirm it is an anchor).</li>
  <li><b>Readable with most of the code:</b> anyone who has about 75% of the anchor files, byte for byte, can open it and read symbol names, file paths, file hashes and the call / include / type graph, plus the optional parts that were ticked. Card and full vectors are derived from the code and can reveal what it does; the UML model and saved views carry names and structure.</li></ul>
 <p><b>So treat an export like the code itself:</b> share it only with people who already have, and may have, that code. It is not access control.</p>
 <div class="dform"><div class="afoot"><span></span><button type="button" class="pri" id="sok">Got it</button></div></div>
</div></div>
<div id="tour" hidden><div id="tsh"></div><div id="tring"></div><div id="tmenu" hidden></div><div id="trings"></div><div id="tcard" role="dialog" aria-modal="true" aria-label="nncq guided tour"></div></div>

<script>
const QS=new URLSearchParams(location.search);
const CFG=window.NNCQ_CFG||{},LITE=!!CFG.lite;     /* from the server (page_cfg): tour setting, hard refresh, lite mode */
if(QS.get('debug')==='1'){const E=window.__errs=[];addEventListener('error',e=>E.push(String(e.message)));addEventListener('unhandledrejection',e=>E.push('rejection: '+String(e.reason&&e.reason.message||e.reason)))}
const tok=QS.get('token');const H=tok?{Authorization:'Bearer '+tok}:{};
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const n=x=>x==null?'–':Number(x).toLocaleString();
const k=x=>x==null?'–':x>=1e6?(x/1e6).toFixed(x>=1e7?0:2)+'M':x>=1e4?Math.round(x/1e3)+'k':Number(x).toLocaleString();
const dur=m=>m==null?'–':m<1?Math.round(m*60)+'s':m<90?Math.round(m)+' min':(m/60).toFixed(1)+' h';
const pct=f=>{const p=f*100;return p.toFixed(p>0&&p<10?1:0)+'%'};
const base=p=>String(p||'').split('/').pop();
let last=null,fails=0,timer=null,sel=localStorage.getItem('nncq.repo')||'',multi=false;
/* the tour's pretend codebases ({rows, sel, hist}): while set, the status pane and the picker show them instead of the real ones */
let MOCK=null;const pSel=()=>MOCK?MOCK.sel:sel;

/* ---------- in-place DOM update: keeps elements, so CSS transitions and animations run smoothly ---------- */
function morph(a,b){if(a.nodeType!==b.nodeType||a.nodeName!==b.nodeName){a.replaceWith(b);return}
 if(a.nodeType===3){if(a.data!==b.data)a.data=b.data;return}if(a.nodeType!==1)return;
 for(const x of [...a.attributes])if(!b.hasAttribute(x.name))a.removeAttribute(x.name);
 for(const x of [...b.attributes])if(a.getAttribute(x.name)!==x.value)a.setAttribute(x.name,x.value);
 kids(a,b)}
function kids(a,b){const ac=[...a.childNodes],bc=[...b.childNodes];
 bc.forEach((c,i)=>i<ac.length?morph(ac[i],c):a.appendChild(c));for(let i=bc.length;i<ac.length;i++)ac[i].remove()}
function patch(el,html){const t=document.createElement(el.tagName);t.innerHTML=html;kids(el,t)}

/* ---------- visuals ---------- */
function ring(segs,size,big,sub,glow){const r=42,C=2*Math.PI*r;let off=0,arcs='';
 for(const [f,c] of segs){const L=Math.max(0,Math.min(1,f||0))*C;
  arcs+=`<circle cx="50" cy="50" r="${r}" fill="none" stroke="${c}" stroke-width="9" stroke-dasharray="${L.toFixed(2)} ${C.toFixed(2)}" stroke-dashoffset="${(-off).toFixed(2)}" transform="rotate(-90 50 50)"/>`;off+=L}
 return `<div class="rg"><svg class="ring" viewBox="0 0 100 100" width="${size}" height="${size}"><circle cx="50" cy="50" r="${r}" fill="none" stroke="var(--t0)" stroke-width="9"/>${arcs}<circle class="${glow?'pulse':''}" cx="50" cy="50" r="49" fill="none" stroke="${glow||'transparent'}" stroke-width="1.2"/><text x="50" y="57" text-anchor="middle" fill="var(--fg)" font-size="${size>100?20:21}" font-weight="600">${big}</text></svg>${sub?`<div class="cap">${sub}</div>`:''}</div>`}
/* line chart in real pixels: faint grid, ticks on both axes, tiny numbers (y: 0/mid/max, x: time ago) */
function area(pts,id,color,h,win,max,pw){const W=pw||300,L=24,B=11,T=3,R=3,pwid=W-L-R,ph=h-T,H=h+B,now=Date.now()/1e3;pts=(pts||[]).filter(p=>p[0]>now-win);
 const raw=max||Math.max(1,...pts.map(p=>p[1]))*1.15,mag=Math.pow(10,Math.floor(Math.log10(raw))),mx=max||[1,2,2.5,5,10].map(x=>x*mag).find(x=>x>=raw);
 const X=t=>(L+(t-(now-win))/win*pwid).toFixed(1),Y=v=>(T+ph-Math.min(v,mx)/mx*ph).toFixed(1);
 const fy=v=>v>=1e3?(v/1e3).toFixed(v%1e3?1:0)+'k':String(+v.toFixed(1)),ft=s=>s<=0?'now':s>=3600?'-'+(s/3600).toFixed(s%3600?1:0)+'h':'-'+Math.round(s/60)+'m';
 let g='';for(const f of [0,.5,1]){const y=Y(mx*f);g+=`<line x1="${L}" x2="${W-R}" y1="${y}" y2="${y}" class="gl"/><line x1="${L-3}" x2="${L}" y1="${y}" y2="${y}" class="tk"/><text x="${L-5}" y="${(+y+3).toFixed(1)}" text-anchor="end" class="tl">${fy(mx*f)}</text>`}
 const NS=[6,5,4,3].find(n=>[60,120,300,600,900,1800,3600,7200,10800,21600].includes(win/n))||4;
 for(let i=0;i<=NS;i++){const x=(L+i/NS*pwid).toFixed(1);g+=`<line x1="${x}" x2="${x}" y1="${T}" y2="${T+ph}" class="gl"/><line x1="${x}" x2="${x}" y1="${T+ph}" y2="${T+ph+3}" class="tk"/><text x="${x}" y="${H-1}" text-anchor="${i?i<NS?'middle':'end':'start'}" class="tl">${pwid/NS<28&&(NS-i)%2?'':ft(win*(1-i/NS))}</text>`}
 g+=`<line x1="${L}" x2="${L}" y1="${T}" y2="${T+ph}" class="ax"/><line x1="${L}" x2="${W-R}" y1="${T+ph}" y2="${T+ph}" class="ax"/>`;
 if(pts.length&&pts[0][0]>now-win+1)pts=[[now-win,0],[pts[0][0],0],...pts];
 let body='';if(pts.length>=2){const xy=pts.map(([t,v])=>X(t)+','+Y(v)).join(' ');
  body=`<polygon fill="url(#${id})" points="${X(pts[0][0])},${T+ph} ${xy} ${X(pts[pts.length-1][0])},${T+ph}"/><polyline fill="none" stroke="${color}" stroke-width="1.6" stroke-linejoin="round" points="${xy}"/>`}
 return `<svg class="chart" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}"><defs><linearGradient id="${id}" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".45"/><stop offset="1" stop-color="${color}" stop-opacity="0"/></linearGradient></defs>${g}${body}</svg>`}
/* charts: click cycles the window; past the live window they use the saved per-minute history (survives restarts) */
const WINS=JSON.parse(localStorage.getItem('nncq.win')||'{}');
function chart(d,key,id,color,h,short,max,pw,label){const ws=[short,21600,86400],w=ws.includes(WINS[key])?WINS[key]:short,
 pts=w>short?(d.history_24h||{})[key]:(d.history||{})[key],tl=w>=3600?w/3600+' h':w/60+' min';
 return `<div class="spark ck" data-k="${esc(key)}" data-w="${ws.join(',')}" title="click: ${ws.map(x=>x>=3600?x/3600+' h':x/60+' min').join(' → ')}">${area(pts,id,color,h,w,max,pw)}<div class="cap">${label} · last ${tl}</div></div>`}
document.addEventListener('click',e=>{const c=e.target.closest('.spark.ck');if(!c)return;const ws=c.dataset.w.split(',').map(Number),k=c.dataset.k,cur=ws.includes(WINS[k])?WINS[k]:ws[0];
 WINS[k]=ws[(ws.indexOf(cur)+1)%ws.length];localStorage.setItem('nncq.win',JSON.stringify(WINS));if(last)render(last)});
/* drag the bottom edge (grip at bottom-right) to resize vertically; double-click resets; sizes persist */
const RZ=JSON.parse(localStorage.getItem('nncq.rz')||'{}');
function rzApply(root){(root||document).querySelectorAll('[data-rz]').forEach(el=>{const k=el.dataset.rz,host=el.classList.contains('pane')?el:el.parentElement;
 if(RZ[k]){el.style.height=RZ[k]+'px';el.style.maxHeight='none'}
 if(!host.querySelector(`:scope>.rzh[data-for="${k}"]`)){host.style.position='relative';host.insertAdjacentHTML('beforeend',`<div class="rzh" data-for="${k}" title="drag to resize · double-click to reset"></div>`)}})}
document.addEventListener('pointerdown',e=>{const hd=e.target.closest('.rzh');if(!hd)return;const el=document.querySelector(`[data-rz="${hd.dataset.for}"]`);if(!el)return;
 e.preventDefault();const y0=e.clientY,h0=el.getBoundingClientRect().height,min=+el.dataset.rzmin||80;hd.setPointerCapture(e.pointerId);hd.classList.add('on');
 const mv=ev=>{const v=Math.max(min,Math.round(h0+ev.clientY-y0));el.style.height=v+'px';el.style.maxHeight='none';RZ[el.dataset.rz]=v};
 const up=()=>{hd.removeEventListener('pointermove',mv);hd.removeEventListener('pointerup',up);hd.classList.remove('on');localStorage.setItem('nncq.rz',JSON.stringify(RZ))};
 hd.addEventListener('pointermove',mv);hd.addEventListener('pointerup',up)});
document.addEventListener('dblclick',e=>{const hd=e.target.closest('.rzh');if(!hd)return;const el=document.querySelector(`[data-rz="${hd.dataset.for}"]`);
 if(el){el.style.height='';el.style.maxHeight=''}delete RZ[hd.dataset.for];localStorage.setItem('nncq.rz',JSON.stringify(RZ))});
function stage(label,f,active,color,extra){const p=Math.max(0,Math.min(1,f||0));
 return `<div class="stage"><div class="lb"><span>${label}</span><span>${extra||''} <b>${p>=.9995?'✓':pct(p)}</b></span></div><div class="track"><div class="fill-b ${active?'active':''}" style="width:${(p*100).toFixed(2)}%;background:${color}"></div></div></div>`}
const light=(c,act,done,t)=>`<i class="lt ${act?'pulse':''}" title="${t}" style="background:${act||done?c:'var(--t0)'}"></i>`;

/* ---------- status row: one card per index + the GPU ---------- */
function repoCard(r,d,i){const LITE=CFG.lite||!!r.sample,st=r.status||{},w=r.embedding||{},tr=st.chunks_by_tier||{},tot=st.chunks||0,t1=+(tr['1']||0),t2=+(tr['2']||0);
 const live=!!w.alive,ws=w.state||'',full=live&&/tier 2|full/i.test(ws),cards=live&&!full&&/tier 1|card/i.test(ws);
 const sem=tot?(t1+t2)/tot:0,fl=tot?t2/tot:0,pz=st.parse,pf=pz&&pz.total?pz.done/pz.total:st.indexed?1:0,parsing=!!pz&&pf<1;
 const rate=live&&w.chunks_per_s!=null?k(Math.round(w.chunks_per_s)):null,s=d.server||{},paused=r.paused||d.paused;
 const cls=`card rcard${multi?' pick':''}${multi&&r.name===pSel()?' sel':''}`;
 const dg=((st.index_state||{}).degraded||[]),dgs=dg.join('\n'),werr=w.error||(/error|crash|fail/i.test(ws)?ws:'');
 const eta=live&&w.eta_this_tier_min?' · ~'+dur(w.eta_this_tier_min)+' left':'',sync=pz&&pz.total?`${k(pz.done)}/${k(pz.total)} files`:'',
  where=pz&&pz.where?'\nwhere: '+pz.where.join(', '):'';
 /* status enum (1-3 words); hover says what to do */
 const stl=r.sample&&r.ready===false?['preparing','t1','Building the sample codebase\'s index in the background: a few seconds.']
  :r.error?['broken','bad','Index unreadable. Restart the server; re-index if it persists.\n'+r.error]
  :!tot?['not indexed','dim','Run index_repo.']
  :/interrupted/.test(dgs)?['stale','warn','An update died part-way: some files return old code. Restart the server or run update_index.\n\n'+dgs]
  :/being applied/.test(dgs)?['updating','t1','Re-reading changed files ('+sync+'). Wait.'+where]
  :werr?['embed failed','bad','Semantic search stopped growing; text search still works. Restart the server.\n'+werr]
  :r.sample?['sample','ok','orbitkit, the sample codebase bundled with nncq: a small fictional ground-station toolkit (C++ and Python). Read-only, keyword + graph search (no vectors). The guided tour runs on it.']
  :LITE?['lite','ok','Lite mode: keyword + graph search on the CPU, no vectors and no GPU needed. Full mode adds semantic search (card and full vectors, on the GPU).']
  :paused&&sem<.9995?['paused','dim','Embedding paused. Resume when the GPU is free.']
  :live&&sem<.9995?['embedding','t1','Semantic coverage growing'+eta+'. Wait.']
  :sem<.9995?['partial','dim','Embedding not running; restart the server to resume.']
  :['ready','ok','Text and semantic search cover all code.'];
 const lab=`<span class="sst ${stl[1]}" title="${esc(stl[2])}">${esc(stl[0])}</span><div class="lg">${LITE?'<span><i style="background:var(--warn)"></i>keyword + graph</span>':'<span><i style="background:var(--t2)"></i>full</span><span><i style="background:var(--t1)"></i>semantic</span><span><i></i>text</span>'}</div>`;
 return `<div class="${cls}" data-repo="${esc(r.name)}"><div class="top"><span class="dot cdot" title="${esc(s.mode)} · pid ${s.pid} · up ${dur((s.uptime_s||0)/60)}"></span><b>${esc(r.name)}</b>${multi&&r.name===pSel()?'<span class="scopet" title="Ask, the Symbol explorer and the Model explorer run on this codebase. Click another card (or use the picker) to switch">ACTIVE SCOPE</span>':''}<span class="mono" title="${esc(st.root)}">${esc(st.root||'')}</span><span class="sp"></span>
  ${light('var(--warn)',parsing,pf>=1,'parse')}${light('var(--t1)',cards,sem>=.9995,'card vectors')}${light('var(--t2)',full,fl>=.9995,'full vectors')}
  ${r.sample?'':`<button class="pause ${paused?'p':''}" onclick="event.stopPropagation();toggle()" title="${paused?'resume embedding':'pause embedding (frees the GPU)'}">${paused?'▶ resume':'❚❚ pause'}</button>`}</div>
 <div class="rb"><div class="slab">${LITE?ring([[pf,'var(--warn)']],124,pct(pf),'',parsing?'var(--acc)':''):ring([[fl,'var(--t2)'],[tot?t1/tot:0,'var(--t1)']],124,pct(sem),'',live?'var(--acc)':'')}${lab}</div>
  <div class="mid"><div class="bigs"><div><b>${rate??(paused?'paused':'idle')}</b>${rate!=null?'<small>chunks / s</small>':''}</div>
   ${live?`<div><b>${dur(w.eta_this_tier_min)}</b><small>to all ${full?'full vectors':'cards'}</small></div>`:''}</div>
   ${chart(d,'rate:'+r.name,'ga'+i,'#5aa9ff',46,900,0,250,'embedding rate')}</div>
  <div class="stages">${stage('Parse · keyword + graph',pf,parsing,'var(--warn)',parsing?k(pz.done)+' / '+k(pz.total):'')}${stage('Card vectors · meaning',sem,cards,'var(--t1)',k(t1+t2))}${stage('Full vectors · fine ranking',fl,full,'var(--t2)',k(t2))}</div></div></div>`}
function gpuCard(d){const g=d.gpu||{},u=g.util||0,v=g.mem_total?g.mem_used/g.mem_total:0;
 return `<div class="card gc"><div class="top"><b>GPU</b><span class="dim">${esc(g.name||'not available')}</span></div>
  <div class="gb"><div class="rings"><div title="GPU utilisation">${ring([[u/100,'var(--ok)']],92,u+'%','GPU load',u>50?'var(--ok)':'')}</div>
   <div title="video memory in use (all apps)">${ring([[v,v>.9?'var(--bad)':'var(--t1)']],92,Math.round(v*100)+'%',g.mem_total?`VRAM <b>${(g.mem_used/1024).toFixed(1)}</b> / ${(g.mem_total/1024).toFixed(0)} GB`:'VRAM','')}</div></div>
  <div class="gside"><div class="mods">${Object.entries(d.models||{}).map(([nm,m])=>`<span class="${m.loaded?'on':''}" title="${m.loaded?'loaded on '+esc(m.device)+' · unloads in '+dur(m.unload_in_s/60):'not loaded: loads on the first search'}"><i class="md ${m.loaded?'on':''}"></i>${esc(nm.split(' ')[0])}${m.loaded?'':' <small>off</small>'}</span>`).join('')}</div>
   ${chart(d,'gpu_util','gu','#4cc38a',30,300,100,130,'load')}</div></div></div>`}
function render(d){const prev=last,sel0=sel;last=d;const all=d.repos||[];multi=all.length>1;if(!all.some(r=>r.name===sel))sel=(all.find(r=>!r.sample)||all[0]||{}).name||'';
 /* the sample is in the picker until the first codebase of your own; then only the tour visits it */
 const hasMine=all.some(r=>!r.sample),touring=(()=>{try{return TOUR.on}catch(e){return false}})();
 if(hasMine&&!touring&&all.some(r=>r.sample&&r.name===sel))sel=all.find(r=>!r.sample).name;
 if(sel&&localStorage.getItem('nncq.repo')!==sel)localStorage.setItem('nncq.repo',sel);     /* the Model explorer follows */
 /* the first codebase of your own: nothing of the sample stays behind (its recent asks and symbols, its panes) */
 if(prev&&!(prev.repos||[]).some(r=>!r.sample)&&hasMine&&!touring){['nncq.recent','nncq.srecent'].forEach(k=>localStorage.removeItem(k));
  recent();srecent();if(sel===sel0)clearPanes()}
 if(prev&&sel0&&sel!==sel0)clearPanes();       /* switched here (the sample leaving the picker): as setRepo does */
 /* on the sample (the tour, screenshots) the status pane and console show nothing of the user's own codebases;
    otherwise their cards, without the sample's */
 const onS=all.some(r=>r.sample&&r.name===sel),own=all.filter(r=>!r.sample).map(r=>`[${r.name}]`);
 const rs=MOCK?MOCK.rows:all.filter(r=>onS?r.name===sel:!r.sample),rsel=$('#rsel'),add=CFG.add&&!d.public;if(MOCK)multi=true;
 const dd=MOCK?{...d,history:{...(d.history||{}),...MOCK.hist}}:d;
 const evs=(d.events||[]).filter(e=>!onS||!own.some(p=>String(e[1]).startsWith(p)));
 const demo=!!(CFG.demo||d.public);$('#demotag').hidden=!demo;
 const opts=(MOCK?MOCK.rows:all.filter(r=>!r.sample||!hasMine||r.name===sel)).map(r=>[r.name,r.sample?r.name+' (sample)':r.name]).concat(add?[['+','➕ Add a codebase…'],...(!MOCK&&sel&&!onS?[['+exp','⬆ Export this index… (experimental)']]:[]),['+imp','⬇ Import an index… (experimental)']]:demo?[['+','➕ Add a codebase… (not in demo mode)',1]]:[]),names=opts.join('\n');rsel.hidden=opts.length<2&&!add&&!demo;rsel.disabled=demo&&!MOCK;
 if(rsel.dataset.n!==names){rsel.dataset.n=names;rsel.innerHTML=opts.map(([v,l,off])=>`<option value="${esc(v)}"${off?' disabled':''}>${esc(l)}</option>`).join('')}if(rsel.value!==pSel())rsel.value=pSel();
 patch($('#status'),`<div class="rcol">${rs.map((r,i)=>repoCard(r,dd,i)).join('')||`<div class="card empty">no codebase yet${add?' · <a class="trm" data-add>➕ Add a codebase</a>':''}</div>`}</div>${gpuCard(d)}`);
 qScope();patch($('#console'),evs.slice().reverse().map(e=>`<div><span class="dim">${new Date(e[0]*1e3).toLocaleTimeString()}</span> ${esc(e[1])}</div>`).join('')||'<div class="dim">quiet</div>')}
/* the index the panes show: the picker by the title, a click on its status card, the Model explorer's picker or another
   tab (localStorage 'nncq.repo' + its storage event). A switch drops the ask and symbol state of the old index */
/* the Ask box names the codebase it searches (when there's more than one) */
function qScope(){const c=$('#qscope'),n=multi?pSel():'';c.hidden=!n;if(n&&c.dataset.n!==n){c.dataset.n=n;c.innerHTML='in <b>'+esc(n)+'</b>'}$('#q').style.paddingRight=n?(c.offsetWidth+44)+'px':''}
$('#qscope').addEventListener('click',()=>{const r=$('#rsel');if(r.hidden||r.disabled)return;r.focus();try{r.showPicker()}catch(e){}});
function setRepo(name,fromStore){if(!name||name===sel)return;sel=name;if(!fromStore)localStorage.setItem('nncq.repo',sel);clearPanes();if(last)render(last)}
function clearPanes(){TC.clear();home(true);cur=null;curFile='';pendFile='';nodes=[];DEPS.sum=null;drawTree();$('#s-symbols').classList.add('idle');
 ['#scard','#sview','#cpath'].forEach(s=>$(s).innerHTML='');$('#sq').value='';setHash({s:'',p:'',sf:'',m:''});setView('hits')}
$('#status').addEventListener('click',e=>{if(e.target.closest('[data-add]')){addOpen();return}const c=e.target.closest('[data-repo]');if(c&&multi)setRepo(c.dataset.repo)});
$('#rsel').addEventListener('change',e=>{const v=e.target.value,f={'+':addOpen,'+exp':xOpen,'+imp':iOpen}[v];if(f){e.target.value=sel;f();return}setRepo(v)});
addEventListener('storage',e=>{if(e.key==='nncq.repo'&&e.newValue&&last&&(last.repos||[]).some(r=>r.name===e.newValue))setRepo(e.newValue,true)});
async function poll(){clearTimeout(timer);try{const r=await fetch('api/status',{headers:H,cache:'no-store'});if(!r.ok)throw new Error(r.status);
  const d=await r.json();document.documentElement.classList.toggle('pub',!!d.public);render(d);fails=0;$('#banner').style.display='none';if(TOUR.want){TOUR.want=false;tourStart()}}
 catch(e){fails++;document.querySelectorAll('.cdot').forEach(x=>x.classList.add('off'));$('#banner').style.display='block';
  $('#banner').textContent='nncq is not answering. It runs inside its MCP client (e.g. Copilot) and exits with it; this page reconnects when it is back.'}
 const busy=last&&(last.repos||[]).some(r=>(r.job&&r.job.state==='running')||(r.embedding&&r.embedding.alive));
 timer=setTimeout(poll,document.hidden?15000:fails?Math.min(30000,2000*fails):busy?1500:4000)}
async function toggle(){await fetch('api/'+(last&&last.paused?'resume':'pause'),{method:'POST',headers:H});poll()}

/* ---------- tool calls (same read-only tools the agents use) ---------- */
/* results are cached (15 min in memory; asks also for the tab's lifetime), so back/forward redraws instantly */
const TC=new Map();
function T(name,args){const body=JSON.stringify({...args,...(sel?{repo:sel}:{})}),key=name+body,c=TC.get(key);
 if(c&&Date.now()-c.t<9e5)return c.p;
 const ss=name==='ask'&&sessionStorage.getItem('nncq.c:'+key);
 const p=ss?Promise.resolve(JSON.parse(ss)):(async()=>{const r=await fetch('api/tool/'+name,{method:'POST',headers:{...H,'Content-Type':'application/json'},body});
  const j=await r.json();if(j&&j.error)throw new Error(j.error);return j})();
 TC.set(key,{p,t:Date.now()});if(TC.size>300)TC.delete(TC.keys().next().value);
 p.then(j=>{if(name==='ask'&&!ss)try{sessionStorage.setItem('nncq.c:'+key,JSON.stringify(j))}catch(e){}},()=>TC.delete(key));
 return p}
/* navigation: a new ask or symbol is a history entry; picking a file/tab updates the current one */
let nav=false;
function setHash(o,push){const p=new URLSearchParams(location.hash.slice(1));for(const [a,b] of Object.entries(o))b!=null&&b!==''?p.set(a,b):p.delete(a);
 const u='#'+p.toString();if(u===(location.hash||'#'))return;history[push&&!nav?'pushState':'replaceState'](null,'',u);askTrack()}
/* ‹ › of the Ask panel: its own history of asks (question, path filter, hits, picked file). Sync views on: the
   page's single history instead, like the explorers */
const AH={list:[],i:-1,jump:null};
const askState=()=>{const p=new URLSearchParams(location.hash.slice(1));const q=p.get('q')||'';return q?JSON.stringify([q,p.get('qp')||'',p.get('k')||'',+(p.get('f')||0)]):''};
function askTrack(){if(nav)return;const k=askState();if(k){if(AH.jump!=null&&AH.list[AH.jump]===k)AH.i=AH.jump;else if(AH.list[AH.i]===k){}else if(AH.list[AH.i-1]===k)AH.i--;
  else if(AH.list[AH.i+1]===k)AH.i++;else{AH.list=AH.list.slice(0,AH.i+1);AH.list.push(k);AH.i=AH.list.length-1;if(AH.list.length>100){AH.list.shift();AH.i--}}}
 AH.jump=null;askUi()}
function askUi(){const b=$('#aback'),f=$('#afwd');if(!b)return;let g=false;try{g=syncOn}catch(e){}b.classList.toggle('off',!g&&AH.i<=0);f.classList.toggle('off',!g&&AH.i>=AH.list.length-1)}
function askStep(d){if(syncOn){history.go(d);return}const j=AH.i+d;if(j<0||j>=AH.list.length)return;const [q,qp,k,f]=JSON.parse(AH.list[j]);AH.jump=j;
 const p=new URLSearchParams(location.hash.slice(1));p.set('q',q);qp?p.set('qp',qp):p.delete('qp');k?p.set('k',k):p.delete('k');f?p.set('f',f):p.delete('f');
 history.replaceState(null,'','#'+p.toString());applyHash()}
async function applyHash(){nav=true;try{const p=new URLSearchParams(location.hash.slice(1));
  const q=p.get('q')||'',qp=p.get('qp')||'',kk=p.get('k')||'8';
  if(!q){if(ans||$('#q').value)home(true)}
  else if(!ans||ans._key!==q+'\n'+qp+'\n'+kk){$('#q').value=q;$('#qpath').value=qp;$('#qk').value=kk;await doSearch()}
  const f=+(p.get('f')||0);if(ans&&ans.files&&ans.files[f]&&fsel!==f)openFile(f);
  if(syncOn&&p.has('m')){restoringM=true;mrestore(p.get('m'))}        /* sync views: one history for both panes */
  const s=p.get('s')||'',sf=p.get('sf')||'';if(s&&(!cur||cur.req!==s))await openSym(s,p.get('p')||'');else if(!s&&sf&&(cur||$('#cpath').textContent.indexOf(sf)<0))showFile(sf);
  const v=p.get('v');if(v&&v!==view)setView(v);
  if(syncOn)$('#sq').value=cur?cur.sym:''}finally{nav=false;restoringM=false;askTrack()}}     /* sync views: the field shows the selection */
window.addEventListener('popstate',applyHash);
$('#aback').onclick=()=>askStep(-1);$('#afwd').onclick=()=>askStep(1);
$('#s-search').addEventListener('keydown',e=>{if(e.altKey&&(e.key==='ArrowLeft'||e.key==='ArrowRight')){e.preventDefault();e.stopPropagation();askStep(e.key==='ArrowLeft'?-1:1)}});

/* ---------- code: the shared code view (codeview.py) with symbol links, and its editor ---------- */
/*__CODEVIEW__*/
NC.api=async(u,b)=>{const r=await fetch(u,{method:'POST',headers:{...H,'Content-Type':'application/json'},body:JSON.stringify({...b,...(sel?{repo:sel}:{})})});return r.json()};
if(QS.get('debug')==='1'&&QS.get('vcs'))NC.vcs=QS.get('vcs');      /* test hook: ?debug=1&vcs=p4 */
NC.onPick=(l)=>{if(l.sym)openSym(l.sym,l.path||'');else if(l.file){target('sym');openPath(l.file,1)}};
const numbered=NC.numbered;

/* ---------- search: ask -> how it was read + what came back, then files; a file opens in the right viewer ---------- */
let ans=null,fsel=-1,view='hits';
const lastName=s=>String(s||'').split(/::|\./).pop();
const fullPath=at=>String(at).replace(' / ','/').replace(/:\d+-\d+$/,'');
const span=at=>{const m=/:(\d+)-(\d+)$/.exec(at);return m?[+m[1],+m[2]]:[1,1]};
function recent(){const r=JSON.parse(localStorage.getItem('nncq.recent')||'[]');
 const cq=$('#q').value.trim();$('#recent').innerHTML=r.map(q=>`<a data-q="${esc(q)}" class="${q===cq?'cur':''}">${esc(q)}</a>`).join('')}
$('#recent').addEventListener('click',e=>{const a=e.target.closest('[data-q]');if(a){$('#q').value=a.dataset.q;doSearch()}});
$('#q').addEventListener('input',()=>{$('#qx').style.display=$('#q').value||ans?'block':'none'});
$('#q').addEventListener('keydown',e=>{if(e.key==='Escape'){e.preventDefault();home()}});
$('#qx').addEventListener('click',home);
function home(quiet){$('#q').value='';$('#qpath').value='';$('#qx').style.display='none';ans=null;fsel=-1;$('#answer').innerHTML='';setHash({q:'',qp:'',k:'',f:''},true);recent();
 $('#vhits').innerHTML='<div class="empty">Ask something, then pick a file.</div>';if(view==='hits')vtitle('');if(quiet!==true)$('#q').focus()}
function setView(v){view=v;$('#right').classList.toggle('v-hits',v==='hits');setHash({v:v==='hits'?'':v});$('#mlink').href='views'+dhash(curTarget());$('#vhits').hidden=v!=='hits';$('#vsym').hidden=v!=='sym';
 document.querySelectorAll('#vtab a').forEach(a=>a.classList.toggle('on',a.dataset.v===v));
 vtitle(v==='hits'?(ans&&fsel>=0?ans.files[fsel].p:''):(cur?cur.path:''))}
function vtitle(t){$('#vtitle').innerHTML=t?`<a data-file="${esc(t)}" title="click: copy path · right-click: open / view in folder / copy">&lrm;${esc(t)}</a>`:''}
/* the repo's VCS (profile [workspace] vcs, else detected; from /api/status): which VCS actions to offer */
const repoVcs=()=>QS.get('debug')==='1'&&QS.get('vcs')||((last&&last.repos||[]).find(r=>r.name===sel)||(last&&last.repos||[])[0]||{}).vcs||'none';
function fileMenu(path,x,y){let m=$('#pmenu');if(!m){m=document.createElement('div');m.id='pmenu';document.body.appendChild(m)}
 const vk=repoVcs(),pub=!!(last&&last.public);
 m.innerHTML=(pub?'':'<a data-op="open">Open in editor</a><a data-op="reveal">View in folder</a>')+'<a data-op="copy">Copy path</a>'
  +(pub?'':vk==='git'?'<a data-op="vcs:stage">git stage</a>':vk==='p4'?'<a data-op="vcs:edit">p4 edit (check out)</a>':'');
 m.style.display='block';m.style.left=Math.min(x,innerWidth-180)+'px';m.style.top=(y+6)+'px';
 m.onclick=async e=>{const op=(e.target.closest('[data-op]')||{}).dataset?.op;if(!op)return;e.stopPropagation();
  if(op==='copy'){navigator.clipboard.writeText(path);m.style.display='none';return}
  const vop=op.startsWith('vcs:')?op.slice(4):'';
  try{const r=await fetch('api/uml/local/'+(vop?'vcs':op),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({repo:sel,path,...(vop?{op:vop}:{})})}).then(r=>r.json());
   if(r.error){m.innerHTML='<div class="msg">'+esc(r.error)+'</div>';return}
   if(vop){m.innerHTML='<div class="msg">'+esc(`${repoVcs()} ${vop}: ok`+((r.status||{}).state?' · '+r.status.state:''))+'</div>';return}}catch(err){m.innerHTML='<div class="msg">'+esc(String(err))+'</div>';return}
  m.style.display='none'}}
document.addEventListener('click',e=>{const a=e.target.closest('#vtitle [data-file]');const m=$('#pmenu');
 if(a){e.preventDefault();e.stopPropagation();if(m)m.style.display='none';const p=a.dataset.file;
  const legacy=()=>{const t=document.createElement('textarea');t.value=p;t.style.cssText='position:fixed;opacity:0';document.body.appendChild(t);t.select();const ok=document.execCommand('copy');t.remove();return ok?Promise.resolve():Promise.reject()};
  (navigator.clipboard?navigator.clipboard.writeText(p).catch(legacy):legacy()).then(()=>{
  document.querySelectorAll('.cpd').forEach(c=>c.remove());const c=document.createElement('span');c.className='cpd';c.textContent='copied!';c.style.left=e.clientX+'px';c.style.top=(e.clientY+14)+'px';document.body.appendChild(c);setTimeout(()=>c.remove(),1200)},()=>{});return}
 if(m&&!e.target.closest('#pmenu'))m.style.display='none'});
document.addEventListener('contextmenu',e=>{const a=e.target.closest('#vtitle [data-file]');if(!a)return;e.preventDefault();fileMenu(a.dataset.file,e.clientX,e.clientY)});
$('#vtab').addEventListener('click',e=>{const a=e.target.closest('[data-v]');if(!a)return;
 if(a.dataset.v==='sym'&&pendFile){const p=pendFile;setHash({s:'',p:'',sf:p});showFile(p);return}setView(a.dataset.v)});

async function doSearch(){const q=$('#q').value.trim(),qp=$('#qpath').value.trim(),kk=$('#qk').value;if(!q)return home();
 const r=[q,...JSON.parse(localStorage.getItem('nncq.recent')||'[]').filter(x=>x!==q)].slice(0,12);localStorage.setItem('nncq.recent',JSON.stringify(r));
 setHash({q,qp,k:kk==='8'?'':kk,f:''},true);$('#qx').style.display='block';recent();
 $('#answer').innerHTML='<div class="blk" style="padding:8px 12px"><span class="spin"></span> reading the question…</div>';
 const mine={};ans=mine;
 try{const d=await T('ask',{question:q,k:+kk,path:qp});if(ans!==mine)return;d._key=q+'\n'+qp+'\n'+kk;
  const fm=new Map();(d.hits||[]).forEach(h=>{const p=fullPath(h.at);if(!fm.has(p))fm.set(p,[]);fm.get(p).push(h)});
  d.files=[...fm.entries()].map(([p,hs])=>({p,hs}));ans=d;fsel=-1;drawAnswer();if(d.files.length)openFile(0)}
 catch(e){if(ans!==mine)return;ans=null;$('#answer').innerHTML=`<div class="blk err" style="padding:8px 12px">${esc(e.message)}</div>`}}

function drawAnswer(){const d=ans,ip=d.interpreted||{},pf=d.portfolio||{},hits=d.hits||[];
 const stw=(/^(strong|fair|weak)/.exec(pf.strength||'')||[])[1]||'';
 const terms=(ip.terms||[]).map(t=>{const m=/^(\S+)(?: -> also (\S+))?(?: -> parts (.+?))?(?: · (.+?))? · in (\d+)\/(\d+) hits$/.exec(t);
  if(!m)return `<span class="tchip">${esc(t)}</span>`;const ext=[m[2],m[3]].filter(Boolean).join(' ');
  return `<span class="tchip" title="${esc(t)}"><b>${esc(m[1])}</b>${ext?` <i>${esc(ext)}</i>`:''} <i>${esc((m[4]||'').replace(' of chunks',' of code'))} · in ${m[5]}/${m[6]}</i></span>`}).join('');
 const ign=(ip.ignored||'').split(', ').filter(Boolean).map(w=>`<span class="tchip ig" title="ignored">${esc(w)}</span>`).join('');
 const voc=(ip.code_vocabulary||'').split(', ').filter(Boolean).map(w=>`<span class="tchip v" data-ask="${esc(w)}" title="ask with this word">${esc(w)}</span>`).join(' ');
 const fbm=/keyword\+meaning (\d+), meaning only (\d+), keyword only (\d+)/.exec(pf.found_by||'')||[0,0,0,0];
 const [b,mo,ko]=[+fbm[1],+fbm[2],+fbm[3]],tot=Math.max(1,b+mo+ko),C1='var(--ok)',C2='var(--acc)',C3='var(--warn)';
 const fb=`<div class="fb"><i style="width:${b/tot*100}%;background:${C1}"></i><i style="width:${mo/tot*100}%;background:${C2}"></i><i style="width:${ko/tot*100}%;background:${C3}"></i></div>
  <div class="leg"><span><i style="background:${C1}"></i>both <b>${b}</b></span><span><i style="background:${C2}"></i>meaning <b>${mo}</b></span><span><i style="background:${C3}"></i>keyword <b>${ko}</b></span></div>`;
 const areas=(pf.areas||[]).map(a=>/^(.+): (\d+) \((.*)\)$/.exec(a)).filter(Boolean),amx=Math.max(1,...areas.map(a=>+a[2]));
 const ab=areas.map(a=>`<span class="an" data-area="${esc(a[1])}" title="narrow to ${esc(a[1])}">&lrm;${esc(a[1])}</span><span class="ab" style="width:${+a[2]/amx*100}%" title="${a[2]} of the shown hits">${'<i></i>'.repeat(Math.min(+a[2],60))}</span><span class="dim">${a[2]}</span>`).join('');
 const refs=s=>esc(s).replace(/\bc(\d+)\b/g,'<span class="r" data-ref="c$1">c$1</span>');
 const links=(d.links||[]).map(l=>`<div>${refs(l)}</div>`).join('');
 const led=[pf.keyword_led_to&&'keyword → '+esc(pf.keyword_led_to),pf.meaning_led_to&&'meaning → '+esc(pf.meaning_led_to)].filter(Boolean).join('<br>');
 const notes=[ip.caution&&'<b style="color:var(--warn)">'+esc(ip.caution)+'</b>',...[ip.exact,pf.strength,ip.meaning,d.note].filter(Boolean).map(esc)].filter(Boolean).join('<br>');
 /* bar = relative strength vs the top hit (rel, from the raw channel scores); rank position only if rel is missing */
 const barw=hs=>{const r=Math.max(...hs.map(h=>h.rel??-1)),best=Math.min(...hs.map(h=>h.rank));return r>=0?Math.max(4,r*100):Math.max(8,100-(best-1)*100/Math.max(1,hits.length))};
 const relp=hs=>{const r=Math.max(...hs.map(h=>h.rel??-1));return `<span class="rp">${r>=0?Math.round(r*100)+'%':''}</span>`};
 const ext=hs=>{const x=hs.find(h=>h.exact);return x?`<span class="ex" title="an exact ${x.exact} name match: shown first, ahead of the ranked hits">exact</span>`:''};
 const why=hs=>hs.map(h=>'#'+h.rank+(h.rel!=null?' · '+Math.round(h.rel*100)+'% of top':'')+(h.why?' · '+h.why:'')+(hs.length>1?' · '+lastName(h.sym):'')).join('\n');
 const files=d.files.map((f,i)=>{const best=Math.min(...f.hs.map(h=>h.rank)),bn=base(f.p),dir=f.p.slice(0,Math.max(0,f.p.length-bn.length-1));
  return `<div class="frow ${i===fsel?'on':''}" data-f="${i}"><span class="rk" title="${esc(why(f.hs))}"><i style="width:${barw(f.hs)}%"></i></span>${relp(f.hs)}${ext(f.hs)}
   <span class="fn">${esc(bn)}</span><span class="fs">${f.hs.map(h=>`<span title="${esc(h.sym)}">${esc(lastName(h.sym))}</span>`).join('')}</span>
   <span class="fd" title="${esc(f.p)}">&lrm;${esc(dir)}</span></div>`}).join('');
 const syms=[];{const seen=new Set();[...hits].sort((x,y)=>x.rank-y.rank).forEach(h=>{if(!h.sym||/^\(/.test(h.sym)||seen.has(h.sym))return;seen.add(h.sym);syms.push(h)})}
 d._syms=syms;
 $('#answer').innerHTML=`<details class="blk" open><summary><span class="tw" title="roll up / unroll">▾</span>${stw?`<span class="st ${stw}" title="${esc(pf.strength)}">${stw}</span>`:''}<span class="h">Read as</span>${terms}${ign}
   <button class="unf" title="clear the path filter (same as × in the filter field)">unfilter</button><span class="dim" style="margin-left:auto">${esc((pf.shown||'').replace(/ \(.*\)/,''))} · ${n(d.ms)} ms</span></summary>
  <div class="bb" data-rz="readas" data-rzmin="60">${voc?`<span class="lab">code says</span><div>${voc}</div>`:''}
   <span class="lab">found by</span><div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap">${fb}</div>
   ${ab?`<span class="lab">areas</span><div class="abar">${ab}</div>`:''}
   ${pf.kinds?`<span class="lab">kinds</span><div>${esc(pf.kinds)}</div>`:''}
   ${links?`<span class="lab">links</span><div class="lnk">${links}</div>`:''}
   ${led?`<span class="lab">leads</span><div class="lnk">${led}</div>`:''}
   ${notes?`<span class="lab">notes</span><div class="lnk">${notes}</div>`:''}</div></details>
  <details class="blk" open><summary><span class="tw" title="roll up / unroll">▾</span><span class="h">Files</span><span class="dim">${multi?`in <b>${esc(pSel())}</b> · `:''}${d.files.length} files · ${hits.length} hits · pick one to open it on the right</span><button class="unf" title="clear the path filter (same as × in the filter field)">unfilter</button></summary>
   <div class="files" data-rz="files" data-rzmin="80">${files||'<div class="empty">nothing found</div>'}</div></details>
  ${syms.length?`<details class="blk" open><summary><span class="tw" title="roll up / unroll">▾</span><span class="h">Symbols</span><span class="dim">${syms.length} best matches · pick one to open it in the Symbol explorer</span></summary>
   <div class="files" data-rz="syms" data-rzmin="60">${syms.map((h,i)=>{const bn=base(fullPath(h.at));
    return `<div class="frow" data-hs="${i}" title="${esc(h.sym)} · ${esc(h.at)}"><span class="rk" title="${esc(why([h]))}"><i style="width:${barw([h])}%"></i></span>${relp([h])}${ext([h])}
     <span class="fn sq">${esc(h.sym)}</span><span class="kind k-${esc(h.kind)}">${esc(h.kind)}</span><span class="fd">&lrm;${esc(bn)}</span></div>`}).join('')}</div></details>`:''}`}
$('#answer').addEventListener('click',e=>{
 const v=e.target.closest('[data-ask]');if(v){$('#q').value=v.dataset.ask;doSearch();return}
 const a=e.target.closest('[data-area]');if(a){$('#qpath').value=a.dataset.area;doSearch();return}
 const r=e.target.closest('[data-ref]');if(r){const i=ans.files.findIndex(f=>f.hs.some(h=>h.ref===r.dataset.ref));if(i>=0){target('sym');openFile(i,r.dataset.ref)}return}
 const hs=e.target.closest('[data-hs]');if(hs){const h=ans._syms[+hs.dataset.hs];document.querySelectorAll('#answer .frow').forEach(x=>x.classList.toggle('on',x===hs));target('sym');openSym(h.sym,fullPath(h.at));return}
 const f=e.target.closest('[data-f]');if(f){target('sym');openFile(+f.dataset.f)}});

async function openFile(i,ref){const d=ans;fsel=i;setHash({f:i||''});document.querySelectorAll('#answer .frow').forEach(x=>x.classList.toggle('on',+x.dataset.f===i));
 const f=d.files[i];pendFile=f.p;setView('hits');if(syncOn)$('#sq').value='';follow({p:f.p});
 $('#vhits').innerHTML=f.hs.map(h=>{const [a,b]=span(h.at);
  const facts=[['signature',h.sig&&`<span class="sig">${esc(h.sig)}</span>`],['doc',h.doc&&esc(h.doc)],['calls',h.calls&&esc(h.calls)],['callers',h.callers&&esc(h.callers)],
   ['bases',h.bases&&esc(h.bases)],['members',h.members&&esc(h.members)+(h.derived?` · ${h.derived} derived`:'')],['also at',h.also_at&&esc(h.also_at.join(', '))]].filter(x=>x[1]);
  return `<div class="hit${f.hs.length>1&&h.ref!==ref?' cl':''}" id="h-${h.ref}"><div class="hh"><span class="hc tw" title="roll up / unroll">▾</span><span class="dim" style="font-size:11px">#${h.rank}</span><span class="kind k-${esc(h.kind)}">${esc(h.kind)}</span>
    <span class="sym" data-sym="${esc(h.sym)}" data-path="${esc(f.p)}" title="open in the symbol view">${short(h.sym)}</span><span class="dim mono">${a}-${b}</span>
    <span class="why">${String(h.why||'').split(' · ').filter(Boolean).map(w=>`<span>${esc(w)}</span>`).join('')}</span></div>
   ${facts.length?`<div class="facts">${facts.map(([l,v])=>`<span class="lab">${l}</span><div>${v}</div>`).join('')}</div>`:''}
   <pre class="code tall" data-ref="${h.ref}"><span class="spin" style="margin:4px 12px"></span></pre></div>`}).join('');
 $('#vhits').scrollTop=0;if(ref){const el=$('#h-'+ref);if(el)el.scrollIntoView({block:'start'})}
 delete $('#vhits').dataset.t;clearTimeout(openFile.t);if(!ref)openFile.t=setTimeout(()=>{const h=$('#vhits .hit');if(ans===d&&fsel===i&&h&&!$('#vhits').dataset.t)h.classList.remove('cl')},5000);
 const peeks=new Set(f.hs.flatMap(h=>(h.peek||[]).map(p=>+(/^(\d+):/.exec(p)||[])[1]).filter(Boolean)));
 try{const x=await T('expand',{refs:f.hs.map(h=>h.ref).join(','),what:'code'});if(ans!==d||fsel!==i)return;
  for(const it of x.items||[]){const el=$(`#vhits pre[data-ref="${it.ref}"]`);if(!el)continue;
   if(it.error||!it.code){el.innerHTML=`<span class="err" style="padding:0 12px">${esc(it.error||'no code')}</span>`;continue}
   const c=numbered(it.code);NC.fill(el,c.text,c.start,f.p,peeks);
   const m=/start=(\d+), end=(\d+)/.exec(it.more||'');
   if(m)el.insertAdjacentHTML('afterend',`<div class="more" data-p="${esc(f.p)}" data-a="${m[1]}" data-b="${m[2]}">show the remaining ${+m[2]-+m[1]+1} lines</div>`)}}
 catch(e){$('#vhits').insertAdjacentHTML('afterbegin',`<div class="err" style="padding:6px 12px">${esc(e.message)}</div>`)}}
$('#vhits').addEventListener('click',async e=>{const s=e.target.closest('.sym[data-sym]');if(s&&s.dataset.sym){openSym(s.dataset.sym,s.dataset.path);return}
 const hc=e.target.closest('.hit>.hh>.tw');if(hc){$('#vhits').dataset.t=1;hc.closest('.hit').classList.toggle('cl');return}
 const m=e.target.closest('.more');if(!m)return;m.innerHTML='<span class="spin"></span>';
 const d=await T('read_code',{path:m.dataset.p,start:+m.dataset.a,end:+m.dataset.b});const c=numbered(d.code);
 const more=document.createElement('span');m.previousElementSibling.appendChild(more);NC.fill(more,c.text,c.start,d.path);m.remove()});

/* ---------- symbol explorer ---------- */
let tmode=(t=>t==='types'||t==='deps'?'depends':t)(localStorage.getItem('nncq.tmode')||'outline'),cur=null,nodes=[],selNode=null;
const reDef=/^(\S+) \[(\w+)\] (.+):(\d+)-(\d+)\s*\n?\s*(.*)$/s,reCaller=/^(\S+)\s{2,}(.+?):(\d+)(?:\s+(.*))?$/,
 reCall=/^L(\d+) (\S+)(?: x(\d+))? (?:-> (.*)|\((.*)\))$/,reOut=/^(\s*)(\d+)-(\d+) (\S+) (\S+)\s+\|\s?(.*)$/;
function short(sym){const p=String(sym).split(/::|\./);const l=p.pop();return (p.length?`<span class="q">${esc(p.slice(-1)[0])}::</span>`:'')+`<b>${esc(l)}</b>`}
function mk(o){o.id=nodes.length;nodes.push(o);return o}
function tnode(nd){const car=nd.leaf?'':nd.open?'▾':'▸';const lab=nd.label||short(nd.sym);
 return `<li><div class="tn ${selNode===nd.id?'cur':''}" data-id="${nd.id}"><span class="car" data-t="${nd.id}">${nd.loading?'<span class="spin"></span>':car}</span><span class="nm" title="${esc(nd.sym||'')}">${lab}</span>
  ${nd.badge?`<span class="badge ${nd.bw?'w':'k-'+esc(nd.badge)}">${esc(nd.badge)}</span>`:''}${nd.extra||''}${nd.sym&&nd.path&&!nd.noroot?`<span class="rr" data-r="${nd.id}" title="explore this symbol">◎</span>`:''}<span class="f" title="${esc(nd.path||'')}">${nd.path?'&lrm;'+esc(nd.path)+(nd.line?':'+nd.line:''):''}</span></div>
  ${nd.open&&nd.kids?`<ul class="tree">${nd.kids.map(tnode).join('')||'<li class="dim" style="padding:2px 22px">none</li>'}</ul>`:''}</li>`}
function drawTree(){const roots=nodes.filter(x=>x.root);$('#tree').innerHTML=roots.length?`<ul class="tree root">${roots.map(tnode).join('')}</ul>`:'<div class="empty">Find a symbol, or click one in search hits.</div>';
 if(tmode==='depends'&&roots.length&&DEPS.sum)depsUi()}
function ancestors(nd){const s=new Set();for(let p=nd;p;p=p.parent!=null?nodes[p.parent]:null)s.add(p.sym);return s}
async function expand(nd){if(nd.leaf)return;if(nd.kids){nd.open=!nd.open;drawTree();return}
 nd.loading=true;drawTree();
 try{nd.kids=await nd.load(nd)}catch(e){nd.kids=[mk({label:`<span class="err">${esc(e.message)}</span>`,leaf:true})]}
 nd.kids.forEach(c=>c.parent=nd.id);const anc=ancestors(nd);
 const mark=c=>{if(c.sym&&anc.has(c.sym)&&!c.leaf){c.leaf=true;c.badge=tmode==='depends'?'cycle ↺':'recursion';c.bw=true}else if(!c.sym&&c.kids)c.kids.forEach(mark)};
 nd.kids.forEach(mark);      /* also inside folder groups (Depends outline) */
 nd.loading=false;nd.open=true;drawTree()}
/* the API's structured rows (callers_list / calls_list / definitions_list); the text forms are for agents */
const sfx=c=>(c.times>1?`<span class="badge">×${c.times}</span>`:'')+(c.test?'<span class="badge k-test">test</span>':'')
 +(c.by_name?'<span class="badge bn" title="matched by name only: may be another function with this name">by name</span>':c.match&&!['unique name','by name'].includes(c.match)?`<span class="badge">${esc(c.match)}</span>`:'');
const loadCallers=async nd=>{const d=await T('called_by',{name:nd.sym,path:nd.dpath||'',limit:80});
 const out=d.callers_list?d.callers_list.map(c=>mk({sym:c.sym,path:c.path,line:c.line,dpath:c.path,extra:sfx(c),leaf:/^\(/.test(c.sym),noroot:/^\(/.test(c.sym),load:loadCallers}))
  :(d.callers||[]).map(s=>{const m=reCaller.exec(s);return m?mk({sym:m[1],path:m[2],line:+m[3],dpath:m[2],extra:m[4]?`<span class="badge">${esc(m[4])}</span>`:'',load:loadCallers}):mk({label:esc(s),leaf:true})});
 if(d.call_sites_total&&d.shown&&d.call_sites_total>d.shown)out.push(mk({label:`<span class="dim">… ${d.call_sites_total-d.shown} more call sites</span>`,leaf:true}));return out};
const loadCallees=async nd=>{const d=await T('calls',{name:nd.sym,path:nd.dpath||''});const site=(d.defined_at||[])[0]||nd.dpath||'';const sp=site.replace(/:\d+(-\d+)?$/,'');
 const minor=(d.calls||[]).filter(s=>/^\+ \d+ /.test(s)).map(s=>mk({label:`<span class="dim">${esc(s)}</span>`,leaf:true}));
 if(d.calls_list)return d.calls_list.map(c=>c.external?mk({label:`<span class="dim">${esc(c.name)}</span>`,leaf:true,badge:'external',path:sp,line:c.line,site:true})
   :!c.sym?mk({sym:c.name,label:`<b>${esc(c.name)}</b>`,badge:c.candidates+' candidates',bw:true,path:sp,line:c.line,site:true,noroot:true,load:loadCands})
   :mk({sym:c.sym,path:c.path,line:c.def_line,dpath:c.path,extra:(c.times>1?`<span class="badge">×${c.times}</span>`:'')+(c.note?`<span class="badge bn">${esc(c.note)}</span>`:''),callLine:c.line,callPath:sp,load:loadCallees})).concat(minor);
 return (d.calls||[]).map(s=>{const m=reCall.exec(s);if(!m)return mk({label:esc(s),leaf:true});const [,ln,name,times,to,ext]=m;
  if(ext)return mk({label:`<span class="dim">${esc(name)}</span>`,leaf:true,badge:'external',path:sp,line:+ln,site:true});
  const amb=/^(\d+) definitions \(ambiguous\)/.exec(to||'');
  if(amb)return mk({sym:name,label:`<b>${esc(name)}</b>`,badge:amb[1]+' candidates',bw:true,path:sp,line:+ln,site:true,noroot:true,load:loadCands});
  const t=/^(\S+) (.+?):(\d+)(?:\s{2,}.*)?$/.exec(to||'');
  return t?mk({sym:t[1],path:t[2],line:+t[3],dpath:t[2],badge:times?'×'+times:'',callLine:+ln,callPath:sp,load:loadCallees}):mk({label:esc(s),leaf:true})})};
const defsOf=f=>f.definitions_list||(f.definitions||[]).map(s=>reDef.exec(s)).filter(Boolean).map(m=>({sym:m[1],kind:m[2],path:m[3],start:+m[4],end:+m[5]}));
const loadCands=async nd=>{const d=await T('find_symbol',{name:nd.sym});
 return defsOf(d).map(x=>mk({sym:x.sym,path:x.path,line:x.start,dpath:x.path,badge:x.kind,load:loadCallees}))};
async function outlineTree(path){const d=await T('file_outline',{path});const roots=[],stack=[];
 for(const s of d.symbols||[]){const m=reOut.exec(s);if(!m)continue;const dep=m[1].length/2;
  const nd=mk({sym:m[5],path:d.path,line:+m[2],end:+m[3],dpath:d.path,badge:m[4],kids:[],open:true,leaf:false});
  while(stack.length>dep)stack.pop();(stack.length?stack[stack.length-1].kids:roots).push(nd);if(stack.length)nd.parent=stack[stack.length-1].id;stack.push(nd)}
 for(const x of nodes)if(x.kids&&!x.kids.length&&x.badge){x.leaf=true;delete x.kids}
 return roots}
/* ---------- Depends: dependency graph of the selected type (a member: its owner type) or file (includes / imports).
   A thumbnail of the generated 'depends' view (click: full graph in the Model explorer), or a rollup outline grouped
   by folder, expandable per node (lazy, a cycle stops at ↺) ---------- */
const DEPS={view:localStorage.getItem('nncq.depview')||'thumb',sum:null,key:''};
const EKIND={inherits:'interface',composes:'class',aggregates:'struct',associates:'component',depends:'package',instantiates:'function',var:'config',include:'module',import:'module'};
const ekb=k=>{const c=NC.pal[EKIND[k]]||NC.pal.block;return `<span class="badge" style="background:${c[0]};color:${c[1]}">${esc(k)}</span>`};
let curFile='',pendFile='';   /* a Files row picked in Active search: the Symbol tab opens on it */
const depArgs=()=>cur?{name:cur.sym,mode:'type'}:{name:curFile,mode:'include'};
function depRows(d,id,way){const by=new Map();for(const e of d.edges||[]){const o=way==='out'?(e.from===id&&e.to):(e.to===id&&e.from);if(!o)continue;if(!by.has(o))by.set(o,[]);by.get(o).push(e)}
 const folders=new Map();
 for(const [o,es] of by){const x=(d.nodes||[]).find(y=>y.id===o)||{id:o,label:o,path:''};const n=es.reduce((a,e)=>a+(e.n||1),0),cyc=es.some(e=>e.cycle);
  const nd=mk({sym:x.id,label:d.mode==='include'?`<b>${esc(x.label)}</b>`:'',path:x.path,line:x.line,dpath:x.path,file:d.mode==='include',noroot:d.mode==='include',
   extra:es.map(e=>ekb(e.kind)).join('')+(n>1?`<span class="badge">×${n}</span>`:''),badge:cyc?'cycle ↺':d.mode==='include'?'':x.kind,bw:cyc,leaf:cyc,load:cyc?null:depLoader(way,d.mode)});
  const f=(x.path||'').split('/').slice(0,-1).join('/')||'(root)';if(!folders.has(f))folders.set(f,[]);folders.get(f).push(nd)}
 const more=(way==='out'?d.more_out:d.more_in)||{},out=[];
 for(const [f,ks] of folders){if(folders.size===1){out.push(...ks);break}const g=mk({label:`<span class="dim">${esc(f)}/</span> <span class="badge">${ks.length}</span>`,kids:ks,open:ks.length<=6});ks.forEach(k=>k.parent=g.id);out.push(g)}
 if(more[id])out.push(mk({label:`<span class="dim">+${more[id]} more</span>`,leaf:true}));return out}
const depLoader=(way,mode)=>async nd=>{const d=await T('depends',{name:nd.sym,mode,direction:way,depth:1,limit:40});d.mode=mode;return depRows(d,d.root||nd.sym,way)};
async function depsTree(){const a=depArgs(),d=await T('depends',{...a,direction:'both',depth:1,limit:40});d.mode=a.mode;
 if(d.error)return [mk({label:`<span class="dim">${esc(a.name)}: ${esc(d.error)}</span>`,leaf:true})];
 const outs=(d.edges||[]).filter(e=>e.from===d.root).length,ins=(d.edges||[]).filter(e=>e.to===d.root).length;DEPS.sum={a,d,outs,ins};
 const own=a.mode==='type'&&d.type!==cur.sym?`<span class="dim"> · owner of ${short(cur.sym)}</span>`:'';
 const root=mk({sym:d.root,path:d.path||d.file,line:d.line||1,dpath:d.path||d.file,noroot:true,kids:[],open:true,
  label:(a.mode==='type'?`${short(d.root)} <span class="kind k-${esc(d.kind)}">${esc(d.kind)}</span>`:`<b>${esc(base(d.root))}</b> <span class="kind k-file">file</span>`)+own});
 const o=mk({label:`<span class="dim">${a.mode==='type'?'depends on':'includes'} →</span>`,kids:depRows(d,d.root,'out'),open:true}),
  i=mk({label:`<span class="dim">← ${a.mode==='type'?'used by':'included by'}</span>`,kids:depRows(d,d.root,'in'),open:true});
 for(const g of [o,i]){g.parent=root.id;g.kids.forEach(c=>c.parent=g.id);if(!g.kids.length){g.leaf=true;g.label+=' <span class="dim">none</span>';delete g.kids}}
 root.kids=[o,i];return [root]}
let MMD=null,thumbN=0;
function mermaidReady(){if(window.mermaid)return Promise.resolve();if(MMD)return MMD;MMD=new Promise((ok,no)=>{const s=document.createElement('script');s.src='vendor/mermaid.min.js'+(tok?'?token='+encodeURIComponent(tok):'');
  s.onload=()=>{mermaid.initialize({startOnLoad:false,theme:'dark',securityLevel:'strict',maxTextSize:500000,maxEdges:5000,flowchart:{htmlLabels:true},themeVariables:{darkMode:true,background:'#0b0d11',lineColor:'#8b95a7',fontSize:'12px'}});ok()};
  s.onerror=()=>{MMD=null;no(new Error('Mermaid is not available (nncq uml init)'))};document.head.appendChild(s)});return MMD}
/* the generated 'depends' view, scaled into a thumbnail; a click opens it in the Model explorer */
async function depsThumb(){const box=$('#dthumb');if(!box)return;const a=depArgs();box.innerHTML='<div class="empty"><span class="spin"></span> generating…</div>';
 try{const v=await T('uml_view',{kind:'depends',...(a.mode==='type'?{subject:a.name}:{path:a.name}),depth:2,format:'mermaid'});DEPS.key=v.key;
  await mermaidReady();if(!box.isConnected)return;const {svg}=await mermaid.render('dt'+(++thumbN),v.mermaid);box.innerHTML=svg;const el=box.querySelector('svg');
  el.style.maxWidth='100%';el.style.maxHeight='100%';el.style.width='100%';el.removeAttribute('height');box.title='open the full dependency graph in the Model explorer';
  const cyc=/(\d+) cycle/.exec(v.mermaid);if(cyc)$('#dsum').insertAdjacentHTML('beforeend',` · <span class="badge w">${cyc[1]} cycle${cyc[1]>1?'s':''} ↺</span>`)}
 catch(e){const z=document.getElementById('ddt'+thumbN);if(z)z.remove();box.innerHTML=`<div class="empty err">${esc(e.message||e)}</div>`}}
$('#tree').addEventListener('click',e=>{const t=e.target.closest('#dthumb');if(!t||!DEPS.key)return;e.stopPropagation();target('model',true);
 mnav('#/uml/view/'+encodeURIComponent('view:'+DEPS.key)+'?view='+encodeURIComponent(DEPS.key),true)},true);
function depsUi(){const s=DEPS.sum;if(!s)return;const t=$('#tree');
 t.insertAdjacentHTML('afterbegin',`<div class="dhead"><span class="seg"><a data-dv="thumb" class="${DEPS.view==='thumb'?'on':''}">graph</a><a data-dv="outline" class="${DEPS.view==='outline'?'on':''}">outline</a></span>
  <span class="dim" id="dsum">${s.a.mode==='type'?'type':'file'} · ${s.outs} out · ${s.ins} in${s.d.cycles?` · <span class="badge w">${s.d.cycles} cycle${s.d.cycles>1?'s':''} ↺</span>`:''}</span></div>`);
 if(DEPS.view==='thumb'){const u=t.querySelector('ul.tree');if(u)u.hidden=true;t.insertAdjacentHTML('beforeend','<div id="dthumb"></div>');depsThumb()}}
/* one build at a time: two at once (a file opened while the mode changes) both fill nodes and draw doubled roots */
let BTQ=Promise.resolve();
function buildTree(){return BTQ=BTQ.then(buildTree1,buildTree1)}
async function buildTree1(){nodes=[];selNode=null;if(!cur&&!curFile){drawTree();return}
 if(!cur&&(tmode==='callers'||tmode==='callees')){$('#tree').innerHTML=`<div class="empty dim">${tmode} needs a symbol: pick one in the outline</div>`;return}
 $('#tree').innerHTML='<div class="empty"><span class="spin"></span></div>';
 try{if(tmode==='callers'||tmode==='callees'){const r=mk({root:true,sym:cur.sym,path:cur.path,line:cur.line,dpath:cur.path,noroot:true,load:tmode==='callers'?loadCallers:loadCallees});
   r.label=`${short(cur.sym)} <span class="dim">${tmode==='callers'?'is called by':'calls'}</span>`;drawTree();await expand(r)}
  else if(tmode==='outline'){$('#s-symbols').classList.remove('idle');(await outlineTree(cur?cur.path:curFile)).forEach(r=>r.root=true);const hit=cur&&nodes.find(x=>x.sym===cur.sym);if(hit)selNode=hit.id;drawTree();
   const el=$('#tree .tn.cur');if(el)el.scrollIntoView({block:'nearest'})}
  else{DEPS.sum=null;$('#s-symbols').classList.remove('idle');(await depsTree()).forEach(r=>r.root=true);drawTree()}}
 catch(e){$('#tree').innerHTML=`<div class="empty err">${esc(e.message)}</div>`}}
function segs(){document.querySelectorAll('#tmode a').forEach(a=>a.classList.toggle('on',a.dataset.m===tmode))}
$('#tmode').addEventListener('click',e=>{const a=e.target.closest('[data-m]');if(!a)return;tmode=a.dataset.m;localStorage.setItem('nncq.tmode',tmode);segs();buildTree()});
$('#tree').addEventListener('click',async e=>{const dv=e.target.closest('[data-dv]');if(dv){DEPS.view=dv.dataset.dv;localStorage.setItem('nncq.depview',DEPS.view);drawTree();return}
 const r=e.target.closest('[data-r]');if(r){const nd=nodes[+r.dataset.r];openSym(nd.sym,nd.dpath||nd.path);return}
 const t=e.target.closest('[data-t]');const row=e.target.closest('.tn');if(!row)return;const nd=nodes[+row.dataset.id];
 if(t&&!nd.leaf){expand(nd);return}
 /* the outline is the file's own structure: a picked row becomes the target, so the card, tree and code agree */
 if(tmode==='outline'&&nd.sym&&!nd.noroot&&(nd.dpath||nd.path)){if(!cur||cur.sym!==nd.sym)openSym(nd.sym,nd.dpath||nd.path);return}
 selNode=nd.id;drawTree();
 if(nd.resolve&&!nd.path){try{const x=defsOf(await T('find_symbol',{name:nd.sym,kind:'type'}))[0];if(x){Object.assign(nd,{path:x.path,line:x.start,end:x.end,dpath:x.path});drawTree();show(x.path,x.start,x.end);selSync(nd)}}catch(err){}return}
 selSync(nd);
 if(nd.callPath&&tmode==='callees')show(nd.callPath,nd.callLine);else if(nd.path)show(nd.path,nd.line,nd.end);});
$('#tree').addEventListener('dblclick',e=>{const row=e.target.closest('.tn');if(!row)return;const nd=nodes[+row.dataset.id];if(nd.file)return openPath(nd.path);if(nd.sym&&!nd.noroot)openSym(nd.sym,nd.dpath||nd.path)});
async function show(path,line,end){setView('sym');closeEdit();$('#cpath').innerHTML=`<span class="mono">${esc(path)}</span><span>${line?':'+line:''}</span><span style="flex:1"></span><a class="ced" data-path="${esc(path)}" data-line="${line||1}" title="edit this file here (Ctrl+S saves, Esc cancels)">Edit</a>`;$('#sview').innerHTML='<span class="spin"></span>';
 try{const a=Math.max(1,(line||1)-15),b=end&&end-line<300?end+8:(line||1)+60;const d=await T('read_code',{path,start:a,end:b});const c=numbered(d.code);
  const box=$('#sview').parentElement,center=()=>{const mkr=$('#sview #mk');if(mkr)box.scrollTop=mkr.offsetTop-box.clientHeight/2};
  const done=NC.fill($('#sview'),c.text,c.start,d.path,line);center();const top=box.scrollTop;await done;if(box.scrollTop===top)center()}   /* again once links and layout settle */
 catch(e){$('#sview').innerHTML=`<span class="err">${esc(e.message)}</span>`}}
/* edit mode for the symbol explorer's code: the shared editor in place of the view */
/* Sync views: a row picked in a tree (callers, callees, outline, type tree) is a selection too: the model pane shows its
   default diagram, as one history entry; the tree itself keeps its root (double-click / ◎ re-roots) */
function selSync(nd){if(!nd||!nd.sym||/^\(/.test(nd.sym)||nd.site||!(nd.dpath||nd.path))return;const t=nd.file?{p:nd.path}:{s:nd.sym,p:nd.dpath||nd.path};
 noteSym(t);if(!syncOn)return;const h=dhash(t).slice(1);setHash({m:h},true);mrestore(h)}
function closeEdit(){const e=$('#sedit');if(e){e.remove();$('#sview').parentElement.hidden=false}}
$('#cpath').addEventListener('click',e=>{const a=e.target.closest('.ced');if(!a)return;e.preventDefault();closeEdit();const pb=$('#sview').parentElement;pb.hidden=true;
 const box=document.createElement('div');box.id='sedit';box.style.cssText='flex:1;min-height:0;display:flex;flex-direction:column';pb.after(box);const path=a.dataset.path,line=+a.dataset.line;
 NC.editor(box,{repo:multi&&sel?sel:'',path,line,onClose:()=>{closeEdit();TC.clear();show(path,line)},onSaved:()=>TC.clear()})});
function chips(list,label){if(!list||!list.length)return'';return `<div class="chips"><span class="dim" style="font-size:11px;padding:2px 0">${label}</span>${list.slice(0,12).map(s=>{
 if(typeof s==='object')return `<span class="chip" data-s="${esc(s.sym)}" data-p="${esc(s.path||'')}" title="${esc(s.sym)} · ${esc(s.path||'')}:${s.def_line||s.line||''}">${short(s.sym)}${s.times>1?` <span class="dim">×${s.times}</span>`:''}${s.test?' <span class="dim">test</span>':''}${s.by_name?' <i class="dim">by name</i>':''}</span>`;
 const m=reCaller.exec(s)||reCall.exec(s);
 const sym=m?(reCaller.test(s)?m[1]:((/^(\S+) /.exec(m[4]||'')||[])[1]||m[2])):s.split(' ')[0];return `<span class="chip" data-s="${esc(sym)}" title="${esc(s)}">${short(sym)}</span>`}).join('')}${list.length>12?`<span class="dim" style="font-size:11px">+${list.length-12}</span>`:''}</div>`}
$('#scard').addEventListener('click',e=>{const fp=e.target.closest('[data-fp]');if(fp){if(cur||curFile!==fp.dataset.fp)openPath(fp.dataset.fp);return}
 const c=e.target.closest('[data-s]');if(c)openSym(c.dataset.s,c.dataset.p||'')});
function findSym(q){q=(q||'').trim();if(q)openSym(q)}
/* quiet: a selection synced from the Model explorer (no pane swap, no history entry of its own, no follow back) */
async function openSym(name,path,again,quiet){pendFile='';if(!nav&&!quiet)target('sym');$('#sq').value=name;setHash({s:name,p:path||'',sf:''},!again&&!quiet);setView('sym');
 $('#scard').innerHTML='<span class="spin"></span>';
 try{let d;try{d=await T('symbol_context',{name,path:path||''})}catch(e){d={error:e.message}}
  if(d.error||!d.defined_at){const f=await T('find_symbol',{name});const defs=defsOf(f).map(x=>[null,x.sym,x.kind,x.path,x.start]);
   if(defs.length===1)return openSym(defs[0][1],defs[0][3],true,quiet);
   $('#scard').innerHTML=`<div class="t">${esc(name)}</div><div class="dim">${defs.length?defs.length+' definitions: pick one':'not found'+(d.error?': '+esc(d.error):'')}</div>
    <div class="chips">${defs.map(m=>`<span class="chip" data-s="${esc(m[1])}" data-p="${esc(m[3])}" title="${esc(m[3])}:${m[4]}"><b>${esc(m[1])}</b> <span class="dim">${esc(m[2])} · ${esc(base(m[3]))}</span></span>`).join('')}</div>`;return}
  const at=String(d.defined_at[0]),m=/^(.+):(\d+)(?:-(\d+))?$/.exec(at),p=m?m[1]:at,a=m?+m[2]:1,b=m&&m[3]?+m[3]:a;
  cur={sym:d.symbol||name,req:name,path:p,line:a,end:b,kind:d.kind,parent:d.parent||''};curFile='';if(syncOn)$('#sq').value=cur.sym;$('#s-symbols').classList.remove('idle');setView('sym');
  if(!nav&&!quiet)srecentAdd(cur.sym,p);else srecent();if(!quiet)follow({s:cur.sym,p});
  const facts=[d.call_sites_total&&`<span class="chip"><b>${esc(d.call_sites_total)}</b></span>`,d.mentioned_in_files!=null&&`<span class="chip">mentioned in <b>${n(d.mentioned_in_files)}</b> files</span>`,
   d.defined_at.length>1&&`<span class="chip">${d.defined_at.length} definitions</span>`].filter(Boolean).join('');
  $('#scard').innerHTML=`<a class="fh mono" data-fp="${esc(p)}" title="open this file in the Symbol explorer">${esc(p)}<span class="dim">:${a}</span></a><div class="t">${short(cur.sym)} <span class="kind k-${esc(d.kind||'')}">${esc(d.kind||'')}</span></div>
   ${d.parent?`<div class="dim" style="font-size:11px">in <span class="chip" data-s="${esc(d.parent)}">${esc(d.parent)}</span></div>`:''}
   ${d.signature?`<div class="sig">${esc(d.signature)}</div>`:''}<div class="chips">${facts}</div>
   ${chips(d.bases,'bases')}${chips(d.derived,'derived')}${chips(d.callers_list||d.callers,'callers')}${chips(d.calls_list?d.calls_list.filter(c=>c.sym):(d.calls||[]).filter(s=>!/ambiguous|not in index/.test(s)),'calls')}`;
  show(p,a,b);buildTree()}
 catch(e){$('#scard').innerHTML=`<span class="err">${esc(e.message)}</span>`}}

/* ---------- panes: dashboard | Symbol explorer | Model explorer; collapsible to a strip, resizable, persisted ---------- */
const PANES=['dash','sym','model'],PDEF={dash:36,sym:30,model:34};
const PS=(()=>{let s={};try{s=JSON.parse(localStorage.getItem('nncq.panes'))||{}}catch(e){}return {w:{...PDEF,...(s.w||{})},c:{dash:false,sym:false,model:false,...(s.c||{})}}})();
if(QS.has('collapse')){const l=QS.get('collapse').split(',');PANES.forEach(p=>PS.c[p]=l.includes(p))}   /* test hook: ?collapse=sym,model */
const paneEl=p=>document.querySelector(`.xp[data-pane="${p}"]`);
function layout(){PANES.forEach(p=>{const el=paneEl(p);el.classList.toggle('col',!!PS.c[p]);el.style.flex=PS.c[p]?'':`${PS.w[p]} 1 0px`});
 document.querySelectorAll('.xs').forEach(s=>{const i=+s.dataset.i;s.classList.toggle('off',!!PS.c[PANES[i]]||!PANES.slice(i+1).some(p=>!PS.c[p]))});
 localStorage.setItem('nncq.panes',JSON.stringify(PS))}
function setCol(p,c){if(!!PS.c[p]===c)return;PS.c[p]=c;layout();if(!c&&p==='model')catchUp()}
/* an action aimed at an explorer: expanded -> just navigate it; collapsed -> it swaps with the other explorer,
   or, when both are collapsed, with the dashboard pane */
function target(t,quiet){if(!PS.c[t])return;const o=t==='sym'?'model':'sym';
 if(!PS.c[o])PS.c[o]=true;else PS.c.dash=true;PS.c[t]=false;layout();if(t==='model'&&!quiet)catchUp()}
document.addEventListener('click',e=>{const b=e.target.closest('.xc[data-col]');if(b){setCol(b.dataset.col,true);return}
 const x=e.target.closest('.xp.col');if(x)setCol(x.dataset.pane,false)});
document.addEventListener('pointerdown',e=>{const s=e.target.closest('.xs');if(!s||s.classList.contains('off'))return;const i=+s.dataset.i;
 const L=PANES.slice(0,i+1).reverse().find(p=>!PS.c[p]),R=PANES.slice(i+1).find(p=>!PS.c[p]);if(!L||!R)return;
 e.preventDefault();const a=paneEl(L).getBoundingClientRect().width,b=paneEl(R).getBoundingClientRect().width,sum=PS.w[L]+PS.w[R],x0=e.clientX,MIN=240;
 s.setPointerCapture(e.pointerId);s.classList.add('on');document.body.classList.add('drag');
 const mv=ev=>{const nl=Math.max(MIN,Math.min(a+b-MIN,a+ev.clientX-x0));PS.w[L]=sum*nl/(a+b);PS.w[R]=sum-PS.w[L];layout()};
 const up=()=>{s.removeEventListener('pointermove',mv);s.removeEventListener('pointerup',up);s.classList.remove('on');document.body.classList.remove('drag')};
 s.addEventListener('pointermove',mv);s.addEventListener('pointerup',up)});
document.addEventListener('dblclick',e=>{if(e.target.closest('.xs')){PS.w={...PDEF};layout()}});

/* ---------- the Model explorer: /views?embed=1 in an iframe; with Sync views on it follows the Symbol explorer ---------- */
const fr=$('#mframe');let frReady=false,frPend=null,missed=false,lastT=null,skipFollow=false,noFollow=false;
/* the last selection in any pane, kept even while unsynced: {src:'sym', t:{s, p}} | {src:'model', h, code:{q, path}} */
let LAST=null;
function noteSym(t){if(t&&!nav)LAST={src:'sym',t}}
function dhash(t){const p=new URLSearchParams();if(t&&t.s)p.set('s',t.s);if(t&&t.p)p.set('p',t.p);if(multi&&sel)p.set('repo',sel);const q=p.toString();return '#/uml/default'+(q?'?'+q:'')}
function mnav(h,push){if(!frReady){frPend=h;return}const w=fr.contentWindow;if(w.location.hash===h)return;
 if(push)w.location.hash=h;else w.location.replace(w.location.pathname+w.location.search+h)}
fr.addEventListener('load',()=>{frReady=true;syncUi();if(frPend){const h=frPend;frPend=null;mnav(h)}});
function curTarget(){return view==='sym'&&cur?{s:cur.sym,p:cur.path}:view==='sym'&&curFile?{p:curFile}:view==='hits'&&ans&&ans.files&&fsel>=0?{p:ans.files[fsel].p}:null}
function follow(t){lastT=t;noteSym(t);$('#mlink').href='views'+dhash(curTarget()||t);if(!syncOn||skipFollow||noFollow||restoringM)return;
 if(PS.c.model){missed=true;return}missed=false;mnav(dhash(t))}
function catchUp(){if(missed&&lastT&&syncOn){missed=false;mnav(dhash(lastT))}}
$('#mlink').addEventListener('click',e=>{if(e.ctrlKey||e.metaKey||e.shiftKey||e.button)return;e.preventDefault();
 target('model',true);missed=false;mnav(dhash(curTarget()),true)});
/* called by the embedded Model explorer (same origin) */
let restoringM=false;
/* Sync views: one shared setting (this header, the Model explorer's header, localStorage, the URL) */
let syncOn=(()=>{const h=new URLSearchParams(location.hash.slice(1));return h.has('sync')?h.get('sync')==='1':localStorage.getItem('nncq.sync2')!=='0'})();   /* default on; only an explicit untick turns it off (nncq.sync2: the old key could be off by accident) */
function syncUi(){$('#csync').checked=syncOn;try{const c=fr.contentDocument&&fr.contentDocument.querySelector('#csync');if(c)c.checked=syncOn}catch(e){}}
function setSync(v){if(v===syncOn)return syncUi();syncOn=v;askUi();localStorage.setItem('nncq.sync2',v?'1':'0');syncUi();
 /* turning it on syncs to the source of the last selection, as if sync had been on then: one history entry */
 if(v){if(LAST&&LAST.src==='model'){setHash({sync:'1'});nncqHost.modelPick({h:LAST.h,...(LAST.code||{})});return}
  const t=LAST&&LAST.src==='sym'?LAST.t:curTarget();const m=t?dhash(t).slice(1):'';setHash({sync:'1',...(m?{m}:{})},true);if(m)mrestore(m)}
 else setHash({sync:'0'})}
$('#csync').addEventListener('change',e=>setSync(e.target.checked));
function mrestore(m){const h='#'+(m||'/uml/default');if(frReady){const w=fr.contentWindow;if(w.location.hash!==h)w.location.replace(w.location.pathname+w.location.search+h)}else frPend=h}
function showFile(path,line){pendFile='';cur=null;curFile=path;nodes=[];drawTree();$('#s-symbols').classList.add('idle');$('#sq').value='';setTimeout(buildTree);
 $('#scard').innerHTML=`<a class="fh mono" data-fp="${esc(path)}">${esc(path)}</a><div class="t">${esc(base(path))} <span class="kind k-file">file</span></div>`;show(path,line||1);vtitle(path)}
/* a code target for a Model explorer selection: {q, path, line} -> the symbol / file in the Symbol explorer, quietly */
/* a file picked in this pane (include link, dependency row): selected like a Files row, so the Model explorer shows its file diagram */
function openPath(path,line){target('sym');setHash({s:'',p:'',sf:path});showFile(path,line||1);follow({p:path})}
function syncCode(t){if(t.q)return openSym(t.q,t.path||'',true,true);if(t.path){setHash({s:'',p:'',sf:t.path});showFile(t.path,t.line)}}
window.nncqHost={repo:()=>sel,syncOn:()=>syncOn,setSync,noteModel(s){LAST={src:'model',h:s.h,code:s.code||null}},openSym(q,p){target('sym');noFollow=true;Promise.resolve(openSym(q,p||'')).finally(()=>{noFollow=false})},
 collapse(p){setCol(p,true)},modelHash(h){setHash({m:h&&h!=='#'?h.replace(/^#/,''):''})},
 /* the Model explorer navigates (list, chips, links): one history entry here, the frame itself is only replaced */
 modelNav(h){setHash({m:h.replace(/^#/,'')},true);mrestore(h.replace(/^#/,''))},
 /* a node picked in a diagram: one entry holding both the model selection and the symbol / file it maps to */
 modelPick(t){setHash({m:t.h.replace(/^#/,''),...(t.q?{s:t.q,p:t.path||'',sf:''}:t.path?{s:'',p:'',sf:t.path}:{})},true);
  if(t.h)mrestore(t.h.replace(/^#/,''));if(t.q||t.path)syncCode(t)},
 syncCode(t){syncCode(t)}};
function srecent(){const r=JSON.parse(localStorage.getItem('nncq.srecent')||'[]');
 $('#srecent').innerHTML=r.map(x=>`<a data-s="${esc(x.s)}" data-p="${esc(x.p||'')}" class="${cur&&cur.sym===x.s?'cur':''}" title="${esc(x.s)}${x.p?' · '+esc(x.p):''}">${esc(String(x.s).split(/::|\./).slice(-2).join('::'))}</a>`).join('')}
function srecentAdd(s,p){const r=[{s,p},...JSON.parse(localStorage.getItem('nncq.srecent')||'[]').filter(x=>x.s!==s)].slice(0,10);
 localStorage.setItem('nncq.srecent',JSON.stringify(r));srecent()}
$('#srecent').addEventListener('click',e=>{const a=e.target.closest('[data-s]');if(a)openSym(a.dataset.s,a.dataset.p)});
function debugPanel(){const d=document.createElement('div');d.id='dbg';document.body.appendChild(d);
 setInterval(()=>{let f={};try{const w=fr.contentWindow,q=s=>w.document.querySelectorAll(s);
   f={hash:w.location.hash,title:(w.document.querySelector('#vt')||{}).textContent,svg:q('#out svg').length,nodes:q('#out [data-n]').length,
    list:q('#list .vi').length,err:[...q('#out .err')].map(x=>x.textContent).join(' | '),errs:w.__errs||[],embed:w.document.body.classList.contains('embed')}}catch(e){f={x:String(e)}}
  d.textContent='DBG '+JSON.stringify({errs:window.__errs,c:PS.c,w:PS.w,view,sym:cur&&cur.sym,hash:location.hash,frame:f})},300)}

/* every filter / search input: an inline × while it has text; click or Esc clears, re-applies, refocuses */
const CLR=[];
function clearable(inp,apply){const w=document.createElement('span');w.className='cw';inp.replaceWith(w);w.appendChild(inp);
 const x=document.createElement('a');x.className='cx';x.textContent='×';x.title='clear (Esc)';w.appendChild(x);
 const upd=()=>{x.style.display=inp.value?'block':'none'};CLR.push(upd);inp.addEventListener('input',upd);
 const clr=()=>{inp.value='';upd();if(apply)apply();inp.focus()};x.addEventListener('click',e=>{e.preventDefault();clr()});
 inp.addEventListener('keydown',e=>{if(e.key==='Escape'&&inp.value){e.preventDefault();e.stopPropagation();clr()}});upd();return clr}
setInterval(()=>CLR.forEach(f=>f()),400);            /* values set by code (history, links) */
/* the path filter narrows the ask: its answer sections (Read as, Files) and the Active search viewer. While the field
   has text, each of those panels gets a white outline and an "unfilter" button (same as × in the field); all of it goes
   when the field empties by any means. A new panel opts in with pfAffect(panel, header). */
const qpClear=clearable($('#qpath'),()=>{if($('#q').value.trim())doSearch()});clearable($('#sq'));
function pfAffect(panel,header){panel.classList.add('pf-aff');if(header&&!header.querySelector(':scope>.unf'))header.insertAdjacentHTML('beforeend','<button class="unf" title="clear the path filter (same as × in the filter field)">unfilter</button>')}
const pfUi=()=>{const v=$('#qpath').value.trim();document.body.classList.toggle('pf-on',!!v);
 document.querySelectorAll('#answer .blk').forEach(b=>b.classList.add('pf-aff'));document.querySelectorAll('.unf').forEach(b=>b.title=`clear the path filter "${v}" (same as × in the filter field)`)};
pfAffect($('#vhits'));CLR.push(pfUi);$('#qpath').addEventListener('input',pfUi);
document.addEventListener('click',e=>{const b=e.target.closest('.unf');if(!b)return;e.preventDefault();e.stopPropagation();qpClear()},true);

/* ---------- start ---------- */
document.addEventListener('visibilitychange',()=>{if(!document.hidden)poll()});
/* quick reference: a blocking overlay; h, / or ? opens it (no Shift needed), a click anywhere (but on a link) or Esc closes it */
const help=v=>{$('#help').hidden=!v};
$('#hbtn').onclick=()=>help(true);
/* README links: README.md rendered by the server on demand (cached until it changes), a standalone page in a new tab */
async function readme(){const w=open('','_blank');if(w)w.document.write('<title>nncq README</title><body style="font:14px system-ui;background:#0d1117;color:#8b949e;padding:24px">Rendering the README…</body>');
 let j;try{j=await (await fetch('api/readme',{method:'POST',headers:H})).json()}catch(e){j={error:String(e)}}
 if(!j.html){if(w)w.document.body.textContent=j.error||'no README';return}
 const u=URL.createObjectURL(new Blob([j.html],{type:'text/html'}));if(w)w.location=u;else open(u,'_blank')}
document.addEventListener('click',e=>{const a=e.target.closest&&e.target.closest('a.rdme');if(a){e.preventDefault();e.stopPropagation();readme()}},true);
$('#help').addEventListener('click',e=>{if(e.target.closest('#htour')){help(false);tourStart();return}if(!e.target.closest('a,button,input,select,label'))help(false)});
/* ROI: the tour's chapters on one colourful page; same overlay rules as the quick reference */
const roi=v=>{$('#roi').hidden=!v;if(v)help(false)};
document.addEventListener('click',e=>{if(e.target.closest&&e.target.closest('a.roil')){e.preventDefault();roi(true)}});
$('#roi').addEventListener('click',e=>{if(e.target.closest('#rtour')){roi(false);tourStart();return}if(!e.target.closest('a,button'))roi(false)});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!$('#roi').hidden){e.preventDefault();e.stopPropagation();roi(false)}},true);
const typing=()=>{const a=document.activeElement;return /INPUT|SELECT|TEXTAREA/.test(a.tagName)||a.isContentEditable};
document.addEventListener('keydown',e=>{if(TOUR.on||document.querySelector('.dlg:not([hidden])')||!$('#roi').hidden)return;const open=!$('#help').hidden,hk=(e.key==='h'||e.key==='/'||e.key==='?')&&!e.ctrlKey&&!e.metaKey&&!e.altKey;
 if(open&&(e.key==='Escape'||hk)){e.preventDefault();e.stopPropagation();help(false)}
 else if(!open&&hk&&!typing()){e.preventDefault();help(true)}},true);

/* ---------- Add a codebase (not in a public demo or the demo home): the server checks the folder as you type, then
   registers it and builds its index in the background (index_repo); the panes switch to it right away ---------- */
const ADD={t:0,seq:0,p:null,named:false};
const post=async(u,b)=>{try{return await (await fetch(u,{method:'POST',headers:{...H,'Content-Type':'application/json'},body:JSON.stringify(b)})).json()}catch(e){return {error:String(e)}}};
function addOpen(){if(!CFG.add)return;help(false);$('#addov').hidden=false;$('#amsg').textContent='';setTimeout(()=>$('#apath').focus());addProbe()}
function addClose(){$('#addov').hidden=true}
function addProbe(){clearTimeout(ADD.t);ADD.t=setTimeout(async()=>{const my=++ADD.seq,path=$('#apath').value.trim();ADD.p=null;$('#ago').disabled=true;
  if(!path){$('#aprobe').textContent='';return}$('#aprobe').innerHTML='<span class="spin"></span> looking…';
  const j=await post('api/probe',{path,dirs:$('#adirs').value});if(my!==ADD.seq)return;
  if(j.error){$('#aprobe').innerHTML=`<span class="err">${esc(j.error)}</span>`;return}
  if(j.exists){$('#aprobe').innerHTML=`${esc(j.note)} · <a data-pick="${esc(j.name)}">show it</a>`;return}
  ADD.p=j;if(!ADD.named)$('#aname').value=j.name;const ds=$('#adirs').value.split(',').map(s=>s.trim()).filter(Boolean),lg=Object.entries(j.langs||{});
  $('#aprobe').innerHTML=`<b style="color:var(--fg)">${n(j.files)}</b> code files${lg.length?': '+lg.map(([l,c])=>esc(l)+' '+n(c)).join(', '):''}${j.profile?` · profile <b>${esc(j.profile)}</b>`:''}`
   +(j.folders&&j.folders.length?`<div style="margin-top:3px">folders: ${j.folders.slice(0,16).map(f=>`<a data-dir="${esc(f)}" class="${ds.includes(f)?'on':''}">${esc(f)}</a>`).join('')}</div>`:'');
  $('#ago').disabled=!j.files},300)}
async function addGo(){if(!ADD.p||$('#ago').disabled)return;$('#ago').disabled=true;$('#amsg').textContent='';
 const j=await post('api/add',{path:ADD.p.root,name:$('#aname').value.trim(),dirs:$('#adirs').value});
 if(j.error){$('#amsg').textContent=j.error;$('#ago').disabled=false;return}
 addClose();['#apath','#aname','#adirs'].forEach(s=>$(s).value='');$('#aprobe').textContent='';ADD.named=false;await poll();setRepo(j.repo)}
$('#apath').addEventListener('input',addProbe);$('#adirs').addEventListener('input',addProbe);$('#aname').addEventListener('input',()=>{ADD.named=!!$('#aname').value.trim()});
$('#acancel').onclick=addClose;
$('#abrowse').onclick=async()=>{const b=$('#abrowse');b.disabled=true;b.textContent='Pick in the dialog…';
 const j=await post('api/browse',{path:$('#apath').value.trim()});b.disabled=false;b.textContent='Browse…';
 if(j.error){$('#aprobe').innerHTML=`<span class="err">${esc(j.error)}</span>`;return}
 if(j.path){$('#apath').value=j.path;addProbe()}$('#apath').focus()};
$('#addov').addEventListener('mousedown',e=>{if(e.target.id==='addov')addClose()});
$('#addov').addEventListener('keydown',e=>{if(e.key==='Escape'){e.preventDefault();e.stopPropagation();addClose()}});
$('#aprobe').addEventListener('click',e=>{const a=e.target.closest('a');if(!a)return;
 if(a.dataset.pick){addClose();setRepo(a.dataset.pick);return}
 const ds=$('#adirs').value.split(',').map(s=>s.trim()).filter(Boolean),f=a.dataset.dir,i=ds.indexOf(f);i<0?ds.push(f):ds.splice(i,1);$('#adirs').value=ds.join(',');addProbe()});

/* ---------- Export / Import an index (same limits as Add): an encrypted file without source text, for a teammate who
   has the same code. The import is checked as you type (how many anchor files match); it then runs in the background ---------- */
const IMP={t:0,seq:0,c:null},dlgClose=()=>document.querySelectorAll('.dlg').forEach(o=>o.hidden=true);
document.querySelectorAll('#xov,#iov,#sov').forEach(o=>{o.addEventListener('mousedown',e=>{if(e.target===o)o.hidden=true});
 o.addEventListener('keydown',e=>{if(e.key==='Escape'){e.preventDefault();e.stopPropagation();o.id==='sov'?sClose():o.hidden=true}})});
function xOpen(){const r=((last&&last.repos)||[]).find(x=>x.name===sel);if(!CFG.add||!r||r.sample)return;help(false);
 const st=r.status||{},tr=st.chunks_by_tier||{},u=st.uml||{},has={cards:+(tr['1']||0)+ +(tr['2']||0)>0,full:+(tr['2']||0)>0,xref:(st.data_files||0)>0,uml:!!u.built_at,views:(u.views||0)>0};
 document.querySelectorAll('#xform [data-x]').forEach(c=>{c.disabled=!has[c.dataset.x];if(c.disabled)c.checked=false;c.closest('label').classList.toggle('off',c.disabled);
  c.closest('label').title=c.disabled?'nothing of this in the index yet':''});
 const ack=!!localStorage.getItem('nncq.exportAck');$('#xack').checked=ack;
 $('#xname').textContent=sel;$('#xmsg').textContent='';$('#xres').textContent='';$('#xgo').disabled=!ack;$('#xov').hidden=false;setTimeout(()=>$(ack?'#xgo':'#xack').focus());if(!ack)sOpen()}
/* the security explainer: from any EXPERIMENTAL tag, and by itself on Export until "I understand" is ticked */
function sOpen(){$('#sov').hidden=false;setTimeout(()=>$('#sok').focus())}
function sClose(){$('#sov').hidden=true;if(!$('#xov').hidden)$(localStorage.getItem('nncq.exportAck')?'#xgo':'#xack').focus()}
document.addEventListener('click',e=>{if(e.target.closest('[data-xinfo]')){e.preventDefault();sOpen()}});
document.addEventListener('keydown',e=>{if(e.key==='Enter'&&e.target.closest&&e.target.closest('[data-xinfo]')){e.preventDefault();sOpen()}});
$('#sx').onclick=sClose;$('#sok').onclick=sClose;
$('#xack').addEventListener('change',e=>{e.target.checked?localStorage.setItem('nncq.exportAck','1'):localStorage.removeItem('nncq.exportAck');$('#xgo').disabled=!e.target.checked})
async function xGo(){const b=$('#xgo');if(b.disabled)return;b.disabled=true;$('#xmsg').textContent='';$('#xres').innerHTML='<span class="spin"></span> exporting…';
 const j=await post('api/export?repo='+encodeURIComponent(sel),{parts:[...document.querySelectorAll('#xform [data-x]:checked')].map(c=>c.dataset.x).join(','),out:$('#xout').value.trim()});b.disabled=!$('#xack').checked;
 if(j.error){$('#xres').textContent='';$('#xmsg').textContent=j.error;return}
 $('#xres').innerHTML=`Saved <b style="color:var(--fg)">${esc(j.file)}</b> (${n(j.kb)} KB, ${n(j.files)} files). It opens next to ${j.need} of its ${j.anchors} anchor files: send it to a teammate who has the same code.`}
$('#xcancel').onclick=()=>$('#xov').hidden=true;
function iOpen(){if(!CFG.add)return;help(false);$('#iov').hidden=false;$('#imsg').textContent='';setTimeout(()=>$('#ifile').focus());iCheck()}
function iCheck(){clearTimeout(IMP.t);IMP.t=setTimeout(async()=>{const my=++IMP.seq,file=$('#ifile').value.trim();IMP.c=null;$('#igo').disabled=true;$('#iowl').hidden=true;
  if(!file){$('#icheck').textContent='';return}$('#icheck').innerHTML='<span class="spin"></span> checking it against your files…';
  const j=await post('api/icheck',{file,path:$('#ipath').value.trim(),name:$('#iname').value.trim()});if(my!==IMP.seq)return;
  if(j.error&&!j.anchors){$('#icheck').innerHTML=`<span class="err">${esc(j.error)}</span>`;return}
  $('#icheck').innerHTML=`<b style="color:var(--${j.ok?'ok':'bad'})">${esc(j.anchors)}</b> · ${n(j.files)} files, ${esc(j.parts.join(', '))} · into <b style="color:var(--fg)">${esc(j.name)}</b> at ${esc(j.root)}${j.registered?'':' (added as a new codebase)'}`
   +(j.error?`<div class="err">${esc(j.error)}</div>`:'');
  if(!j.ok)return;IMP.c=j;$('#iowl').hidden=!j.has_index;$('#igo').disabled=j.has_index&&!$('#iover').checked},300)}
async function iGo(){const c=IMP.c;if(!c||$('#igo').disabled)return;$('#igo').disabled=true;$('#imsg').textContent='';
 const j=await post('api/import',{file:c.file,path:c.root,name:c.name,overwrite:$('#iover').checked});
 if(j.error||j.started===false){$('#imsg').textContent=j.error||j.reason;$('#igo').disabled=false;return}
 $('#iov').hidden=true;['#ifile','#ipath','#iname'].forEach(s=>$(s).value='');$('#icheck').textContent='';$('#iover').checked=false;IMP.c=null;
 for(let i=0;i<30;i++){await poll();if(((last&&last.repos)||[]).some(r=>r.name===j.repo)){setRepo(j.repo);return}await sleep(700)}}
['#ifile','#ipath','#iname'].forEach(s=>$(s).addEventListener('input',iCheck));$('#iover').addEventListener('change',()=>{if(IMP.c)$('#igo').disabled=!$('#iover').checked});
$('#icancel').onclick=()=>$('#iov').hidden=true;
[['#ibrowse','#ifile','file'],['#ipbrowse','#ipath','folder']].forEach(([bs,is,kind])=>$(bs).onclick=async()=>{const b=$(bs);b.disabled=true;b.textContent='Pick in the dialog…';
 const j=await post('api/browse',{path:$(is).value.trim(),kind});b.disabled=false;b.textContent='Browse…';
 if(j.error){$('#icheck').innerHTML=`<span class="err">${esc(j.error)}</span>`;return}if(j.path){$(is).value=j.path;iCheck()}$(is).focus()});

/* ---------- guided tour: walks the live UI (runs an ask, opens its top symbol, the explorers' modes, a diagram).
   Starts on a browser's first visit (NNCQ_TOUR=first), also on a hard refresh (NNCQ_TOUR=refresh: the demo), from Tour
   in the title bar or the quick reference; ?tour=1 / ?tour=0 force it on / off. A click anywhere (but on a link, button
   or checkbox), → or Enter advances; ← goes back; Esc ends. Spotlight targets prefixed m: are in the Model explorer frame */
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function until(f,ms){const t=Date.now()+(ms||8000);while(Date.now()<t){try{if(f())return true}catch(e){}await sleep(120)}return false}
const fdoc=()=>{try{return fr.contentDocument}catch(e){return null}};
const TOUR={auto:!!CFG.hard||localStorage.getItem('nncq.tourauto')!=='off',     /* a hard-refresh replay plays, as for a first visit */on:false,i:0,seq:0,busy:false,ok:true,sym:null,dep:'',depShown:false,tick:0,c0:null,want:false,t0:0,snap:[]};
const CH=['Index','Ask','Symbol explorer','Model explorer','Layout','Your assistant','Home'];
const CC=['#2dd4bf','#5aa9ff','#4cc38a','#a78bfa','#e5a50a','#f472b6','#4cc38a'];   /* a colour per chapter: the README banner's */
/* the tour always runs on the bundled sample codebase (orbitkit), the same in every install, and puts back the codebase,
   ask, selection, diagram and panes it found when it ends */
const TQ='where are frames with a bad CRC dropped',TKEY=TQ+'\n\n8',TNAME='FramedDecoder::decode',TNKEY=TNAME+'\n\n8';
const sRow=()=>((last&&last.repos)||[]).find(r=>r.name===CFG.sample),sReady=()=>{const r=sRow();return !!r&&r.ready!==false};
const hasOwn=()=>((last&&last.repos)||[]).some(r=>!r.sample);
/* a step's target to the top of the pane that scrolls it, so the ring frames it (true for prep chains) */
async function tTop(el){if(!el)return false;let p=el.parentElement;
 while(p&&!(p.scrollHeight>p.clientHeight&&/auto|scroll/.test(getComputedStyle(p).overflowY)))p=p.parentElement;
 if(p){p.scrollTop+=el.getBoundingClientRect().top-p.getBoundingClientRect().top-6;await sleep(60)}return true}
async function tSample(){if(!CFG.sample||!sReady())return false;if(sel!==CFG.sample)setRepo(CFG.sample);return until(()=>$(`#status .rcard[data-repo="${CFG.sample}"]`),5000)}
/* two pretend codebases of the user's for the multi-codebase step (the tour never shows the real ones): one ready, one
   still indexing; and the picker drawn open on them */
function tMock(){const now=Date.now()/1e3,row=(name,st,em)=>({name,sample:false,ready:true,status:{root:'~/code/'+name,indexed:true,...st},embedding:em||{}});
 return {sel:'my-service',hist:{'rate:my-tools':Array.from({length:40},(_,i)=>[now-870+i*22,128+26*Math.sin(i/2.6)+i%3*5])},rows:[
  row('my-service',{chunks:4210,chunks_by_tier:{'2':4210}}),
  CFG.lite?row('my-tools',{chunks:1530,parse:{done:212,total:340}})
   :row('my-tools',{chunks:1530,chunks_by_tier:{'1':560,'2':390}},{alive:true,state:'tier 1 cards',chunks_per_s:140,eta_this_tier_min:3})]}}
function tMenu(){$('#tmenu').innerHTML=MOCK.rows.map(r=>`<div class="${r.name===MOCK.sel?'on':''}">${esc(r.name)}</div>`).join('')
 +(CFG.add&&!(last&&last.public)?'<div>➕ Add a codebase…</div>'+(TOUR.share?'<div class="tx"><div>⬆ Export this index… <span class="xtag">EXPERIMENTAL</span></div><div>⬇ Import an index… <span class="xtag">EXPERIMENTAL</span></div></div>':''):'<div class="off">➕ Add a codebase… (not in demo mode)</div>')}
function tUnmock(){if(MOCK){MOCK=null;if(last)render(last)}}
function tRect(spec){const fo=fr.getBoundingClientRect();let r=null;
 for(const s of spec||[]){if(!s)continue;const m=typeof s==='string'?s.startsWith('m:'):s.ownerDocument!==document,d=m?fdoc():document;if(!d)continue;
  const el=typeof s==='string'?d.querySelector(m?s.slice(2):s):s;if(!el)continue;const b=el.getBoundingClientRect();if(!b.width||!b.height)continue;
  let x=b.left+(m?fo.left:0),y=b.top+(m?fo.top:0),x2=x+b.width,y2=y+b.height;
  if(m){x=Math.max(x,fo.left);y=Math.max(y,fo.top);x2=Math.min(x2,fo.right);y2=Math.min(y2,fo.bottom)}
  x=Math.max(x,0);y=Math.max(y,0);x2=Math.min(x2,innerWidth);y2=Math.min(y2,innerHeight);if(x2-x<4||y2-y<4)continue;
  r=r?{x:Math.min(r.x,x),y:Math.min(r.y,y),x2:Math.max(r.x2,x2),y2:Math.max(r.y2,y2)}:{x,y,x2,y2}}
 if(!r)return null;const P=6,x=Math.max(2,r.x-P),y=Math.max(2,r.y-P);return {x,y,w:Math.min(innerWidth-2,r.x2+P)-x,h:Math.min(innerHeight-2,r.y2+P)-y}}
/* the shade with a rounded hole per spotlight (same path shape for one hole, so the browser animates between spotlights) */
function tHole(r,more){const W=innerWidth,H=innerHeight,f=v=>v.toFixed(1),hole=({x,y,w,h})=>{const k=Math.min(10,w/2,h/2);
  return `M${f(x+k)} ${f(y)}H${f(x+w-k)}A${f(k)} ${f(k)} 0 0 1 ${f(x+w)} ${f(y+k)}V${f(y+h-k)}A${f(k)} ${f(k)} 0 0 1 ${f(x+w-k)} ${f(y+h)}H${f(x+k)}A${f(k)} ${f(k)} 0 0 1 ${f(x)} ${f(y+h-k)}V${f(y+k)}A${f(k)} ${f(k)} 0 0 1 ${f(x+k)} ${f(y)}Z`};
 return `path(evenodd,"M0 0H${W}V${H}H0Z ${[r||{x:W/2,y:H/2,w:0,h:0},...(more||[])].map(hole).join(' ')}")`}
function tLayout(){if(!TOUR.on)return;if(TOUR.i===0&&TOUR.drawn!==!sReady())return tDraw();const s=STEPS[TOUR.i],t=$('#tour'),c=$('#tcard'),mn=$('#tmenu');
 mn.hidden=!(s.mock&&MOCK);if(!mn.hidden){const b=$('#rsel').getBoundingClientRect();Object.assign(mn.style,{left:b.left+'px',top:b.bottom+2+'px',minWidth:b.width+'px'})}
 const r=s.full||!TOUR.ok&&s.soft?null:tRect(s.at&&s.at()),sp=r&&s.spots?(typeof s.spots==='function'?s.spots():s.spots).map(x=>tRect(Array.isArray(x)?x:[x])).filter(Boolean):[];
 t.classList.toggle('full',!r);t.classList.toggle('tease',TOUR.i===0);const cp=tHole(r,sp);if($('#tsh').style.clipPath!==cp)$('#tsh').style.clipPath=cp;
 const rh=sp.map(b=>`<div class="tring2" style="left:${b.x|0}px;top:${b.y|0}px;width:${b.w|0}px;height:${b.h|0}px"></div>`).join('');if(TOUR.rh!==rh){TOUR.rh=rh;$('#trings').innerHTML=rh;const g=$('#tring');g.style.animation='none';void g.offsetWidth;g.style.animation=''}t.classList.toggle('pair',sp.length>0&&!s.still);
 if(r)Object.assign($('#tring').style,{left:r.x+'px',top:r.y+'px',width:r.w+'px',height:r.h+'px'});
 const cw=c.offsetWidth,ch=c.offsetHeight,W=innerWidth,H=innerHeight,G=16,cl=(v,a,b)=>Math.max(a,Math.min(b,v));let x,y;
 if(!r){x=(W-cw)/2;y=Math.max(G,(H-ch)/2-20)}else if(s.card==='mid'){const sb=Math.max(G,...sp.filter(b=>b.x+b.w<=r.x).map(b=>b.y+b.h));x=r.x-cw-G;y=cl(sb+G,G,H-ch-G);if(x<G){x=W-cw-G;y=H-ch-G}}
 else if(r.x+r.w+G+cw<=W-G){x=r.x+r.w+G;y=cl(r.y,G,H-ch-G)}else if(r.x-cw-G>=G){x=r.x-cw-G;y=cl(r.y,G,H-ch-G)}
 else if(r.y+r.h+G+ch<=H-G){y=r.y+r.h+G;x=cl(r.x,G,W-cw-G)}else if(r.y-ch-G>=G){y=r.y-ch-G;x=cl(r.x,G,W-cw-G)}
 else{const k=[['r',W-r.x-r.w],['l',r.x],['b',H-r.y-r.h],['t',r.y]].sort((p,q)=>q[1]-p[1])[0][0];   /* no room anywhere: overlap on the roomiest side, centred */
  x=k==='r'?W-cw-G:k==='l'?G:cl(r.x+(r.w-cw)/2,G,W-cw-G);y=k==='b'?H-ch-G:k==='t'?G:cl(r.y+(r.h-ch)/2,G,H-ch-G)}
 c.style.left=Math.round(x)+'px';c.style.top=Math.round(y)+'px'}
/* the tour's ask; once more after a pause if it failed (a cold or busy server), else every step after it has nothing to show */
async function tAsk(q,key){q=q||TQ;key=key||TKEY;for(let n=0;n<2;n++){if(ans&&ans._key===key&&ans.files)return true;
  $('#q').value=q;$('#qpath').value='';$('#qk').value='8';TOUR.sym=null;await doSearch();if(ans&&ans._key===key&&ans.files)return true;await sleep(1500)}
 return false}
/* what a step looks like once shown (panes, ask, selection, view, diagram), so Back puts it back as it was */
function tSnap(){let m='';try{m=fr.contentWindow.location.hash.slice(1)}catch(e){}return {c:{...PS.c},h:location.hash,m,v:view,sym:TOUR.sym&&{...TOUR.sym}}}
async function tRestore(s){if(!s)return;PANES.forEach(p=>setCol(p,!!s.c[p]));
 if((location.hash||'#')!==(s.h||'#')){history.replaceState(null,'',s.h||'#');await applyHash()}
 mrestore(s.m);if(s.v!==view)setView(s.v);TOUR.sym=s.sym&&{...s.sym}}
/* the tour's symbol: the answer's top member function (it has an owner type for Depends), else its top function, else
   its top symbol, else the open one */
async function tSym(){if(!TOUR.sym&&!(ans&&ans._syms))await tAsk();if(!TOUR.sym){const ss=(ans&&ans._syms)||[],fn=x=>/^(function|method)$/.test(x.kind),h=ss.find(x=>fn(x)&&/::|\./.test(x.sym))||ss.find(fn)||ss[0];
  TOUR.sym=h?{s:h.sym,p:fullPath(h.at)}:cur?{s:cur.sym,p:cur.path}:null}
 if(!TOUR.sym)return false;if(!cur||cur.sym!==TOUR.sym.s){await openSym(TOUR.sym.s,TOUR.sym.p);if(cur)TOUR.sym={s:cur.sym,p:cur.path}}
 if(view!=='sym')setView('sym');return until(()=>cur&&$('#scard .t'),6000)}
/* Depends needs a type: a free function has none, so hop to the answer's top type */
async function tType(){if(!await tSym())return false;let ok=false;try{ok=!(await T('depends',{name:cur.sym,mode:'type',direction:'out',depth:1,limit:1})).error}catch(e){}if(ok)return true;
 const t=((ans&&ans._syms)||[]).find(x=>/^(class|struct|interface|enum|protocol|trait)$/.test(x.kind));if(!t)return false;
 TOUR.sym={s:t.sym,p:fullPath(t.at)};return tSym()}
async function tMode(m,dv){if(dv)DEPS.view=dv;const a=$(`#tmode a[data-m="${m}"]`);if(a&&(tmode!==m||dv))a.click();await sleep(150);
 return until(()=>!$('#tree .spin')&&(m!=='depends'||DEPS.view!=='thumb'||$('#dthumb svg,#dthumb .err')),9000)}
async function tModel(open){setCol('model',false);await until(()=>frReady&&fdoc()&&fdoc().querySelector('#repo').value===sel&&fdoc().querySelector('#list .vi,#list .tn'),8000);
 if(open&&TOUR.dep&&!TOUR.depShown){TOUR.depShown=true;mnav('#/uml/view/'+encodeURIComponent('view:'+TOUR.dep)+'?view='+encodeURIComponent(TOUR.dep),true)}
 return until(()=>fdoc().querySelector('#out svg,#out .err'),10000)}
/* the sample's agent-made composite diagram in the Model explorer */
async function tComp(){const my=TOUR.seq;await tModel();let k='';try{const d=await T('uml_views',{});
  const vs=Object.values(d.groups||{}).flat().filter(v=>/^composition:/.test(v.key||''));k=((vs.find(v=>v.origin==='agent')||vs[0])||{}).key||''}catch(e){}
 if(!k||!TOUR.on||my!==TOUR.seq)return false;const w=fdoc().defaultView;if(!decodeURIComponent(w.location.hash).includes('/uml/view/'+k))mnav('#/uml/view/'+encodeURIComponent(k),true);
 return until(()=>decodeURIComponent(fdoc().defaultView.location.hash).includes(k)&&fdoc().querySelector('#out svg'),10000)}
/* the agent-made items in the Model explorer's list, each tag pulsing */
const tAgents=()=>{const d=fdoc();return d?[...d.querySelectorAll('#list .vi .o-agent')].filter(e=>{const r=e.getBoundingClientRect(),h=r.width&&d.elementFromPoint(r.x+r.width/2,r.y+r.height/2);return h&&(h===e||e.contains(h))}).map(e=>[e.closest('.vi')]):[]};
async function tMcp(){const ok=await tComp();const a=ok&&fdoc().querySelector('#list .vi .o-agent');if(a)a.closest('.vi').scrollIntoView({block:'nearest'});
 if(ok){await sleep(80);fdoc().defaultView.fit()}return ok}
/* a whitepaper an assistant wrote on the sample with nncq's tools, in the Model explorer's Markdown preview, scrolled
   through. The paper is the sample's own file, read like any other; no paper, no step */
const TPAPER='docs/whitepapers/downlink.md';
function tPaperOff(){cancelAnimationFrame(TOUR.raf);const d=fdoc(),m=d&&d.querySelector('#mod');if(m&&m.dataset.tour){m.classList.remove('on');delete m.dataset.tour}}
async function tPaper(){const my=TOUR.seq;if(!await tSample())return false;setCol('sym',true);if(!await tModel())return false;
 if(!TOUR.paper){try{const j=await T('read_code',{path:TPAPER});if(j.code)TOUR.paper=j.code.split('\n').map(l=>l.replace(/^\d+: /,'')).join('\n')}catch(e){}}
 if(!TOUR.paper||!TOUR.on||my!==TOUR.seq)return false;const w=fdoc().defaultView,d=w.document;
 w.modal('downlink.md · written by an assistant with nncq','','','In the codebase as docs/whitepapers/downlink.md: every claim cites a file and line.',w.mdHtml(TOUR.paper));
 d.querySelector('#mod').dataset.tour='1';const v=d.querySelector('#mview');if(w.mermaid)await w.mdMermaid(v);
 tScroll(v,my,13500);return true}
/* the open tour modal scrolled top to bottom, eased, until the step changes */
function tScroll(v,my,T1){const t0=performance.now()+900,go=t=>{if(!TOUR.on||my!==TOUR.seq)return;const k=Math.min(1,Math.max(0,(t-t0)/T1));
  v.scrollTop=(v.scrollHeight-v.clientHeight)*(k<.5?2*k*k:1-Math.pow(-2*k+2,2)/2);if(k<1)TOUR.raf=requestAnimationFrame(go)};
 TOUR.raf=requestAnimationFrame(go)}
/* the open diagram (the agent's composite) as Markdown: the Model explorer's own Preview .md, scrolled through */
async function tMd(){const my=TOUR.seq;if(!await tComp()||!TOUR.on||my!==TOUR.seq)return false;const d=fdoc(),b=d.querySelector('#bpv');if(!b)return false;
 b.click();if(!await until(()=>{const v=d.querySelector('#mod.on #mview');return v&&!v.hidden&&v.children.length},8000))return false;
 d.querySelector('#mod').dataset.tour='1';const v=d.querySelector('#mview');await until(()=>v.querySelector('.mmd svg')||!v.querySelector('.mmd'),8000);
 if(!TOUR.on||my!==TOUR.seq)return false;tScroll(v,my,9000);return true}
/* behind the welcome card, blurred: the whole thing at work (an answer, its code, a diagram), set up while it's read */
async function tTease(){const my=TOUR.seq,live=()=>TOUR.on&&TOUR.i===0&&my===TOUR.seq;await sleep(0);   /* Back: once the step is 0 */
 if(!await until(sReady,120000)||!live()||!await tSample()||!live())return;TOUR.teased=true;PANES.forEach(p=>setCol(p,false));
 if(!await tAsk()||!live())return;await tSym();if(live())await tComp()}
const tSpot=['#tmode','#s-symbols'];
/* a stored diagram in the Model explorer, then a real click on one of its parts: with Sync views on, the Symbol explorer follows */
async function tLive(key,find,want,mode,dv){setCol('sym',false);if(!syncOn){syncOn=true;syncUi()}if(!await tModel())return false;const d=fdoc(),w=d.defaultView,old=d.querySelector('#out svg');
 const ready=()=>{const v=d.querySelector('#out svg');return v&&v.querySelector('.lnk,[data-n]')&&v};
 if(!decodeURIComponent(w.location.hash).includes('view='+key)){mnav('#/uml/view/'+encodeURIComponent('view:'+key)+'?view='+encodeURIComponent(key),true);
  if(!await until(()=>ready()&&ready()!==old,25000))return false}else if(!await until(ready,25000))return false;   /* a cold server (the hosted demo) draws slower */
 const el=find(d);if(!el)return false;d.querySelectorAll('#out .tpick').forEach(x=>x.classList.remove('tpick'));el.classList.add('tpick');
 const cv=d.querySelector('#canvas');if(w.zoomAt&&cv){w.zoomAt(1);await sleep(60);const r=el.getBoundingClientRect(),c=cv.getBoundingClientRect();   /* at 100%, the part in the middle */
  cv.scrollLeft+=r.x+r.width/2-(c.x+c.width/2);cv.scrollTop+=r.y+r.height/2-(c.y+c.height/2)}
 el.dispatchEvent(new MouseEvent('click',{bubbles:true}));return await until(()=>want()&&$('#scard .t'),15000)&&tMode(mode,dv)}
const tIs=re=>()=>cur&&re.test(cur.sym),tLiveAt=()=>['m:#canvas'],tLiveSp=['m:#out .tpick',['#scard',...tSpot]];
const STEPS=[
 {full:1,prep:()=>{TOUR.teaseP=tTease();return true},b:()=>`<h3 class="thero"><i class="tdot"></i>nncq <small>no-net-code-query</small></h3>
  <div class="tsub">semantic search and model maker for your codebase</div><div class="tk">a locally indexed, locally served (air-gapped) RAG + AST MCP server, with a UX</div>
  <ul class="tval"><li><span class="pill" style="--c:#5aa9ff">Ask in plain language</span><span>Land on the code that answers it, found by meaning, keyword and the symbol graph.</span></li>
  <li><span class="pill" style="--c:#4cc38a">Symbol hopping</span><span>Every identifier is a link; callers, callees and dependencies unfold as trees.</span></li>
  <li><span class="pill" style="--c:#a78bfa">Code cartography</span><span>Live UML generated from the code: class, object, sequence, component, package, deployment, dependency. Click a part, land on its code.</span></li>
  <li><span class="pill" style="--c:#f472b6">Your assistant, over MCP</span><span>The same index for your AI assistant: traceable explainers, whitepapers, root-cause analyses and composite diagrams, every claim cited to a line.</span></li>
  <li><span class="pill" style="--c:#e5a50a">Nothing leaves the machine</span><span>Local code, local index, local server, and no LLM inside nncq. You and your assistant are the intelligence.</span></li></ul>
  <p class="dim">The tour runs on <b>orbitkit</b>, a small sample codebase bundled with nncq, and puts everything back when it ends.${sReady()?'':' <span class="spin"></span> Preparing the sample…'}</p>`},
 {ch:0,at:()=>[$(`#status .rcard[data-repo="${CFG.sample}"]`)],prep:async()=>{setCol('dash',false);setCol('sym',true);setCol('model',true);if(view!=='hits')setView('hits');return tSample()},
  b:()=>`<h3>The index</h3><p>This is <b>orbitkit</b>'s: a fictional ground-station toolkit in C++ and Python. Three passes, each making search smarter:</p><ul>
  <li><b>Parse · keyword + graph</b>: the meat and potatoes, on the CPU. Every file, symbol, call, include and type relation. Keyword search and the symbol graph work as soon as this bar fills.</li>
  <li><b>Card vectors · meaning</b>: on the GPU. A compact vector per piece of code, so Ask matches what code <em>does</em>, not just what it's called.</li>
  <li><b>Full vectors · fine ranking</b>: on the GPU. Whole-chunk vectors that sharpen the order of the hits.</li></ul>
  <p>The sample is parsed only (no vectors), so it's ready in seconds.${LITE?' This install runs in <b>lite mode</b>: CPU only, so your codebases get keyword and graph search too. Full mode switches the vector passes on.'
   :' Your own codebases get all three: search works throughout and gets sharper as the vectors fill in, and changed files are re-indexed as you work.'}</p>`},
 {ch:0,at:()=>['#status .gc'],prep:async()=>{setCol('dash',false);setCol('sym',true);setCol('model',true);return await tSample()&&until(()=>$('#status .gc'),3000)},
  b:()=>`<h3>A polite guest on your GPU</h3><p>The GPU card shows the <b>whole machine's</b> load and video memory, not just nncq's.${LITE?' This install runs in <b>lite mode</b>, so nncq leaves the GPU alone entirely.':''}</p>
  <p>${LITE?'In full mode, its':'Its'} dots are nncq's models: the embedder and reranker load on the first search and unload after a while idle, so they hold no video memory while you work. Vector indexing yields the GPU the moment you search, takes short breaks, and can wait for an idle machine or leave memory free for your other apps (<b>polite mode</b> in the README).${last&&last.public?'':' <b>❚❚ pause</b> on your own codebase\'s card stops its indexing until you resume.'}</p>`},
 {ch:0,mock:1,at:()=>['#rsel','#tmenu','#qscope',...document.querySelectorAll('#status .rcard')],
  prep:async()=>{setCol('dash',false);setCol('sym',true);setCol('model',true);if(!await tSample())return false;
   MOCK=tMock();TOUR.share=false;tMenu();render(last);return until(()=>$('#status .rcard[data-repo="my-service"]'),3000)},
  b:()=>`<h3>Your codebases</h3><p>Index as many as you like: each gets its own index and its own card here. The <b>picker</b> by the title chooses the one every pane shows; Ask, the Symbol explorer and the Model explorer all follow it. A click on a card picks it too.</p>
  <p>So you always know where you're asking: the picked card is tagged <b>ACTIVE SCOPE</b>, and the Ask box says <b>in</b> which codebase (click that to switch).</p>
  <p>With one of yours picked, this pane lists all of yours, so you can watch them index side by side. The sample leaves the picker once you add your own; the tour still runs on it.${CFG.add&&!(last&&last.public)?' <b>➕ Add a codebase…</b> at the bottom of the picker indexes another.':' <b>➕ Add a codebase…</b> at the bottom of the picker indexes another; it\'s off here, in <b>demo mode</b>.'}</p>
  <p class="dim">my-service and my-tools are pretend: the tour never shows your own codebases.</p>`},
 {ch:0,mock:1,at:()=>['#rsel','#tmenu'],spots:['#tmenu .tx'],
  prep:async()=>{if(!CFG.add||last&&last.public)return false;setCol('dash',false);
   if(!MOCK){if(!await tSample())return false;MOCK=tMock()}TOUR.share=true;tMenu();render(last);return true},
  b:`<h3>Share an index</h3><p>A teammate already has the code? <b>⬆ Export this index…</b> in the picker writes the index to one encrypted file; <b>⬇ Import an index…</b> on their side skips the indexing.</p>
  <p>No source code goes in the file. It opens only next to most of the same files (a precheck tells them how many match), and whatever differs there is re-parsed after the import.</p>
  <p class="dim">Both are <b style="color:var(--warn)">experimental</b> for now: the format may change, and an export still reveals names and structure to anyone with most of the code. Its tag explains what.</p>`},
 {ch:1,at:()=>['#s-search .sbar',$('#answer details.blk')],prep:async()=>{if(sel!==CFG.sample&&!await tSample())return false;
   await tAsk();return await until(()=>$('#answer details.blk,#answer .err'),8000)&&tTop($('#answer details.blk,#answer .err'))},
  b:()=>`<h3>Ask: semantic search</h3><p>Ask the way you'd ask a colleague. With vectors, nncq searches by <b>meaning</b>: a question finds the code that answers it even when that code uses different words, the part grep can't find.</p>
  <p>Without them, as here, it reads the question for keywords, maps them to the code's own vocabulary (<b>code says</b>: click one to ask with it) and ranks by keyword and the symbol graph. <b>Read as</b> shows exactly how it understood you${LITE?'':'; with vectors, <b>Found by</b> also splits the hits into keyword and meaning, <em>meaning only</em> (code that never says what you typed), keyword only'}.</p>`},
 {ch:1,at:()=>[...document.querySelectorAll('#answer details.blk')].slice(1),prep:async()=>{await tAsk();const b=document.querySelectorAll('#answer details.blk');return b.length>1&&tTop(b[1])},
  b:`<h3>What came back</h3><p>Hits grouped by <b>Files</b> and <b>Symbols</b>, each ranked; the bar and its percentage are strength against the top hit, from the search's own scores. Every hit is a real file and line range, never a paraphrase.</p>
  <p>Pick a file to read its hits, or a symbol to explore it.</p>`},
 {ch:1,at:()=>['#q','.sside'],prep:async()=>{await tAsk();return tTop($('#s-search .sbar'))},
  b:`<h3>Ask vs. filter</h3><p>The big box is the <b>question</b>: what you want to know. The <b>path filter</b> beside it isn't a search: it narrows any ask to paths that contain its text or match a glob, like <code>telemetry</code> or <code>*.py</code>. The number is how many hits come back.</p>
  <p>Click an area in <b>Read as</b> to fill the filter; <b>unfilter</b> or × clears it.</p>`},
 {ch:1,at:()=>[$('#answer .ex')&&$('#answer .ex').closest('details')],spots:['#q'],prep:async()=>{if(sel!==CFG.sample&&!await tSample())return false;
   if(!await tAsk(TNAME,TNKEY))return false;return await until(()=>$('#answer .ex'),6000)&&tTop($('#answer .ex').closest('details'))},
  b:`<h3>Ask for a name</h3><p>When the question is just a name, like <code>FramedDecoder::decode</code>, <code>DecodeResult</code> or <code>Decoder.h</code>, nncq reads it as an explicit lookup: the exact symbol or file comes first, tagged <b>exact</b>, then the ranked hits, all from one quick query. Plain lowercase words like <code>decode</code> stay a search.</p>
  <p>Next, the tour opens the top symbol.</p>`},
 {ch:2,at:()=>['#scard','#cpath',$('#sview').parentElement],prep:async()=>{setCol('sym',false);return await tSym()&&tMode('outline')},
  b:`<h3>Symbol hopping</h3><p>The top symbol from your answer. Its card shows the signature, bases, callers and calls, each one a link.</p>
  <p>In the code below, <b>every identifier is a link</b>: click one to hop to its definition. Back and Forward retrace your path.</p>`},
 {ch:2,at:()=>tSpot,prep:async()=>await tSym()&&tMode('outline'),b:`<h3>File outline</h3><p>The file's structure at a glance: types, members, functions. Pick a row to make it the target.</p>`},
 {ch:2,at:()=>tSpot,prep:async()=>await tSym()&&tMode('callers'),b:`<h3>Callers</h3><p>Who calls this, as a tree you can unfold level by level, up to the entry points. Tests and matches by name only are tagged.</p>`},
 {ch:2,at:()=>tSpot,prep:async()=>await tSym()&&tMode('callees'),b:`<h3>Callees</h3><p>What this calls, resolved to definitions. A name with several possible targets lists its candidates; library calls are marked external.</p>`},
 {ch:2,at:()=>['#scard',...tSpot],prep:async()=>await tType()&&tMode('depends','outline'),
  b:()=>`<h3>Depends: a type</h3><p>What a thing depends on, both ways, as a tree you unfold level by level. For a <b>type</b>, like <code>${esc(String(cur&&cur.sym||'').split(/::|\./).pop())}</code> here: what it inherits, composes and uses, and what uses it. (For a member, its owner type.)</p>`},
 {ch:2,at:()=>['#scard',...tSpot],prep:async()=>{if(!await tType())return false;const p=TOUR.sym.p;setHash({s:'',p:'',sf:p});showFile(p);return tMode('depends','outline')},
  b:()=>`<h3>Depends: a file</h3><p>Pick a file instead, like <code>${esc(base(curFile||''))}</code>, and Depends shows its <b>include tree</b>, grouped by folder, both ways: what it includes and what includes it. A cycle stops at ↺.</p>`},
 {ch:2,at:()=>tSpot,prep:async()=>{const ok=await tType()&&await tMode('depends','thumb');if(DEPS.key)TOUR.dep=DEPS.key;return ok},
  b:`<h3>Depends also has a model view</h3><p>Switch to <b>graph</b> and the same dependencies become a diagram, generated from the index.</p>
  <p>A click opens it full size in the Model explorer, which is next.</p>`},
 {ch:3,at:()=>['m:.vh','m:#canvas'],prep:()=>tModel(true),
  b:`<h3>Code cartography</h3><p>${TOUR.dep?'The dependency graph from the Symbol explorer, full size. ':''}Every diagram here is generated from the index on demand: class, object, sequence, component, package, deployment and dependency.</p>
  <p>And they aren't pictures: they're <b>live</b>, every part bound to the code. The next steps click for you; watch the Symbol explorer follow.</p>`},
 {ch:3,still:1,card:'mid',at:tLiveAt,spots:tLiveSp,prep:()=>tLive('class:orbitkit::telemetry::Pipeline',
   d=>[...d.querySelectorAll('#out g.node[data-n="Pipeline"] .methods-group g.label')].find(l=>/\brun\(/.test(l.textContent)),tIs(/Pipeline::run$/),'callees'),
  b:`<h3>Live: a class diagram's methods</h3><p>A <b>class diagram</b> of <code>Pipeline</code>, the heart of the downlink, and what it's built from. The tour clicked its <code>run()</code> method, and the Symbol explorer opened it, here with its <b>Callees</b>: radio, decoder, sinks, accounting.</p>
  <p>Every member line is a link like that one.</p>`},
 {ch:3,still:1,card:'mid',at:tLiveAt,spots:tLiveSp,prep:()=>tLive('class:orbitkit::telemetry::Pipeline',d=>d.querySelector('#out g.node[data-n="IDecoder"]'),tIs(/IDecoder$/),'depends','thumb'),
  b:`<h3>Live: a class</h3><p>Click a class and the Symbol explorer opens it: here the <code>IDecoder</code> interface, with Depends as a <b>graph</b>: the decoders that implement it and the code that uses it. Hover a class in a diagram for its inheritance.</p>`},
 {ch:3,still:1,card:'mid',at:tLiveAt,spots:tLiveSp,prep:()=>tLive('object:orbitkit::telemetry::Pipeline',d=>d.querySelector('#out g.node[data-n="pipeline__Pipeline"]'),tIs(/Station::pipeline_$/),'depends','outline'),
  b:`<h3>Live: an object diagram's instances</h3><p>An <b>object diagram</b>: where instances of <code>Pipeline</code> live. Click one and you land on the member that holds it, <code>Station::pipeline_</code>; Depends, as an <b>outline</b>, unfolds everything its owner, the ground station, is made of.</p>`},
 {ch:3,still:1,card:'mid',at:tLiveAt,spots:tLiveSp,prep:()=>tLive('sequence:orbitkit::sched::Scheduler::tick|depth=2',
   d=>[...d.querySelectorAll('#out text.messageText')].find(t=>t.textContent.trim()==='lookAngle()'),tIs(/Ephemeris::lookAngle$/),'callers'),
  b:`<h3>Live: a method's sequence diagram</h3><p>A <b>sequence diagram</b> for <code>Scheduler::tick</code>, traced from the code two calls deep: pick a pass, track it, point the antenna. The tour clicked <code>lookAngle()</code>, the orbital math, and the Symbol explorer shows its <b>Callers</b>. Alt-click a message for the call site.</p>`},
 {ch:3,still:1,card:'mid',at:tLiveAt,spots:tLiveSp,prep:()=>tLive('component:orbit_telemetry',
   d=>[...d.querySelectorAll('#out svg .lnk')].find(e=>/Pipeline\.h/.test(e.textContent)),()=>/Pipeline\.h$/.test(curFile||''),'depends','thumb'),
  b:`<h3>Live: a component's anatomy</h3><p>A <b>component diagram</b>: each library and app with its anatomy as pins. <b>Provided</b> pins are the headers it exposes, <b>required</b> pins the components it needs. The tour clicked <code>orbit_telemetry</code>'s <code>Pipeline.h</code>: its include graph, both ways, in the Symbol explorer.</p>
  <p>Click a required pin for the component behind it.</p>`},
 {ch:3,at:()=>['m:.lrow','m:#list'],prep:async()=>{await tModel();const d=fdoc();d.defaultView.setMode('all',null);await until(()=>d.querySelector('#list .tr'),8000);
   const f=d.querySelector('#list [data-path="libs"]');if(f&&f.querySelector(':scope>.kids').hidden)f.querySelector(':scope>.vi .cv').click();await sleep(600);return true},
  b:`<h3>Find a diagram</h3><p>Easy to miss: <b>All</b> browses the <b>whole model</b> as a tree (components, folders, files, the types each declares); click any of them for its diagram. <b>Filtered</b> lists stored diagrams: click a kind or origin tag to filter by it, × removes it.</p>`},
 {ch:3,at:()=>['m:#tabs','m:#corner'],prep:()=>{const d=fdoc();if(d&&d.querySelector('#lmode a.on[data-m="all"]'))d.defaultView.setMode('filtered',null);return tModel()},b:`<h3>Take it with you</h3><p>Each diagram also comes as ASCII, Mermaid, JSON or a staleness report, and exports to Markdown for your docs.</p>`},
 {ch:3,at:()=>['#right .syncb','m:header .syncb'],prep:()=>tModel(),
  b:`<h3>Sync views</h3><p>What made the Symbol explorer follow those clicks. It ties the two explorers together: pick a symbol and its diagram appears; pick a node and its code appears; Back and Forward move both.</p>
  <p>Turn it off to explore each side on its own.</p>`},
 {ch:4,at:()=>['[data-pane="sym"]>.strip'],spots:['.xc[data-col="dash"]'],
  prep:async()=>{setCol('dash',false);setCol('model',false);setCol('sym',true);await sleep(500);return true},
  b:`<h3>Make room</h3><p>Every pane folds away. Its <b>–</b> (pulsing) collapses it to a strip, like the Symbol explorer's here, and the other panes take the space. Click a strip to bring its pane back.</p>
  <p>nncq remembers the layout you leave it in.</p>`},
 {ch:5,soft:1,at:()=>['m:.vh','m:#canvas'],spots:tAgents,prep:tMcp,
  b:()=>`<h3>Your assistant, over MCP</h3><p>nncq is also a local <b>MCP server</b>. Your AI coding assistant calls the same tools you just used (ask, callers, depends, diagrams) and composes its own.</p>
  ${TOUR.ok?'<p>This composite diagram was made by an agent: every element is bound to real code and checked against the index. Everything an agent made is tagged <b>mcp-agent</b> (pulsing).</p>':'<p>Agent-made diagrams and compositions appear in the Model explorer, tagged <b>mcp-agent</b>.</p>'}
  <p>Connect it with <code>nncq mcp-config</code>.</p>`},
 {ch:5,dur:11000,at:()=>['m:#mod .mbox'],prep:tMd,
  b:`<h3>Any diagram, as a doc</h3><p>Whatever the Model explorer shows is one click from Markdown. This is <b>Preview .md</b> of that composite, as GitHub or VS Code renders it: pure Mermaid, every element a link back to its live code, the agent's provenance at the end.</p>
  <p><b>Generate .md</b> copies or downloads it; <b>Open in VS Code</b> puts it in your editor. Made on demand from the current model, and a page opened from an outdated export says so.</p>`},
 {ch:5,dur:15000,at:()=>['m:#mod .mbox'],prep:tPaper,
  b:`<h3>A whitepaper, by your assistant</h3><p>Asked how the downlink works, an assistant with nncq's tools wrote this: the per-tick path, the decoders, where bad frames are dropped and why, in prose and diagrams, <b>every claim cited to a file and line</b>.</p>
  <p>Explainers, root-cause analyses, design notes: the same way, checked against the index rather than guessed.</p>`},
 {ch:6,full:1,b:`<h3>You're home.</h3><p class="tlead"><b>Search finds text; nncq maps structure.</b></p>
  <p>Everything you just saw ran on this machine: no network, no cloud model, no code leaving it. nncq is the index; you and your assistant are the intelligence.</p>
  <p>${CFG.add?'Add your own codebase with <b>➕ Add a codebase</b> in the picker by the Dashboard title (or ask your assistant to <code>index_repo</code> it); orbitkit then leaves the picker, and the Tour button still runs on it. ':''}Press <kbd>h</kbd> any time for the quick reference, where this tour lives too. The <a class="rdme">README</a> has the rest: setup, profiles and the MCP tools.</p>
  <label class="tagain"><input type="checkbox" id="tagain"> Show this guide next time</label>`}];
/* the last card's buttons: no codebase of your own yet -> add one (or keep exploring the sample) */
const tFirst=()=>CFG.add&&!hasOwn();
function tDraw(){const s=STEPS[TOUR.i],first=TOUR.i===0,end=TOUR.i===STEPS.length-1,wait=first&&!sReady(),nb=end&&tFirst();TOUR.drawn=wait;TOUR.t0=Date.now();
 const dots=s.ch!=null?`<span class="tdots">${CH.map((c,j)=>`<i class="${j<s.ch?'done':j===s.ch?'on':''}" style="--dc:${CC[j]}" title="${c}"></i>`).join('')}</span>`:'';
 $('#tour').style.setProperty('--cc',s.ch!=null?CC[s.ch]:'#4cc38a');
 $('#tcard').innerHTML=(s.ch!=null&&!s.full?`<div class="tk">${CH[s.ch]} · ${TOUR.i} of ${STEPS.length-2}</div>`:'')+(typeof s.b==='function'?s.b():s.b)
  +`<div class="tfoot">${dots}${first||end?`<span class="hint">${end?'':'or click anywhere'}</span>`:`<label class="tagain tauto" title="moves on by itself every few seconds; untick to stay on a step"><input type="checkbox" id="tauto"${TOUR.auto?' checked':''}> Autoplay</label>`}${TOUR.i>0?'<button data-tb="restart" title="Restart: back to the opening card" aria-label="Restart">↺</button>':''}${first?'':'<button data-tb="back">Back</button>'}
   ${end?nb?'<button data-tb="stay" title="end the tour, stay on the sample">Keep exploring the sample</button>':'':`<button data-tb="end" title="Esc">${first?'Skip':'End'}</button>`}<button class="pri" data-tb="${nb?'add':'next'}" title="→ or Enter"${wait?' disabled':''}>${first?wait?'Preparing the sample…':'Take the tour':nb?'➕ Add your first codebase':end?'Get started':'Next'}</button></div><i class="tprog"></i>`;
 tLayout();tAuto()}
/* autoplay: the middle steps move on by themselves after a few seconds (not the welcome or the last card) */
function tAuto(){clearTimeout(TOUR.at);const i=TOUR.i,my=TOUR.seq,play=TOUR.on&&TOUR.auto&&i>0&&i<STEPS.length-1,ms=STEPS[i].dur||4000;
 $('#tour').classList.toggle('auto',play);$('#tour').style.setProperty('--td',ms+'ms');
 if(play)TOUR.at=setTimeout(()=>{if(TOUR.on&&TOUR.auto&&TOUR.i===i&&TOUR.seq===my)tNext()},ms)}
async function tGo(i,dir){if(i<0||i>=STEPS.length)return;const my=++TOUR.seq,s=STEPS[i];tPaperOff();TOUR.busy=true;$('#tour').classList.add('busy');if(!s.mock)tUnmock();
 let ok=true;try{if(dir<0)await tRestore(TOUR.snap[i]);if(s.prep)ok=(await s.prep())!==false}catch(e){ok=false}
 if(my!==TOUR.seq||!TOUR.on)return;TOUR.busy=false;$('#tour').classList.remove('busy');
 if(!ok&&!s.soft&&dir)return tGo(i+dir,dir);           /* nothing to show for this step here: skip it */
 if(dir>0||!TOUR.snap[i])TOUR.snap[i]=tSnap();TOUR.i=i;TOUR.ok=ok;tDraw()}
/* a click or key that lands as the card redraws (a double click, a key held down) is not a second Next */
const tCalm=()=>Date.now()-TOUR.t0>400;
function tNext(){const t=Date.now();if(TOUR.busy||!tCalm()||t-(TOUR.tn||0)<400||TOUR.i===0&&!sReady())return;TOUR.tn=t;if(TOUR.i>=STEPS.length-1)tFirst()?(tEnd(),addOpen()):tEnd();else tGo(TOUR.i+1,1)}
function tBack(){if(!TOUR.busy&&tCalm()&&TOUR.i>0)tGo(TOUR.i-1,-1)}
function tRestart(){if(!TOUR.busy&&tCalm()&&TOUR.i>0)tGo(0,-1)}
function tourStart(){if(TOUR.on||!CFG.sample)return;help(false);dlgClose();if(document.activeElement)document.activeElement.blur();let m='';try{m=fr.contentWindow.location.hash.slice(1)}catch(e){}
 Object.assign(TOUR,{on:true,share:false,sync0:syncOn,sym:null,dep:'',depShown:false,teased:false,c0:{...PS.c},s0:{sel,hash:location.hash,view,m},snap:[]});$('#tour').hidden=false;
 TOUR.i=0;TOUR.ok=true;tDraw();TOUR.t0=0;TOUR.snap[0]=tSnap();TOUR.teaseP=tTease();clearInterval(TOUR.tick);TOUR.tick=setInterval(tLayout,350);addEventListener('resize',tLayout)}
/* the sample set out to explore: the tour's question answered, the code that drops bad frames with its callers, and its
   class diagram, every pane open and Sync views on */
/* the tour's end on the sample (the demo, a new install): every pane open on START, the view a new install's bare URL opens on */
async function tShow(){await Promise.race([TOUR.teaseP,sleep(15000)]);if(TOUR.on||!await tSample())return;PANES.forEach(p=>setCol(p,false));if(!syncOn){syncOn=true;syncUi()}
 history.replaceState(null,'',CFG.show);await applyHash();if(TOUR.on)return;await tMode('outline')}
/* ends: remembers it was seen (or to show it next time) and puts back what it found: codebase, ask, selection, view,
   diagram, panes. stay: keeps the sample open with every pane expanded */
function tEnd(stay){const again=!!($('#tagain')||{}).checked;localStorage.setItem('nncq.tour',again?'again':'done');
 const began=TOUR.i>0||TOUR.teased,s0=TOUR.s0;TOUR.on=false;TOUR.seq++;clearInterval(TOUR.tick);clearTimeout(TOUR.at);$('#tour').classList.remove('auto');removeEventListener('resize',tLayout);tPaperOff();$('#tour').hidden=true;$('#tour').classList.remove('busy');tUnmock();
 DEPS.view=localStorage.getItem('nncq.depview')||'thumb';if(syncOn!==TOUR.sync0){syncOn=TOUR.sync0;syncUi()}
 const mine=s0&&s0.sel&&s0.sel!==CFG.sample&&((last&&last.repos)||[]).some(r=>r.name===s0.sel);
 if(stay===true||began&&!mine)return tShow();          /* on the sample (the demo, a fresh install): leave it set out to explore */
 PANES.forEach(p=>setCol(p,!!TOUR.c0[p]));if(!began||!s0)return;
 if(s0.sel&&s0.sel!==sel&&((last&&last.repos)||[]).some(r=>r.name===s0.sel))setRepo(s0.sel);else clearPanes();
 history.replaceState(null,'',s0.hash||'#');mrestore(s0.m);if(s0.view&&s0.view!==view)setView(s0.view);applyHash()}
$('#tour').addEventListener('change',e=>{if(e.target.id!=='tauto')return;TOUR.auto=e.target.checked;localStorage.setItem('nncq.tourauto',TOUR.auto?'on':'off');e.target.blur();tAuto()});
$('#tour').addEventListener('click',e=>{if(e.detail>1)return;const b=e.target.closest('[data-tb]');if(b){if(!b.disabled)({back:tBack,restart:tRestart,end:tEnd,next:tNext,add:tNext,stay:()=>tEnd(true)})[b.dataset.tb]();return}
 if(!e.target.closest('a,button,input,label,select'))tNext()});
addEventListener('keydown',e=>{if(!TOUR.on)return;const k=e.key;if(e.repeat&&k!=='Tab'){e.preventDefault();e.stopPropagation();return}
 if(k==='Escape')tEnd();else if(k==='ArrowRight'||k==='Enter'||k===' '&&!/INPUT|BUTTON/.test(document.activeElement.tagName))tNext();else if(k==='ArrowLeft')tBack();else if(k==='Tab')return;
 e.preventDefault();e.stopPropagation()},true);
$('#tbtn').onclick=tourStart;if(!CFG.sample){$('#tbtn').hidden=true;$('#htour').hidden=true}
TOUR.want=(()=>{if(!CFG.sample)return false;const q=QS.get('tour');if(q==='1')return true;if(q==='0'||CFG.tour==='off'||QS.get('debug')==='1'||QS.has('collapse'))return false;
 if(CFG.hard)return true;const s=localStorage.getItem('nncq.tour');return !s||s==='again'})();
if(QS.has('tour')){const u=new URLSearchParams(location.search);u.delete('tour');history.replaceState(null,'',location.pathname+(u.toString()?'?'+u:'')+location.hash)}   /* once: a reload doesn't replay it */
document.addEventListener('click',e=>{const s=e.target.closest('summary');if(s&&!e.target.closest('.tw'))e.preventDefault()},true);new MutationObserver(()=>rzApply($('#answer'))).observe($('#answer'),{childList:true});rzApply();segs();recent();srecent();layout();syncUi();localStorage.removeItem('nncq.mpin');   /* the old pin is gone */
{const h0=new URLSearchParams(location.hash.slice(1)),m0=(h0.get('m')||'').replace(/^#/,''),s0=h0.get('s')||'';
 const nt=(performance.getEntriesByType('navigation')[0]||{}).type;
 if(nt!=='reload'&&nt!=='back_forward'){if(m0&&!s0)target('model',true);else if(s0&&!m0)target('sym',true)}
 skipFollow=!!m0;const h1=m0?'#'+m0:s0&&syncOn?dhash({s:s0,p:h0.get('p')||''}):'';frPend=null;
 fr.src='views?embed=1'+(tok?'&token='+encodeURIComponent(tok):'')+(QS.get('debug')==='1'?'&debug=1':'')+(QS.get('vcs')?'&vcs='+encodeURIComponent(QS.get('vcs')):'')+h1}
if(QS.get('debug')==='1')debugPanel();
setView(new URLSearchParams(location.hash.slice(1)).get('v')||'hits');
applyHash().finally(()=>{skipFollow=false});
poll();
</script></body></html>
"""
