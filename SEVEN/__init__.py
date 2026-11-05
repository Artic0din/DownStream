"""7plus service for Unshackle 6."""

from __future__ import annotations

from typing import cast
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import click

from unshackle.core.manifests import HLS
from unshackle.core.service import Service
from unshackle.core.titles import Episode, Movie, Movies, Series, Title_T, Titles_T
from unshackle.core.tracks import Chapters, Tracks


JsonObject = dict[str, object]


def require_object(value: object, name: str) -> JsonObject:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"7plus returned invalid {name}")
    return cast(JsonObject, value)


def require_list(value: object, name: str) -> list[object]:
    if not isinstance(value, list):
        raise ValueError(f"7plus returned invalid {name}")
    return value


def require_string(value: object, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"7plus returned invalid {name}")
    return value


def require_int(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"7plus returned invalid {name}")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    raise ValueError(f"7plus returned invalid {name}")


class SEVEN(Service):
    """Fetch 7plus episode metadata and its public HLS tracks."""

    GEOFENCE = ("AU",)

    @staticmethod
    @click.command(name="SEVEN", short_help="https://7plus.com.au", help=__doc__)
    @click.argument("title", type=str)
    @click.pass_context
    def cli(ctx: click.Context, title: str) -> SEVEN:
        return SEVEN(ctx, title)

    def __init__(self, ctx: click.Context, title: str) -> None:
        self.title_path, self.episode_id = self.parse_title_url(title)
        super().__init__(ctx)

    @staticmethod
    def parse_title_url(title: str) -> tuple[str, str]:
        parsed = urlsplit(title)
        episode_ids = parse_qs(parsed.query).get("episode-id", [])
        title_path = parsed.path.strip("/")
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"7plus.com.au", "www.7plus.com.au"}:
            raise ValueError("Expected a 7plus episode URL")
        if not title_path or len(episode_ids) != 1 or not episode_ids[0]:
            raise ValueError("Expected a 7plus episode URL containing one episode-id")
        return title_path, episode_ids[0]

    def get_titles(self) -> Titles_T:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        content_endpoint = require_string(endpoints.get("content"), "content endpoint")
        market_id = require_string(self.config.get("market_id"), "market ID")
        response = self.session.get(
            content_endpoint.format(path=self.title_path),
            params={"episode-id": self.episode_id},
            headers={"market-id": market_id},
        )
        response.raise_for_status()
        content = require_object(response.json(), "content response")
        player = self.find_component(content, "mediaPlayer")
        returned_id = require_string(player.get("episodePlayerId"), "episode identity")
        self.require_identity(returned_id)

        metadata = require_object(player.get("videoMetadata"), "video metadata")
        information = self.find_component(content, "infoPanel")
        description = information.get("shortSynopsis")
        if description is not None and not isinstance(description, str):
            raise ValueError("7plus returned invalid synopsis")
        video_type = require_string(player.get("videoType"), "video type")
        title_data = {"video_type": video_type}

        if metadata.get("showType") == "Series":
            return Series(
                [
                    Episode(
                        id_=returned_id,
                        service=self.__class__,
                        title=require_string(metadata.get("showTitle"), "series title"),
                        season=require_int(metadata.get("seasonNumber"), "season number"),
                        number=require_int(metadata.get("episodeNumber"), "episode number"),
                        name=require_string(metadata.get("videoTitle"), "episode title"),
                        language="en",
                        data=title_data,
                        description=description,
                    )
                ]
            )

        return Movies(
            [
                Movie(
                    id_=returned_id,
                    service=self.__class__,
                    name=require_string(metadata.get("videoTitle"), "title"),
                    language="en",
                    data=title_data,
                    description=description,
                )
            ]
        )

    def get_tracks(self, title: Title_T) -> Tracks:
        endpoints = require_object(self.config.get("endpoints"), "endpoint configuration")
        playback_endpoint = require_string(endpoints.get("playback"), "playback endpoint")
        response = self.session.get(playback_endpoint, params=self.playback_params(title))
        response.raise_for_status()
        playback = require_object(response.json(), "playback response")
        media = require_object(playback.get("media"), "playback media")
        self.require_identity(require_string(media.get("reference_id"), "playback identity"))

        sources = require_list(media.get("sources"), "playback sources")
        manifest_url = next(
            (
                require_string(source.get("src"), "HLS source URL")
                for raw_source in sources
                if (source := require_object(raw_source, "playback source")).get("type") == "application/x-mpegURL"
            ),
            None,
        )
        if manifest_url is None:
            raise ValueError("7plus returned no HLS source")

        return HLS.from_url(self.disable_ad_rule(manifest_url), session=self.session).to_tracks(
            language=title.language or "en"
        )

    def get_chapters(self, title: Title_T) -> Chapters:
        return Chapters()

    def playback_params(self, title: Title_T) -> dict[str, object]:
        playback = require_object(self.config.get("playback"), "playback configuration")
        title_data = require_object(title.data, "title data")
        return {
            "appId": require_string(playback.get("app_id"), "playback app ID"),
            "deviceType": require_string(playback.get("device_type"), "playback device type"),
            "platformType": require_string(playback.get("platform_type"), "playback platform type"),
            "accountId": require_int(playback.get("account_id"), "playback account ID"),
            "referenceId": f"ref:{title.id}",
            "deliveryId": require_string(playback.get("delivery_id"), "playback delivery ID"),
            "videoType": require_string(title_data.get("video_type"), "title video type"),
        }

    def require_identity(self, returned_id: str) -> None:
        if returned_id != self.episode_id:
            raise ValueError(f"7plus returned {returned_id} instead of {self.episode_id}")

    @staticmethod
    def find_component(content: JsonObject, component_type: str) -> JsonObject:
        for raw_item in require_list(content.get("items"), "content items"):
            item = require_object(raw_item, "content item")
            component = item.get("componentData")
            if isinstance(component, dict) and component.get("componentType") == component_type:
                return item
        raise ValueError(f"7plus returned no {component_type} component")

    @staticmethod
    def disable_ad_rule(url: str) -> str:
        parsed = urlsplit(url)
        query = [(name, value) for name, value in parse_qsl(parsed.query, keep_blank_values=True) if name != "rule"]
        query.append(("rule", ""))
        return urlunsplit((*parsed[:3], urlencode(query), parsed.fragment))
