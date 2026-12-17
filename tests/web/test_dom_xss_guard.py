"""Guard browser scripts and HTTP responses against DOM XSS and weak CSP headers."""

import asyncio
import re
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from downstream.web import web

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "downstream" / "web" / "static" / "js"
FRONTEND_SRC = ROOT / "frontend" / "src"
FRONTEND_INDEX = ROOT / "frontend" / "index.html"
FORBIDDEN_SINKS = re.compile(r"\b(?:document\.write|eval\s*\(|new\s+Function\s*\()")
FRONTEND_HTML_SINKS = re.compile(r"\b(?:dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML)\b")
INLINE_STYLE_ATTR_RE = re.compile(
    r"""(?:<[a-z](?:[^<>={}]|=(?!>)|=>|\{[^}]*\})*\sstyle\s*=\s*(?:["']|\{|[^\s>"'=]+)|<style\b|setAttribute(?:NS)?\s*\([^)]*['"`]style['"`]|\.cssText\b)""",
    re.IGNORECASE,
)
IMPORTMAP_RE = re.compile(r'<script[^>]*type=["\']importmap["\']', re.IGNORECASE)
INLINE_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)
EXTERNAL_LINK_RE = re.compile(r'<a\b[^>]*\btarget="_blank"[^>]*>', re.DOTALL)


def _frontend_script_files() -> list[Path]:
    if not FRONTEND_SRC.is_dir():
        return []
    return [
        p
        for p in sorted(FRONTEND_SRC.rglob("*"))
        if (
            p.is_file()
            and p.suffix in {".ts", ".tsx", ".js", ".jsx"}
            and not p.name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
        )
    ]


def _parse_csp(header: str) -> dict[str, list[str]]:
    directives: dict[str, list[str]] = {}
    for part in header.split(";"):
        tokens = part.strip().split()
        if not tokens:
            continue
        directives[tokens[0].lower()] = tokens[1:]
    return directives


def test_no_eval_or_document_write_sinks():
    assert not JS_DIR.exists(), f"Legacy JS directory should be removed: {JS_DIR}"
    frontend_files = _frontend_script_files()
    assert frontend_files, f"Expected frontend TS/TSX files under {FRONTEND_SRC}"
    violations: list[str] = []
    for path in frontend_files:
        text = path.read_text(encoding="utf8")
        rel = path.relative_to(ROOT).as_posix()
        for match in FORBIDDEN_SINKS.finditer(text):
            lineno = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel}:{lineno} `{match.group(0).strip()}`")
        for match in FRONTEND_HTML_SINKS.finditer(text):
            lineno = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel}:{lineno} `{match.group(0).strip()}`")
        assert "javascript:" not in text.lower(), f"Forbidden javascript: URI in {rel}"
    assert not violations, "Avoid unsafe DOM/eval sinks in browser scripts: " + ", ".join(violations)


def test_no_inline_style_attributes_or_css_text_in_frontend():
    violations: list[str] = []
    targets = [FRONTEND_INDEX, *_frontend_script_files()]
    for path in targets:
        text = path.read_text(encoding="utf8")
        rel = path.relative_to(ROOT).as_posix()
        for match in INLINE_STYLE_ATTR_RE.finditer(text):
            lineno = text.count("\n", 0, match.start()) + 1
            violations.append(f"{rel}:{lineno} `{match.group(0).strip()}`")
    assert not violations, "Inline style attributes and cssText violate style-src-attr 'none': " + ", ".join(violations)
    # Guard self-checks: catch JSX arrow-prop style=, unquoted style=, <style>, setAttributeNS, cssText; allow data-style=.
    assert INLINE_STYLE_ATTR_RE.search("<button onClick={() => f()} style={{ color: 'red' }}>")
    assert INLINE_STYLE_ATTR_RE.search("<div style=color:red>")
    assert INLINE_STYLE_ATTR_RE.search("<style>body{}</style>")
    assert INLINE_STYLE_ATTR_RE.search("el.setAttributeNS(null, 'style', 'color:red')")
    assert INLINE_STYLE_ATTR_RE.search("el.style.cssText = 'color:red'")
    assert not INLINE_STYLE_ATTR_RE.search('<div data-style="compact"></div>')


def test_security_headers_enforce_strict_csp():
    csp = web.SECURITY_HEADERS.get("Content-Security-Policy", "")
    directives = _parse_csp(csp)

    assert directives.get("default-src") == ["'self'"]
    assert directives.get("script-src") == ["'self'"]
    assert "'unsafe-inline'" not in directives.get("script-src", [])
    assert "'unsafe-eval'" not in directives.get("script-src", [])
    assert directives.get("style-src") == ["'self'"]
    assert "'unsafe-inline'" not in directives.get("style-src", [])
    assert "*" not in directives["style-src"]
    assert directives.get("style-src-elem") == ["'self'"]
    assert directives.get("style-src-attr") == ["'none'"]
    assert directives.get("connect-src") == ["'self'"]
    assert directives.get("img-src") and "'self'" in directives["img-src"]
    assert "https:" in directives["img-src"]
    assert "*" not in directives["img-src"]
    assert directives.get("frame-ancestors") == ["'none'"]
    assert directives.get("object-src") == ["'none'"]
    assert directives.get("base-uri") == ["'self'"]
    assert directives.get("form-action") == ["'self'"]


def test_index_response_enforces_strict_script_csp_without_inline_scripts():
    async def fetch() -> tuple[str, str, str]:
        async with TestClient(TestServer(web.build_app())) as client:
            page_resp = await client.get("/")
            page_body = await page_resp.text()
            page_csp = page_resp.headers.get("Content-Security-Policy", "")
            manifest_resp = await client.get("/manifest.webmanifest")
            manifest_csp = manifest_resp.headers.get("Content-Security-Policy", "")
            return page_body, page_csp, manifest_csp

    html, page_csp, manifest_csp = asyncio.run(fetch())

    assert IMPORTMAP_RE.search(html) is None, "Legacy inline importmap must be removed from Vite index response"

    inline_scripts = [
        (attrs, body)
        for attrs, body in INLINE_SCRIPT_RE.findall(html)
        if not re.search(r"\bsrc\s*=", attrs, re.IGNORECASE)
    ]
    assert len(inline_scripts) == 0, f"Expected zero inline scripts in index response, found {len(inline_scripts)}"

    page_directives = _parse_csp(page_csp)
    assert page_directives.get("default-src") == ["'self'"]
    assert page_directives.get("script-src") == ["'self'"]
    assert "'unsafe-inline'" not in page_directives.get("script-src", [])
    assert "'unsafe-eval'" not in page_directives.get("script-src", [])
    assert page_directives.get("style-src") == ["'self'"]
    assert "'unsafe-inline'" not in page_directives.get("style-src", [])
    assert page_directives.get("style-src-elem") == ["'self'"]
    assert page_directives.get("style-src-attr") == ["'none'"]
    assert page_directives.get("connect-src") == ["'self'"]
    assert page_directives.get("img-src") and "'self'" in page_directives["img-src"]
    assert "https:" in page_directives["img-src"]
    assert page_directives.get("frame-ancestors") == ["'none'"]
    assert page_directives.get("object-src") == ["'none'"]
    assert page_directives.get("base-uri") == ["'self'"]
    assert page_directives.get("form-action") == ["'self'"]

    manifest_directives = _parse_csp(manifest_csp)
    assert manifest_directives.get("script-src") == ["'self'"]


def test_known_dynamic_sinks_are_escaped_and_external_links_guard_scheme():
    format_ts = (FRONTEND_SRC / "ui" / "format.ts").read_text(encoding="utf8")
    assert re.search(r"SAFE_EXTERNAL_URL_RE\s*=\s*/\^https\?:\\?/\\?/", format_ts), (
        "safeExternalUrl must restrict URLs to http:// or https://"
    )
    activation_match = re.search(r"export function activation\b.*?\n\}", format_ts, re.DOTALL)
    assert activation_match is not None and re.search(r"https\?:\\?/\\?/", activation_match.group(0)), (
        "activation() must restrict extracted URLs to http:// or https://"
    )

    series_helpers = (FRONTEND_SRC / "features" / "series" / "seriesHelpers.ts").read_text(encoding="utf8")
    sonarr_page_match = re.search(r"export function sonarrPageUrl\b.*?\n\}", series_helpers, re.DOTALL)
    assert sonarr_page_match is not None
    sonarr_page_body = sonarr_page_match.group(0)
    assert "safeExternalUrl(" in sonarr_page_body, "sonarrPageUrl must validate scheme via safeExternalUrl()"
    assert "encodeURIComponent(s.titleSlug)" in sonarr_page_body, "sonarrPageUrl must URL-encode titleSlug"

    for path in _frontend_script_files():
        text = path.read_text(encoding="utf8")
        rel = path.relative_to(ROOT).as_posix()
        assert "javascript:" not in text.lower(), f"Forbidden javascript: URI in {rel}"
        for match in EXTERNAL_LINK_RE.finditer(text):
            tag = match.group(0)
            href_str = re.search(r'href="([^"]+)"', tag)
            if href_str:
                href = href_str.group(1)
                assert href.startswith(("https://", "http://")), (
                    f"External link href in {rel} must enforce http(s) scheme: {href}"
                )
                continue
            href_expr = re.search(r"href=\{([^}]+)\}", tag)
            assert href_expr is not None, f"External link without href in {rel}: {tag}"
            var_name = href_expr.group(1).strip()
            lineno = text.count("\n", 0, match.start())
            preceding = "\n".join(text.splitlines()[max(0, lineno - 140) : lineno + 1])
            assert re.search(
                rf"\bconst\s+{re.escape(var_name)}\s*=\s*(?:safeExternalUrl|sonarrPageUrl)\(",
                preceding,
            ), f"External link href={{{var_name}}} in {rel} must come from safeExternalUrl() or sonarrPageUrl()"
