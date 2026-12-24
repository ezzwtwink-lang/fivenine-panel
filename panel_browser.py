#!/usr/bin/env python3
# panel_browser.py — headless Firefox backend for the panel's Browser tab.
# Reads one JSON command per line from stdin, writes one JSON reply per line to stdout:
#   {"op":"open","url":"https://yandex.ru/","profile":"...","cookies":[{"name":..,"value":..,"domain":..,"path":"/"}]}
#   {"op":"goto","url":"..."} {"op":"click","x":10,"y":20} {"op":"wheel","x":10,"y":20,"dy":120}
#   {"op":"type","text":"..."} {"op":"key","key":"Enter"} {"op":"back"} {"op":"forward"} {"op":"reload"} {"op":"close"}
# Reply: {"ok":true,"url":"...","title":"...","png":"<base64 jpeg>"}
#
# Latency notes (why it used to feel laggy):
#  - every op used to pay: action wait + full screenshot + page.title() + JPEG base64; now title is read only on
#    navigation ops, waits are minimal, JPEG quality is lower and the reply is streamed as soon as it is taken;
#  - wheel events used to be dropped while a reply was pending; now the panel sends them fire-and-forget and this
#    side coalesces every wheel that arrived while the previous frame was being rendered into ONE scroll + ONE shot;
#  - Firefox pre-warm called a function that did not exist, so the first open paid the full cold start; fixed.
import base64
import json
import os
import queue
import sys
import threading
from collections import OrderedDict

from playwright.sync_api import sync_playwright

VIEW_W, VIEW_H = 1024, 640
JPEG_QUALITY = 58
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
    # less work per frame: nothing animates invisibly in headless mode
    "gfx.webrender.software": True,
    "layers.acceleration.disabled": True,
    "browser.cache.memory.capacity": 65536,
}


def main():
    pw = None
    # profile key -> {"browser": Browser|None, "ctx": BrowserContext, "page": Page}
    cache = OrderedDict()
    warm = {"browser": None}  # pre-launched default browser, adopted by the first profile-less open
    queued = []  # list used as a small front-queue: commands that arrived while a wheel was coalescing
    inbox = queue.Queue()
    _EOF = object()
    empty_reply = json.dumps({"ok": True, "url": "", "title": "", "png": "", "error": ""})

    def reader():
        # Windows cannot select() on a pipe, so a daemon thread owns stdin and feeds the queue.
        # That is also what lets the wheel handler see everything that piled up while a frame rendered.
        try:
            for ln in sys.stdin:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    inbox.put(json.loads(ln))
                except Exception as e:
                    inbox.put({"_bad": str(e)})
        except Exception as e:
            inbox.put({"_reader_error": "%s: %s" % (type(e).__name__, e)})
        finally:
            inbox.put(_EOF)

    threading.Thread(target=reader, daemon=True).start()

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
            try:
                if slot["page"] is not None and not slot["page"].is_closed():
                    page = slot["page"]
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
                if warm["browser"] is not None and warm["browser"].is_connected():
                    browser = warm["browser"]
                    warm["browser"] = None
                else:
                    browser = pw.firefox.launch(headless=True, firefox_user_prefs=FIREFOX_PREFS)
                slot["browser"] = browser
                ctx = browser.new_context(viewport={"width": VIEW_W, "height": VIEW_H})
            try:
                slot["ctx"] = ctx
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.set_default_timeout(NAV_TIMEOUT_MS)
                page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
                slot["page"] = page
                cache[key] = slot
            except Exception:
                close_slot(slot)
                raise
        page = slot["page"]
        ctx = slot["ctx"]
        cookie_error = ""
        cookies = []
        for c in cmd.get("cookies") or []:
            if not isinstance(c, dict):
                cookie_error = "cookies: entry must be an object"
                continue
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
            page.wait_for_timeout(90)
        except Exception:
            pass
        return ""

    def make_reply(page, error, want_title=False):
        if page is None:
            return {"ok": False, "error": error or "no page", "url": "", "title": "", "png": ""}
        try:
            jpeg = page.screenshot(type="jpeg", quality=JPEG_QUALITY, full_page=False, timeout=5000)
        except Exception as e:
            jpeg = b""
            error = error or ("shot: %s" % e)
        try:
            url = page.url
        except Exception:
            url = ""
        title = ""
        if want_title:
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

    def reply(obj):
        try:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, OSError):
            close_all()
            raise SystemExit(0)

    def drain_available():
        """Every command already sitting in the queue (non-blocking)."""
        out = []
        while True:
            try:
                nxt = inbox.get_nowait()
            except queue.Empty:
                break
            out.append(nxt)
            if nxt is None:
                break
        return out

    page = None
    # pre-warm: start the Playwright driver AND pay the cold Firefox start now, while the user is still
    # clicking around the panel. A throwaway browser warms the binary + profile cache for the real launch.
    try:
        ensure_pw()
        try:
            # kept alive and adopted by the first profile-less open, so that open skips the browser launch
            warm["browser"] = pw.firefox.launch(headless=True, firefox_user_prefs=FIREFOX_PREFS)
        except Exception:
            pass
    except Exception:
        pass

    while True:
        if queued:
            cmd = queued.pop(0)
        else:
            cmd = inbox.get()
        if cmd is _EOF:
            break
        if not isinstance(cmd, dict):
            reply({"ok": False, "error": "command must be a JSON object"})
            continue
        if "_reader_error" in cmd:
            reply({"ok": False, "error": "stdin: %s" % cmd["_reader_error"]})
            continue
        if "_bad" in cmd:
            reply({"ok": False, "error": "bad json: %s" % cmd["_bad"]})
            continue
        op = cmd.get("op")
        error = ""
        want_title = False
        try:
            if op == "open":
                previous_page = page
                page = None
                try:
                    page, error = open_page(cmd)
                except Exception:
                    page = previous_page
                    raise
                want_title = True
            elif op == "goto":
                if page is None:
                    error = "no page open"
                else:
                    error = goto_fast(page, cmd.get("url") or "about:blank")
                    want_title = True
            elif op == "click":
                if page is None:
                    error = "no page open"
                else:
                    page.mouse.click(float(cmd.get("x", 0)), float(cmd.get("y", 0)))
                    page.wait_for_timeout(20)
            elif op == "wheel":
                if page is None:
                    error = "no page open"
                else:
                    # coalesce: every wheel that queued up while the last frame was rendering goes out as one scroll
                    x = float(cmd.get("x", 0))
                    y = float(cmd.get("y", 0))
                    dy = float(cmd.get("dy", 0))
                    for nxt in drain_available():
                        if nxt is _EOF or not isinstance(nxt, dict) or "_bad" in nxt:
                            queued.append(nxt)
                            break
                        elif nxt.get("op") == "wheel":
                            dy += float(nxt.get("dy", 0))
                            x = float(nxt.get("x", x))
                            y = float(nxt.get("y", y))
                        else:
                            queued.append(nxt)
                    if abs(dy) > 0.01:
                        page.mouse.move(x, y)
                        page.mouse.wheel(0, dy)
                        page.wait_for_timeout(8)
            elif op == "type":
                if page is None:
                    error = "no page open"
                else:
                    page.keyboard.type(str(cmd.get("text", "")), delay=0)
            elif op == "key":
                if page is None:
                    error = "no page open"
                else:
                    page.keyboard.press(str(cmd.get("key", "Enter")))
                    page.wait_for_timeout(15)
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
                        page.wait_for_timeout(90)
                        want_title = True
                    except Exception as e:
                        error = "%s: %s" % (type(e).__name__, str(e)[:160])
            elif op == "close":
                close_all()
                page = None
                reply(json.loads(empty_reply))
                continue
            elif op == "ping":
                try:
                    ensure_pw()
                except Exception as e:
                    error = str(e)
                reply({"ok": not error, "error": error, "url": "", "title": "", "png": ""})
                continue
            else:
                error = "unknown op"
        except Exception as e:
            error = "%s: %s" % (type(e).__name__, str(e)[:160])
        reply(make_reply(page, error, want_title))

    if warm["browser"] is not None:
        try:
            warm["browser"].close()
        except Exception:
            pass
    close_all()
    try:
        if pw is not None:
            pw.stop()
    except Exception:
        pass


if __name__ == "__main__":
    main()
