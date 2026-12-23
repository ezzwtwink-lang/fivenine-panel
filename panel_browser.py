#!/usr/bin/env python3
# panel_browser.py — headless Firefox backend for the panel's Browser tab.
# Reads one JSON command per line from stdin, writes one JSON reply per line to stdout:
#   {"op":"open","url":"https://yandex.ru/","profile":"...","cookies":[{"name":..,"value":..,"domain":..,"path":"/"}]}
#   {"op":"goto","url":"..."} {"op":"click","x":10,"y":20} {"op":"wheel","x":10,"y":20,"dy":120}
#   {"op":"type","text":"..."} {"op":"key","key":"Enter"} {"op":"back"} {"op":"forward"} {"op":"reload"} {"op":"close"}
# Reply: {"ok":true,"url":"...","title":"...","png":"<base64 jpeg>"}
import base64
import json
import os
import sys
from collections import OrderedDict

from playwright.sync_api import sync_playwright

VIEW_W, VIEW_H = 1024, 640
JPEG_QUALITY = 72
NAV_TIMEOUT_MS = 12000
MAX_CACHED_PROFILES = 3
SECURE_PREFIXES = ("__Secure-", "__Host-")

FIREFOX_PREFS = {
    "toolkit.telemetry.enabled": False,
    "datareporting.policy.dataSubmissionEnabled": False,
    "media.autoplay.default": 5,
    "browser.sessionstore.resume_from_crash": False,
    "browser.startup.homepage_override.mstone": "ignore",
    "browser.tabs.warnOnClose": False,
    "toolkit.cosmeticAnimations.enabled": False,
    "ui.prefersReducedMotion": 1,
    "accessibility.force_disabled": 1,
    "browser.startup.page": 0,
    "browser.newtabpage.enabled": False,
    "browser.newtab.preload": False,
}


def main():
    pw = None
    # profile key -> {"browser": Browser|None, "ctx": BrowserContext, "page": Page}
    cache = OrderedDict()
    empty_reply = json.dumps({"ok": True, "url": "", "title": "", "png": "", "error": ""})

    def ensure_pw():
        nonlocal pw
        if pw is None:
            pw = sync_playwright().start()
        return pw

    def close_slot(slot):
        if not slot:
            return
        try:
            if slot.get("ctx"):
                slot["ctx"].close()
        except Exception:
            pass
        try:
            if slot.get("browser"):
                slot["browser"].close()
        except Exception:
            pass
        slot["ctx"] = None
        slot["page"] = None
        slot["browser"] = None

    def close_all():
        while cache:
            _, slot = cache.popitem(last=False)
            close_slot(slot)

    def open_page(cmd):
        ensure_pw()
        prof = cmd.get("profile") or ""
        key = prof or "_default"
        slot = cache.get(key)
        if slot is not None:
            cache.move_to_end(key)
            # make sure the cached page is still usable; reopen if it died
            try:
                if slot["page"] is not None and not slot["page"].is_closed():
                    page = slot["page"]
                    ctx = slot["ctx"]
                else:
                    raise RuntimeError("stale")
            except Exception:
                close_slot(slot)
                del cache[key]
                slot = None
        if slot is None:
            while len(cache) >= MAX_CACHED_PROFILES and cache:
                old_key, old_slot = cache.popitem(last=False)
                close_slot(old_slot)
            slot = {"browser": None, "ctx": None, "page": None}
            if prof:
                os.makedirs(prof, exist_ok=True)
                ctx = pw.firefox.launch_persistent_context(
                    prof,
                    headless=True,
                    viewport={"width": VIEW_W, "height": VIEW_H},
                    firefox_user_prefs=FIREFOX_PREFS,
                    no_viewport=False,
                )
            else:
                browser = pw.firefox.launch(headless=True, firefox_user_prefs=FIREFOX_PREFS)
                slot["browser"] = browser
                ctx = browser.new_context(viewport={"width": VIEW_W, "height": VIEW_H})
            slot["ctx"] = ctx
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(NAV_TIMEOUT_MS)
            page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
            slot["page"] = page
            cache[key] = slot
        page = slot["page"]
        ctx = slot["ctx"]
        cookie_error = ""
        cookies = []
        for c in cmd.get("cookies") or []:
            name = c.get("name") or ""
            if not name:
                continue
            cookies.append(
                {
                    "name": name,
                    "value": c.get("value") or "",
                    "domain": c.get("domain") or "",
                    "path": c.get("path") or "/",
                    "secure": bool(c.get("secure")) or name.startswith(SECURE_PREFIXES),
                    "httpOnly": name.startswith("__Host-"),
                }
            )
        if cookies:
            try:
                ctx.add_cookies(cookies)
            except Exception as e:
                cookie_error = "cookies: %s" % e
        goto_fast(page, cmd.get("url") or "about:blank")
        return page, cookie_error

    def goto_fast(page, url):
        # wait_until="commit" returns as soon as navigation is committed; a short settle
        # lets the first paint land without waiting for every slow subresource.
        try:
            page.goto(url, wait_until="commit", timeout=NAV_TIMEOUT_MS)
        except Exception:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=6000)
            except Exception as e:
                return "%s: %s" % (type(e).__name__, str(e)[:160])
        try:
            page.wait_for_timeout(160)
        except Exception:
            pass
        return ""

    def make_reply(page, error):
        if page is None:
            return {"ok": False, "error": error or "no page", "url": "", "title": "", "png": ""}
        try:
            jpeg = page.screenshot(type="jpeg", quality=JPEG_QUALITY, full_page=False, timeout=8000)
        except Exception as e:
            jpeg = b""
            error = error or ("shot: %s" % e)
        try:
            url = page.url
        except Exception:
            url = ""
        try:
            title = (page.title() or "")[:200]
        except Exception:
            title = ""
        return {
            "ok": (not error) and bool(jpeg),
            "error": error,
            "url": url,
            "title": title,
            "png": base64.b64encode(jpeg).decode("ascii") if jpeg else "",
        }

    page = None
    # pre-warm Firefox while the user is still clicking around the panel
    try:
        ensure_browser()
    except Exception:
        pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            cmd = json.loads(line)
        except Exception as e:
            print(json.dumps({"ok": False, "error": "bad json: %s" % e}), flush=True)
            continue
        op = cmd.get("op")
        error = ""
        try:
            if op == "open":
                page, error = open_page(cmd)
            elif op == "goto":
                if page is None:
                    error = "no page open"
                else:
                    error = goto_fast(page, cmd.get("url") or "about:blank")
            elif op == "click":
                if page is None:
                    error = "no page open"
                else:
                    x = float(cmd.get("x", 0))
                    y = float(cmd.get("y", 0))
                    page.mouse.click(x, y)
                    page.wait_for_timeout(55)
            elif op == "wheel":
                if page is None:
                    error = "no page open"
                else:
                    page.mouse.move(float(cmd.get("x", 0)), float(cmd.get("y", 0)))
                    page.mouse.wheel(0, float(cmd.get("dy", 0)))
                    page.wait_for_timeout(25)
            elif op == "type":
                if page is None:
                    error = "no page open"
                else:
                    page.keyboard.type(str(cmd.get("text", "")), delay=0)
                    page.wait_for_timeout(20)
            elif op == "key":
                if page is None:
                    error = "no page open"
                else:
                    page.keyboard.press(str(cmd.get("key", "Enter")))
                    page.wait_for_timeout(40)
            elif op in ("back", "forward", "reload"):
                if page is None:
                    error = "no page open"
                else:
                    try:
                        if op == "back":
                            page.go_back(wait_until="commit", timeout=NAV_TIMEOUT_MS)
                        elif op == "forward":
                            page.go_forward(wait_until="commit", timeout=NAV_TIMEOUT_MS)
                        else:
                            page.reload(wait_until="commit", timeout=NAV_TIMEOUT_MS)
                        page.wait_for_timeout(140)
                    except Exception as e:
                        error = "%s: %s" % (type(e).__name__, str(e)[:160])
            elif op == "close":
                close_all()
                page = None
                print(empty_reply, flush=True)
                continue
            elif op == "ping":
                try:
                    ensure_pw()
                except Exception as e:
                    error = str(e)
                print(json.dumps({"ok": not error, "error": error, "url": "", "title": "", "png": ""}), flush=True)
                continue
            else:
                error = "unknown op"
        except Exception as e:
            error = "%s: %s" % (type(e).__name__, str(e)[:160])
        print(json.dumps(make_reply(page, error)), flush=True)
    close_all()
    try:
        if pw is not None:
            pw.stop()
    except Exception:
        pass


if __name__ == "__main__":
    main()
