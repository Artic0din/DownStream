"""Static hygiene check: forbid unused CSS class selectors under frontend/src/."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / "downstream" / "web" / "static" / "css"
STATIC = ROOT / "downstream" / "web" / "static"
FRONTEND_SRC = ROOT / "frontend" / "src"
FRONTEND_INDEX = ROOT / "frontend" / "index.html"

# `.foo.bar` yields both names; digits after a dot (1.4) stay out because the name must start with a letter.
CLASS_SELECTOR = re.compile(r"\.([A-Za-z_][A-Za-z0-9_-]*)")
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_-]*\b")
# `… st-${…}` builders: any class starting with that prefix counts as used.
DYNAMIC_PREFIX = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*-)\$\{")


def _css_files() -> list[Path]:
    files = list(sorted(CSS_DIR.rglob("*.css"))) if CSS_DIR.is_dir() else []
    if FRONTEND_SRC.is_dir():
        files.extend(sorted(FRONTEND_SRC.rglob("*.css")))
    return files


def test_no_orphan_css_classes():
    assert not CSS_DIR.exists(), f"Legacy static/css directory should be removed: {CSS_DIR}"
    css_files = _css_files()
    assert css_files, "Missing CSS files under frontend/src"
    css_classes: dict[str, str] = {}
    for path in css_files:
        text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf8"), flags=re.S)
        rel = path.relative_to(ROOT).as_posix()
        # An asset extension in url(...) is not a selector.
        for name in CLASS_SELECTOR.findall(re.sub(r"url\([^)]*\)", "", text)):
            css_classes.setdefault(name, rel)

    runtime_parts = [p.read_text(encoding="utf8") for p in sorted(STATIC.rglob("*")) if p.suffix in {".js", ".html"}]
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
    runtime = "\n".join(runtime_parts)
    # shortcut: a name anywhere in JS/TS/TSX/HTML (comment, string, property) counts as a use;
    # a hyphenated `${…}` prefix anywhere counts as a dynamic class builder. Parse the CSS/JS if either lets one through.
    refs = set(IDENT.findall(runtime))
    dynamic_prefixes = set(DYNAMIC_PREFIX.findall(runtime))

    orphans = sorted(
        f"{css_classes[name]} `.{name}`"
        for name in css_classes
        if name not in refs and not any(name.startswith(prefix) for prefix in dynamic_prefixes)
    )
    assert not orphans, (
        "Remove unused CSS class selectors (unreferenced in static JS/HTML or frontend/src): " + ", ".join(orphans)
    )


def test_no_css_at_import_waterfalls():
    css_files = _css_files()
    assert css_files, "Missing CSS files under frontend/src"
    imports = []
    for path in css_files:
        text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf8"), flags=re.S)
        if re.search(r"@import\b", text, flags=re.I):
            imports.append(path.relative_to(ROOT).as_posix())
    assert not imports, "Avoid unversioned CSS @import waterfalls (declare versioned deps explicitly): " + ", ".join(
        imports
    )
