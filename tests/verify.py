"""Regression suite for the BiliWhale extension (real Chromium + the unpacked extension).

Usage:  python tests/verify.py
Needs:  pip install playwright && playwright install chromium   (Node.js for the syntax check)
Output: one PASS line, or a short list of failures (exit code 1).
Everything the page talks to (bilibili HTML/APIs, aria2 RPC on :16800) is mocked locally.
"""
import json, os, pathlib, re, shutil, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from playwright.sync_api import sync_playwright

EXT = str(pathlib.Path(__file__).resolve().parent.parent)
results = []  # (name, ok, detail)


def check(name, cond, detail=""):
    results.append((name, bool(cond), str(detail)[:300]))


# ------------------------------------------------------------------ T5 static checks
def static_checks():
    root = pathlib.Path(EXT)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="bw_syntax_"))
    try:
        for f in sorted(root.glob("*.js")):
            target = f
            if f.name == "content.js":  # ES module: check as .mjs
                target = tmp / "content.mjs"
                shutil.copyfile(f, target)
            r = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True)
            check(f"T5 syntax {f.name}", r.returncode == 0, r.stderr.strip().splitlines()[:1])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    try:
        m = json.loads((root / "manifest.json").read_text(encoding="utf8"))
        check("T5 manifest valid", m.get("manifest_version") == 3 and m.get("version"))
    except Exception as e:  # noqa: BLE001
        check("T5 manifest valid", False, e)


# ------------------------------------------------------------------ mocks
RPC_LOG = []  # every aria2.addUri the mock received


class Aria2(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        m = body.get("method", "")
        if m == "aria2.addUri":
            RPC_LOG.append(body.get("params", []))
        res = {"version": "1.36.0"} if m == "aria2.getVersion" else ([] if "tell" in m else "gid1")
        out = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": res}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(out)

    def do_OPTIONS(self):
        self.send_response(204)
        for k, v in {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*",
                     "Access-Control-Allow-Methods": "*"}.items():
            self.send_header(k, v)
        self.end_headers()


class Aria2V6(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def start_aria2():
    for cls, addr in ((ThreadingHTTPServer, "127.0.0.1"), (Aria2V6, "::1")):
        try:
            threading.Thread(target=cls((addr, 16800), Aria2).serve_forever, daemon=True).start()
        except OSError:
            pass


FIX = pathlib.Path(EXT) / "tests" / "fixtures"
CORS = {"access-control-allow-origin": "https://www.bilibili.com", "access-control-allow-credentials": "true"}
XSS_TITLE = '<img src=x onerror="window.__xss=1">'
BAD_TITLE = 'A\\/:*?"<>|B'
# bvid -> (aid, cid, title, stream marker)
VIDEOS = {
    "BV1GJ411x7h7": (1, 2, "測試影片", "A"),
    "BV1xx411c7mD": (11, 3, "第二支影片", "B"),
    "BV1dir11xxxx": (21, 4, BAD_TITLE, "D"),
    "BV1xss11xxxx": (31, 5, XSS_TITLE, "X"),
}
CID2VIDEO = {v[1]: (k, v) for k, v in VIDEOS.items()}
WATCH = "https://www.bilibili.com/video/BV1GJ411x7h7"
STATE = {"cdn": "fail"}  # "fail": slow abort (download-failure tests) / "serve": real fixture bytes
PLAIN = "<!doctype html><html><body><div id=app>x</div></body></html>"
FEED_HOME = ('<!doctype html><html><body><div id="app"><div class="feed-roll-btn">'
             '<button class="roll-btn">roll</button></div></div></body></html>')
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002000001e221bc330000000049454e44ae426082")


def watch_html(title):
    return ('<!doctype html><html><head><title>t</title></head><body><h1 class="video-title"></h1>'
            '<div id="bilibili-player"><video></video></div></body></html>').replace(
        '<h1 class="video-title"></h1>', '<h1 class="video-title">' + title.replace("<", "&lt;") + "</h1>")


def view_json(bvid):
    aid, cid, title, _ = VIDEOS[bvid]
    return {"code": 0, "data": {"aid": aid, "cid": cid, "title": title, "pic": "https://i0.hdslb.com/bfs/x.jpg",
            "owner": {"name": XSS_TITLE if bvid == "BV1xss11xxxx" else "up"},
            "pages": [{"cid": cid, "page": 1, "part": "p1"}], "subtitle": {"subtitles": []}}}


def play_json(marker):
    return {"code": 0, "data": {"quality": 80, "timelength": 60000, "accept_quality": [80],
            "accept_description": ["1080P"], "support_formats": [{"quality": 80, "new_description": "1080P"}],
            "dash": {"video": [{"id": 80, "bandwidth": 2000000, "codecs": "avc1.640033", "width": 1920, "height": 1080,
                                "baseUrl": f"https://upos-sz-mirrorali.bilivideo.com/v{marker}.m4s"}],
                     "audio": [{"id": 30280, "bandwidth": 132000, "codecs": "mp4a",
                                "baseUrl": f"https://upos-sz-mirrorali.bilivideo.com/a{marker}.m4s"}]}}}


def feed_json(n):
    items = [{"id": n * 10 + i, "bvid": f"BV1feed{n}{i:03d}x"[:12], "title": f"feed {n}-{i}", "pic": "https://i0.hdslb.com/bfs/p.jpg",
              "owner": {"name": "u", "mid": 1}} for i in range(1, 6)]
    return {"code": 0, "data": {"item": items}}


def route(r):
    u = r.request.url
    if not u.startswith("http") or u.startswith(("http://127.0.0.1", "http://localhost")):
        return r.continue_()
    html = lambda body: r.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)
    m = re.match(r"https://www\.bilibili\.com/video/(BV\w{10})", u)
    if m and m.group(1) in VIDEOS:
        return html(watch_html(VIDEOS[m.group(1)][2]))
    if "/read/cv" in u:
        return html(PLAIN)
    if u.rstrip("/") == "https://www.bilibili.com":
        return html(FEED_HOME)
    if "web-interface/view" in u:
        bv = re.search(r"bvid=(BV\w{10})", u)
        return r.fulfill(json=view_json(bv.group(1)), headers=CORS)
    if "index/top" in u and "rcmd" in u:
        STATE["feed_n"] = STATE.get("feed_n", 0) + 1
        return r.fulfill(json=feed_json(STATE["feed_n"]), headers=CORS)
    if "playurl" in u:
        cid = int(re.search(r"cid=(\d+)", u).group(1))
        return r.fulfill(json=play_json(CID2VIDEO[cid][1][3]), headers=CORS)
    if "x/player/" in u and "v2" in u:
        cid = int(re.search(r"cid=(\d+)", u).group(1))
        subs = []
        if cid == VIDEOS["BV1xss11xxxx"][1]:
            subs = [{"lan": "zh", "lan_doc": XSS_TITLE, "subtitle_url": "//i0.hdslb.com/bfs/subtitle/x.json"}]
        return r.fulfill(json={"code": 0, "data": {"subtitle": {"subtitles": subs}}}, headers=CORS)
    if "api.bilibili.com" in u:
        return r.fulfill(json={"code": 0, "data": {}}, headers=CORS)
    if "bilivideo.com" in u:
        if STATE["cdn"] == "serve":
            f = FIX / ("video.mp4" if re.search(r"/v\w\.m4s", u) else "audio.m4a")
            return r.fulfill(status=200, body=f.read_bytes(), headers={"access-control-allow-origin": "*",
                             "content-type": "video/mp4"})
        time.sleep(1.8)  # slow then fail, so a test can change mode mid-download
        return r.abort()
    if "hdslb.com/bfs/" in u:  # cover: page fetch() fails -> content script falls back to the extension download
        try:
            from_page = r.request.frame is not None
        except Exception:  # noqa: BLE001  (requests made by the browser/service worker have no frame)
            from_page = False
        if from_page and r.request.resource_type == "fetch":
            return r.abort()
        return r.fulfill(status=200, body=PNG, content_type="image/png")
    return r.abort()


# ------------------------------------------------------------------ helpers
SH = "document.getElementById('bili-motrix-host').shadowRoot"


def sh(page, js):
    return page.evaluate(f"(()=>{{const s={SH}; return ({js});}})()")


def rect(page, sel):
    return sh(page, f"(()=>{{const r=s.querySelector({json.dumps(sel)}).getBoundingClientRect();"
                    f"return [r.x,r.y,r.width,r.height]}})()")


def set_mode(page, mode):
    sh(page, f"(()=>{{const d=s.getElementById('stream-dropdown');d.value='{mode}';"
             f"d.dispatchEvent(new Event('change'))}})()")


def layout(page):
    sels = {"sub": ".subtitles-section", "dan": ".danmaku-section", "rpc": "#btn-rpc-action",
            "brw": "#btn-browser-action", "cover": "#spec-cover-item", "frame": "#spec-frame-item",
            "list": ".specs-vertical-list"}
    return {k: rect(page, v) for k, v in sels.items()}


def shift(L, base, keys=("sub", "dan", "rpc", "brw", "list")):
    return {k: (round(L[k][1] - base[k][1], 1), round(L[k][3] - base[k][3], 1)) for k in keys}


def display(pg, sel):
    return pg.evaluate(f"(()=>{{const e=document.querySelector({json.dumps(sel)});"
                       f"return e?getComputedStyle(e).display:'absent'}})()")


def ready(pg):
    pg.wait_for_selector("#bili-motrix-host", state="attached", timeout=20000)
    pg.wait_for_function(f"(()=>{{const s={SH};return s.getElementById('spec-video-size').textContent.includes('MB')}})()",
                         timeout=20000)


def i18n_keys(text):
    out = {}
    for lang, body in re.findall(r'^\s{2}"?(zh-TW|zh-CN|en)"?:\s*\{(.*?)^\s{2}\}', text, re.S | re.M):
        out[lang] = set(re.findall(r"^\s{4}(\w+):", body, re.M))
    return out



BAD_CHARS = re.compile(r'[\\/:*?"<>|]')


def open_panel(pg):
    if not sh(pg, "s.getElementById('panel').classList.contains('show')"):
        pg.click("#toggle-btn")
        pg.wait_for_timeout(600)


def wait_title(pg, text, timeout=15000):
    pg.wait_for_function(f"(()=>{{const s={SH};return s.getElementById('display-title').textContent==={json.dumps(text)}}})()",
                         timeout=timeout)


def wait_rpc(pg, n, timeout=12):
    # poll through Playwright (not time.sleep): its event loop must keep serving ctx.route handlers
    t0 = time.time()
    while time.time() - t0 < timeout and len(RPC_LOG) < n:
        pg.wait_for_timeout(200)
    return len(RPC_LOG) >= n


def stop_sw(ctx):
    """Stop the extension service worker the way Chrome does when it idles (chrome://serviceworker-internals)."""
    pg = ctx.new_page()
    pg.goto("chrome://serviceworker-internals/")
    st = []
    for _ in range(10):
        pg.wait_for_timeout(500)
        pg.evaluate("(()=>{const e=[...document.querySelectorAll('cr-button')].find(e=>e.textContent.trim()=='Stop');e&&e.click()})()")
        pg.wait_for_timeout(500)
        st = re.findall(r"Running Status: (\w+)", pg.evaluate("document.body.innerText"))
        if st and st[0] == "STOPPED":
            break
    return pg, st


def sw_running(pg):
    pg.reload()
    pg.wait_for_timeout(800)
    return re.findall(r"Running Status: (\w+)", pg.evaluate("document.body.innerText"))


def downloads(popup):
    return popup.evaluate("new Promise(r=>chrome.downloads.search({},r))")


def extra_tests(ctx, popup, errors, pe):
    # ---------------- 1. MV3 service worker sleep / restart
    pa = ctx.new_page()
    pa.on("pageerror", pe("A"))
    pa.goto(WATCH)
    ready(pa)
    open_panel(pa)
    RPC_LOG.clear()
    sp, st = stop_sw(ctx)
    check("SW1 worker really stopped before RPC push", st and st[0] == "STOPPED", st)
    pa.bring_to_front()
    pa.click("#btn-rpc-action")
    ok = wait_rpc(pa, 2)
    urls = [c[0][0] for c in RPC_LOG[:2]] if ok else []
    check("SW1 RPC push after SW sleep: wakes and pushes video+audio", ok and "vA.m4s" in urls[0] and "aA.m4s" in urls[1], (urls, sh(pa, "s.getElementById('toast').textContent")))
    check("SW1 worker is running again afterwards", sw_running(sp) == ["RUNNING"])
    sp.close()
    pd = ctx.new_page()
    pd.on("pageerror", pe("D"))
    pd.goto("https://www.bilibili.com/video/BV1dir11xxxx")
    ready(pd)
    open_panel(pd)
    sp, st = stop_sw(ctx)
    check("SW2 worker really stopped before cover download", st and st[0] == "STOPPED", st)
    pd.bring_to_front()
    pd.click("#btn-center-cover")
    got = None
    for _ in range(40):
        pd.wait_for_timeout(250)
        got = [d for d in downloads(popup) if "x.jpg" in d.get("url", "")]
        if got:
            break
    toast = sh(pd, "s.getElementById('toast').textContent")
    # The browser-level request goes to the real network (not mockable here), so only the *start* is asserted:
    # the worker woke and chrome.downloads accepted a filename built from a title full of illegal characters.
    check("SW2 cover download after SW sleep: SW woke, chrome.downloads accepted sanitized name",
          bool(got) and "完成" in toast and "Invalid" not in str(got[-1].get("error")), (toast, got[-1:]))
    check("SW2 worker running again afterwards", sw_running(sp) == ["RUNNING"])
    sp.close()

    # ---------------- 2. SPA navigation without reload
    wait_title(pa, "測試影片")
    pa.evaluate("history.pushState({}, '', '/video/BV1xx411c7mD')")
    wait_title(pa, "第二支影片")
    RPC_LOG.clear()
    pa.click("#btn-rpc-action")
    ok = wait_rpc(pa, 2)
    outs = [c[1].get("out", "") for c in RPC_LOG[:2]]
    urls = [c[0][0] for c in RPC_LOG[:2]]
    check("SPA B: panel title + push use video B (no leftovers of A)",
          ok and "vB.m4s" in urls[0] and "aB.m4s" in urls[1] and all("第二支影片" in o and "測試影片" not in o for o in outs),
          (urls, outs))
    pa.evaluate("history.pushState({}, '', '/video/BV1GJ411x7h7')")
    wait_title(pa, "測試影片")
    RPC_LOG.clear()
    pa.click("#btn-rpc-action")
    ok = wait_rpc(pa, 2)
    check("SPA back to A: loads A again", ok and "vA.m4s" in RPC_LOG[0][0][0], RPC_LOG[:1])
    pa.close()

    # ---------------- 3. FFmpeg WASM merge + filename sanitising
    STATE["cdn"] = "serve"
    try:
        with pd.expect_download(timeout=120000) as d:
            pd.click("#btn-browser-action")
        dl = d.value
        data = pathlib.Path(dl.path()).read_bytes()
        check("FFmpeg: wasm merge output non-empty, valid MP4 with video+audio",
              len(data) > 2000 and data[4:8] == b"ftyp" and b"avc1" in data and b"mp4a" in data, f"{len(data)} bytes")
        check("FFmpeg: special-char title -> clean filename", not BAD_CHARS.search(dl.suggested_filename)
              and dl.suggested_filename.endswith(".mp4"), dl.suggested_filename)
    except Exception as e:  # noqa: BLE001
        check("FFmpeg: wasm merge download completed", False, f"{type(e).__name__}: {str(e)[:150]}")
    finally:
        STATE["cdn"] = "fail"
    pd.close()

    # ---------------- 4. home feed history (panel button hidden)
    popup.bring_to_front()
    popup.uncheck("#show-panel")
    popup.wait_for_timeout(600)
    hidden_flag = popup.evaluate("new Promise(r=>chrome.storage.local.get('bili_whale_show_panel',x=>r(x.bili_whale_show_panel)))")
    home = ctx.new_page()
    home.on("pageerror", pe("home2"))
    home.goto("https://www.bilibili.com/")
    home.wait_for_selector("#biliscope-feedcard-backward", state="attached", timeout=15000)
    for _ in range(2):
        home.evaluate("fetch('https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd?x=1').then(r=>r.text())")
        home.wait_for_timeout(500)
    info = home.evaluate("(()=>{const m=window.__BILI_FEED_ROLL_MANAGER__;return [m.history.length,m.currentIndex,"
                         "document.getElementById('biliscope-feedcard-backward').title,new Set(m.history.map(h=>h.body)).size]})()")
    check("Feed: with panel button hidden, history records pages and back-nav enabled",
          hidden_flag is False and info[0] == 2 and info[1] == 1 and "(1/2)" in info[2] and info[3] == 2, (hidden_flag, info))
    home.close()
    popup.check("#show-panel")
    popup.wait_for_timeout(500)

    # ---------------- 5. DOM XSS
    px = ctx.new_page()
    px.on("pageerror", pe("X"))
    px.goto("https://www.bilibili.com/video/BV1xss11xxxx")
    ready(px)
    open_panel(px)
    wait_title(px, XSS_TITLE)
    px.wait_for_timeout(1500)
    xs = px.evaluate("window.__xss")
    live = sh(px, "[s.querySelectorAll('img').length, s.querySelectorAll('[onerror]').length]")
    sub = sh(px, "s.getElementById('sub-lang-select').textContent")
    check("XSS: title/subtitle-name markup stays text (no execution, no injected nodes)",
          xs is None and live == [0, 0] and "onerror" in sub, (xs, live, sub[:60]))
    px.close()


# ------------------------------------------------------------------ browser tests
def browser_tests():
    errors = []
    pe = lambda tag: (lambda e: errors.append(f"{tag}: {e}"[:160]))
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            tempfile.mkdtemp(prefix="bw_ud_"), channel="chromium", headless=True, accept_downloads=True, locale="zh-TW",  # labels are asserted in zh-TW
            args=[f"--disable-extensions-except={EXT}", f"--load-extension={EXT}"])
        try:
            ctx.route("**/*", route)
            NOISE = re.compile(r"Failed to load resource|net::ERR|CORS policy|ERR_FAILED|Failed to fetch")
            ctx.on("console", lambda m: m.type == "error" and not NOISE.search(m.text) and errors.append("console: " + m.text[:140]))
            ctx.on("weberror", lambda w: errors.append("weberror: " + str(w.error)[:140]))
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker", timeout=20000)
            ext_id = sw.url.split("/")[2]

            # ---- T1
            popup = ctx.new_page()
            popup.goto(f"chrome-extension://{ext_id}/popup.html")
            popup.wait_for_timeout(500)
            check("T1 default checked", popup.is_checked("#show-panel"))
            page = ctx.new_page()
            page.on("pageerror", pe("watch"))
            page.goto(WATCH)
            ready(page)
            art = ctx.new_page()
            art.goto("https://www.bilibili.com/read/cv123456")
            art.wait_for_selector("#bili-article-cover-btn", state="attached", timeout=20000)
            check("T1 visible by default", display(page, "#bili-motrix-host") != "none"
                  and display(art, "#bili-article-cover-btn") != "none")
            popup.bring_to_front()
            popup.uncheck("#show-panel")
            popup.wait_for_timeout(900)
            check("T1 hides live without reload", display(page, "#bili-motrix-host") == "none"
                  and display(art, "#bili-article-cover-btn") == "none")
            home = ctx.new_page()
            home.on("pageerror", pe("home"))
            home.goto("https://www.bilibili.com/")
            home.wait_for_timeout(1500)
            check("T1 content.js still runs while hidden",
                  home.evaluate("!!document.getElementById('bili-motrix-ext-content-script')")
                  and page.evaluate("!!document.getElementById('bili-motrix-host')?.shadowRoot"))
            popup.check("#show-panel")
            popup.wait_for_timeout(900)
            check("T1 shows again", display(page, "#bili-motrix-host") != "none"
                  and display(art, "#bili-article-cover-btn") != "none")
            art.close()
            home.close()
            ks = i18n_keys((pathlib.Path(EXT) / "popup.js").read_text(encoding="utf8"))
            check("T1 popup i18n keys complete", set(ks) == {"zh-TW", "zh-CN", "en"}
                  and ks["zh-TW"] == ks["zh-CN"] == ks["en"] and "showPanel" in ks["en"])

            if os.environ.get("VERIFY_ONLY") == "extra":  # dev aid: skip T2-T4 to iterate on the extra suite
                extra_tests(ctx, popup, errors, pe)
                return

            # ---- T2
            opts = sh(page, "[...s.getElementById('stream-dropdown').options].map(o=>o.value)")
            check("T2 dropdown dual/video/audio only", opts == ["dual", "video", "audio"], opts)
            sh(page, "s.getElementById('toggle-btn').click()")
            page.wait_for_timeout(700)
            base = layout(page)
            for mode in ("video", "audio"):
                set_mode(page, mode)
                page.wait_for_timeout(200)
                L = layout(page)
                d = shift(L, base)
                hidden = sh(page, "[...s.querySelectorAll('.spec-row-item')]"
                                  ".filter(e=>getComputedStyle(e).display=='none').length")
                check(f"T2 {mode}: zero shift elsewhere", all(v == (0, 0) for v in d.values()), d)
                check(f"T2 {mode}: rows move up, 1 row removed",
                      L["cover"][1] < base["cover"][1] and L["frame"][1] < base["frame"][1] and hidden == 1)
            set_mode(page, "dual")
            page.wait_for_timeout(200)
            L = layout(page)
            check("T2 dual restores", all(abs(L[k][1] - base[k][1]) < 0.5 for k in base))
            sh(page, "s.getElementById('btn-close-panel').click()")
            page.wait_for_timeout(500)
            set_mode(page, "audio")  # switch while collapsed
            sh(page, "s.getElementById('toggle-btn').click()")
            page.wait_for_timeout(700)
            L = layout(page)
            d = shift(L, base)
            check("T2 collapsed switch: lock holds", all(v == (0, 0) for v in d.values())
                  and L["cover"][1] < base["cover"][1], d)
            pg2 = ctx.new_page()
            pg2.goto(WATCH)
            ready(pg2)
            sh(pg2, "s.getElementById('btn-close-panel').click()")
            pg2.wait_for_timeout(500)
            set_mode(pg2, "video")  # never measured in dual
            sh(pg2, "s.getElementById('toggle-btn').click()")
            pg2.wait_for_timeout(700)
            L2 = layout(pg2)
            check("T2 first measure in single-track: lock holds",
                  abs(L2["sub"][1] - base["sub"][1]) < 1 and abs(L2["list"][3] - base["list"][3]) < 1)
            pg2.close()

            # ---- T3
            txt = lambda: sh(page, "[s.getElementById('btn-rpc-action').textContent.trim(),"
                                   "s.getElementById('btn-browser-action').textContent.trim()]")
            exp = {"dual": ["推送至 RPC (雙軌)", "瀏覽器下載 (合併 MP4)"],
                   "video": ["推送至 RPC (視訊軌)", "瀏覽器下載 (視訊軌)"],
                   "audio": ["推送至 RPC (音訊軌)", "瀏覽器下載 (音訊軌)"]}
            for mode in ("video", "audio", "dual"):
                set_mode(page, mode)
                check(f"T3 {mode}: labels instant", txt() == exp[mode], txt())
            set_mode(page, "video")
            page.wait_for_timeout(4600)
            dot = sh(page, "s.getElementById('header-status-dot').className")
            check("T3 RPC heartbeat ran (mock connected)", "connected" in dot, dot)
            check("T3 labels survive >4s polling (video)", txt() == exp["video"], txt())
            set_mode(page, "audio")
            page.wait_for_timeout(4600)
            check("T3 labels survive >4s polling (audio)", txt() == exp["audio"], txt())
            set_mode(page, "video")
            sh(page, "s.getElementById('btn-browser-action').click()")
            page.wait_for_timeout(400)
            set_mode(page, "audio")  # mid-download
            page.wait_for_timeout(6500)
            st = sh(page, "[s.getElementById('btn-browser-action').textContent.trim(),"
                          "s.getElementById('btn-browser-action').disabled]")
            check("T3 after failed download: current-mode label, re-enabled", st == [exp["audio"][1], False], st)
            sh(page, "s.getElementById('btn-browser-action').click()")
            page.wait_for_timeout(300)
            busy = sh(page, "s.getElementById('btn-browser-action').disabled")
            page.wait_for_timeout(6500)
            st = sh(page, "[s.getElementById('btn-browser-action').textContent.trim(),"
                          "s.getElementById('btn-browser-action').disabled]")
            check("T3 second attempt accepted and restored", busy and st == [exp["audio"][1], False], (busy, st))
            check("T3 browser video-only download: no recursion / unhandled errors",
                  not [e for e in errors if "call stack" in e or "Failed to fetch" in e], errors[:2])

            # ---- T4
            page.evaluate("""(()=>{const v=document.querySelector('video');window.__sets=[];window.__t=40.4;
              Object.defineProperty(v,'currentTime',{configurable:true,get:()=>window.__t,
                set:x=>{window.__sets.push(x);window.__t=x}});
              Object.defineProperty(v,'duration',{configurable:true,get:()=>71});})()""")
            page.wait_for_timeout(700)

            def capture():
                with page.expect_download(timeout=5000) as d:
                    sh(page, "s.getElementById('btn-capture-frame').click()")
                return d.value.suggested_filename

            val = sh(page, "s.getElementById('frame-time-input').value")
            fn = capture()
            sets = page.evaluate("window.__sets")
            check("T4 untouched box: live frame, no seek", val == "00:40" and sets == [] and fn.endswith(".png"),
                  (val, sets, fn))
            page.evaluate("window.__sets=[]")
            sh(page, "s.getElementById('frame-time-input').focus()")
            page.keyboard.press("Control+A")
            page.keyboard.type("00:10")
            page.keyboard.press("Enter")
            page.wait_for_timeout(300)
            check("T4 manual time still seeks", 10 in page.evaluate("window.__sets"))
            page.evaluate("window.__sets=[]; window.__t=33.7")
            page.wait_for_timeout(800)
            capture()
            check("T4 after scrub: no stale jump", page.evaluate("window.__sets") == [])
            page.evaluate("window.__sets=[]; window.__t=20.2")
            page.wait_for_timeout(700)
            sh(page, "(()=>{const i=s.getElementById('frame-time-input');i.focus();i.value='00:59';"
                     "i.dispatchEvent(new Event('input'));i.value='00:20';i.dispatchEvent(new Event('input'));i.blur();})()")
            page.evaluate("window.__sets=[]; window.__t=55.3")
            page.wait_for_timeout(800)
            capture()
            check("T4 typed-then-reverted: flag not stuck", page.evaluate("window.__sets") == [])
            extra_tests(ctx, popup, errors, pe)
            check("zero page/console/extension errors", not errors, errors[:3])
        finally:
            ctx.close()


def main():
    static_checks()
    start_aria2()
    try:
        browser_tests()
    except Exception as e:  # noqa: BLE001
        check("browser run completed", False, f"{type(e).__name__}: {str(e)[:200]}")
    fails = [r for r in results if not r[1]]
    if fails:
        print(f"VERIFY FAIL {len(results) - len(fails)}/{len(results)}")
        for name, _, detail in fails:
            print(f"  FAIL {name}" + (f"  [{detail}]" if detail else ""))
        return 1
    print(f"VERIFY PASS {len(results)}/{len(results)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
