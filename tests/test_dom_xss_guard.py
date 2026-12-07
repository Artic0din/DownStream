"""Enforce the DOM XSS invariant in README.md and SOURCERY.md across unshacklarr/static/js/*.js.

Every dynamic string from the server, Sonarr, a service, or the user must be rendered via DOM nodes and
textContent; innerHTML and insertAdjacentHTML are reserved for static icon markup written in code.

This is a lexical tripwire, not a JavaScript parser. It catches the spellings pinned in
test_guard_catches_known_bypasses; review against SOURCERY.md still covers the rest.
"""

from collections import Counter
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent.parent
JS_DIR = ROOT / "unshacklarr" / "static" / "js"

FORBIDDEN_SINKS = re.compile(
    r"\bouterHTML\b|\bdocument\s*\.\s*write(?:ln)?\b|\beval\b|\bFunction\s*\("
    r"""|\[\s*(["'`])(?:outerHTML|write|writeln|eval|Function)\1\s*\]"""
)
CONST_IDENT = r"[A-Z][A-Z0-9_]*"
CONST_EXPR = re.compile(
    rf"^(?:{CONST_IDENT}(?:\.[A-Za-z0-9_$]+|\[[^\]]+\])?)"
    rf"(?:\s*\|\|\s*{CONST_IDENT}(?:\.[A-Za-z0-9_$]+|\[[^\]]+\])?)*$"
)
CONST_TERNARY = re.compile(rf"^[^?]+\?\s*{CONST_IDENT}\s*:\s*{CONST_IDENT}$")
CONST_NAME = re.compile(rf"\b{CONST_IDENT}\b")

# Icon-only helper parameters audited in unshacklarr/static/js/, with how many writes use each.
# A new write that reuses one of these names changes the count and fails until it is audited too.
# core.js icon() puts className into markup, so every icon() caller must pass a string literal there.
AUDITED_HELPER_INTERPOLATIONS = {
    ("activity.js", "svg"): 1,
    ("activity.js", "icon"): 1,
    ("activity.js", "a.icon"): 1,
    ("core.js", "className"): 1,
    ("quality.js", "path"): 2,
}
AUDITED_HELPER_EXPRESSIONS = {
    ("activity.js", "path"): 1,
    ("cookies-cdm.js", "svg"): 1,
    ("settings-options.js", "label"): 1,  # restores the button's own serialized markup
}

ASSIGN = r"(?:[-+]|\?\?|\|\||&&)?=(?![=>])"
# Property writes, compound and logical assignment, object-literal keys and computed `["innerHTML"]` forms.
HTML_PROPERTY = re.compile(
    rf"""(?:\binnerHTML\b|(["'`])innerHTML\1\s*\]?)\s*(?:{ASSIGN}|:)"""
)
ICON_CALL = re.compile(r"(?<!function )\bicon\s*(?:(\.\s*(?:call|apply|bind)\b)|\()")
OPEN_PAREN = re.compile(r"(?:\b(if|while|switch|with)\s*)?\(")
# Destructuring patterns (declared or assigned) and single arrow parameters.
BINDING_PATTERN = re.compile(r"[{\[]([^;]*?)[}\]]\s*\)?\s*=(?![=>])|([\w$]+)\s*=>")
STATIC_NUMBER = re.compile(r"^[\d\s.*+/()-]+$")
INSERT_HTML = re.compile(
    r"""(?:\binsertAdjacentHTML\b|(["'`])insertAdjacentHTML\1\s*\])\s*\("""
)
TEMPLATE_HOLE = re.compile(r"\$\{([^}]+)\}")
REGEX_AFTER_WORD = re.compile(
    r"(?:^|[^\w$])(?:return|typeof|case|void|in|of|delete|throw)\s*$"
)
REGEX_AFTER_CHAR = set("(,=:[!&|?{};+-*%<>~^")


def _skip_literal(source: str, i: int) -> int:
    """Return the index just past the string or template literal starting at source[i]."""
    quote, i, n = source[i], i + 1, len(source)
    while i < n:
        if source[i] == "\\":
            i += 2
            continue
        if source[i] == quote:
            return i + 1
        i += 1
    return n


def _skip_regex(source: str, i: int) -> int:
    """Return the index just past the regex literal starting at source[i], or i + 1 if it never closes."""
    j, n, in_class = i + 1, len(source), False
    while j < n and source[j] != "\n":
        c = source[j]
        if c == "\\":
            j += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            return j + 1
        j += 1
    return i + 1


def _strip_js_comments(source: str) -> str:
    """Replace // and /* */ comments with spaces (keeping newlines) without touching strings or regexes."""
    out: list[str] = []
    i, n, prev = 0, len(source), ""
    while i < n:
        ch = source[i]
        if ch in ("'", '"', "`"):
            end = _skip_literal(source, i)
            out.append(source[i:end])
            i, prev = end, ch
        elif ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
        elif ch == "/" and i + 1 < n and source[i + 1] == "*":
            out.append("  ")
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
            if i + 1 < n:
                out.append("  ")
                i += 2
        elif ch == "/" and (
            prev in REGEX_AFTER_CHAR or REGEX_AFTER_WORD.search("".join(out[-16:]))
        ):
            end = _skip_regex(source, i)
            out.append(source[i:end])
            i, prev = end, "/"
        else:
            out.append(ch)
            if not ch.isspace():
                prev = ch
            i += 1
    return "".join(out)


def _read_expr(source: str, i: int, stops: str = ";,") -> tuple[str, int]:
    """Read one JS expression from source[i] up to a depth-0 stop character or closing bracket."""
    start, depth, n = i, 0, len(source)
    while i < n:
        ch = source[i]
        if ch in ("'", '"', "`"):
            i = _skip_literal(source, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif ch in stops and depth == 0:
            break
        i += 1
    return source[start:i].strip(), i


def _split_plus(expr: str) -> list[str]:
    """Split an expression on depth-0 `+`, leaving literals and brackets intact."""
    parts, depth, i, last = [], 0, 0, 0
    while i < len(expr):
        ch = expr[i]
        if ch in ("'", '"', "`"):
            i = _skip_literal(expr, i)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "+" and depth == 0:
            parts.append(expr[last:i])
            last = i + 1
        i += 1
    parts.append(expr[last:])
    return [p.strip() for p in parts]


def _html_writes(source: str):
    """Yield (offset, expression) for every innerHTML / insertAdjacentHTML write in source."""
    for match in HTML_PROPERTY.finditer(source):
        yield match.start(), _read_expr(source, match.end())[0]
    for match in INSERT_HTML.finditer(source):
        _, after_position = _read_expr(source, match.end())
        if after_position < len(source) and source[after_position] == ",":
            yield match.start(), _read_expr(source, after_position + 1)[0]
        else:
            yield match.start(), "<unreadable insertAdjacentHTML arguments>"


def _check_markup_expr(
    filename: str, expr: str, used: Counter, constants: set[str]
) -> str | None:
    """Return a problem description, or None when every part of expr is static icon markup."""

    def is_constant(code: str) -> bool:
        matches = CONST_EXPR.match(code) or CONST_TERNARY.match(code)
        return bool(matches) and set(CONST_NAME.findall(code)) <= constants

    bad: list[str] = []
    for part in _split_plus(expr):
        if not part:
            bad.append(part)
        elif part[0] in "'\"" and _skip_literal(part, 0) == len(part):
            continue
        elif part[0] == "`" and _skip_literal(part, 0) == len(part):
            for raw_hole in TEMPLATE_HOLE.findall(part[1:-1]):
                hole = raw_hole.strip()
                if (filename, hole) in AUDITED_HELPER_INTERPOLATIONS:
                    used[("hole", filename, hole)] += 1
                elif not is_constant(hole):
                    bad.append(f"${{{hole}}}")
        elif (filename, part) in AUDITED_HELPER_EXPRESSIONS:
            used[("expr", filename, part)] += 1
        elif not is_constant(part):
            bad.append(part)
    if bad:
        return f"dynamic markup {bad} in `{expr[:80]}`"
    return None


def _is_string_literal(code: str) -> bool:
    return code[:1] in ("'", '"') and _skip_literal(code, 0) == len(code)


def _is_static_value(rhs: str) -> bool:
    """A string, a template without holes, an object or array of those, or arithmetic on number literals."""
    if "${" in rhs:
        return False
    if rhs[:1] in ("'", '"', "`"):
        return _skip_literal(rhs, 0) == len(rhs)
    if (
        rhs[:1] == "{"
    ):  # arrays are mutable through push() and friends, so they never count
        without_strings, i = [], 0
        while i < len(rhs):
            if rhs[i] in ("'", '"', "`"):
                i = _skip_literal(rhs, i)
            else:
                without_strings.append(rhs[i])
                i += 1
        return set(re.sub(r"[\w$]+\s*:", "", "".join(without_strings))) <= set(
            "{},: \n\t"
        )
    return bool(STATIC_NUMBER.match(rhs.replace("Math.PI", "1")))


def _static_constants(sources: dict[str, str]) -> set[str]:
    """ALL_CAPS names assigned exactly once, to a static value, and never reused as a parameter or pattern."""
    everything = "\n".join(sources.values())
    shadowed: set[str] = set()
    for match in OPEN_PAREN.finditer(everything):
        params, end = _read_expr(everything, match.end(), stops="")
        if not match.group(1) and re.match(r"\)\s*(?:=>|\{)", everything[end:]):
            shadowed.update(CONST_NAME.findall(params))
    for match in BINDING_PATTERN.finditer(everything):
        shadowed.update(CONST_NAME.findall(match.group(1) or match.group(2)))
    names = set()
    for name in set(CONST_NAME.findall(everything)) - shadowed:
        writes = [
            _read_expr(everything, m.end())[0]
            for m in re.finditer(
                rf"\b{name}\s*(?:\[[^\]]*\]|\.[\w$]+)?\s*{ASSIGN}", everything
            )
        ]
        if len(writes) == 1 and _is_static_value(writes[0]):
            names.add(name)
    return names


def _icon_class_violations(source: str) -> list[tuple[int, str]]:
    """(offset, argument) for every icon() call whose className argument is not a string literal."""
    found = []
    for match in ICON_CALL.finditer(source):
        if match.group(1):
            found.append((match.start(), "icon passed or called indirectly"))
            continue
        first, end = _read_expr(source, match.end())
        if first.startswith("..."):
            found.append((match.start(), first))
        if end < len(source) and source[end] == ",":
            class_name = _read_expr(source, end + 1)[0]
            if not _is_string_literal(class_name):
                found.append((match.start(), class_name))
    return found


def test_no_forbidden_dom_or_eval_sinks():
    violations: list[str] = []
    for path in sorted(JS_DIR.glob("*.js")):
        cleaned = _strip_js_comments(path.read_text(encoding="utf8"))
        for match in FORBIDDEN_SINKS.finditer(cleaned):
            lineno = cleaned.count("\n", 0, match.start()) + 1
            violations.append(f"{path.name}:{lineno} `{match.group(0).strip()}`")
    assert not violations, (
        "Avoid outerHTML, document.write, eval, and Function in browser scripts: "
        + ", ".join(violations)
    )


def test_innerhtml_and_insertadjacenthtml_are_static_icons_only():
    sources = {
        p.name: _strip_js_comments(p.read_text(encoding="utf8"))
        for p in sorted(JS_DIR.glob("*.js"))
    }
    constants = _static_constants(sources)
    violations: list[str] = []
    used: Counter = Counter()
    for filename, cleaned in sources.items():
        for offset, expr in _html_writes(cleaned):
            lineno = cleaned.count("\n", 0, offset) + 1
            problem = _check_markup_expr(filename, expr, used, constants)
            if problem:
                violations.append(f"{filename}:{lineno}: {problem}")
        for offset, class_name in _icon_class_violations(cleaned):
            lineno = cleaned.count("\n", 0, offset) + 1
            violations.append(
                f"{filename}:{lineno}: icon() className must be a string literal, found `{class_name}`"
            )
    expected = Counter(
        {("hole", f, h): c for (f, h), c in AUDITED_HELPER_INTERPOLATIONS.items()}
    )
    expected.update(
        {("expr", f, e): c for (f, e), c in AUDITED_HELPER_EXPRESSIONS.items()}
    )
    if used != expected:
        violations.append(
            f"audited helper uses changed: expected {dict(expected)}, found {dict(used)}"
        )
    assert not violations, (
        "Build DOM nodes with el() and textContent instead of passing dynamic data into "
        "innerHTML/insertAdjacentHTML (see README.md#security and SOURCERY.md):\n"
        + "\n".join(violations)
    )


def _violations_for(snippet: str) -> list[str]:
    cleaned = _strip_js_comments(snippet)
    constants, used = _static_constants({"x.js": cleaned}), Counter()
    found = [
        p
        for _, e in _html_writes(cleaned)
        if (p := _check_markup_expr("x.js", e, used, constants))
    ]
    found += [c for _, c in _icon_class_violations(cleaned)]
    return found + [m.group(0) for m in FORBIDDEN_SINKS.finditer(cleaned)]


def test_guard_catches_known_bypasses():
    for snippet in (
        'node.innerHTML = "<span>" + title + "</span>";',
        'node.innerHTML =\n  "<span>" +\n  title;',
        "node.insertAdjacentHTML(pos, `<b>${title}</b>`);",
        'node.insertAdjacentHTML("beforeend", "<b>" + title);',
        "node.innerHTML += title;",
        'node["innerHTML"] = title;',
        "const run = Function(source);",
        "eval?.(source);",
        "const e = eval;",
        "document.writeln(source);",
        'document["write"](source);',
        "const re = /^https?:\\/\\//; node.innerHTML = title;",
        "const re = /['\"]/; const s = '/*'; node.innerHTML = title; const t = '*/';",
        "node.innerHTML ??= title;",
        "node.innerHTML ||= title;",
        "let TITLE = data.title; node.innerHTML = TITLE;",
        "const ICONS = {}; ICONS.x = data.title; node.innerHTML = ICONS.x;",
        "const ICONS = {}; ICONS.x ??= data.title; node.innerHTML = ICONS.x;",
        "const MARKUP = '<b>' + item.title + '</b>'; node.innerHTML = MARKUP;",
        "const HTML = `<b>${item.title}</b>`; node.innerHTML = HTML;",
        "const LABELS = { name: item.title }; node.innerHTML = `<b>${LABELS.name}</b>`;",
        "const ICON = '<svg/>'; function show(node, ICON) { node.innerHTML = ICON; }",
        "const ICON = '<svg/>'; const { ICON: X = '' } = item; node.innerHTML = X;",
        "const { ICON = '' } = item; node.innerHTML = ICON;",
        'node.append(icon("check", item.title));',
        "node.append(icon(...item.args));",
        'node.append(icon.call(null, "check", item.title));',
        "const BITS = ['<svg>']; BITS.push(item.title); node.innerHTML = BITS[1];",
        "const ICON = '<i/>'; function show(node, ICON, size = Math.max(1, 2)) { node.innerHTML = ICON; }",
        "let ICON = '<svg/>'; ({ ICON } = item); node.innerHTML = ICON;",
        "const ICON = '<svg/>'; items.forEach((ICON) => { node.innerHTML = ICON; });",
    ):
        assert _violations_for(snippet), snippet
    for snippet in (
        "node.innerHTML = '<svg></svg>';",
        "const ICONS = {x: '<path/>'}; node.innerHTML = `<svg>${ICONS.x}</svg>`;",
        "const half = total / 2; // node.innerHTML = title",
        'const RING = 2 * Math.PI * 15; node.innerHTML = `<i r="${RING}"></i>`;',
        'node.append(icon("check", "inl"));',
        "const A = '<a/>', B = '<b/>'; node.innerHTML = on ? A : B;",
    ):
        assert not _violations_for(snippet), snippet
