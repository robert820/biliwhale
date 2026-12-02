"""Regression suite for the BiliWhale extension (real Chromium + the unpacked extension).

Usage:  python tests/verify.py
Needs:  pip install playwright && playwright install chromium   (Node.js for the syntax check)
Output: one PASS line, or a short list of failures (exit code 1).
Everything the page talks to (bilibili HTML/APIs, aria2 RPC on :16800) is mocked locally.
"""
import json, pathlib, re, shutil, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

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
class Aria2(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        m = body.get("method", "")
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


class Aria2V6(HTTPServer):
    address_family = socket.AF_INET6


def start_aria2():
    for cls, addr in ((HTTPServer, "127.0.0.1"), (Aria2V6, "::1")):
        try:
            threading.Thread(target=cls((addr, 16800), Aria2).serve_forever, daemon=True).start()
        except OSError:
            pass


WATCH = "https://www.bilibili.com/video/BV1GJ411x7h7"
PAGES = {
    "watch": '<!doctype html><html><head><title>t</title></head><body><h1 class="video-title">測試影片</h1>'
             '<div id="bilibili-player"><video></video></div></body></html>',
    "plain": "<!doctype html><html><body><div id=app>x</div></body></html>",
}
CORS = {"access-control-allow-origin": "https://www.bilibili.com", "access-control-allow-credentials": "true"}
VIEW = {"code": 0, "data": {"aid": 1, "cid": 2, "title": "測試影片", "pic": "https://i0.hdslb.com/bfs/x.jpg",
                            "pages": [{"cid": 2, "page": 1, "part": "p1"}], "subtitle": {"subtitles": []}}}
PLAY = {"code": 0, "data": {"quality": 80, "timelength": 60000, "accept_quality": [80],
        "accept_description": ["1080P"], "support_formats": [{"quality": 80, "new_description": "1080P"}],
        "dash": {"video": [{"id": 80, "bandwidth": 2000000, "codecs": "avc1.640033", "width": 1920, "height": 1080,
                            "baseUrl": "https://upos-sz-mirrorali.bilivideo.com/v.m4s"}],
                 "audio": [{"id": 30280, "bandwidth": 132000, "codecs": "mp4a",
                            "baseUrl": "https://upos-sz-mirrorali.bilivideo.com/a.m4s"}]}}}


def route(r):
    u = r.request.url
    if not u.startswith("http") or u.startswith(("http://127.0.0.1", "http://localhost")):
        return r.continue_()
    html = lambda k: r.fulfill(status=200, content_type="text/html; charset=utf-8", body=PAGES[k])
    if u == WATCH or u.startswith(WATCH + "?"):
        return html("watch")
    if "/read/cv" in u or u.rstrip("/") == "https://www.bilibili.com":
        return html("plain")
    if "web-interface/view" in u:
        return r.fulfill(json=VIEW, headers=CORS)
    if "playurl" in u:
        return r.fulfill(json=PLAY, headers=CORS)
    if "api.bilibili.com" in u:
        return r.fulfill(json={"code": 0, "data": {"subtitle": {"subtitles": []}}}, headers=CORS)
    if "bilivideo.com" in u:
        time.sleep(1.8)  # slow then fail, so a test can change mode mid-download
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
            check("no page errors", not errors, errors[:2])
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
