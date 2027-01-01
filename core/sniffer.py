"""Sniff a URL with Playwright: wait until the page is ready, strip chrome, return clean Markdown."""

import re
import threading
import time
from typing import Callable, Optional
from urllib.parse import urlparse

import html2text
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from core.errors import PugError

# Navigation timeout (goto wait_until=load). Matches the previous 30s budget.
SNIFF_GOTO_TIMEOUT_MS = 30000
# After load, wait for network idle so late XHR/fetch docs can finish rendering.
SNIFF_NETWORKIDLE_TIMEOUT_MS = 10000
# If the page never goes idle (polling, websockets), keep whatever is already painted.
SNIFF_IDLE_FALLBACK_MS = 500
# If chrome stripping leaves this little text, keep the unstripped page instead.
SNIFF_NEARLY_EMPTY_CHARS = 40

# Chromium network errors -> what to tell the user
_NET_ERRORS = {
    "ERR_NAME_NOT_RESOLVED": "DNS lookup failed (unknown domain)",
    "ERR_CONNECTION_REFUSED": "connection refused",
    "ERR_CONNECTION_RESET": "connection reset",
    "ERR_CONNECTION_CLOSED": "connection closed (the host may not exist or dropped the connection)",
    "ERR_UNSAFE_PORT": "Chromium refuses to load that port",
    "ERR_CONNECTION_TIMED_OUT": "connection timed out",
    "ERR_ADDRESS_UNREACHABLE": "address unreachable",
    "ERR_INTERNET_DISCONNECTED": "no internet connection",
    "ERR_CERT_": "TLS certificate error",
    "ERR_SSL_": "TLS error",
}

_CONTENT_JS = """
() => {
  var el = document.querySelector('main') || document.querySelector('article') || document.body;
  return el ? el.innerHTML : (document.body ? document.body.innerHTML : '');
}
"""


def check_url(url: str) -> None:
    """Reject anything that isn't a full http(s) URL before starting a browser."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        hint = f" Did you mean https://{url}?" if not parsed.scheme and "." in url else ""
        raise PugError(f"Invalid URL: {url} (use a full http:// or https:// URL).{hint}")


def _translate_playwright_error(e: Exception, url: str) -> PugError:
    text = str(e)
    if "Executable doesn't exist" in text or "playwright install" in text:
        return PugError("Chromium isn't installed. Run: playwright install chromium")
    for code, meaning in _NET_ERRORS.items():
        if code in text:
            return PugError(f"Couldn't load {url}: {meaning}.")
    if "invalid URL" in text or "Cannot navigate to invalid URL" in text:
        return PugError(f"Invalid URL: {url}")
    if "Timeout" in text:
        return PugError(f"Timed out loading {url} (30s).")
    first_line = text.strip().splitlines()[0] if text.strip() else type(e).__name__
    first_line = first_line.replace("Page.goto: ", "")
    return PugError(f"Couldn't load {url}: {first_line}")


def _visible_text_len(html: str) -> int:
    """Rough character count of HTML with tags stripped; used to detect empty strip results."""
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return len(text)


def _remove_trash(page) -> None:
    """Remove nav, header, footer, sidebars, cookie banners, and script/style clutter."""
    selectors = [
        "nav", "header", "footer",
        "[role='navigation']", "[role='banner']", "[role='contentinfo']",
        "aside", "script", "style", "noscript", "iframe",
        ".nav", ".navbar", ".footer", ".sidebar",
        "#cookie-banner", "#cookie-consent", "#cookiebanner",
        ".cookie-banner", ".cookie-consent", ".cookie-notice",
        "[id*='cookie-banner']", "[class*='cookie-banner']",
        "#onetrust-banner-sdk", ".cc-window", ".cc-banner",
        "[aria-label='cookieconsent']",
    ]
    page.evaluate(
        """(selectors) => {
          selectors.forEach(sel => {
            try {
              document.querySelectorAll(sel).forEach(el => el.remove());
            } catch (e) {}
          });
        }""",
        selectors,
    )


def _page_html(page) -> str:
    return page.evaluate(_CONTENT_JS) or ""


def _wait_until_ready(page) -> None:
    """Wait for load (already done by goto) then networkidle; short pause if never idle."""
    try:
        page.wait_for_load_state("networkidle", timeout=SNIFF_NETWORKIDLE_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        page.wait_for_timeout(SNIFF_IDLE_FALLBACK_MS)


def _html_to_markdown(content: str) -> str:
    if not content or not content.strip():
        return ""
    h2t = html2text.HTML2Text()
    h2t.ignore_links = False
    h2t.ignore_images = False
    h2t.body_width = 0
    return h2t.handle(content).strip()


def _sniff_impl(url: str) -> str:
    """Do the actual Playwright fetch and HTML->Markdown conversion."""
    try:
        return _sniff_page(url)
    except PlaywrightError as e:
        raise _translate_playwright_error(e, url) from e


def _sniff_page(url: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            response = page.goto(url, wait_until="load", timeout=SNIFF_GOTO_TIMEOUT_MS)
            if response is not None and response.status >= 400:
                raise PugError(f"{url} returned {response.status}{' ' + response.status_text if response.status_text else ''}.")
            _wait_until_ready(page)
            unstripped = _page_html(page)
            _remove_trash(page)
            stripped = _page_html(page)
            # Prefer lean Markdown, but keep the original page if stripping wiped the docs.
            if _visible_text_len(stripped) < SNIFF_NEARLY_EMPTY_CHARS and _visible_text_len(unstripped) > _visible_text_len(stripped):
                content = unstripped
            else:
                content = stripped if stripped and stripped.strip() else unstripped
        finally:
            browser.close()

    return _html_to_markdown(content)


def sniff(
    url: str,
    *,
    progress_callback: Optional[Callable[[bool], None]] = None,
    show_progress_after_seconds: float = 5.0,
) -> str:
    """
    Sniff a URL: load with Playwright, strip nav/footer/trash, return clean Markdown.
    Raises PugError with a one-line message for bad URLs, network errors, HTTP errors, or missing Chromium.

    If the operation takes longer than show_progress_after_seconds, progress_callback
    is invoked (e.g. to show a progress bar). It receives (running: bool) and is
    called with (True) when progress should show and (False) when done.
    """
    check_url(url)
    result: Optional[str] = None
    error: Optional[Exception] = None

    def run():
        nonlocal result, error
        try:
            result = _sniff_impl(url)
        except Exception as e:
            error = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    start = time.monotonic()
    progress_shown = False

    while thread.is_alive():
        elapsed = time.monotonic() - start
        if elapsed >= show_progress_after_seconds and progress_callback and not progress_shown:
            progress_shown = True
            progress_callback(True)
        time.sleep(0.1)

    if progress_callback and progress_shown:
        progress_callback(False)

    thread.join()
    if error:
        raise error
    return result or ""
