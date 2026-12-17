"""Guardrails for stat-based file caches: every file cache must invalidate on same-tick atomic replaces."""

import ast
import importlib
import os
from pathlib import Path

import downstream.web.sync
import downstream.web.web
from test_sync import load
from downstream.web.files import write_atomic

ROOT = Path(__file__).resolve().parents[2]
# Directory caches cannot rely on st_ino (a directory's inode stays fixed when children are replaced);
# cards_on_disk pairs directory st_mtime_ns with an explicit 2s coarse-clock re-read window.
ALLOWED_RAW_MTIME_NS = {
    ("downstream/web/files.py", "file_stamp"),
    ("downstream/web/web.py", "cards_on_disk"),
}


def test_read_file_detects_same_tick_same_size_atomic_rewrite(tmp_path, monkeypatch):
    sync = load(tmp_path, monkeypatch)
    cfg = tmp_path / "config.yaml"
    write_atomic(
        cfg,
        "series:\n  111: {service: RTLP, title: show-111}\n  112: {service: RTLP, title: show-112}\n",
    )
    assert set(sync.read_file()["series"]) == {111, 112}

    first_mtime_ns = cfg.stat().st_mtime_ns
    write_atomic(
        cfg,
        "series:\n  111: {service: RTLP, title: show-111}\n  113: {service: RTLP, title: show-113}\n",
    )
    os.utime(cfg, ns=(first_mtime_ns, first_mtime_ns))

    assert set(sync.read_file()["series"]) == {111, 113}


def test_web_caches_detect_same_tick_same_size_atomic_rewrite(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNSTREAM_DATA", str(tmp_path))
    importlib.reload(downstream.web.sync)
    web = importlib.reload(downstream.web.web)

    cfg = tmp_path / "config.yaml"
    write_atomic(cfg, "series:\n  112: {service: RTLP, title: show-112}\n")
    assert set(web.read_config()["series"]) == {112}
    first_cfg_ns = cfg.stat().st_mtime_ns
    write_atomic(cfg, "series:\n  113: {service: RTLP, title: show-113}\n")
    os.utime(cfg, ns=(first_cfg_ns, first_cfg_ns))
    assert set(web.read_config()["series"]) == {113}

    cache_file = tmp_path / "cache.json"
    write_atomic(cache_file, '{"v": 112}')
    assert web.read_json_cached(cache_file, {}) == {"v": 112}
    first_json_ns = cache_file.stat().st_mtime_ns
    write_atomic(cache_file, '{"v": 113}')
    os.utime(cache_file, ns=(first_json_ns, first_json_ns))
    assert web.read_json_cached(cache_file, {}) == {"v": 113}


def test_page_html_detects_same_tick_same_size_atomic_rewrite(tmp_path, monkeypatch):
    web = downstream.web.web
    dist = tmp_path / "dist"
    write_atomic(dist / "index.html", '<script type="module" src="/assets/index-112.js"></script>')
    write_atomic(dist / "assets" / "index-112.js", "console.log(112);")
    write_atomic(dist / "manifest.json", '{"index.html": {"file": "assets/index-112.js", "isEntry": true}}')
    monkeypatch.setattr(web, "HERE", tmp_path)
    monkeypatch.setattr(web, "page_cache", ((), {}, ""))
    first = web.page_html()

    first_ns = (dist / "index.html").stat().st_mtime_ns
    write_atomic(dist / "index.html", '<script type="module" src="/assets/index-113.js"></script>')
    os.utime(dist / "index.html", ns=(first_ns, first_ns))

    assert web.page_html() != first


def raw_mtime_uses(rel: str, source: str) -> list[str]:
    """Each raw .st_mtime_ns in source, outside the functions ALLOWED_RAW_MTIME_NS names for rel."""
    found: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope = "<module>"

        def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            if (rel, node.name) in ALLOWED_RAW_MTIME_NS:
                return
            prev, self.scope = self.scope, node.name
            self.generic_visit(node)
            self.scope = prev

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Attribute(self, node: ast.Attribute) -> None:
            if node.attr == "st_mtime_ns":
                found.append(f"{rel}:{node.lineno} in {self.scope}")
            self.generic_visit(node)

    Visitor().visit(ast.parse(source, filename=rel))
    return found


def test_the_guard_scans_files_py_outside_file_stamp():
    source = (ROOT / "downstream" / "web" / "files.py").read_text(encoding="utf8")
    assert raw_mtime_uses("downstream/web/files.py", source) == []  # file_stamp itself is allowed
    cache = source + "\n\ndef cached_read(path):\n    return path.stat().st_mtime_ns\n"
    assert [v.split(" in ")[1] for v in raw_mtime_uses("downstream/web/files.py", cache)] == ["cached_read"]


def test_file_caches_use_file_stamp():
    violations: list[str] = []
    for path in sorted((ROOT / "downstream" / "web").glob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        violations += raw_mtime_uses(rel, path.read_text(encoding="utf8"))
    assert not violations, (
        "Use downstream.web.files.file_stamp(path) instead of raw .st_mtime_ns so same-tick atomic replaces "
        f"invalidate caches via st_ino: {', '.join(violations)}"
    )
