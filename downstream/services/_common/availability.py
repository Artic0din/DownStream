"""Translate a service's exact playback decision into public episode metadata."""

from collections.abc import Mapping

from downstream.downloader.core.titles import Episode, Title_T


def record_episode_access(
    title: Title_T, *responses: Mapping[str, object], granted: bool, denied: bool = False
) -> None:
    """The adapter must identify the grant. Contradictory playback evidence vetoes it."""
    if not isinstance(title, Episode):
        return
    if title.data is None:
        title.data = {}
    payment = False
    for response in (title.data, *responses):
        availability = response.get("availability")
        if isinstance(availability, Mapping):
            denied |= availability.get("access") == "denied"
            payment |= availability.get("paid") is True
            if response is not title.data and availability.get("access") not in (None, "granted"):
                granted = False
        if response.get("errors") or response.get("error"):
            granted = False
    if denied:
        title.data["availability"] = {"access": "denied"}
    elif payment:
        title.data["availability"] = {"paid": True}
    else:
        title.data["availability"] = {"access": "granted" if granted else "unknown"}
