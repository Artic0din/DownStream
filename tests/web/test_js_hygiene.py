"""Static hygiene check: forbid dead top-level helpers under downstream/web/static/js/."""

from collections import Counter
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "downstream" / "web" / "static" / "js"
INDEX_HTML = ROOT / "downstream" / "web" / "static" / "index.html"
FRONTEND_SRC = ROOT / "frontend" / "src"
FRONTEND_INDEX = ROOT / "frontend" / "index.html"

TOP_LEVEL_FUNC = re.compile(r"^(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_$]*)\s*\(")
TOP_LEVEL_ARROW = re.compile(
    r"^(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*=>"
)
# shortcut: the name anywhere else (comment, string, property, local, own recursive call) counts as a use; parse the JS if that lets one through.
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_$]*\b")


def test_no_unused_top_level_js_helpers():
    assert JS_DIR.is_dir(), f"Missing JS directory: {JS_DIR}"
    js_files = sorted(JS_DIR.rglob("*.js"))
    sources = {p: p.read_text(encoding="utf8") for p in js_files}
    runtime_parts = list(sources.values())
    if INDEX_HTML.is_file():
        runtime_parts.append(INDEX_HTML.read_text(encoding="utf8"))
    if FRONTEND_SRC.is_dir():
        runtime_parts.extend(
            p.read_text(encoding="utf8")
            for p in sorted(FRONTEND_SRC.rglob("*"))
            if p.is_file()
            and p.suffix in {".ts", ".tsx", ".js", ".jsx", ".html"}
            and not p.name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
        )
    if FRONTEND_INDEX.is_file():
        runtime_parts.append(FRONTEND_INDEX.read_text(encoding="utf8"))
    runtime_text = "\n".join(runtime_parts)
    counts = Counter(IDENT.findall(runtime_text))

    unused: list[str] = []
    for path, text in sources.items():
        rel = path.relative_to(ROOT).as_posix()
        for lineno, line in enumerate(text.splitlines(), 1):
            match = TOP_LEVEL_FUNC.match(line) or TOP_LEVEL_ARROW.match(line)
            if match:
                name = match.group(1)
                if counts[name] <= 1:
                    unused.append(f"{rel}:{lineno} `{name}`")

    assert not unused, (
        "Remove dead top-level JS helpers (unreferenced in static/js, index.html, or frontend/src): "
        + ", ".join(unused)
    )
