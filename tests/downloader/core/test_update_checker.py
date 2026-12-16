import responses

from downstream.downloader.core.update_checker import UpdateChecker


@responses.activate
def test_fetch_latest_version_from_downstream_releases() -> None:
    responses.get("https://api.github.com/repos/threadalus/DownStream/releases/latest", json={"tag_name": "v1.6.1"})

    assert UpdateChecker.fetch_latest_version() == "1.6.1"
