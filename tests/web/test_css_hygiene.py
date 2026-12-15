"""Static hygiene check: forbid unused CSS class selectors under downstream/web/static/css/."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / "downstream" / "web" / "static" / "css"
STATIC = ROOT / "downstream" / "web" / "static"

# `.foo.bar` yields both names; digits after a dot (1.4) stay out because the name must start with a letter.
CLASS_SELECTOR = re.compile(r"\.([A-Za-z_][A-Za-z0-9_-]*)")
IDENT = re.compile(r"\b[A-Za-z_][A-Za-z0-9_-]*\b")
# `… st-${…}` builders: any class starting with that prefix counts as used.
DYNAMIC_PREFIX = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*-)\$\{")


def test_no_orphan_css_classes():
    assert CSS_DIR.is_dir(), f"Missing CSS directory: {CSS_DIR}"
    css_classes: dict[str, str] = {}
    for path in sorted(CSS_DIR.rglob("*.css")):
        text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf8"), flags=re.S)
        rel = path.relative_to(ROOT).as_posix()
        for name in CLASS_SELECTOR.findall(text):
            css_classes.setdefault(name, rel)

    runtime_parts = [p.read_text(encoding="utf8") for p in sorted(STATIC.rglob("*")) if p.suffix in {".js", ".html"}]
    runtime = "\n".join(runtime_parts)
    # shortcut: a name anywhere in JS/HTML (comment, string, property) counts as a use;
    # a hyphenated `${…}` prefix anywhere counts as a dynamic class builder. Parse the CSS/JS if either lets one through.
    refs = set(IDENT.findall(runtime))
    dynamic_prefixes = set(DYNAMIC_PREFIX.findall(runtime))

    orphans = sorted(
        f"{css_classes[name]} `.{name}`"
        for name in css_classes
        if name not in refs and not any(name.startswith(prefix) for prefix in dynamic_prefixes)
    )
    assert not orphans, "Remove unused CSS class selectors (unreferenced in static JS/HTML): " + ", ".join(orphans)


def test_no_css_at_import_waterfalls():
    assert CSS_DIR.is_dir(), f"Missing CSS directory: {CSS_DIR}"
    imports = []
    for path in sorted(CSS_DIR.rglob("*.css")):
        text = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf8"), flags=re.S)
        if re.search(r"@import\b", text, flags=re.I):
            imports.append(path.relative_to(ROOT).as_posix())
    assert not imports, "Avoid unversioned CSS @import waterfalls (declare versioned deps in app.js): " + ", ".join(
        imports
    )
