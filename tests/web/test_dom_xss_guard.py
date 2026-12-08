"""Guard browser scripts in the Shelf UI against eval/Function/document.write sinks."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "downstream" / "web" / "static" / "js"
FORBIDDEN_SINKS = re.compile(r"\b(?:document\.write|eval\s*\(|new\s+Function\s*\()")


def test_no_eval_or_document_write_sinks():
    assert JS_DIR.is_dir(), f"Missing JS directory: {JS_DIR}"
    violations: list[str] = []
    for path in sorted(JS_DIR.glob("*.js")):
        text = path.read_text(encoding="utf8")
        for match in FORBIDDEN_SINKS.finditer(text):
            lineno = text.count("\n", 0, match.start()) + 1
            violations.append(f"{path.name}:{lineno} `{match.group(0).strip()}`")
    assert not violations, "Avoid document.write, eval, and new Function in browser scripts: " + ", ".join(violations)
