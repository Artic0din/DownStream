"""Source-level conventions every adapter follows, checked without importing the adapter."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from service_helpers import SCHEDULER_SIGN_IN_WORDS

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT = REPO_ROOT / "downstream" / "services"
TAGS = sorted(path.parent.name for path in ROOT.glob("*/__init__.py") if not path.parent.name.startswith("_"))
PROVIDER_HTTP_CALLS = {
    "request",
    "poll_request",
    "raise_if_outage",
    "classify_error",
    "provider_request",
    "load_manifest",
    "manifest_tracks",
    "load_manifest_tracks",
}
# DSNP/bootstrap.py is a standalone terminal command, not a hook DownStream calls, so it may print.
TERMINAL_COMMANDS = {Path("DSNP/bootstrap.py")}
REPO_DOCS = (
    REPO_ROOT / "README.md",
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "SECURITY.md",
    REPO_ROOT / "docs/agents/issue-tracker.md",
    REPO_ROOT / "docs/web/design/beta-ui/README.md",
    REPO_ROOT / "docs/services/IMPOSSIBLE.md",
    REPO_ROOT / "docs/reference/stan-androidtv-contract.md",
)
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")
# Nested paths under known roots, plus bare root filenames with a repo-file extension.
BACKTICK_PATH_RE = re.compile(
    r"`("
    r"(?:downstream|docs|reference|tests|tools|\.github|\.forgejo|[A-Z]{2,})/[A-Za-z0-9_./-]+"
    r"|"
    r"[A-Za-z0-9_-]+\.(?:md|toml|py|json|txt|lock|yml|yaml|cfg|ini|rst)"
    r")`"
)


def local_doc_path(target: str) -> str | None:
    """Return a local relative path from a markdown link, without query or fragment."""
    if target.startswith(("http://", "https://", "mailto:", "#")):
        return None
    path = unquote(urlsplit(target).path)
    return path or None


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def adapter_modules(tag: str) -> list[Path]:
    return sorted((ROOT / tag).glob("*.py"))


def service_class(tag: str) -> ast.ClassDef:
    classes = [node for node in parse(ROOT / tag / "__init__.py").body if isinstance(node, ast.ClassDef)]
    matching = [node for node in classes if node.name == tag]
    assert matching, f"{tag}/__init__.py defines no class named {tag}"
    return matching[0]


def string_text(node: ast.AST) -> str:
    return " ".join(
        part.value for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)
    )


@pytest.mark.parametrize("tag", TAGS)
def test_folder_class_and_command_share_the_tag(tag: str) -> None:
    cli = next(
        (node for node in service_class(tag).body if isinstance(node, ast.FunctionDef) and node.name == "cli"), None
    )
    assert cli is not None, f"{tag} has no cli command"
    names = [
        keyword.value.value
        for decorator in cli.decorator_list
        if isinstance(decorator, ast.Call) and ast.unparse(decorator.func) == "click.command"
        for keyword in decorator.keywords
        if keyword.arg == "name" and isinstance(keyword.value, ast.Constant)
    ]
    assert names == [tag]


@pytest.mark.parametrize("tag", TAGS)
def test_adapter_installs_the_retry_log_filter(tag: str) -> None:
    imports: set[str] = set()
    for node in parse(ROOT / tag / "__init__.py").body:
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.update(alias.name for alias in node.names)
            if node.module:
                imports.add(node.module.rsplit(".", 1)[-1])
    assert "retry_log_filter" in imports


@pytest.mark.parametrize("tag", TAGS)
def test_adapter_imports_its_own_modules_relatively(tag: str) -> None:
    absolute = [
        f"{path.name}:{node.lineno}"
        for path in adapter_modules(tag)
        for node in ast.walk(parse(path))
        if (isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").split(".")[0] == tag)
        or (isinstance(node, ast.Import) and any(alias.name.split(".")[0] == tag for alias in node.names))
    ]
    assert absolute == [], "the services directory can hold a second copy of this tag; import siblings with '.'"


@pytest.mark.parametrize("tag", TAGS)
def test_adapter_reaches_the_user_only_through_the_core(tag: str) -> None:
    calls = [
        f"{path.name}:{node.lineno} {node.func.id}()"
        for path in adapter_modules(tag)
        if path.relative_to(ROOT) not in TERMINAL_COMMANDS
        for node in ast.walk(parse(path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"print", "input"}
    ]
    assert calls == [], "use wait_for_approval or request_input, which also work in remote sessions and REST jobs"


def auth_methods(tag: str) -> tuple[str, ...]:
    for node in service_class(tag).body:
        if isinstance(node, ast.Assign) and any(ast.unparse(target) == "AUTH_METHODS" for target in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{tag} declares no plain AUTH_METHODS assignment")


@pytest.mark.parametrize("tag", [tag for tag in TAGS if "pairing" in auth_methods(tag)])
def test_pairing_adapter_splits_device_pairing_into_start_and_poll(tag: str) -> None:
    pairing = ROOT / tag / "pairing.py"
    assert pairing.exists(), f"{tag} pairs but has no pairing.py"
    classes = {node.name: node for node in parse(pairing).body if isinstance(node, ast.ClassDef)}
    assert "DevicePairing" in classes
    methods = {node.name for node in classes["DevicePairing"].body if isinstance(node, ast.FunctionDef)}
    assert {"start", "poll"} <= methods


@pytest.mark.parametrize(
    "path",
    [ROOT / "_common" / "provider_http.py", *(path for tag in TAGS for path in adapter_modules(tag))],
    ids=lambda path: str(path.relative_to(ROOT)),
)
def test_outage_text_avoids_downstream_sign_in_words(path: Path) -> None:
    offending = []
    for node in ast.walk(parse(path)):
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func).rsplit(".", 1)[-1]
        if name == "ProviderUnavailableError":
            texts = [string_text(node)]
        elif name in PROVIDER_HTTP_CALLS:
            texts = [string_text(keyword.value) for keyword in node.keywords if keyword.arg in {"service", "operation"}]
        else:
            continue
        offending += [f"{node.lineno}: {text}" for text in texts if SCHEDULER_SIGN_IN_WORDS.search(text)]
    assert offending == [], "DownStream would ask the user to sign in again instead of retrying the outage"


def _readme_auth_cdm_rows() -> dict[str, dict[str, bool]]:
    lines = (REPO_ROOT / "README.md").read_text().splitlines()
    rows: dict[str, dict[str, bool]] = {}
    in_table = False
    for line in lines:
        if line.strip().startswith("| Tag | Name | .wvd | .prd | Pairing | Cookies | User/Pass |"):
            in_table = True
            continue
        if not in_table:
            continue
        if not line.strip().startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 7 or cells[0].startswith("---"):
            continue
        tag = cells[0].strip("`")
        assert tag not in rows, f"README Authentication and CDM table lists duplicate tag {tag}"
        marks = cells[2:7]
        assert all(mark in {"✓", "✗"} for mark in marks), (
            f"README Authentication and CDM row for {tag} has invalid capability mark: {marks}"
        )
        rows[tag] = {
            "wvd": cells[2] == "✓",
            "prd": cells[3] == "✓",
            "pairing": cells[4] == "✓",
            "cookies": cells[5] == "✓",
            "credentials": cells[6] == "✓",
        }
    assert in_table, "README.md is missing the Authentication and CDM table header"
    return rows


def test_readme_auth_and_cdm_table_matches_adapters() -> None:
    rows = _readme_auth_cdm_rows()
    assert sorted(rows) == TAGS, "README Authentication and CDM table must list every adapter tag"
    drift = []
    for tag in TAGS:
        cls = service_class(tag)
        methods = {node.name for node in cls.body if isinstance(node, ast.FunctionDef)}
        declared_auth = set(auth_methods(tag))
        expected = {
            "wvd": "get_widevine_license" in methods,
            "prd": "get_playready_license" in methods,
            "pairing": "pairing" in declared_auth,
            "cookies": "cookies" in declared_auth,
            "credentials": "credentials" in declared_auth,
        }
        if rows[tag] != expected:
            drift.append(f"{tag}: README={rows[tag]} code={expected}")
    assert drift == [], "README Authentication and CDM table drifted from adapter code"


def test_backtick_path_re_matches_root_filenames() -> None:
    assert BACKTICK_PATH_RE.findall("`AGENTS.md` and `pyproject.toml`") == ["AGENTS.md", "pyproject.toml"]
    assert BACKTICK_PATH_RE.findall("`docs/netflix-4k.md`") == ["docs/netflix-4k.md"]
    assert BACKTICK_PATH_RE.findall("`idp.hayu.com` `disneyplus.com` `glt_...`") == []


def test_local_doc_path_strips_query_and_fragment() -> None:
    assert local_doc_path("README.md?plain=1") == "README.md"
    assert local_doc_path("AGENTS.md#section") == "AGENTS.md"
    assert local_doc_path("docs/netflix-4k.md?plain=1#setup") == "docs/netflix-4k.md"
    assert local_doc_path("https://example.com/README.md") is None
    assert local_doc_path("#anchor-only") is None


@pytest.mark.parametrize("doc", REPO_DOCS, ids=lambda path: str(path.relative_to(REPO_ROOT)))
def test_repo_docs_reference_existing_paths(doc: Path) -> None:
    text = doc.read_text(encoding="utf-8")
    missing: list[str] = []
    for target in MARKDOWN_LINK_RE.findall(text):
        rel = local_doc_path(target)
        if rel and not (doc.parent / rel).exists():
            missing.append(rel)
    for rel in BACKTICK_PATH_RE.findall(text):
        if not (REPO_ROOT / rel.rstrip("/")).exists():
            missing.append(rel)
    assert missing == [], f"{doc.relative_to(REPO_ROOT)} references missing repository paths: {missing}"


@pytest.mark.parametrize("tag", TAGS)
def test_adapters_load_manifests_through_provider_http(tag: str) -> None:
    direct = [
        f"{path.name}:{node.lineno} {ast.unparse(node.func)}()"
        for path in adapter_modules(tag)
        for node in ast.walk(parse(path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "from_url"
    ]
    assert direct == [], (
        "use provider_http.load_manifest or provider_http.load_manifest_tracks so signed manifest URLs "
        "stay out of transport and parser errors"
    )
