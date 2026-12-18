import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from tools.ci import release
from tools.ci.release import Change

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        (["docs: explain releases", "ci: cache uv", "chore(release): v1.6.0", "Update the README"], None),
        (["fix(web): keep the queue"], "1.6.1"),
        (["perf(sync): list tracks once"], "1.6.1"),
        (['Revert "feat(web): add a page (#1)"'], "1.6.1"),
        (["fix(web): keep the queue", "feat(web): add a page"], "1.7.0"),
        (["feat(web): add a page", "fix(web)!: use one Sonarr"], "2.0.0"),
        (["refactor!: drop the old API"], "2.0.0"),
    ],
)
def test_the_largest_change_picks_the_version(titles, expected):
    assert release.next_version("1.6.0", [Change(title) for title in titles]) == expected


@pytest.mark.parametrize("none", ["None", "none.", "N/A", "- None", "None (tests only)", "None — internal"])
def test_a_pull_request_without_user_visible_changes_releases_nothing(none):
    change = Change("fix(benchmark): wait for titles", f"## Release Notes\r\n\r\n{none}\r\n\r\n## ELI5\r\nText", 7)
    assert change.level == release.NONE
    assert change.notes() == {}


def test_a_breaking_change_is_always_released_and_told():
    change = Change("fix(web)!: use one Sonarr", "## Release Notes\nNone", 521)
    assert change.level == release.MAJOR
    assert change.notes() == {"Fixed": ["- **Breaking:** Use one Sonarr (#521)"]}


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("feat(web): add a page", "", {"Added": ["- Add a page (#7)"]}),
        ("fix(security): mask keys", "", {"Security": ["- Mask keys (#7)"]}),
        ("docs: explain releases", "", {}),
        (
            "fix: a",
            "## Release note\nNone of the pages flicker.\n\n## ELI5\nNo",
            {"Fixed": ["- None of the pages flicker. (#7)"]},
        ),
        ("perf: a", "Release note: Pages open faster.", {"Changed": ["- Pages open faster. (#7)"]}),
        (
            "feat: a",
            "## Release Notes\n<!-- ### Removed\n- sample -->\n### Added\n\n- **Page.** It\n  wraps.\n- Other. (#7)\n"
            "### fixed\n- Bug.\n### Nonsense\n- Odd.\n## Validation\n- [x] Ran",
            {"Added": ["- **Page.** It\n  wraps. (#7)", "- Other. (#7)", "- Odd. (#7)"], "Fixed": ["- Bug. (#7)"]},
        ),
    ],
)
def test_notes_come_from_the_pull_request(title, body, expected):
    assert Change(title, body, 7).notes() == expected


def test_the_new_section_joins_hand_written_entries_and_notes():
    changelog = "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- By hand. (#1)\n\n## [1.6.0] - 2026-11-25\n\n### Added\n\n- Old.\n"
    changes = [
        Change("fix: by hand", "## Release Notes\nBy hand.", 1, in_changelog=True),
        Change("fix: b", "## Release Notes\nFrom a PR.", 2),
        Change("feat: c", "## Release Notes\nNew.", 3),
    ]
    result = release.add_version(changelog, "1.7.0", "2026-12-19", changes)
    assert result == (
        "# Changelog\n\n## [Unreleased]\n\n## [1.7.0] - 2026-12-19\n\n### Added\n\n- New. (#3)\n\n"
        "### Fixed\n\n- By hand. (#1)\n- From a PR. (#2)\n\n## [1.6.0] - 2026-11-25\n\n### Added\n\n- Old.\n"
    )
    assert release.version_notes(result, "1.7.0").startswith("### Added\n\n- New. (#3)")
    assert "Old" not in release.version_notes(result, "1.7.0")


def test_prepare_releases_what_was_merged_after_the_last_tag(tmp_path, monkeypatch, capsys):
    def git(*args):
        identity = ("-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false")
        return subprocess.check_output(["git", *identity, *args], cwd=tmp_path, text=True).strip()

    for name, form in release.STAMPS.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[project]\n" * (name == "pyproject.toml") + form.format("1.6.0") + "\n")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n## [1.6.0] - 2026-11-25\n\n- Old.\n")
    git("init", "--template=", "-b", "main")
    git("add", ".")
    git("commit", "-m", "base")
    pulls = {}

    def output(*command):
        if command[0] == "gh":
            return pulls.get(command[2].split("/")[-2], "[]")
        return subprocess.check_output(command, cwd=tmp_path, text=True)

    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(release, "output", output)

    assert release.prepare() == "1.6.0"  # no tag yet: this version is the one to release
    assert git("status", "--porcelain") == ""
    changelog = (tmp_path / "CHANGELOG.md").read_text()
    (tmp_path / "CHANGELOG.md").write_text(changelog.replace("[1.6.0]", "[1.60]"))
    with pytest.raises(SystemExit, match="no section for 1.6.0"):
        release.prepare()
    # Correcting an old entry doesn't count as writing a new one, so the notes below must still appear.
    (tmp_path / "CHANGELOG.md").write_text(changelog.replace("- Old.", "- Older."))
    git("tag", "v1.6.0")
    assert release.prepare() is None

    (tmp_path / "page").touch()
    git("add", ".")
    git("commit", "-m", "squash title (#9)")
    pulls[git("rev-parse", "HEAD")] = (
        '[{"number": 9, "title": "feat(web): add a page", "body": null, "merged_at": "2026-12-19T00:00:00Z"}]'
    )
    # One pull request merged as two commits. The first writes its own entry, so its notes must not be added again.
    by_hand = (
        (tmp_path / "CHANGELOG.md")
        .read_text()
        .replace("[Unreleased]\n", "[Unreleased]\n\n### Fixed\n\n- By hand. (#10)\n")
    )
    (tmp_path / "CHANGELOG.md").write_text(by_hand)
    for name in ("first", "second"):
        (tmp_path / name).touch()
        git("add", ".")
        git("commit", "-m", name)
        pulls[git("rev-parse", "HEAD")] = (
            '[{"number": 10, "title": "fix: a", "body": "Release note: Again.", "merged_at": "2026-12-19T00:00:00Z"}]'
        )
    monkeypatch.setattr("sys.argv", ["release.py", "prepare"])
    release.main()
    assert capsys.readouterr().out == "version=1.7.0\n"  # the workflow reads this line as its output
    assert (
        "### Added\n\n- Add a page (#9)\n\n### Fixed\n\n- By hand. (#10)\n\n## [1.6.0]"
        in (tmp_path / "CHANGELOG.md").read_text()
    )
    for name, form in release.STAMPS.items():
        assert (tmp_path / name).read_text().endswith(form.format("1.7.0") + "\n")


def test_the_release_finds_the_version_in_every_file():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert {name: (ROOT / name).read_text().count(form.format(version)) for name, form in release.STAMPS.items()} == {
        "pyproject.toml": 1,
        "uv.lock": 1,
        "downstream/__init__.py": 1,
        "downstream/web/__init__.py": 1,
        "README.md": 1,
    }


def test_the_release_waits_for_the_circleci_job_that_publishes():
    """The workflow names a CircleCI job in a shell command, so renaming the job would leave it waiting."""
    jobs = yaml.safe_load((ROOT / ".circleci" / "config.yml").read_text())["jobs"]
    assert "docker-publish" in jobs
    assert "ci/circleci: docker-publish success" in (ROOT / ".github/workflows/release.yml").read_text()
