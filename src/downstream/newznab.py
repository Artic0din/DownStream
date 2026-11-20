"""Newznab indexer protocol (`t=caps`, `t=tvsearch`, `t=movie`, `t=search`, `t=get` stub NZB)."""

from __future__ import annotations

import base64
import hashlib
import threading
import xml.etree.ElementTree as ET
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Literal
from xml.sax.saxutils import escape

from pydantic import BaseModel, Field

from downstream.numbering import NumberingRule, build_mapped_release_title


class ReleaseDescriptor(BaseModel):
    """Exact release identity serialized inside stub NZBs (zero jobs created on search/get)."""

    release_id: str = Field(min_length=1)
    service: str = Field(min_length=1)
    title_id: str = Field(min_length=1)
    media_type: Literal["episode", "movie"]
    title: str = Field(min_length=1)
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    tvdb_id: int | None = None
    tmdb_id: int | None = None
    quality: str = Field(default="1080p", min_length=1)

    @classmethod
    def make_id(cls, service: str, title_id: str, season: int | None, episode: int | None) -> str:
        raw = f"{service.upper()}:{title_id}:{season}:{episode}"
        return "rel_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def display_title(self, rule: NumberingRule | None = None) -> str:
        if self.media_type == "episode" and self.season is not None and self.episode is not None:
            return build_mapped_release_title(
                self.title,
                provider_season=self.season,
                provider_episode=self.episode,
                rule=rule,
                quality=self.quality,
                service=self.service,
            )
        yr = f" ({self.year})" if self.year else ""
        return f"{self.title}{yr} [{self.quality} {self.service.upper()} WEB-DL]"


class ReleaseCache:
    """Thread-safe bounded cache backing RSS polls without contacting live providers."""

    def __init__(self, max_items: int = 200) -> None:
        self._max_items = max(1, max_items)
        self._lock = threading.Lock()
        self._items: OrderedDict[str, ReleaseDescriptor] = OrderedDict()

    def put(self, item: ReleaseDescriptor) -> None:
        with self._lock:
            self._items[item.release_id] = item
            self._items.move_to_end(item.release_id)
            while len(self._items) > self._max_items:
                self._items.popitem(last=False)

    def get(self, release_id: str) -> ReleaseDescriptor | None:
        with self._lock:
            return self._items.get(release_id)

    def list_by_type(self, media_type: Literal["episode", "movie"] | None = None) -> list[ReleaseDescriptor]:
        with self._lock:
            values = list(reversed(self._items.values()))
        if media_type is None:
            return values
        return [v for v in values if v.media_type == media_type]


def encode_stub_nzb(desc: ReleaseDescriptor) -> bytes:
    """Serialize a `ReleaseDescriptor` into a valid Newznab stub NZB XML payload."""
    encoded = base64.b64encode(desc.model_dump_json().encode("utf-8")).decode("ascii")
    subject = escape(desc.display_title())
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<nzb xmlns="http://www.newzbin.com/DTD/2003/nzb">\n'
        "  <head>\n"
        f'    <meta type="downstream">{encoded}</meta>\n'
        "  </head>\n"
        f'  <file poster="DownStream" date="1700000000" subject="{subject}">\n'
        "    <groups><group>alt.binaries.downstream</group></groups>\n"
        "    <segments>\n"
        f'      <segment bytes="1024" number="1">{escape(desc.release_id)}@downstream.local</segment>\n'
        "    </segments>\n"
        "  </file>\n"
        "</nzb>\n"
    )
    return xml.encode("utf-8")


def decode_stub_nzb(raw_xml: bytes) -> ReleaseDescriptor:
    """Parse and validate a DownStream stub NZB payload."""
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed NZB XML: {exc}") from None
    for elem in root.iter():
        if elem.tag.endswith("meta") and elem.attrib.get("type") == "downstream" and elem.text:
            try:
                decoded = base64.b64decode(elem.text.strip(), validate=True).decode("utf-8")
                return ReleaseDescriptor.model_validate_json(decoded)
            except Exception as exc:
                raise ValueError(f"Invalid DownStream release descriptor in NZB: {exc}") from None
    raise ValueError("NZB missing DownStream release descriptor metadata")


def render_caps_xml() -> str:
    """Return Newznab `t=caps` XML declaring TV and Movie search capabilities."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<caps>\n"
        '  <server title="DownStream" />\n'
        '  <limits max="100" default="50" />\n'
        "  <searching>\n"
        '    <search available="yes" supportedParams="q" />\n'
        '    <tv-search available="yes" supportedParams="q,tvdbid,season,ep" />\n'
        '    <movie-search available="yes" supportedParams="q,tmdbid" />\n'
        "  </searching>\n"
        "  <categories>\n"
        '    <category id="2000" name="Movies" />\n'
        '    <category id="5000" name="TV" />\n'
        "  </categories>\n"
        "</caps>\n"
    )


def render_rss_xml(
    items: Sequence[ReleaseDescriptor],
    *,
    get_base_url: str,
) -> str:
    """Render a Newznab RSS XML feed for Sonarr and Radarr."""
    pub_date = format_datetime(datetime.now(UTC))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:newznab="http://www.newznab.com/DTD/2010/feeds/attributes/">',
        "  <channel>",
        "    <title>DownStream</title>",
    ]
    for item in items:
        title = escape(item.display_title())
        url = escape(f"{get_base_url}?t=get&id={item.release_id}")
        category = "5000" if item.media_type == "episode" else "2000"
        lines.extend(
            [
                "    <item>",
                f"      <title>{title}</title>",
                f'      <guid isPermaLink="false">{escape(item.release_id)}</guid>',
                f"      <link>{url}</link>",
                f"      <pubDate>{pub_date}</pubDate>",
                f'      <enclosure url="{url}" length="1024" type="application/x-nzb" />',
                f'      <newznab:attr name="category" value="{category}" />',
            ]
        )
        if item.tvdb_id is not None:
            lines.append(f'      <newznab:attr name="tvdbid" value="{item.tvdb_id}" />')
        if item.tmdb_id is not None:
            lines.append(f'      <newznab:attr name="tmdbid" value="{item.tmdb_id}" />')
        if item.season is not None:
            lines.append(f'      <newznab:attr name="season" value="{item.season}" />')
        if item.episode is not None:
            lines.append(f'      <newznab:attr name="episode" value="{item.episode}" />')
        lines.append("    </item>")
    lines.extend(["  </channel>", "</rss>"])
    return "\n".join(lines) + "\n"
