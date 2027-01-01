"""Sniff quality: local HTML fixtures for chrome stripping and Playwright readiness.

These tests launch Chromium against a local HTTP server. They need no internet and
no Anthropic key. They skip when Chromium is not installed (CI does not install it).
"""

import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from core.sniffer import sniff

FIXTURES = Path(__file__).parent / "fixtures"


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            browser.close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_available(), reason="Chromium isn't installed")


class _DocsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/chrome":
            body = (FIXTURES / "sniff_docs_chrome.html").read_bytes()
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/header-only":
            body = (FIXTURES / "sniff_header_only.html").read_bytes()
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path == "/delayed":
            html = """<!DOCTYPE html><html><body><main id="docs">loading widgets</main>
<script>
fetch('/late-content').then(r => r.text()).then(t => { document.getElementById('docs').innerHTML = t; });
</script></body></html>"""
            self._send(200, html.encode(), "text/html; charset=utf-8")
            return
        if path == "/late-content":
            time.sleep(0.8)
            self._send(200, b"<h1>Late API</h1><p>GET /widgets/late</p>", "text/html; charset=utf-8")
            return
        if path == "/never-idle":
            html = """<!DOCTYPE html><html><body><main><h1>Poll API</h1><p>GET /poll</p></main>
<script>setInterval(() => fetch('/ping'), 120);</script></body></html>"""
            self._send(200, html.encode(), "text/html; charset=utf-8")
            return
        if path == "/ping":
            self._send(200, b"pong", "text/plain")
            return
        self._send(404, b"missing", "text/plain")

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def docs_server():
    srv = HTTPServer(("127.0.0.1", 0), _DocsHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_sniff_strips_site_chrome(docs_server):
    md = sniff(f"{docs_server}/chrome")
    assert "GET /widgets" in md
    assert "POST /widgets" in md
    for junk in (
        "SITE HEADER DO NOT CHEW",
        "NAV LINKS DO NOT CHEW",
        "SIDEBAR DO NOT CHEW",
        "Accept cookies DO NOT CHEW",
        "FOOTER DO NOT CHEW",
        "do-not-chew",
        "secret-style",
        "NOSCRIPT DO NOT CHEW",
    ):
        assert junk not in md


def test_sniff_falls_back_when_strip_empties_page(docs_server):
    md = sniff(f"{docs_server}/header-only")
    assert "GET /only-in-header" in md


def test_sniff_waits_for_late_fetch(docs_server):
    md = sniff(f"{docs_server}/delayed")
    assert "GET /widgets/late" in md
    assert "loading widgets" not in md


def test_sniff_falls_back_when_page_never_idles(docs_server):
    start = time.monotonic()
    md = sniff(f"{docs_server}/never-idle")
    elapsed = time.monotonic() - start
    assert "GET /poll" in md
    # networkidle timeout (10s) + short fallback; must not hang on a 30s goto budget
    assert elapsed < 20
