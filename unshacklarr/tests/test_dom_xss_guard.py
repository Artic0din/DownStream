"""Guard browser scripts in the Shelf UI against eval/Function/document.write sinks."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JS_DIR = ROOT / "unshacklarr" / "static" / "js"
FORBIDDEN_SINKS = re.compile(r"\b(?:document\.write|eval\s*\(|new\s+Function\s*\()")


def test_no_eval_or_document_write_sinks():
    violations: list[str] = []
    for path in sorted(JS_DIR.glob("*.js")):
        text = path.read_text(encoding="utf8")
        for match in FORBIDDEN_SINKS.finditer(text):
            lineno = text.count("\n", 0, match.start()) + 1
            violations.append(f"{path.name}:{lineno} `{match.group(0).strip()}`")
    assert not violations, (
        "Avoid document.write, eval, and new Function in browser scripts: "
        + ", ".join(violations)
    )
