#!/usr/bin/env python3
"""Pick the next version from the pull requests merged since the last one, and write it and their notes to the files.

    release.py prepare            write the next version to the files and print `version=X.Y.Z`, or print nothing
    release.py notes X.Y.Z        print one version's section of CHANGELOG.md

docs/releasing.md has the rules.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
SECTIONS = ("Security", "Added", "Changed", "Fixed", "Removed")
NONE, PATCH, MINOR, MAJOR = range(4)
LEVELS = {"feat": MINOR, "fix": PATCH, "perf": PATCH, "revert": PATCH}
TITLE = re.compile(r"(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?(?P<breaking>!)?: +(?P<text>.+)")
NOTES = re.compile(r"^## +Release notes? *\n(.*?)(?=^## |\Z)", re.IGNORECASE | re.MULTILINE | re.DOTALL)
NOTE_LINE = re.compile(r"^\**Release notes?:\** *(\S.*)$", re.IGNORECASE | re.MULTILINE)
NO_NOTES = re.compile(r"(?:- +)?(?:none|n/a)\b *(?:[.,:;(–—-].*)?", re.IGNORECASE | re.DOTALL)
UNRELEASED = re.compile(r"^## \[Unreleased\]\n(.*?)(?=^## \[|\Z)", re.MULTILINE | re.DOTALL)
# Where the version is written, besides CHANGELOG.md.
STAMPS = {
    "pyproject.toml": 'version = "{}"',
    "uv.lock": 'name = "downstream"\nversion = "{}"',
    "downstream/__init__.py": '__version__ = "{}"',
    "downstream/web/__init__.py": '__version__ = "{}"',
    "README.md": "badge/version-{}-",
}


@dataclass(frozen=True)
class Change:
    """A commit on main, with the pull request it came from."""

    title: str
    body: str = ""
    number: int | None = None
    in_changelog: bool = False  # it wrote its own entry under [Unreleased]

    @property
    def notes_text(self) -> str | None:
        """What its release notes say, "" when they say there is nothing to tell, None when it has none."""
        body = re.sub(r"<!--.*?-->", "", self.body.replace("\r\n", "\n"), flags=re.DOTALL)
        match = NOTES.search(body) or NOTE_LINE.search(body)
        text = match[1].strip() if match else ""
        return ("" if NO_NOTES.fullmatch(text) else text) if text else None

    @property
    def level(self) -> int:
        title = TITLE.fullmatch(self.title)
        if title and title["breaking"]:
            return MAJOR
        level = PATCH if self.title.startswith('Revert "') else LEVELS.get(title["type"], NONE) if title else NONE
        return NONE if self.notes_text == "" else level

    def notes(self) -> dict[str, list[str]]:
        """Its changelog entries by section."""
        if self.in_changelog:
            return {}
        title = TITLE.fullmatch(self.title)
        kind, scope = (title["type"], title["scope"]) if title else ("fix", None)
        default = "Added" if kind == "feat" else "Fixed" if kind in ("fix", "revert") else "Changed"
        if kind == "fix" and scope == "security":
            default = "Security"
        text = self.notes_text
        if not text:
            if self.level == NONE:
                return {}
            text = title["text"] if title else self.title
            text = ("**Breaking:** " if self.level == MAJOR else "") + text[0].upper() + text[1:]
        entries: dict[str, list[str]] = {}
        for section, lines in sections(text).items():
            name = section.capitalize()
            for entry in bullets(lines):
                number = f" (#{self.number})" if self.number and f"#{self.number})" not in entry else ""
                entries.setdefault(name if name in SECTIONS else default, []).append(entry + number)
        return entries


def sections(text: str) -> dict[str, str]:
    """Text by its `### ` heading; "" holds what comes before the first."""
    first, *rest = re.split(r"^### +", text, flags=re.MULTILINE)
    found = {"": first.strip()}
    for part in rest:
        name, _, lines = part.partition("\n")
        found[name.strip()] = f"{found.get(name.strip(), '')}\n{lines.strip()}".strip()
    return {name: lines for name, lines in found.items() if lines}


def bullets(text: str) -> list[str]:
    """Its list items, each with its continuation lines. A paragraph counts as an item."""
    parts = re.split(r"^(?=[-*] )|\n{2,}(?=\S)", text.strip(), flags=re.MULTILINE)
    return ["- " + re.sub(r"^[-*] +", "", part.strip()) for part in parts if part.strip()]


def next_version(current: str, changes: Iterable[Change]) -> str | None:
    major, minor, patch = map(int, current.split("."))
    level = max((change.level for change in changes), default=NONE)
    return {
        MAJOR: f"{major + 1}.0.0",
        MINOR: f"{major}.{minor + 1}.0",
        PATCH: f"{major}.{minor}.{patch + 1}",
    }.get(level)


def add_version(changelog: str, version: str, date: str, changes: Iterable[Change]) -> str:
    """The changelog with [Unreleased] and the changes' notes moved to a section of their own."""
    match = UNRELEASED.search(changelog)
    if not match:
        raise SystemExit("CHANGELOG.md has no [Unreleased] section.")
    written = sections(match[1])
    for change in changes:
        for name, entries in change.notes().items():
            written[name] = "\n".join(filter(None, [written.get(name), *entries]))
    intro = written.pop("", "")
    names = [*(name for name in SECTIONS if name in written), *(name for name in written if name not in SECTIONS)]
    parts = [
        f"## [Unreleased]\n\n## [{version}] - {date}",
        intro,
        *(f"### {name}\n\n{written[name]}" for name in names),
    ]
    return changelog[: match.start()] + "\n\n".join(filter(None, parts)) + "\n\n" + changelog[match.end() :]


def version_notes(changelog: str, version: str) -> str:
    match = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", changelog, re.MULTILINE | re.DOTALL)
    if not match:
        raise SystemExit(f"CHANGELOG.md has no section for {version}.")
    return match[1].strip()


def stamp(root: Path, old: str, new: str) -> None:
    for name, form in STAMPS.items():
        path = root / name
        text = path.read_text(encoding="utf-8")
        if text.count(form.format(old)) != 1:
            raise SystemExit(f"{name} should have {form.format(old)!r} once.")
        path.write_text(text.replace(form.format(old), form.format(new)), encoding="utf-8")


def output(*command: str) -> str:
    return subprocess.check_output(command, cwd=ROOT, text=True)


def merged_since(tag: str) -> list[Change]:
    """Each change on main since the tag, oldest first."""
    changes: dict[object, Change] = {}
    for sha in output("git", "rev-list", "--first-parent", "--reverse", f"{tag}..HEAD").split():
        message = output("git", "show", "--no-patch", "--format=%B", sha).strip()
        before, after = (UNRELEASED.findall(output("git", "show", f"{rev}:CHANGELOG.md")) for rev in (f"{sha}^1", sha))
        pulls = json.loads(output("gh", "api", f"repos/{{owner}}/{{repo}}/commits/{sha}/pulls"))
        pull = next((p for p in pulls if p["merged_at"]), None)
        title, _, body = message.partition("\n")
        if pull:
            title, body = pull["title"], pull["body"] or ""
        number = pull["number"] if pull else None
        earlier = changes.get(number or sha)  # a rebase merge puts one pull request on several commits
        in_changelog = before != after or bool(earlier and earlier.in_changelog)
        changes[number or sha] = Change(title, body, number, in_changelog)
    return list(changes.values())


def prepare() -> str | None:
    """The version to release from HEAD, written to the files, or None."""
    current = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    tag = f"v{current}"
    changelog = ROOT / "CHANGELOG.md"
    if not output("git", "tag", "--list", tag).strip():
        version_notes(changelog.read_text(encoding="utf-8"), current)  # stops here if its section is missing
        return current  # a pull request set this version itself
    changes = merged_since(tag)
    version = next_version(current, changes)
    if version:
        today = datetime.now(tz=ZoneInfo("Australia/Melbourne")).date().isoformat()
        changelog.write_text(
            add_version(changelog.read_text(encoding="utf-8"), version, today, changes), encoding="utf-8"
        )
        stamp(ROOT, current, version)
    return version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    commands.add_parser("notes").add_argument("version")
    args = parser.parse_args()
    if args.command == "notes":
        print(version_notes((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), args.version))
    elif version := prepare():
        print(f"version={version}")


if __name__ == "__main__":
    main()
