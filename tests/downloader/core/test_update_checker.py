import pytest
import responses

from downstream.downloader.core.update_checker import UpdateChecker


@pytest.mark.parametrize("version", ["1.6.1", "2.0.0"])
@responses.activate
def test_fetch_latest_version_from_downstream_releases(version: str) -> None:
    responses.get(
        "https://api.github.com/repos/threadalus/DownStream/releases/latest", json={"tag_name": f"v{version}"}
    )

    assert UpdateChecker.fetch_latest_version() == version
