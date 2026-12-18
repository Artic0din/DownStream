"""DownStream's web page: which Sonarr series Downloader downloads, and with which options.

It edits config.yaml, runs the syncs in the background and follows the downloads that
downloader serve makes. A password protects it: set with the first-run setup, then asked
for by a login page.
"""

import asyncio
import base64
import collections
import contextvars
import copy
import dataclasses
import difflib
import functools
import hashlib
import hmac
import inspect
import itertools
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import shutil
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import unicodedata
import weakref
import zlib
import zoneinfo
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import ExitStack, suppress
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import NamedTuple
from urllib.parse import urlencode, parse_qs, unquote, urlparse

import apprise
import requests
import yaml
from aiohttp import web

from downstream.web import (
    __version__,
    artwork,
    availability,
    catalogue,
    cdm,
    cookies,
    eligibility,
    episode_cache,
    files,
    i18n,
    jobs,
    movies,
    offsite,
    options,
    profiles as stream_profiles,
    quality,
    radarr,
    recheck,
    servicecheck,
    sonarr,
    sonarr_events,
    sources,
    state_db,
    tracks,
)
from downstream.web.files import (
    CREDENTIALS,
    PRIVATE,
    file_stamp,
    mask_credentials,
    no_credentials,
    read_json,
    strip_url_secrets,
    write_atomic,
)
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.cdm.inventory import list_routable_device_names, scan_local_devices
from downstream.downloader.core.engine import Engine, ReloadResult, RemoteWorkerEngine, probe_worker
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.web import (
    sync as sonarr_sync,
)  # the schedule shows the very downloads the sync will ask for
from downstream.web.config_store import ConfigCorruptError, ConfigStore, _freeze_value
from downstream.web.coordinator import DEFAULT_ASKED_AT_ONCE, AudioPass, JobCoordinator, RunSummary, StartReservation

HERE = Path(__file__).parent
COORDINATOR: JobCoordinator = sonarr_sync.COORDINATOR
CONFIG_STORE: ConfigStore = sonarr_sync.CONFIG_STORE


def _coordinator(request: web.Request | None = None) -> JobCoordinator:
    """Return the active JobCoordinator for a request (explicitly injected app coordinator or process default)."""
    if request is not None:
        app_map = getattr(request, "app", None)
        if isinstance(app_map, Mapping) and isinstance(explicit := app_map.get("_coordinator"), JobCoordinator):
            return explicit
    return sonarr_sync.current_coordinator()


# Sized like configure_executor's default pool, which these SyncEngine bridge callers used to share with the Engine.
_UI_BRIDGE_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(16, (os.cpu_count() or 2) * 4), thread_name_prefix="downstream-ui-sync"
)
_DEFAULT_ALL_SERVICES = sonarr_sync.all_services


def _engine(request: web.Request | None = None) -> Engine:
    """Return the active async Engine for a request (explicitly injected app engine or process default)."""
    if request is not None:
        app_map = getattr(request, "app", None)
        if isinstance(app_map, Mapping) and (explicit := app_map.get("_explicit_engine")) is not None:
            return explicit
    return _coordinator(request).async_engine


def _engine_for_backend_async(
    request: web.Request,
    backend_name: str = "",
    *,
    allow_cached: bool = False,
    job_id: str | None = None,
) -> Engine:
    """Return the active async Engine for optional worker ``backend_name`` (or built-in engine)."""
    coord = _coordinator(request)
    try:
        return coord.resolve_async_engine(
            backend_name,
            job_id=job_id,
            allow_cached=allow_cached,
            fallback_engine=_engine(request),
        )
    except EngineError as exc:
        if not allow_cached and exc.code == APIErrorCode.NOT_FOUND:
            raise web.HTTPNotFound(text=f"Unknown worker: {str(backend_name or '').strip()}") from exc
        raise web.HTTPBadGateway(text=no_credentials(exc)) from exc


async def _run_ui_sync(fn: Callable[..., object], *args: object, **kwargs: object):
    """Run sync UI helpers that may bridge back through SyncEngine on a dedicated pool, never the default executor."""
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()
    call = functools.partial(fn, *args, **kwargs) if kwargs else functools.partial(fn, *args)
    return await loop.run_in_executor(_UI_BRIDGE_EXECUTOR, ctx.run, call)


async def _async_all_services(request: web.Request | None = None) -> list[dict]:
    """Fetch services directly on the event loop unless tests monkeypatched ``sonarr_sync.all_services``."""
    if sonarr_sync.all_services is not _DEFAULT_ALL_SERVICES:
        return await _run_ui_sync(sonarr_sync.all_services)
    return list((await _engine(request).catalogue.list_services()).services)


UNKNOWN_JOB = "This job is no longer available. Reload the page to see its latest state."
JOB_OVER = "This job has already finished. Reload the page to see its result."
UNKNOWN_DOWNLOAD = "This download is no longer available. Reload the page to see its latest state."
ALREADY_SET_UP = "DownStream is already set up. Sign in instead."
WRONG_SETUP_CODE = "Wrong setup code. Find it in DownStream's startup log (docker logs downstream)."


SonarrError = sonarr.SonarrError
SonarrKeyError = sonarr.SonarrKeyError
SonarrProtocolError = sonarr.SonarrProtocolError
sonarr_answered = sonarr.sonarr_answered
sonarr_failure = sonarr.sonarr_failure
sonarr_status = sonarr.sonarr_status


def _sonarr_status(url: str, key: str, *, name: str = "", coordinator: JobCoordinator | None = None) -> str:
    coord = sonarr_sync.current_coordinator(coordinator)
    client = coord.sonarr
    if isinstance(client, sonarr.HttpSonarrClient) and sonarr_status is not sonarr.sonarr_status:
        return sonarr_status(url, key)
    return client.status(sonarr.SonarrTarget(url=url, api_key=key, name=name))


# Streaming sites, and the codes a service for each goes by in one Downloader or another (HBO Max is MAX here,
# HMAX there), best first: for a site no installed service names in its help, the first of them installed.
SITES = {
    "hbomax.com": ("MAX", "HMAX"),
    "max.com": ("MAX", "HMAX"),
    "tv.apple.com": ("ATV", "ATVP"),
    "primevideo.com": ("AMZN",),
    "amazon.fr": ("AMZN",),
    "amazon.de": ("AMZN",),
    "amazon.com": ("AMZN",),
    "disneyplus.com": ("DSNP",),
    "canalplus.com": ("CanalPlus",),
    "crave.ca": ("CRAVE",),
    "m6.fr": ("M6",),
    "m6plus.fr": ("M6",),
    "channel4.com": ("ALL4", "C4"),
    # JustWatch/TMDB still links 10 Play as 10play.com.au; the Downloader TEN service uses 10.com.au.
    "10play.com.au": ("TEN",),
    "10.com.au": ("TEN",),
    # 9Now: JustWatch AU often wraps www.9now.com.au behind 9now.app.link Branch redirects.
    "9now.com.au": ("NINE",),
}
CHANNEL_NAME = re.compile(r"\b(?:amazon\s+channel|apple\s+tv\s+channel|channels)\b", re.IGNORECASE)
# The host a Channel name sells through, and that host's own brand key (provider_brand).
CHANNEL_HOSTS = {
    r"\bamazon\s+channel\b": "primevideo",
    r"\bapple\s+tv\s+channel\b": "appletv",
}
# Amazon's and Apple's stores sell seasons; Prime Video and Apple TV+ subscriptions are ordinary services.
PURCHASE_NAME = re.compile(r"^(?:amazon\s+video|apple\s+tv\s+store|itunes)$", re.IGNORECASE)
# A network's own catch-up service, by its name's first words (Sonarr's network): what a series TMDB links to
# nowhere is offered, best code first. Extend per country.
NETWORKS = {
    "bbc": ("iP",),
    "cbbc": ("iP",),
    "channel 4": ("ALL4", "C4"),
    "e4": ("ALL4", "C4"),
    "more4": ("ALL4", "C4"),
    "itv": ("ITVX", "ITV"),
    "channel 5": ("MY5",),
    "u&": ("UKTV",),
    "abc (au)": ("iView", "AUBC"),
    "sbs": ("SBS",),
    "abc tv": ("iView", "AUBC"),
    "seven network": ("7plus", "SEVEN"),
    "nine network": ("NINE",),
    "network 10": ("TEN",),
    "tvnz": ("TVNZ",),
    # the same networks under the other names TVDB (Sonarr) and TMDB use: Australia's free-to-air channels and
    # their streaming services ("ABC" alone is TMDB's name for the US network, so not here)
    "abc iview": ("iView", "AUBC"),
    "abc kids": ("iView", "AUBC"),
    "sbs on demand": ("SBS",),
    "seven": ("7plus", "SEVEN"),
    "7plus": ("7plus", "SEVEN"),
    "7mate": ("7plus", "SEVEN"),
    "9": ("NINE",),
    "9now": ("NINE",),
    "10": ("TEN",),
    "10 play": ("TEN",),
    "10play": ("TEN",),
    "m6": ("M6",),
    "w9": ("M6",),
    "6ter": ("M6",),
}
# A network name another country's network also uses, by its first word: the country NETWORKS means by it.
SHARED_NETWORK_NAMES = {"abc": "au", "sbs": "au"}  # ABC (US); SBS (KR), Korea's


def provider_kind(name: str) -> str:
    """How TMDB names a watch offer: a service (Prime Video and Apple TV+ included), a channel inside
    Amazon/Apple, or a purchase from Amazon's or Apple's store."""
    text = str(name or "").strip()
    if CHANNEL_NAME.search(text):
        return "channel"
    if PURCHASE_NAME.fullmatch(text):
        return "purchase"
    return "native"


def provider_brand(name: str) -> str:
    """Collapse 'Paramount Plus' and 'Paramount+ Amazon Channel' to one brand key."""
    bare = CHANNEL_NAME.sub(" ", str(name or ""))
    text = re.sub(
        r"\b(?:amazon|apple\s*tv|with ads|premium|basic|standard|free)\b",
        " ",
        bare,
        flags=re.IGNORECASE,
    )
    key = lambda t: re.sub(r"[^a-z0-9]+", "", t.replace("+", " plus ").casefold())
    # Apple TV's own name is all host words: "Apple TV", "Apple TV+" and "Apple TV Amazon Channel" share one key.
    return k if (k := key(text)) not in ("", "plus") else key(bare).removesuffix("plus")


def site_name(host: str) -> str:
    """A site's own name, without subdomain or suffix: binge for binge.com.au, stan for play.stan.com.au."""
    parts = host.lower().split(".")
    second_level = len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("com", "co", "net", "org")
    return re.sub(
        r"[^a-z0-9]",
        "",
        parts[-3] if second_level else parts[-2] if len(parts) >= 2 else parts[0],
    )


def service_for_brand(name: str, domains: dict[str, str]) -> tuple[str, str] | None:
    """The installed service, and its site, of the brand a provider row names ("Binge Amazon Channel": BINGE at
    binge.com.au): a site whose own name is the brand, else one the brand starts with (Foxtel Now: foxtel)."""
    brand = provider_brand(name)
    if len(brand.removesuffix("plus")) < 3:  # too short to name a site safely
        return None
    sites = [(host, tag, site_name(host)) for host, tag in domains.items()]
    exact = {brand, brand.removesuffix("plus")}  # RTL+ at rtl.de
    for same in (
        lambda label: label in exact,
        lambda label: len(label) >= 4 and brand.startswith(label),
    ):
        if hit := next(((tag, host) for host, tag, label in sites if same(label)), None):
            return hit
    return None


def rank_watch_providers(providers: list[dict], logos: dict[str, dict] | None = None) -> list[dict]:
    """Calendar logos: each service in TMDB's order, never a Channel (a brand sold inside Amazon or Apple).

    A Channel row shows as its brand: dropped beside the brand's own row, else after the services with the brand's
    own logo from `logos` (provider_logos) or, unknown there, its name. Purchase rows never show.
    The schedule UI slices logos to three; this returns every ranked row for the tooltip.
    """
    rows = [
        {
            "name": p.get("name") or "",
            "logo": p.get("logo"),
            "kind": provider_kind(p.get("name") or ""),
            "brand": provider_brand(p.get("name") or ""),
            "section": p.get("section"),
        }
        for p in providers
    ]
    promos = channel_promos(rows)
    natives = [p for p in rows if p["kind"] == "native" and p["brand"] not in promos]
    brands = [
        {
            "name": (logos or {}).get(p["brand"], {}).get("name") or CHANNEL_NAME.sub("", p["name"]).strip(),
            "logo": (logos or {}).get(p["brand"], {}).get("logo"),
            "brand": p["brand"],
        }
        for p in rows
        if p["kind"] == "channel"
    ]
    out: list[dict] = []
    seen: set[str] = set()
    for p in natives + brands:  # TMDB order within each; a brand's own row wins over its Channel
        key = p["brand"] or p["name"]
        if key not in seen:
            seen.add(key)
            out.append({"name": p["name"], "logo": p["logo"]})
    return out


def channel_hosts(rows: list[dict]) -> set[str]:
    """The hosts (provider_brand keys: primevideo, appletv) that sell a Channel among these rows (name, kind)."""
    return {
        brand
        for r in rows
        if r["kind"] == "channel"
        for host, brand in CHANNEL_HOSTS.items()
        if re.search(host, r["name"], re.I)
    }


def channel_promos(rows: list[dict]) -> set[str]:
    """For the schedule, which has no links: the hosts whose own rows here are a Channel's free episode, Amazon or
    Apple listed only in the free section beside a Channel they host (Stick, Dexter: Resurrection on Prime Video).
    A subscription, an ad-supported tier (Prime Video with Ads) or any Stream listing is the host's own."""
    return {
        brand
        for brand in channel_hosts(rows)
        if all(r.get("section") == "free" for r in rows if r["kind"] == "native" and provider_brand(r["name"]) == brand)
    }


def provider_logos(providers: list[dict]) -> dict[str, dict]:
    """Each brand's own name and logo from TMDB's provider list (/watch/providers/tv), for a Channel-only brand."""
    out: dict[str, dict] = {}
    for p in providers:
        name = str(p.get("provider_name") or "")
        if provider_kind(name) == "native" and (brand := provider_brand(name)):
            out.setdefault(brand, {"name": name, "logo": logo_url(p.get("logo_path"))})
    return out


def prefer_download_links(links: list[dict], network: str = "") -> list[dict]:
    """The suggestions to show: never a Channel (only its brand, see brand_fallbacks), a purchase, or an
    audio-described or Auslan edition (its service is offered to find, see brand_fallbacks).

    TMDB homepage links are kept only when they are the series' network's catch-up service.
    Distinct URLs stay distinct chips, in JustWatch / first-country scrape order (a service linking several titles
    has them together, its series' own first: named_titles).
    """
    tagged = [
        {**link, "kind": "native"}
        for link in links
        # by its link too: a cache from before editions were flagged, kept while TMDB cannot be reached
        if link.get("kind") not in ("purchase", "channel")
        and not link.get("edition")
        and not accessible_edition(str(link.get("url") or ""))
    ]
    # TMDB's homepage is any page of any country's site: trusted only as the series' own network's catch-up.
    tagged = [l for l in tagged if l.get("found_by") != "homepage" or l.get("service") in network_services(network)]
    homes = {l["service"] for l in tagged if l.get("found_by") == "homepage" and not l.get("episode")}
    tagged = [l for l in tagged if not (l.get("episode") and l.get("service") in homes)]
    unique: dict[tuple, dict] = {}
    for link in tagged:
        key = (link.get("service"), link.get("url"))
        seen = unique.setdefault(key, link)
        seen["country"] = joined_countries(seen, link)
    return list(unique.values())


def joined_countries(*links: dict) -> str:
    """Their countries ("AU", "AU, GB"), each once, in first-seen order."""
    return ", ".join(dict.fromkeys(c for l in links for c in str(l.get("country") or "").split(", ") if c))


def brand_fallbacks(links: list[dict], shown: list[dict], domains: dict[str, str]) -> list[str]:
    """Installed services that a Channel row names, or that link only another edition of the show (audio-described,
    Auslan), and that no shown suggestion already covers: offered to find by hand. Resolved against the services
    installed now, so one added later is offered."""
    have = {l["service"] for l in shown}
    found = {
        b[0] for l in links if l.get("kind") == "channel" and (b := service_for_brand(l.get("provider") or "", domains))
    }
    # by its link too, as prefer_download_links: a cache from before editions were flagged
    found |= {
        t
        for l in links
        if (l.get("edition") or accessible_edition(str(l.get("url") or "")))
        and l.get("site")
        and (t := service_for(f"https://{l['site']}/", domains))
    }
    return sorted(found - have)


def network_services(network: str) -> tuple[str, ...]:
    """The service codes a network's catch-up may be under (BBC One: iP), by the network's first words."""
    return _network_services(str(network or "").lower().strip())


@functools.lru_cache(maxsize=512)
def _network_services(name: str) -> tuple[str, ...]:
    # TVDB tags a network by country when names clash ("ABC (US)", "Seven (AU)"): matched without its tag, unless the
    # tag is another country than the one a shared name means here
    tagged = re.search(r"\s*\(([a-z]{2})\)$", name)
    base = name[: tagged.start()] if tagged else name

    def fits(key: str) -> bool:
        if name == key:
            return True
        if tagged and SHARED_NETWORK_NAMES.get(key.split()[0], tagged[1]) != tagged[1]:
            return False
        return base == key or base.startswith(key + " ")

    return next((tags for key, tags in NETWORKS.items() if fits(key)), ())


def with_network_service(
    providers: list[dict], network: str, logos: dict[str, dict], domains: dict[str, str]
) -> list[dict]:
    """The schedule's services plus, first, the series' network's own installed catch-up service (Nine Network:
    9Now), as the series page offers it. Its logo is the TMDB provider whose site is that service's (brand_logos)."""
    installed = set(domains.values())
    tag = service_for_network(network, installed)
    if not tag:
        return providers
    # its sites' names: the site's own (abc for iview.abc.net.au) only whole, since ABC News shares it; the host's
    # first label (iview, 9now) also at either end of the provider's name (ABC iview)
    hosts = [host for host, t in domains.items() if t == tag]
    whole = {site_name(host) for host in hosts}
    ends = {re.sub(r"[^a-z0-9]", "", host.removeprefix("www.").split(".")[0]) for host in hosts}

    def fit(
        brand: str,
    ) -> int:  # the longest of its labels the provider's name is, or starts or ends with
        return max(
            (
                len(label)
                for label in whole | ends
                if brand == label
                or label in ends
                and len(label) >= 3
                and (brand.startswith(label) or brand.endswith(label))
            ),
            default=0,
        )

    # the most specific match: ABC iview by "iview" over ABC News by the generic "abc"
    score, own = max(
        ((fit(brand), p) for brand, p in logos.items()),
        key=lambda m: m[0],
        default=(0, None),
    )
    shown = {provider_brand(p.get("name") or "") for p in providers}
    if not score or provider_brand(own["name"]) in shown:
        return providers
    return [{"name": own["name"], "logo": own["logo"]}, *providers]


def service_for_network(network: str, installed: set[str]) -> str | None:
    """The installed service a network's catch-up is on (BBC One: iP)."""
    return next((t for t in network_services(network) if t in installed), None)


# A site's streaming brand, for services whose help names only their site (or an old brand). Extend per country.
def service_domains(services: list[dict] | None = None) -> dict[str, str]:
    """Map each site to the installed service for it: what the services name in their help (e.g. "https://crave.ca")
    first, then the SITES the help leaves out, under the code this Downloader has for them. A site with no installed
    service for it maps to nothing: a suggestion never names a service Downloader does not have."""
    services = sonarr_sync.all_services() if services is None else services
    installed = {s["tag"] for s in services}
    domains = {}
    for service in sorted(services, key=lambda s: s["tag"]):
        for url in re.findall(
            r"https?://[^\s,]+",
            " ".join(filter(None, [service.get("url"), service.get("help")])),
        ):
            try:
                host = (urlparse(url.rstrip(").;:")).hostname or "").removeprefix(
                    "www."
                )  # "(https://max.com)." in a help
            except ValueError:  # a service's help may hold a malformed URL ("https://[…]")
                continue
            if host and service["tag"] != "EXAMPLE":
                domains.setdefault(host, service["tag"])
    for site, tags in SITES.items():
        if site not in domains and (tag := next((t for t in tags if t in installed), None)):
            domains[site] = tag
    return domains


_DEFAULT_SERVICE_DOMAINS = service_domains


async def _service_domains_async(request: web.Request | None = None) -> dict[str, str]:
    """Compute site->service domains directly on the event loop unless tests monkeypatched ``service_domains``."""
    if service_domains is not _DEFAULT_SERVICE_DOMAINS:
        return await _run_ui_sync(service_domains)
    return service_domains(await _async_all_services(request))


def on_site(url: str, *sites: str) -> bool:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    return any(host == site or host.endswith("." + site) for site in sites)


def service_for(url: str, domains: dict[str, str]) -> str | None:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    return next(
        (tag for domain, tag in domains.items() if host == domain or host.endswith("." + domain)),
        None,
    )


def series_title(url: str) -> str:
    """What the service accepts as its title argument, when the watch link is not it. By the link's site, whatever
    the code of the service for it (Apple TV+ is ATV here, ATVP there)."""
    query = parse_qs(urlparse(url).query)
    if on_site(url, "tv.apple.com") and query.get("showId"):  # the link opens an episode; the show is in showId
        return query["showId"][0]
    if on_site(url, "tv.apple.com") and (show := re.search(r"/show/[^/]+/(umc\.cmc\.[a-z0-9]+)", url)):
        return show.group(1)  # the same show in every country's store
    if on_site(url, "hbomax.com", "max.com") and (show := re.search(r"/(show|movie)/([0-9a-f-]{36})", url)):
        # …/ch/en/show/<id>/s1/e1-…: HBO Max wants <type>/<id> right after the domain
        return f"https://play.hbomax.com/{show.group(1)}/{show.group(2)}"
    if on_site(url, "canalplus.com"):  # tracking and episode parameters; the /h/<id> path is what counts
        return url.split("?")[0]
    if on_site(url, "disneyplus.com"):  # drop the locale (/fr-fr/, /en-ca/…): one entity, one suggestion
        return re.sub(r"(disneyplus\.com)/[a-z]{2}-[a-z]{2}/", r"\1/", url)
    if on_site(url, "primevideo.com", "amazon.com", "amazon.fr", "amazon.de") and query.get(
        "gti"
    ):  # app.primevideo.com: not parsed
        return query["gti"][0]
    # These sites' links open one episode; the series page is in the path (an iPlayer episode's programme comes from
    # BBC's own programme page). From #12, by mj23au.
    path = urlparse(url).path
    if on_site(url, "bbc.co.uk") and (pid := re.search(r"/iplayer/episode/([a-z0-9]+)", path)):
        programme = bbc_programme(
            pid.group(1)
        )  # the episode's own when BBC's page can't tell: the link stays an episode's
        return f"https://www.bbc.co.uk/iplayer/episodes/{programme}" if programme != pid.group(1) else url
    if on_site(url, "channel4.com") and (show := re.match(r"/programmes/([a-z0-9-]+)", path)):
        return f"https://www.channel4.com/programmes/{show.group(1)}"
    if on_site(url, "itv.com") and (show := re.match(r"/watch/([a-z0-9-]+)/([a-z0-9]+)", path)):
        return f"https://www.itv.com/watch/{show.group(1)}/{show.group(2)}"
    if on_site(url, "channel5.com") and (show := re.match(r"/(?:show/)?([a-z0-9-]+)", path)):
        return f"https://www.channel5.com/show/{show.group(1)}"
    if on_site(url, "paramountplus.com") and (
        show := re.match(r"(?:/[a-z]{2})?/shows/(?!video/)([A-Za-z0-9_-]+)", path)
    ):
        return f"https://www.paramountplus.com/shows/{show.group(1)}/"
    if on_site(url, "7plus.com.au") and (show := re.match(r"/([a-z0-9-]+)/?$", path)):
        # ?episode-id= makes SEVEN fetch that one episode; the show is the path alone
        return f"https://7plus.com.au/{show.group(1)}"
    if on_site(url, "iview.abc.net.au") and (show := re.match(r"/show/([A-Za-z0-9_-]+)", path)):
        # …/show/<slug>/series/1/video/<id> opens one episode; AUBC lists the whole show from /show/<slug>
        return f"https://iview.abc.net.au/show/{show.group(1)}"
    if on_site(url, "sbs.com.au") and (show := re.match(r"/ondemand/tv-series/([a-z0-9-]+)", path)):
        return f"https://www.sbs.com.au/ondemand/tv-series/{show.group(1)}"
    if on_site(url, "u.co.uk") and (show := re.match(r"/shows/([a-z0-9-]+)", path)):
        return f"https://u.co.uk/shows/{show.group(1)}/watch-online"
    if on_site(url, "10play.com.au", "10.com.au"):
        ten_reserved = r"(?!show(?:/|$)|movie(?:/|$)|live(?:/|$)|sport(?:/|$)|news(?:/|$)|search(?:/|$))"
        if match := re.match(r"/show/([a-z0-9-]+)/(sh[a-z0-9]+)/?$", path):
            return f"https://10.com.au/show/{match.group(1)}/{match.group(2)}"
        if match := re.match(r"/movie/([a-z0-9-]+)/(mv[a-z0-9]+)/?$", path):
            return f"https://10.com.au/movie/{match.group(1)}/{match.group(2)}"
        if match := re.match(r"/show/([a-z0-9-]+)(?:/[a-z0-9-]+/[a-z0-9-]+/video/[a-z0-9]+)?/?$", path):
            return f"https://10.com.au/show/{match.group(1)}"
        if match := re.match(r"/movie/([a-z0-9-]+)(?:/video/[a-z0-9]+)?/?$", path):
            return f"https://10.com.au/movie/{match.group(1)}"
        if match := re.match(rf"/{ten_reserved}([a-z0-9-]+)/(sh[a-z0-9]+)/video/[a-z0-9]+/?$", path):
            return f"https://10.com.au/show/{match.group(1)}/{match.group(2)}"
        if match := re.match(rf"/{ten_reserved}([a-z0-9-]+)/(mv[a-z0-9]+)/video/[a-z0-9]+/?$", path):
            return f"https://10.com.au/movie/{match.group(1)}/{match.group(2)}"
        if show := re.match(rf"/{ten_reserved}([a-z0-9-]+)(?:/|$)", path):
            # JustWatch episode links on 10play.com.au; TEN wants the 10.com.au show page.
            return f"https://10.com.au/{show.group(1)}"
    if on_site(url, "9now.com.au") and (show := re.match(r"/([a-z0-9-]+)(?:/|$)", path)):
        # JustWatch may link a season or episode; NINE wants the show page.
        return f"https://www.9now.com.au/{show.group(1)}"
    return url


bbc_programmes: dict[str, str] = {}  # an iPlayer episode's pid -> its brand's (or its series')


def bbc_programme(pid: str) -> str:
    """The programme an iPlayer episode belongs to, from bbc.co.uk/programmes/<pid>.json: its brand, else its series;
    the episode itself when the page can't tell (then flagged as an episode link: see episode_link)."""
    if pid not in bbc_programmes:
        try:
            node = requests.get(f"https://www.bbc.co.uk/programmes/{pid}.json", timeout=10).json()["programme"]
            top = pid
            while node:
                top = node.get("pid") or top
                node = (node.get("parent") or {}).get("programme")
            if not re.fullmatch(r"[a-z0-9]+", top):
                return pid
            bbc_programmes[pid] = top
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return pid  # not kept: asked again next time
    return bbc_programmes[pid]


def episode_link(url: str) -> bool:
    """A link that still opens one episode once normalised: HBO Max's /video/watch/<id> (its show can't be told
    without logging in), an iPlayer episode whose programme page couldn't be read."""
    path = urlparse(url).path
    return (on_site(url, "hbomax.com", "max.com") and path.startswith("/video/watch/")) or (
        on_site(url, "bbc.co.uk") and path.startswith("/iplayer/episode/")
    )


def unwrap(url: str) -> str:
    """The service's own URL behind an affiliate redirect.

    Disney+ links go through disneyplus.bn5x.net/c/…?u=<the real URL>, a domain no
    service claims; without this, Disney+ never showed up in the suggestions.
    9Now JustWatch links go through 9now.app.link with $desktop_url / $canonical_url.
    """
    for _ in range(3):
        query = parse_qs(urlparse(url).query)
        # $desktop_url before $canonical_url: Branch's desktop target is the show page we want.
        inner = next(
            (
                query[k][0]
                for k in ("u", "url", "murl", "$desktop_url", "$canonical_url")
                if query.get(k) and query[k][0].startswith("http")
            ),
            None,
        )
        if not inner:
            break
        url = inner
    return url


TMDB_PAGES = threading.Lock()  # TMDB's site answers 429 to a burst: its pages are fetched one at a time
TMDB_GAP = 0.4  # seconds between two of them
# Its own name: TMDB's site answers 403 to a client calling itself a browser ("Mozilla/5.0") that does not
# talk like one, and lets an honest one through
BUILD = sonarr_sync.env("BUILD").strip()  # a test build of a branch ("features-aed807a"); a release: empty
TMDB_HEADERS = {"User-Agent": f"DownStream/{__version__} (+https://github.com/threadalus/DownStream)"}
tmdb_last = 0.0


def tmdb_page(url: str, params: dict) -> requests.Response:
    """A page of TMDB's site, politely: one at a time, a short gap between them, and on a
    429 a wait (its Retry-After, else a growing one) before asking again."""
    global tmdb_last
    for attempt in range(4):
        with TMDB_PAGES:
            time.sleep(max(0.0, tmdb_last + TMDB_GAP - time.monotonic()))
            r = requests.get(url, params=params, headers=TMDB_HEADERS, timeout=20)
            tmdb_last = time.monotonic()
            if r.status_code != 429 or attempt == 3:
                r.raise_for_status()
                return r
            wait = r.headers.get("Retry-After", "")
            time.sleep(min(float(wait), 30) if wait.replace(".", "", 1).isdigit() else 2 * (attempt + 1))


CRAVE_LOCK = threading.Lock()
crave_ids: dict[str, str] = {}  # series slug: id, from Crave's sitemap
crave_read = 0.0


def crave_sitemap() -> dict[str, str]:
    """Crave's series, slug to id, from its sitemap: readable from anywhere, unlike its API."""
    global crave_ids, crave_read
    with CRAVE_LOCK:
        if crave_ids and time.monotonic() - crave_read < 86400:
            return crave_ids
        try:
            index = requests.get("https://www.crave.ca/sitemap.xml", timeout=20).text
            found: dict[str, str] = {}
            for part in re.findall(
                r"<loc>(https://www\.crave\.ca/crave-media-sitemap-\d+\.xml)</loc>",
                index,
            ):
                page = requests.get(part, timeout=20)
                page.raise_for_status()
                for slug, id_ in re.findall(r"/en/series/([a-z0-9-]+)-(\d+)</loc>", page.text):
                    found.setdefault(slug, id_)  # ponytail: two series with one slug take the first; none seen so far
        except requests.RequestException:
            return crave_ids  # the last good list, never an empty one
        if found:
            crave_ids, crave_read = found, time.monotonic()
        return crave_ids


def crave_series(url: str) -> str | None:
    """The series page of a Crave episode link: …/play/<series>/<episode>-<id> names the series."""
    slug = re.search(r"/play/([a-z0-9-]+)/", url)
    series_id = slug and crave_sitemap().get(slug.group(1))
    lang = "fr" if "/fr/" in url else "en"
    return f"https://www.crave.ca/{lang}/series/{slug.group(1)}-{series_id}" if series_id else None


# TMDB's watch page groups JustWatch clicks under <h3>Stream</h3> / Free / Ads vs Buy / Rent.
# Buy and Rent are purchases, not Downloader subscription downloads; Channel packaging sits under Stream.
STREAM_SECTIONS = frozenset({"stream", "free", "ads"})
# Anchor title="Watch Fire Country on Paramount+ Amazon Channel" (or Buy/Rent/Stream … on …).
CLOCK_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")  # HH:MM, 24-hour
OFFER_ON = re.compile(r"\b(?:Watch|Stream|Buy|Rent)\s+.+\s+on\s+(.+)$", re.IGNORECASE)


def usable_title_url(url: str) -> bool:
    """Drop bare site homes (JustWatch's Apple Channel row often links only tv.apple.com)."""
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        return False
    path = (parsed.path or "").rstrip("/")
    return bool(path or parsed.query)


def offer_provider_name(title: str) -> str:
    """Provider name from a TMDB JustWatch anchor title, else the whole title."""
    text = str(title or "").strip()
    match = OFFER_ON.search(text)
    return match.group(1).strip() if match else text


def tmdb_links(tmdb_id: int, country: str, domains: dict[str, str]) -> list[dict]:
    """Service URLs from TMDB's "where to watch" page: its JustWatch links carry them in `r`.

    Only Stream / Free / Ads rows: Buy and Rent are ignored (same split as TMDB's watch/providers API).
    Kind comes from the anchor title ("… on Paramount+ Amazon Channel"), falling back to the URL host.
    """
    r = tmdb_page(f"https://www.themoviedb.org/tv/{tmdb_id}/watch", {"locale": country})
    links = []
    sections = re.findall(
        r'<div class="ott_provider">\s*<h3>([^<]+)</h3>(.*?)(?=<div class="ott_provider">|$)',
        r.text,
        flags=re.S | re.I,
    )
    # No ott_provider headings: skip rather than mix Buy into Stream (markup change).
    for section, body in sections:
        if section.strip().casefold() not in STREAM_SECTIONS:
            continue
        for attrs in re.findall(r"<a\b([^>]*)>", body, flags=re.I):
            href = re.search(r'href="(https://click\.justwatch\.com/[^"]+)"', attrs)
            if not href:
                continue
            url = unwrap(parse_qs(urlparse(href.group(1).replace("&amp;", "&")).query).get("r", [""])[0])
            title_attr = re.search(r'title="([^"]*)"', attrs)
            name = offer_provider_name(title_attr.group(1)) if title_attr else ""
            kind = provider_kind(name) if name else "native"
            if kind == "purchase":
                continue
            if kind == "channel":
                # Amazon/Apple refuse a Channel title without that add-on: never offered, only its brand, which is
                # searched on its own service (searched_in_place) or offered to find (brand_fallbacks)
                link = {
                    "service": service_for(url, domains),
                    "url": series_title(url),
                    "country": country,
                    "site": urlparse(url).hostname,
                    "kind": "channel",
                    "provider": name,
                }
                if brand := service_for_brand(name, domains):
                    link.update(brand_service=brand[0], brand_site=brand[1])
                links.append(link)
                continue
            if not usable_title_url(url):
                continue
            service = service_for(url, domains)
            if service:
                # its site kept: the code for it may change (another Downloader, a service renamed), the site does not
                link = {
                    "service": service,
                    "url": series_title(url),
                    "country": country,
                    "provider": name,
                    "site": urlparse(url).hostname,
                    "kind": kind,
                    "section": section.strip().casefold(),
                }
                if on_site(url, "crave.ca") and "/play/" in url:
                    # Crave's link opens one episode and holds no series id (…/series/<slug>-<id>)
                    if series := crave_series(url):
                        link["url"] = series
                    else:  # the page asks for the series URL
                        link["needs_series_url"] = True
                elif still_episode(link["url"]):
                    link["episode"] = True  # dropped below when the same service also links the series
                if accessible_edition(
                    url
                ):  # searched by title as an episode link is; never shown (prefer_download_links)
                    link.update(edition=True, episode=True)
                links.append(link)
    # A Channel's free episode listed as its host's own (Stick's as "Amazon Prime Video"): a host title listed only in
    # Free beside a Channel it hosts. Judged per title, as links tell titles apart (Prime's own title in Stream stays),
    # and on this country's page alone so that another country's subscription cannot be mistaken for it.
    hosts = channel_hosts([{**l, "name": l["provider"]} for l in links])
    sections: dict[tuple, set] = {}
    for l in links:
        if l["kind"] == "native":
            sections.setdefault((l["service"], l["url"]), set()).add(l.get("section"))
    links = [
        l
        for l in links
        if not (
            l["kind"] == "native"
            and provider_brand(l["provider"]) in hosts
            and sections[(l["service"], l["url"])] == {"free"}
        )
    ]
    # TMDB's own Homepage link: often the network's catch-up (Paramedics: 9now.com.au) that JustWatch omits.
    anchor = re.search(r'<a\b[^>]*title="Visit Homepage"[^>]*>', r.text, flags=re.I)
    homepage = re.search(r'href="([^"]+)"', anchor.group(0)) if anchor else None
    try:  # TMDB's users type the homepage: one that will not parse is ignored
        url = unwrap(homepage.group(1).replace("&amp;", "&")) if homepage else ""
        service = service_for(url, domains) if url and usable_title_url(url) else None
    except ValueError:
        service = None
    if service and service not in series_linked([l for l in links if not l.get("needs_series_url")]):
        link = {
            "service": service,
            "url": series_title(url),
            "country": country,
            "site": urlparse(url).hostname,
            "kind": "native",
            "found_by": "homepage",
        }
        if still_episode(link["url"]):
            link["episode"] = True
        if accessible_edition(url):
            link.update(edition=True, episode=True)
        links.append(link)
    return links


# Another edition of the show on its service (Binge's audio-description-<show>, SBS's and iview's <show>-auslan),
# by a whole word of its link: Downloader would download that edition, so it is never filled in.
ACCESSIBLE_EDITION = re.compile(r"(?:^|[/_-])(?:auslan|audio[_-]descri(?:ption|bed))(?=[/._-]|$)")


def accessible_edition(url: str) -> bool:
    return bool(ACCESSIBLE_EDITION.search(unquote(urlparse(url).path).lower()))  # audio%2Ddescription too


def still_episode(url: str) -> bool:
    """A link that opens one episode even once normalised."""
    return (
        bool(re.search(r"-episode-\d+|episodeId=", url))
        or (on_site(url, "hayu.com") and bool(re.match(r"/show/episode/\d+", urlparse(url).path)))
        or episode_link(url)
    )


def merge_countries(found: list[list[dict]]) -> list[dict]:
    """One link per service and URL across the countries' scrapes, listing its countries. A JustWatch listing
    outranks the same URL found only as a TMDB homepage, so the homepage check cannot drop it."""
    unique: dict[tuple, dict] = {}
    for link in (link for links in found for link in links):
        # Channels on one shared link (a bare tv.apple.com) are different brands
        key = (
            link["service"],
            link["url"],
            link.get("provider") if link.get("kind") == "channel" else None,
        )
        seen = unique.setdefault(key, {**link, "country": ""})
        seen["country"] = joined_countries(seen, link)
        if seen.get("found_by") == "homepage" and link.get("found_by") != "homepage":
            unique[key] = {
                **link,
                "country": seen["country"],
            }  # JustWatch's own row: kind, episode flags
    return list(unique.values())


def series_linked(links: list[dict]) -> set[str]:
    """Services that link the series itself. A Channel row links its host, not the series. A TMDB homepage does
    not count: it is trusted only after the network check (prefer_download_links), so an episode link stays to be
    searched until then."""
    return {
        l["service"]
        for l in links
        if not l.get("episode") and l.get("found_by") != "homepage" and l.get("kind") != "channel"
    }


def without_covered_episodes(links: list[dict]) -> list[dict]:
    """Drop an episode link once its service also links the series."""
    covered = series_linked(links)
    return [l for l in links if not (l.get("episode") and l["service"] in covered)]


def series_network(tmdb_id: str, given: str, *, pending: dict | None = None) -> str:
    """Sonarr's network for the series, else the TMDB network the calendar cached."""
    if given:
        return given
    entry = pending if pending is not None else _read_tmdb_network(tmdb_id)
    return str((entry or {}).get("name") or "")


_json_cache: dict[Path, tuple[tuple, object]] = {}
_json_cache_lock = threading.Lock()


def read_json_cached(path: Path, default, *, strict: bool = False, invalid_raises: bool = False):
    """Read-only JSON cache keyed by file_stamp(path); callers must not mutate the returned value."""
    try:
        stamp = file_stamp(path)
    except OSError as error:
        _invalidate_json_cache(path)
        if strict and not isinstance(error, FileNotFoundError):
            raise
        return default
    with _json_cache_lock:
        hit = _json_cache.get(path)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    parsed = read_json(path, default, strict=strict, invalid_raises=invalid_raises)
    if parsed is not default:
        with _json_cache_lock:
            _json_cache[path] = (stamp, parsed)
    return parsed


def _invalidate_json_cache(path: Path) -> None:
    with _json_cache_lock:
        _json_cache.pop(path, None)


def _load_config_cached() -> Mapping[str, object]:
    """Read-only view of the active ConfigStore snapshot (reparsed only when path or stamp changes)."""
    return sonarr_sync.current_coordinator().config_store.read_raw()


def _read_config_raw() -> Mapping[str, object]:
    """Read-only view of the parsed config without deep-copying every series; honors monkeypatched read_config."""
    if read_config is not _READ_CONFIG_IMPL:
        return read_config()
    return _load_config_cached()


def read_auth(coordinator: JobCoordinator | None = None) -> dict:
    """Read-only shallow copy of auth settings for per-request middleware without deep-copying all series."""
    active = sonarr_sync.current_coordinator(coordinator)
    if read_config is not _READ_CONFIG_IMPL:
        with sonarr_sync.on_coordinator(active):
            return dict(read_config().get("auth") or {})
    return active.config_store.read_auth()


def read_config(coordinator: JobCoordinator | None = None) -> dict:
    """The whole config, secrets included: only for the server's own use. Parsed again only when the
    file changed (every request reads it), a copy each time: callers change what they get."""
    return sonarr_sync.current_coordinator(coordinator).config_store.read_normalized(ladders_fn=sonarr_sync.ladders)


_READ_CONFIG_IMPL = read_config


def _read_config_readonly(coordinator: JobCoordinator | None = None) -> Mapping:
    if read_config is not _READ_CONFIG_IMPL:
        return read_config(coordinator) if coordinator is not None else read_config()
    coord = sonarr_sync.current_coordinator(coordinator)
    return coord.config_store.read_normalized_readonly(ladders_fn=sonarr_sync.ladders)


SECRET_SETTINGS = (
    "sonarr_api_key",
    "radarr_api_key",
    "tmdb_api_key",
    "backup_remote_secret",
    "backup_passphrase",
)
MASK = "•••"  # what stands for a secret the browser never gets
OPTION_LEVELS = ("options", "service_options")


# Webhook paths that name the app, not a secret; any other path may be one (an ntfy topic is the whole secret)
PLAIN_WEBHOOK_PATHS = {
    "discord.com": "api/webhooks/",
    "discordapp.com": "api/webhooks/",
    "hooks.slack.com": "services/",
}


def masked_url(url: str) -> str:
    """A notification address as the browser gets it: its app still shows (scheme, host, and a known webhook
    path), its tokens never do. Its #ref finds the real one again on save and test."""
    ref = hashlib.sha256(url.encode()).hexdigest()[:10]
    scheme, sep, rest = url.partition("://")
    keep = ""
    if sep and scheme.lower() in ("http", "https"):
        host, _, path = rest.partition("/")
        host = host.rpartition("@")[2]
        name = host.partition(":")[0].lower()
        plain = next(
            (p for h, p in PLAIN_WEBHOOK_PATHS.items() if (name == h or name.endswith("." + h)) and path.startswith(p)),
            "",
        )
        keep = host + "/" + plain
    return f"{scheme}://{keep}{MASK}#{ref}" if sep else f"{MASK}#{ref}"


def real_url(url: str, saved: list[str]) -> str:
    """The address a masked one stands for, among those saved; a new one as typed."""
    if MASK not in url:
        return url
    found = next((u for u in saved if masked_url(u) == url), None)
    if found is None:
        raise web.HTTPBadRequest(text="A notification address changed meanwhile: reload the page")
    return found


def masked_options(opts: dict) -> dict:
    return {k: options.HIDDEN.sub(f"//{MASK}@", v) if isinstance(v, str) else v for k, v in (opts or {}).items()}


def real_options(opts: dict, saved: dict, *, dl: bool = True) -> dict:
    """Options from the browser, a proxy's masked credentials put back from the saved value."""
    out = {}
    for k, v in (opts or {}).items():
        if isinstance(v, str) and f"//{MASK}@" in v:
            old = (saved or {}).get(k)
            if not isinstance(old, str) or masked_options({k: old})[k] != v:
                raise web.HTTPBadRequest(text=f"Type the proxy's credentials of {k} again")
            v = old
        elif (
            dl
            and k in options.EXPLICIT_EMPTY_LIST_FLAGS
            and isinstance(v, str)
            and v.strip()
            and not options.convert(v, "list")
            and (saved or {}).get(k) == v
        ):
            # Legacy saved comma-only priority lists previously cleared the list; normalize them so unrelated saves succeed.
            v = {"clear": True}
        out[k] = v
    return out


def real_series(show: dict, before: dict | None, was: dict) -> None:
    """A series from the browser, its proxies' masked credentials put back from the saved series `before`. `was`: each
    Sonarr's saved name by the name the browser gives it (renamed), for the options the series adds for its copies."""
    prev_primary = before
    if isinstance((before or {}).get("sources"), list):
        primary_key = sources.listing_key(show)
        prev_primary = next(
            (s for s in before["sources"] if isinstance(s, dict) and sources.listing_key(s) == primary_key),
            before,
        )
    for level in OPTION_LEVELS:
        prev_level = (before or {}).get(level) if level == "options" else (prev_primary or {}).get(level)
        show[level] = real_options(show.get(level), prev_level, dl=level == "options")
    if isinstance(show.get("fallback"), dict):
        show["fallback"]["service_options"] = real_options(
            show["fallback"].get("service_options"),
            ((before or {}).get("fallback") or {}).get("service_options"),
            dl=False,
        )
    for name, per in (show.get("sonarrs") or {}).items() if isinstance(show.get("sonarrs"), dict) else ():
        for level in OPTION_LEVELS:  # the options this series adds for another Sonarr's copies
            if isinstance(per, dict) and level in per:
                per[level] = real_options(
                    per.get(level),
                    (((before or {}).get("sonarrs") or {}).get(was.get(name, name)) or {}).get(level),
                    dl=level == "options",
                )
    if isinstance(show.get("sources"), list):
        prev_sources = [s for s in ((before or {}).get("sources") or []) if isinstance(s, dict)]
        if not prev_sources and isinstance(before, dict):
            if before.get("service") and before.get("title"):
                prev_sources.append(before)
            if (
                isinstance(before.get("fallback"), dict)
                and before["fallback"].get("service")
                and before["fallback"].get("title")
            ):
                prev_sources.append(before["fallback"])
        by_listing = {sources.listing_key(s): s for s in prev_sources}
        by_service_counts = collections.Counter(str(s.get("service") or "").strip() for s in prev_sources)
        by_service = {
            str(s.get("service") or "").strip(): s
            for s in prev_sources
            if by_service_counts[str(s.get("service") or "").strip()] == 1
        }
        for src in show["sources"]:
            if not isinstance(src, dict):
                continue
            svc = str(src.get("service") or "").strip()
            prev_src = by_listing.get(sources.listing_key(src)) or by_service.get(svc)
            for level in OPTION_LEVELS:
                if level in src and isinstance(src.get(level), dict):
                    src[level] = real_options(
                        src.get(level),
                        (prev_src or {}).get(level),
                        dl=level == "options",
                    )


def sonarr_was(given, saved: list | None) -> dict:
    """Each Sonarr's saved name by the name the browser gives it, for real_series. Renamed, it is found by its address;
    given a new address, by its name. Its name and its address naming two saved Sonarrs (one removed, the other moved
    onto its name or address in the same edit): None, no guess, its masked proxy passwords are asked for again rather
    than another Sonarr's put back."""
    before_sonarrs = {o.get("name"): o for o in saved or []}
    was = {}
    for i in given if isinstance(given, list) else []:  # unchecked: only each entry's name and address are read
        if not isinstance(i, dict):
            continue
        name, url = (
            str(i.get("name") or "").strip(),
            str(i.get("url") or "").strip().rstrip("/"),
        )
        by_url = next((o for o in before_sonarrs.values() if url and o.get("url") == url), None)
        by_name = before_sonarrs.get(name)
        if by_url and by_name and by_url is not by_name:
            was[name] = None
        elif old := by_url or by_name:
            was[name] = old.get("name")
    return was


def real_config(body: dict, saved: dict) -> None:
    """What the browser sends back, its masked secrets replaced by the saved ones."""
    body["defaults"] = real_options(body.get("defaults"), saved["defaults"])
    for service, levels in (body.get("service_defaults") or {}).items():
        for level in OPTION_LEVELS:
            levels[level] = real_options(
                levels.get(level),
                (saved["service_defaults"].get(service) or {}).get(level),
                dl=level == "options",
            )
    given = (body.get("settings") or {}).get("sonarrs") if isinstance(body.get("settings"), dict) else None
    was = sonarr_was(given, saved["settings"].get("sonarrs"))  # the list's shape is checked later, by check_sonarrs
    for key, show in (body.get("series") or {}).items():
        real_series(show, saved["series"].get(int(key)) if str(key).isdigit() else None, was)
    notifications = body.get("notifications") or {}
    urls = [t["url"] for t in sonarr_sync.notification_targets(saved["notifications"])]
    for target in notifications.get("targets") or []:
        target["url"] = real_url(str(target.get("url") or ""), urls)


def _public_config_cached(coord: JobCoordinator, config: Mapping | None = None) -> dict:
    """Keep the masked response paired with the exact snapshot used by the rest of the page."""
    with sonarr_sync.on_coordinator(coord):
        if config is None:
            config = _read_config_readonly()
        if read_config is not _READ_CONFIG_IMPL:
            return public_config(config)
        store = coord.config_store
        key = (store.snapshot().generation, store.settings_env_signature())
        cached = coord._public_config_cache
        if cached is not None and cached[0] == key and cached[1] is config:
            return cached[2]
        public = public_config(config)
        coord._public_config_cache = (key, config, public)
        return public


def public_config(config: Mapping) -> dict:
    """What the browser gets: no password hash, and API keys only as "set" or not."""
    settings = _plain_json(sonarr_sync.load_settings(config))
    config = _plain_json(config)
    shown = {k: v for k, v in settings.items() if k not in SECRET_SETTINGS}
    shown.update({f"{k}_set": bool(settings.get(k)) for k in SECRET_SETTINGS})
    shown["downloader_mode"] = "local"
    shown["downloader_url"] = ""
    shown["downloader_command"] = ""
    shown["downloader_api_key_set"] = False
    shown["backends"] = []
    shown["workers"] = [
        {**{k: v for k, v in w.items() if k != "api_key"}, "api_key_set": bool(w.get("api_key"))}
        for w in settings.get("workers") or []
    ]
    shown["sonarrs"] = [
        {
            **{k: v for k, v in i.items() if k != "api_key"},
            "api_key_set": bool(i.get("api_key")),
        }
        for i in settings.get("sonarrs") or []
    ]
    notifications = {
        **config["notifications"],
        "targets": [
            {**t, "url": masked_url(t["url"])} for t in sonarr_sync.notification_targets(config["notifications"])
        ],
    }
    notifications.pop("discord_webhook", None)
    notifications.pop("urls", None)
    # a proxy's credentials in options stay on the server too
    service_defaults = {
        svc: {**lv, **{level: masked_options(lv.get(level)) for level in OPTION_LEVELS}}
        for svc, lv in config["service_defaults"].items()
    }
    series = {
        key: {
            **show,
            **{level: masked_options(show.get(level)) for level in OPTION_LEVELS if level in show},
            **(
                {
                    "fallback": {
                        **show["fallback"],
                        "service_options": masked_options(show["fallback"].get("service_options")),
                    }
                }
                if show.get("fallback")
                else {}
            ),
            **(
                {
                    "sources": [
                        {
                            **src,
                            **{level: masked_options(src.get(level)) for level in OPTION_LEVELS if level in src},
                        }
                        if isinstance(src, dict)
                        else src
                        for src in show["sources"]
                    ]
                }
                if isinstance(show.get("sources"), list)
                else {}
            ),
            **(
                {
                    "sonarrs": {
                        name: {
                            **per,
                            **{level: masked_options(per.get(level)) for level in OPTION_LEVELS if level in per},
                        }
                        if isinstance(per, dict)
                        else per
                        for name, per in show["sonarrs"].items()
                    }
                }
                if isinstance(show.get("sonarrs"), dict)
                else {}
            ),
            **(
                {"release_zone": ""}  # typed by hand, a zone the server does not read: the page shows local time too
                if show.get("release_zone") and str(show["release_zone"]) not in sonarr_sync.release_zones()
                else {}
            ),
        }
        for key, show in config["series"].items()
    }
    movies = {
        key: {**film, **{level: masked_options(film.get(level)) for level in OPTION_LEVELS if level in film}}
        if isinstance(film, dict)
        else film
        for key, film in (config.get("movies") or {}).items()
    }
    public = {
        **{k: v for k, v in config.items() if k not in ("auth", "settings")},
        "settings": shown,
        "notifications": notifications,
        "defaults": masked_options(config["defaults"]),
        "service_defaults": service_defaults,
        "series": series,
        "movies": movies,
    }
    return {**public, "versions": unit_versions(public)}


def config_units(public: dict) -> dict:
    """The parts a page saves on their own: each section, and each series ("series:<tvdb>")."""
    units = {k: v for k, v in public.items() if k not in ("series", "versions")}
    units.update({f"series:{k}": v for k, v in (public.get("series") or {}).items()})
    return units


UNIT_SEEN: dict[str, object] = {}  # the parts as pages got them, by fingerprint: what a later save changed from
UNIT_SEEN_MAX = 5000
UNIT_SEEN_LOCK = threading.Lock()


def unit_versions(public: dict) -> dict:
    """A short fingerprint of each part as the page got it: a save says which parts it changed and from which version."""
    versions = {}
    entries: list[tuple[str, object]] = []
    for unit, value in config_units(public).items():
        text = json.dumps(value, sort_keys=True, default=str)
        versions[unit] = digest = hashlib.sha256(text.encode()).hexdigest()[:12]
        entries.append((digest, json.loads(text)))
    with UNIT_SEEN_LOCK:
        for digest, parsed in entries:
            UNIT_SEEN[digest] = parsed
        while len(UNIT_SEEN) > UNIT_SEEN_MAX:  # the oldest first (insertion order)
            UNIT_SEEN.pop(next(iter(UNIT_SEEN)))
    return versions


def merge_unit(base, mine, now):
    """A part the page changed while it changed here too: key by key from the version the page started from, the
    page's changes over the saved ones. None when both changed the same key differently (or nothing to go by)."""
    if mine == now:
        return mine
    if not (isinstance(base, dict) and isinstance(mine, dict) and isinstance(now, dict)):
        return None
    out = {}
    for key in {**base, **mine, **now}:
        b, m, n = base.get(key), mine.get(key), now.get(key)
        if m == b:
            v = n
        elif n in (b, m):
            v = m
        else:
            return None
        if v is not None:
            out[key] = v
    return out


def merge_page_changes(body: dict, current: dict) -> None:
    """A page sends its whole config, but only the parts it changed (body["changed"]) are taken from it; the others
    stay as saved, so a tab opened before another change no longer writes old settings back. A part changed both
    here and elsewhere since the page loaded it is merged key by key; the same key changed both ways is a conflict.
    A body without "changed" (an old page script, a client posting its whole copy) is refused: it would write every
    part back, the series and settings another device changed with them."""
    if not isinstance(body.get("changed"), list):
        raise web.HTTPConflict(text="This page is out of date. Reload it, then make your change again.")
    changed, base = {str(u) for u in body.pop("changed")}, body.pop("base", None) or {}
    norm = lambda v: json.loads(json.dumps(v, sort_keys=True, default=str))
    now = norm(config_units(current))
    versions = unit_versions(current)
    mine = norm(
        config_units(
            {
                **body,
                "series": {str(k): v for k, v in (body.get("series") or {}).items()},
            }
        )
    )
    taken, clash = {}, []
    for unit in changed:
        if unit not in mine and unit not in now:
            continue
        if base.get(unit) == versions.get(unit):
            taken[unit] = mine.get(unit)
        else:
            with UNIT_SEEN_LOCK:
                seen_base = UNIT_SEEN.get(base.get(unit))
            if (merged := merge_unit(seen_base, mine.get(unit), now.get(unit))) is not None:
                own, saved = mine.get(unit), now.get(unit)
                if (
                    unit.startswith("series:")
                    and isinstance(merged, dict)
                    and isinstance(own, dict)
                    and isinstance(saved, dict)
                    and (merged.get("service"), str(merged.get("title")))
                    != (saved.get("service"), str(saved.get("title")))
                ):
                    for key in (
                        "release_time",
                        "release_day",
                        "release_zone",
                    ):  # learnt for (or the clock of) the source it had, not the one picked here
                        if key not in own:
                            merged.pop(key, None)
                taken[unit] = merged
            else:  # the same key changed both ways, or a series taken out here and changed elsewhere
                clash.append(unit)
    if clash:
        if all(u.startswith("series:") for u in clash):
            raise web.HTTPConflict(
                text="This series was changed elsewhere since this page was loaded. Reload the page, then make your change again."
            )
        raise web.HTTPConflict(
            text="These settings were changed elsewhere since this page was loaded. Reload the page, then make your change again."
        )
    for section in [k for k in now if not k.startswith("series:")]:
        body[section] = taken[section] if section in taken else current[section]
    series = {str(k): v for k, v in (current.get("series") or {}).items()}
    for unit, value in taken.items():
        if unit.startswith("series:"):
            if value is None:
                series.pop(unit.split(":", 1)[1], None)  # taken out of DownStream on this page
            else:
                series[unit.split(":", 1)[1]] = value
    body["series"] = series


def tmdb_error(e: requests.RequestException) -> str:
    """A TMDB failure in words, never its URL: TMDB takes the API key in the query, and an error
    message quoting the URL showed it in the page and the logs."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    if status == 404:
        return "TMDB has no series with this id: Sonarr's TMDB id may be wrong"
    if status == 401:
        return "TMDB refused the API key"
    if status:
        return f"TMDB answered {status}"
    return f"TMDB is unreachable ({type(e).__name__})"


def tmdb_key() -> str:
    return sonarr_sync.current_coordinator().settings().get("tmdb_api_key") or ""


CONFIG_LOCK = CONFIG_STORE.lock  # a Save and the sync's own writes (a learned release time) read and write it whole


def _yaml11_safe_str(val: str):
    """Quote strings that PyYAML 1.1 would implicitly parse as non-str (e.g. 'off', '21:00', '2026-10-01')."""
    if not val or "\n" in val or "\r" in val:
        return val
    if yaml.SafeLoader("").resolve(yaml.ScalarNode, val, (True, False)) != "tag:yaml.org,2002:str":
        from ruamel.yaml.scalarstring import SingleQuotedScalarString

        return SingleQuotedScalarString(val)
    return val


def _dump_config_preserving_comments(path: Path, config: dict) -> str:
    """Serialize config.yaml while keeping existing YAML comments and unrelated top-level keys."""
    if path.is_file():
        try:
            from io import StringIO

            from ruamel.yaml import YAML

            def _safe_key(k):
                return _yaml11_safe_str(k) if isinstance(k, str) else k

            def _safe_val(val):
                if isinstance(val, str):
                    return _yaml11_safe_str(val)
                if isinstance(val, dict):
                    return {_safe_key(k): _safe_val(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [_safe_val(v) for v in val]
                return val

            rt = YAML(typ="rt")
            rt.preserve_quotes = True
            rt.allow_unicode = True
            existing = rt.load(path.read_text(encoding="utf8"))
            if isinstance(existing, dict):
                seen_maps: set[int] = {id(existing)}
                owned_sections = {
                    "settings",
                    "auth",
                    "defaults",
                    "service_defaults",
                    "series",
                    "movies",
                    "notifications",
                    "tmdb_countries",
                    "hidden_series",
                    "quality_ladders",
                    "scoring_rules",
                }

                def _set_key(target: dict, key, value) -> None:
                    safe_k = _safe_key(key)
                    if key in target and safe_k is not key:
                        del target[key]
                    target[safe_k] = value

                def _merge_mapping(target: dict, source: dict) -> None:
                    for key in list(target.keys()):
                        if key not in source:
                            del target[key]
                    for key, val in source.items():
                        sub = target.get(key)
                        if isinstance(val, dict) and isinstance(sub, dict) and id(sub) not in seen_maps:
                            seen_maps.add(id(sub))
                            _merge_mapping(sub, val)
                            safe_k = _safe_key(key)
                            if safe_k is not key:
                                existing_sub = target.pop(key)
                                target[safe_k] = existing_sub
                        else:
                            _set_key(target, key, _safe_val(val))

                # Drop owned sections omitted by a partial restore, while preserving unowned hand-edited top-level keys
                for key in list(existing.keys()):
                    if key in owned_sections and key not in config:
                        del existing[key]
                for key, val in config.items():
                    sub = existing.get(key)
                    if isinstance(val, dict) and isinstance(sub, dict) and id(sub) not in seen_maps:
                        seen_maps.add(id(sub))
                        _merge_mapping(sub, val)
                    else:
                        _set_key(existing, key, _safe_val(val))
                buf = StringIO()
                rt.dump(existing, buf)
                return buf.getvalue()
        except Exception:
            pass
    return yaml.safe_dump(config, allow_unicode=True, sort_keys=False)


def write_config(config: dict, coordinator: JobCoordinator | None = None) -> None:
    clear_unwritable_cache()
    # the session secret, the password hash and the API keys: its owner only, whatever it was before
    sonarr_sync.current_coordinator(coordinator).config_store.write(
        config, writer=write_atomic, serializer=_dump_config_preserving_comments
    )


SONARR_SERIES_TTL = sonarr.SERIES_UI_TTL


def clear_sonarr_series_cache(coordinator: JobCoordinator | None = None) -> None:
    sonarr_sync.current_coordinator(coordinator).sonarr.expire_series_ui_cache("")


def sonarr_series(coordinator: JobCoordinator | None = None) -> list[dict]:
    coord = sonarr_sync.current_coordinator(coordinator)
    target = sonarr_sync.sonarr_target(coordinator=coord)
    raw = sonarr_sync._sonarr_client(coord).series_list(target, max_age=SONARR_SERIES_TTL)
    # Sonarr returns a shallow copy of the list, sharing the rows until the next fetch.
    cached = coord._series_entries
    if series_entry is _SERIES_ENTRY_IMPL and cached is not None:
        previous, entries = cached
        if len(previous) == len(raw) and all(a is b for a, b in zip(previous, raw)):
            return entries
    entries = sorted((series_entry(s) for s in raw), key=lambda s: s["title"].lower())
    if series_entry is _SERIES_ENTRY_IMPL:
        coord._series_entries = (raw, entries)
    return entries


def known_order(tvdb: int, settings: dict, *, coordinator: JobCoordinator | None = None) -> str:
    """The episode order the Sonarr a series is in numbers it in, the main one first, from the libraries already read
    (never asked here: a save does not wait on a Sonarr). Only the Sonarrs of `settings`, the ones being saved, and only
    a library read from the address and key each has there: one removed or repointed in the same save gives none.
    Official when none has it."""
    main = sonarr_sync.load_settings({"settings": settings})
    targets = [
        sonarr.SonarrTarget(
            url=str(main["sonarr_url"]),
            api_key=str(main["sonarr_api_key"]),
            name="",
        ),
        *(
            sonarr.SonarrTarget.from_instance(item)
            for item in settings.get("sonarrs") or []
            if isinstance(item, Mapping) and item.get("name")
        ),
    ]
    return sonarr_sync.current_coordinator(coordinator).sonarr.known_order(tvdb, targets)


def series_entry(s: dict) -> dict:
    """A Sonarr series as the page lists it."""
    stats = s.get("statistics") or {}
    art = {i.get("coverType"): i.get("remoteUrl") for i in s.get("images") or []}
    return {
        "episodeVersion": episode_cache.version(s),
        "firstAired": s.get("firstAired"),
        "id": s["id"],
        "tvdbId": s["tvdbId"],
        "tmdbId": s.get("tmdbId"),
        "titleSlug": s.get("titleSlug"),  # its page in Sonarr: /series/<slug>
        "title": s["title"],
        "year": s.get("year"),
        "monitored": s.get("monitored"),
        "status": s.get("status"),  # continuing, ended, upcoming: Suggest services looks at the living ones
        "runtime": s.get("runtime"),  # minutes: the gap between two episodes of an evening, when none is set
        "network": s.get("network"),  # its channel: its catch-up service when TMDB links to none
        "missing": max(0, stats.get("episodeCount", 0) - stats.get("episodeFileCount", 0)),
        "poster": art.get("poster"),
        "fanart": art.get("fanart"),
        "clearlogo": art.get("clearlogo"),
        "overview": s.get("overview"),
        "genres": s.get("genres"),
        "certification": s.get("certification"),
        "seasonCount": stats.get("seasonCount"),
        "nextAiring": s.get("nextAiring"),  # UTC; the page shows a managed series' own release time instead
        # Sonarr 5: the episode order it numbers the series in (aired, DVD, Netflix…), and the ones it has
        "order": str(s.get("seasonType") or "official"),
        "orders": {
            str(t.get("type")): str(t.get("name") or t.get("type")) for t in s.get("seasonTypes") or [] if t.get("type")
        },
        **(
            {"language": str(s["language"].get("name") or "")} if isinstance(s.get("language"), dict) else {}
        ),  # its titles' (Sonarr 5)
        **(
            {"originalLanguage": str(s["originalLanguage"].get("name") or "")}
            if isinstance(s.get("originalLanguage"), dict)
            else {}
        ),
        # its other titles in Sonarr (TVDB's, in other languages): the search finds the series by them too
        **(
            {"altTitles": alt}
            if (
                alt := sorted(
                    {
                        str(a["title"])
                        for a in s.get("alternateTitles") or []
                        if a.get("title") and a["title"] != s["title"]
                    }
                )
            )
            else {}
        ),
        # a season's own name, where Sonarr has one (Sonarr 5: a documentary strand's, an anime's arcs)
        **(
            {"seasonTitles": titles}
            if (titles := {str(x["seasonNumber"]): str(x["title"]) for x in s.get("seasons") or [] if x.get("title")})
            else {}
        ),
    }


_SERIES_ENTRY_IMPL = series_entry


def utc_iso(at: datetime) -> str:
    """An instant as Sonarr writes one: UTC, with Z."""
    return at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def broadcast_next(config: dict, now: datetime, coordinator: JobCoordinator | None = None) -> dict[int, str | None]:
    """Each series with its own schedule (main Sonarr): its next monitored episode's airing by that schedule, as Sonarr's
    nextAiring reads, that is not out yet by its release time: one aired but out later (aired 07:00, out 09:30) is still
    next, one to air but already out (out 09:00, airs 20:00) is not. The episodes before its first one keep Sonarr's
    dates, as the sync takes them. A plan typed into config.yaml by hand that nobody can read: Sonarr's date."""
    out: dict[int, str | None] = {}
    with sonarr_sync.on_coordinator(coordinator):  # its zone and its config's Sonarr
        for tvdb, show in (config.get("series") or {}).items():
            try:  # one series at a time: one unreadable plan never stops the others
                for serie, episodes, dates in sonarr_sync.broadcast_plans({"series": {tvdb: show}}):
                    aired = sorted(
                        (
                            (at, e)
                            for e in episodes
                            if e.get("monitored", True)
                            and (
                                at := dates.get(e["id"])
                                or (e.get("airDateUtc") and sonarr_sync.parse_time(e["airDateUtc"]))
                            )
                            # release_day 1 at most: out within days of airing, so older ones need no release slot
                            and now - at < timedelta(days=3)
                        ),
                        key=lambda pair: pair[0],
                    )
                    out[serie["tvdbId"]] = next(
                        (
                            utc_iso(at)
                            for at, e in aired
                            if (sonarr_sync.release_slot(show, {**e, "airDateUtc": utc_iso(at)}) or at) > now
                        ),
                        None,
                    )
            except (ValueError, TypeError, AttributeError):  # wrong YAML types too
                continue
    return out


class FrontendBuildMissingError(RuntimeError):
    """Raised when the Vite frontend build output under downstream/web/dist is missing or incomplete."""


_FRONTEND_BUILD_HINT = "Built frontend assets are missing at downstream/web/dist. Run: pnpm --dir frontend build"
_ASSET_TYPES = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".json": "application/json",
    ".txt": "text/plain; charset=utf-8",
}

page_cache: tuple[tuple, dict[str, tuple[Path, str]], str] = ((), {}, "")


def _csp_header() -> str:
    return (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "style-src-elem 'self'; "
        "style-src-attr 'none'; "
        "connect-src 'self'; "
        "img-src 'self' https: http:; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )


def _load_dist_bundle() -> tuple[dict[str, tuple[Path, str]], str]:
    global page_cache
    dist_dir = HERE / "dist"
    index_path = dist_dir / "index.html"
    manifest_path = dist_dir / "manifest.json"
    if not index_path.is_file() or not manifest_path.is_file():
        raise FrontendBuildMissingError(_FRONTEND_BUILD_HINT)
    stamp = (file_stamp(index_path), file_stamp(manifest_path))
    cached = page_cache
    if stamp != cached[0]:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FrontendBuildMissingError(
                f"Built frontend manifest at {manifest_path} is unreadable ({exc}). Run: pnpm --dir frontend build"
            ) from exc
        if not isinstance(manifest, dict) or not manifest:
            raise FrontendBuildMissingError(_FRONTEND_BUILD_HINT)
        assets_root = (dist_dir / "assets").resolve()
        emitted_rels: set[str] = set()
        for entry in manifest.values():
            if not isinstance(entry, dict):
                continue
            file_rel = entry.get("file")
            if isinstance(file_rel, str):
                emitted_rels.add(file_rel)
            for key in ("css", "assets"):
                values = entry.get(key)
                if isinstance(values, list):
                    for item in values:
                        if isinstance(item, str):
                            emitted_rels.add(item)
        assets: dict[str, tuple[Path, str]] = {}
        for rel in sorted(emitted_rels):
            parts = Path(rel).parts
            if len(parts) != 2 or parts[0] != "assets" or parts[1] in ("", ".", ".."):
                continue
            resolved = (dist_dir / rel).resolve()
            if resolved.parent != assets_root or not resolved.is_file():
                raise FrontendBuildMissingError(
                    f"Built frontend asset {rel} is missing at downstream/web/dist. Run: pnpm --dir frontend build"
                )
            content_type = _ASSET_TYPES.get(resolved.suffix.lower())
            if content_type:
                assets[f"/{rel}"] = (resolved, content_type)
        if not assets:
            raise FrontendBuildMissingError(_FRONTEND_BUILD_HINT)
        html = index_path.read_text(encoding="utf8")
        cached = (stamp, assets, html)
        page_cache = cached
    return cached[1], cached[2]


def dist_assets() -> dict[str, tuple[Path, str]]:
    """Map of manifest-emitted /assets/<file> URLs to (resolved_path, content_type)."""
    return _load_dist_bundle()[0]


def page_html() -> str:
    """Built Vite index.html for the web UI."""
    return _load_dist_bundle()[1]


def require_frontend_dist() -> None:
    """Fail fast at startup if the Vite production build has not been generated."""
    _load_dist_bundle()


async def index(_):
    # Always revalidated: a cached page from before a deploy misreads the new API or references retired chunks.
    _, html = await asyncio.to_thread(_load_dist_bundle)
    return web.Response(
        text=html,
        content_type="text/html",
        headers={"Cache-Control": "no-cache", "Content-Security-Policy": _csp_header()},
    )


async def static_file(request):
    # Public files: the icons, the logo and the manifest (fetched before anyone logs in, home-screen install too) and the
    # service worker, revalidated on every check so a browser holding the retired one takes the new one at once.
    return web.FileResponse(
        HERE / "static" / request.path.lstrip("/"),
        headers={
            "Cache-Control": "no-cache" if request.path == "/sw.js" else "max-age=86400",
            "Content-Type": STATIC[request.path],
        },
    )


async def dist_asset(request):
    # Hashed Vite build outputs from manifest.json: public like index.html, cached immutably under content hashes.
    # Any stale chunk, unknown path, or non-emitted file returns 404 so tabs from an older deploy never mix versions.
    entry = (await asyncio.to_thread(dist_assets)).get(request.path)
    if entry is None:
        raise web.HTTPNotFound(text="This file has changed since the page loaded. Reload the page.")
    asset_path, content_type = entry
    return web.FileResponse(
        asset_path,
        headers={"Cache-Control": "max-age=31536000, immutable", "Content-Type": content_type},
    )


FAILING_AFTER = 3  # failed downloads in a row


def series_health(cards: list[dict]) -> dict[int, dict]:
    """Series whose last FAILING_AFTER finished tries all failed: a dead URL, a broken service,
    cookies gone. Tries that found nothing yet are not counted (they are not kept)."""
    health: dict[int, dict] = {}
    by_series: dict[int, list[dict]] = {}
    for c in cards:  # newest first
        if (
            c.get("tvdbId") is not None
            and c.get("ended")
            and c.get("outcome") in ("downloaded", "failed", "kept", "import")
            and not c.get("instance")
        ):
            by_series.setdefault(c["tvdbId"], []).append(c)
    for tvdb, runs in by_series.items():
        streak = 0
        for c in runs:
            if c["outcome"] != "failed":
                break
            streak += 1
        if streak >= FAILING_AFTER:
            health[tvdb] = {
                "failing": streak,
                "cause": runs[0].get("cause") or "",
                "since": runs[streak - 1]["started"],
            }
    return health


def _service_names(entries):
    names = {s["tag"]: sonarr_sync.service_name(s) for s in entries}
    displays = [ds for tag in names for ds in sources.display_services_for_adapter(tag)]
    return {**names, **{ds.tag: ds.name for ds in displays}}


def _tv_catalogue(coord):
    with sonarr_sync.on_coordinator(coord):
        series = sonarr_series()
        config = _read_config_readonly(coord)
        try:
            scheduled = broadcast_next(config, datetime.now(timezone.utc), coord)
            schedule = {"schedule": {str(k): v for k, v in scheduled.items()}}
        except sonarr.SONARR_ERRORS:
            scheduled = {}
            schedule = {"schedule_failed": True}
        series = [{**s, "nextAiring": scheduled[s["tvdbId"]]} if s["tvdbId"] in scheduled else s for s in series]
        versions = {}
        others, only_there = sonarrs_of_series({s["tvdbId"] for s in series}, versions=versions)
        if only_there:
            series = sorted(series + only_there, key=lambda s: s["title"].lower())
        art = {}
        rows = [
            {**row, **{field: artwork.local_url(row.get(field), art) for field in ("poster", "fanart", "clearlogo")}}
            for row in series
        ]
        versions[""] = {str(row["id"]): row.pop("episodeVersion", None) for row in rows if row.get("id") is not None}
        return {
            "series": rows,
            "others": others,
            "instances": instances_of_series(),
            "art": art,
            "versions": versions,
            **schedule,
        }


def _movie_catalogue(coord):
    url, key = movies.radarr_setup(coord)
    fields = (
        "id",
        "tmdbId",
        "title",
        "year",
        "inCinemas",
        "digitalRelease",
        "physicalRelease",
        "overview",
        "images",
        "monitored",
        "hasFile",
        "movieFile",
    )
    art = {}
    rows = []
    for movie in radarr.radarr_movies(url, key):
        row = {k: movie[k] for k in fields if k in movie}
        row["images"] = [
            {"coverType": image["coverType"], "remoteUrl": artwork.local_url(image.get("remoteUrl"), art)}
            for image in movie.get("images") or []
            if isinstance(image, dict) and image.get("coverType") in ("poster", "fanart")
        ]
        rows.append(row)
    return {"movies": rows, "art": art}


def _catalogue_context(coord):
    def tv_source():
        main = coord.sonarr_target().connection_key
        others = {
            name: sonarr.SonarrTarget.from_instance(inst).connection_key for name, inst in coord.sonarrs().items()
        }
        return catalogue.fingerprint((main, others)) if main[0] or others else ""

    def movie_source():
        target = movies.radarr_setup(coord)
        return catalogue.fingerprint(target) if target[0] else ""

    async def run(app):
        db = coord.state_db()
        shelves = {
            "tv": catalogue.Shelf(db, "tv", tv_source, lambda: _tv_catalogue(coord), app[artwork.CACHE]),
            "movies": catalogue.Shelf(
                db,
                "movies",
                movie_source,
                lambda: _movie_catalogue(coord),
                app[artwork.CACHE],
                lambda: movies.imports_ended,
            ),
        }
        cache = episode_cache.Episodes(db, functools.partial(_episode_rows, sonarr_sync._sonarr_client(coord)))
        app[episode_cache.CACHE] = cache

        def update_episodes(data):
            targets = _episode_targets(coord)
            library = {}
            for name, revisions in data.get("versions", {}).items():
                if target := targets.get(name):
                    for sid, revision in revisions.items():
                        library[cache.key(target, sid)] = (target, sid, revision)
            if "versions" not in data:
                return
            cache.publish(library)

        shelves["tv"].on_refresh = update_episodes
        app[catalogue.SHELVES] = shelves
        tasks = [asyncio.create_task(shelf.sync()) for shelf in shelves.values()]
        tasks.append(asyncio.create_task(cache.sync()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return run


def _episode_targets(coord):
    targets = {"": coord.sonarr_target()}
    targets.update({name: sonarr.SonarrTarget.from_instance(inst) for name, inst in coord.sonarrs().items()})
    return targets


def _poster_qualities(snapshot, targets, cache):
    versions = snapshot.get("versions", {})
    others = snapshot["others"]

    def enrich(row):
        name, sid = "", row.get("id")
        if sid is None:
            # sonarrs_of_series takes the first matching instance for secondary-only titles.
            tvdb = row["tvdbId"]
            matches = others.get(tvdb) or others.get(str(tvdb))
            if not matches:
                return row
            name, sid = matches[0]["name"], matches[0]["id"]
        revisions = versions.get(name, {})
        if name not in targets or str(sid) not in revisions:
            return row
        return {**row, "diskHeights": cache.heights(targets[name], sid, revisions[str(sid)])}

    return [enrich(row) for row in snapshot["series"]]


async def state(request):
    async def downloader_side():
        try:  # the page still opens without Downloader, to fix its settings
            entries = await _async_all_services(request)
            names = _service_names(entries)
            cfg = await _engine(request).system.config()
            # a service with none of its own uses the default CDM; a link pasted on a series picks its service
            return (
                sorted(s["tag"] for s in entries),
                None,
                names,
                cfg.cdm,
                service_domains(entries),
                entries,
            )
        except EngineError as e:
            return [], no_credentials(e), {}, {}, {}, []

    coord = _coordinator(request)
    shelves = getattr(request, "app", {}).get(catalogue.SHELVES)
    sonarr_side = asyncio.create_task(
        shelves["tv"].read() if shelves and shelves["tv"].source() else asyncio.to_thread(_tv_catalogue, coord)
    )
    (
        services,
        downloader_error,
        names,
        cdm,
        domains,
        service_entries,
    ) = await downloader_side()
    try:
        snapshot = await sonarr_side or {"series": [], "others": {}, "instances": {}}
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e))

    def _load_state_files() -> tuple[dict | None, dict, dict]:
        with sonarr_sync.on_coordinator(coord):
            return update_info(), read_json(NEWS_FILE, {}), backups_info()

    authentication_entries = authentication_services(service_entries)
    summary = await asyncio.to_thread(_run_summary, coord, authentication_entries, service_entries)
    config = await asyncio.to_thread(_read_config_readonly, coord)
    public = await asyncio.to_thread(_public_config_cached, coord, config)
    series = snapshot["series"]
    if cache := getattr(request, "app", {}).get(episode_cache.CACHE):
        series = _poster_qualities(snapshot, _episode_targets(coord), cache)
    others = snapshot["others"]
    installed = set(services)
    update, news, backups = await asyncio.to_thread(_load_state_files)
    return web.json_response(
        {
            "series": series,
            "health": {str(k): v for k, v in summary.health.items()},
            "config": public,
            "services": services,
            "service_names": names,
            "authentication": summary.authentication,
            "authentication_methods": authentication_methods(authentication_entries),
            "authentication_setups": await _run_ui_sync(sonarr_sync.authentication_setups),
            "downloader_error": downloader_error,
            "version": __version__,
            "build": BUILD,
            "update": update,
            "dl_options": await asyncio.to_thread(dl_options),
            "cdm": {str(k): v for k, v in cdm.items()},
            "service_domains": domains,
            "builtin_ladders": quality.BUILTIN_LADDERS,
            "news": news,
            "metadata_language": metadata_language(),
            "backups": backups,
            "network_services": {
                str(s["tvdbId"]): tag for s in series if (tag := service_for_network(s.get("network"), installed))
            },
            "instances": {str(k): v for k, v in snapshot["instances"].items()},
            "sonarrs_of": {str(k): v for k, v in others.items()},
        }
    )


def _merge_remote_specs(tag: str, specs: list[dict], relays: Sequence[object]) -> list[dict]:
    have = {s["flag"] for s in specs}
    merged = list(specs)
    for server in relays:
        entry = next((s for s in server.services if s.get("tag") == tag), None)  # type: ignore[attr-defined]
        for spec in options.service_specs(entry) if entry else []:
            if spec["flag"] not in have:
                have.add(spec["flag"])
                merged.append(
                    {
                        **spec,
                        "remote": server.name,  # type: ignore[attr-defined]
                        "help": f"On {server.name} (--remote). {spec['help']}".strip(),  # type: ignore[attr-defined]
                    }
                )
    return merged


def with_remote(tag: str, specs: list[dict]) -> list[dict]:
    """A service's options, plus those its servers in remote_services declare for it (NF's
    --server-identity, say), for a download with --remote; marked with the server's name."""
    relays = sonarr_sync.current_coordinator().engine.catalogue.list_relay_services()
    return _merge_remote_specs(tag, specs, relays)


def specs_of(tag: str) -> list[dict]:
    eng = sonarr_sync.current_coordinator().engine
    entry = next((s for s in eng.catalogue.list_services().services if s["tag"] == tag), None)
    specs = with_remote(tag, options.service_specs(entry) if entry else [])
    if entry is None and not specs:
        raise web.HTTPNotFound(text="Unknown service. Reload the page or check Services.")
    return specs


_DEFAULT_SPECS_OF = specs_of
_DEFAULT_WITH_REMOTE = with_remote


async def _specs_of_async(tag: str, request: web.Request | None = None) -> list[dict]:
    if specs_of is not _DEFAULT_SPECS_OF or with_remote is not _DEFAULT_WITH_REMOTE:
        with sonarr_sync.on_coordinator(_coordinator(request)):
            return await _run_ui_sync(specs_of, tag)
    eng = _engine(request)
    services = (await eng.catalogue.list_services()).services
    entry = next((s for s in services if s["tag"] == tag), None)
    relays = await eng.catalogue.list_relay_services()
    specs = _merge_remote_specs(tag, options.service_specs(entry) if entry else [], relays)
    if entry is None and not specs:
        raise web.HTTPNotFound(text="Unknown service. Reload the page or check Services.")
    return specs


async def service_options(request):
    try:
        return web.json_response(await _specs_of_async(request.match_info["tag"], request))
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))


def check_series_sonarrs(
    value,
    body: dict,
    dl_specs: list[dict],
    where: str,
    service_specs: list[dict] | None = None,
) -> dict:
    """A series' own settings for each other Sonarr: {name: {"off", "options"}}; its ladder and After the download
    are that Sonarr's, for every series. Only the Sonarrs in Settings; empty ones are left out."""
    if not value:
        return {}
    if not isinstance(value, dict):
        raise web.HTTPBadRequest(text=f"The Sonarr settings of {where} must be an object")
    names = {str(i.get("name") or "") for i in (body.get("settings") or {}).get("sonarrs") or []} | set(
        sonarr_sync.SONARRS
    )
    out = {}
    for name, per in value.items():
        if name not in names:  # a Sonarr taken out of Settings: what the series had for it goes with it
            continue
        if not isinstance(per, dict):
            raise web.HTTPBadRequest(text=f"{where}: the settings for Sonarr {name} must be an object")
        own = {}
        if per.get("off") is True:  # its new episodes are not downloaded for that Sonarr
            own["off"] = True
        if opts := check_options(per.get("options") or {}, dl_specs, f"{where} in {name}"):
            own["options"] = opts
        if opts := check_options(
            per.get("service_options") or {},
            service_specs,
            f"{where} in {name}",
            free=True,
        ):
            own["service_options"] = opts  # the service's own options for that Sonarr's copies (another profile)
        if own:
            out[name] = own
    return out


def check_options(opts: dict, specs: list[dict] | None, where: str, free: bool = False) -> dict:
    """Only options Downloader defines, with values of their type. None: the service's
    options are not known (Downloader unreachable), so only their shape is checked. free: a service's own options, any
    flag as written too (-B, a remote server's version of the service may have options this one lacks)."""
    by_flag = {s["flag"]: s for s in specs} if specs is not None else None
    checked: dict[str, object] = {}
    for flag, value in opts.items():
        shape = r"-{1,2}[A-Za-z0-9][A-Za-z0-9-]*" if free else r"--[a-z0-9][a-z0-9-]*"
        if by_flag is not None and flag not in by_flag and not free:
            raise web.HTTPBadRequest(text=f"Unknown option {flag} in {where}")
        if not re.fullmatch(shape, flag):
            raise web.HTTPBadRequest(text=f"Invalid option {flag} in {where}")
        if options.is_explicit_empty(value):
            if free or by_flag is None or not (by_flag.get(flag) or {}).get("explicit_empty"):
                raise web.HTTPBadRequest(text=f"Invalid option {flag} in {where}")
            checked[flag] = {"clear": True}
            continue
        if not isinstance(value, (bool, str, int, float)):
            raise web.HTTPBadRequest(text=f"Invalid option {flag} in {where}")
        spec = by_flag.get(flag) if by_flag is not None else None
        if (
            spec
            and spec.get("explicit_empty")
            and spec.get("kind") in ("list", "int_list")
            and isinstance(value, str)
            and value.strip()
            and not options.convert(value, spec["kind"])
        ):
            raise web.HTTPBadRequest(text=f"{flag} needs a value, or choose Clear (empty) in {where}")
        checked[flag] = value
    try:
        options.to_params(checked, specs or [])
    except ValueError as e:
        raise web.HTTPBadRequest(text=f"{e} in {where}")
    return checked


def known_services() -> dict[str, list[dict]] | None:
    try:
        services = sonarr_sync.all_services()
        if with_remote is not _DEFAULT_WITH_REMOTE:
            return {s["tag"]: with_remote(s["tag"], options.service_specs(s)) for s in services}
        relays = sonarr_sync.current_coordinator().engine.catalogue.list_relay_services()
        return {s["tag"]: _merge_remote_specs(s["tag"], options.service_specs(s), relays) for s in services}
    except EngineError:
        return None


_DEFAULT_KNOWN_SERVICES = known_services


async def _known_services_async(
    request: web.Request | None = None,
    coord: JobCoordinator | None = None,
) -> dict[str, list[dict]] | None:
    active = coord or _coordinator(request)
    if (
        known_services is not _DEFAULT_KNOWN_SERVICES
        or sonarr_sync.all_services is not _DEFAULT_ALL_SERVICES
        or with_remote is not _DEFAULT_WITH_REMOTE
    ):
        with sonarr_sync.on_coordinator(active):
            return await _run_ui_sync(known_services)
    eng = _engine(request) if request is not None else active.async_engine
    try:
        services = (await eng.catalogue.list_services()).services
        relays = await eng.catalogue.list_relay_services()
        return {s["tag"]: _merge_remote_specs(s["tag"], options.service_specs(s), relays) for s in services}
    except EngineError:
        return None


def check_service(service: str, known: dict | None, where: str) -> list[dict] | None:
    if known is None:
        if not re.fullmatch(r"[\w-]+", service):
            raise web.HTTPBadRequest(text=f"Unknown service {service!r} for {where}")
        return None
    if service not in known:
        raise web.HTTPBadRequest(text=f"Unknown service {service!r} for {where}")
    return known[service]


async def series_search(request):
    """A series looked up by name on its service, with its profile and proxy, for its URL; nothing downloaded."""
    coord = _coordinator(request)
    body = await json_object(request)
    show, query = body.get("show") or {}, str(body.get("query") or "").strip()[:200]
    if not show.get("service") or not query:
        raise web.HTTPBadRequest(text="Pick a service and type a name first")
    try:
        with sonarr_sync.on_coordinator(coord):
            params = await _run_ui_sync(sonarr_sync.sign_in_params, show, read_config())
        found = await _engine(request).catalogue.search(show["service"], query, options=params)
    except EngineError as e:
        if re.search(r"not (supported|implemented)|NotImplemented", str(e), re.IGNORECASE):
            raise web.HTTPBadRequest(
                text=f"{show['service']} can't be searched: paste the series' URL instead"
            ) from None
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response(
        {
            "results": [
                {
                    "id": str(r.get("id") or ""),
                    "title": str(r.get("title") or ""),
                    "label": str(r.get("label") or ""),
                    "description": str(r.get("description") or "")[:240],
                    "url": str(r.get("url") or ""),
                    **({"display_service": ds.tag} if (ds := sources.display_service_for(show["service"], r)) else {}),
                }
                for r in found.results[:30]
                if r.get("id") or r.get("url")
            ]
        }
    )


async def service_profiles(request):
    """The profiles a service can log in with: downstream.yaml's credentials (as serve lists them) and its cookie files."""
    service = request.match_info["service"]
    found: set[str] = set()
    try:
        profiles = await _engine(request).auth.list_profiles()
        found |= set(profiles.get(service) or [])
    except EngineError:
        pass
    try:
        files = await asyncio.to_thread(lambda: cookies.list_all(cookies_folder()).get(service) or [])
        found |= {f["profile"] for f in files if f["profile"]}
    except (EngineError, cdm.CdmError, OSError):
        pass
    return web.json_response({"profiles": sorted(found)})


async def saved_config(request):
    """The config and the backups as /api/state gives them, without asking Sonarr: Settings opens to put a wrong Sonarr
    address right, and Backups to restore what broke. A backups folder it cannot list is Backups' to say, not Settings'."""
    coord = _coordinator(request)

    def read_settings():
        with sonarr_sync.on_coordinator(coord):
            try:
                backups = backups_info()
            except OSError as e:
                backups = {"error": f"Can’t read the backups folder {coord.data_path('backups')}: {e.strerror or e}"}
            return _public_config_cached(coord), backups

    try:
        entries = await _async_all_services(request)
    except EngineError:
        entries = []
    public, backups = await asyncio.to_thread(read_settings)
    # dl_specs returns fresh copies, so compare their contents alongside the live catalogue.
    specs = options.dl_specs()
    key = (tuple((s["tag"], s.get("help"), s.get("url")) for s in entries), specs)
    cached = coord._config_response
    if cached is not None and cached[0] is public and cached[1] is backups and cached[2] == key:
        body = cached[3]
    else:
        payload = {
            "config": public,
            "backups": backups,
            "dl_options": specs,
            "services": sorted(s["tag"] for s in entries),
            "service_names": _service_names(entries),
        }
        body = json.dumps(payload).encode()
        coord._config_response = (public, backups, key, body)
    return web.Response(body=body, content_type="application/json")


def _worker_has_active_attempt(coord: JobCoordinator, worker_name: str) -> bool:
    """Return whether ``worker_name`` currently owns an unfinished durable or in-memory attempt."""
    target = str(worker_name or "").strip().lower()
    if not target:
        return False
    store = coord.job_store()
    for job in store.load():
        if job.state not in jobs.ACTIVE_JOB_STATES:
            continue
        for child in job.children:
            if child.state in jobs.TERMINAL_CHILD_STATES:
                continue
            owner = str(child.attempt_backend or (child.submission.backend if child.submission else "") or "").strip()
            if owner.lower() == target and (child.attempt_job_id or child.submission):
                return True
    for run_id in list(coord.active_runs):
        card = sonarr_sync.read_run_card(run_id, coordinator=coord)
        if isinstance(card, dict) and str(card.get("backend") or "").strip().lower() == target and card.get("job_id"):
            return True
    return False


def _reject_repointed_active_workers(
    previous_workers: Sequence[Mapping[str, object]],
    next_workers: Sequence[Mapping[str, object]],
    coord: JobCoordinator,
) -> None:
    """Refuse changing a worker's URL, API key, or downloads mount while it owns active attempts."""
    old_by_name = {
        str(w.get("name") or "").strip().lower(): w
        for w in (previous_workers or ())
        if isinstance(w, Mapping) and str(w.get("name") or "").strip()
    }
    for worker in next_workers or ():
        if not isinstance(worker, Mapping):
            continue
        name = str(worker.get("name") or "").strip()
        old = old_by_name.get(name.lower())
        if old is None:
            continue
        old_id = (
            str(old.get("url") or "").strip().rstrip("/"),
            str(old.get("api_key") or ""),
            str(old.get("downloads") or "").strip().rstrip("/\\"),
        )
        new_id = (
            str(worker.get("url") or "").strip().rstrip("/"),
            str(worker.get("api_key") or ""),
            str(worker.get("downloads") or "").strip().rstrip("/\\"),
        )
        if new_id != old_id and _worker_has_active_attempt(coord, name):
            raise web.HTTPConflict(
                text=f"Cannot change worker {name}'s address, key, or downloads path while downloads are active on it"
            )


async def save_config(request):
    coord = _coordinator(request)
    body = await json_object(request)
    if reauthed := "password" in body:  # sent only with a change of signing in through a reverse proxy (below)
        await reauth(request, str(body.pop("password") or ""))
    known = await _known_services_async(
        request, coord
    )  # waited on first: a save from another tab meanwhile is read below

    refresh_managed = False

    def _apply_save() -> dict:
        nonlocal refresh_managed
        with (
            coord.config_store.lock
        ):  # read, merged, checked and written at once: nothing saved in between is written over
            previous = read_config()
            merge_page_changes(body, public_config(previous))
            real_config(body, previous)  # the secrets the browser only saw masked
            sent = {k: (body.get("settings") or {}).get(k) for k in PROXY_AUTH}
            config = checked_config(body, previous, known)
            _reject_repointed_active_workers(
                previous.get("settings", {}).get("workers") or (),
                config.get("settings", {}).get("workers") or (),
                coord,
            )
            if all(
                (sent[k] or "") == (previous["settings"].get(k) or "") for k in PROXY_AUTH
            ):  # not edited: kept as written, never rewritten into
                config["settings"].update(
                    {k: previous["settings"][k] for k in PROXY_AUTH if k in previous["settings"]}
                )  # a list it trusts
            if proxy_auth_of(config["settings"]) != proxy_auth_of(previous["settings"]) and not reauthed:
                # it lets in whoever sends the header from those addresses: a session alone must not grant lasting access
                raise web.HTTPForbidden(text="Type your password to change signing in through a reverse proxy")
            for key, show in (body.get("series") or {}).items():
                learned, saved = (
                    previous["series"].get(int(key)) or {},
                    config["series"].get(int(key)),
                )
                if saved is None or (learned.get("service"), str(learned.get("title"))) != (
                    saved.get("service"),
                    str(saved.get("title")),
                ):
                    continue  # another service or page now: what was learnt for the old one is not its
                # learnt after the page loaded: each field the page did not send at all is kept (it sends "" to clear one)
                if "release_time" not in show and learned.get("release_time"):
                    saved["release_time"] = learned["release_time"]
                day = (
                    int(show["release_day"] or 0) if "release_day" in show else learned.get("release_day") or 0
                )  # checked
                if day and (
                    saved.get("release_time") or day < 0
                ):  # the day after means nothing without a time, as checked
                    saved["release_day"] = day
            refresh_managed = any(
                sources.managed(value) and value != previous["series"].get(key)
                for key, value in config["series"].items()
            )
            write_config(config)
            hooks = follow_sonarr_hooks(previous["settings"].get("sonarrs") or [], config["settings"]["sonarrs"], coord)
            with sonarr_sync.held_lock:  # a release held for its episode order: a save may have fixed its numbering
                sonarr_sync.held_bursts.clear()
        rehook_sonarrs(hooks, coord)  # Sonarr calls back while saving the hook: never under the config lock
        if config["settings"].get(
            "upgrade_check_new"
        ):  # by mj23au: a series just set up, its files already on disk, checked once
            upgrade_pending.update(newly_set_up(config["series"], previous.get("series") or {}))
        return public_config(read_config())

    with sonarr_sync.on_coordinator(coord):
        saved = await asyncio.to_thread(_apply_save)
    if refresh_managed:
        coord.managed_refresh.set()
    return web.json_response(saved)


def checked_config(body: dict, previous: dict, known: dict | None) -> dict:
    """The config a Save writes: the page's, merged and unmasked, each value checked (400 on the first bad one)."""
    dl_specs = options.dl_specs()
    try:
        rules = stream_profiles.checked_rules(body.get("scoring_rules", previous.get("scoring_rules", [])))
    except ValueError as e:
        raise web.HTTPBadRequest(text=str(e)) from None
    ladders = check_ladders(body.get("quality_ladders"), previous.get("quality_ladders") or (), rules)
    films = copy.deepcopy(previous.get("movies") or {})
    if rename := body.get("rename_ladder"):
        if not isinstance(rename, list) or len(rename) != 2 or not all(isinstance(n, str) for n in rename):
            raise web.HTTPBadRequest(text="Invalid profile rename")
        old, new = rename
        if old not in {x["name"] for x in sonarr_sync.ladders(previous)} or old in {x["name"] for x in ladders}:
            raise web.HTTPConflict(text="Profile changed. Reload before renaming.")
        check_ladder_name(new, ladders, "Rename")
        for film in films.values():
            if isinstance(film, dict) and film.get("ladder") == old:
                film["ladder"] = new
    settings = check_settings(
        body.get("settings") or {}, previous["settings"]
    )  # first: the orders below are its Sonarrs'
    series = {}
    for key, show in (body.get("series") or {}).items():
        series_prio: list[str] = []
        if "service_priority" in show and show["service_priority"] is not None:
            series_prio = check_service_priority(show["service_priority"], str(key))
        checked_sources: list[dict] = []
        if "sources" in show and show["sources"] is not None:
            checked_sources = check_sources(show["sources"], known, dl_specs, ladders, str(key))
        service, title = show.get("service") or "", str(show.get("title") or "")
        if checked_sources:
            ordered = sorted(
                checked_sources,
                key=lambda s: sources.priority_rank(
                    s["service"],
                    show,
                    {"settings": settings},
                ),
            )
            primary = ordered[0]
            if (service, title) != (primary["service"], primary["title"]):
                service, title = primary["service"], primary["title"]
        if "managed" in show and not isinstance(show["managed"], bool):
            raise web.HTTPBadRequest(text=f"Managed must be true or false for {key}")
        unlinked = "managed" in show and not service and not title
        service_specs = None if unlinked else check_service(service, known, str(key))
        if title.startswith("-"):
            raise web.HTTPBadRequest(text=f"The URL of {key} cannot start with '-'")
        series[int(key)] = {
            "service": service,
            "title": title,
            "options": check_options(show.get("options") or {}, dl_specs, str(key)),
            "service_options": check_options(show.get("service_options") or {}, service_specs, str(key), free=True),
        }
        if "managed" in show:
            series[int(key)]["managed"] = show["managed"]
        if checked_sources:
            series[int(key)]["service_options"] = primary.get("service_options", {})
        if excluded := check_service_priority(show.get("excluded_services"), str(key)):
            series[int(key)]["excluded_services"] = excluded
        series[int(key)].update(check_numbering(show, str(key)))
        if any(series[int(key)].get(k) for k in sonarr_sync.FALLBACK_NUMBERING) or any(
            s.get(k) for s in checked_sources for k in sources.SOURCE_NUMBERING_KEYS
        ):  # the order its numbering was set for
            given = str(show.get("sonarr_order") or "")
            series[int(key)]["sonarr_order"] = (
                given if re.fullmatch(r"[a-z]{1,24}", given) else known_order(int(key), settings)
            )
        # The automatic sync only takes episodes aired from here on: see sonarr_sync.wanted_automatically.
        since = str(show.get("since") or datetime.now(timezone.utc).isoformat(timespec="seconds"))
        try:
            sonarr_sync.parse_time(since)
        except ValueError:
            raise web.HTTPBadRequest(text=f"The start date of {key} must be a date, like 2026-10-01") from None
        series[int(key)]["since"] = since
        try:  # the day the service publishes, from the day it airs: 1 after, -N days before (up to two weeks)
            day = int(show.get("release_day") or 0)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"The release day of {key} must be a whole number") from None
        if not -sonarr_sync.EARLY_DAYS_MAX <= day <= 1:
            raise web.HTTPBadRequest(
                text=f"The release day of {key} must be from {sonarr_sync.EARLY_DAYS_MAX} days before airing to the day after"
            )
        if release_time := str(show.get("release_time") or "").strip():
            if not CLOCK_TIME.fullmatch(release_time):
                raise web.HTTPBadRequest(text=f"The release time of {key} must look like 23:30")
            series[int(key)]["release_time"] = release_time
        if zone := str(show.get("release_zone") or "").strip():  # the clock its release time is on: a service abroad
            if zone not in sonarr_sync.release_zones():
                raise web.HTTPBadRequest(
                    text=f"The release time zone of {key} must be a time zone name, like Europe/Paris"
                )
            series[int(key)]["release_zone"] = zone
        try:  # minutes between two episodes of the same evening
            gap = int(show.get("release_gap") or 0)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(
                text=f"The gap between episodes of {key} must be a whole number of minutes"
            ) from None
        if not 0 <= gap <= 600:
            raise web.HTTPBadRequest(text=f"The gap between episodes of {key} must be from 0 to 600 minutes")
        timed = sonarr_sync.release_time(show)  # its own, else its broadcast's: the gap and the day count from it
        if gap and timed:
            series[int(key)]["release_gap"] = gap
        if day and (timed or day < 0):  # the day after means nothing without a time; days before do
            series[int(key)]["release_day"] = day
        if show.get("broadcast"):
            series[int(key)]["broadcast"] = check_broadcast(show["broadcast"], str(key))
        if accept := check_audio_accept(show.get("audio_accept"), str(key)):
            series[int(key)]["audio_accept"] = accept
        if subs := check_audio_accept(show.get("subs_accept"), str(key), "subtitles"):
            series[int(key)]["subs_accept"] = subs
        if prefer := check_prefer(show.get("audio_prefer"), str(key)):
            series[int(key)]["audio_prefer"] = prefer
        profiles = [p for p in re.split(r"[,\s]+", str(show.get("fallback_profiles") or "")) if p]
        if bad := [p for p in profiles if not cookies.NAME.fullmatch(p)]:
            raise web.HTTPBadRequest(text=f"The fallback profiles of {key}: {bad[0]!r} is not a profile name")
        if profiles:
            series[int(key)]["fallback_profiles"] = ", ".join(dict.fromkeys(profiles))
        if (alt := show.get("fallback") or {}) and (alt.get("service") or alt.get("title")):
            series[int(key)]["fallback"] = check_fallback(alt, known, dl_specs, str(key))
        if show.get("notify") in (
            "failures",
            "none",
        ):  # absent: every notification, as the settings say
            series[int(key)]["notify"] = show["notify"]
        if isinstance(show.get("spoiler_free"), bool):  # absent: the settings say
            series[int(key)]["spoiler_free"] = show["spoiler_free"]
        if isinstance(show.get("download_only"), bool):  # absent: the settings say
            series[int(key)]["download_only"] = show["download_only"]
        if ladder := check_ladder_name(show.get("ladder"), ladders, str(key)):
            series[int(key)]["ladder"] = ladder
        seasons = show.get("season_ladders", {})
        if not isinstance(seasons, dict) or not all(re.fullmatch(r"0|[1-9][0-9]{0,4}", str(n)) for n in seasons):
            raise web.HTTPBadRequest(text="Season overrides need season numbers")
        if seasons:
            series[int(key)]["season_ladders"] = {
                str(n): check_ladder_name(v, ladders, f"Season {n}") for n, v in seasons.items() if v
            }
        if show.get("skip_upgrades") is True:  # left out of Activity, Upgrades
            series[int(key)]["skip_upgrades"] = True
        if per := check_series_sonarrs(show.get("sonarrs"), body, dl_specs, str(key), service_specs):
            series[int(key)]["sonarrs"] = per
        if show.get("main_off") is True:  # not downloaded for the main Sonarr, only for the others
            series[int(key)]["main_off"] = True
        if (
            show.get("programmes") is True
        ):  # each episode its own programme on the service: see sonarr_sync.programme_for
            series[int(key)]["programmes"] = True
        if pasted := check_programme_map(show.get("programme_map"), str(key)):
            series[int(key)]["programme_map"] = pasted
        if pages := check_season_pages(show.get("season_pages"), str(key), known):
            series[int(key)]["season_pages"] = pages
        if checked_sources:
            series[int(key)]["sources"] = checked_sources
        if show.get("service_priority") is not None:
            series[int(key)]["service_priority"] = series_prio
        if "upgrade_by_service_priority" in show and show["upgrade_by_service_priority"] is not None:
            if not isinstance(show["upgrade_by_service_priority"], bool):
                raise web.HTTPBadRequest(text=f"upgrade_by_service_priority of {key} must be true or false")
            series[int(key)]["upgrade_by_service_priority"] = show["upgrade_by_service_priority"]
    notifications = body.get("notifications") or {}
    targets = check_targets(
        notifications,
        [t["url"] for t in sonarr_sync.notification_targets(previous["notifications"])],
    )
    countries = [c for c in body.get("tmdb_countries") or [] if re.fullmatch(r"[A-Z]{2}", c)]
    service_defaults = {}
    routed = eligibility.worker_routed_services(previous)
    for service, levels in (body.get("service_defaults") or {}).items():
        if service in routed and service not in (known or {}):
            # A worker-only service has no local options schema. Preserve only unchanged saved routes.
            saved = previous["service_defaults"][service]
            empty = {key: {} for key in OPTION_LEVELS}
            if {**empty, **levels} == {**empty, **saved}:
                check_worker_name(saved.get("worker"), settings["workers"], service)
                check_ladder_name(saved.get("ladder"), ladders, service)
                service_defaults[service] = saved
                continue
        service_specs = check_service(service, known, "the service defaults")
        opts = check_options(levels.get("options") or {}, dl_specs, service)
        own = check_options(levels.get("service_options") or {}, service_specs, service, free=True)
        picks = {}
        if ladder := check_ladder_name(levels.get("ladder"), ladders, service):
            picks["ladder"] = ladder
        if worker := check_worker_name(levels.get("worker"), settings["workers"], service):
            picks["worker"] = worker
        if opts or own or picks:  # a service with nothing set is not worth a line
            service_defaults[service] = {
                "options": opts,
                "service_options": own,
                **picks,
            }
    for library in recheck.LIBRARIES:
        key = f"{library}_recheck_services"
        allowed = set(known or {})
        if library == "movies":
            allowed.update(eligibility.worker_routed_services({"service_defaults": service_defaults}))
        if settings[key] != previous["settings"].get(key, []) and not allowed.issuperset(settings[key]):
            raise web.HTTPBadRequest(text="Choose installed services for availability checks")
    settings["movie_quality_ladder"] = check_ladder_name(
        (body.get("settings") or {}).get("movie_quality_ladder", previous["settings"].get("movie_quality_ladder")),
        ladders,
        "Movie default",
    )
    settings["quality_ladder"] = check_ladder_name(settings.get("quality_ladder"), ladders, "the settings")
    for other in settings[
        "sonarrs"
    ]:  # "" stays as saved (not chosen yet: paused, and said so); "series": each series' own
        if other["quality_ladder"] not in ("", sonarr_sync.SAME_AS_SERIES):
            other["quality_ladder"] = check_ladder_name(other["quality_ladder"], ladders, f"Sonarr {other['name']}")
    config = {
        "settings": settings,
        "auth": previous["auth"],  # never from the browser
        "defaults": check_options(body.get("defaults") or {}, dl_specs, "defaults"),
        "service_defaults": service_defaults,
        "series": series,
        "notifications": {
            "targets": targets,
            **{level: bool(notifications.get(level, True)) for level in ("success", "warning", "error")},
            "quiet": check_quiet(notifications.get("quiet")),
            "events": {k: bool((notifications.get("events") or {}).get(k, True)) for k in EVENTS},
        },
        "tmdb_countries": countries or [sonarr_sync.load_settings(previous)["country"]],
        "hidden_series": previous["hidden_series"],  # saved at once by hide_series, never by Save
        "movies": films,
        **({"scoring_rules": rules} if rules or "scoring_rules" in previous else {}),
        "quality_ladders": ladders,
    }
    return config


def newly_set_up(series: dict, was: dict) -> set[int]:
    """Newly managed series that should receive an initial upgrade check."""

    def ready(show):
        return sources.managed(show) and bool(show.get("managed") or show.get("sources") or show.get("title"))

    return {
        int(k)
        for k, v in series.items()
        if ready(v) and not v.get("skip_upgrades") and not ready(was.get(k) or was.get(str(k)) or was.get(int(k)))
    }


def check_season_pages(given, key: str, known: dict | None = None) -> dict:
    """Seasons on a page of their own: {Sonarr season: {"url", "season": its season there, when not 1, "service":
    when the page is on another service}} (by mj23au)."""
    out = {}
    for season, page in (given or {}).items() if isinstance(given, dict) else ():
        url = str((page or {}).get("url") or "").strip() if isinstance(page, dict) else ""
        try:
            season, there = int(season), int((page or {}).get("season") or 1)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(
                text=f"Series {key}, seasons listed as separate series: {season!r} is not a season number."
            ) from None
        if season < 1 or not 1 <= there <= 9999:
            raise web.HTTPBadRequest(
                text=f"Series {key}, seasons listed as separate series: season {season} or its season {there} on the series' page is not a valid number."
            )
        if not url or url.startswith("-") or any(c.isspace() for c in url):
            raise web.HTTPBadRequest(
                text=f"Series {key}, seasons listed as separate series: season {season} needs one URL or ID, without spaces."
            )
        service = str((page or {}).get("service") or "")
        if service:
            check_service(service, known, f"season {season} of {key}")
        out[season] = {
            "url": url,
            **({"season": there} if there != 1 else {}),
            **({"service": service} if service else {}),
        }
    return out


def check_programme_map(given, key: str) -> dict:
    """Programme URLs pasted for episodes: {"S2026E14": "https://..."}, the code as Sonarr numbers the episode."""
    out = {}
    for code, url in (given or {}).items() if isinstance(given, dict) else ():
        m, url = (
            re.fullmatch(r"S(\d{1,4})E(\d{1,10})", str(code).strip(), re.IGNORECASE),
            str(url or "").strip(),
        )
        if not m:
            raise web.HTTPBadRequest(text=f"The programme URLs of {key}: {code!r} is not an episode like S2026E14")
        if not url or url.startswith("-") or any(c.isspace() for c in url):
            raise web.HTTPBadRequest(text=f"The programme URLs of {key}: give {code} one URL or ID")
        out[f"S{int(m[1]):02}E{int(m[2]):02}"] = url
    return out


def check_fallback(alt: dict, known: dict | None, dl_specs: list[dict], key: str) -> dict:
    """A series' fallback service: its service and URL, its own options and numbering (only the ones set)."""
    service, title = str(alt.get("service") or ""), str(alt.get("title") or "").strip()
    if not service or not title:
        raise web.HTTPBadRequest(text=f"The fallback service of {key} needs both a service and a series URL")
    specs = check_service(service, known, f"the fallback of {key}")
    if title.startswith("-"):
        raise web.HTTPBadRequest(text=f"The fallback URL of {key} cannot start with '-'")
    numbering = {
        k: v for k, v in check_numbering(alt, f"the fallback of {key}").items() if k in sonarr_sync.FALLBACK_NUMBERING
    }
    own = check_options(alt.get("service_options") or {}, specs, f"the fallback of {key}", free=True)
    return {
        "service": service,
        "title": title,
        **({"service_options": own} if own else {}),
        **numbering,
    }


def check_service_priority(given, where: str) -> list[str]:
    """Validate a global or per-series service_priority list of unique service tags."""
    if given is None:
        return []
    if not isinstance(given, (list, tuple)):
        raise web.HTTPBadRequest(text=f"The service priority of {where} must be a list of service tags")
    out: list[str] = []
    seen: set[str] = set()
    for item in given:
        if not isinstance(item, str):
            raise web.HTTPBadRequest(text=f"The service priority of {where}: {item!r} is not a valid service tag")
        tag = item.strip()
        if not sources.SERVICE_TAG_RE.fullmatch(tag):
            raise web.HTTPBadRequest(text=f"The service priority of {where}: {item!r} is not a valid service tag")
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def check_sources(
    given,
    known: dict | None,
    dl_specs: list[dict],
    ladders: list[dict],
    key: str,
) -> list[dict]:
    """Validate and deduplicate each listing within a catalog."""
    if not isinstance(given, list):
        raise web.HTTPBadRequest(text=f"The sources of {key} must be a list")
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    for entry in given:
        if not isinstance(entry, dict):
            raise web.HTTPBadRequest(text=f"Each source of {key} must be a mapping")
        raw_service = entry.get("service")
        raw_title = entry.get("title")
        if not isinstance(raw_service, str):
            raise web.HTTPBadRequest(text=f"Each source of {key} needs both a service and a series URL")
        if not isinstance(raw_title, str):
            if isinstance(raw_title, int) and not isinstance(raw_title, bool):
                raw_title = str(raw_title)
            else:
                raise web.HTTPBadRequest(text=f"Each source of {key} needs both a service and a series URL")
        svc, ttl = raw_service.strip(), raw_title.strip()
        if not svc or not ttl:
            raise web.HTTPBadRequest(text=f"Each source of {key} needs both a service and a series URL")
        where = f"source {svc} of {key}"
        specs = check_service(svc, known, where)
        if ttl.startswith("-"):
            raise web.HTTPBadRequest(text=f"The URL of {where} cannot start with '-'")
        raw_opts = entry.get("options")
        if raw_opts is not None and not isinstance(raw_opts, dict):
            raise web.HTTPBadRequest(text=f"Options of {where} must be a mapping")
        raw_svc_opts = entry.get("service_options")
        if raw_svc_opts is not None and not isinstance(raw_svc_opts, dict):
            raise web.HTTPBadRequest(text=f"Service options of {where} must be a mapping")
        opts = check_options(raw_opts or {}, dl_specs, where)
        svc_opts = check_options(raw_svc_opts or {}, specs, where, free=True)
        numbering = {k: v for k, v in check_numbering(entry, where).items() if k in sources.SOURCE_NUMBERING_KEYS}
        pages = check_season_pages(entry.get("season_pages"), where, known)
        pmap = check_programme_map(entry.get("programme_map"), where)
        profiles = [p for p in re.split(r"[,\s]+", str(entry.get("fallback_profiles") or "")) if p]
        if bad := [p for p in profiles if not cookies.NAME.fullmatch(p)]:
            raise web.HTTPBadRequest(text=f"The fallback profiles of {where}: {bad[0]!r} is not a profile name")
        src_ladder = check_ladder_name(entry.get("ladder"), ladders, where)
        if "--catalog" in svc_opts:
            try:
                sources.catalog_service_options(svc, svc_opts["--catalog"])
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc)) from None
        pair = sources.listing_key({"service": svc, "title": ttl, "service_options": svc_opts})
        if pair in seen:
            continue
        seen.add(pair)
        checked_src: dict[str, object] = {
            "service": svc,
            "title": ttl,
            **({"options": opts} if opts else {}),
            **({"service_options": svc_opts} if svc_opts else {}),
            **numbering,
            **({"season_pages": pages} if pages else {}),
            **({"programmes": True} if entry.get("programmes") is True else {}),
            **({"programme_map": pmap} if pmap else {}),
            **({"fallback_profiles": ", ".join(dict.fromkeys(profiles))} if profiles else {}),
            **({"ladder": src_ladder} if src_ladder else {}),
        }
        out.append(checked_src)
    return out


def check_ladders(given, saved=(), rules=()) -> list[dict]:
    """Quality ladders: each a name and its steps, in order: a codec and a range (empty: any), a height from min to max (0: no limit),
    a highest bitrate in kbps (0: none)."""
    out = []
    for ladder in given if isinstance(given, list) else quality.BUILTIN_LADDERS:
        if (
            not isinstance(ladder, dict)
            or not isinstance(ladder.get("steps"), list)
            or not all(isinstance(step, dict) for step in ladder["steps"])
        ):
            raise web.HTTPBadRequest(text="Each quality ladder needs a list of steps")
        if "profile" in ladder:
            try:
                stream_profiles.validate(ladder, rules)
            except ValueError as e:
                raise web.HTTPBadRequest(text=str(e)) from None
        name = str(ladder.get("name") or "").strip()
        if not name or len(name) > 40 or name == "off":
            raise web.HTTPBadRequest(text="Give each quality ladder a name")
        if name == sonarr_sync.SAME_AS_SERIES and name not in {lad.get("name") for lad in saved}:  # another Sonarr's
            # "Same as each series", not a ladder; one saved before it was refused (or restored) stays until renamed
            raise web.HTTPBadRequest(text=f"A quality ladder can’t be named {name}: give it another name")
        if name in {o["name"] for o in out}:
            raise web.HTTPBadRequest(text=f"Two quality ladders are named {name}")
        steps = []
        for step in ladder.get("steps") or []:
            codec, dynamic = str(step.get("codec") or ""), str(step.get("range") or "")
            if (codec and codec not in quality.CODECS) or (dynamic and dynamic not in quality.RANGES):
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: unknown codec or range")
            try:
                low, high, kbps = (
                    int(step.get("min") or 0),
                    int(step.get("max") or 0),
                    int(step.get("max_kbps") or 0),
                )
            except (TypeError, ValueError):
                raise web.HTTPBadRequest(
                    text=f"The quality ladder {name}: heights and bitrates are whole numbers, like 1080"
                ) from None
            if not (0 <= low <= 10000 and 0 <= high <= 10000) or (high and low > high):
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: a step's lowest height is above its highest")
            if not 0 <= kbps <= 1_000_000:
                raise web.HTTPBadRequest(text=f"The quality ladder {name}: a step's bitrate is in kbps, like 8000")
            steps.append(
                {
                    "codec": codec,
                    "range": dynamic,
                    "min": low,
                    "max": high,
                    **({"max_kbps": kbps} if kbps else {}),
                    **({"tier": step["tier"], "min_kbps": step.get("min_kbps", 0)} if "profile" in ladder else {}),
                }
            )
        if not steps:
            raise web.HTTPBadRequest(text=f"The quality ladder {name} has no step")
        orders = {}
        for kind in (
            "audio",
            "subtitles",
        ):  # its language order: which of the episode's tracks to take, first found
            given = ladder.get(kind) or []
            if not isinstance(given, (str, list)):
                raise web.HTTPBadRequest(
                    text=f"The quality ladder {name}: its {kind} order is a list of language codes"
                )
            codes = [str(c).strip() for c in (given.split(",") if isinstance(given, str) else given) if str(c).strip()]
            if bad := [c for c in codes if not LANGUAGE_TAG.fullmatch(c) or c.lower() in ("orig", "all", "best")]:
                raise web.HTTPBadRequest(
                    text=f"The quality ladder {name}: {bad[0]!r} is not a language code like fr or en-AU"
                )
            if codes:
                orders[kind] = list(dict.fromkeys(codes))
        # the service may list fewer codecs than it serves (a listing in H.264 only): a step it lists none of is tried anyway
        out.append(
            {
                "name": name,
                "steps": steps,
                **orders,
                **({"profile": ladder["profile"]} if "profile" in ladder else {}),
                **({"blind": True} if ladder.get("blind") is True else {}),
            }
        )
    return out


def check_ladder_name(name, ladders: list[dict], where: str) -> str:
    """A ladder picked by name: one of them, off (none), or empty (the level before decides)."""
    name = str(name or "")
    if name and name != "off" and name not in {lad["name"] for lad in ladders}:
        raise web.HTTPBadRequest(text=f"{where} uses the quality ladder {name}, which is not in Settings › Quality")
    return name


def check_full_path(folder: str) -> None:
    try:
        files.check_full_path(folder)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from error


def check_sonarrs(given, saved, main_url: str) -> list[dict]:
    """Other Sonarr instances: a name (it starts the folders of their downloads), the address, its API key (empty keeps
    the one saved for that name and address), the downloads folder as it sees it, and its own ladder and import."""
    saved = {i.get("name"): i for i in saved or []}
    out = []
    for i in given or []:
        name, url = (
            str(i.get("name") or "").strip(),
            str(i.get("url") or "").strip().rstrip("/"),
        )
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,23}", name):
            raise web.HTTPBadRequest(
                text="Name each other Sonarr with a letter, then letters, digits or dashes, like sonarr-2"
            )
        if name in {o["name"] for o in out}:
            raise web.HTTPBadRequest(text=f"Two Sonarr instances are named {name}")
        if not URL.fullmatch(url) or "@" in urlparse(url).netloc:
            raise web.HTTPBadRequest(
                text=f"The address of {name} must start with http:// or https://, without a user name"
            )
        main = sonarr_sync.load_settings({"settings": {"sonarr_url": main_url}})[
            "sonarr_url"
        ]  # this one, else the environment's
        if url in (main_url.rstrip("/"), str(main or "").rstrip("/")) or url in {o["url"] for o in out}:
            raise web.HTTPBadRequest(text=f"{name} has the address of another Sonarr here: each instance has its own")
        old = saved.get(name) or next((o for o in saved.values() if o.get("url") == url), {})
        key = str(i.get("api_key") or "").strip()
        if not key:
            if old.get("api_key") and old.get("url") != url:
                raise web.HTTPBadRequest(text=f"The new address of {name} needs its API key too")
            key = old.get("api_key") or ""
        if not key:
            raise web.HTTPBadRequest(text=f"Enter the API key of {name}")
        folder = str(i.get("downloads") or "").strip().rstrip("/\\")
        check_full_path(folder)
        if not str(i.get("quality_ladder") or "") and name not in saved:  # a new one: chosen, never a silent default
            raise web.HTTPBadRequest(text=f"Choose a quality ladder for {name}: a ladder, Off, or Same as each series")
        only = i.get("download_only")
        library = check_library(i, name)
        out.append(
            {
                "name": name,
                "url": url,
                "api_key": key,
                "downloads": folder,
                "quality_ladder": str(i.get("quality_ladder") or ""),
                "download_only": only if isinstance(only, bool) else None,
                **library,
            }
        )
    return out


RESERVED_WORKER_NAMES = frozenset({"local", "embedded", "default", "builtin", "serve"})


def check_workers(given, saved) -> list[dict]:
    """Validate optional independent Downloader worker definitions and preserve unchanged secrets."""
    if given is not None and not isinstance(given, list):
        raise web.HTTPBadRequest(text="Workers must be a list")
    saved_entries = [o for o in (saved or []) if isinstance(o, dict)]
    saved_by_name = {str(o.get("name") or "").strip().lower(): o for o in saved_entries}
    seen_names: set[str] = set()
    out: list[dict] = []
    for raw in given or []:
        if not isinstance(raw, dict):
            raise web.HTTPBadRequest(text="Each worker must be an object")
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("url") or "").strip().rstrip("/")
        if name.lower() in RESERVED_WORKER_NAMES:
            raise web.HTTPBadRequest(text=f"Worker name {name!r} is reserved")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}", name):
            raise web.HTTPBadRequest(
                text="Give each worker a name starting with a letter or digit (letters, digits, '.', '_' or '-')"
            )
        if name.lower() in seen_names:
            raise web.HTTPBadRequest(text=f"Two workers are named {name}")
        seen_names.add(name.lower())
        parsed = urlparse(url)
        if (
            not URL.fullmatch(url)
            or "@" in parsed.netloc
            or not parsed.hostname
            or "?" in url
            or "#" in url
            or parsed.query
            or parsed.fragment
        ):
            raise web.HTTPBadRequest(
                text=f"The address of worker {name} must start with http:// or https://, without a user name, query, or fragment"
            )
        old = saved_by_name.get(name.lower()) or next(
            (o for o in saved_entries if str(o.get("url") or "").strip().rstrip("/") == url),
            {},
        )
        old_url = str(old.get("url") or "").strip().rstrip("/")
        key = str(raw.get("api_key") or "").strip()
        if not key:
            if old.get("api_key") and old_url != url:
                raise web.HTTPBadRequest(text=f"The new address of worker {name} needs its API key too")
            key = str(old.get("api_key") or "")
        folder = str(raw.get("downloads") or "").strip().rstrip("/\\")
        check_full_path(folder)
        if "max_concurrent" not in raw:
            limit = int(old.get("max_concurrent") or 0)
        else:
            raw_limit = raw.get("max_concurrent")
            if raw_limit in (None, ""):
                limit = 0
            elif isinstance(raw_limit, bool):
                raise web.HTTPBadRequest(text=f"Worker {name} max_concurrent must be a whole number from 0 to 16")
            else:
                try:
                    num = float(raw_limit)
                except (TypeError, ValueError, OverflowError):
                    raise web.HTTPBadRequest(
                        text=f"Worker {name} max_concurrent must be a whole number from 0 to 16"
                    ) from None
                if not num.is_integer():
                    raise web.HTTPBadRequest(text=f"Worker {name} max_concurrent must be a whole number from 0 to 16")
                limit = int(num)
                if not 0 <= limit <= 16:
                    raise web.HTTPBadRequest(text=f"Worker {name} max_concurrent must be from 0 to 16")
        if "enabled" not in raw:
            enabled = bool(old.get("enabled", True))
        else:
            enabled_raw = raw.get("enabled")
            if enabled_raw is not None and not isinstance(enabled_raw, bool):
                raise web.HTTPBadRequest(text=f"Worker {name} enabled must be true or false")
            enabled = True if enabled_raw is None else enabled_raw
        out.append(
            {
                "name": name,
                "url": url,
                "api_key": key,
                "downloads": folder,
                "enabled": enabled,
                "max_concurrent": limit,
            }
        )
    return out


def check_worker_name(name, workers: list[dict], where: str) -> str:
    value = str(name or "").strip()
    if not value:
        return ""
    if value not in {w["name"] for w in workers}:
        raise web.HTTPBadRequest(text=f"{where} uses the worker {value}, which is not in Settings, Workers")
    return value


def check_library(given: dict, who: str) -> dict:
    """A Sonarr's library for Add audio track: its folder as that Sonarr sees it and as DownStream does, both or neither."""
    out = {}
    for name in ("library_sonarr_root", "library_local_root"):
        out[name] = folder = str(given.get(name) or "").strip().rstrip("/\\")
        check_full_path(folder)
    if bool(out["library_sonarr_root"]) != bool(out["library_local_root"]):
        raise web.HTTPBadRequest(
            text=f"Set the library folder of {who} both as it sees it and as DownStream sees it, or neither"
        )
    return out


NUMBER_SETTINGS = {  # name: (smallest, largest)
    "sync_every_hours": (1, 24),
    "auto_days": (1, 90),
    "late_warning_hours": (0, 720),
    "burst_every_seconds": (10, 600),
    "burst_minutes": (1, 120),
    "history_keep": (10, 5000),
    "history_days": (1, 3650),
    "leftovers_days": (0, 365),
    "min_free_gb": (0, 100000),
    "upgrade_days": (1, 365),
    "downloads_at_once": (0, 10),
    "backup_every_days": (0, 30),
    "backup_keep": (1, 365),
    "upgrade_recheck_days": (0, 3650),
    "upgrade_max_age_years": (0, 100),
    "upgrade_check_days": (0, 365),
    "upgrade_recheck_spread": (0, 90),
}
NUMBER_NAMES = {
    "upgrade_check_days": "Check Every",
    "upgrade_recheck_days": "Ask Again After",  # as Settings › Quality, Upgrades names
    "upgrade_recheck_spread": "Spread Rechecks",
    "upgrade_max_age_years": "Aired Within",
}  # them, which shows a refusal as is


URL = re.compile(r"https?://[^\s/]+(/[^\s]*)?")


def check_urls(urls, saved=()) -> list[str]:
    """Apprise URLs (discord://…, tgram://…, a Discord webhook as is): each new one must be one it knows.
    The message names its kind only: the rest is the address's secret."""
    urls = [str(u).strip() for u in urls or [] if str(u).strip()]
    for url in urls:
        if url not in saved and not apprise.Apprise().add(url):
            raise web.HTTPBadRequest(
                text=f"Not a notification URL Apprise knows: {url.partition('://')[0] + '://'}…"
            )  # its scheme only
    return urls


def check_targets(notifications: dict, saved=()) -> list[dict]:
    """The addresses and the messages each takes; a list of URLs alone (an older page) takes them all."""
    given = notifications.get("targets")
    if given is None:
        given = [{"url": u} for u in notifications.get("urls") or []]
    urls = check_urls([t.get("url") for t in given], saved)
    levels = [
        [
            lv
            for lv in (sonarr_sync.ALL_LEVELS if t.get("levels") is None else t["levels"])
            if lv in sonarr_sync.ALL_LEVELS
        ]
        for t in given
        if str(t.get("url") or "").strip()
    ]
    return [{"url": u, "levels": lv} for u, lv in zip(urls, levels)]


def check_quiet(quiet) -> dict | None:
    if not quiet or not quiet.get("from") or not quiet.get("to"):
        return None
    for at in (quiet["from"], quiet["to"]):
        if not CLOCK_TIME.fullmatch(str(at)):
            raise web.HTTPBadRequest(text="Quiet hours look like 23:00")
    return {"from": quiet["from"], "to": quiet["to"]}


EVENTS = (
    "down",
    "cookies",
    "cdm",
    "precheck",
    "disk",
)  # what else is watched and told: Downloader or Sonarr down, cookies, CDM devices, a check before a release


def check_broadcast(plan: dict, key: str) -> dict:
    """A series' own airing schedule, as sync.broadcast_dates reads it; a clear error for anything off."""
    bad = lambda what: web.HTTPBadRequest(text=f"The broadcast schedule of {key}: {what}")
    first = str(plan.get("from") or "S01E01").upper()
    if not re.fullmatch(r"S\d+E\d+", first):
        raise bad("its first episode must look like S01E01")
    try:
        start = date.fromisoformat(str(plan.get("start")))
    except ValueError:
        raise bad("pick the day of its first episode") from None
    if not CLOCK_TIME.fullmatch(str(plan.get("time") or "")):
        raise bad("its time must look like 20:39")
    every = plan.get("every") if plan.get("every") in ("weekly", "daily") else "weekly"
    days = sorted({int(d) for d in plan.get("days") or [] if str(d).isdigit() and 0 <= int(d) <= 6})
    if every == "weekly" and not days:
        days = [start.weekday()]  # weekly on no day: the day it starts
    per_evening = int(plan.get("per_evening") or 1)
    evenings = {}
    for day, count in (plan.get("evenings") or {}).items():
        try:
            evenings[date.fromisoformat(str(day)).isoformat()] = int(count)
        except (TypeError, ValueError):
            raise bad(f"{day} is not a day with a number of episodes") from None
    if not 1 <= per_evening <= 9 or any(not 0 <= c <= 9 for c in evenings.values()):
        raise bad("an evening has 0 to 9 episodes")
    try:  # minutes between two episodes of the same evening
        gap = int(plan.get("gap") or 0)
    except (TypeError, ValueError):
        raise bad("the next episode comes a whole number of minutes later") from None
    if not 0 <= gap <= 600:
        raise bad("the next episode comes 0 to 600 minutes later")
    return {
        "from": first,
        "start": start.isoformat(),
        "time": str(plan["time"]),
        "every": every,
        **({"days": days} if every == "weekly" else {}),
        "per_evening": per_evening,
        **({"evenings": evenings} if evenings else {}),
        **({"gap": gap} if gap else {}),
    }


def check_numbering(show: dict, key: str) -> dict:
    """A series' numbering and file names (season and episode maps, offset, parts, names), validated:
    only the ones set, as config.yaml keeps them."""
    numbering = {}
    try:
        season_map = {int(k): int(v) for k, v in (show.get("season_map") or {}).items()}
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text=f"Season numbers of {key} must be whole numbers")
    if season_map:
        numbering["season_map"] = season_map
    if file_name := str(show.get("file_name") or "").strip():
        numbering["file_name"] = file_name
    episode_map = {}
    for sonarr_ep, service_ep in (show.get("episode_map") or {}).items():
        a = re.fullmatch(r"S(\d+)E(\d+)", str(sonarr_ep).strip().upper())
        b = re.fullmatch(r"S(\d+)E(\d+)(\.\d+)?", str(service_ep).strip().upper())
        if not a or not b:
            raise web.HTTPBadRequest(text=f"Episode table of {key}: write S34E06=S29E05 or S34E06=S29E05.2")
        # the sync looks episodes up as S01E06: S1E6 must find it
        episode_map[f"S{int(a[1]):02}E{int(a[2]):02}"] = f"S{int(b[1]):02}E{int(b[2]):02}{b[3] or ''}"
    if episode_map:
        numbering["episode_map"] = episode_map
    try:
        if offset := int(show.get("episode_offset") or 0):
            numbering["episode_offset"] = offset
        if offset := int(show.get("season_offset") or 0):
            numbering["season_offset"] = offset
            if (start := int(show.get("season_offset_from") or 1)) > 1:
                numbering["season_offset_from"] = start
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text=f"The offsets of {key} must be whole numbers")
    if show.get("join_parts") is False:
        numbering["join_parts"] = False
    if parts := show.get("parts"):
        if str(parts) not in ("2", "3", "4"):
            raise web.HTTPBadRequest(text=f"The parts per episode of {key} must be 2, 3 or 4")
        numbering["parts"] = int(parts)
    if (name_mode := show.get("episode_name") or "joined") != "joined":
        if name_mode not in ("keep", "always"):
            raise web.HTTPBadRequest(text=f"Unknown episode name mode {name_mode!r}")
        numbering["episode_name"] = name_mode
    return numbering


LANGUAGE_TAG = re.compile(r"[a-z]{2,3}(-[a-z0-9]{2,8})*", re.IGNORECASE)


def check_audio_accept(value, where: str, what: str = "audio") -> str:
    """The audio (or subtitle, or upgrade) languages of a setting, as "fr, en": language tags, never all or best; the
    accepted audio takes orig too, the series' original language as Sonarr gives it."""
    codes = [c for c in re.split(r"[,\s]+", str(value or "").strip()) if c]
    for code in codes:
        if what == "audio" and code.lower() == "orig":
            continue
        if not LANGUAGE_TAG.fullmatch(code) or code.lower() in ("orig", "all", "best"):
            if what == "subtitles":  # whole sentences, each its own: they are translated as they are
                raise web.HTTPBadRequest(
                    text=f"Required subtitle languages of {where}: {code!r} is not a language code like fr or en-US"
                )
            if what == "upgrade":
                raise web.HTTPBadRequest(
                    text=f"The audio upgrade language of {where}: {code!r} is not a language code like fr or en-US"
                )
            raise web.HTTPBadRequest(
                text=f"Accepted audio languages of {where}: {code!r} is not a language code like fr or en-US"
            )
    return ", ".join(c.lower() for c in codes)


def check_prefer(value, where: str) -> str:
    """The one audio language an episode is got again in once it comes."""
    code = check_audio_accept(value, where, "upgrade")
    if "," in code:
        raise web.HTTPBadRequest(text=f"The audio upgrade language of {where} must be one language, like fr")
    return code


def check_proxy_auth(header, sources) -> tuple[str, str]:
    """A reverse proxy's addresses, whose X-Real-IP is believed, and the header that names the user, for signing in
    through it. The addresses alone are fine; a header needs them: believed from anywhere, it would let anyone in."""
    header, sources = str(header or "").strip(), str(sources or "").strip()
    if not header and not sources:
        return "", ""
    if header and not re.fullmatch(r"[A-Za-z0-9-]{1,64}", header):
        raise web.HTTPBadRequest(text="The reverse proxy's header is a name like Remote-User")
    networks = []
    for source in [s for s in re.split(r"[,\s]+", sources) if s]:
        try:
            networks.append(str(ipaddress.ip_network(source, strict=False)))
        except ValueError:
            raise web.HTTPBadRequest(text=f"{source!r} is not an address or a range like 172.18.0.0/16") from None
    if not networks:
        raise web.HTTPBadRequest(
            text="Enter the addresses the reverse proxy connects from. Without them, anyone could send the header"
        )
    return header, ", ".join(networks)


PROXY_AUTH = ("proxy_auth_header", "proxy_auth_from")


def proxy_auth_of(settings: dict) -> tuple[str, frozenset]:
    """Who signing in through a reverse proxy lets in, as from_proxy and proxy_user read it: a hand-written 10.0.0.1
    is the same as 10.0.0.1/32, and a list they refuse trusts no one."""
    return str(settings.get("proxy_auth_header") or ""), frozenset(proxy_networks(settings.get("proxy_auth_from")))


OFFSITE_SETTINGS = (
    "backup_remote",
    "backup_remote_url",
    "backup_remote_user",
    "backup_remote_secret",
    "backup_remote_bucket",
    "backup_remote_region",
    "backup_passphrase",
)


def check_offsite(body: dict, previous: dict) -> dict:
    """Where backups are sent: whole (a place, its URL, a passphrase), the saved secrets kept when left empty but
    never following a new URL."""
    settings = {
        key: str(body.get(key) or "").strip() or previous.get(key, "")
        for key in ("backup_remote_secret", "backup_passphrase")
    }
    kind = str(body.get("backup_remote") or "")
    if kind not in ("", "webdav", "s3"):
        raise web.HTTPBadRequest(text="Backups can be sent to WebDAV or S3 only")
    settings["backup_remote"] = kind
    for name in (
        "backup_remote_url",
        "backup_remote_user",
        "backup_remote_bucket",
        "backup_remote_region",
    ):
        settings[name] = str(body.get(name) or "").strip()
    settings["backup_remote_url"] = settings["backup_remote_url"].rstrip("/")
    if not kind:
        return {
            **settings,
            "backup_remote_secret": "",
            "backup_passphrase": "",
        }  # off: nothing kept
    url, what = (
        settings["backup_remote_url"],
        "WebDAV folder" if kind == "webdav" else "S3 endpoint",
    )
    if not URL.fullmatch(url):
        raise web.HTTPBadRequest(text=f"The {what} URL must start with http:// or https://")
    if (
        previous.get("backup_remote_secret")
        and url != previous.get("backup_remote_url")
        and not str(body.get("backup_remote_secret") or "").strip()
    ):
        raise web.HTTPBadRequest(text=f"A new {what} URL needs its password or secret key too")
    if kind == "s3" and not (
        settings["backup_remote_bucket"] and settings["backup_remote_user"] and settings["backup_remote_secret"]
    ):
        raise web.HTTPBadRequest(text="Sending backups to S3 needs a bucket, an access key and a secret key")
    if not settings["backup_passphrase"]:
        raise web.HTTPBadRequest(text="Set a passphrase: a backup never leaves the server unencrypted")
    if len(settings["backup_passphrase"]) < 12:
        raise web.HTTPBadRequest(text="The passphrase must be at least 12 characters: a few words are easy to remember")
    if kind == "webdav" and settings["backup_remote_secret"] and not url.startswith("https://"):
        raise web.HTTPBadRequest(
            text="Use an https:// address: over http://, the WebDAV password would cross the network unencrypted"
        )
    return settings


def checked_url(url: str, what: str) -> str:
    """url without its trailing slash, refused unless http(s) with no user name or password in it."""
    url = url.strip().rstrip("/")
    if url and not URL.fullmatch(url):
        raise web.HTTPBadRequest(text=f"The {what} URL must start with http:// or https://")
    try:
        parsed = urlparse(url)
    except ValueError:
        raise web.HTTPBadRequest(text=f"The {what} URL is not valid") from None
    if "@" in parsed.netloc:  # it would show in every error message: a proxy's own login stays in the proxy
        raise web.HTTPBadRequest(text=f"The {what} URL cannot hold a user name or password")
    return url


def check_settings(body: dict, previous: dict) -> dict:
    """Validated settings; an API key left empty keeps the one already saved."""
    settings = {}
    for library in recheck.LIBRARIES:
        try:
            settings.update(recheck.Policy.read(library, {**previous, **body}).settings(library))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
    for name, what in (
        ("sonarr_url", "Sonarr"),
        ("sonarr_public_url", "Sonarr in the browser"),
        ("radarr_url", "Radarr"),
    ):
        settings[name] = checked_url(str(body.get(name) or ""), what)
    for key in SECRET_SETTINGS:
        settings[key] = str(body.get(key) or "").strip() or previous.get(key, "")
    effective = sonarr_sync.load_settings({"settings": previous})  # with the keys and URLs from the environment
    for name, key, what in (("sonarr_url", "sonarr_api_key", "Sonarr"), ("radarr_url", "radarr_api_key", "Radarr")):
        url = settings[name]
        if (
            url
            and effective.get(key)
            and url != str(effective.get(name) or "").rstrip("/")
            and not str(body.get(key) or "").strip()
        ):
            # The saved key belongs to the old address (or to none, once cleared): never hand it to a new one unasked.
            raise web.HTTPBadRequest(text=f"A new {what} URL needs its API key too")
    for key in OFFSITE_SETTINGS:  # where backups go is changed with the password only (backup_offsite)
        settings[key] = previous.get(key, sonarr_sync.SETTINGS_DEFAULTS[key])
    for name in (
        "downloads",
        "downloader_downloads",
        "sonarr_downloads",
        "radarr_downloads",
        "cookies_dir",
        "cache_dir",
        "downloader_config_dir",
    ):
        settings[name] = str(body.get(name) or "").strip().rstrip("/\\")
        check_full_path(settings[name])
    country = str(body.get("country") or "AU").upper()
    if not re.fullmatch(r"[A-Z]{2}", country):
        raise web.HTTPBadRequest(text="The country must be a two-letter code, like US")
    settings["country"] = country
    zone = str(body.get("timezone") or "UTC")
    try:
        sonarr_sync.ZoneInfo(zone)
    except (KeyError, ValueError):
        raise web.HTTPBadRequest(text=f"Unknown time zone {zone!r}")
    settings["timezone"] = zone
    language = str(body.get("language") or previous.get("language") or "en")
    settings["language"] = language if language in i18n.languages() else "en"
    for key, (low, high) in NUMBER_SETTINGS.items():
        try:
            value = float(body.get(key, sonarr_sync.SETTINGS_DEFAULTS[key]))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text=f"{key} must be a number")
        if not low <= value <= high:
            raise web.HTTPBadRequest(text=f"{NUMBER_NAMES.get(key, key)} must be between {low} and {high}")
        settings[key] = int(value) if value.is_integer() else value
    settings["audio_accept"] = check_audio_accept(body.get("audio_accept"), "the settings")
    settings["subs_accept"] = check_audio_accept(body.get("subs_accept"), "the settings", "subtitles")
    settings["audio_prefer"] = check_prefer(body.get("audio_prefer"), "the settings")
    try:
        for kind in ("audio", "subtitles"):
            settings[f"movie_{kind}"] = ", ".join(movies.movie_languages(body, kind))
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    settings["proxy_auth_header"], settings["proxy_auth_from"] = check_proxy_auth(
        body.get("proxy_auth_header"), body.get("proxy_auth_from")
    )
    settings["debug"] = body.get("debug") is True
    mode = str(body.get("upgrade_mode") or "redownload")
    if mode not in ("redownload", "add_track"):
        raise web.HTTPBadRequest(
            text="Choose whether to download the episode again or to add the audio track to the existing file"
        )
    settings["upgrade_mode"] = mode
    other = str(body.get("add_track_other_source") or "ask")
    if other not in ("ask", "add"):
        raise web.HTTPBadRequest(text="For a file from another source, choose to be asked or to add the audio anyway")
    settings["add_track_other_source"] = other
    settings.update(check_library(body, "Sonarr"))
    settings["release_learn"] = body.get("release_learn") is True
    for name in ("download_from", "download_to"):
        at = str(body.get(name) or "").strip()
        if at and not CLOCK_TIME.fullmatch(at):
            raise web.HTTPBadRequest(text="Download window times look like 01:00")
        settings[name] = at
    if bool(settings["download_from"]) != bool(settings["download_to"]):
        raise web.HTTPBadRequest(text="Set both a start and an end time for the download window, or neither")
    settings["download_window_bursts"] = body.get("download_window_bursts") is True
    settings["spoiler_free"] = body.get("spoiler_free") is True
    settings["download_only"] = body.get("download_only") is True
    hook = str(body.get("after_download_url") or "").strip()
    if hook and not URL.fullmatch(hook):
        raise web.HTTPBadRequest(text="The After download address must start with http:// or https://")
    settings["after_download_url"] = hook
    settings["quality_ladder"] = str(body.get("quality_ladder") or "")  # checked against the ladders by save_config
    settings["service_priority"] = (
        check_service_priority(body.get("service_priority"), "the settings")
        if "service_priority" in body
        else sources.normalize_priority_list(previous.get("service_priority"))
    )
    if "upgrade_by_service_priority" in body and body["upgrade_by_service_priority"] is not None:
        raw_upgrade_prio = body["upgrade_by_service_priority"]
        if not isinstance(raw_upgrade_prio, bool):
            raise web.HTTPBadRequest(text="upgrade_by_service_priority must be true or false")
        settings["upgrade_by_service_priority"] = raw_upgrade_prio
    else:
        prev_upgrade_prio = previous.get("upgrade_by_service_priority")
        settings["upgrade_by_service_priority"] = prev_upgrade_prio if isinstance(prev_upgrade_prio, bool) else True
    settings["upgrade_other_groups"] = body.get("upgrade_other_groups") is True
    settings["upgrade_check_new"] = body.get("upgrade_check_new") is True
    every, keep = settings["upgrade_check_days"], settings["upgrade_recheck_days"]
    was = lambda k: previous.get(k, sonarr_sync.SETTINGS_DEFAULTS[k])
    changed = (every, keep) != (
        was("upgrade_check_days"),
        was("upgrade_recheck_days"),
    )  # a Save of anything else goes through
    if (
        changed and every and keep and every >= keep
    ):  # by mj23au: else each check would find every answer gone and ask them all
        raise web.HTTPBadRequest(
            text=f"Check automatically every {every} days is not shorter than Ask again after ({keep} days): "
            f"each check would ask the service about every episode again. Use fewer days."
        )
    settings["workers"] = (
        check_workers(body.get("workers"), previous.get("workers"))
        if "workers" in body
        else copy.deepcopy(previous.get("workers") or [])
    )
    settings["sonarrs"] = check_sonarrs(body.get("sonarrs"), previous.get("sonarrs"), settings["sonarr_url"])
    name = settings["sonarr_name"] = str(body.get("sonarr_name") or "").strip()
    if name and not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,23}", name):
        raise web.HTTPBadRequest(
            text="Name the Sonarr with a letter, then letters, digits or dashes, like sonarr-1080p"
        )
    if name and name in {i["name"] for i in settings["sonarrs"]}:
        raise web.HTTPBadRequest(text=f"Two Sonarr instances are named {name}")
    return settings


async def hide_series(request):
    """Hide a series from the Schedule, or show it again: saved at once, no Save needed."""
    coord = _coordinator(request)
    body = await json_object(request)
    try:
        tvdb_id = int(body.get("tvdbId"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="tvdbId must be a number")
    hide = bool(body.get("hidden"))

    def _apply_hide() -> list[int]:
        with coord.config_store.lock:  # not between a Save's read and its write
            config = read_config()
            hidden = set(config["hidden_series"])
            hidden.add(tvdb_id) if hide else hidden.discard(tvdb_id)
            config["hidden_series"] = sorted(hidden)
            write_config(config)
            return config["hidden_series"]

    with sonarr_sync.on_coordinator(coord):
        return web.json_response(await asyncio.to_thread(_apply_hide))


async def movie_list(request):
    """Radarr's movies, with where each stands, its preferences and its last search; radarr false when no Radarr is set up (#132)."""
    coord = _coordinator(request)
    url, key = movies.radarr_setup(coord)
    if not url:
        return web.json_response({"radarr": False, "movies": []})
    # ended: read before Radarr is asked, so an import that ends while it answers still differs from the stream (#257)
    ended = movies.imports_ended
    try:
        shelves = getattr(request, "app", {}).get(catalogue.SHELVES)
        snapshot = await shelves["movies"].read() if shelves else None
        if shelves:
            shelf = shelves["movies"]
            if not snapshot or shelf.current["source"] != catalogue.fingerprint((url, key)):
                raise web.HTTPServiceUnavailable(text="Library connection changed. Reload the page.")
            ended = shelf.published
        found = await asyncio.to_thread(
            movies.listing, url, key, coord, library=snapshot["movies"] if snapshot else None
        )
    except (requests.RequestException, ValueError) as e:
        raise web.HTTPBadGateway(text=radarr.radarr_failure(e))
    return web.json_response({"radarr": True, "movies": found, "ended": ended})


async def save_movie(request):
    """Save this movie's quality ladder and leave the other YAML keys untouched."""
    if not (tmdb := int(request.match_info["tmdb"])):
        raise web.HTTPBadRequest(text="A movie's TMDB id is a number above 0")
    body, coord = await json_object(request), _coordinator(request)

    def _apply() -> dict:
        with sonarr_sync.on_coordinator(coord), coord.config_store.lock:  # not between a Save's read and its write
            config = read_config()
            ladder = check_ladder_name(body.get("ladder"), config.get("quality_ladders") or [], f"movie {tmdb}")
            setup = movies.setup_of({"ladder": ladder})
            films, kept = dict(config.get("movies") or {}), {}  # a key that is no TMDB id stays as it is
            for same in [k for k in films if str(k) == str(tmdb)]:  # 603 and '603' are one film: merged, none lost
                if isinstance(old := films.pop(same), dict):
                    kept.update({k: v for k, v in old.items() if k not in movies.SETUP})
            if entry := {**kept, **setup}:
                films[tmdb] = entry
            config["movies"] = films
            write_config(config)
            return setup

    return web.json_response(await asyncio.to_thread(_apply))


async def _movie_call(work: Callable[..., object], *args: object, **kwargs: object):
    """A movie's search or download run off the event loop, what stopped it told as the page shows it."""
    try:
        return await _run_ui_sync(work, *args, **kwargs)
    except movies.NotNow as e:
        raise web.HTTPConflict(text=str(e))
    except sonarr_sync.Unmatched as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except (requests.RequestException, radarr.RadarrProtocolError, radarr.RadarrKeyError) as e:
        raise web.HTTPBadGateway(text=radarr.radarr_failure(e))
    except ValueError as e:  # no step of the ladder fits any more, or an option of config.yaml is wrong: not Radarr's
        raise web.HTTPBadRequest(text=no_credentials(e))
    except (EngineError, sonarr_sync.JobFailed, jobs.JobStoreError, OSError) as e:
        raise web.HTTPBadGateway(text=no_credentials(e))


def profile_episode(
    show: dict,
    ep: dict,
    config: dict,
    coord: JobCoordinator,
    *,
    file: dict | None = None,
    service: str = "",
    numbering: Mapping | None = None,
) -> dict:
    ranked, errors, absent, complete = sonarr_sync._probe_and_rank_episode_sources(
        show,
        ep,
        config,
        coord.downloads_dir(),
        target_service=service,
        strict_target=bool(service),
        numbering=numbering,
        coordinator=coord,
        manual=True,
    )
    matches = []
    for candidate in ranked:
        if decision := candidate.get("decision"):
            if show.get("_selection"):
                decision["listing_id"] = sources.listing_id(candidate["show"])
            if file is not None:
                ladder = candidate["ladder"]
                decision["ladder"] = ladder["name"]
                current = stream_profiles.disk(ladder, file)
                decision["comparison"] = stream_profiles.compare(ladder, current, decision)
            matches.append(decision)
    return {
        "id": ep["id"],
        "code": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
        "matches": matches,
        "complete": complete,
        "failures": [{"service": page["service"], "reason": no_credentials(error)} for page, _, error in errors]
        + [{"service": tag, "reason": "Episode unavailable"} for tag in absent],
    }


def profile_episodes(
    coord: JobCoordinator,
    ids: list[int],
    inst: dict | None,
    *,
    extra: dict | None = None,
    service: str = "",
    draft: dict | None = None,
    numbering: Mapping | None = None,
    include_current: bool = True,
    upgrade_only: bool = False,
) -> list[dict]:
    with sonarr_sync.on_coordinator(coord):
        config = sonarr_sync.read_file(coord)
        if inst:
            config = sonarr_sync.instance_config(inst, config)
        if draft:
            combined = {rule["id"]: rule for rule in config.get("scoring_rules", [])}
            combined.update({rule["id"]: rule for rule in draft["_rules"]})
            config = {
                **config,
                "quality_ladders": [draft, *sonarr_sync.ladders(config)],
                "scoring_rules": list(combined.values()),
            }
        results = []
        files = {}
        for ep in sonarr_sync.chosen_episodes(ids, inst=inst):
            tvdb = ep["series"]["tvdbId"]
            show = config["series"].get(tvdb) or config["series"].get(str(tvdb))
            if not show:
                continue
            show = sonarr_sync.selection_for_series(show, tvdb, coord)
            if listing_id := (extra or {}).get("listing_id"):
                show = {**show, "_listing_id": listing_id}
            if draft:
                show = {**show, "ladder": draft["name"], "season_ladders": {}}
            if not sonarr_sync.episode_profiles(show, config, ep["seasonNumber"]):
                continue
            show = sonarr_sync.with_options(show, {**extra, "service": service} if extra else None)
            current = None
            if include_current and ep.get("hasFile"):
                sid = ep["seriesId"]
                if sid not in files:
                    library = sonarr_sync._sonarr_client(coord).episodes(
                        sonarr_sync.sonarr_target(inst), series_id=sid, include_subresources="episodeFile"
                    )
                    files[sid] = {e["id"]: e["episodeFile"] for e in library if e.get("episodeFile")}
                current = files[sid].get(ep["id"], {})
            report = profile_episode(show, ep, config, coord, file=current, service=service, numbering=numbering)
            if upgrade_only:
                eligible = []
                for choice in report["matches"]:
                    comparison = choice.get("comparison", {})
                    if comparison.get("upgrade"):
                        eligible.append(choice)
                    else:
                        report["failures"].append(
                            {"service": choice["service"], "reason": comparison.get("reason", "File unavailable")}
                        )
                report["matches"] = eligible
            results.append(report)
        return results


def _listing_override(body: dict, service: str, extra: dict | None) -> dict | None:
    if "listing_id" not in body:
        return extra
    key = body["listing_id"]
    if not service or not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise web.HTTPBadRequest(text="Choose a valid listing and service")
    return {**(extra or {}), "listing_id": key}


async def profile_preview(request: web.Request) -> web.Response:
    body = await json_object(request)
    if body.get("templates") is True:
        return web.json_response(stream_profiles.templates())
    coord = _coordinator(request)
    draft = None
    if "ladder" in body:
        try:
            rules = stream_profiles.checked_rules(body.get("scoring_rules"))
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e)) from None
        ladder = check_ladders([body["ladder"]], (), rules)[0]
        if "profile" not in ladder:
            raise web.HTTPBadRequest(text="Choose a streaming profile")
        draft = stream_profiles.resolve(ladder, {"scoring_rules": rules})
    if draft and type(body.get("tmdb")) is int and 0 < body["tmdb"] < 10**9:
        report = await _movie_call(movies.search_movie, body["tmdb"], coord, draft=draft)
        return web.json_response(
            [
                {
                    "complete": not report.failures,
                    "matches": [m.decision for m in report.matches if m.ladder_fit],
                    "failures": [
                        {"service": m.service, "reason": m.track_error} for m in report.matches if not m.ladder_fit
                    ]
                    + [failure.to_public() for failure in report.failures],
                }
            ]
        )
    ids = body.get("episodeIds")
    if not isinstance(ids, list) or not ids or not all(type(i) is int and i > 0 for i in ids):
        raise web.HTTPBadRequest(text="Choose an episode to test")
    service = body.get("service", "")
    if not isinstance(service, str) or not isinstance(body.get("sonarr", ""), str):
        raise web.HTTPBadRequest(text="Choose a service and Sonarr instance by name")
    inst = sonarr_named(body.get("sonarr", ""), coordinator=coord)
    extra = None
    if "options" in body:
        if not isinstance(body["options"], dict):
            raise web.HTTPBadRequest(text="Expected download options")
        extra = {
            "options": check_options(real_options(body["options"], {}), options.dl_specs(), "preview"),
            "bypass_ladder": body.get("bypass_ladder") is True,
        }
    extra = _listing_override(body, service, extra)
    result = await _run_ui_sync(
        profile_episodes,
        coord,
        ids,
        inst,
        draft=draft,
        service=service,
        extra=extra,
        upgrade_only=body.get("profile_upgrade") is True,
    )
    return web.json_response(result)


async def search_movie(request):
    """A movie looked for now on every service set up: the matches, best first, and the services that failed."""
    report = await _movie_call(movies.search_movie, int(request.match_info["tmdb"]), _coordinator(request))
    return web.json_response(report.to_public())


async def download_movie(request):
    """A movie downloaded now: from the {service, title} picked, else from its best match. A file that waits for
    Radarr's import is handed to it again instead."""
    body = await json_object(request) if request.can_read_body else {}
    tmdb, coord = int(request.match_info["tmdb"]), _coordinator(request)
    service, title = (str(body.get(k) or "").strip() for k in ("service", "title"))
    replace = body.get("replace", False)
    if not isinstance(replace, bool):
        raise web.HTTPBadRequest(text="replace must be a boolean")
    retry = body.get("retry", False)
    if not isinstance(retry, bool):
        raise web.HTTPBadRequest(text="retry must be a boolean")
    if service:
        known = await _known_services_async(request, coord)
        if known is not None and service not in known:
            with sonarr_sync.on_coordinator(coord):
                cfg = read_config()
                if sonarr_sync.configured_worker_for_service(service, cfg, coordinator=coord):
                    known = None
        check_service(service, known, f"movie {tmdb}")
    if title and not movies.safe_locator(title):
        raise web.HTTPBadRequest(text=f"The title of movie {tmdb} is not valid")
    if title and not service:
        raise web.HTTPBadRequest(text="Pick the service this title is on")
    upgrade = body.get("profile_upgrade", False)
    if not isinstance(upgrade, bool) or (upgrade and not (replace and service and title and body.get("profile_stamp"))):
        raise web.HTTPBadRequest(text="Select a reviewed movie upgrade")
    await _movie_call(
        movies.download_now,
        tmdb,
        coord,
        service=service or None,
        title=title or None,
        catalog=body.get("catalog"),
        replace=replace,
        retry=retry,
        **({"profile_upgrade": True} if upgrade else {}),
        **(
            {"profile_stamp": body["profile_stamp"], "reviewed_file": body.get("movieFileId")}
            if body.get("profile_stamp")
            else {}
        ),
    )
    return web.json_response({"queued": True})


async def test_notification(request):
    """A test message to each address given, one by one: what each one said."""
    saved = [t["url"] for t in sonarr_sync.notification_targets(read_config()["notifications"])]
    urls = check_urls([real_url(str(u), saved) for u in (await json_object(request)).get("urls") or []])
    if not urls:
        raise web.HTTPBadRequest(text="Add a notification address first")
    lang = sonarr_sync.SETTINGS.get("language", "en")
    title, message = (
        i18n.tr_lines(t, lang)
        for t in (
            "Test: notifications work",
            "A downloaded episode will look like this.",
        )
    )

    def one(url):
        return {
            "app": sonarr_sync.app_of(url),
            "error": sonarr_sync.send_to(
                url,
                "success",
                title,
                message,
                {"service": "RMCP", "size": "1.4 GB", "took": "38 s"},
            ),
        }

    results = await asyncio.gather(*(asyncio.to_thread(one, u) for u in urls))
    await asyncio.to_thread(
        sonarr_sync.note_sent,
        "success",
        title,
        [
            {
                "app": r["app"],
                "ok": not r["error"],
                **({"error": r["error"]} if r["error"] else {}),
            }
            for r in results
        ],
    )
    return web.json_response({"results": [{"ok": not r["error"], "error": r["error"]} for r in results]})


async def sent_notifications(request):
    coord = _coordinator(request)
    sent_file = coord.data_path(sonarr_sync.SENT_FILE.name)
    held_file = coord.data_path(sonarr_sync.HELD_FILE.name)
    return web.json_response(
        {
            "sent": read_json(sent_file, []),
            "held": len(read_json(held_file, [])),
        }
    )


TMDB_CACHE = sonarr_sync.DATA / "tmdb_cache.json"  # legacy path (migrated to state.db cache_entries)
TMDB_SUGGEST_STORE = state_db.TMDB_SUGGEST_STORE
TMDB_NETWORKS_STORE = state_db.TMDB_NETWORKS_STORE
TMDB_PROVIDERS_STORE = state_db.TMDB_PROVIDERS_STORE
TMDB_CACHE_DAYS = 7
# Bump when SITES, NETWORKS, unwrap or scrape rules change so week-old caches re-scrape.
SUGGEST_MAP = 9


def _checked_updated_at(entry: object) -> str:
    return str(entry.get("checked") or "") if isinstance(entry, Mapping) else ""


def _tmdb_cache_target(
    store: str,
    filename: str,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> tuple[state_db.StateDB, str, Path]:
    if target is None:
        target = sonarr_sync.current_coordinator()
    if isinstance(target, JobCoordinator):
        db = target.state_db()
        return db, store, db.path.parent / filename
    if isinstance(target, state_db.StateDB):
        return target, store, target.path.parent / filename
    resolved = Path(target).resolve(strict=False)
    db = state_db.StateDB.for_path(resolved.parent / "state.db")
    scoped_store = store if resolved.name == filename else f"{store}:{resolved.name}"
    return db, scoped_store, resolved


def _ensure_tmdb_cache_migrated(db: state_db.StateDB, store: str, legacy_path: Path) -> None:
    db.ensure_store_migrated(
        store,
        lambda target: target.migrate_json_dict_cache(
            store,
            legacy_path,
            updated_at_fn=_checked_updated_at,
            value_filter=lambda v: isinstance(v, dict),
        ),
    )


def _read_tmdb_cache_entry(
    store: str,
    filename: str,
    key: int | str,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, object] | None:
    db, scoped_store, legacy_path = _tmdb_cache_target(store, filename, target)
    try:
        _ensure_tmdb_cache_migrated(db, scoped_store, legacy_path)
        entry = db.get_cache_entry(scoped_store, str(key))
    except OSError as error:
        print(f"Could not read {store}: {type(error).__name__}", flush=True)
        return None
    return entry if isinstance(entry, dict) else None


def _read_tmdb_cache_entries(
    store: str,
    filename: str,
    keys: Sequence[str] | None = None,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, dict[str, object]]:
    db, scoped_store, legacy_path = _tmdb_cache_target(store, filename, target)
    try:
        _ensure_tmdb_cache_migrated(db, scoped_store, legacy_path)
        entries = db.get_cache_entries(scoped_store, keys)
    except OSError as error:
        print(f"Could not read {store}: {type(error).__name__}", flush=True)
        return {}
    return {k: v for k, v in entries.items() if isinstance(v, dict)}


def _write_tmdb_cache_entries(
    store: str,
    filename: str,
    batch: Mapping[str, Mapping[str, object]],
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> bool:
    if not batch:
        return True
    db, scoped_store, legacy_path = _tmdb_cache_target(store, filename, target)
    try:
        _ensure_tmdb_cache_migrated(db, scoped_store, legacy_path)
        db.set_cache_entries(scoped_store, batch, updated_at_fn=_checked_updated_at)
        return True
    except OSError as error:
        print(f"Could not update {store}: {type(error).__name__}", flush=True)
        return False


def _read_tmdb_suggest(
    tmdb_id: int | str,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, object] | None:
    return _read_tmdb_cache_entry(TMDB_SUGGEST_STORE, "tmdb_cache.json", tmdb_id, target)


def _read_tmdb_suggests(
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, dict[str, object]]:
    return _read_tmdb_cache_entries(TMDB_SUGGEST_STORE, "tmdb_cache.json", None, target)


def _write_tmdb_suggest(
    tmdb_id: int | str,
    entry: Mapping[str, object],
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> bool:
    return _write_tmdb_cache_entries(TMDB_SUGGEST_STORE, "tmdb_cache.json", {str(tmdb_id): entry}, target)


def _read_tmdb_network(
    tmdb_id: int | str,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, object] | None:
    return _read_tmdb_cache_entry(TMDB_NETWORKS_STORE, "tmdb_networks.json", tmdb_id, target)


def _read_tmdb_networks(
    keys: Sequence[str] | None = None,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, dict[str, object]]:
    return _read_tmdb_cache_entries(TMDB_NETWORKS_STORE, "tmdb_networks.json", keys, target)


def _write_tmdb_networks(
    batch: Mapping[str, Mapping[str, object]],
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> bool:
    return _write_tmdb_cache_entries(TMDB_NETWORKS_STORE, "tmdb_networks.json", batch, target)


def _read_tmdb_provider(
    country: str,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, object] | None:
    return _read_tmdb_cache_entry(TMDB_PROVIDERS_STORE, "tmdb_providers.json", country, target)


def _write_tmdb_provider(
    country: str,
    entry: Mapping[str, object],
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> bool:
    return _write_tmdb_cache_entries(TMDB_PROVIDERS_STORE, "tmdb_providers.json", {country: entry}, target)


async def suggest(request):
    """TMDB's where-to-watch links, cached a week per series: opening a series costs no request."""
    coord = _coordinator(request)
    tmdb_id_int = _parse_positive_int_id(request.match_info["tmdb_id"], "TMDB ID")
    tmdb_id = str(tmdb_id_int)
    with sonarr_sync.on_coordinator(coord):
        countries = read_config()["tmdb_countries"]
    hit = await asyncio.to_thread(_read_tmdb_suggest, tmdb_id, coord)

    def suggest_stale(entry: dict | None) -> bool:
        if not entry or entry.get("countries") != countries:
            return True
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(entry["checked"])
        except (KeyError, TypeError, ValueError):
            return True
        if age >= timedelta(days=TMDB_CACHE_DAYS):
            return True
        if entry.get("map") != SUGGEST_MAP:
            return True  # new site/network/unwrap mapping; re-scrape
        if age >= NAMING_RETRY and any((link or {}).get("naming_retry") for link in entry.get("links") or []):
            return True  # a service's titles couldn't be named then (named_titles)
        # Before Stream/Buy split and kind labels: refresh so Buy rows and unlabelled chips do not linger.
        return any("kind" not in (link or {}) for link in entry.get("links") or [])

    if suggest_stale(hit) or request.query.get("refresh"):
        # Only links checked for the saved countries may stand in for a failed lookup: another region's mislead.
        kept = hit if hit and hit.get("countries") == countries else None
        try:
            domains = await _service_domains_async(request)
            with sonarr_sync.on_coordinator(coord):
                found = await asyncio.gather(
                    *(asyncio.to_thread(tmdb_links, tmdb_id_int, c, domains) for c in countries)
                )
        except EngineError as e:
            if not kept:
                raise web.HTTPBadGateway(text=no_credentials(e))
            found = None
        except requests.RequestException as e:
            if not kept:
                raise web.HTTPBadGateway(text=tmdb_error(e))
            found = None  # keep the old links rather than show nothing
        if found is not None:
            links = without_covered_episodes(merge_countries(found))
            with sonarr_sync.on_coordinator(coord):
                links = await _run_ui_sync(searched_in_place, links, tmdb_id_int)
                links = await _run_ui_sync(named_titles, links, tmdb_id_int)
            # Prefer at read time only: cache keeps Channel rows so a later-uninstalled home still leaves them.
            hit = {
                "countries": countries,
                "checked": datetime.now(timezone.utc).isoformat(),
                "map": SUGGEST_MAP,
                "links": links,
            }
            await asyncio.to_thread(_write_tmdb_suggest, tmdb_id, hit, coord)
    try:
        domains = await _service_domains_async(request)
    except EngineError:
        domains = {}
    lookups = _get_network_lookups(asyncio.get_running_loop(), coord, create=False)
    pending = lookups.pending.get(tmdb_id) if lookups is not None else None
    with sonarr_sync.on_coordinator(coord):
        shown = await _run_ui_sync(
            lambda: prefer_download_links(
                installed_links(hit["links"]),
                series_network(tmdb_id, request.query.get("network", ""), pending=pending),
            )
        )
    return web.json_response(
        {
            "links": shown,
            "brands": brand_fallbacks(hit["links"], shown, domains),
            "checked": hit["checked"],
        }
    )


AVAILABILITY_CACHE = sonarr_sync.DATA / "availability_cache.json"
AVAILABILITY_STORE = state_db.AVAILABILITY_STORE
AVAILABILITY_CACHE_HOURS = 24
AVAILABILITY_QUALITY_TTL_DAYS = 7
MAX_SQLITE_INT = (1 << 63) - 1


def _parse_positive_int_id(raw: str, label: str = "ID") -> int:
    if not raw or len(raw) > 19 or not raw.isascii() or not raw.isdigit():
        raise web.HTTPBadRequest(text=f"Invalid {label}")
    value = int(raw)
    if value < 1 or value > MAX_SQLITE_INT:
        raise web.HTTPBadRequest(text=f"Invalid {label}")
    return value


def _availability_updated_at(entry: object) -> str:
    return str(entry.get("checked") or "") if isinstance(entry, Mapping) else ""


def _availability_target(
    target: JobCoordinator | state_db.StateDB | Path,
) -> tuple[state_db.StateDB, str, Path]:
    if isinstance(target, JobCoordinator):
        db = target.state_db()
        return db, AVAILABILITY_STORE, db.path.parent / "availability_cache.json"
    if isinstance(target, state_db.StateDB):
        return target, AVAILABILITY_STORE, target.path.parent / "availability_cache.json"
    resolved = Path(target).resolve(strict=False)
    db = state_db.StateDB.for_path(resolved.parent / "state.db")
    store = (
        AVAILABILITY_STORE if resolved.name == "availability_cache.json" else f"{AVAILABILITY_STORE}:{resolved.name}"
    )
    return db, store, resolved


def _ensure_availability_migrated(db: state_db.StateDB, store: str, legacy_path: Path) -> None:
    db.ensure_store_migrated(
        store,
        lambda target: target.migrate_json_dict_cache(
            store,
            legacy_path,
            updated_at_fn=_availability_updated_at,
            value_filter=lambda v: isinstance(v, dict),
        ),
    )


def _read_availability_entry(
    target: JobCoordinator | state_db.StateDB | Path,
    tvdb_key: str,
) -> dict[str, object] | None:
    db, store, legacy_path = _availability_target(target)
    try:
        _ensure_availability_migrated(db, store, legacy_path)
        entry = db.get_cache_entry(store, str(tvdb_key))
    except OSError:
        return None
    return entry if isinstance(entry, dict) else None


def _read_availability_entries(
    target: JobCoordinator | state_db.StateDB | Path,
    tvdb_keys: Sequence[str] | None = None,
    *,
    strict: bool = False,
) -> dict[str, dict[str, object]]:
    db, store, legacy_path = _availability_target(target)
    try:
        _ensure_availability_migrated(db, store, legacy_path)
        entries = db.get_cache_entries(store, tvdb_keys)
    except OSError:
        if strict:
            raise
        return {}
    return {k: v for k, v in entries.items() if isinstance(v, dict)}


def _write_availability_entry(
    target: JobCoordinator | state_db.StateDB | Path,
    tvdb_key: str,
    entry: Mapping[str, object],
) -> None:
    db, store, legacy_path = _availability_target(target)
    _ensure_availability_migrated(db, store, legacy_path)
    payload = dict(entry)
    db.set_cache_entry(store, str(tvdb_key), payload, updated_at=_availability_updated_at(payload))


def _record_availability_membership(
    target: JobCoordinator | state_db.StateDB | Path,
    tvdb_key: str,
    started_ns: int,
    current_tags: Sequence[str],
) -> None:
    db, store, _ = _availability_target(target)
    db.record_availability_membership(store, tvdb_key, started_ns, current_tags)


def _series_ladder(show: Mapping[str, object] | None, config: Mapping[str, object]) -> dict | None:
    if isinstance(show, Mapping) and show.get("service"):
        return sonarr_sync.ladder_of(dict(show), dict(config))
    settings = config.get("settings")
    name = (
        (show.get("ladder") if isinstance(show, Mapping) else None)
        or (settings.get("quality_ladder") if isinstance(settings, Mapping) else None)
        or ""
    )
    if not name or name == "off":
        return None
    return sonarr_sync.ladder_of({"ladder": name}, dict(config))


def _availability_service_signatures(
    target_services: Sequence[Mapping[str, object]],
    serie: Mapping[str, object],
    show: Mapping[str, object],
    config: Mapping[str, object],
    cookie_files: Mapping[str, Sequence[Mapping[str, object]]],
    auth_status: Mapping[str, Mapping[str, object]],
    *,
    coordinator: JobCoordinator | None = None,
) -> tuple[str, dict[str, str], str]:
    """Deterministic SHA-256 signatures for the full probe, each service, and pre-#283 legacy caches."""
    attached_by_tag = availability.attached_source_by_service(sources.series_sources(show))
    profile_stamp = profile_fingerprint(show, config)
    serie_title = str(serie.get("title") or "")
    serie_year = serie.get("year")
    per_service = []
    legacy_per_service = []
    per_service_sigs: dict[str, str] = {}
    for svc in sorted(target_services, key=lambda s: str(s.get("tag") or "")):
        tag = str(svc.get("tag") or "")
        src = attached_by_tag.get(tag)
        probe_show = src if src is not None else {"service": tag}
        dl_opts, svc_opts = sonarr_sync.stacked(probe_show, dict(config))
        opt_hash = hashlib.sha256(
            json.dumps(
                {"dl": _plain_json(dl_opts), "svc": _plain_json(svc_opts)},
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()
        svc_defaults = (
            (config.get("service_defaults") or {}) if isinstance(config.get("service_defaults"), Mapping) else {}
        )
        tag_defaults = svc_defaults.get(tag) if isinstance(svc_defaults.get(tag), Mapping) else {}
        worker_backend = sonarr_sync.configured_worker_for_service(tag, config, coordinator=coordinator) or str(
            tag_defaults.get("backend") or ""
        )
        c_entries = sorted(
            [
                {
                    "profile": str(c.get("profile") or ""),
                    "updated": c.get("updated"),
                    "count": c.get("count"),
                    "expired": bool(c.get("expired")),
                    "unreadable": bool(c.get("unreadable")),
                }
                for c in (cookie_files.get(tag) or ())
                if isinstance(c, Mapping)
            ],
            key=lambda item: item["profile"],
        )
        raw_auth = auth_status.get(tag)
        auth_info = raw_auth if isinstance(raw_auth, Mapping) else {}
        listings = [
            {k: s[k] for k in sources.SOURCE_OWN_KEYS if k in s and k != "ladder"}
            for s in sources.series_sources(show)
            if s["service"] == tag
        ]
        svc_payload = {
            "listings": hashlib.sha256(
                json.dumps(_plain_json(listings), sort_keys=True, default=str).encode()
            ).hexdigest()
            if listings
            else "",
            "tag": tag,
            "title": str(src.get("title") or "") if src is not None else "",
            "options_hash": opt_hash,
            **({"profile_stamp": profile_stamp} if profile_stamp else {}),
            "worker": worker_backend,
            "cookies": c_entries,
            "auth_state": str(auth_info.get("state") or ""),
            "auth_needs_action": bool(auth_info.get("needs_user_action")),
        }
        legacy_per_service.append({**svc_payload, "auth_validated_at": str(auth_info.get("validated_at") or "")})
        if sources.display_services_for_adapter(tag):
            svc_payload["catalog_split"] = 1
        per_service.append(svc_payload)
        per_service_sigs[tag] = hashlib.sha256(
            json.dumps(
                {"series_title": serie_title, "series_year": serie_year, **svc_payload},
                sort_keys=True,
                default=str,
            ).encode()
        ).hexdigest()
    payload = {
        "title": serie_title,
        "year": serie_year,
        "services": per_service,
    }
    legacy_payload = {
        "title": serie_title,
        "year": serie_year,
        "services": legacy_per_service,
    }
    full_sig = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    legacy_sig = hashlib.sha256(json.dumps(legacy_payload, sort_keys=True, default=str).encode()).hexdigest()
    return full_sig, per_service_sigs, legacy_sig


def _availability_probe_signature(
    target_services: Sequence[Mapping[str, object]],
    serie: Mapping[str, object],
    show: Mapping[str, object],
    config: Mapping[str, object],
    cookie_files: Mapping[str, Sequence[Mapping[str, object]]],
    auth_status: Mapping[str, Mapping[str, object]],
    *,
    coordinator: JobCoordinator | None = None,
) -> str:
    """Deterministic SHA-256 signature of effective per-service availability probe inputs."""
    full_sig, _, _ = _availability_service_signatures(
        target_services,
        serie,
        show,
        config,
        cookie_files,
        auth_status,
        coordinator=coordinator,
    )
    return full_sig


def _merge_availability_cache(
    target: JobCoordinator | state_db.StateDB | Path,
    tvdb_key: str,
    **update,
) -> dict[str, object]:
    try:
        return _merge_availability_batch(target, {tvdb_key: update})[tvdb_key]
    except OSError as error:
        label = target.name if isinstance(target, Path) else AVAILABILITY_STORE
        print(f"Could not update {label}: {type(error).__name__}", flush=True)
        return availability.merge_availability_cache_entry(None, **update)


def _merge_availability_batch(
    target: JobCoordinator | state_db.StateDB | Path,
    updates: dict[str, dict],
) -> dict[str, dict[str, object]]:
    """Merge only touched series rows inside one SQLite write transaction."""
    db, store, legacy_path = _availability_target(target)
    _ensure_availability_migrated(db, store, legacy_path)
    if not updates:
        return {}
    merged_entries: dict[str, dict[str, object]] = {}
    pending_membership: list[tuple[str, int, list[str]]] = []

    def _record_committed_membership() -> None:
        for key, started, tags in pending_membership:
            db.record_availability_membership_locked(store, key, started, tags)

    with db.write(on_commit=_record_committed_membership) as conn:
        existing_map = db.get_cache_entries_in(conn, store, list(updates))
        to_upsert: dict[str, dict[str, object]] = {}
        for key, update in updates.items():
            observed = db.get_availability_membership_locked(store, key)
            existing = existing_map.get(key)
            merged = availability.merge_availability_cache_entry(
                existing if isinstance(existing, Mapping) else None,
                **update,
                observed_membership=observed,
            )
            merged_entries[key] = merged
            if merged != existing:
                to_upsert[key] = merged
        if to_upsert:
            db.upsert_cache_entries_in(
                conn,
                store,
                to_upsert,
                updated_at_fn=_availability_updated_at,
            )
        for key, entry in merged_entries.items():
            pending_membership.append(
                (
                    key,
                    int(entry.get("membership_started") or 0),
                    list(entry.get("configured_services") or []),
                )
            )
    return merged_entries


async def series_availability(request):
    """Live multi-service season & quality availability for one Sonarr series, cached 24 hours."""
    coord = _coordinator(request)
    tvdb = _parse_positive_int_id(request.match_info["tvdb"], "series ID")
    tvdb_str = str(tvdb)

    raw_priority = request.query.get("priority")
    preview_priority: list[str] | None = None
    if raw_priority is not None:
        preview_priority = sources.normalize_priority_list(raw_priority)
        if any(not sources.SERVICE_TAG_RE.fullmatch(tag) for tag in preview_priority):
            raise web.HTTPBadRequest(text="Invalid service tag in priority parameter")

    requested_services: list[str] | None = None
    if "service" in request.query:
        raw_tokens = [
            part.strip() for raw_val in request.query.getall("service") for part in raw_val.split(",") if part.strip()
        ]
        if not raw_tokens or any(not sources.SERVICE_TAG_RE.fullmatch(tag) for tag in raw_tokens):
            raise web.HTTPBadRequest(text="Invalid service tag in service parameter")
        requested_services = raw_tokens

    raw_refresh = request.query.get("refresh")
    force_refresh = False
    if raw_refresh is not None:
        norm_refresh = raw_refresh.strip().lower()
        if norm_refresh in ("1", "true", "yes", "on"):
            force_refresh = True
        elif norm_refresh in ("0", "false", "no", "off"):
            force_refresh = False
        else:
            raise web.HTTPBadRequest(text="Invalid refresh parameter")

    cached_only = request.query.get("cached") == "1"
    cache = None
    if cached_only:
        if force_refresh or requested_services:
            raise web.HTTPBadRequest(text="Cached availability cannot request a refresh")
        entry = await asyncio.to_thread(_read_availability_entry, coord, tvdb_str)
        if entry is None:
            return web.json_response({"tvdb_id": tvdb, "cached": True, "services": []})
        cache = {tvdb_str: entry}

    snapshot_started = time.time_ns()
    with sonarr_sync.on_coordinator(coord):
        config = await asyncio.to_thread(_read_config_readonly)
    show = (config.get("series") or {}).get(tvdb) or {}

    def _lookup_serie() -> dict | None:
        with sonarr_sync.on_coordinator(coord):
            entries = sonarr_series()
            found = next((s for s in entries if int(s.get("tvdbId") or 0) == tvdb), None)
            if found is not None:
                return found
            if (config.get("settings") or {}).get("sonarrs"):
                try:
                    _, only_there = sonarrs_of_series({int(s.get("tvdbId") or 0) for s in entries if s.get("tvdbId")})
                    return next((s for s in only_there if int(s.get("tvdbId") or 0) == tvdb), None)
                except sonarr.SONARR_ERRORS:
                    return None
            return None

    try:
        serie = await asyncio.to_thread(_lookup_serie)
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e)) from None
    if serie is None:
        raise web.HTTPNotFound(text=f"Series {tvdb} not found in Sonarr")

    context = await _tv_services(coord, config, request)
    result = await _refresh_series(
        coord,
        serie,
        show,
        context,
        snapshot_started,
        requested_services=requested_services,
        force_refresh=force_refresh,
        cached_only=cached_only,
        cache=cache,
        preview_priority=preview_priority,
    )
    if "episode" in request.query:
        episode_id = _parse_positive_int_id(request.query["episode"], "episode ID")
        inst = sonarr_named(request.query.get("sonarr", ""), coordinator=coord)
        result["episode"] = await _run_ui_sync(
            _check_episode, coord, tvdb, episode_id, config, result["services"], inst
        )
    return web.json_response(result)


def _check_episode(coord, tvdb, episode_id, config, rows, inst):
    with sonarr_sync.on_coordinator(coord):
        try:
            episodes = sonarr_sync.chosen_episodes([episode_id], inst=inst)
        except sonarr.SONARR_ERRORS as exc:
            raise web.HTTPBadGateway(text=sonarr_failure(exc)) from None
        ep = next((e for e in episodes if e["id"] == episode_id and e["series"]["tvdbId"] == tvdb), None)
        if not ep:
            raise web.HTTPNotFound(text="Episode not found in this series")
        if inst:
            config = sonarr_sync.instance_config(inst, config)
        show = sources.selection_show(config["series"].get(tvdb) or {}, rows)
        ranked, errors, _, complete = sonarr_sync._probe_and_rank_episode_sources(
            show, ep, config, coord.downloads_dir(), coordinator=coord, manual=True
        )
        offers = [
            {
                "service": c["service"],
                "listing_id": sources.listing_id(c["show"]),
                "catalog": sources.listing_key(c["show"])[1],
                "video": quality.track_label(c["track"]),
                "code": c["service_sxxeyy"],
            }
            for c in ranked
        ]
        failures = [{"service": p["service"], "reason": no_credentials(err)} for p, _, err in errors]
        for row in rows:
            if row.get("excluded") or row["service"] in {c["service"] for c in offers}:
                continue
            if row.get("match") == "needs_confirmation":
                failures.append({"service": row["service"], "reason": "Needs Confirmation"})
            elif row.get("status") in ("error", "needs_auth"):
                complete = False
                failures.append({"service": row["service"], "reason": "Check incomplete"})
        reasons = [f["reason"] for f in failures if f["reason"] not in ("Payment required", "Access denied")]
        state = "Available" if offers else "Check incomplete" if not complete else next(iter(reasons), "Unavailable")
        return {"state": state, "offers": offers, "failures": failures}


async def _tv_services(coord: JobCoordinator, config: Mapping, request=None) -> dict:
    return (await _service_context(coord, config, request)).tv


async def _service_context(coord: JobCoordinator, config: Mapping, request=None) -> movies.ServiceInputs:
    try:
        service_entries = await _async_all_services(request)
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e)) from None

    try:
        auth_profiles = await _engine(request).auth.list_profiles()
    except EngineError:
        auth_profiles = {}

    try:
        c_state = await _cookie_state_async(request, services=service_entries, config=config)
        cookie_files = c_state.get("files") or {}
        cookie_folder = c_state.get("folder")
        used_services = list(c_state.get("used") or ())
    except (EngineError, cdm.CdmError, OSError):
        cookie_files, cookie_folder = {}, None
        used_services = eligibility.series_used_services(config)

    summary = await asyncio.to_thread(_run_summary, coord, service_entries, service_entries)
    settings = config.get("settings") or {}
    country = str(settings.get("country") or (await asyncio.to_thread(coord.settings)).get("country") or "")
    context = dict(
        all_services=service_entries,
        config=config,
        cookie_files=cookie_files,
        auth_profiles=auth_profiles,
        auth_status=summary.authentication,
        used_services=used_services,
        country=country,
        service_name_fn=sonarr_sync.service_name,
    )
    return movies.ServiceInputs(context, summary.validated_services, cookie_folder)


async def _refresh_series(
    coord: JobCoordinator,
    serie: dict,
    show: dict,
    context: dict,
    snapshot_started: int,
    *,
    requested_services=None,
    force_refresh=False,
    cached_only=False,
    cache=None,
    preview_priority=None,
    policy: recheck.Policy | None = None,
):
    tvdb = int(serie["tvdbId"])
    tvdb_str = str(tvdb)
    config, cookie_files, auth_status = context["config"], context["cookie_files"], context["auth_status"]
    attached_sources = sources.series_sources(show)
    target_services = availability.configured_services(
        **context, extra_services=[src["service"] for src in attached_sources]
    )
    current_tags = sorted(str(s["tag"]) for s in target_services)
    only_services: list[str] | None = None
    if policy:
        force_refresh = policy.mode == "full"
        only_services = [tag for tag in current_tags if not policy.services or tag in policy.services]
        if not only_services:
            return None
    elif requested_services is not None:
        exact_tags = {str(s["tag"]) for s in target_services}
        lower_tags = {str(s["tag"]).casefold(): str(s["tag"]) for s in target_services}
        resolved_services: list[str] = []
        seen_resolved: set[str] = set()
        for raw_tag in requested_services:
            matched_tag = raw_tag if raw_tag in exact_tags else lower_tags.get(raw_tag.casefold())
            if matched_tag is None:
                raise web.HTTPBadRequest(text=f"Service {raw_tag} is not configured for availability checks")
            if matched_tag not in seen_resolved:
                seen_resolved.add(matched_tag)
                resolved_services.append(matched_tag)
        only_services = resolved_services

    full_probe_signature, service_signatures, legacy_probe_signature = _availability_service_signatures(
        target_services,
        serie,
        show,
        config,
        cookie_files,
        auth_status,
        coordinator=coord,
    )

    if cache is None:
        raw_hit = await asyncio.to_thread(_read_availability_entry, coord, tvdb_str)
    else:
        raw_hit = cache.get(tvdb_str)
    cached_entry = raw_hit if isinstance(raw_hit, Mapping) else None

    plan_now = coord.now()
    plan = availability.plan_availability_refresh(
        target_services,
        service_signatures,
        cached_entry,
        auth_status=auth_status,
        force_refresh=force_refresh,
        only_services=only_services,
        now=plan_now,
        partial=bool(policy and policy.mode == "partial"),
        service_ttl=policy.ttl if policy else timedelta(hours=AVAILABILITY_CACHE_HOURS),
        probe_signature=full_probe_signature,
        legacy_probe_signature=legacy_probe_signature,
    )

    if policy and not plan.to_probe:
        return None

    ladder = _series_ladder(show, config)

    def _run_in_context(fn):
        with sonarr_sync.on_coordinator(coord):
            return fn()

    def _generate_dv_for(service_tag: str) -> bool:
        src = next((s for s in attached_sources if s["service"] == service_tag), None)
        probe_show = src if src is not None else {"service": service_tag}
        return sonarr_sync.generate_dv_of(probe_show, config)

    if cached_only:
        is_cache_hit = True
        attached = {sources.listing_key(src) for src in attached_sources}
        compatible_rows = [
            row
            for tag, group in (plan.kept_rows | plan.cached_rows_for_delta).items()
            for row in group
            if not plan.force_tracks_by_service.get(tag) or sources.listing_key(row) in attached
        ]
        hit = {**(cached_entry or {}), "services": compatible_rows}
    elif plan.to_probe:
        is_cache_hit = False
        probe_started = snapshot_started

        def _search_service(tag: str, query: str) -> list[dict]:
            _, eng = sonarr_sync.resolve_worker(tag, config, coordinator=coord, require_service=False)
            params = sonarr_sync.sign_in_params({"service": tag}, config, eng)
            return list(eng.catalogue.search(tag, query, options=params).results)

        def _list_titles_for_probe(probe_show: dict) -> list[dict]:
            _, eng = sonarr_sync.resolve_worker(probe_show["service"], config, coordinator=coord, require_service=False)
            params = sonarr_sync.serve_params(probe_show, config, eng)
            return eng.catalogue.list_titles(probe_show["service"], str(probe_show["title"]), options=params).titles

        def _list_tracks_for_probe(probe_show: dict, rep_key: str) -> list[dict]:
            _, eng = sonarr_sync.resolve_worker(probe_show["service"], config, coordinator=coord, require_service=False)
            params = sonarr_sync.serve_params(probe_show, config, eng)
            req = {
                **params,
                "service": probe_show["service"],
                "title_id": str(probe_show["title"]),
                "wanted": [rep_key],
            }
            return sonarr_sync.list_tracks(probe_show, config, req, EVERY_TRACK, engine=eng)

        probed = await _run_ui_sync(
            availability.probe_series_availability,
            list(plan.to_probe),
            serie,
            show=show,
            config=config,
            ladder=ladder,
            search_fn=_search_service,
            list_titles_fn=_list_titles_for_probe,
            list_tracks_fn=_list_tracks_for_probe,
            title_key_fn=title_key,
            generate_dv_fn=_generate_dv_for,
            sanitize_error_fn=no_credentials,
            service_name_fn=sonarr_sync.service_name,
            run_in_context=_run_in_context,
            cached_rows=plan.cached_rows_for_delta,
            cached_checked=str(cached_entry.get("checked") or "") if cached_entry is not None else None,
            force_tracks=False,
            force_tracks_by_service=plan.force_tracks_by_service,
            discover=bool(show.get("managed") or (sources.managed(show) and (policy or force_refresh))),
            quality_ttl=policy.ttl if policy else timedelta(days=AVAILABILITY_QUALITY_TTL_DAYS),
            now=plan_now,
        )
        update = dict(
            probed_rows=probed["services"],
            kept_rows=plan.kept_rows,
            current_tags=current_tags,
            service_signatures=service_signatures,
            full_probe_signature=full_probe_signature,
            probe_started=probe_started,
            checked=coord.now().isoformat(),
            membership_started=snapshot_started,
            legacy_probe_signature=legacy_probe_signature,
        )
        if policy:
            return update, not any(availability.probe_failed(row) for row in probed["services"])
        hit = await asyncio.to_thread(_merge_availability_cache, coord, tvdb_str, **update)
        raw_merged_started = hit.get("service_probe_started")
        merged_started_map = raw_merged_started if isinstance(raw_merged_started, Mapping) else {}
        transient_errors = {
            availability.offer_key(row): str(row.get("error") or "Check failed")
            for row in probed["services"]
            if isinstance(row, Mapping)
            and row.get("status") == "error"
            and row.get("service")
            and probe_started >= int(merged_started_map.get(str(row.get("service") or "")) or 0)
        }
        if transient_errors:
            hit = {
                **hit,
                "services": [
                    {**dict(row), "error": transient_errors[availability.offer_key(row)]}
                    if isinstance(row, Mapping)
                    and row.get("status") == "found"
                    and availability.offer_key(row) in transient_errors
                    else row
                    for row in (hit.get("services") or ())
                ],
            }
    elif plan.removed_tags:
        is_cache_hit = True
        existing_checked = str(cached_entry.get("checked") or "") if cached_entry is not None else ""
        hit = await asyncio.to_thread(
            _merge_availability_cache,
            coord,
            tvdb_str,
            probed_rows=(),
            kept_rows=plan.kept_rows,
            current_tags=current_tags,
            service_signatures=service_signatures,
            full_probe_signature=full_probe_signature,
            probe_started=0,
            checked=existing_checked or plan_now.isoformat(),
            membership_started=snapshot_started,
            legacy_probe_signature=legacy_probe_signature,
        )
    else:
        is_cache_hit = True
        await asyncio.to_thread(_record_availability_membership, coord, tvdb_str, snapshot_started, current_tags)
        hit = dict(cached_entry) if cached_entry is not None else {"checked": plan_now.isoformat()}
        hit["services"] = [row for group in plan.kept_rows.values() for row in group]

    if preview_priority is not None:
        view_show = (
            {**dict(show), "service_priority": preview_priority}
            if preview_priority
            else {k: v for k, v in show.items() if k != "service_priority"}
        )
    else:
        view_show = show

    view = await _run_ui_sync(
        _run_in_context,
        lambda: availability.recompute_availability_view(
            hit.get("services") or [],
            ladder=ladder,
            show=view_show,
            config=config,
            generate_dv_fn=_generate_dv_for,
        ),
    )

    return {
        "tvdb_id": tvdb,
        "title": str(serie.get("title") or ""),
        "year": serie.get("year"),
        "checked": hit.get("checked") or plan_now.isoformat(),
        "cached": is_cache_hit,
        "configured_services": current_tags,
        **view,
    }


def _library_connected(library: str, settings: Mapping) -> bool:
    if library == "movies":
        return bool(settings.get("radarr_url") and settings.get("radarr_api_key"))
    return bool(settings.get("sonarr_url") and settings.get("sonarr_api_key")) or any(
        instance.get("url") and instance.get("api_key") for instance in settings.get("sonarrs") or ()
    )


def _tv_library(coord: JobCoordinator) -> tuple[list[dict], int]:
    snapshot = coord.settings_snapshot()
    targets = [sonarr.SonarrTarget.from_settings(snapshot.values)]
    targets.extend(sonarr.SonarrTarget.from_instance(item) for item in snapshot.sonarrs.values())
    entries = []
    failed = 0
    for target in targets:
        if not target.url or not target.api_key:
            continue
        try:
            entries.extend(series_entry(item) for item in coord.sonarr_client().series_list(target, max_age=0))
        except sonarr.SONARR_ERRORS:
            failed += 1
    return entries, failed


async def _library_services(
    coord: JobCoordinator, library: str, config: Mapping, shared: movies.ServiceInputs | None = None
) -> tuple[list[str], dict]:
    if library == "movies":
        if shared is None:
            return await _run_ui_sync(movies.configured_services, config, coord), {}
        return await _run_ui_sync(movies.configured_services, config, coord, shared=shared), {}
    context = shared.tv if shared is not None else await _tv_services(coord, config)
    services = availability.configured_services(**context, extra_services=context["used_services"])
    return [s["tag"] for s in services], context


_LIBRARY_SERVICES_IMPL = _library_services


async def _run_recheck(coord: JobCoordinator, library: str, policy: recheck.Policy, run: recheck.Run):
    with sonarr_sync.on_coordinator(coord):
        snapshot_started = time.time_ns()
        config = await asyncio.to_thread(read_config)
        available, context = await _library_services(coord, library, config)
        selected = [tag for tag in available if not policy.services or tag in policy.services]
        if not selected:
            run.error = "No selected services are available."
            return
        if set(policy.services) - set(available):
            run.error = "Some selected services are unavailable."
        if library == "movies":
            url, key = movies.connected_radarr(coord)
            entries = await asyncio.to_thread(radarr.radarr_movies, url, key)

            state = await asyncio.to_thread(movies.read_state, coord, strict=True)
            preferences = movies.movie_entries(config)

            async def movie_probe(movie):
                tmdb = movie["tmdbId"]
                return await _run_ui_sync(
                    movies.recheck_movie,
                    movie,
                    coord,
                    available,
                    policy,
                    coord.now().timestamp(),
                    config=config,
                    entry=preferences.get(tmdb, {}),
                    own=state.get(str(tmdb), {}),
                )

            save = functools.partial(movies.save_search_reports, coord, snapshot_at=run.started_at)
            await run.check(policy.titles(library, entries), "tmdbId", movie_probe, save)
        else:
            entries, failed = await asyncio.to_thread(_tv_library, coord)
            if failed:
                run.error = "Could not read one or more Sonarr libraries."
            targets = policy.titles(library, entries)
            tvdb_keys = [str(int(item["tvdbId"])) for item in targets if item.get("tvdbId") is not None]
            cache = await asyncio.to_thread(_read_availability_entries, coord, tvdb_keys, strict=True)

            async def series_probe(serie):
                show = config["series"].get(serie["tvdbId"]) or {}
                return await _refresh_series(coord, serie, show, context, snapshot_started, cache=cache, policy=policy)

            save = functools.partial(_merge_availability_batch, coord)
            await run.check(targets, "tvdbId", series_probe, save)


async def _start_recheck(coord, library, settings, mode=None):
    policy = recheck.Policy.read(library, settings)
    return await coord.rechecks[library].start(policy, functools.partial(_run_recheck, coord, library), mode=mode)


async def _discover_due(coord: JobCoordinator, serie: dict, show: dict):
    """Retry missing identities once per due series. Known listings are checked per episode by sync."""
    with sonarr_sync.on_coordinator(coord):
        config = await asyncio.to_thread(_read_config_readonly)
        context = await _tv_services(coord, config)
        entry = await asyncio.to_thread(_read_availability_entry, coord, str(serie["tvdbId"]))
        known = {
            row["service"]
            for row in (entry or {}).get("services", ())
            if row.get("match") == "confident"
            and row.get("status") in ("found", "empty")
            and not availability.probe_failed(row)
        }
        tags = [
            s["tag"]
            for s in availability.configured_services(**context)
            if s["tag"] not in known and s["tag"] not in (show.get("excluded_services") or ())
        ]
        if tags:
            await _refresh_series(
                coord, serie, show, context, time.time_ns(), requested_services=tags, force_refresh=True
            )


async def _refresh_managed(coord: JobCoordinator):
    """Refresh managed series independently of optional whole-library checks."""
    with sonarr_sync.on_coordinator(coord):
        config = await asyncio.to_thread(_read_config_readonly)
        managed = {int(k): v for k, v in config["series"].items() if sources.managed(v)}
        if not managed or not _library_connected("tv", await asyncio.to_thread(coord.settings)):
            return
        entries, _ = await asyncio.to_thread(_tv_library, coord)
        context = await _tv_services(coord, config)
        for serie in recheck.Policy().titles("tv", entries):
            tvdb = serie["tvdbId"]
            if tvdb not in managed:
                continue
            result = await _refresh_series(
                coord, serie, managed[tvdb], context, time.time_ns(), policy=recheck.Policy(days=1)
            )
            if result:
                update, _ = result
                await asyncio.to_thread(_merge_availability_cache, coord, str(tvdb), **update)


async def _watch_managed_refresh(coord: JobCoordinator):
    delay = 60  # Let the initial library read finish unless a management request wakes us.
    while True:
        with suppress(TimeoutError):
            async with asyncio.timeout(delay):
                await coord.managed_refresh.wait()
        coord.managed_refresh.clear()  # A save during this scan requests one more pass.
        try:
            await _refresh_managed(coord)
        except Exception as exc:
            print(f"Could not refresh managed series: {type(exc).__name__}", flush=True)
        delay = 3600


async def watch_rechecks(coord: JobCoordinator):
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_watch_managed_refresh(coord))
        while True:
            for library in recheck.LIBRARIES:
                try:
                    settings = await asyncio.to_thread(coord.settings)
                    if _library_connected(library, settings):
                        await _start_recheck(coord, library, settings)
                except Exception as exc:
                    print(f"Could not schedule {library} rechecks: {type(exc).__name__}", flush=True)
            await asyncio.sleep(60)


async def recheck_status(request):
    coord = _coordinator(request)
    settings = await asyncio.to_thread(coord.settings)
    with sonarr_sync.on_coordinator(coord):
        config = await asyncio.to_thread(_read_config_readonly) if request.query.get("services") == "1" else None
        shared = None
        if config is not None and _library_services is _LIBRARY_SERVICES_IMPL:
            # TV and movies share discovery, but only TV treats recent runs as login evidence.
            with suppress(EngineError, web.HTTPBadGateway, OSError):
                shared = await _service_context(coord, config, request)

        async def library_status(library, runner):
            state = await runner.status()
            state["connected"] = _library_connected(library, settings)
            if config is not None:
                try:
                    if shared is None:
                        state["services"], _ = await _library_services(coord, library, config)
                    else:
                        state["services"], _ = await _library_services(coord, library, config, shared)
                except (EngineError, web.HTTPBadGateway, OSError):
                    state["services"] = []
            return library, state

        result = await asyncio.gather(*(library_status(name, runner) for name, runner in coord.rechecks.items()))
    return web.json_response(dict(result))


async def start_recheck(request):
    coord = _coordinator(request)
    body = await json_object(request)
    library, mode = body.get("library"), body.get("mode")
    if set(body) != {"library", "mode"} or library not in recheck.LIBRARIES or mode not in recheck.MODES:
        raise web.HTTPBadRequest(text="Choose a library and a full or partial recheck")
    settings = await asyncio.to_thread(coord.settings)
    if not _library_connected(library, settings):
        raise web.HTTPConflict(text="Set up the library in Settings › Connections first")
    try:
        started = await _start_recheck(coord, library, settings, mode)
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    if not started:
        raise web.HTTPConflict(text="A recheck is already running for this library")
    return web.json_response(await coord.rechecks[library].status(), status=202)


_TRACKS_MAX_SEASONS = 50


async def series_tracks(request):
    """Probe representative episode tracks per requested season for manual track selection."""
    coord = _coordinator(request)
    tvdb = _parse_positive_int_id(request.match_info["tvdb"], "series ID")
    body = await json_object(request)

    raw_seasons = body.get("seasons")
    if not isinstance(raw_seasons, list) or not raw_seasons or not all(type(s) is int and s >= 0 for s in raw_seasons):
        raise web.HTTPBadRequest(text="seasons must be a non-empty list of non-negative integers")
    requested_seasons = list(dict.fromkeys(raw_seasons))
    if len(requested_seasons) > _TRACKS_MAX_SEASONS:
        raise web.HTTPBadRequest(text=f"Request at most {_TRACKS_MAX_SEASONS} seasons at once")

    raw_service = body.get("service")
    if raw_service is not None and not isinstance(raw_service, str):
        raise web.HTTPBadRequest(text="Expected a service name")
    target_service = raw_service.strip() if isinstance(raw_service, str) else ""
    if target_service and not sources.SERVICE_TAG_RE.fullmatch(target_service):
        raise web.HTTPBadRequest(text="Expected a service name")

    sonarr_name = body.get("sonarr", "")
    if sonarr_name is None:
        sonarr_name = ""
    if not isinstance(sonarr_name, str):
        raise web.HTTPBadRequest(text="Choose a Sonarr instance by name")
    inst = sonarr_named(sonarr_name, coordinator=coord)

    raw_episode_ids = body.get("episodeIds")
    episode_ids_by_season: dict[int, int | list[int]] = {}
    if raw_episode_ids is not None:
        if not isinstance(raw_episode_ids, dict):
            raise web.HTTPBadRequest(text='"episodeIds" must map season numbers to positive episode ids')
        for k, v in raw_episode_ids.items():
            if not (isinstance(k, str) and k.isascii() and k.isdigit() and len(k) < 10):
                raise web.HTTPBadRequest(text='"episodeIds" must map season numbers to positive episode ids')
            if type(v) is int and v > 0:
                episode_ids_by_season[int(k)] = v
            elif isinstance(v, list) and v and all(type(item) is int and item > 0 for item in v):
                episode_ids_by_season[int(k)] = list(dict.fromkeys(v))
            else:
                raise web.HTTPBadRequest(text='"episodeIds" must map season numbers to positive episode ids')

    with sonarr_sync.on_coordinator(coord):
        config = await asyncio.to_thread(read_config)
    if tvdb not in (config.get("series") or {}):
        raise web.HTTPNotFound(text=f"Series {tvdb} is not managed by DownStream")
    if inst:
        config = sonarr_sync.instance_config(inst, config)
    show = await asyncio.to_thread(sonarr_sync.selection_for_series, config["series"][tvdb], tvdb, coord)

    configured_tags = tracks.configured_service_tags(show, config)
    if target_service and target_service not in configured_tags:
        raise web.HTTPBadRequest(text=f"Service {target_service} is not configured for this series")

    service_names: dict[str, str] = {}
    try:
        for entry in await _async_all_services(request):
            if isinstance(entry, Mapping) and entry.get("tag"):
                tag = str(entry["tag"]).strip()
                service_names[tag] = sonarr_sync.service_name(dict(entry))
    except EngineError:
        pass
    services_list = [{"tag": tag, "name": service_names.get(tag, tag)} for tag in configured_tags]

    ordered = sources.ordered_sources(show, config)
    unique_tags = sources.unique_service_tags(ordered)

    def _work() -> dict:
        client = sonarr_sync._sonarr_client(coord)
        target = sonarr_sync.sonarr_target(inst, coordinator=coord)
        serie = client.series_by_tvdb(target, {tvdb}).get(tvdb)
        if serie is None:
            raise web.HTTPNotFound(text=f"Series {tvdb} not found in Sonarr")
        eps_list = client.episodes(target, series_id=serie["id"])

        raw_hit = _read_service_list_entry(tvdb, coord) if not inst else None
        cached_hit = raw_hit if same_listing(raw_hit, show, config=config) else None
        cached_available = {str(k): v for k, v in (cached_hit.get("available") or {}).items()} if cached_hit else {}
        cached_sources = (
            cached_hit.get("sources") if cached_hit and isinstance(cached_hit.get("sources"), Mapping) else {}
        )
        cached_qualities = (
            cached_hit.get("qualities") if cached_hit and isinstance(cached_hit.get("qualities"), Mapping) else {}
        )

        now = datetime.now(timezone.utc)
        seasons_out: dict[str, dict] = {}
        for season in requested_seasons:
            page, owner_src = tracks.resolve_season_page(
                show, ordered, season, target_service, cached_qualities, configured_tags
            )
            if page is None:
                seasons_out[str(season)] = {
                    "season": season,
                    "service": target_service,
                    **tracks.empty_tracks_payload(),
                    "error": (
                        f"Season {season} is not configured on {target_service}"
                        if target_service
                        else "No streaming service configured for this series"
                    ),
                }
                continue

            svc_tag = str(page.get("service") or "").strip()
            svc_available: dict[str, object] = {}
            if cached_sources:
                lookup_title = owner_src.get("title") if owner_src is not None else page.get("title")
                src_found = sources.lookup_source_entry(
                    cached_sources,
                    svc_tag,
                    lookup_title,
                    unique_services=unique_tags,
                    catalog=sources.listing_key(owner_src or page)[1],
                )
                if src_found is None and owner_src is not None and owner_src.get("service") != svc_tag:
                    src_found = sources.lookup_source_entry(
                        cached_sources,
                        str(owner_src.get("service") or ""),
                        owner_src.get("title"),
                        unique_services=unique_tags,
                        catalog=sources.listing_key(owner_src)[1],
                    )
                if isinstance(src_found, Mapping):
                    svc_available = {str(k): v for k, v in (src_found.get("available") or {}).items()}
            elif cached_hit is not None and (cached_hit.get("service") == svc_tag or page.get("page_of") == season):
                svc_available = cached_available

            season_eps = [e for e in eps_list if e.get("seasonNumber") == season]
            ep = tracks.pick_representative_episode(season_eps, episode_ids_by_season.get(season), svc_available, now)
            if ep is None:
                err_msg = (
                    f"Requested episode IDs were not found in season {season}"
                    if episode_ids_by_season.get(season) is not None
                    else f"No episodes found in Sonarr for season {season}"
                )
                seasons_out[str(season)] = {
                    "season": season,
                    "service": svc_tag,
                    **tracks.empty_tracks_payload(),
                    "error": err_msg,
                }
                continue

            sonarr_season = int(ep["seasonNumber"])
            sonarr_number = int(ep["episodeNumber"])
            sonarr_code = f"S{sonarr_season:02d}E{sonarr_number:02d}"
            ep_runtime = int(ep.get("runtime") or 0) or int(serie.get("runtime") or 0) or None
            base_meta: dict[str, object] = {
                "season": season,
                "service": svc_tag,
                "episodeId": ep.get("id"),
                "episode": sonarr_code,
                "episodeTitle": str(ep.get("title") or ""),
                "runtime": ep_runtime,
            }

            ep_with_series = {**ep, "series": serie}
            if page.get("programmes"):
                try:
                    prog_match = sonarr_sync.programme_for(
                        page, ep_with_series, config, manual=True, **({"inst": inst} if inst is not None else {})
                    )
                except (
                    sonarr_sync.Unmatched,
                    EngineError,
                    ValueError,
                    sonarr_sync.JobFailed,
                    KeyError,
                    requests.RequestException,
                ) as err:
                    seasons_out[str(season)] = {
                        **base_meta,
                        "serviceEpisode": "",
                        **tracks.empty_tracks_payload(),
                        "error": no_credentials(err),
                    }
                    continue
                page = {**page, "title": prog_match["title"]}
                service_ep_code: str | None = str(prog_match.get("code") or sonarr_code)
            else:
                if not page.get("title"):
                    seasons_out[str(season)] = {
                        **base_meta,
                        "serviceEpisode": "",
                        **tracks.empty_tracks_payload(),
                        "error": f"No title configured for {svc_tag}",
                    }
                    continue
                avail_entry = svc_available.get(str(ep["id"]))
                if isinstance(avail_entry, Mapping) and avail_entry.get("service"):
                    service_ep_code = str(avail_entry["service"])
                else:
                    service_ep_code = sonarr_sync.service_episode(page, sonarr_season, sonarr_number)
            if not service_ep_code:
                seasons_out[str(season)] = {
                    **base_meta,
                    "serviceEpisode": "",
                    **tracks.empty_tracks_payload(),
                    "error": f"Episode {sonarr_code} maps outside {svc_tag}'s range",
                }
                continue
            base_meta["serviceEpisode"] = service_ep_code

            try:
                worker_name, worker_engine = sonarr_sync.resolve_worker(svc_tag, config)
                dl_kwargs = {"engine": worker_engine} if worker_name else {}
                req = sonarr_sync.download_request(
                    page,
                    config,
                    service_ep_code,
                    sonarr_sync.episode_folder(ep_with_series, **({"inst": inst} if inst is not None else {})),
                    **dl_kwargs,
                )
                if req.get("remote"):
                    seasons_out[str(season)] = {
                        **base_meta,
                        **tracks.empty_tracks_payload(),
                        "error": f"Track listing is not supported for remote service {svc_tag}",
                    }
                    continue
                parts = sonarr_sync.list_tracks(page, config, req, EVERY_TRACK, **dl_kwargs)
            except (
                EngineError,
                ValueError,
                KeyError,
                sonarr_sync.Unmatched,
                sonarr_sync.JobFailed,
                requests.RequestException,
            ) as err:
                seasons_out[str(season)] = {
                    **base_meta,
                    **tracks.empty_tracks_payload(),
                    "error": no_credentials(err),
                }
                continue

            if not parts:
                seasons_out[str(season)] = {
                    **base_meta,
                    **tracks.empty_tracks_payload(),
                    "error": f"No tracks found for {service_ep_code} on {svc_tag}",
                }
                continue

            shared = sonarr_sync.series_ladder_of(show, config, season)
            page = sonarr_sync.profile_page(page, shared, config)
            normalized = tracks.build_season_tracks(
                parts,
                runtime_minutes=ep_runtime,
                show=page,
                config=config,
                request=req,
            )
            seasons_out[str(season)] = {
                **base_meta,
                **normalized,
            }

        return {"services": services_list, "seasons": seasons_out}

    def _run_scoped() -> dict:
        with sonarr_sync.on_coordinator(coord):
            return _work()

    try:
        return web.json_response(await _run_ui_sync(_run_scoped))
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e, inst["name"] if inst else "")) from None


# Sonarr's qualifier a service's own title may not carry: "WAR (2026)", "Paramedics (AU)".
TITLE_QUALIFIER = re.compile(r"\s*\((?:\d{4}|[A-Z]{2})\)\s*$")


def title_key(title: str) -> str:
    """A title compared without its year, case, accents or punctuation: "WAR (2026)" and "War" match."""
    title = re.sub(r"\s*\(\d{4}\)\s*$", "", unicodedata.normalize("NFKD", title or ""))
    return re.sub(r"[^a-z0-9]+", "", title.casefold().replace("&", "and"))  # Kath & Kim, Kath and Kim


def searched_in_place(links: list[dict], tmdb_id: int) -> list[dict]:
    """A service TMDB links only by an episode (HBO Max's /video/watch/<id>) is searched with
    Sonarr's title; the one result with that title takes the episode link's place. No match, several, or a service
    that can't be searched: the episode link stays.
    A brand listed only as an Amazon/Apple Channel is searched the same way on the brand's own service; what is found
    is added as a home link."""
    linked = series_linked(links)
    alone = {l["service"] for l in links if l.get("episode")} - linked
    channels = {
        l["brand_service"]: l for l in links if l.get("brand_service") and l["brand_service"] not in linked | alone
    }
    if not alone and not channels:
        return links
    try:
        series = next((s for s in sonarr_series() if s.get("tmdbId") == tmdb_id), None)
    except sonarr.SONARR_ERRORS:
        return links
    if not series:
        return links
    out = list(links)
    for service in sorted(alone):
        if url := search_series_url(service, series["title"]):
            episodes = [l for l in out if l["service"] == service and l.get("episode")]
            episode = {
                **episodes[0],
                "country": ", ".join(
                    dict.fromkeys(country for link in episodes for country in link["country"].split(", "))
                ),
            }
            out = [l for l in out if not (l["service"] == service and l.get("episode"))]
            out.append(
                {
                    **{k: v for k, v in episode.items() if k not in ("episode", "edition", "needs_series_url")},
                    "url": url,
                    "found_by": "search",
                }
            )
    for service, channel in sorted(channels.items()):
        if url := search_series_url(service, series["title"]):
            countries = dict.fromkeys(
                c for l in links if l.get("brand_service") == service for c in l["country"].split(", ")
            )
            out.append(
                {
                    "service": service,
                    "url": url,
                    "country": ", ".join(countries),
                    "site": channel["brand_site"],
                    "kind": "native",
                    "found_by": "search",
                    "via": channel.get("provider"),
                }
            )
    return out


NAMING_AT_ONCE = 4  # a service's titles listed at once, so several fit the page's wait
NAMING_FAILED = object()
NAMING_RETRY = timedelta(hours=1)  # a suggestion whose titles couldn't be named is scraped again after this


def title_name(service: str, url: str) -> object:
    """A title's name on its service: its episodes' series, else the film's own (a special listed as a film);
    None when it lists neither, NAMING_FAILED when the service can't be asked."""
    try:  # the listing read inside: an answer without a list ("titles": null) is a failure too, asked again
        titles = list_titles({"service": service, "title": url})
        return next((str(t["series_title"]) for t in titles if t.get("series_title")), None) or next(
            (str(t["name"]) for t in titles if t.get("type") == "movie" and t.get("name")),
            None,
        )
    except (
        EngineError,
        requests.RequestException,
        KeyError,
        TypeError,
        AttributeError,
    ) as e:
        print(f"Naming {service}'s title {url}: {no_credentials(e)}", flush=True)
        return NAMING_FAILED


def named_titles(links: list[dict], tmdb_id: int) -> list[dict]:
    """A service linking several titles (Netflix: Kath & Kim, and its 20th Anniversary Specials): each named by the
    service. The one with Sonarr's title goes first; the others are marked other_title, never picked for the series
    by Suggest services. A service that can't be asked keeps its links as they are."""
    # as prefer_download_links shows them; a TMDB homepage is shown only for its network: not asked about
    shown = lambda l: (
        l.get("kind") not in ("channel", "purchase")
        and not l.get("edition")
        and not l.get("episode")
        and l.get("found_by") != "homepage"
    )
    urls: dict[str, set[str]] = {}
    for l in filter(shown, links):
        urls.setdefault(l["service"], set()).add(l["url"])
    several = {s for s, u in urls.items() if len(u) > 1}
    if not several:
        return links
    pairs = [(s, u) for s in sorted(several) for u in sorted(urls[s])]
    with ThreadPoolExecutor(max_workers=min(len(pairs), NAMING_AT_ONCE)) as pool:  # each listing may take a minute
        asked = list(pool.map(lambda p: (p, title_name(*p)), pairs))
    failed = {p[0] for p, name in asked if name is NAMING_FAILED}
    names = {p: name for p, name in asked if isinstance(name, str) and p[0] not in failed}
    series = None
    if names:
        try:
            series = next((s for s in sonarr_series() if s.get("tmdbId") == tmdb_id), None)
        except sonarr.SONARR_ERRORS:
            failed = several  # named, but not which is the series': asked again (naming_retry)
    # a service that couldn't be asked keeps its links, marked to be asked again within the hour, not in a week
    links = [{**l, "naming_retry": True} if shown(l) and l["service"] in failed else l for l in links]
    if not names:
        return links
    wanted = (
        {
            title_key(series["title"]),
            title_key(TITLE_QUALIFIER.sub("", series["title"])),
        }
        if series
        else set()
    )
    own = {s for (s, u), n in names.items() if title_key(n) in wanted}
    out = [
        {**l, "name": names[(l["service"], l["url"])]} if shown(l) and (l["service"], l["url"]) in names else l
        for l in links
    ]
    out = [
        {**l, "other_title": True}
        if l.get("name") and l["service"] in own and title_key(l["name"]) not in wanted
        else l
        for l in out
    ]
    # a service's links together, where its first one was: the series' own title first, its other titles after
    first = {}
    for i, l in enumerate(out):
        first.setdefault(l["service"], i)
    rank = lambda il: (first[il[1]["service"]], bool(il[1].get("other_title")), il[0])
    return [l for _, l in sorted(enumerate(out), key=rank)]


def search_series_url(service: str, title: str, limited_raises: bool = False) -> str | None:
    """The series' address on its service when its search has exactly one result of that title. serve's limit
    raised when asked (a background pass then stops, rather than keep a search that was never made)."""
    query = TITLE_QUALIFIER.sub("", title)
    try:
        params = sonarr_sync.sign_in_params({"service": service}, read_config())
        found = sonarr_sync.current_coordinator().engine.catalogue.search(service, query, options=params)
    except EngineError as e:
        if limited_raises and e.retry_after:
            raise
        print(f"Search {service} for {query!r}: {no_credentials(e)}", flush=True)
        return None
    # Sonarr's "(AU)" may be absent from the service's title; a result's own other tag ("(UK)") is not the same show
    wanted = {title_key(title), title_key(query)}
    same = [
        r
        for r in found.results
        if title_key(str(r.get("title") or "")) in wanted
        and (r.get("url") or r.get("id"))
        and not accessible_edition(str(r.get("url") or r.get("id")))
    ]
    return str(same[0].get("url") or same[0].get("id")) if len(same) == 1 else None


def installed_links(links: list[dict]) -> list[dict]:
    """Suggestions under the code of the service installed now for their site (one kept under MAX shows as HMAX
    where the service is HMAX), none for a site no service takes any more. Downloader out of reach: as kept."""
    try:
        domains = service_domains()
    except EngineError:
        return links
    out = []
    for link in links:
        site = link.get("site") or (urlparse(link["url"]).hostname if link["url"].startswith("http") else None)
        service = service_for(f"https://{site}/", domains) if site else link["service"]
        if service:
            brand = service_for(f"https://{link['brand_site']}/", domains) if link.get("brand_site") else None
            out.append(
                {
                    **link,
                    "service": service,
                    **({"brand_service": brand} if link.get("brand_site") else {}),
                }
            )
    return out


def next_sync(now: datetime) -> datetime:
    """The next automatic sync: on the hour, every sync_every_hours of the local day, the grid restarting at midnight."""
    every = int(sonarr_sync.SETTINGS["sync_every_hours"])
    local = now.astimezone(sonarr_sync.LOCAL)
    hour = min((local.hour // every + 1) * every, 24)  # an interval that does not divide 24 ends the day at midnight
    due = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=hour - local.hour)
    # compared as instants: two times in the same zone compare by wall clock, blind to which pass of a repeated hour
    utc = timezone.utc
    return (
        due if due.astimezone(utc) > now.astimezone(utc) else due.replace(fold=1)
    )  # already past once: its second time


async def run_automatic_syncs():
    """The automatic sync, on the web container's own clock: no crontab to keep in step."""
    while True:
        due = next_sync(datetime.now(timezone.utc))
        while (left := (due - datetime.now(timezone.utc)).total_seconds()) > 0:
            await asyncio.sleep(min(left, 60))  # a new interval in Settings takes effect within a minute
            if next_sync(datetime.now(timezone.utc)) < due:
                due = next_sync(datetime.now(timezone.utc))
        try:
            if sonarr_sync.SONARR and await asyncio.to_thread(read_auth):  # nothing to sync before the setup is done
                run_sync()
                gone = await asyncio.to_thread(sonarr_sync.clean_leftovers)
                if gone:
                    print(
                        f"Deleted from the downloads folder, waiting too long: {', '.join(gone)}",
                        flush=True,
                    )
        except Exception as e:  # one bad round must not end the automatic syncs
            print(f"Automatic sync: {type(e).__name__}: {e}", flush=True)
        try:  # Radarr's movies on their own: a Sonarr down never holds them up, nor they it
            if sonarr_sync.SETTINGS.get("radarr_url") and await asyncio.to_thread(read_auth):
                await asyncio.to_thread(movies.sync_movies)
        except Exception as e:
            print(f"Automatic movie sync: {type(e).__name__}: {no_credentials(e)}", flush=True)
        await asyncio.sleep(1)


def first_try(show: dict, ep: dict, aired: datetime | None, now: datetime) -> str | None:
    slot = sonarr_sync.release_slot(show, ep)
    if slot:
        return slot.isoformat() if slot > now else None
    return next_sync(aired).isoformat() if aired and aired > now else None


burst_runs: dict[tuple[str, int], threading.Thread] = {}  # (Sonarr name, "" the main one; episode id): its try
burst_runs_lock = threading.Lock()


def prune_burst_runs() -> None:
    """Drop finished burst-sync thread references so burst_runs stays bounded."""
    with burst_runs_lock:
        for key in [k for k, thread in burst_runs.items() if not thread.is_alive()]:
            burst_runs.pop(key, None)


# The release check runs every 30 s and must catch a burst a minute long: it gives up on a busy Sonarr sooner.
RELEASE_CHECK_TIMEOUT = 30


def calendar_episodes(
    config: dict,
    start: datetime,
    end: datetime,
    timeout: float = sonarr_sync.SONARR_READ_TIMEOUT,
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """Sonarr's calendar from start to end, its series' own broadcast schedules put in; reaching as many days
    further as a series publishes before airing."""
    ahead = max([-sonarr_sync.release_day(s) for s in config["series"].values()] + [0])  # a release days before airing
    end = end + timedelta(days=ahead)
    coord = sonarr_sync.current_coordinator(coordinator)
    target = sonarr_sync.sonarr_target(inst, coordinator=coord)
    cal = sonarr_sync._sonarr_client(coord).calendar(
        target,
        start=start,
        end=end,
        include_subresources="series",
        timeout=timeout,
    )
    inst_kw = {"inst": inst} if inst is not None else {}
    coord_kw = {"coordinator": coordinator} if coordinator is not None else {}
    plans = sonarr_sync.broadcast_plans(config, **inst_kw, **coord_kw)
    dated = sonarr_sync.broadcast_dated(plans)  # dated by its own schedule: Sonarr's date set aside
    return [ep for ep in cal if ep["id"] not in dated] + sonarr_sync.broadcast_episodes(config, start, end, plans)


def due_releases(now: datetime, inst: dict | None = None) -> list[int]:
    """Episodes whose release time has just come and which Sonarr still lacks; in another Sonarr (inst), those of the
    series it has, with its ids: its copy comes at the release time too, not at the next sync (#10, by mj23au)."""
    if sonarr_sync.unset_ladder(inst):
        return []  # no ladder chosen for it: nothing downloads for it
    return due_in(now, inst)


def due_in(now: datetime, inst: dict | None) -> list[int]:
    config = read_config()
    timed = [s for s in config["series"].values() if sonarr_sync.release_time(s)]
    if not timed:
        return []  # no series has a release time: no need to ask Sonarr every 30 s

    def _stagger(show: dict, release: bool) -> int:
        bc = show.get("broadcast") or {}
        gap = int((show.get("release_gap") if release else 0) or bc.get("gap") or 0)
        if not gap:
            return 0
        per = (
            max(
                1,
                int(bc.get("per_evening") or 1),
                *(int(c) for c in (bc.get("evenings") or {}).values()),
            )
            if bc
            else 9
        )
        return gap * per

    back = timedelta(days=2, hours=2, minutes=max((_stagger(s, True) for s in timed), default=0))
    ahead = timedelta(
        days=1,
        hours=2,
        minutes=max((_stagger(s, False) for s in timed if s.get("broadcast")), default=0),
    )
    due = []
    cal_kw = {"inst": inst} if inst is not None else {}
    for ep in calendar_episodes(config, now - back, now + ahead, RELEASE_CHECK_TIMEOUT, **cal_kw):
        show = config["series"].get(ep["series"]["tvdbId"])
        if show and inst and sonarr_sync.off_in(inst, show):
            continue  # that library switched off for the series
        slot = (
            sources.managed(show) and sonarr_sync.release_time(show) and sonarr_sync.release_slot(show, ep, **cal_kw)
        )  # no time: no burst
        burst_for = timedelta(minutes=float(sonarr_sync.SETTINGS["burst_minutes"]))
        if (
            slot
            and slot <= now < slot.astimezone(timezone.utc) + burst_for  # in UTC: a repeated local hour cuts no burst
            and not ep["hasFile"]
            and not sonarr_sync.episode_folder(ep, **cal_kw).exists()
        ):
            due.append(ep["id"])
    return due


def burst_failed(episode_id: int, instance: str = "") -> bool:
    """A try of this release burst failed for good (refused, an error: not "not out yet"). The burst is there to
    catch the episode the minute it is out; trying again every 30 s would only fail the same way. The sync
    tries it again later."""
    since = (datetime.now(timezone.utc) - timedelta(minutes=float(sonarr_sync.SETTINGS["burst_minutes"]))).isoformat()
    if cards_on_disk is _CARDS_ON_DISK_IMPL:
        card = sonarr_sync.latest_run_for_episode(episode_id, instance)
    else:
        card = next(
            (c for c in cards_on_disk() if c.get("episodeId") == episode_id and c.get("instance", "") == instance),
            None,
        )  # its latest try
    return bool(
        card and card.get("kind") == "burst" and card.get("outcome") == "failed" and (card.get("ended") or "") >= since
    )


PRECHECK_AHEAD = timedelta(hours=3)
PRECHECKED_FILE = sonarr_sync.DATA / "prechecked.json"  # episode id -> when it was checked ahead of its release


def precheck(now: datetime) -> list[str]:
    """A few hours before an episode's first try (its release time, else the sync after it airs), its series is
    listed on its service, nothing downloaded: a login refused, no CDM, a series the service no longer lists
    are told then, while there is time to fix them, once per episode. The titles of what was told."""
    config = read_config()
    if not (config["notifications"].get("events") or {}).get("precheck", True):
        return []
    series = config["series"]
    if not any(sources.managed(s) for s in series.values()):
        return []
    done = {
        k: v for k, v in read_json(PRECHECKED_FILE, {}).items() if now - datetime.fromisoformat(v) < timedelta(days=14)
    }
    coming: dict[
        tuple[int, int], list[dict]
    ] = {}  # per series and season: a season on a page of its own is checked there
    for ep in calendar_episodes(config, now - timedelta(days=1), now + PRECHECK_AHEAD):
        show = series.get(ep["series"]["tvdbId"])
        if (
            not sources.managed(show)
            or not show.get("service")
            or not show.get("title")
            or ep.get("hasFile")
            or str(ep["id"]) in done
        ):
            continue
        at = first_try(
            show,
            ep,
            sonarr_sync.parse_time(ep["airDateUtc"]) if ep.get("airDateUtc") else None,
            now,
        )
        if at and datetime.fromisoformat(at) <= now + PRECHECK_AHEAD:
            coming.setdefault((ep["series"]["tvdbId"], ep["seasonNumber"]), []).append(ep | {"first_try": at})
    told = []
    try:
        for (tvdb, season), eps in coming.items():
            show = sonarr_sync.season_page(series[tvdb], season)
            problem = (
                "" if sonarr_sync.stacked(show, config)[0].get("--cdm") else sonarr_sync.no_cdm(show["service"])
            )  # its own device
            if not problem:
                try:
                    premiere = any(e["episodeNumber"] == 1 for e in eps)  # nothing out yet: an empty list is normal
                    if not any(t.get("type") == "episode" for t in list_titles(show)) and not premiere:
                        problem = f"{show['service']} lists no episodes for this series: is its URL still right?"
                except EngineError as e:
                    problem = str(e)
            for ep in eps:
                done[str(ep["id"])] = now.isoformat()
            if problem:
                ep = min(eps, key=lambda e: e["first_try"])
                label = f"{ep['series']['title']} S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}"
                when = datetime.fromisoformat(ep["first_try"]).astimezone(sonarr_sync.LOCAL).strftime("%H:%M")
                title = f"Not ready for its release: {label}"
                sonarr_sync.notify(
                    config["notifications"],
                    "error",
                    title,
                    f"{problem[:1200]}\nIt is first tried at {when}: fix it before then.",
                )
                told.append(title)
    finally:  # kept even when one check failed: what was told is not told again
        write_atomic(PRECHECKED_FILE, json.dumps(done))
    return told


async def watch_prechecks():
    """Every 10 minutes, the series whose new episode comes out within 3 hours: see precheck."""
    while True:
        try:
            if await asyncio.to_thread(read_auth) and sonarr_sync.SONARR:
                await _run_ui_sync(precheck, datetime.now(timezone.utc))
        except Exception as e:  # Sonarr down for a moment: next round
            print(f"Check before release: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(600)


UPGRADE_EVERY = timedelta(hours=20)  # about once a day, whatever the hour the loop started


def check_upgrades(now: datetime) -> list[str]:
    """Each episode waiting for its preferred audio, once a day: listed on its service, nothing downloaded. There now,
    it is got again in place of Sonarr's file; past upgrade_days, the file it has stays, told once. The ones got again."""
    config = read_config()
    days = timedelta(days=float(sonarr_sync.SETTINGS.get("upgrade_days") or 30))
    started, dropped, checked = [], [], []
    authentication_observations: list[tuple[str, str, str, str]] = []
    try:
        for key, w in read_json(sonarr_sync.UPGRADES_FILE, {}).items():
            if w.get("asked"):
                continue  # waiting for the person: add the audio to a file from another source, or not (see add_track)
            show = config["series"].get(int(w["tvdb"])) or {}
            season = w.get("season")
            if type(season) is not int:
                match = re.search(r"\bS(\d+)E\d+\b", str(w.get("label") or ""))
                season = int(match.group(1)) if match else 0
            if season:
                show = sonarr_sync.season_page(show, season)
            if show.get("service") != w["service"] or not show.get("title"):
                dropped.append(key)  # another service, or none now: what was waited for there means nothing
                continue
            if now - datetime.fromisoformat(w["since"]) > days:
                dropped.append(key)
                sonarr_sync.notify(
                    config["notifications"],
                    "warning",
                    f"Kept without {w['want']} audio: {w['label']}",
                    f"Still no {w['want']} audio on {w['service']} after {days.days} days: the episode keeps the audio it has.",
                )
                continue
            if w.get("checked") and now - datetime.fromisoformat(w["checked"]) < UPGRADE_EVERY:
                continue
            checked.append(key)
            try:
                request = sonarr_sync.download_request(
                    show,
                    config,
                    w["serviceEpisode"],
                    sonarr_sync.DOWNLOADS / f"upgrade-{key}",
                )
            except ValueError:  # no CDM for it now: tried again tomorrow
                continue
            try:
                tracks = sonarr_sync.tracks_on_service(show, config, request)
            except EngineError as error:
                if error.code is not APIErrorCode.AUTH_FAILED:
                    raise
                authentication_observations.append(
                    (
                        show["service"],
                        "",
                        "needs_user_action",
                        datetime.now(timezone.utc).isoformat(),
                    )
                )
                continue
            if tracks is not None:
                authentication_observations.append(
                    (
                        show["service"],
                        "",
                        "validated",
                        datetime.now(timezone.utc).isoformat(),
                    )
                )
            if tracks and sonarr_sync.speaks(tracks["audio"], [w["want"]]):
                # its audio only, added to the file, when chosen and possible; else the whole episode again
                if sonarr_sync.SETTINGS.get("upgrade_mode") == "add_track":
                    threading.Thread(target=add_or_download, args=(int(key), w["want"]), daemon=True).start()
                else:
                    if isinstance(run_sync([int(key)], replace=True, kind="upgrade"), jobs.Refused):
                        continue
                started.append(w["label"])
    finally:
        try:
            sonarr_sync.record_authentication_observations(authentication_observations)
        except OSError as error:
            print(
                f"Could not persist authentication observations: {no_credentials(error)}",
                flush=True,
            )
        # kept even when one check failed: what was told is not told again, and the ones before it are not asked again
        with sonarr_sync.upgrades_lock:  # read again: a download may have added or taken one meanwhile
            watched = read_json(sonarr_sync.UPGRADES_FILE, {})
            for key in dropped:
                watched.pop(key, None)
            for key in checked:
                if key in watched:
                    watched[key]["checked"] = now.isoformat()
            write_atomic(sonarr_sync.UPGRADES_FILE, json.dumps(watched))
    return started


def normalize_audio_outcome(
    outcome: sonarr_sync.AudioAddOutcome | bool, episode_id: int
) -> sonarr_sync.AudioAddOutcome:
    if outcome is False:
        return "fallback"
    if outcome is True:
        watched = read_json(sonarr_sync.UPGRADES_FILE, {})
        return "asked" if audio_confirmation_pending(watched, episode_id) else "added"
    return outcome


def try_add_audio(episode_id: int, want: str, anyway: bool = False) -> sonarr_sync.AudioAddOutcome:
    try:
        if sonarr_sync.add_track is not sonarr_sync._durable_add_track:
            return normalize_audio_outcome(sonarr_sync.add_track(episode_id, want, anyway), episode_id)
        return sonarr_sync.add_track_outcome(episode_id, want, anyway)
    except jobs.JobStoreError:
        raise
    except Exception as e:
        print(f"Add the audio: {type(e).__name__}: {e}", flush=True)
        return "fallback"


def add_or_download(
    episode_id: int,
    want: str,
    anyway: bool = False,
    *,
    coordinator: JobCoordinator | None = None,
) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    outcome = normalize_audio_outcome(try_add_audio(episode_id, want, anyway), episode_id)
    if outcome not in ("added", "asked"):
        with sonarr_sync.on_coordinator(active):
            run_sync([episode_id], replace=True, kind="upgrade", coordinator=active)


audio_passes: dict[str, AudioPass] = COORDINATOR.audio_passes


def audio_confirmation_pending(watched: dict, episode_id: int) -> bool:
    return bool((watched.get(str(episode_id)) or {}).get("asked"))


def waiting_audio_child(
    records: tuple[jobs.DownstreamJob, ...], episode_id: int
) -> tuple[jobs.DownstreamJob, jobs.JobChild] | None:
    item_id = jobs.episode_item(None, episode_id).id
    return next(
        (
            (job, child)
            for job in records
            if job.state in jobs.ACTIVE_JOB_STATES and job.request.effective_options.get("kind") == "audio_add"
            for child in job.children
            if child.request.id == item_id and child.state == "waiting"
        ),
        None,
    )


def durable_audio_question(owner: jobs.DownstreamJob, child: jobs.JobChild, watched: dict, episode_id: int) -> bool:
    options = owner.request.options_for_item(child.request.id)
    return (
        options.get("kind") == "audio_add"
        and options.get("anyway") is not True
        and (options.get("asked") is True or audio_confirmation_pending(watched, episode_id))
    )


def dismiss_audio_question(watched: dict, episode_id: int, *, coordinator: JobCoordinator | None = None) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    upgrades_path = active.upgrades_file()
    if watched.get(str(episode_id), {}).pop("asked", None) is not None:
        write_atomic(upgrades_path, json.dumps(watched))
    with sonarr_sync.on_coordinator(active):
        sonarr_sync.close_question(f"audio:{episode_id}")


def add_audio_soon(
    episode_ids: list[int],
    lang: str,
    *,
    batch: str,
    anyway: bool = False,
    coordinator: JobCoordinator | None = None,
) -> threading.Thread:
    active = sonarr_sync.current_coordinator(coordinator)
    with active.jobs_lock:
        return start_audio_pass(episode_ids, lang, batch=batch, anyway=anyway, coordinator=active)


def start_audio_pass(
    episode_ids: list[int],
    lang: str,
    *,
    batch: str,
    anyway: bool,
    reserved_slot: StartReservation | None = None,
    coordinator: JobCoordinator | None = None,
) -> threading.Thread | None:
    """Start or extend a batch's audio pass with jobs_lock held."""
    active = sonarr_sync.current_coordinator(coordinator)
    passes = active.audio_passes
    if existing := passes.get(batch):
        existing.pending.extend((episode_id, lang, anyway) for episode_id in episode_ids)
        return existing.thread

    store = active.job_store()

    def release(*, handoff: bool = False) -> StartReservation | None:
        return active.release_audio_pass(batch, audio, handoff=handoff)

    def wait_for_pending_episode(episode_id: int) -> bool:
        def pending() -> bool:
            return active.durable_work_pending(batch, episode_id, None)

        def paused() -> bool:
            return batch in active.paused_jobs or active.pause_all_active

        while True:
            with active.slots:
                active.slots.wait_for(lambda: not paused() or not pending())
            with active.jobs_lock:
                if not pending():
                    return False
                if not paused():
                    return True

    def work() -> None:
        failures: dict[int, str] = {}
        fallback_groups: dict[str, list[int]] = {}
        reserved_slot: StartReservation | None = None
        with sonarr_sync.on_coordinator(active):
            try:
                while True:
                    with active.jobs_lock:
                        if not audio.pending:
                            staged = store.stage_audio_fallback(batch, failures) if failures else []
                            fallback = {episode_id: failures[episode_id] for episode_id in staged}
                            fallback.update(audio.whole)
                            for episode_id, language in fallback.items():
                                fallback_groups.setdefault(language, []).append(episode_id)
                            reserved_slot = release(handoff=bool(fallback_groups))
                            break
                        episode_id, language, force_add = audio.pending.popleft()
                    if not wait_for_pending_episode(episode_id):
                        continue
                    sonarr_sync.current.audio_batch = batch
                    try:
                        outcome = try_add_audio(episode_id, language, force_add)
                    finally:
                        del sonarr_sync.current.audio_batch
                    pause_retained = False
                    with active.upgrades_lock, active.jobs_lock:
                        item_id = jobs.episode_item(None, episode_id).id
                        outcome = normalize_audio_outcome(outcome, episode_id)
                        record = store.get_job(batch)
                        item = (
                            next(
                                (child for child in record.children if child.request.id == item_id),
                                None,
                            )
                            if record
                            else None
                        )
                        if item and item.state in jobs.ACTIVE_CHILD_STATES and (item.attempt_job_id or item.submission):
                            audio.pending.appendleft((episode_id, language, force_add))
                            pause_retained = True
                        elif not force_add:
                            options = record.request.options_for_item(item_id) if record else {}
                            if (
                                options.get("asked") is True
                                or options.get("kind") != "audio_add"
                                or options.get("anyway") is True
                            ):
                                continue
                            if outcome == "asked":
                                store.stage_audio_question(batch, episode_id, language)
                                continue
                        if not pause_retained:
                            if outcome == "added":
                                if item and item.state in jobs.ACTIVE_CHILD_STATES:
                                    store.complete_child(batch, item_id)
                            elif outcome == "fallback":
                                failures[episode_id] = language
                    if pause_retained:
                        sonarr_sync.pause_job(batch, True)
            except jobs.JobStoreError as error:
                print(f"Could not update the audio job: {no_credentials(error)}", flush=True)
            finally:
                with active.jobs_lock:
                    if passes.get(batch) is audio:
                        release()
            with ExitStack() as fallback_stack:
                if reserved_slot is not None:
                    fallback_stack.enter_context(reserved_slot)
                previous = None
                for language, ids in fallback_groups.items():
                    previous = launch_audio_fallback(
                        batch, ids, audio=language, reserved=reserved_slot, after=previous, coordinator=active
                    )
                    reserved_slot = None

    audio = AudioPass(work)
    audio.pending.extend((episode_id, lang, anyway) for episode_id in episode_ids)
    if not active.register_audio_pass(batch, audio, reservation=reserved_slot):
        return None
    try:
        audio.thread.start()
    except Exception:
        if passes.get(batch) is audio:
            release()
        raise
    return audio.thread


def launch_audio_fallback(
    batch: str,
    episode_ids: list[int],
    *,
    audio: str,
    reserved: StartReservation | bool | None,
    after: threading.Thread | None = None,
    coordinator: JobCoordinator | None = None,
) -> threading.Thread | None:
    active = sonarr_sync.current_coordinator(coordinator)
    slot = reserved if isinstance(reserved, StartReservation) else None
    has_reserved = bool(reserved)
    worker = None
    with ExitStack() as stack:
        if slot is not None:
            stack.enter_context(slot)
        try:
            with sonarr_sync.on_coordinator(active):
                worker = run_sync(
                    episode_ids,
                    replace=True,
                    kind="upgrade",
                    audio=audio,
                    batch=batch,
                    reserved_start=batch if has_reserved else None,
                    reserved_slot=slot,
                    after=after,
                )
            if isinstance(worker, jobs.Refused):
                raise admission_refusal(worker)
            return worker
        finally:
            if reserved is True and not isinstance(worker, threading.Thread):
                active.release_reserved_start(batch)


async def confirm_audio(request):
    """The bell's answer for a file from another source: add the audio to it anyway, or download the whole episode."""
    coord = _coordinator(request)
    episode_id = int(request.match_info["episode_id"])
    choice = (await json_object(request)).get("choice")
    if choice not in ("add", "whole"):
        raise web.HTTPBadRequest(text="Choose to add the audio or to download the whole episode")

    def answer():
        store = coord.job_store()
        upgrades_path = coord.upgrades_file()
        passes = coord.audio_passes
        reserved_slot: StartReservation | None = None
        batch = None
        want = ""
        try:
            with sonarr_sync.on_coordinator(coord), ExitStack() as stack:
                with coord.upgrades_lock:
                    with coord.jobs_lock:
                        waiting = waiting_audio_child(store.load(), episode_id)
                        watched = read_json(upgrades_path, {})
                        if waiting is not None:
                            owner, child = waiting
                            if not durable_audio_question(owner, child, watched, episode_id):
                                sonarr_sync.close_question(f"audio:{episode_id}")
                                raise web.HTTPNotFound(text="That episode no longer waits for an answer")
                            options = owner.request.options_for_item(child.request.id)
                            want = options.get("audio") or owner.request.effective_options.get("audio")
                            if not isinstance(want, str) or not (want := want.strip()):
                                raise web.HTTPConflict(text="That episode no longer waits for an answer")
                            batch = owner.id
                            if batch not in coord.running_jobs:
                                reserved_slot = coord.reserve_start_handle(batch, _capacity_limit_for(coord))
                                if reserved_slot is None:
                                    raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
                                stack.enter_context(reserved_slot)
                            staged = (
                                store.stage_audio_fallback(batch, [episode_id])
                                if choice == "whole"
                                else store.stage_confirmed_audio(batch, episode_id, want)
                            )
                            if not staged:
                                raise web.HTTPConflict(text="That episode no longer waits for an answer")
                            dismiss_audio_question(watched, episode_id, coordinator=coord)
                            if choice == "add":
                                started = start_audio_pass(
                                    [episode_id],
                                    want,
                                    batch=batch,
                                    anyway=True,
                                    reserved_slot=reserved_slot,
                                    coordinator=coord,
                                )
                                if started is None:
                                    raise web.HTTPConflict(text="Could not start audio pass for this job")
                                reserved_slot = None
                                return
                            if audio := passes.get(batch):
                                audio.whole[episode_id] = want
                                return
                    if batch is None:
                        if not audio_confirmation_pending(watched, episode_id):
                            sonarr_sync.close_question(f"audio:{episode_id}")
                            raise web.HTTPNotFound(text="That episode no longer waits for an answer")
                        want = watched[str(episode_id)]["want"]
                        if choice == "whole":
                            result = run_sync([episode_id], replace=True, kind="upgrade", audio=want)
                            if isinstance(result, jobs.Refused):
                                raise admission_refusal(result)
                        dismiss_audio_question(watched, episode_id, coordinator=coord)
                if batch is not None:
                    launch_audio_fallback(batch, [episode_id], audio=want, reserved=reserved_slot, coordinator=coord)
                    reserved_slot = None
                elif choice == "add":

                    def _run_add(ep_id: int, lang: str, anyway: bool) -> None:
                        with sonarr_sync.on_coordinator(coord):
                            add_or_download(ep_id, lang, anyway, coordinator=coord)

                    threading.Thread(target=_run_add, args=(episode_id, want, True), daemon=True).start()
        except jobs.JobStoreError:
            raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None

    await _run_ui_sync(answer)
    return web.json_response({"ok": True})


async def watch_upgrades():
    """Every hour, the episodes waiting for their preferred audio: see check_upgrades."""
    while True:
        try:
            if (
                await asyncio.to_thread(read_auth)
                and sonarr_sync.SONARR
                and await asyncio.to_thread(sonarr_sync.UPGRADES_FILE.exists)
            ):
                await _run_ui_sync(check_upgrades, datetime.now(timezone.utc))
        except Exception as e:
            print(f"Language upgrades: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(3600)


async def watch_releases():
    """At a series' release time, try its new episode every 30 s for 10 min."""
    while True:
        try:
            prune_burst_runs()
            if not sonarr_sync.SONARR:
                await asyncio.sleep(30)
                continue  # set up first
            now = datetime.now(timezone.utc)
            for inst in [
                None,
                *sonarr_sync.SONARRS.values(),
            ]:  # the main Sonarr first, then each other one (#10)
                name = (inst or {}).get("name", "")
                if inst and health.get("sonarrs", {}).get(name, {}).get("ok") is False:
                    continue  # down: the next sync gets its copy
                try:
                    due = await asyncio.to_thread(due_releases, now, inst)
                except sonarr.SONARR_ERRORS as e:  # one Sonarr down for a moment: the others go on
                    print(
                        f"Release watch{f' ({name})' if name else ''}: {no_credentials(e)}",
                        flush=True,
                    )
                    continue
                for episode_id in due:
                    if (held := sonarr_sync.held_bursts.get((name, episode_id))) and time.time() - held < float(
                        sonarr_sync.SETTINGS["burst_minutes"]
                    ) * 60:
                        continue  # held for its episode order: no new try every 30 s, the sync tries again later
                    with burst_runs_lock:
                        run = burst_runs.get((name, episode_id))
                        if run is not None and not run.is_alive():
                            burst_runs.pop((name, episode_id), None)
                            run = None
                    if run is None and not await asyncio.to_thread(
                        burst_failed, episode_id, name
                    ):  # the previous try is over
                        if sonarr_sync.SETTINGS.get("download_window_bursts") and not sonarr_sync.in_download_window():
                            continue  # chosen in Automation: the release-time tries keep to the window too
                        thread = run_sync([episode_id], kind="burst", sonarr=name)
                        if isinstance(thread, threading.Thread):
                            with burst_runs_lock:
                                burst_runs[(name, episode_id)] = thread
        except Exception as e:  # Sonarr down for a moment: try again next round
            print(f"Release watch: {e}", flush=True)
        await asyncio.sleep(float(sonarr_sync.SETTINGS["burst_every_seconds"]))


# ---- Health: Downloader and Sonarr, checked in the background for the header's lights ----

HEALTH_EVERY = 120  # seconds
health: dict = COORDINATOR.health
failures_in_a_row = {"downloader": 0, "sonarr": 0}


def _format_downloader_jobs(current_jobs: Sequence[Mapping[str, object]]) -> tuple[dict[str, int], list[dict]]:
    queue_counts = {s: sum(j["status"] == s for j in current_jobs) for s in ("downloading", "queued")}
    active_jobs = [
        {
            "id": j["job_id"],
            "service": j.get("service"),
            "title": j.get("current_title") or j.get("title") or j.get("title_id"),
            "status": j["status"],
            "progress": round(float(j.get("progress") or 0)),
        }
        for j in current_jobs
        if j["status"] in ("queued", "downloading")
    ]
    return queue_counts, active_jobs


def _format_downloader_tools(env_checks: Sequence[object]) -> list[dict]:
    return [d.to_dict() for d in env_checks] + [  # type: ignore[attr-defined]
        {
            "name": f"{name} (for DownStream)",
            "installed": bool(shutil.which(name)),
            "required": True,
        }
        for name in ("mkvmerge", "mkvpropedit")
    ]


def _build_downloader_caps(health: dict, dashboard: bool, keyed: bool, *, remote: bool, logins: bool) -> list[dict]:
    after = "Needs Downloader after 6.0.0"
    major = re.match(r"(\d+)", str(health.get("version") or ""))
    return [
        {
            "name": "Download questions",
            "ok": bool(major and int(major[1]) >= 6),
            "why": "Needs Downloader 6",
        },
        {"name": "--remote", "ok": remote, "why": after},
        {"name": "Remote logins", "ok": logins, "why": after},
        {
            "name": "Dashboard",
            "ok": dashboard,
            "why": "Wrong serve: dashboard: key:" if keyed else "Needs serve: dashboard: key:",
        },
    ]


def downloader_health(full: bool = False, jobs: bool = False, *, coordinator: JobCoordinator | None = None) -> dict:
    """Whether Downloader answers, and what the page shows about it. `full` adds tools;
    `full` or `jobs` adds the queue without rerunning tool diagnostics."""
    eng = sonarr_sync.current_coordinator(coordinator).engine
    state: dict = {
        "mode": "local",
        "ok": False,
        "address": "in-process",
    }
    try:
        h = eng.system.health()
        update = h.update_check or {}
        state.update(
            ok=True,
            version=h.version,
            latest=update.get("latest_version") if update.get("update_available") else None,
            services=service_count(eng.catalogue.list_services().services),
            since=eng.system.started_at.isoformat(),
        )
        if eng.system.proxy_refused:
            state["proxy_refused"] = eng.system.proxy_refused
        if full or jobs:
            state["queue"], state["jobs"] = _format_downloader_jobs(eng.jobs.list())
        if full:
            status_data = eng.system.status() or {}
            state["errors"] = {
                svc: sum(codes.values())
                for svc, codes in (status_data.get("errors") or {}).items()
                if isinstance(codes, dict)
            }
            state["sessions"] = [
                {k: x.get(k) for k in ("owner", "service", "title", "title_id")}
                for x in eng.system.sessions()
                if isinstance(x, dict)
            ]
            state["caps"] = downloader_caps(h.to_dict(), bool(status_data), False)
            state["tools"] = _format_downloader_tools(eng.system.env_check())
    except EngineError as e:
        state["error"] = no_credentials(e)
    return state


_DEFAULT_DOWNLOADER_HEALTH = downloader_health


async def _downloader_caps_async(health: dict, dashboard: bool, keyed: bool, *, engine: Engine) -> list[dict]:
    if downloader_caps is not _DEFAULT_DOWNLOADER_CAPS:
        return await _run_ui_sync(downloader_caps, health, dashboard, keyed)
    try:
        remote = isinstance((await engine.system.config()).remote_services, list)
    except EngineError:
        remote = False
    try:
        await engine.auth.list_relay_logins()
        logins = True
    except EngineError:
        logins = False
    return _build_downloader_caps(health, dashboard, keyed, remote=remote, logins=logins)


async def _downloader_health_async(
    full: bool = False,
    jobs: bool = False,
    *,
    request: web.Request | None = None,
    coordinator: JobCoordinator | None = None,
) -> dict:
    active = coordinator or _coordinator(request)
    if downloader_health is not _DEFAULT_DOWNLOADER_HEALTH:
        with sonarr_sync.on_coordinator(active):
            if jobs:
                return await _run_ui_sync(downloader_health, full, jobs)
            return await _run_ui_sync(downloader_health, full)
    eng = _engine(request) if request is not None else active.async_engine
    state: dict = {
        "mode": "local",
        "ok": False,
        "address": "in-process",
    }
    try:
        h = await eng.system.health()
        update = h.update_check or {}
        catalogue = await eng.catalogue.list_services()
        state.update(
            ok=True,
            version=h.version,
            latest=update.get("latest_version") if update.get("update_available") else None,
            services=service_count(catalogue.services),
            since=eng.system.started_at.isoformat(),
        )
        if eng.system.proxy_refused:
            state["proxy_refused"] = eng.system.proxy_refused
        if full or jobs:
            state["queue"], state["jobs"] = _format_downloader_jobs(await eng.jobs.list())
        if full:
            status_data = await eng.system.status() or {}
            state["errors"] = {
                svc: sum(codes.values())
                for svc, codes in (status_data.get("errors") or {}).items()
                if isinstance(codes, dict)
            }
            state["sessions"] = [
                {k: x.get(k) for k in ("owner", "service", "title", "title_id")}
                for x in await eng.system.sessions()
                if isinstance(x, dict)
            ]
            state["caps"] = await _downloader_caps_async(h.to_dict(), bool(status_data), False, engine=eng)
            state["tools"] = _format_downloader_tools(await eng.system.env_check())
    except EngineError as e:
        state["error"] = no_credentials(e)
    return state


def sonarr_health() -> dict:
    if not sonarr_sync.SONARR:
        return {"ok": False, "error": "Sonarr is not set up"}
    try:
        return {"ok": True, "version": sonarr_get_version()}
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "error": sonarr_failure(e), "answered": sonarr_answered(e)}


def sonarr_get_version() -> str:
    return _sonarr_status(sonarr_sync.SONARR, sonarr_sync.HEADERS["X-Api-Key"])


def radarr_health() -> dict:
    """Whether Radarr answers: its version, or why not. ok None: no Radarr is set up."""
    settings = sonarr_sync.SETTINGS  # one snapshot: a save between two reads would send the new key to the old URL
    url = str(settings.get("radarr_url") or "")
    if not url:
        return {"ok": None}
    try:
        return {"ok": True, "version": radarr.radarr_status(url, str(settings.get("radarr_api_key") or ""))}
    except (requests.RequestException, ValueError) as e:
        return {"ok": False, "error": radarr.radarr_failure(e), "answered": radarr.radarr_answered(e)}


def other_sonarr_health(inst: dict) -> dict:
    """Whether another Sonarr answers: its version, or why not."""
    try:
        return {"ok": True, "version": _sonarr_status(inst["url"], inst["api_key"], name=inst["name"])}
    except (requests.RequestException, ValueError) as e:
        return {
            "ok": False,
            "error": sonarr_failure(e, inst["name"]),
            "answered": sonarr_answered(e),
        }


def check_health() -> None:
    """Refresh every state (Downloader, Sonarr); notify once when one goes down (two
    checks in a row, not a blip) and once when it comes back."""
    settings = read_config()["notifications"]
    servers: list[tuple[str, dict, str]] = []
    health["servers"] = {}
    sonarrs = [
        (f"sonarr:{name}", other_sonarr_health(i), f"Sonarr {name}") for name, i in list(sonarr_sync.SONARRS.items())
    ]
    health["sonarrs"] = {
        name.split(":", 1)[1]: {
            **state,
            "checked": datetime.now(timezone.utc).isoformat(),
        }
        for name, state, _ in sonarrs
    }
    servers += sonarrs
    for name, state, label in [
        ("downloader", downloader_health(), "Downloader"),
        ("sonarr", sonarr_health(), "Sonarr"),
        *servers,
    ]:
        was_down = failures_in_a_row.get(name, 0) >= 2
        failures_in_a_row[name] = 0 if state["ok"] else failures_in_a_row.get(name, 0) + 1
        state["checked"] = datetime.now(timezone.utc).isoformat()
        if ":" not in name:
            health[name] = state
        if not (settings.get("events") or {}).get("down", True):
            continue
        if failures_in_a_row[name] == 2:
            sonarr_sync.notify(
                settings,
                "error",
                f"{label} answers with errors" if state.get("answered") else f"{label} is unreachable",
                f"{state.get('error')}\nDownloads wait until it is back.",
            )
        elif was_down and state["ok"]:
            sonarr_sync.notify(settings, "success", f"{label} is back", "Downloads carry on.")
    # Last, so a slow Radarr never holds up the others. Shown in Settings, not notified: the movie sync tells its own
    health["radarr"] = {**radarr_health(), "checked": datetime.now(timezone.utc).isoformat()}


async def health_check(request):
    """For Docker's HEALTHCHECK, Uptime Kuma and the like, no login: DownStream answers, and whether Sonarr and
    Downloader did at the last check (every few minutes, not asked again here). 200 while DownStream runs; with
    ?strict=1, 503 when Sonarr or Downloader is down. Only yes or no: no address, no error text."""
    parts = {name: health[name].get("ok") for name in ("sonarr", "downloader")}
    down = any(ok is False for ok in parts.values())
    return web.json_response(
        {"ok": not down, "downstream": True, **parts},
        status=503 if down and request.query.get("strict") else 200,
    )


async def watch_health():
    while True:
        try:
            if await asyncio.to_thread(read_auth):  # nothing to watch before the setup is done
                await _run_ui_sync(check_health)
        except Exception as e:
            print(f"Health check: {e}", flush=True)
        await asyncio.sleep(HEALTH_EVERY)


# ---- Updates: a newer release of DownStream, said in the page's header ----

# The site's own page, not GitHub's API: the API allows 60 anonymous calls an hour per address, which a
# home connection shares with every other program; this page redirects to the latest release's tag.
RELEASES = "https://github.com/threadalus/DownStream/releases/latest"
UPDATE_FILE = sonarr_sync.DATA / "update.json"  # the last answer: {"checked", "version", "url"}
# one small request to github.com an hour: a release shows within the hour (GitHub may still give the one
# before it for a few minutes after a release, which the next check puts right)
UPDATE_EVERY, UPDATE_RETRY = 3600, 15 * 60
UPDATE_HEADERS = {"User-Agent": f"DownStream/{__version__}"}


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def check_update() -> None:
    """The latest release published on GitHub (no draft, no pre-release), kept on disk."""
    r = requests.get(RELEASES, timeout=15, headers=UPDATE_HEADERS, allow_redirects=False)
    tag = (
        re.search(r"/releases/tag/v?([^/?#]+)$", r.headers.get("Location", "")) if r.status_code in (301, 302) else None
    )
    if not tag:  # no release yet (it redirects to the list), or an answer that is not GitHub's
        raise ValueError(f"no release in GitHub's answer ({r.status_code})")
    write_atomic(
        UPDATE_FILE,
        json.dumps(
            {
                "checked": datetime.now(timezone.utc).isoformat(),
                "version": tag[1],
                "url": r.headers["Location"],
            }
        ),
    )


def update_info() -> dict | None:
    """A release newer than this one, for the header; None when this is the latest or none is known."""
    last = read_json(UPDATE_FILE, {})
    newer = last.get("version") and version_key(last["version"]) > version_key(__version__)
    return {"version": last["version"], "url": last.get("url")} if newer else None


async def watch_updates():
    """At start, then every hour; 15 min later when GitHub did not answer (its last answer stands)."""
    while True:
        try:
            await asyncio.to_thread(check_update)
            wait = UPDATE_EVERY
        except Exception as e:
            print(f"Update check: {no_credentials(e)}", flush=True)
            wait = UPDATE_RETRY
        await asyncio.sleep(wait)


ALERTS_FILE = sonarr_sync.DATA / "alerts.json"  # what was told already: {key: state}, told again only when it changes
CDM_TEST_EVERY = timedelta(days=1)


def check_alerts(now: datetime | None = None) -> None:
    """Cookies about to expire or expired, and CDM devices in use that fail their test (tested once a day):
    each told once, told again only if it changes."""
    coord = sonarr_sync.current_coordinator()
    now = now or datetime.now(timezone.utc)
    settings = read_config()["notifications"]
    events = settings.get("events") or {}
    alerts_path = coord.data_path("alerts.json")
    told, problems = read_json(alerts_path, {}), {}
    unknown = []  # what could not be checked now: what was told of it stands, never told twice
    if events.get("disk", True) and (full := sonarr_sync.free_space_problem()):
        problems["disk"] = (
            "error",
            "The downloads folder is almost full",
            f"{full}. Make room.",
        )
    snap = coord.settings_snapshot()
    if events.get("disk", True) and snap.sonarr_url:  # Sonarr's library folders too: where the files end up
        keep = float(snap.values.get("min_free_gb") or 0)
        full_roots = [
            str(r["path"]).rstrip("/")
            for r in sonarr_sync.root_folders()
            if keep and r.get("freeSpace") is not None and r["freeSpace"] / 1e9 < keep
        ]
        if full_roots:
            problems["library"] = (
                "error",
                "A library folder is almost full",
                f"Less than {keep:g} GB free in {', '.join(full_roots)}: nothing is downloaded for its series. Make room.",
            )
    if events.get("precheck", True) and (services := remote_unsupported(read_config())):
        problems["remote"] = (
            "error",
            "--remote is not supported",
            f"Series of {', '.join(services)} use it: their downloads will fail. "
            "Update Downloader to a version after 6.0.0.",
        )
    if events.get("cookies", True):
        try:
            state = cookie_state()
        except (
            EngineError,
            cdm.CdmError,
            OSError,
            yaml.YAMLError,
        ):  # a broken downstream.yaml too: the disk alerts still go
            state, unknown = None, unknown + ["cookies:"]
        for service in (state or {}).get("used", []):
            for f in state["files"].get(service, []):
                name = f"{service} {f['profile']}".strip()
                left = (f["expires"] - now.timestamp()) / 86400 if f.get("expires") else None
                if f.get("expired"):
                    problems[f"cookies:{name}"] = (
                        "error",
                        f"{name} cookies have expired",
                        "Its downloads will fail: replace them in Services.",
                        service,
                    )
                elif left is not None and 0 <= left < 7:
                    days = max(
                        1, math.floor(left + 0.5)
                    )  # as cookieStatus (cookies-cdm.js) counts them: Math.round, a half up
                    problems[f"cookies:{name}"] = (
                        "warning",
                        f"{name} cookies expire in {days} days" if days > 1 else f"{name} cookies expire in 1 day",
                        "Replace them before they expire, in Services.",
                        service,
                    )
    if events.get("cdm", True):
        try:
            state = cdm_state()
        except (EngineError, cdm.CdmError, OSError, yaml.YAMLError):
            state, unknown = None, unknown + ["cdm:"]
        for d in (state or {}).get("devices", []):
            if not d.get("used_by") or d.get("folder") or (d.get("info") or {}).get("unreadable"):
                continue
            test = d.get("test")
            if not test or now - datetime.fromisoformat(test["at"]) > CDM_TEST_EVERY:
                before_secrets = _current_cdm_secrets()
                try:
                    wvds_dir, prds_dir = _resolve_cdm_dirs()
                    result = coord.engine.cdm.test_device(
                        d["kind"].lower(), d["name"], wvds=wvds_dir, prds=prds_dir
                    ).to_dict()
                except (EngineError, cdm.CdmError):
                    unknown.append(f"cdm:{d['kind']}:{d['name']}")
                    continue  # Downloader down or config broken: told apart
                test = {k: result.get(k) for k in ("ok", "revoked", "error", "keys")} | {"at": now.isoformat()}
                if test["error"]:
                    test["error"] = cdm.mask_diagnostic(str(test["error"]), before_secrets | _current_cdm_secrets())
                note_cdm_test(f"{d['kind']}:{d['name']}", test)
            if not test.get("ok"):
                word = "was revoked" if test.get("revoked") else "failed its test"
                problems[f"cdm:{d['kind']}:{d['name']}"] = (
                    "error",
                    f"CDM {d['name']} {word}",
                    f"{test.get('error') or 'No license'}. Used by {', '.join(d['used_by'])}: see Services › Devices.",
                )
    for key, (
        level,
        title,
        message,
        *service,
    ) in problems.items():  # a cookie file's: the service it signs in to
        if told.get(key) != title:
            sonarr_sync.notify(
                settings,
                level,
                title,
                message,
                key=key,
                service=service[0] if service else None,
            )
    kept = {key: title for key, title in told.items() if key.startswith(tuple(unknown))} if unknown else {}
    write_atomic(alerts_path, json.dumps(kept | {key: p[1] for key, p in problems.items()}))


async def watch_alerts(coordinator: JobCoordinator | None = None):
    """Every minute, what the quiet hours kept; every hour, cookies and CDM devices."""
    active = sonarr_sync.current_coordinator(coordinator)
    last = None
    while True:
        try:
            with sonarr_sync.on_coordinator(active):
                cfg = await asyncio.to_thread(_read_config_readonly)
                if cfg["auth"] and (await asyncio.to_thread(active.settings_snapshot)).sonarr_url:
                    await asyncio.to_thread(sonarr_sync.send_held, cfg["notifications"])
                    if not last or datetime.now(timezone.utc) - last > timedelta(hours=1):
                        last = datetime.now(timezone.utc)
                        await _run_ui_sync(check_alerts)
        except Exception as e:
            print(f"Alerts: {e}", flush=True)
        await asyncio.sleep(60)


_DEFAULT_AUTHENTICATION_SETUPS = sonarr_sync.authentication_setups


async def _authentication_setups_async(coord: JobCoordinator) -> list[dict]:
    with sonarr_sync.on_coordinator(coord):
        if sonarr_sync.authentication_setups is _DEFAULT_AUTHENTICATION_SETUPS:
            if not await asyncio.to_thread(sonarr_sync.has_pending_authentication_setups):
                return []
        return await _run_ui_sync(sonarr_sync.authentication_setups)


async def status(request):
    """The header's lights; ?full=1 checks Downloader afresh, tools and queue included."""
    coord = _coordinator(request)
    full = request.query.get("full")
    if full:
        coord.health["downloader"] = {
            **await _downloader_health_async(True, request=request, coordinator=coord),
            "checked": datetime.now(timezone.utc).isoformat(),
        }
    result = dict(coord.health)
    if request.query.get("auth") and not full:
        result["downloader"] = await _downloader_health_async(jobs=True, request=request, coordinator=coord)
    if full or request.query.get("auth"):
        try:
            main_services = await _async_all_services(request)
        except EngineError:
            main_services = []
        services = authentication_services(main_services)
        summary = await asyncio.to_thread(_run_summary, coord, services, main_services)
        result["authentication"] = summary.authentication
        result["authentication_methods"] = authentication_methods(services)
        result["authentication_setups"] = await _authentication_setups_async(coord)
    return web.json_response(result)


async def start_authentication_setup(request):
    coord = _coordinator(request)
    body = await json_object(request)
    backend = str(body.get("backend") or "")
    service = request.match_info["service"]
    try:
        with sonarr_sync.on_coordinator(coord):
            result = await _run_ui_sync(sonarr_sync.start_authentication_setup, service, backend)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    except EngineError as e:
        raise web.HTTPBadGateway(
            text=f"Could not start sign-in: {no_credentials(e)}. Check that Downloader is running, then try again."
        ) from None
    return web.json_response(result)


async def answer_authentication_setup(request):
    coord = _coordinator(request)
    body = await json_object(request)
    backend = str(body.get("backend") or "")
    response = body.get("response")
    service = request.match_info["service"]
    try:
        with sonarr_sync.on_coordinator(coord):
            result = await _run_ui_sync(sonarr_sync.answer_authentication_setup, service, response, backend)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    except EngineError as e:
        raise web.HTTPBadGateway(
            text=f"Downloader did not accept the response: {no_credentials(e)}. Check that Downloader is running, then try again."
        ) from None
    return web.json_response(result)


async def cancel_authentication_setup(request):
    coord = _coordinator(request)
    body = await json_object(request)
    backend = str(body.get("backend") or "")
    service = request.match_info["service"]
    try:
        with sonarr_sync.on_coordinator(coord):
            result = await _run_ui_sync(sonarr_sync.cancel_authentication_setup, service, backend)
    except ValueError as error:
        raise web.HTTPBadRequest(text=str(error)) from None
    except EngineError as e:
        raise web.HTTPBadGateway(
            text=f"Could not cancel sign-in: {no_credentials(e)}. Check that Downloader is running, then try again."
        ) from None
    return web.json_response(result)


def downloader_caps(health: dict, dashboard: bool, keyed: bool) -> list[dict]:
    """What this Downloader lets DownStream do, asked to it: each with what is missing when it cannot."""
    eng = sonarr_sync.current_coordinator().engine
    try:
        remote = isinstance(eng.system.config().remote_services, list)
    except EngineError:
        remote = False
    try:
        eng.auth.list_relay_logins()
        logins = True
    except EngineError:
        logins = False
    return _build_downloader_caps(health, dashboard, keyed, remote=remote, logins=logins)


_DEFAULT_DOWNLOADER_CAPS = downloader_caps


def remote_unsupported(config: dict) -> list[str]:
    """The services whose series are set to --remote while this Downloader cannot run it (6.0.0)."""
    shows = [
        s for s in config["series"].values() if s.get("service") and sonarr_sync.stacked(s, config)[0].get("--remote")
    ]
    if not shows:
        return []
    try:
        if isinstance(sonarr_sync.current_coordinator().engine.system.config().remote_services, list):
            return []
    except EngineError:
        return []  # down: told apart
    return sorted({str(s["service"]) for s in shows})


async def restart_downloader(request):
    coord = _coordinator(request)
    try:
        result = await _engine(request).system.reload()
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    if not result.applied:
        detail = (
            "Restart the DownStream server process to apply changes to: " + ", ".join(result.restart_required)
            if result.restart_required
            else (result.error or "Could not reload downstream.yaml")
        )
        raise web.HTTPBadGateway(text=no_credentials(detail))
    coord.health["downloader"] = {
        **await _downloader_health_async(True, request=request, coordinator=coord),
        "checked": datetime.now(timezone.utc).isoformat(),
    }
    payload = dict(coord.health["downloader"])
    if result.restart_required:
        payload["restart_required"] = list(result.restart_required)
    return web.json_response(payload)


# ---- Cookies: Downloader's cookie files, seen and replaced from the page ----


def _configured_downloader_yaml(raw_dir: str) -> Path:
    """Resolve a downloader_config_dir setting (directory or explicit YAML file path) to its config file."""
    from downstream.migration import is_legacy_engine_config, legacy_engine_config_path

    candidate = Path(raw_dir).expanduser()
    if not candidate.is_dir() and (candidate.is_file() or candidate.suffix.lower() in (".yaml", ".yml")):
        if is_legacy_engine_config(candidate):
            canonical_sibling = candidate.parent / "downstream.yaml"
            if canonical_sibling.is_file():
                return canonical_sibling
        return candidate
    canonical = candidate / "downstream.yaml"
    if canonical.exists():
        return canonical
    legacy = legacy_engine_config_path(candidate)
    return legacy if legacy is not None else canonical


def _writable_downloader_yaml(read_path: Path) -> Path:
    """Return canonical writable downstream.yaml path without overwriting a legacy engine YAML."""
    from downstream.migration import is_legacy_engine_config

    if not is_legacy_engine_config(read_path):
        return read_path
    from downstream.downloader.core import config as core_config_module

    live_read = core_config_module.get_config_path()
    if live_read is not None and live_read.resolve() == read_path.resolve():
        return core_config_module.get_writable_config_path()
    return read_path.parent / "downstream.yaml"


def _seed_writable_yaml(read_path: Path) -> Path:
    """If read_path is a legacy engine YAML, seed canonical downstream.yaml without modifying read_path."""
    write_path = _writable_downloader_yaml(read_path)
    if write_path != read_path:
        cdm.regular(read_path)
        cdm.regular(write_path)
        if not write_path.exists() and read_path.is_file():
            write_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(write_path, read_path.read_text(encoding="utf8"))
    return write_path


def _check_embedded_yaml(conf: Path) -> None:
    """Validate embedded downstream.yaml syntax, raising cdm.BrokenYaml like cdm.directory() on parse errors."""
    if not conf.exists():
        return
    try:
        list(yaml.safe_load_all(cdm.regular(conf).read_text(encoding="utf8")))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise cdm.BrokenYaml(f"downstream.yaml has a syntax error{where}: fix it in Settings or in the file") from exc


def _is_embedded_config_dir(conf: Path) -> bool:
    """True when conf points at the live embedded engine's active config file."""
    try:
        live_conf = sonarr_sync.current_coordinator().engine.system.paths().config
        return live_conf == conf or live_conf.resolve() == conf.resolve()
    except (EngineError, OSError, AttributeError):
        return False


def cookies_folder() -> Path:
    coord = sonarr_sync.current_coordinator()
    settings = coord.settings()
    if settings.get("cookies_dir"):
        return Path(settings["cookies_dir"])
    if raw_dir := settings.get("downloader_config_dir"):
        conf = _configured_downloader_yaml(str(raw_dir))
        if _is_embedded_config_dir(conf):
            _check_embedded_yaml(conf)
            return coord.engine.system.paths().cookies
        return cdm.directory(conf, "cookies", "Cookies")
    return coord.engine.system.paths().cookies


def services_in_use() -> list[str]:
    """Each service a managed series downloads from: its own, its sources', its season pages' and its fallback's."""
    return _used_services(sonarr_sync.current_coordinator(), _read_config_readonly())


def _used_services(coord: JobCoordinator, config: Mapping) -> list[str]:
    if not isinstance(config, MappingProxyType):
        return eligibility.series_used_services(config)
    cached = coord._used_services
    if cached is not None and cached[0] is config:
        return cached[1].copy()
    used = eligibility.series_used_services(config)
    coord._used_services = (config, used.copy())
    return used


def cookie_state() -> dict:
    folder = cookies_folder()
    files = cookies.list_all(folder)
    used = services_in_use()
    try:
        wants = {
            s["tag"]
            for s in sonarr_sync.current_coordinator().engine.catalogue.list_services().services
            if "cookies" in (s.get("auth_methods") or [])
        }
    except EngineError:
        wants = set()
    return {
        "folder": str(folder),
        "files": files,
        "used": used,
        "wants": sorted(wants),
        "unwritable": cached_unwritable_files(folder),
    }


_DEFAULT_COOKIE_STATE = cookie_state


async def _cookie_state_async(
    request: web.Request | None = None, *, services=None, config: Mapping | None = None
) -> dict:
    coord = _coordinator(request)
    if cookie_state is not _DEFAULT_COOKIE_STATE:
        with sonarr_sync.on_coordinator(coord):
            return await _run_ui_sync(cookie_state)

    def _scan_local() -> tuple[Path, dict, list[str], list[str]]:
        folder = cookies_folder()
        used = services_in_use() if config is None else _used_services(coord, config)
        return folder, cookies.list_all(folder), used, cached_unwritable_files(folder)

    with sonarr_sync.on_coordinator(coord):
        folder, cookie_files, used, unwritable = await asyncio.to_thread(_scan_local)
    try:
        if services is None:
            services = (await _engine(request).catalogue.list_services()).services
        wants = {s["tag"] for s in services if "cookies" in (s.get("auth_methods") or [])}
    except EngineError:
        wants = set()
    return {
        "folder": str(folder),
        "files": cookie_files,
        "used": used,
        "wants": sorted(wants),
        "unwritable": unwritable,
    }


UNWRITABLE_TTL = 60.0
_unwritable_lock = threading.Lock()
_unwritable_generation = 0
_unwritable_cache: dict[tuple[str, str, str], tuple[float, list[str]]] = {}


def clear_unwritable_cache() -> None:
    global _unwritable_generation
    with _unwritable_lock:
        _unwritable_generation += 1
        _unwritable_cache.clear()


def cached_unwritable_files(cookies_dir: Path, most: int = 20) -> list[str]:
    key = (
        str(cookies_dir),
        str(sonarr_sync.SETTINGS.get("cache_dir") or ""),
        str(sonarr_sync.SETTINGS.get("downloader_config_dir") or ""),
    )
    now = time.monotonic()
    with _unwritable_lock:
        generation = _unwritable_generation
        hit = _unwritable_cache.get(key)
        if hit is not None and now - hit[0] < UNWRITABLE_TTL:
            return list(hit[1])
    found = unwritable_files(cookies_dir, most=most)
    with _unwritable_lock:
        if generation == _unwritable_generation:
            _unwritable_cache[key] = (time.monotonic(), list(found))
    return found


def unwritable_files(cookies_dir: Path, most: int = 20) -> list[str]:
    """Files and folders of Downloader's (cookies, cache and its device tokens, its config folder) that this user cannot
    write: left owned by root after a docker exec, they make a service fail on a cache or token it can't save. Only
    the folders DownStream sees; the first `most` found."""
    folders = [cookies_dir]
    for where in (
        cache_folder,
        lambda: Path(sonarr_sync.SETTINGS.get("downloader_config_dir") or ""),
    ):
        try:
            if str(found := where()) not in ("", "."):
                folders.append(found)
        except EngineError:
            pass
    out, seen = [], 0
    for folder in dict.fromkeys(folders):
        for path in (
            itertools.chain([folder], folder.rglob("*")) if folder.is_dir() else []
        ):  # lazy: the limit bounds the walk
            seen += 1
            if seen > 20_000 or len(out) >= most:  # ponytail: a bounded walk, a huge cache is not read whole
                return out
            if not os.access(path, os.W_OK):
                out.append(str(path))
    return out


async def list_cookies(request):
    coord = _coordinator(request)
    try:
        return web.json_response(await _cookie_state_async(request))
    except (EngineError, cdm.CdmError) as e:
        with sonarr_sync.on_coordinator(coord):
            used = await asyncio.to_thread(services_in_use)
        return web.json_response(
            {
                "folder": None,
                "error": no_credentials(e),
                "files": {},
                "used": used,
                "wants": [],
            }
        )


async def save_cookies(request):
    body = await json_object(request)
    service, profile, text = (body.get(key, "") for key in ("service", "profile", "text"))
    overwrite = body.get("overwrite", True)
    if not all(isinstance(field, str) for field in (service, profile, text)):
        raise web.HTTPBadRequest(text="Cookie import fields must be strings")
    if not isinstance(overwrite, bool):
        raise web.HTTPBadRequest(text="Cookie overwrite flag must be a boolean")
    try:
        folder = await asyncio.to_thread(cookies_folder)
        saved = await asyncio.to_thread(cookies.save, folder, service, profile, text, overwrite=overwrite)
    except (cookies.CookieError, cdm.CdmError, EngineError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except OSError as e:
        raise web.HTTPBadGateway(
            text=f"Could not save the cookie file ({no_credentials(e)}). Check that DownStream can write to Downloader's cookies folder, then try again."
        )
    clear_unwritable_cache()
    return web.json_response(saved)


async def delete_cookies(request):
    body = await json_object(request)
    try:
        folder = await asyncio.to_thread(cookies_folder)
        await asyncio.to_thread(
            cookies.delete,
            folder,
            str(body.get("service") or ""),
            str(body.get("profile") or ""),
        )
    except (cookies.CookieError, cdm.CdmError, EngineError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    clear_unwritable_cache()
    return web.json_response({"deleted": True})


# ---- CDMs: Downloader's Widevine and PlayReady devices, and which one each service uses ----


def dl_options() -> list[dict]:
    """The dl options the page offers; --cdm's choices are the CDM devices Downloader has (its .wvd and .prd files and
    the remote CDMs of downstream.yaml), when DownStream can see them."""
    try:
        path, wvds, prds = cdm_paths()
        cfg = cdm.read(path)
        secrets = cdm.config_secrets(cfg)
        names = [
            name
            for name in list_routable_device_names(wvds, prds, cfg.get("remote_cdm") or [])
            if not cdm.has_secret(name, secrets)
        ]
    except (EngineError, cdm.CdmError, OSError, yaml.YAMLError):
        names = []
    return [{**spec, "choices": names} if spec["flag"] == "--cdm" and names else spec for spec in options.dl_specs()]


def cdm_paths() -> tuple[Path, Path, Path]:
    """downstream.yaml, and the WVDs and PRDs folders, as DownStream sees them."""
    coord = sonarr_sync.current_coordinator()
    settings = coord.settings()
    if raw_dir := settings.get("downloader_config_dir"):
        conf = _configured_downloader_yaml(str(raw_dir))
        if _is_embedded_config_dir(conf):
            _check_embedded_yaml(conf)
            found = coord.engine.system.paths()
            return conf, found.wvds, found.prds
        return (conf, *cdm.folders(conf))
    found = coord.engine.system.paths()
    if str(found.config) not in ("", "."):
        return found.config, found.wvds, found.prds
    raise EngineError(APIErrorCode.SERVICE_UNAVAILABLE, "This Downloader has no downstream.yaml yet")


def _current_cdm_secrets() -> set[str]:
    with cdm.ROUTE_LOCK:
        try:
            return cdm.file_secrets(cdm_paths()[0])
        except (EngineError, cdm.CdmError, yaml.YAMLError, OSError, UnicodeError):
            return set()


def _resolve_cdm_dirs() -> tuple[Path, Path]:
    with cdm.ROUTE_LOCK:
        _, wvds, prds = cdm_paths()
        return wvds, prds


CDM_TESTS = (
    sonarr_sync.DATA / "cdm_tests.json"
)  # each device's last test: "Widevine:name": {at, ok, revoked, error, keys}
_DEFAULT_CDM_TESTS = CDM_TESTS
cdm_tests_lock = threading.Lock()


def _cdm_tests_path() -> Path:
    if CDM_TESTS != _DEFAULT_CDM_TESTS:
        return CDM_TESTS
    return sonarr_sync.current_coordinator().data_path("cdm_tests.json")


def cdm_tests() -> dict:
    return read_json(_cdm_tests_path(), {})


def note_cdm_test(key: str, result: dict | None) -> None:
    path = _cdm_tests_path()
    with cdm_tests_lock:
        tests = read_json(path, {})
        if result is None:
            tests.pop(key, None)
        else:
            tests[key] = result
        write_atomic(path, json.dumps(tests))


def _assemble_cdm_state(
    conf: Path,
    wvds: Path,
    prds: Path,
    snapshot: object,
    local_devices: list[dict],
    services: list[str],
    details_error: str | None,
) -> dict:
    state, secrets = cdm.state_from_snapshot(snapshot, wvds, prds, local_devices=local_devices)
    tests = cdm_tests()
    diagnostic_secrets = secrets
    if details_error or any(test.get("error") for test in tests.values() if isinstance(test, dict)):
        diagnostic_secrets = secrets | _current_cdm_secrets()
    if details_error:
        details_error = cdm.mask_diagnostic(details_error, diagnostic_secrets)
    for d in state["devices"]:
        test = tests.get(f"{d['kind']}:{d['name']}")
        d["test"] = (
            {
                **test,
                "error": cdm.mask_diagnostic(str(test["error"]), diagnostic_secrets),
            }
            if test and test.get("error")
            else test
        )
    return {
        "folder": str(conf.parent),
        **state,
        "services": services,
        "details_error": details_error,
    }


def cdm_state() -> dict:
    eng = sonarr_sync.current_coordinator().engine
    with cdm.ROUTE_LOCK:
        conf, wvds, prds = cdm_paths()
        snapshot = cdm.snapshot_config(conf)
    details_error: str | None = None
    try:
        local_devices = eng.cdm.inventory(wvds=wvds, prds=prds)
    except EngineError as e:
        details_error = no_credentials(e)
        local_devices = scan_local_devices(wvds, prds, inspect=False)
    try:
        services = sorted(s["tag"] for s in eng.catalogue.list_services().services)
    except EngineError:
        services = []
    return _assemble_cdm_state(conf, wvds, prds, snapshot, local_devices, services, details_error)


_DEFAULT_CDM_STATE = cdm_state


def _snapshot_cdm_locked() -> tuple[Path, Path, Path, object]:
    with cdm.ROUTE_LOCK:
        conf, wvds, prds = cdm_paths()
        snapshot = cdm.snapshot_config(conf)
    return conf, wvds, prds, snapshot


async def _cdm_state_async(request: web.Request | None = None) -> dict:
    coord = _coordinator(request)
    if cdm_state is not _DEFAULT_CDM_STATE:
        with sonarr_sync.on_coordinator(coord):
            return await _run_ui_sync(cdm_state)
    with sonarr_sync.on_coordinator(coord):
        conf, wvds, prds, snapshot = await asyncio.to_thread(_snapshot_cdm_locked)
    eng = _engine(request)
    details_error: str | None = None
    try:
        local_devices = await eng.cdm.inventory(wvds=wvds, prds=prds)
    except EngineError as e:
        details_error = no_credentials(e)
        local_devices = await asyncio.to_thread(scan_local_devices, wvds, prds, inspect=False)
    try:
        services = sorted(s["tag"] for s in (await eng.catalogue.list_services()).services)
    except EngineError:
        services = []
    with sonarr_sync.on_coordinator(coord):
        return await asyncio.to_thread(
            _assemble_cdm_state, conf, wvds, prds, snapshot, local_devices, services, details_error
        )


async def cdm_test(request):
    """A test license from the DRM's own test server, remembered for the page."""
    coord = _coordinator(request)
    body = await json_object(request)
    kind, name = str(body.get("kind") or ""), str(body.get("name") or "")
    if kind not in ("Widevine", "PlayReady"):
        raise web.HTTPBadRequest(text="The kind is Widevine or PlayReady")

    with sonarr_sync.on_coordinator(coord):
        before_secrets = await asyncio.to_thread(_current_cdm_secrets)
        try:
            wvds, prds = await asyncio.to_thread(_resolve_cdm_dirs)
            tested = await _engine(request).cdm.test_device(kind.lower(), name, wvds=wvds, prds=prds)
        except (EngineError, cdm.CdmError) as e:
            secrets = before_secrets | await asyncio.to_thread(_current_cdm_secrets)
            raise web.HTTPBadGateway(text=cdm.mask_diagnostic(str(e), secrets))
        raw = tested.to_dict()
        result = {k: raw.get(k) for k in ("ok", "revoked", "error", "keys")} | {
            "at": datetime.now(timezone.utc).isoformat()
        }
        if result["error"]:
            secrets = before_secrets | await asyncio.to_thread(_current_cdm_secrets)
            result["error"] = cdm.mask_diagnostic(str(result["error"]), secrets)
        await asyncio.to_thread(note_cdm_test, f"{kind}:{name}", result)
        return web.json_response(result)


async def cdm_reprovision(request):
    coord = _coordinator(request)
    body = await json_object(request)
    name = str(body.get("name") or "")
    with sonarr_sync.on_coordinator(coord):
        before_secrets = await asyncio.to_thread(_current_cdm_secrets)
        try:
            wvds, prds = await asyncio.to_thread(_resolve_cdm_dirs)
            done = await _engine(request).cdm.reprovision_playready(name, wvds=wvds, prds=prds)
        except (EngineError, cdm.CdmError) as e:
            secrets = before_secrets | await asyncio.to_thread(_current_cdm_secrets)
            raise web.HTTPBadRequest(text=cdm.mask_diagnostic(str(e), secrets))
        await asyncio.to_thread(
            note_cdm_test, f"PlayReady:{name}", None
        )  # a new certificate: its old test says nothing now
    return web.json_response({"backup": done.backup, "state": await _cdm_state_async(request)})


async def list_cdm(request):
    try:
        return web.json_response(await _cdm_state_async(request))
    except (EngineError, cdm.CdmError) as e:
        return web.json_response({"folder": None, "error": no_credentials(e)})


def _build_cdm_routes_payload(state: dict, services: list[str], *, include_map: bool = False) -> dict:
    devices = []
    for remote, group in ((False, state["devices"]), (True, state["remote"])):
        for device in group:
            name = device["name"]
            if (
                not device.get("routable", True)
                or not cdm.NAME.fullmatch(name)
                or name == cdm.NO_CDM
                or no_credentials(name) != name
            ):
                continue
            level = device.get("security_level", device.get("level", ""))
            if type(level) not in (int, str) or not re.fullmatch(r"(?:L[123]|SL\d{3,4}|\d{1,4})", str(level)):
                level = ""
            devices.append(
                {
                    "name": name,
                    "kind": device["kind"],
                    "system": device["kind"],
                    "remote": remote,
                    "level": level,
                }
            )
    result = {"devices": devices, "routes": state["routes"], "services": services}
    if include_map:
        result["map"] = state["map"]
        remote_usage: dict[str, list[list[str]]] = {}
        for device in state["remote"]:
            remote_usage.setdefault(device["name"], []).append(device["used_by"])
        result["used_by"] = {
            "remote": remote_usage,
            "local": {f"{d['kind']}:{int(d['folder'])}:{d['name']}": d["used_by"] for d in state["devices"]},
        }
    else:
        result["read_only"] = bool(state.get("read_only"))
    return result


def cdm_routes() -> dict:
    eng = sonarr_sync.current_coordinator().engine
    with cdm.ROUTE_LOCK:
        conf, wvds, prds = cdm_paths()
        snapshot = cdm.snapshot_config(conf)
    try:
        local_devices = eng.cdm.inventory(wvds=wvds, prds=prds)
    except EngineError:
        local_devices = scan_local_devices(wvds, prds, inspect=False)
    state, _ = cdm.state_from_snapshot(snapshot, wvds, prds, local_devices=local_devices)
    return cdm_routes_payload(state)


def cdm_routes_payload(state: dict, *, include_map: bool = False) -> dict:
    try:
        services = sorted(s["tag"] for s in sonarr_sync.current_coordinator().engine.catalogue.list_services().services)
    except EngineError:
        services = []
    return _build_cdm_routes_payload(state, services, include_map=include_map)


_DEFAULT_CDM_ROUTES = cdm_routes
_DEFAULT_CDM_ROUTES_PAYLOAD = cdm_routes_payload


async def _cdm_routes_payload_async(
    state: dict,
    *,
    request: web.Request | None = None,
    include_map: bool = False,
) -> dict:
    if cdm_routes_payload is not _DEFAULT_CDM_ROUTES_PAYLOAD:
        return await _run_ui_sync(cdm_routes_payload, state, include_map=include_map)
    try:
        services = sorted(s["tag"] for s in (await _engine(request).catalogue.list_services()).services)
    except EngineError:
        services = []
    return _build_cdm_routes_payload(state, services, include_map=include_map)


async def _cdm_routes_async(request: web.Request | None = None) -> dict:
    coord = _coordinator(request)
    if cdm_routes is not _DEFAULT_CDM_ROUTES or cdm_routes_payload is not _DEFAULT_CDM_ROUTES_PAYLOAD:
        with sonarr_sync.on_coordinator(coord):
            return await _run_ui_sync(cdm_routes)
    with sonarr_sync.on_coordinator(coord):
        _conf, wvds, prds, snapshot = await asyncio.to_thread(_snapshot_cdm_locked)
    eng = _engine(request)
    try:
        local_devices = await eng.cdm.inventory(wvds=wvds, prds=prds)
    except EngineError:
        local_devices = await asyncio.to_thread(scan_local_devices, wvds, prds, inspect=False)
    state, _ = await asyncio.to_thread(cdm.state_from_snapshot, snapshot, wvds, prds, local_devices=local_devices)
    return await _cdm_routes_payload_async(state, request=request)


async def list_cdm_routes(request):
    try:
        return web.json_response(await _cdm_routes_async(request))
    except (EngineError, cdm.CdmError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))


async def cdm_action(request):
    action = request.match_info["action"]
    try:
        body = await json_object(request)
    except web.HTTPRequestEntityTooLarge:
        if action != "add":
            raise
        raise web.HTTPRequestEntityTooLarge(cdm.MAX_SIZE, request.content_length or 0, text=cdm.TOO_LARGE) from None
    folder = body["folder"] if "folder" in body else None

    def mutate() -> tuple[tuple[cdm.CdmRoute, dict] | None, Path]:
        with cdm.ROUTE_LOCK:
            conf, wvds, prds = cdm_paths()
            if action in ("choose", "remote-save", "remote-delete", "route"):
                conf = _seed_writable_yaml(conf)
            before = None
            saved = None
            if action == "add":
                try:
                    content = base64.b64decode(str(body.get("data") or ""), validate=True)
                except ValueError:
                    raise cdm.CdmError("The file did not arrive whole: pick it again") from None
                cdm.add(conf, wvds, prds, str(body.get("filename") or ""), content)
            elif action == "delete":
                cdm.delete(
                    conf,
                    wvds,
                    prds,
                    str(body.get("name") or ""),
                    str(body.get("kind") or ""),
                    folder=folder,
                )
            elif action == "remote-save":
                before = cdm.remote_save(
                    conf,
                    body.get("form") or {},
                    str(body["was"]) if body.get("was") else None,
                )
            elif action == "remote-delete":
                before = cdm.remote_delete(conf, str(body.get("name") or ""))
            elif action == "route":
                route, before, state = cdm.save_route_state(
                    conf,
                    wvds,
                    prds,
                    body.get("service"),
                    preferred=body.get("preferred"),
                    no_cdm=body.get("no_cdm", False),
                    **{slot: body[slot] for slot in ("widevine", "playready") if slot in body},
                )
                saved = route, state
            else:
                device = body.get("device")
                before = cdm.choose(
                    conf,
                    wvds,
                    prds,
                    str(body.get("service") or ""),
                    str(device) if device else None,
                )
            if before is not None:
                try:
                    keep_downloader_yaml(before)
                except OSError as e:
                    print(
                        f"Could not keep downstream.yaml in its history: {no_credentials(e)}",
                        flush=True,
                    )
            return saved, conf

    try:
        saved, conf = await asyncio.to_thread(mutate)
        try:
            outcome = await _engine(request).system.reload(config_path=conf, reload_services=False, drain=False)
        except EngineError as exc:
            outcome = ReloadResult(applied=False, error=no_credentials(exc))
        reloaded = outcome.applied
        if not reloaded:
            reason = outcome.error or ", ".join(outcome.restart_required) or "unknown reason"
            print(f"In-process reload skipped or failed for {conf}: {no_credentials(reason)}", flush=True)
        needs_restart = not reloaded or outcome.needs_restart
        if action == "delete" and not folder:
            await asyncio.to_thread(note_cdm_test, f"{body.get('kind')}:{body.get('name')}", None)
        if saved is not None:
            saved_route, saved_state = saved
            routes = await _cdm_routes_payload_async(saved_state, request=request, include_map=True)
            return web.json_response(
                {**routes, "route": saved_route.to_dict(), **({"restart": True} if needs_restart else {})}
            )
    except (cdm.CdmError, EngineError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except OSError as e:
        raise web.HTTPBadGateway(
            text=f"Could not save Downloader's files ({no_credentials(e)}). Check that DownStream can write to Downloader's config and CDM folders, then try again."
        )
    state = await _cdm_state_async(request)
    return web.json_response({**state, **({"restart": True} if needs_restart else {})})


# ---- DownStream's own settings, backed up and restored from the page: the password again ----

BACKUP_KEYS = (
    "settings",
    "defaults",
    "service_defaults",
    "series",
    "movies",
    "notifications",
    "tmdb_countries",
    "hidden_series",
    "quality_ladders",
    "scoring_rules",
)
BEFORE_RESTORE = sonarr_sync.DATA / "config-before-restore.yaml"  # the settings a restore replaced, its owner only


def backup_problem(data) -> str | None:
    """Why this is no DownStream backup, or None: its sections of the right kinds, each series a service and a URL."""
    if not isinstance(data, dict) or not set(data) & set(BACKUP_KEYS):
        return "Not a DownStream backup: none of its sections (series, settings…) is in it"
    kinds = {
        "settings": dict,
        "defaults": dict,
        "service_defaults": dict,
        "series": dict,
        "movies": dict,
        "notifications": dict,
        "tmdb_countries": list,
        "hidden_series": list,
        "quality_ladders": list,
        "scoring_rules": list,
    }
    for key, kind in kinds.items():
        if data.get(key) is not None and not isinstance(data[key], kind):
            return f"Its {key} section is not in the format DownStream writes"
    for key, show in (data.get("series") or {}).items():
        if not re.fullmatch(r"[0-9]+", str(key)) or not isinstance(show, dict):  # not isdigit: it takes "²"
            return f"Its series entry {key!r} is not in the format DownStream writes"
    if len({int(k) for k in data.get("series") or {}}) != len(data.get("series") or {}):  # 71663 and '71663'
        return "It lists the same series twice"
    for key, film in (data.get("movies") or {}).items():
        if not re.fullmatch(r"[0-9]+", str(key)) or not isinstance(film, dict):
            return f"Its movies entry {key!r} is not in the format DownStream writes"
    if len({int(k) for k in data.get("movies") or {}}) != len(data.get("movies") or {}):
        return "It lists the same movie twice"
    settings = data.get("settings") or {}
    for (
        key,
        (low, high),
    ) in NUMBER_SETTINGS.items():  # a value a Save refuses would stop the app starting, or divide by zero
        value = settings.get(key)
        if value is None or value == "":  # absent or empty: the default, as load_settings reads it
            continue
        try:
            number = float(value)  # true and false too, as a Save reads them
        except OverflowError:  # an integer of hundreds of digits
            number = float("inf")
        except (TypeError, ValueError):
            number = float("nan")
        if number != number:  # not a number at all
            return f"Its {key} setting must be a number"
        if not low <= number <= high:
            return f"Its {key} setting must be between {low} and {high}"
        settings[key] = (
            int(number) if number.is_integer() else number
        )  # "50" from a hand-edited file: as a Save stores it
    return None


BACKUP_SECRET_SETTINGS = frozenset(
    {
        "sonarr_api_key",
        "radarr_api_key",
        "tmdb_api_key",
        "downloader_api_key",
        "backup_remote_user",
        "backup_remote_secret",
        "backup_passphrase",
        "after_download_url",
    }
)
BACKUP_SECRET_NOTIFICATIONS = ("targets", "urls", "discord_webhook")
_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:api[_-]?key|apikey|token|access_token|secret|password|pass|auth|sig|signature|session|cookie)=)[^&#\s]+",
    re.IGNORECASE,
)
_URL_USERINFO_STRIP_RE = re.compile(r"(https?|socks5h?|socks4a?|socks|controld)://[^\s/]*@", re.IGNORECASE)


def _strip_backup_secret_str(value: str) -> str:
    cleaned = _URL_USERINFO_STRIP_RE.sub(r"\1://", value)
    cleaned = _SENSITIVE_QUERY_RE.sub(r"\1", cleaned)
    return cleaned


def _sanitize_backup_tree(obj):
    if isinstance(obj, str):
        return _strip_backup_secret_str(obj)
    if isinstance(obj, list):
        return [_sanitize_backup_tree(item) for item in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if str(k).lower() in ("api_key", "password", "secret", "token", "credential", "credentials", "passphrase"):
                continue
            out[k] = _sanitize_backup_tree(v)
        return out
    return obj


def redact_backup_config(config: dict) -> dict:
    """Return a portable, secret-free copy of config containing only BACKUP_KEYS."""
    from downstream.migration import strip_legacy_web_keys

    portable = strip_legacy_web_keys({k: copy.deepcopy(config[k]) for k in BACKUP_KEYS if k in config})
    settings = portable.get("settings")
    if isinstance(settings, dict):
        for key in BACKUP_SECRET_SETTINGS:
            settings.pop(key, None)
        if isinstance(settings.get("backup_remote_url"), str):
            settings["backup_remote_url"] = _strip_backup_secret_str(settings["backup_remote_url"])
        if isinstance(settings.get("sonarrs"), list):
            settings["sonarrs"] = [
                {k: v for k, v in entry.items() if k != "api_key"} if isinstance(entry, dict) else entry
                for entry in settings["sonarrs"]
            ]
        if isinstance(settings.get("workers"), list):
            settings["workers"] = [
                {k: v for k, v in entry.items() if k != "api_key"} if isinstance(entry, dict) else entry
                for entry in settings["workers"]
            ]
    notifications = portable.get("notifications")
    if isinstance(notifications, dict):
        for key in BACKUP_SECRET_NOTIFICATIONS:
            notifications.pop(key, None)
    for section in ("defaults", "service_defaults", "series", "movies"):
        if section in portable:
            portable[section] = _sanitize_backup_tree(portable[section])
    return portable


def _restore_option_secrets(new_opts, old_opts):
    if not isinstance(new_opts, dict) or not isinstance(old_opts, dict):
        return new_opts
    merged = dict(new_opts)
    for k, v in merged.items():
        old_v = old_opts.get(k)
        if isinstance(v, str) and isinstance(old_v, str) and "@" in old_v and "@" not in v:
            if _strip_backup_secret_str(old_v) == v:
                merged[k] = old_v
    return merged


def _restore_nested_option_secrets(target: dict, prev: dict) -> None:
    if not isinstance(target, dict) or not isinstance(prev, dict):
        return
    for opt_key in ("options", "service_options"):
        if opt_key in target and opt_key in prev:
            target[opt_key] = _restore_option_secrets(target[opt_key], prev[opt_key])


def _same_url(new_url: object, old_url: object) -> bool:
    n = str(new_url or "").strip().rstrip("/")
    o = str(old_url or "").strip().rstrip("/")
    return (not n) or (n == o)


def _merge_preserved_secrets(restored: dict, existing: dict) -> dict:
    """Merge local non-exported credentials from existing config when omitted by a redacted backup.

    URL-bound secrets (sonarr_api_key, backup_remote_*, extra sonarrs[*].api_key) are ONLY
    preserved when the restored URL still matches the existing URL — never carried to a new host.
    """
    merged = copy.deepcopy(restored)
    old_settings = existing.get("settings") if isinstance(existing.get("settings"), dict) else {}
    new_settings = merged.get("settings") if isinstance(merged.get("settings"), dict) else {}
    merged["settings"] = new_settings
    url_bound: dict[str, tuple[str, ...]] = {
        "sonarr_url": ("sonarr_api_key",),
        "radarr_url": ("radarr_api_key",),
        "backup_remote_url": ("backup_remote_user", "backup_remote_secret", "backup_passphrase"),
    }
    bound_keys = {k for keys in url_bound.values() for k in keys}
    for key in BACKUP_SECRET_SETTINGS - bound_keys:
        if not new_settings.get(key) and old_settings.get(key):
            new_settings[key] = old_settings[key]
    for url_key, secret_keys in url_bound.items():
        old_u = old_settings.get(url_key)
        compare_old = (
            _strip_backup_secret_str(old_u) if url_key == "backup_remote_url" and isinstance(old_u, str) else old_u
        )
        if _same_url(new_settings.get(url_key), compare_old):
            for key in secret_keys:
                if not new_settings.get(key) and old_settings.get(key):
                    new_settings[key] = old_settings[key]
            if (
                url_key == "backup_remote_url"
                and isinstance(new_settings.get(url_key), str)
                and isinstance(old_u, str)
                and compare_old == new_settings[url_key]
            ):
                new_settings[url_key] = old_u

    old_sonarrs = old_settings.get("sonarrs") or []
    by_url = {
        str(s.get("url") or "").strip().rstrip("/"): s for s in old_sonarrs if isinstance(s, dict) and s.get("url")
    }
    for entry in new_settings.get("sonarrs") or []:
        if isinstance(entry, dict) and not entry.get("api_key"):
            entry_url = str(entry.get("url") or "").strip().rstrip("/")
            prev = by_url.get(entry_url)
            if prev and prev.get("api_key"):
                entry["api_key"] = prev["api_key"]

    old_workers = {
        str(w.get("name") or "").strip(): w
        for w in (old_settings.get("workers") or [])
        if isinstance(w, dict) and str(w.get("name") or "").strip()
    }
    for entry in new_settings.get("workers") or []:
        if isinstance(entry, dict) and not entry.get("api_key"):
            wname = str(entry.get("name") or "").strip()
            prev = old_workers.get(wname)
            if prev and prev.get("api_key") and _same_url(entry.get("url"), prev.get("url")):
                entry["api_key"] = prev["api_key"]

    old_notif = existing.get("notifications") if isinstance(existing.get("notifications"), dict) else {}
    new_notif = merged.get("notifications") if isinstance(merged.get("notifications"), dict) else {}
    merged["notifications"] = new_notif
    for key in BACKUP_SECRET_NOTIFICATIONS:
        if key not in new_notif and old_notif.get(key):
            new_notif[key] = copy.deepcopy(old_notif[key])
    merged["defaults"] = _restore_option_secrets(merged.get("defaults"), existing.get("defaults"))
    old_sd = existing.get("service_defaults") or {}
    for tag, entry in (merged.get("service_defaults") or {}).items():
        if isinstance(entry, dict) and isinstance(old_sd.get(tag), dict):
            _restore_nested_option_secrets(entry, old_sd[tag])
    old_series = existing.get("series") or {}
    for tvdb, show in (merged.get("series") or {}).items():
        prev_show = old_series.get(tvdb) or old_series.get(str(tvdb))
        if isinstance(show, dict) and isinstance(prev_show, dict):
            _restore_nested_option_secrets(show, prev_show)
            if isinstance(show.get("fallback"), dict) and isinstance(prev_show.get("fallback"), dict):
                _restore_nested_option_secrets(show["fallback"], prev_show["fallback"])
            if isinstance(show.get("sources"), list) and isinstance(prev_show.get("sources"), list):
                prev_by_pair = {
                    (str(s.get("service") or "").strip(), str(s.get("title") or "").strip()): s
                    for s in prev_show["sources"]
                    if isinstance(s, dict)
                }
                for src in show["sources"]:
                    if not isinstance(src, dict):
                        continue
                    pair = (str(src.get("service") or "").strip(), str(src.get("title") or "").strip())
                    if prev_src := prev_by_pair.get(pair):
                        _restore_nested_option_secrets(src, prev_src)
            if isinstance(show.get("sonarrs"), dict) and isinstance(prev_show.get("sonarrs"), dict):
                for sname, s_entry in show["sonarrs"].items():
                    if isinstance(s_entry, dict) and isinstance(prev_show["sonarrs"].get(sname), dict):
                        _restore_nested_option_secrets(s_entry, prev_show["sonarrs"][sname])
    old_movies = existing.get("movies") or {}
    for tmdb, film in (merged.get("movies") or {}).items():
        prev_film = old_movies.get(tmdb) or old_movies.get(str(tmdb))
        if isinstance(film, dict) and isinstance(prev_film, dict):
            _restore_nested_option_secrets(film, prev_film)
    return merged


def _rollback_snapshot_text(config: dict) -> str:
    """Private local pre-restore snapshot (0600 in DATA): preserves integration credentials for rollback, excludes auth."""
    return yaml.safe_dump(
        {k: config[k] for k in BACKUP_KEYS if k in config},
        allow_unicode=True,
        sort_keys=False,
    )


def backup_text(config: dict) -> str:
    """Portable settings YAML for manual, scheduled, and offsite backups: all secrets redacted."""
    return yaml.safe_dump(
        redact_backup_config(config),
        allow_unicode=True,
        sort_keys=False,
    )


async def backup(request):
    """Portable settings YAML with all credentials/secrets redacted: asked for with the password."""
    coord = _coordinator(request)
    await reauth(request, str((await json_object(request)).get("password") or ""))
    with sonarr_sync.on_coordinator(coord):
        return web.json_response(
            {
                "name": f"downstream-{datetime.now(coord.local_timezone()):%Y-%m-%d}.yaml",
                "text": backup_text(read_config()),
            }
        )


def backup_data(text: str, passphrase: str = "") -> dict:
    """A backup's text, read and checked; an encrypted one opened with the passphrase given, else the saved one."""
    from downstream.migration import strip_legacy_web_keys

    if offsite.is_encrypted(text):
        passphrase = passphrase or sonarr_sync.current_coordinator().settings().get("backup_passphrase") or ""
        if not passphrase:
            raise web.HTTPBadRequest(text="This backup is encrypted: type its passphrase")
        try:
            text = offsite.decrypt(text, passphrase)
        except ValueError as e:
            raise web.HTTPBadRequest(text=f"{e}: type the passphrase it was sent with") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise web.HTTPBadRequest(text="Not a DownStream backup: the file is not valid YAML") from None
    if problem := backup_problem(data):
        raise web.HTTPBadRequest(text=problem)
    try:
        _freeze_value(data, strict=True)
    except ValueError:
        raise web.HTTPBadRequest(text="Not a DownStream backup: cyclic YAML references are not allowed") from None
    data = strip_legacy_web_keys({k: data[k] for k in BACKUP_KEYS if k in data})
    # series by number, as the sync looks them up: a hand-edited '71663' is the same series (backup_problem checked them)
    for section in ("series", "movies"):
        if data.get(section) is not None:
            data[section] = {int(k): v for k, v in data[section].items()}
    # Validate a temporary copy; redacted backups omit secrets (extra Sonarr api_key, offsite passphrase),
    # so seed validation-only placeholders where redacted without mutating the returned dict.
    validation = {
        "settings": {},
        "auth": {},
        "defaults": {},
        "service_defaults": {},
        "series": {},
        "notifications": {},
        "hidden_series": [],
        **{k: copy.deepcopy(v) for k, v in data.items() if v is not None},
        "quality_ladders": sonarr_sync.ladders(data),
    }
    st = validation["settings"]
    st = {k: v for k, v in st.items() if not (k in NUMBER_SETTINGS and v in ("", None))}
    if st.get("backup_remote") and not st.get("backup_passphrase"):
        st["backup_remote"] = ""
    if isinstance(st.get("sonarrs"), list):
        st["sonarrs"] = [
            {**s, "api_key": s.get("api_key") or "__redacted__"} if isinstance(s, dict) else s for s in st["sonarrs"]
        ]
    validation["settings"] = st
    checked_config(copy.deepcopy(validation), validation, None)
    return data


async def restore(request):
    """A backup in place of the settings, keeping password, session, and excluded local secrets intact."""
    coord = _coordinator(request)
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    # Parse and validate backup YAML off the event loop BEFORE acquiring config lock (never hold a threading.Lock across await).
    with sonarr_sync.on_coordinator(coord):
        data = await asyncio.to_thread(backup_data, str(body.get("text") or ""), str(body.get("passphrase") or ""))

    def _apply_restore() -> None:
        with coord.config_store.lock:  # a sync's write in between would put the old settings back
            current = read_config()
            merged = _merge_preserved_secrets(data, current)
            write_atomic(coord.data_path("config-before-restore.yaml"), _rollback_snapshot_text(current), PRIVATE)
            write_config(
                {
                    **{k: merged[k] for k in BACKUP_KEYS if merged.get(k) is not None},
                    "auth": current["auth"],
                }
            )

    with sonarr_sync.on_coordinator(coord):
        await asyncio.to_thread(_apply_restore)
    return web.json_response({"series": len(data.get("series") or {})})


# Automatic backups (#15): the same file as Download a backup, written in the data folder every so many days, the
# newest kept. Listed in Account with a Download behind the password, and offered by the setup of a new install.
BACKUPS_DIR = sonarr_sync.DATA / "backups"
BACKUP_NAME = re.compile(r"downstream-\d{4}-\d{2}-\d{2}-\d{4}\.yaml")


def _backup_entries(folder: Path) -> list[tuple[Path, os.stat_result]]:
    try:
        scan = os.scandir(folder)
    except (FileNotFoundError, NotADirectoryError):
        return []
    with scan:
        found = [(Path(entry.path), entry.stat()) for entry in scan if BACKUP_NAME.fullmatch(entry.name)]
    return sorted(found, key=lambda item: item[1].st_mtime, reverse=True)


def saved_backups() -> list[Path]:
    """The automatic backups, newest first."""
    return [path for path, _ in _backup_entries(sonarr_sync.current_coordinator().data_path("backups"))]


_SAVED_BACKUPS_IMPL = saved_backups


def make_backup(now: datetime | None = None) -> Path | None:
    """A backup once the newest is backup_every_days old (0: never), then only the newest backup_keep kept. No
    password: the server writes its own file, its owner only."""
    coord = sonarr_sync.current_coordinator()
    settings = coord.settings()
    every = float(settings.get("backup_every_days") or 0)
    if not every or not read_config()["auth"].get("password"):  # nothing to keep before the setup
        return None
    now = now or datetime.now(coord.local_timezone())
    saved = saved_backups()
    if saved and now.timestamp() - saved[0].stat().st_mtime < every * 86400 - 600:  # slack for the hourly check
        return None
    backups_dir = coord.data_path("backups")
    backups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = backups_dir / f"downstream-{now:%Y-%m-%d-%H%M}.yaml"
    write_atomic(path, backup_text(read_config()), PRIVATE)
    for old in saved_backups()[max(1, int(settings.get("backup_keep") or 14)) :]:
        old.unlink(missing_ok=True)
    return path


def _optional_stamp(path: Path) -> tuple:
    try:
        return file_stamp(path)
    except FileNotFoundError:
        return ()


def backups_info() -> dict:
    """What Account lists: names, times and sizes only (the files hold secrets: the password opens them)."""
    coord = sonarr_sync.current_coordinator()
    folder = coord.data_path("backups")
    offsite = coord.data_path("backup_offsite.json")
    folder_stamp = _optional_stamp(folder)
    try:
        key = (folder, folder_stamp, _optional_stamp(offsite))
    except OSError:
        key = None  # As with read_json below, an unreadable offsite report leaves local backups available.
    if saved_backups is _SAVED_BACKUPS_IMPL:
        cached = coord._backups_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        entries = _backup_entries(folder)
    else:
        entries = [(path, path.stat()) for path in saved_backups()]
    saved = [
        {"name": p.name, "at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(), "size": st.st_size}
        for p, st in entries
    ]
    result = {
        "count": len(saved),
        "folder": str(folder),
        "latest": saved[0]["at"] if saved else None,
        "saved": saved,
        "offsite": read_json(offsite, {}),
    }
    if key is not None and saved_backups is _SAVED_BACKUPS_IMPL:
        coord._backups_cache = (key, result)
    return result


OFFSITE_FILE = sonarr_sync.DATA / "backup_offsite.json"  # the last backup sent away: {"at", "ok", "name" or "error"}


def send_offsite(name: str, text: str) -> dict:
    """A backup sent, encrypted, where Settings say; how it went kept for Account, and a failure notified."""
    coord = sonarr_sync.current_coordinator()
    settings = coord.settings()
    try:
        sent = {"ok": True, "name": offsite.send(settings, name, text)}
    except (requests.RequestException, ValueError, KeyError) as e:
        sent = {"ok": False, "error": no_credentials(e)}
        sonarr_sync.notify(
            read_config()["notifications"],
            "error",
            "Remote backup failed",
            sent["error"],
        )
    sent["at"] = datetime.now(timezone.utc).isoformat()
    write_atomic(coord.data_path("backup_offsite.json"), json.dumps(sent))
    return sent


async def backup_offsite(request):
    """Where backups are sent, saved with the password (they hold every key: a session alone must not send them to
    another place), then a backup sent there at once to test it."""
    coord = _coordinator(request)
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))

    def _save_offsite() -> dict:
        with coord.config_store.lock:
            config = read_config()
            config["settings"] = {
                **config["settings"],
                **check_offsite(body.get("settings") or {}, coord.config_store.load_settings(config)),
            }
            write_config(config)
            return config

    with sonarr_sync.on_coordinator(coord):
        config = await asyncio.to_thread(_save_offsite)
        sent = {}
        if config["settings"]["backup_remote"]:
            name = f"downstream-{datetime.now(coord.local_timezone()):%Y-%m-%d-%H%M}.yaml"
            sent = await asyncio.to_thread(lambda: send_offsite(name, backup_text(config)))
        return web.json_response(
            {"sent": sent, "settings": public_config(await asyncio.to_thread(read_config))["settings"]}
        )


def saved_backup(name: str) -> Path:
    """One of the automatic backups, by its name only: never a path."""
    path = sonarr_sync.current_coordinator().data_path("backups") / name
    if not BACKUP_NAME.fullmatch(name) or not path.is_file():
        raise web.HTTPNotFound(text=f"No backup named {name}. Reload the page to refresh the backup list.")
    return path


async def backup_download(request):
    """A saved backup's file, as Download a backup gives it: asked for with the password."""
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    name = str(body.get("name") or "")

    def _read_backup_file() -> tuple[str, str]:
        path = saved_backup(name)
        return path.name, path.read_text(encoding="utf8")

    backup_name, backup_content = await asyncio.to_thread(_read_backup_file)
    return web.json_response({"name": backup_name, "text": backup_content})


def _send_backup_offsite(backup_path: Path) -> dict:
    return send_offsite(backup_path.name, backup_path.read_text(encoding="utf8"))


async def watch_backups():
    """Every hour: a backup when one is due."""
    while True:
        try:
            if path := await asyncio.to_thread(make_backup):
                print(f"Backup: {path.name}", flush=True)
                if sonarr_sync.SETTINGS.get("backup_remote"):
                    await asyncio.to_thread(_send_backup_offsite, path)
        except Exception as e:
            print(f"Backup: {no_credentials(e)}", flush=True)
        await asyncio.sleep(3600)


# ---- downstream.yaml, edited from the page: the password again, a check, the versions before ----

CONFIG_HISTORY = sonarr_sync.DATA / "downloader-yaml-history"  # the file before each save, its owner only
CONFIG_KEEP = 10
VERSION_ID = re.compile(r"\d{8}-\d{6}-\d{6}")


async def reauth(request, password: str) -> None:
    """The password asked again before showing or changing a file full of secrets; login's limit applies."""
    if not await password_try(request, password):
        raise web.HTTPForbidden(text="Wrong password")  # not 401: the page reads that as a lost session


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode("utf8")).hexdigest()[:16]


def config_versions() -> list[dict]:
    return [
        {
            "id": p.stem,
            "at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(),
            "size": p.stat().st_size,
        }
        for p in sorted(CONFIG_HISTORY.glob("*.yaml"), reverse=True)
    ]


def yaml_problem(text: str) -> str | None:
    """Why this is no downstream.yaml, or None."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f", line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        return f"Not valid YAML{where}: {getattr(e, 'problem', None) or e}"
    if data is not None and not isinstance(data, dict):
        return "downstream.yaml must hold settings (key: value), not a list or a single value"
    return None


def keep_downloader_yaml(old: str) -> None:
    """downstream.yaml as it was before a change, in the editor's history."""
    stamp_format = "%Y%m%d-%H%M%S-%f"
    stamp = datetime.now(timezone.utc).strftime(stamp_format)
    latest = max(
        (p.stem for p in CONFIG_HISTORY.glob("*.yaml") if VERSION_ID.fullmatch(p.stem)),
        default="",
    )
    if latest >= stamp:
        stamp = (datetime.strptime(latest, stamp_format) + timedelta(microseconds=1)).strftime(stamp_format)
    write_atomic(CONFIG_HISTORY / f"{stamp}.yaml", old, PRIVATE)
    for extra in sorted(CONFIG_HISTORY.glob("*.yaml"), reverse=True)[CONFIG_KEEP:]:
        extra.unlink(missing_ok=True)


def _write_downloader_yaml_file(path: Path, old: str, new: str) -> tuple[Path, bool]:
    """Keep the file as it was, then write the new one (non-destructively migrating legacy engine YAML)."""
    write_path = _writable_downloader_yaml(path)
    keep_downloader_yaml(old)
    write_path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(write_path, new)
    return write_path, bool(yaml_problem(old))  # saving over a broken file is how it gets fixed


def _build_yaml_save_response(
    write_path: Path,
    new: str,
    outcome: ReloadResult,
    *,
    broken_before: bool,
) -> dict:
    reloaded = outcome.applied
    if not reloaded:
        reason = outcome.error or ", ".join(outcome.restart_required) or "unknown reason"
        print(f"In-process reload skipped or failed for {write_path}: {no_credentials(reason)}", flush=True)
    payload: dict = {
        "saved": True,
        "base": fingerprint(new),
        "versions": config_versions(),
        "reloaded": reloaded,
        "restart": bool(broken_before) or not reloaded or outcome.needs_restart,
    }
    if outcome.error:
        payload["reload_error"] = no_credentials(outcome.error)
    return payload


async def _reload_config_async(eng: Engine, config_path: Path) -> ReloadResult:
    try:
        return await eng.system.reload(config_path=config_path, reload_services=False, drain=False)
    except EngineError as exc:
        return ReloadResult(applied=False, error=no_credentials(exc))


def _reload_config_sync(eng: Engine, config_path: Path) -> ReloadResult:
    """Invoke ``Engine.system.reload(config_path=..., reload_services=False, drain=False)`` from sync callers."""
    coro = _reload_config_async(eng, config_path)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def save_downloader_yaml(path: Path, old: str, new: str, *, engine: Engine | None = None) -> dict:
    """Keep the file as it was, write the new one, and reload through ``Engine.system``."""
    write_path, broken_before = _write_downloader_yaml_file(path, old, new)
    eng = engine if engine is not None else sonarr_sync.async_engine()
    outcome = _reload_config_sync(eng, write_path)
    return _build_yaml_save_response(write_path, new, outcome, broken_before=broken_before)


DOWNLOADER_SETTINGS_SCALARS: dict[str, tuple[str, object]] = {
    "tag": ("str", ""),
    "tag_group_name": ("bool", True),
    "tag_imdb_tmdb": ("bool", True),
    "decryption": ("str", "shaka"),
    "decrypt_segments": ("bool", False),
    "merge_segments": ("bool", False),
    "verify_keys_before_download": ("bool", False),
    "continue_downloads": ("bool", False),
    "existing_file_policy": ("str", "replace"),
    "tvdb_order": ("str", ""),
    "title_cache_enabled": ("bool", True),
    "title_cache_time": ("int", 1800),
    "debug": ("bool", False),
    "debug_keys": ("bool", False),
    "debug_requests": ("bool", False),
    "update_checks": ("bool", True),
}
DOWNLOADER_SERVE_INTS: dict[str, tuple[int, int, int]] = {
    "max_concurrent_downloads": (1, 16, 2),
    "job_retention_hours": (1, 720, 24),
    "history_limit": (10, 5000, 100),
}


def _read_downloader_settings(path: Path) -> dict:
    if not path.is_file():
        return {"exists": False, "read_only": True, "settings": {}, "serve": {}, "advanced": []}
    text = cdm.regular(path).read_text(encoding="utf8")
    if problem := yaml_problem(text):
        return {"exists": True, "read_only": True, "error": problem, "settings": {}, "serve": {}, "advanced": []}
    raw = yaml.safe_load(text) or {}
    if not isinstance(raw, dict):
        return {"exists": True, "read_only": True, "settings": {}, "serve": {}, "advanced": []}
    out: dict[str, object] = {}
    advanced: list[str] = []
    for key, (kind, default) in DOWNLOADER_SETTINGS_SCALARS.items():
        val = raw.get(key, default)
        if key == "decryption" and isinstance(val, dict):
            advanced.append("decryption")
            out[key] = ""
        elif kind == "bool":
            out[key] = bool(val)
        elif kind == "int":
            out[key] = int(val) if isinstance(val, int) and not isinstance(val, bool) else default
        else:
            out[key] = "" if val is None else str(val)
    raw_serve = raw.get("serve") if isinstance(raw.get("serve"), dict) else {}
    serve_out: dict[str, int] = {}
    for key, (_, _, default) in DOWNLOADER_SERVE_INTS.items():
        val = raw_serve.get(key, default)
        serve_out[key] = int(val) if isinstance(val, int) and not isinstance(val, bool) else default
    return {
        "exists": True,
        "read_only": False,
        "path": str(path),
        "base": fingerprint(text),
        "settings": out,
        "serve": serve_out,
        "advanced": advanced,
    }


async def downloader_settings(request):
    try:
        path = (await asyncio.to_thread(cdm_paths))[0]
    except (yaml.YAMLError, cdm.BrokenYaml):
        raw_dir = sonarr_sync.SETTINGS.get("downloader_config_dir")
        path = _configured_downloader_yaml(str(raw_dir)) if raw_dir else _engine(request).system.paths().config
    except (EngineError, cdm.CdmError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))

    if request.method == "GET":
        try:
            return web.json_response(await asyncio.to_thread(_read_downloader_settings, path))
        except cdm.CdmError as e:
            raise web.HTTPBadRequest(text=no_credentials(e))

    body = await json_object(request)
    edits = body.get("settings") if isinstance(body.get("settings"), dict) else {}
    serve_edits = body.get("serve") if isinstance(body.get("serve"), dict) else {}

    def apply_settings() -> tuple[Path, str, bool] | None:
        from io import StringIO

        from ruamel.yaml import YAML

        with cdm.ROUTE_LOCK:
            if not path.is_file():
                raise web.HTTPNotFound(text=f"No downstream.yaml in {path.parent}")
            old_text = cdm.regular(path).read_text(encoding="utf8")
            if body.get("base") and body["base"] != fingerprint(old_text):
                raise web.HTTPConflict(
                    text="downstream.yaml changed since you opened Downloader: reload the page and try again"
                )
            if problem := yaml_problem(old_text):
                raise web.HTTPBadRequest(text=problem)
            rt = YAML(typ="rt")
            rt.preserve_quotes = True
            rt.allow_unicode = True
            doc = rt.load(old_text)
            if not isinstance(doc, dict):
                raise web.HTTPBadRequest(text="downstream.yaml must hold settings (key: value)")
            for key, raw_val in edits.items():
                if key not in DOWNLOADER_SETTINGS_SCALARS:
                    continue
                if key == "decryption" and isinstance(doc.get("decryption"), dict):
                    continue  # advanced per-service decryption map stays read-only
                kind, default = DOWNLOADER_SETTINGS_SCALARS[key]
                if kind == "bool":
                    doc[key] = bool(raw_val)
                elif kind == "int":
                    try:
                        val = int(raw_val)
                    except (TypeError, ValueError):
                        raise web.HTTPBadRequest(text=f"{key} must be a whole number") from None
                    if val < 0:
                        raise web.HTTPBadRequest(text=f"{key} cannot be negative")
                    doc[key] = val
                else:
                    sval = str(raw_val or "").strip()
                    if key == "decryption" and sval not in ("shaka", "mp4decrypt"):
                        raise web.HTTPBadRequest(text="decryption must be shaka or mp4decrypt")
                    if key == "existing_file_policy" and sval not in ("replace", "skip", "keep_both"):
                        raise web.HTTPBadRequest(text="existing_file_policy must be replace, skip, or keep_both")
                    if key == "tvdb_order" and sval not in ("", "official", "dvd", "absolute", "alternate", "regional"):
                        raise web.HTTPBadRequest(text=f"Unknown tvdb_order {sval!r}")
                    doc[key] = _yaml11_safe_str(sval)
            if serve_edits:
                serve_map = doc.get("serve") if isinstance(doc.get("serve"), dict) else {}
                serve_changed = False
                for key, raw_val in serve_edits.items():
                    if key not in DOWNLOADER_SERVE_INTS:
                        continue
                    low, high, default = DOWNLOADER_SERVE_INTS[key]
                    try:
                        val = int(raw_val)
                    except (TypeError, ValueError):
                        raise web.HTTPBadRequest(text=f"serve.{key} must be a whole number") from None
                    if not low <= val <= high:
                        raise web.HTTPBadRequest(text=f"serve.{key} must be between {low} and {high}")
                    if key not in serve_map and val == default:
                        continue
                    serve_map[key] = val
                    serve_changed = True
                if serve_changed and not isinstance(doc.get("serve"), dict):
                    doc["serve"] = serve_map
            buf = StringIO()
            rt.dump(doc, buf)
            new_text = buf.getvalue()
            if new_text == old_text:
                return None
            write_path, broken_before = _write_downloader_yaml_file(path, old_text, new_text)
            return write_path, new_text, broken_before

    written = await asyncio.to_thread(apply_settings)
    if written is not None:
        write_path, new_text, broken_before = written
        outcome = await _reload_config_async(_engine(request), write_path)
        res = _build_yaml_save_response(write_path, new_text, outcome, broken_before=broken_before)
        read_path = write_path
    else:
        res = {"saved": False, "restart": False}
        read_path = path
    return web.json_response({**(await asyncio.to_thread(_read_downloader_settings, read_path)), **res})


async def downloader_yaml(request):
    action = request.match_info["action"]
    body = await json_object(request)
    await reauth(request, str(body.get("password") or ""))
    try:
        path = (await asyncio.to_thread(cdm_paths))[0]
    except (
        yaml.YAMLError,
        cdm.BrokenYaml,
    ):  # the folders are read from the file: a syntax error is what the editor is there to fix
        raw_dir = sonarr_sync.SETTINGS.get("downloader_config_dir")
        path = _configured_downloader_yaml(str(raw_dir)) if raw_dir else _engine(request).system.paths().config
    except (EngineError, cdm.CdmError) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    if action in ("open", "version"):
        if not path.exists():
            raise web.HTTPNotFound(text=f"No downstream.yaml in {path.parent}")
        try:
            cdm.regular(path)
        except cdm.CdmError as e:
            raise web.HTTPBadRequest(text=no_credentials(e))
    if action == "open":
        text = await asyncio.to_thread(path.read_text, encoding="utf8")
        return web.json_response(
            {
                "text": text,
                "base": fingerprint(text),
                "path": str(path),
                "versions": config_versions(),
            }
        )
    if action == "version":
        version = str(body.get("id") or "")
        if not VERSION_ID.fullmatch(version) or not (CONFIG_HISTORY / f"{version}.yaml").exists():
            raise web.HTTPNotFound(
                text="That saved version is no longer available. Reopen downstream.yaml to refresh the list."
            )
        return web.json_response({"text": (CONFIG_HISTORY / f"{version}.yaml").read_text(encoding="utf8")})
    new = str(body.get("text") or "")
    if len(new) > 1_000_000:
        raise web.HTTPBadRequest(text="That is too large for downstream.yaml")

    def save() -> tuple[Path, bool] | dict:
        with cdm.ROUTE_LOCK:
            conflict = (
                "downstream.yaml changed since you opened it (Services › Devices writes to it too): open it again"
            )
            try:
                text = cdm.regular(path).read_text(encoding="utf8")
            except cdm.CdmError as e:
                raise web.HTTPBadRequest(text=no_credentials(e)) from e
            except FileNotFoundError as e:
                raise web.HTTPNotFound(text=f"No downstream.yaml in {path.parent}") from e
            if body.get("base") != fingerprint(text):
                raise web.HTTPConflict(text=conflict)
            if problem := yaml_problem(new):
                raise web.HTTPBadRequest(text=problem)
            if new != text:
                return _write_downloader_yaml_file(path, text, new)
            return {
                "saved": False,
                "base": fingerprint(text),
                "versions": config_versions(),
                "restart": False,
            }

    saved_file = await asyncio.to_thread(save)
    if isinstance(saved_file, dict):
        return web.json_response(saved_file)
    write_path, broken_before = saved_file
    outcome = await _reload_config_async(_engine(request), write_path)
    return web.json_response(_build_yaml_save_response(write_path, new, outcome, broken_before=broken_before))


async def allow_proxies(_):
    """Embedded Engine always has proxy permission; kept for API backwards compatibility."""
    raise web.HTTPBadRequest(
        text="Local Downloader already has proxy permission. This action is only needed for a remote Downloader server."
    )


MAINTENANCE = {
    "clear-cache",
    "clear-temp",
    "refresh-services",
    "clear-finished",
}  # serve's own maintenance actions


async def downloader_maintenance(request):
    action = request.match_info["action"]
    if action not in MAINTENANCE:
        raise web.HTTPNotFound(text="Unknown maintenance action. Reload the page and try again.")
    eng = _engine(request)
    try:
        if action == "clear-finished":
            result: dict = {"cleared": await eng.jobs.clear_finished()}
        elif action == "clear-cache":
            result = (await eng.system.clear_cache()).to_dict()
        elif action == "clear-temp":
            result = (await eng.system.clear_temp()).to_dict()
        else:
            result = (await eng.catalogue.refresh_services()).to_dict()
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    if action == "clear-cache":
        await asyncio.to_thread(sonarr_sync.record_authentication_clear)
        clear_unwritable_cache()
    elif action == "clear-temp":
        clear_unwritable_cache()
    return web.json_response(result)


def cache_folder() -> Path:
    coord = sonarr_sync.current_coordinator()
    settings = coord.settings()
    if settings.get("cache_dir"):
        return Path(settings["cache_dir"])
    return coord.engine.system.paths().cache


def _delete_service_cache_dir(tag: str, base_folder: Path | None = None) -> int:
    folder = (base_folder if base_folder is not None else cache_folder()) / tag
    freed, deleting, done = 0, False, False
    try:
        for item in folder.iterdir() if folder.is_dir() else []:
            if item.is_dir() and not item.is_symlink():
                freed += sum(f.stat().st_size for f in item.rglob("*") if f.is_file())
                deleting = True
                shutil.rmtree(item)
            else:
                freed += item.lstat().st_size
                deleting = True
                item.unlink()
        done = True
    finally:  # even a part deleted is no longer evidence of a sign-in; nothing deleted leaves it as it was
        if done or deleting:
            sonarr_sync.record_authentication_clear(tag)
    return freed


def clear_service_cache(tag: str) -> int:
    """Empty one service's folder of Downloader's cache (its logins, tokens and sessions): the bytes freed."""
    eng = sonarr_sync.current_coordinator().engine
    services = {s["tag"]: s for s in eng.catalogue.list_services().services}
    if tag not in services:
        raise web.HTTPNotFound(text="Unknown service. Reload the page or check Services.")
    if any(j.get("service") == tag and j.get("status") in ("queued", "downloading") for j in eng.jobs.list()):
        raise web.HTTPConflict(
            text=f"{sonarr_sync.service_name(services[tag])} is downloading: clear its cache once it is done"
        )
    return _delete_service_cache_dir(tag)


_DEFAULT_CLEAR_SERVICE_CACHE = clear_service_cache
_DEFAULT_CACHE_FOLDER = cache_folder


async def _clear_service_cache_async(tag: str, request: web.Request) -> int:
    coord = _coordinator(request)
    if clear_service_cache is not _DEFAULT_CLEAR_SERVICE_CACHE:
        with sonarr_sync.on_coordinator(coord):
            return await _run_ui_sync(clear_service_cache, tag)
    eng = _engine(request)
    services = {s["tag"]: s for s in (await eng.catalogue.list_services()).services}
    if tag not in services:
        raise web.HTTPNotFound(text="Unknown service. Reload the page or check Services.")
    if any(j.get("service") == tag and j.get("status") in ("queued", "downloading") for j in await eng.jobs.list()):
        raise web.HTTPConflict(
            text=f"{sonarr_sync.service_name(services[tag])} is downloading: clear its cache once it is done"
        )
    if cache_folder is not _DEFAULT_CACHE_FOLDER:
        base_folder = None
    else:
        settings = coord.settings()
        base_folder = Path(settings["cache_dir"]) if settings.get("cache_dir") else Path(eng.system.paths().cache)
    with sonarr_sync.on_coordinator(coord):
        return await asyncio.to_thread(_delete_service_cache_dir, tag, base_folder)


async def clear_cache_of(request):
    try:
        freed = await _clear_service_cache_async(request.match_info["tag"], request)
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    clear_unwritable_cache()
    return web.json_response({"freed_bytes": freed})


async def cancel_job(request):
    job_id = request.match_info["job_id"]
    if not re.fullmatch(r"[0-9a-f-]{8,64}", job_id):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    worker = str(request.query.get("worker") or "").strip()
    try:
        await _engine_for_backend_async(request, worker).jobs.cancel(job_id)
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"cancelling": True})


async def downloader_log(request):
    ref = request.query.get("ref")
    if ref is not None and not re.fullmatch("[a-f0-9]{6,32}", ref):
        raise web.HTTPBadRequest(text="Invalid error reference")
    worker = str(request.query.get("worker") or "").strip()
    eng = _engine_for_backend_async(request, worker)
    if worker:
        try:
            page = await eng.system.logs(policy=None)
            lines = [
                str(r.get("line") or f"{r.get('timestamp', '')} {r.get('level', '')} {r.get('message', '')}".strip())
                for r in page.records[-400:]
                if isinstance(r, Mapping)
            ]
            log = "\n".join(line for line in lines if line) or eng.system.tail(400, "\n")
        except EngineError as e:
            raise web.HTTPBadGateway(text=no_credentials(e))
    else:
        log = eng.system.tail(400, "\n")
    if ref:
        fragments = sonarr_sync.legacy_approval_fragments(log)
        matching = re.compile(rf"\bref {ref}\b", re.I)
        log = "\n".join(
            no_credentials(sonarr_sync.without_approval(line, fragments))
            for line in log.splitlines()
            if matching.search(line)
        )
    return web.json_response({"log": log})


async def stop_run(request):
    coord = _coordinator(request)
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    parsed = await asyncio.to_thread(sonarr_sync.read_run_card, run_id, coordinator=coord)
    card = parsed if isinstance(parsed, dict) else {}
    job_id = card.get("job_id")
    if run_id not in coord.active_runs:
        raise web.HTTPConflict(text="This download has already finished. Reload the page to see its result.")
    # marked whatever it does now: it ends where it waits for a slot, or before its next download reaches serve
    # (between two tries, a later episode of its job, a fallback try)
    with sonarr_sync.on_coordinator(coord):
        await asyncio.to_thread(sonarr_sync.stop_waiting_runs, [run_id])
    if not job_id or (card.get("live") or {}).get("status") in sonarr_sync.TERMINAL:  # no job, or an ended try's
        return web.json_response({"stopping": True})
    eng = _engine_for_backend_async(request, str(card.get("backend") or ""), allow_cached=True, job_id=str(job_id))
    try:
        await eng.jobs.cancel(job_id)
    except EngineError as e:
        # the run's own job loop sees the mark too and may have cancelled it first: that is a stop done
        try:
            cancelled = (await eng.jobs.get(job_id)).get("status") in sonarr_sync.TERMINAL
        except EngineError:
            cancelled = False
        if not cancelled:
            raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"stopping": True})


async def stop_job(request):
    """Stop a job: the one downloading is cancelled and its queued episodes are, as each one's cross does;
    one being joined, named or imported finishes (half an import in Sonarr is worse than one more episode)."""
    coord = _coordinator(request)
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    with sonarr_sync.on_coordinator(coord):
        await asyncio.to_thread(sonarr_sync.pause_job, batch, True)
        for card_id, card in list(coord.waiting.items()):
            if card.get("batch") == batch and (taken := await asyncio.to_thread(sonarr_sync.take_out, card_id)):
                await asyncio.to_thread(sonarr_sync.cancel_queued, taken)
        cancelled = 0
        active_attempts: set[str] = set()
        failed_attempts: dict[str, web.HTTPBadGateway] = {}
        failed_items: set[str] = set()
        cards = [
            card
            for card in await asyncio.to_thread(run_cards)
            if card.get("batch") == batch and card["outcome"] == "running" and not card.get("waiting")
        ]
        stoppable = [card for card in cards if not card.get("job_id") or card.get("step") in ("queued", "downloading")]
        active_items = {
            jobs.episode_item(card.get("instance"), card["episodeId"]).id for card in stoppable if card.get("episodeId")
        }
        active_items.update(c["childId"] for c in stoppable if c.get("childId"))
        for c in cards:
            if c.get("job_id"):
                active_attempts.add(c["job_id"])
                if c.get("step") not in ("queued", "downloading"):
                    continue
                try:
                    await _cancel_stop_attempt_async(request, c.get("backend"), c["job_id"])
                except web.HTTPBadGateway as error:
                    failed_attempts[c["job_id"]] = error
                    if c.get("childId"):
                        failed_items.add(c["childId"])
                    if c.get("episodeId"):
                        failed_items.add(jobs.episode_item(c.get("instance"), c["episodeId"]).id)
                else:
                    cancelled += 1
        cancelled += await _run_ui_sync(
            stop_durable_children,
            batch,
            active_items,
            active_attempts,
            failed_attempts,
            failed_items,
            coordinator=coord,
        )
        if failed_attempts:
            raise next(iter(failed_attempts.values()))
        await asyncio.to_thread(sonarr_sync.stop_waiting_runs, [card["id"] for card in stoppable])
        await asyncio.to_thread(sonarr_sync.pause_job, batch, False)
    return web.json_response({"cancelled": cancelled})


def cancel_stop_attempt(
    backend_name: str | None,
    attempt_id: str,
    *,
    coordinator: JobCoordinator | None = None,
) -> None:
    coord = sonarr_sync.current_coordinator(coordinator)
    try:
        eng = coord.resolve_engine(str(backend_name or ""), job_id=attempt_id, allow_cached=True)
    except EngineError as error:
        raise web.HTTPBadGateway(text=no_credentials(error) or STOP_UNCONFIRMED) from error
    try:
        eng.jobs.cancel(attempt_id)
    except EngineError as error:
        if error.http_status == 404:
            return
        try:
            status = eng.jobs.get(attempt_id).get("status")
            if status in ("completed", "failed", "cancelled"):
                return
        except EngineError as probe_error:
            if probe_error.http_status == 404:
                return
        raise web.HTTPBadGateway(text=no_credentials(error) or STOP_UNCONFIRMED) from error


_DEFAULT_CANCEL_STOP_ATTEMPT = cancel_stop_attempt


async def _cancel_stop_attempt_async(
    request: web.Request,
    backend_name: str | None,
    attempt_id: str,
) -> None:
    coord = _coordinator(request)
    if cancel_stop_attempt is not _DEFAULT_CANCEL_STOP_ATTEMPT:
        with sonarr_sync.on_coordinator(coord):
            await _run_ui_sync(cancel_stop_attempt, backend_name, attempt_id)
        return
    try:
        eng = coord.resolve_async_engine(
            str(backend_name or ""),
            job_id=attempt_id,
            allow_cached=True,
            fallback_engine=_engine(request),
        )
    except EngineError as error:
        raise web.HTTPBadGateway(text=no_credentials(error) or STOP_UNCONFIRMED) from error
    try:
        await eng.jobs.cancel(attempt_id)
    except EngineError as error:
        if error.http_status == 404:
            return
        try:
            status = (await eng.jobs.get(attempt_id)).get("status")
            if status in ("completed", "failed", "cancelled"):
                return
        except EngineError as probe_error:
            if probe_error.http_status == 404:
                return
        raise web.HTTPBadGateway(text=no_credentials(error) or STOP_UNCONFIRMED) from error


STOP_UNCONFIRMED = "Downloader did not confirm the download stopped"


def finish_stopped_child(
    store: jobs.JobStore,
    record: jobs.DownstreamJob,
    child: jobs.JobChild,
    *,
    stopped: bool,
    coordinator: JobCoordinator | None = None,
) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    finish = store.stop_child if stopped else store.cancel_child
    episode_id = child.request.sonarr_episode_id
    if episode_id is None or record.request.effective_options.get("kind") != "audio_add":
        finish(record.id, child.id)
        return
    upgrades_path = active.upgrades_file()
    with active.upgrades_lock, active.jobs_lock:
        updated = finish(record.id, child.id)
        watched = read_json(upgrades_path, {})
        if durable_audio_question(updated, child, watched, episode_id):
            dismiss_audio_question(watched, episode_id, coordinator=active)


def stop_durable_children(
    batch: str,
    active_items: set[str],
    active_attempts: set[str],
    failed_attempts: dict[str, web.HTTPBadGateway],
    failed_items: set[str],
    *,
    coordinator: JobCoordinator | None = None,
) -> int:
    active = sonarr_sync.current_coordinator(coordinator)
    store = active.job_store()
    record = store.get_job(batch)
    if not record or record.state not in jobs.ACTIVE_JOB_STATES:
        return 0
    cancelled = 0
    with sonarr_sync.on_coordinator(active):
        for child in record.children:
            if child.state not in jobs.ACTIVE_CHILD_STATES:
                continue
            if attempt := child.attempt_job_id:
                if attempt in active_attempts:
                    continue
                name = child.attempt_backend
                if name is None:
                    if cards_on_disk is _CARDS_ON_DISK_IMPL:
                        name = sonarr_sync.find_run_backend_by_job_id(attempt, coordinator=active)
                    else:
                        disk_cards = cards_on_disk()
                        name = next(
                            (card.get("backend") for card in disk_cards if card.get("job_id") == attempt),
                            None,
                        )
                cancel_stop_attempt(name, attempt)
                finish_stopped_child(store, record, child, stopped=True, coordinator=active)
                cancelled += 1
            elif submission := child.submission:
                observed = sonarr_sync.recover_submission(submission, child)
                if observed.status == "unreachable":
                    raise web.HTTPBadGateway(text=STOP_UNCONFIRMED)
                if attempt := observed.attempt_id:
                    try:
                        store.start_child_attempt(batch, child.id, attempt, backend=submission.backend)
                    except jobs.AttemptConflict as error:
                        raise web.HTTPBadGateway(text=STOP_UNCONFIRMED) from error
                    if attempt in failed_attempts:
                        continue
                    if observed.status in ("queued", "downloading") and attempt not in active_attempts:
                        cancel_stop_attempt(submission.backend, attempt)
                        cancelled += 1
                if child.request.id in failed_items or child.id in failed_items:
                    continue
                finish_stopped_child(store, record, child, stopped=True, coordinator=active)
            else:
                finish_stopped_child(
                    store,
                    record,
                    child,
                    stopped=child.request.id in active_items or child.id in active_items,
                    coordinator=active,
                )
    return cancelled


def unqueue_audio_question(episode_id: int, *, coordinator: JobCoordinator | None = None) -> bool:
    active = sonarr_sync.current_coordinator(coordinator)
    store = active.job_store()
    upgrades_path = active.upgrades_file()
    with active.upgrades_lock, active.jobs_lock:
        waiting = waiting_audio_child(store.load(), episode_id)
        if waiting is None:
            return False
        owner, child = waiting
        watched = read_json(upgrades_path, {})
        if not durable_audio_question(owner, child, watched, episode_id):
            return False
        store.cancel_child(owner.id, child.id)
        dismiss_audio_question(watched, episode_id, coordinator=active)
        return True


async def unqueue(request):
    """Take an episode out of its job's queue: it is skipped when its turn comes. ?sonarr=: another Sonarr's episode."""
    coord = _coordinator(request)
    episode_id, sonarr = (
        int(request.match_info["episode_id"]),
        request.query.get("sonarr", ""),
    )
    with sonarr_sync.on_coordinator(coord):
        card = await asyncio.to_thread(sonarr_sync.take_out, sonarr_sync.queued_id(sonarr, episode_id))
        if card is None:
            if sonarr or not await asyncio.to_thread(
                unqueue_audio_question, episode_id, coordinator=coord
            ):  # audio questions are the main Sonarr's
                raise web.HTTPConflict(text="This episode has already started")
        else:
            await asyncio.to_thread(sonarr_sync.cancel_queued, card)
    return web.json_response({"unqueued": episode_id})


def job_base_options(batch: str, *, coordinator: JobCoordinator | None = None) -> dict:
    """The options a job's episodes download with before its own: the defaults, its service's, its series' (for another
    Sonarr, with that Sonarr's own); empty when the job is over."""
    active = sonarr_sync.current_coordinator(coordinator)
    job = active.running_jobs.get(batch) or {}
    if not job.get("episodes"):
        return {}
    with sonarr_sync.on_coordinator(active):
        config = sonarr_sync.read_file()
    inst = active.sonarrs().get(job.get("sonarr") or "")
    config = sonarr_sync.instance_config(inst, config) if inst else config
    show = (config.get("series") or {}).get(job["episodes"][0]["series"]["tvdbId"])
    if not show or not show.get("service"):
        return {}
    dl, own = sonarr_sync.stacked(show, config)
    return {"options": dl, "service_options": own}


async def job_options(request):
    """A job's own download options (GET), or new ones (POST) for its episodes still to come: over the series' options,
    the series left as it is."""
    coord = _coordinator(request)
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)

    def shown(overrides: object) -> dict:
        source = overrides if isinstance(overrides, dict) else {}
        return {key: masked_options(source.get(key)) for key in ("options", "service_options")}

    store = await asyncio.to_thread(coord.job_store)
    job = await asyncio.to_thread(store.get_job, batch)
    if job and job.request.direct:
        if request.method == "GET":
            return web.json_response({**shown(job.request.runtime_options()), "base": {}})
        raise web.HTTPConflict(text="Direct download options were set at admission")
    stored = job.request.runtime_options().get("options") if job else None
    if request.method == "GET":  # with the options its episodes have without them, for the dialog to start from
        return web.json_response(
            {
                **shown(stored if job else coord.job_options.get(batch)),
                "base": shown(await asyncio.to_thread(job_base_options, batch, coordinator=coord)),
            }
        )
    if (job and job.state not in jobs.ACTIVE_JOB_STATES) or (not job and batch not in coord.running_jobs):
        raise web.HTTPConflict(text=JOB_OVER)
    body = await json_object(request)
    service = str(body.get("service") or "")
    was = (stored if isinstance(stored, dict) else coord.job_options.get(batch)) or {}
    known = await _known_services_async(request, coord)
    opts = check_options(
        real_options(
            body.get("options") if isinstance(body.get("options"), dict) else {},
            was.get("options"),
        ),
        options.dl_specs(),
        "this job",
    )
    own = check_options(
        real_options(
            body.get("service_options") if isinstance(body.get("service_options"), dict) else {},
            was.get("service_options"),
            dl=False,
        ),
        (known or {}).get(service) if known is not None else None,
        "this job",
        free=True,
    )
    override = {"options": opts, "service_options": own}

    def update():
        return shown(coord.set_job_options(batch, override if opts or own else None, persist_job=bool(job)))

    updated = await asyncio.to_thread(update)
    print(f"Job {batch}: its own options for the episodes still to come", flush=True)
    return web.json_response(updated)


async def pause_job(request):
    """Pause a job (the download going on ends, the next one waits) or let it go on."""
    coord = _coordinator(request)
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    job = await asyncio.to_thread(lambda: coord.job_store().get_job(batch))
    if (job and job.state not in jobs.ACTIVE_JOB_STATES) or (not job and batch not in coord.running_jobs):
        raise web.HTTPConflict(text=JOB_OVER)
    pausing = request.match_info["action"] == "pause"

    def apply():
        with sonarr_sync.on_coordinator(coord):
            if pausing or coord.pause_all_active:
                sonarr_sync.pause_job(batch, pausing)
                return
            with ExitStack() as stack:
                current = coord.job_store().get_job(batch)
                slot: StartReservation | None = None
                if (
                    current is not None
                    and current.state in jobs.ACTIVE_JOB_STATES
                    and not coord.has_worker_or_reservation(batch)
                    and (current.request.direct or _durable_record_groups(current, None, set(), coordinator=coord)[0])
                ):
                    status, slot = coord.claim_resume_slot(batch, limit=_capacity_limit_for(coord))
                    if status == "capacity":
                        raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
                    if slot is not None:
                        stack.enter_context(slot)
                sonarr_sync.pause_job(batch, False)
                if not coord.pause_all_active:
                    updated = coord.job_store().get_job(batch)
                    if (
                        updated is not None
                        and updated.state in ("waiting", "running")
                        and not coord.has_worker_or_reservation(batch, allow_reserved=slot)
                        and (
                            updated.request.direct or _durable_record_groups(updated, None, set(), coordinator=coord)[0]
                        )
                    ):
                        launch_durable_records(
                            (updated,),
                            mark_paused=False,
                            reserved_slot=slot,
                            coordinator=coord,
                        )

    await _run_ui_sync(apply)
    return web.json_response({"paused": batch in coord.paused_jobs})


async def pause_all_jobs(request):
    coord = _coordinator(request)
    paused = request.path == "/api/jobs/pause-all"

    def apply():
        with sonarr_sync.on_coordinator(coord):
            if paused:
                sonarr_sync.pause_all()
                return
            sonarr_sync.resume_all()
            if not coord.pause_all_active:
                pending = [
                    record
                    for record in coord.job_store().load()
                    if record.state in ("waiting", "running") and not coord.has_worker_or_reservation(record.id)
                ]
                if pending:
                    launch_durable_records(pending, mark_paused=False, coordinator=coord)

    await _run_ui_sync(apply)
    return web.json_response({"paused": paused})


async def join_job(
    batch: str,
    episode_id: int,
    replace: bool = False,
    sonarr: str = "",
    first: bool = False,
    *,
    coordinator: JobCoordinator | None = None,
) -> bool:
    """The episode at the end of its running job's queue (or in its place, if cancelled before its turn); first: next."""
    active = sonarr_sync.current_coordinator(coordinator)
    if batch not in active.running_jobs:
        return False
    sonarrs_map = active.sonarrs()
    inst = sonarrs_map.get(sonarr) if sonarr else None
    if sonarr and not inst:
        return False

    def chosen():
        with sonarr_sync.on_coordinator(active):
            inst_kw = {"inst": inst} if inst is not None else {}
            return sonarr_sync.chosen_episodes([episode_id], **inst_kw)

    try:
        ep = (await asyncio.to_thread(chosen))[0]
    except (*sonarr_sync.SONARR_ERRORS, IndexError):
        return False
    inst_kw = {"inst": inst} if inst is not None else {}
    with sonarr_sync.on_coordinator(active):
        show = read_config()["series"].get(ep["series"]["tvdbId"]) or {}
        return bool(show.get("service")) and sonarr_sync.add_to_job(batch, ep, show, replace, first, **inst_kw)


async def requeue(request):
    """A cancelled episode queued again: back in its job's queue while the job takes episodes, else it starts
    on its own in that job."""
    coord = _coordinator(request)
    episode_id = int(request.match_info["episode_id"])
    body = await json_object(request)
    batch, run_id = str(body.get("batch") or ""), str(body.get("run") or "")
    if not BATCH_ID.fullmatch(batch) or not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    cancelled = await asyncio.to_thread(sonarr_sync.read_run_card, run_id, coordinator=coord)
    if (
        not isinstance(cancelled, dict)
        or cancelled.get("outcome") != "cancelled"
        or cancelled.get("episodeId") != episode_id
        or cancelled.get("batch") != batch
    ):
        raise web.HTTPConflict(text="This episode is no longer cancelled. Reload the page to see its latest state.")
    replace = cancelled.get("replace") is True  # picked with Replace anyway: it still replaces
    sonarr = cancelled.get("instance") if isinstance(cancelled.get("instance"), str) else ""
    proxy = (
        cancelled.get("proxy_override") if isinstance(cancelled.get("proxy_override"), str) else ""
    )  # and its own proxy
    video = (
        cancelled.get("video_override") if isinstance(cancelled.get("video_override"), dict) else None
    )  # codec, height
    audio = (
        cancelled.get("audio_override") if isinstance(cancelled.get("audio_override"), str) else ""
    )  # audio language
    store = await asyncio.to_thread(coord.job_store)
    if await asyncio.to_thread(store.get_job, batch):
        try:
            await asyncio.to_thread(
                store.requeue_cancelled,
                batch,
                jobs.episode_item(sonarr or None, episode_id).id,
            )
        except jobs.JobStoreError as error:
            if not isinstance(error.__cause__, ValueError):
                raise
            raise web.HTTPConflict(
                text="This episode is no longer cancelled. Reload the page to see its latest state."
            ) from None
    await asyncio.to_thread(sonarr_sync.delete_run_cards, [run_id], coordinator=coord, remove_sidecars=False)
    with sonarr_sync.on_coordinator(coord):
        joined = await join_job(batch, episode_id, replace, sonarr)
    if not joined:  # its job took its last episode: it starts on its own, in that job
        await run_sync_http(
            [episode_id],
            kind="manual",
            batch=batch,
            **({"replace": True} if replace else {}),
            **({"proxy": proxy} if proxy else {}),
            **({"video": video} if video else {}),
            **({"audio": audio} if audio else {}),
            **({"sonarr": sonarr} if sonarr else {}),
            coordinator=coord,
        )
    return web.json_response({"queued": episode_id})


def forget_runs(keep, *, coordinator: JobCoordinator | None = None) -> int:
    """Delete attempts from the history (card and log), all but those `keep` says; never a running one.

    A card with no end that is not running was cut off by a restart: it goes like a finished one.
    """
    active = sonarr_sync.current_coordinator(coordinator)
    db, _ = sonarr_sync._runs_db(active)
    active_runs = active.active_runs
    to_delete: list[str] = []
    for run_id, c in db.list_all_runs_with_ids():
        if keep(c) or run_id in active_runs:  # keep sees a running card too
            continue
        to_delete.append(run_id)
    if not to_delete:
        return 0
    return sonarr_sync.delete_run_cards(to_delete, coordinator=active)


def forget_runs_and_retries(keep, coord: JobCoordinator | None = None) -> int:
    """forget_runs, and the Retry Later of each episode left with no card: a retry with nothing to show it is not run."""
    active = sonarr_sync.current_coordinator(coord)
    gone: set[tuple[str, object]] = set()
    kept: set[tuple[str, object]] = set()
    running = active.active_runs

    def noting(card: dict) -> bool:
        stays = keep(card)
        (kept if stays or card.get("id") in running else gone).add((card.get("instance") or "", card.get("episodeId")))
        return stays

    with sonarr_sync.on_coordinator(active):
        deleted = forget_runs(noting)
    if gone - kept:
        with suppress(OSError, ValueError):  # the cards are gone all the same; the retry then runs when due
            _keep_deferred(active, lambda e: (e.get("sonarr") or "", e.get("episode")) not in gone - kept)
    return deleted


async def answer_run(request):
    """The person's answer to the question a running download asks (its input_prompt), passed to Downloader."""
    coord = _coordinator(request)
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    answer = str((await json_object(request)).get("response") or "").strip()
    if not answer or len(answer) > 200:
        raise web.HTTPBadRequest(text="Type the answer first")
    card = await asyncio.to_thread(sonarr_sync.read_run_card, run_id, coordinator=coord)
    if not isinstance(card, dict):
        raise web.HTTPNotFound(text=UNKNOWN_DOWNLOAD)
    if run_id not in coord.active_runs or not card.get("prompt") or not card.get("job_id"):
        raise web.HTTPConflict(
            text="This download is no longer waiting for input. Reload the page to see its latest state."
        )
    try:
        await _engine_for_backend_async(
            request, str(card.get("backend") or ""), allow_cached=True, job_id=str(card["job_id"])
        ).jobs.submit_input(card["job_id"], answer)
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"sent": True})


told_logins: dict[str, str] = {}  # remote login id -> the question told, once each


def _apply_remote_login_prompts(asking: dict[str, object]) -> None:
    for lid, lg in asking.items():
        prompt = lg.prompt  # type: ignore[attr-defined]
        if told_logins.get(lid) != prompt:
            told_logins[lid] = prompt or ""
            service = lg.service or "The service"  # type: ignore[attr-defined]
            remote = str(lg.remote or "")  # type: ignore[attr-defined]
            sonarr_sync.notify(
                read_config()["notifications"],
                "warning",
                f"{service} asks you something",
                f"{prompt}\nAnswer in DownStream, for the remote server {remote}.",
                action={
                    "kind": "input",
                    "id": f"rl-{lid}",
                    "text": prompt,
                    "service": service,
                    "login": lid,
                    "remote": remote,
                },
            )  # the series screens name the server asking
    for lid in [k for k in told_logins if k not in asking]:
        told_logins.pop(lid)
    # each question asked no more is done, also one told before a restart (told_logins forgets it): the page would show it
    for item in sonarr_sync.read_inbox()["items"]:
        action = item.get("action") or {}
        if (
            str(action.get("id") or "").startswith("rl-")
            and not action.get("done")
            and str(action.get("login")) not in asking
        ):
            sonarr_sync.inbox_resolve(action["id"])


def check_remote_logins() -> None:
    """What a remote server's login waits on (an OTP, a PIN) while a listing goes through it: in the bell, with a
    field to answer; done once it asks nothing."""
    eng = sonarr_sync.current_coordinator().engine
    if not eng.catalogue.list_relay_services():
        return
    try:
        asking = {str(lg.id): lg for lg in eng.auth.list_relay_logins() if lg.prompt}
    except EngineError:
        return
    _apply_remote_login_prompts(asking)


_DEFAULT_CHECK_REMOTE_LOGINS = check_remote_logins


async def _check_remote_logins_async(coordinator: JobCoordinator | None = None) -> None:
    coord = sonarr_sync.current_coordinator(coordinator)
    if check_remote_logins is not _DEFAULT_CHECK_REMOTE_LOGINS:
        with sonarr_sync.on_coordinator(coord):
            await _run_ui_sync(check_remote_logins)
        return
    eng = coord.async_engine
    if not await eng.catalogue.list_relay_services():
        return
    try:
        asking = {str(lg.id): lg for lg in await eng.auth.list_relay_logins() if lg.prompt}
    except EngineError:
        return
    with sonarr_sync.on_coordinator(coord):
        await asyncio.to_thread(_apply_remote_login_prompts, asking)


async def watch_remote_logins():
    while True:
        try:
            if await asyncio.to_thread(read_auth):
                await _check_remote_logins_async()
        except Exception as e:
            print(f"Remote logins: {no_credentials(e)}", flush=True)
        await asyncio.sleep(3)


async def answer_remote_login(request):
    """The person's answer to what a remote server's login asks, passed to Downloader."""
    login = request.match_info["login"]
    answer = str((await json_object(request)).get("response") or "").strip()
    if not answer or len(answer) > 200:
        raise web.HTTPBadRequest(text="Type the answer first")
    try:
        await _engine(request).auth.submit_relay_login_input(login, answer)
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    return web.json_response({"sent": True})


async def delete_run(request):
    coord = _coordinator(request)
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    if run_id in coord.active_runs:
        raise web.HTTPConflict(text="This download is running: stop it first")
    deleted = await forget_runs_and_retries_async(lambda c: c["id"] != run_id, coord)
    if not deleted:
        raise web.HTTPNotFound(
            text="This download is no longer in the history. Reload the page to see the current history."
        )
    return web.json_response({"deleted": 1})


async def delete_job(request):
    """A job over, out of the history: every attempt of it, as each one's Delete does. One still running or queued in it:
    stop the job first."""
    coord = _coordinator(request)
    batch = request.match_info["batch"]
    if not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    record = await asyncio.to_thread(lambda: coord.job_store().get_job(batch))
    waiting_map = coord.waiting
    with sonarr_sync.on_coordinator(coord):
        cards = await asyncio.to_thread(run_cards)
    if (
        (record and record.state in jobs.ACTIVE_JOB_STATES)
        or any(c.get("batch") == batch for c in waiting_map.values())
        or any(c.get("batch") == batch and c["outcome"] == "running" for c in cards)
    ):
        raise web.HTTPConflict(text="This job is still going on: stop it first")
    deleted = await forget_runs_and_retries_async(lambda c: c.get("batch") != batch, coord)
    if not deleted:
        raise web.HTTPNotFound(text="This job is no longer in the history. Reload the page to see the current history.")
    if record and record.request.effective_options.get("kind") == "audio_add":
        await asyncio.to_thread(dismiss_deleted_audio_questions, record.id, coordinator=coord)
    return web.json_response({"deleted": deleted})


def dismiss_deleted_audio_questions(batch: str, *, coordinator: JobCoordinator | None = None) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    upgrades_path = active.upgrades_file()
    with active.upgrades_lock, active.jobs_lock:
        records = active.job_store().load()
        record = next((job for job in records if job.id == batch), None)
        if record is None or record.state in jobs.ACTIVE_JOB_STATES:
            return
        watched = read_json(upgrades_path, {})
        for child in record.children:
            if (
                child.state in ("cancelled", "stopped")
                and (episode_id := child.request.sonarr_episode_id) is not None
                and waiting_audio_child(records, episode_id) is None
                and durable_audio_question(record, child, watched, episode_id)
            ):
                dismiss_audio_question(watched, episode_id, coordinator=active)


async def clear_runs(request):
    coord = _coordinator(request)
    what = (await json_object(request)).get("what")
    if what not in ("failed", "all"):
        raise web.HTTPBadRequest(text="Clear either the failed downloads or all of them")
    keep = (lambda c: c.get("outcome") != "failed") if what == "failed" else (lambda c: False)
    deleted = await forget_runs_and_retries_async(keep, coord)
    return web.json_response({"deleted": deleted})


def latest_runs() -> dict[tuple[int, str], str]:
    """Each episode's latest download attempt, (tvdbId, "S01E02") -> its id: the Schedule's way to it in Activity."""
    latest: dict[tuple[int, str], str] = {}
    for card in run_cards():  # newest first
        if not card.get("waiting") and card.get("tvdbId") is not None:
            latest.setdefault((card["tvdbId"], card["sxxeyy"]), card["id"])
    return latest


def describe_episode(
    ep: dict,
    config: dict,
    now: datetime,
    all_series: bool = False,
    runs: dict | None = None,
) -> dict | None:
    """An episode as the Schedule shows it; for Downloader's series, with the command it will run."""
    show = config["series"].get(ep["series"]["tvdbId"])
    base = {
        "episodeId": ep.get("id"),  # for the Schedule's Download now
        "tvdbId": ep["series"]["tvdbId"],
        "series": ep["series"]["title"],
        "sxxeyy": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
        "title": ep.get("title"),
        "airDateUtc": ep.get("airDateUtc"),
        "hasFile": ep.get("hasFile"),
        **({"finale": ep["finaleType"]} if ep.get("finaleType") else {}),  # season, series or midseason, as TVDB has it
    }
    if not sources.managed(show):
        # Sonarr's calendar: shown too, so the series can be added to Downloader from there.
        return {**base, "managed": False} if all_series else None
    show = sonarr_sync.season_page(show, ep["seasonNumber"])  # a season on a page of its own downloads from there
    service_sxxeyy = sonarr_sync.service_episode(show, ep["seasonNumber"], ep["episodeNumber"])
    folder = sonarr_sync.episode_folder(ep)
    aired = sonarr_sync.parse_time(ep["airDateUtc"]) if ep.get("airDateUtc") else None
    return {
        **base,
        "managed": True,
        "service": show.get("service") or "",
        "serviceEpisode": service_sxxeyy,
        "waitingImport": folder.exists(),
        "firstTry": first_try(show, ep, aired, now),
        "release": (slot := sonarr_sync.release_slot(show, ep))
        and slot.isoformat(),  # past or not: the Schedule's order
        "command": sonarr_sync.downloader_command(show, config, service_sxxeyy, folder)
        if service_sxxeyy and show.get("service")
        else None,
        "run": (runs or {}).get((base["tvdbId"], base["sxxeyy"])),  # its latest attempt, to see in Activity
    }


async def schedule(_):
    """When the next sync runs, and the late episodes it will retry."""
    config = await asyncio.to_thread(_read_config_readonly)
    now = datetime.now(timezone.utc)

    def wanted():
        plans = sonarr_sync.broadcast_plans(config)
        dated = sonarr_sync.broadcast_dated(plans)  # dated by its own schedule: Sonarr's date set aside
        return [ep for ep in sonarr_sync.missing_episodes() if ep["id"] not in dated] + [
            ep
            for ep in sonarr_sync.broadcast_episodes(
                config, now - timedelta(days=sonarr_sync.AUTO_DAYS + 1), now, plans
            )
            if not ep.get("hasFile") and ep.get("monitored", True) and ep["series"].get("monitored", True)
        ]

    try:
        missing = await asyncio.to_thread(wanted)
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e))
    runs = await asyncio.to_thread(latest_runs)
    return web.json_response(
        {
            "nextSync": next_sync(now).isoformat(),
            "missing": await asyncio.to_thread(
                lambda: [  # each looks for its folder on the downloads mount
                    d
                    for ep in missing
                    if sonarr_sync.wanted_automatically(config["series"].get(ep["series"]["tvdbId"]) or {}, ep, now)
                    and (d := describe_episode(ep, config, now, runs=runs))
                ]
            ),
        }
    )


async def calendar(request):
    """Sonarr's calendar from a day (local time) for some days: the Schedule pages through it."""
    try:
        first = datetime.fromisoformat(request.query.get("start", "")).date()
        days = min(max(int(request.query.get("days", "14")), 1), 62)
    except ValueError:
        raise web.HTTPBadRequest(text="start must be a YYYY-MM-DD date and days a number")
    start = datetime.combine(first, datetime.min.time(), sonarr_sync.LOCAL)
    config = await asyncio.to_thread(_read_config_readonly)
    now = datetime.now(timezone.utc)
    try:
        plans = await asyncio.to_thread(sonarr_sync.broadcast_plans, config)
        # a series with its own schedule shows that one only: its episodes before it are not in the Schedule (the
        # sync still gets them by Sonarr's dates, a release time included)
        own = {serie["tvdbId"] for serie, _, _ in plans}
        coord = _coordinator(request)
        cal_target = sonarr_sync.sonarr_target(coordinator=coord)
        episodes = [
            ep
            for ep in await asyncio.to_thread(
                lambda: sonarr_sync._sonarr_client(coord).calendar(
                    cal_target,
                    start=start,
                    end=start + timedelta(days=days),
                    include_subresources="series",
                )
            )
            if (ep.get("series") or {}).get("tvdbId") not in own
        ]
        episodes += await asyncio.to_thread(
            sonarr_sync.broadcast_episodes,
            config,
            start,
            start + timedelta(days=days),
            plans,
        )
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e))
    runs = await asyncio.to_thread(latest_runs)
    return web.json_response(
        await asyncio.to_thread(
            lambda: [  # each looks for its folder on the downloads mount
                d
                for ep in sorted(episodes, key=lambda e: e.get("airDateUtc") or "")
                if (d := describe_episode(ep, config, now, all_series=True, runs=runs))
            ]
        )
    )


NETWORKS_CACHE = sonarr_sync.DATA / "tmdb_networks.json"  # legacy path (migrated to state.db cache_entries)
NETWORKS_DAYS = 7  # streaming catalogues move faster than networks


def logo_url(path: str | None) -> str | None:
    return f"https://image.tmdb.org/t/p/w92{path}" if path else None


def tmdb_network(tmdb_id: int) -> dict:
    """The series' original network on TMDB (FX, Apple TV+…) and, per country, the
    subscription services that carry it: one request with append_to_response."""
    r = requests.get(
        f"https://api.themoviedb.org/3/tv/{tmdb_id}",
        params={"api_key": tmdb_key(), "append_to_response": "watch/providers"},
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()
    first = (data.get("networks") or [{}])[0]
    by_country = (data.get("watch/providers") or {}).get("results") or {}
    return {
        "name": first.get("name"),
        "logo": logo_url(first.get("logo_path")),
        "network_country": first.get("origin_country") or "",  # M6: FR, a channel watched there anyway
        "providers": {
            country: [
                {
                    "name": p["provider_name"],
                    "logo": logo_url(p.get("logo_path")),
                    "kind": provider_kind(p["provider_name"]),
                    "section": section,
                }
                for section in ("flatrate", "free", "ads")
                for p in offers.get(section) or []
            ]
            for country, offers in by_country.items()
        },
    }


PROVIDERS_CACHE = sonarr_sync.DATA / "tmdb_providers.json"  # legacy path (migrated to state.db cache_entries)


def brand_logos(country: str) -> dict[str, dict]:
    """Each brand's own name and logo in a country (provider_logos), from TMDB's provider list asked once a week:
    what a Channel-only brand shows in the schedule. TMDB unreachable: the last list, else none."""
    coord = sonarr_sync.current_coordinator()
    entry = _read_tmdb_provider(country, coord) or {}
    fresh_after = (datetime.now(timezone.utc) - timedelta(days=NETWORKS_DAYS)).isoformat()
    if str(entry.get("checked") or "") >= fresh_after:
        return entry.get("logos") or {}
    try:
        r = requests.get(
            "https://api.themoviedb.org/3/watch/providers/tv",
            params={"api_key": tmdb_key(), "watch_region": country},
            timeout=15,
        )
        r.raise_for_status()
        logos = provider_logos(r.json().get("results") or [])
    except (requests.RequestException, ValueError):
        return entry.get("logos") or {}
    _write_tmdb_provider(country, {"checked": datetime.now(timezone.utc).isoformat(), "logos": logos}, coord)
    return logos


NETWORKS_FLUSH_DELAY = 0.05  # seconds to collect nearby completions before writing the cache batch
NETWORKS_RETRY_DELAY = 30.0
NETWORKS_RETRY_MAX_DELAY = 300.0
TMDB_CONCURRENCY = 8


class _NetworkLookups:
    def __init__(self, coordinator: JobCoordinator | None = None) -> None:
        self._coordinator_ref: weakref.ref[JobCoordinator] | None = (
            weakref.ref(coordinator) if coordinator is not None else None
        )
        self.limit = asyncio.Semaphore(TMDB_CONCURRENCY)
        self.inflight: dict[int, asyncio.Task[tuple[int, dict | None]]] = {}
        self.pending: dict[str, dict] = {}
        self.flush_task: asyncio.Task[None] | None = None
        self.flush_stopping = asyncio.Event()
        self.writes = 0

    def _coordinator(self) -> JobCoordinator | None:
        if self._coordinator_ref is None:
            return sonarr_sync.current_coordinator()
        return self._coordinator_ref()

    async def read_cache(self, keys: Sequence[str] | None = None) -> dict:
        coord = self._coordinator()
        if coord is None:
            return {}
        while True:
            writes = self.writes
            cache = await asyncio.to_thread(_read_tmdb_networks, keys, coord)
            # A snapshot taken before a flush can outlive the pending entries it is missing.
            if writes == self.writes:
                if not self.pending:
                    return cache
                if keys is None:
                    return cache | self.pending
                overlay = {str(k): self.pending[str(k)] for k in keys if str(k) in self.pending}
                return cache | overlay if overlay else cache

    def start_flush(self) -> None:
        if self.pending and (self.flush_task is None or self.flush_task.done()):
            self.flush_task = asyncio.create_task(self.flush(NETWORKS_FLUSH_DELAY))

    async def flush(self, delay: float) -> None:
        coord = self._coordinator()
        if coord is None:
            return
        next_delay = delay
        retry_delay = NETWORKS_RETRY_DELAY
        while self.pending:
            if next_delay:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.flush_stopping.wait(), timeout=next_delay)
                    return
            batch = self.pending.copy()
            try:
                saved = await asyncio.to_thread(_write_tmdb_networks, batch, coord)
            except Exception as error:
                print(
                    f"TMDB network cache write failed: {type(error).__name__}",
                    flush=True,
                )
                saved = False
            if not saved:
                if self.flush_stopping.is_set():
                    return
                next_delay = retry_delay
                retry_delay = min(retry_delay * 2, NETWORKS_RETRY_MAX_DELAY)
                continue
            self.writes += 1
            for key, entry in batch.items():
                # A lookup may have replaced this result while the write was in progress.
                if self.pending.get(key) is entry:
                    del self.pending[key]
            next_delay = delay
            retry_delay = NETWORKS_RETRY_DELAY

    async def lookup(self, tmdb_id: int) -> tuple[int, dict | None]:
        coord = self._coordinator()
        if coord is None:
            return tmdb_id, None
        async with self.limit:
            try:
                with sonarr_sync.on_coordinator(coord):
                    found = await asyncio.to_thread(tmdb_network, tmdb_id)
                entry = {**found, "checked": datetime.now(timezone.utc).isoformat()}
            except requests.RequestException:
                return tmdb_id, None  # try again next time
            except Exception as error:
                print(
                    f"TMDB network lookup {tmdb_id} failed: {type(error).__name__}",
                    flush=True,
                )
                return tmdb_id, None
        # Persist independently of the waiters, and don't hold a TMDB slot for disk I/O.
        self.pending[str(tmdb_id)] = entry
        self.start_flush()
        return tmdb_id, entry


_network_lookups: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    weakref.WeakKeyDictionary[JobCoordinator, _NetworkLookups],
] = weakref.WeakKeyDictionary()


def _get_network_lookups(
    loop: asyncio.AbstractEventLoop,
    coord: JobCoordinator | None = None,
    *,
    create: bool = True,
) -> _NetworkLookups | None:
    resolved = coord if coord is not None else sonarr_sync.current_coordinator()
    by_coord = _network_lookups.get(loop)
    if by_coord is None:
        if not create:
            return None
        by_coord = weakref.WeakKeyDictionary()
        _network_lookups[loop] = by_coord
    lookups = by_coord.get(resolved)
    if lookups is None and create:
        lookups = by_coord[resolved] = _NetworkLookups(resolved)
    return lookups


async def flush_networks_on_cleanup(app: web.Application | None) -> AsyncIterator[None]:
    yield
    raw_coord = app.get("_coordinator") if isinstance(app, Mapping) else None
    coord = raw_coord if isinstance(raw_coord, JobCoordinator) else sonarr_sync.current_coordinator()
    by_coord = _network_lookups.get(asyncio.get_running_loop())
    lookups = by_coord.pop(coord, None) if by_coord is not None else None
    if lookups is not None:
        lookups.flush_stopping.set()  # Skip any retry delay without interrupting a write already in progress.
        inflight = tuple(lookups.inflight.values())
        for task in inflight:
            if not task.done():
                task.cancel()
        for task in inflight:
            with suppress(asyncio.CancelledError):
                await task
        if lookups.flush_task is not None:
            await lookups.flush_task
        await lookups.flush(delay=0)


async def networks(request):
    """Network and local services of the series asked for, cached a week: TMDB is asked once per series."""
    coord = _coordinator(request)
    raw_ids = [part.strip() for part in request.query.get("tmdb", "").split(",") if part.strip()]
    ids = sorted({_parse_positive_int_id(part, "tmdb") for part in raw_ids})[:200]
    country = coord.settings()["country"]
    loop = asyncio.get_running_loop()
    lookups = _get_network_lookups(loop, coord, create=True)
    assert lookups is not None
    cache = await lookups.read_cache([str(i) for i in ids])
    lookups.start_flush()
    fresh_after = (datetime.now(timezone.utc) - timedelta(days=NETWORKS_DAYS)).isoformat()

    def stale(entry: dict) -> bool:
        providers = (entry.get("providers") or {}).get(country) or next(
            iter((entry.get("providers") or {}).values()), []
        )
        return (
            entry.get("checked", "") < fresh_after
            or "providers" not in entry
            or "network_country" not in entry
            or any("kind" not in (p or {}) or "section" not in (p or {}) for p in providers)  # before kind/section
        )

    with sonarr_sync.on_coordinator(coord):
        has_tmdb_key = bool(tmdb_key())
    todo = [i for i in ids if stale(cache.get(str(i)) or {})]
    if todo and has_tmdb_key:
        inflight = lookups.inflight
        tasks = []
        for i in todo:
            task = inflight.get(i)
            if task is None or task.done():
                task = asyncio.create_task(lookups.lookup(i))
                inflight[i] = task
                task.add_done_callback(lambda t, k=i, m=inflight: m.pop(k, None) if m.get(k) is t else None)
            tasks.append(asyncio.shield(task))
        results = await asyncio.gather(*tasks)
        cache = {
            **cache,
            **{str(tid): data for tid, data in results if data is not None},
        }
    with sonarr_sync.on_coordinator(coord):
        logos = await asyncio.to_thread(brand_logos, country) if has_tmdb_key else {}
    try:
        domains = await _service_domains_async(request)
    except EngineError:
        domains = {}
    return web.json_response(
        {
            i: {
                "name": cache[str(i)].get("name"),
                "logo": cache[str(i)].get("logo"),
                "country": country,
                "network_country": cache[str(i)].get("network_country") or "",
                "providers": with_network_service(
                    rank_watch_providers((cache[str(i)].get("providers") or {}).get(country, []), logos),
                    cache[str(i)].get("name") or "",
                    logos,
                    domains,
                ),
            }
            for i in ids
            if str(i) in cache and "providers" in cache[str(i)]
        }
    )


def running(coordinator: JobCoordinator | None = None) -> bool:
    """A sync of every missing episode going; a download asked by hand, by the API, a retry or an upgrade is not one."""
    return sonarr_sync.current_coordinator(coordinator).is_whole_sync_running()


ASKED_AT_ONCE = 20  # downloads asked by hand or by the API and not over yet: each is a thread


def fail_unstarted_downloads(
    batch: str,
    episode_ids: list[int],
    sonarr: str,
    cause: str,
    error_code: str,
    *,
    coordinator: JobCoordinator | None = None,
) -> None:
    sonarr_sync.current_coordinator(coordinator).fail_unstarted(batch, episode_ids, sonarr, cause, error_code)


def run_sync(
    episode_ids: list[int] | None = None,
    replace: bool = False,
    kind: str = "manual",
    numbering: dict | None = None,
    batch: str | None = None,
    sonarr: str = "",
    proxy: str = "",
    video: dict | None = None,
    audio: str = "",
    extra: dict | None = None,
    service: str = "",
    *,
    after: threading.Thread | None = None,
    reserved_start: str | None = None,
    reserved_slot: StartReservation | None = None,
    coordinator: JobCoordinator | None = None,
) -> threading.Thread | jobs.Refused | None:
    """A sync in the background: every missing episode, or the ones given. Each episode has
    its own lock, so these runs never download the same one twice."""
    active = sonarr_sync.current_coordinator(coordinator)
    if episode_ids and not batch and kind in ("manual", "retry", "upgrade"):
        overrides: dict[str, object] = {}
        if proxy:
            overrides["proxy"] = proxy
        if video:
            overrides["video"] = video
        if audio:
            overrides["audio"] = audio
        if extra is not None:
            overrides["extra"] = extra
        if service:
            overrides["service"] = service
        store = active.job_store()
        try:
            active.ensure_migrated(store)
            request = download_request(episode_ids, sonarr, kind, replace, numbering, **overrides)
            if reserved_start is None:
                result = admit_download(store, request, jobs.generate_job_id(), coordinator=active)
            else:
                result = store.admit(request, job_id=reserved_start)
        except jobs.LegacyQueueConversionError:
            result = jobs.ADMISSION_MIGRATION_REFUSAL
        except jobs.JobStoreError:
            result = jobs.ADMISSION_PERSISTENCE_FAILURE
        if isinstance(result, jobs.Refused):
            print(f"Download job refused: {result.message}", flush=True)
            return result
        if isinstance(result, jobs.AlreadyQueued):
            return None
        batch = result.job_id

    if batch:
        with active.jobs_lock:
            if active.pause_all_active:
                active.paused_jobs.add(batch)
        active.number_job(batch, retry=kind == "retry")

    def work():
        try:
            if after is not None:
                after.join()
            with sonarr_sync.on_coordinator(active):
                sonarr_sync.main(
                    episode_ids,
                    replace=replace,
                    kind=kind,
                    numbering=numbering,
                    batch=batch,
                    sonarr=sonarr,
                    proxy=proxy,
                    video=video,
                    audio=audio,
                    extra=extra,
                    coordinator=active,
                    **({"service": service} if service else {}),
                )
        except Exception as e:
            cause = no_credentials(e)
            print(f"Sync stopped: {type(e).__name__}: {cause}", flush=True)
            if batch and episode_ids:
                try:
                    fail_unstarted_downloads(
                        batch,
                        episode_ids,
                        sonarr,
                        cause,
                        getattr(e, "error_code", ""),
                        coordinator=active,
                    )
                except jobs.JobStoreError as error:
                    print(
                        f"Could not record download startup failure: {no_credentials(error)}",
                        flush=True,
                    )
        finally:
            active.last_sync = datetime.now(timezone.utc)
            clear_sonarr_series_cache()

    return active.start_sync_worker(
        batch,
        work,
        whole_sync=episode_ids is None,
        reservation=reserved_slot,
        adopt_reservation=after is None,
    )


async def start_sync(request):
    coord = _coordinator(request)
    if running(coord):
        raise web.HTTPConflict(text="A sync is already running")
    with sonarr_sync.on_coordinator(coord):
        run_sync()
    return web.json_response({"running": True})


CODECS = {
    "h264": "H.264",
    "x264": "H.264",
    "avc": "H.264",
    "h265": "H.265",
    "x265": "H.265",
    "hevc": "H.265",
    "vvc": "H.266",
    "h266": "H.266",
    "x266": "H.266",  # Sonarr 5 reads VVC; no service sends it: named, never a step
    "av1": "AV1",
    "vp9": "VP9",
    "mpeg2": "MPEG-2",
    "eac3": "E-AC-3",
    "ac3": "AC-3",
    "dts": "DTS",
    "truehd": "TrueHD",
}


def seconds(run_time: str) -> int:
    """Sonarr's run time, "2:03:22" or "43:10", in seconds."""
    total = 0
    for part in (run_time or "").split(":"):
        total = total * 60 + int(part) if part.isdigit() else total
    return total


STANDARD_HEIGHTS = (4320, 2160, 1440, 1080, 720, 576, 480, 360)


def resolution_height(width: int, height: int) -> int | None:
    """The height a picture counts as: a wide one (Apple TV+'s 1920x960, a film's 1920x800) is 1080p all the
    same, as its width says; within 5% of a standard height, that height (1916x1036: 1080)."""
    effective = max(height, round(width * 9 / 16))
    return next((s for s in STANDARD_HEIGHTS if effective >= s * 0.95), effective) or None


def file_summary(f: dict) -> dict:
    """What the page shows under an episode on disk: from Sonarr's media info. Its bitrates are
    often 0 (a tag the MKV lacks), so the file's average bitrate stands in for the video's."""
    mi = f.get("mediaInfo") or {}
    langs = lambda streams: [
        sonarr_sync.LANGS.get(x.strip().lower(), x.strip().lower())
        for x in (str(t.get("language") or "") for t in streams or [])
        if x.strip() and x.strip().lower() != "und"
    ]
    first = (mi.get("audioStreams") or [{}])[0]  # the primary track, as Sonarr's own codec and channels column reads it
    width, _, height = str(mi.get("resolution") or "").partition("x")
    length = seconds(mi.get("runTime"))
    return {
        "resolution": mi.get("resolution") or "",
        "height": resolution_height(
            int(width) if width.isdigit() else 0, int(height) if height.isdigit() else 0
        ),  # its class: 1920x960 is 1080
        "video": CODECS.get(str(mi.get("videoCodec") or "").lower(), mi.get("videoCodec") or ""),
        "videoBitrate": mi.get("videoBitrate") or None,
        "averageBitrate": round(f["size"] * 8 / length) if f.get("size") and length else None,
        "audio": CODECS.get(str(first.get("codec") or "").lower(), first.get("codec") or ""),
        "channels": first.get("channels") or None,
        "audioLanguages": list(dict.fromkeys(langs(mi.get("audioStreams")))),
        "subtitles": list(dict.fromkeys(langs(mi.get("subtitleStreams")))),
        "size": f.get("size"),
        "runTime": mi.get("runTime") or "",
        "quality": ((f.get("quality") or {}).get("quality") or {}).get("name", ""),
        "releaseGroup": f.get("releaseGroup") or "",
        "track": ladder_track(mi),  # as a quality ladder reads a track: where the file stands on it
    }


LADDER_CODECS = {
    "H.264": "AVC",
    "H.265": "HEVC",
    "AV1": "AV1",
    "VP9": "VP9",
    "VP8": "VP8",
    "VC-1": "VC1",
}


def layers(dynamic: str) -> list[str]:
    """every range a file carries: "DV HDR10PLUS" is a DV layer on an HDR10+ base, so both."""
    d = dynamic.upper()
    out = ["DV"] if "DV" in d else []
    out += ["HDR10P"] if "PLUS" in d else ["HDR10"] if "HDR" in d or "PQ" in d else []
    out += ["HLG"] if "HLG" in d else []
    return out or ["SDR"]


def ladder_track(mi: dict) -> dict:
    """A file's video, from Sonarr's media info, as a quality ladder reads a track: its height (16:9), codec and range."""
    width, _, height = str(mi.get("resolution") or "").partition("x")
    dynamic = str(mi.get("videoDynamicRangeType") or "").upper()  # "", HDR10, HDR10PLUS, DV, DV HDR10, HLG, PQ…
    return {
        "height": int(height) if height.isdigit() else 0,
        "width": int(width) if width.isdigit() else 0,
        "codec": LADDER_CODECS.get(CODECS.get(str(mi.get("videoCodec") or "").lower(), ""), ""),
        "range": "DV"
        if "DV" in dynamic
        else "HDR10P"
        if "PLUS" in dynamic
        else "HLG"
        if "HLG" in dynamic
        else "HDR10"
        if "HDR" in dynamic or "PQ" in dynamic
        else "SDR",
        "layers": layers(dynamic),  # a hybrid file sits on the earliest step any of its layers fits
        # its video bitrate in kbps (Sonarr gives bits per second), for a step's cap; 0 when Sonarr has none
        "bitrate": int(mi.get("videoBitrate") or 0) // 1000,
    }


LIST_KEEP = 60  # seconds: the Series page reads the other Sonarrs as it reads the main one, a series added there shows
# at the next load (at most one read a minute); the syncs and Upgrades keep their hour


def instances_of_series() -> dict[int, list[dict]]:
    """Each series set up here, in the other Sonarr instances: {tvdb: [{"name", "id" (its series id there), "ladder",
    "download_only"}]}. An instance the health check finds down is skipped: the page opens without waiting for it."""
    managed = {int(k) for k, v in (read_config()["series"] or {}).items() if v.get("service")}
    out: dict[int, list[dict]] = {}
    client = sonarr_sync._sonarr_client()
    for inst in list(sonarr_sync.SONARRS.values()):
        if health.get("sonarrs", {}).get(inst["name"], {}).get("ok") is False:
            continue
        try:
            # its library kept an hour, as sonarrs_of_series has it: an instance lacking some series set up here
            # (a 4K one) would otherwise be asked for its whole library again at each page load
            found = client.series_by_tvdb(sonarr.SonarrTarget.from_instance(inst), max_age=LIST_KEEP)
        except sonarr.SONARR_ERRORS:
            continue
        for tvdb in managed & set(found):
            stats = found[tvdb].get("statistics") or {}  # as the main Sonarr's "missing" on the Series page
            out.setdefault(tvdb, []).append(
                {
                    "name": inst["name"],
                    "id": found[tvdb]["id"],
                    "ladder": inst["quality_ladder"],
                    "download_only": inst["download_only"],
                    "missing": max(
                        0,
                        stats.get("episodeCount", 0) - stats.get("episodeFileCount", 0),
                    ),
                }
            )
    return out


def sonarrs_of_series(
    main: set[int] = frozenset(),
    *,
    versions: dict | None = None,
) -> tuple[dict[int, list[dict]], list[dict]]:
    """Every series of the other Sonarr instances, set up here or not: {tvdb: [{"name", "url", "slug", "missing", "id"}]},
    so a series' page says where it is before it is set up; and the series none of `main` (the main Sonarr's) has, as the
    Series list shows them, without a main Sonarr id (#10, by mj23au). An instance the health check finds down is
    skipped."""
    out: dict[int, list[dict]] = {}
    only: dict[int, dict] = {}
    client = sonarr_sync._sonarr_client()
    for inst in list(sonarr_sync.SONARRS.values()):
        if health.get("sonarrs", {}).get(inst["name"], {}).get("ok") is False:
            continue
        try:
            found = client.series_by_tvdb(sonarr.SonarrTarget.from_instance(inst), max_age=LIST_KEEP)
        except sonarr.SONARR_ERRORS:
            continue
        for tvdb, serie in found.items():
            if versions is not None:
                versions.setdefault(inst["name"], {})[str(serie["id"])] = episode_cache.version(serie)
            stats = serie.get("statistics") or {}
            out.setdefault(tvdb, []).append(
                {
                    "name": inst["name"],
                    "url": inst["url"],
                    "slug": serie.get("titleSlug") or "",
                    "missing": max(
                        0,
                        stats.get("episodeCount", 0) - stats.get("episodeFileCount", 0),
                    ),
                    "id": serie["id"],
                    "monitored": serie.get("monitored"),
                }
            )
            if tvdb not in main and tvdb not in only:
                only[tvdb] = {**series_entry(serie), "id": None}
                only[tvdb].pop("episodeVersion", None)
    return out, list(only.values())


def sonarr_named(name: str, *, coordinator: JobCoordinator | None = None) -> dict | None:
    """The other Sonarr a request names (?sonarr= or "sonarr"); None: the main one."""
    if not name:
        return None
    sonarrs_map = sonarr_sync.current_coordinator(coordinator).sonarrs()
    if name not in sonarrs_map:
        raise web.HTTPBadRequest(text=f"No Sonarr named {name}")
    return dict(sonarrs_map[name])


def on_coordinator(coord: JobCoordinator, fn, *args):
    """fn in a worker thread, for that coordinator: its zone, config and caches are the thread's own."""
    with sonarr_sync.on_coordinator(coord):
        return fn(*args)


def event_queue(coord: JobCoordinator) -> sonarr_events.EventQueue:
    return sonarr_events.EventQueue(coord.data_dir())


def sonarr_event_target(name: str, coord: JobCoordinator) -> tuple[str, dict]:
    inst = sonarr_named(name, coordinator=coord)
    target = sonarr_sync.sonarr_target(inst, coordinator=coord)
    return target.url, target.headers


def check_hook_base(base: str) -> str:
    """The DownStream address Sonarr calls back: http(s) and a host, nothing after it."""
    try:
        parsed = urlparse(base)
        if (
            parsed.scheme not in ("https", "http")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path.strip("/")
            or any(c.isspace() for c in base)
        ):
            raise ValueError
        _ = parsed.port
    except ValueError:
        raise web.HTTPBadRequest(text="Enter the DownStream address Sonarr can reach") from None
    return base


def downstream_hook(client: sonarr.SonarrClient, target: sonarr.SonarrTarget, key: str = "") -> dict | None:
    """Our webhook in that Sonarr: the one sending the secret its event entry keeps (key), whatever name it calls back
    and whoever else hooked that Sonarr; no key, the one named DownStream."""
    return next(
        (
            x
            for x in client.connections(target)
            if (
                sonarr_events.EventQueue.sent_by(key, hook_token(x))
                if key
                else x.get("name") == "DownStream" and x.get("implementation") == "Webhook"
            )
        ),
        None,
    )


def hook_token(hook) -> str:
    """The secret a webhook sends in DownStream's header."""
    fields = hook.get("fields") if isinstance(hook, dict) else None
    headers = next((f.get("value") for f in fields or [] if isinstance(f, dict) and f.get("name") == "headers"), None)
    if not isinstance(headers, list):
        return ""
    sent = (h.get("value") for h in headers if isinstance(h, dict) and h.get("key") == sonarr_events.HEADER)
    return next((v for v in sent if isinstance(v, str)), "")


def hook_target(hook: dict | None) -> tuple[str, str] | None:
    """The DownStream address a webhook of ours calls back, and the Sonarr name it gives (main: "")."""
    url = next((f.get("value") for f in (hook or {}).get("fields") or [] if f.get("name") == "url"), None)
    parsed = urlparse(url) if isinstance(url, str) else None
    if not parsed or not parsed.hostname or parsed.path != sonarr_events.PATH:
        return None
    return f"{parsed.scheme}://{parsed.netloc}", parse_qs(parsed.query).get("sonarr", [""])[0]


def connect_sonarr(name: str, base: str | None, coord: JobCoordinator, key: str = "") -> str:
    """Install a v5 connection. Sonarr tests the callback during the save. base None: the address its hook calls now;
    key: the one its hook sends now, so only that hook is replaced. Returns the key the hook sends from now on."""
    if base is not None:
        check_hook_base(base)
    address, headers = sonarr_event_target(name, coord)
    if not address or not headers.get("X-Api-Key"):
        raise web.HTTPBadRequest(text="Save the Sonarr connection first")
    target = sonarr.SonarrTarget(url=address, api_key=headers["X-Api-Key"], name=name)
    client = coord.sonarr
    try:
        schema = next((x for x in client.connection_schema(target) if x["implementation"] == "Webhook"), None)
        if not schema or not {"url", "headers", "method"} <= {f["name"] for f in schema["fields"]}:
            raise web.HTTPBadGateway(text="This Sonarr has no compatible webhook")
        prior = downstream_hook(client, target, key)
        if base is None:
            base = check_hook_base((hook_target(prior) or ("",))[0])
        token = secrets.token_hex(32)
        url = base.rstrip("/") + sonarr_events.PATH + ("?" + urlencode({"sonarr": name}) if name else "")
        schema.update(
            name="DownStream",
            onDownload=True,
            onUpgrade=True,
            onEpisodeFileDelete=True,
            onSeriesAdd=True,
            onSeriesDelete=True,
        )
        values = {"method": 1, "url": url, "headers": [{"key": sonarr_events.HEADER, "value": token}]}
        for field in schema["fields"]:
            if field["name"] in values:
                field["value"] = values[field["name"]]
        queue = event_queue(coord)
        with queue.install(name, address, token):
            if prior:
                schema["id"] = int(prior["id"])
                client.update_connection(target, schema["id"], schema)
            else:
                client.create_connection(target, schema)
        return sonarr_events.digest(token)
    except (requests.HTTPError, sonarr.SonarrProtocolError):
        raise web.HTTPBadGateway(text="Sonarr could not save the connection. Check the DownStream address.") from None
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise web.HTTPBadGateway(text="Could not configure instant updates in Sonarr") from None


def sonarr_changes(before: list, after: list) -> list[tuple[dict, dict | None]]:
    """The other Sonarrs a Save renamed, moved or removed, each with what it became (None: removed). An address still
    here is the same Sonarr, renamed; else one of the same name at an address new here is it, moved; else, the list as
    long as it was (Settings edits one in place), the next one neither found, renamed and moved."""
    by_url = {i["url"]: i for i in after}
    old_urls = {o.get("url") for o in before if isinstance(o, dict)}
    by_name = {i["name"]: i for i in after if i["url"] not in old_urls}
    found = {
        k: by_url.get(old["url"]) or by_name.get(old["name"])
        for k, old in enumerate(before)
        if isinstance(old, dict) and old.get("name") and old.get("url")  # one without either was never connected
    }
    if len(before) == len(after):
        taken = {id(new) for new in found.values() if new}
        spare = iter([new for new in after if id(new) not in taken])
        found = {k: new or next(spare, None) for k, new in found.items()}
    return [
        (before[k], new)
        for k, new in found.items()
        if new is None or (new["name"], new["url"]) != (before[k]["name"], before[k]["url"])
    ]


def follow_sonarr_hooks(before: list, after: list, coord: JobCoordinator) -> list[tuple[dict, dict | None, str]]:
    """The event entries of the connected Sonarrs a Save changed follow them now, under the config lock with the write;
    the changes rehook_sonarrs makes, each with the key its old hook sends."""
    changes = sonarr_changes(before, after)
    keys = event_queue(coord).rebind({old["name"]: new and (new["name"], new["url"]) for old, new in changes})
    return [(old, new, keys[old["name"]]) for old, new in changes if old["name"] in keys]


def unhook_sonarr(old: dict, key: str, coord: JobCoordinator | None = None) -> str | None:
    """Remove the webhook this DownStream left in a Sonarr (the one sending its entry's key, whichever name it calls: a
    later Save's change may run first), and give the DownStream address it called."""
    client = sonarr_sync.current_coordinator(coord).sonarr
    target = sonarr.SonarrTarget.from_instance(old)
    try:
        hook = downstream_hook(client, target, key) if key else None
    except (web.HTTPException, requests.RequestException, OSError, ValueError, AttributeError, TypeError):
        return None  # unreachable at its old address: nothing it can still send
    if hook is None:
        return None  # none of ours: another DownStream's sends another key, never removed
    try:
        client.delete_connection(target, int(hook["id"]))
    except (web.HTTPException, requests.RequestException, OSError, ValueError, KeyError, TypeError) as e:
        msg = sonarr_sync.no_credentials(getattr(e, "text", None) or f"{type(e).__name__}: {e}")
        print(f"Could not remove DownStream's webhook from Sonarr {old['name']} ({msg}).", flush=True)
    return (hook_target(hook) or (None,))[0]


_REHOOK = threading.Lock()  # two Saves' Sonarr calls never interleave (each resolves the Sonarr as saved last)
# A key a rehook replaced: the one its hook sends now, for a later Save that read the old one. Kept, never popped: a
# rehook that fails (its name already superseded) must leave the chain for the Save after it.
# shortcut: never pruned, one small entry per rehooked Sonarr; prune if renames ever become frequent.
_ROTATED: dict[str, str] = {}


def rehook_sonarrs(changes: list[tuple[dict, dict | None, str]], coord: JobCoordinator) -> None:
    """Remove the hook a changed Sonarr leaves behind (removed, or at another address now), then hook it again under its
    new name and address. Best effort: the save is done; a failure is logged, and Set Up Instant Updates redoes it."""
    with _REHOOK:
        for old, new, key in changes:
            while key in _ROTATED:  # renamed again while the first rename was rehooking: its hook sends a new key
                key = _ROTATED[key]
            base = unhook_sonarr(old, key, coord) if new is None or new["url"] != old["url"] else None
            if new is None:
                continue
            try:
                rotated = connect_sonarr(new["name"], base, coord, key)
                if key:
                    _ROTATED[key] = rotated
            except (web.HTTPException, OSError, ValueError, KeyError, TypeError) as e:
                msg = sonarr_sync.no_credentials(getattr(e, "text", None) or f"{type(e).__name__}: {e}")
                print(f"Could not move instant updates to Sonarr {new['name']} ({msg}). Set them up again.", flush=True)


async def enable_sonarr_events(request):
    body = await json_object(request)
    name, base = body.get("sonarr", ""), body.get("url")
    if not isinstance(name, str) or not isinstance(base, str):
        raise web.HTTPBadRequest(text="Expected a Sonarr name and DownStream address")
    await asyncio.to_thread(connect_sonarr, name, base, _coordinator(request))
    return web.json_response({"ok": True})


def event_address(name: str, coord: JobCoordinator) -> str | None:
    """The digest of the address that Sonarr has now; None: no Sonarr of that name."""
    try:
        return sonarr_events.digest(sonarr_event_target(name, coord)[0])
    except web.HTTPBadRequest:
        return None


def process_sonarr_events(coord: JobCoordinator) -> bool:
    queue = event_queue(coord)
    had_failure = False
    for name, generation in queue.pending().items():
        if event_address(name, coord) != generation[0]:
            with (
                coord.config_store.lock
            ):  # a Save writes a Sonarr's change and moves its entry at once: never judged in between
                if event_address(name, coord) != generation[0]:
                    queue.complete(name, generation)
            continue
        if not coord.sweep_lock.acquire(blocking=False):
            return had_failure
        try:
            instance_error = False
            ran = False
            with sonarr_sync.on_coordinator(coord):
                inst = sonarr_named(name, coordinator=coord)
                if sonarr_sync.in_download_window():
                    ran = True
                    coord.sonarr.invalidate_series_cache(name)
                    config = sonarr_sync.read_file(coord)
                    settings = config.get("notifications") or {}
                    if inst:
                        sonarr_sync.sync_instance(inst, config, settings, coordinator=coord)
                        instance_error = not sonarr_sync.unset_ladder(inst) and bool(
                            coord.instance_failed.get(inst["name"])
                        )
                    else:
                        sonarr_sync.sync(
                            config, settings, sonarr_sync.automatic_episodes(config), kind="auto", coordinator=coord
                        )
            if instance_error:
                had_failure = True
            elif ran:
                queue.complete(name, generation)
        except Exception as e:
            had_failure = True
            # The signal stays pending. Never log a callback payload or connection headers.
            msg = sonarr_sync.no_credentials(f"{type(e).__name__}: {e}")
            print(f"Sonarr event reconciliation failed ({msg}). Will retry.", flush=True)
        finally:
            coord.sweep_lock.release()
    return had_failure


async def _run_in_daemon_thread(fn, *args):
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def run():
        try:
            res = fn(*args)
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(lambda err=exc: None if future.done() else future.set_exception(err))
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(lambda val=res: None if future.done() else future.set_result(val))
            except RuntimeError:
                pass

    threading.Thread(target=run, name="sonarr-events", daemon=True).start()
    return await future


_PROCESS_SONARR_EVENTS_IMPL = process_sonarr_events


async def watch_sonarr_events(coordinator: JobCoordinator):
    backoff = 0.0
    idle_stamp = ()

    def has_events() -> bool:
        nonlocal idle_stamp
        queue = event_queue(coordinator)
        stamp = _optional_stamp(queue.path)
        if not stamp or stamp == idle_stamp:
            return False
        if queue.pending():
            return True
        idle_stamp = stamp
        return False

    while True:
        await asyncio.sleep(backoff or 1)
        try:
            if process_sonarr_events is _PROCESS_SONARR_EVENTS_IMPL and not await asyncio.to_thread(has_events):
                backoff = 0.0
                continue
            had_failure = await _run_in_daemon_thread(process_sonarr_events, coordinator)
        except Exception as e:
            had_failure = True
            msg = sonarr_sync.no_credentials(f"{type(e).__name__}: {e}")
            print(f"Could not process Sonarr events ({msg}). Will retry.", flush=True)
        backoff = min(60.0, backoff * 2 if backoff else 5.0) if had_failure else 0.0


async def sonarr_webhook(request):
    coord = _coordinator(request)
    name = request.query.get("sonarr", "")
    token = request.headers.get(sonarr_events.HEADER, "")
    if not token or not token.isascii():
        raise web.HTTPUnauthorized()
    try:
        address, _ = sonarr_event_target(name, coord)
    except web.HTTPBadRequest:
        raise web.HTTPUnauthorized() from None
    body = await json_object(request)
    if not isinstance(body.get("eventType"), str) or not body["eventType"]:
        raise web.HTTPBadRequest(text="Expected a Sonarr event")
    if not await asyncio.to_thread(event_queue(coord).accept, name, address, token, body):
        raise web.HTTPUnauthorized()
    return web.json_response({"ok": True})


def _episode_rows(client, target, series_id):
    eps = client.episodes(target, series_id=series_id, include_subresources=["episodeFile", "images"])
    return [
        {
            **{
                k: e.get(k)
                for k in (
                    "id",
                    "seasonNumber",
                    "episodeNumber",
                    "title",
                    "airDateUtc",
                    "hasFile",
                    "episodeFileId",
                    "monitored",
                    "runtime",
                )
            },
            "still": next(
                (i.get("remoteUrl") for i in e.get("images") or [] if i.get("coverType") == "screenshot"),
                None,
            ),
            "file": file_summary(e["episodeFile"]) if e.get("hasFile") and e.get("episodeFile") else None,
        }
        for e in sorted(eps, key=lambda e: (e["seasonNumber"], e["episodeNumber"]))
    ]


async def episodes(request):
    series_id = request.match_info["series_id"]  # that Sonarr's own series id (?sonarr=)
    coord = _coordinator(request)
    inst = sonarr_named(request.query.get("sonarr", ""), coordinator=coord)
    target = sonarr_sync.sonarr_target(inst, coordinator=coord)
    client = sonarr_sync._sonarr_client(coord)
    try:  # each episode with its file in one answer, not the files asked apart
        if cache := getattr(request, "app", {}).get(episode_cache.CACHE):
            eps = await cache.read(target, series_id)
        else:
            eps = await asyncio.to_thread(_episode_rows, client, target, series_id)
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e, inst["name"] if inst else ""))
    combined = {}
    config = await asyncio.to_thread(read_config, coord)
    # a series with its own schedule: its episodes dated by it, as the Schedule and the sync date them
    scheduled = {t: s for t, s in (config.get("series") or {}).items() if s.get("service") and s.get("broadcast")}
    dates: dict[int, datetime] = {}
    if scheduled:
        try:
            resolver = (lambda: sonarr_sync.sonarr_target(coordinator=coord)) if inst is None else None
            library = await asyncio.to_thread(
                lambda: client.series_by_tvdb(target, set(scheduled), target_resolver=resolver)
            )
        except sonarr.SONARR_ERRORS:
            library = {}  # Sonarr's dates, as before
        if show := next(
            (scheduled[t] for t, s in library.items() if t in scheduled and str(s["id"]) == series_id), None
        ):
            try:  # its zone
                dates = await asyncio.to_thread(on_coordinator, coord, sonarr_sync.broadcast_dates, show, eps)
            except (ValueError, TypeError, AttributeError):
                dates = {}  # a plan typed into config.yaml by hand that nobody can read: Sonarr's dates
    if tvdb := request.query.get("tvdb"):
        if not re.fullmatch(r"[0-9]{1,10}", tvdb):
            raise web.HTTPBadRequest(text="Invalid TVDB ID")
        show = (config.get("series") or {}).get(int(tvdb)) or {}
        for e in eps:
            season = e["seasonNumber"]
            page = sonarr_sync.season_page(show, season)
            numbers = sonarr_sync.combined_numbers(page, season, e["episodeNumber"])
            if len(numbers) > 1:
                combined[e["id"]] = sonarr_sync.multi_sxxeyy(
                    [{"seasonNumber": season, "episodeNumber": n} for n in numbers]
                )
    return web.json_response(
        [
            {
                **e,
                **({"airDateUtc": utc_iso(dates[e["id"]])} if e["id"] in dates else {}),
                **({"combined": combined[e["id"]]} if e["id"] in combined else {}),
            }
            for e in eps
        ]
    )


# ---- Test a series: what the service lists, set against Sonarr, before a release night ----


def suggest_season_map(sonarr_eps: list[dict], service_eps: list[dict]) -> dict[int, int]:
    """Sonarr season -> the service's, where they differ. By air dates when the service gives
    them (the season sharing the most dates, within 2 days); else the latest seasons in order."""
    from datetime import date

    def days(eps, key):
        by = {}
        for e in eps:
            try:
                by.setdefault(e["season"], set()).add(date.fromisoformat(str(e[key])[:10]).toordinal())
            except (KeyError, TypeError, ValueError):
                continue
        return by

    ours, theirs = days(sonarr_eps, "air_date"), days(service_eps, "air_date")
    service_seasons = sorted({e["season"] for e in service_eps if e.get("season") is not None})
    found: dict[int, int] = {}
    if theirs:
        for season, dates in ours.items():
            scores = {t: sum(any(abs(d - x) <= 2 for x in xs) for d in dates) for t, xs in theirs.items()}
            best = max(scores, key=scores.get, default=None)
            if best is not None and scores[best] >= min(2, len(dates)) and best != season:
                found[season] = best
    if not found and service_seasons:
        mine = sorted({e["season"] for e in sonarr_eps if e["season"] > 0 and e.get("air_date")})
        if mine and mine[-1] not in service_seasons:  # numbered apart: pair the latest ones, newest first
            for a, b in zip(reversed(mine), reversed(service_seasons)):
                if a != b:
                    found[a] = b
    return found


# ponytail: the main language where you watch; a country missing here reads its services' titles in English
SONARR_LANGUAGES = {
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "it": "Italian",
    "nl": "Dutch",
    "pt": "Portuguese",
    "pl": "Polish",
    "sv": "Swedish",
    "da": "Danish",
    "no": "Norwegian",
    "fi": "Finnish",
    "ja": "Japanese",
    "ko": "Korean",
}


def metadata_language() -> str:
    """The language Sonarr's titles are best in, where you watch: the name Sonarr gives it (French); empty: none known."""
    return SONARR_LANGUAGES.get(COUNTRY_LANGUAGE.get(sonarr_sync.SETTINGS.get("country", ""), ""), "")


def set_series_language(tvdb: int, name: str, *, coordinator: JobCoordinator | None = None) -> None:
    """The series' metadata language in the main Sonarr (Sonarr 5): its titles come in it, Sonarr refreshing it at once."""
    coord = sonarr_sync.current_coordinator(coordinator)
    client = sonarr_sync._sonarr_client(coord)
    target = sonarr_sync.sonarr_target(coordinator=coord)
    serie = client.series_by_tvdb(target, {tvdb}).get(tvdb)
    if sonarr_sync.sonarr_target(coordinator=coord).connection_key != target.connection_key:
        raise web.HTTPConflict(text="Sonarr connection changed; try again")
    lang = next((l for l in client.languages(target) if l.get("name") == name), None)
    if not serie or not lang:
        raise web.HTTPNotFound(text=f"Sonarr has no {'language ' + name if serie else 'such series'}")
    full = client.series(target, serie["id"])
    full["language"] = {"id": lang["id"], "name": lang["name"]}
    client.update_series(target, serie["id"], full)
    client.update_cached_series(target, full, expire_ui=True)


async def series_fresh(request):
    """One series of the main Sonarr as the page lists it, asked again: its title in its new language, say."""
    coord = _coordinator(request)
    client = sonarr_sync._sonarr_client(coord)
    target = sonarr_sync.sonarr_target(coordinator=coord)
    try:
        s = await asyncio.to_thread(client.series, target, int(request.match_info["series_id"]))
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e)) from None
    client.update_cached_series(target, s, expire_ui=True)
    return web.json_response(series_entry(s))


async def series_language(request):
    """A series' page, Sonarr 5: its titles in the language where you watch, as its service names its episodes."""
    tvdb, name = int(request.match_info["tvdb"]), metadata_language()
    if not name:
        raise web.HTTPBadRequest(text="Set your country first: the language comes from it")
    try:
        await asyncio.to_thread(set_series_language, tvdb, name)
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(
            text=f"Sonarr did not change it: {no_credentials(e)}. Check that Sonarr is running, then try again."
        ) from None
    return web.json_response({"language": name})


COUNTRY_LANGUAGE = {
    "FR": "fr",
    "BE": "fr",
    "CH": "fr",
    "LU": "fr",
    "CA": "fr",
    "DE": "de",
    "AT": "de",
    "ES": "es",
    "MX": "es",
    "AR": "es",
    "IT": "it",
    "NL": "nl",
    "PT": "pt",
    "BR": "pt",
    "PL": "pl",
    "SE": "sv",
    "DK": "da",
    "NO": "no",
    "FI": "fi",
    "JP": "ja",
    "KR": "ko",
}


def tmdb_episodes(tmdb_id: int) -> list[dict]:
    """The series' episodes on TMDB, each named in every language that may meet: the series' own, the one where
    you watch (a service names episodes in it: Disney+ France gives Futurama French titles) and English
    (Sonarr's). [{"names": [...], "air_date", "season", "number"}]: TMDB's episode ties its names together, its date
    (and, for two aired the same day, its number) to Sonarr's."""
    get = lambda **params: requests.get(
        f"https://api.themoviedb.org/3/tv/{tmdb_id}",
        params={"api_key": tmdb_key(), **params},
        timeout=20,
    )
    r = get()
    r.raise_for_status()
    show = r.json()
    seasons = [x["season_number"] for x in show.get("seasons") or []]
    languages = dict.fromkeys(
        [
            show.get("original_language") or "en",
            COUNTRY_LANGUAGE.get(sonarr_sync.current_coordinator().settings().get("country", ""), "en"),
            "en",
        ]
    )
    episodes: dict[tuple, dict] = {}
    for language in languages:
        for i in range(0, len(seasons), 20):  # TMDB appends 20 seasons at most to one request
            r = get(
                language=language,
                append_to_response=",".join(f"season/{n}" for n in seasons[i : i + 20]),
            )
            r.raise_for_status()
            for n in seasons[i : i + 20]:
                for e in (r.json().get(f"season/{n}") or {}).get("episodes") or []:
                    ep = episodes.setdefault(
                        (n, e.get("episode_number")),
                        {
                            "names": [],
                            "air_date": e.get("air_date"),
                            "season": n,
                            "number": e.get("episode_number"),
                        },
                    )
                    if e.get("name") and e["name"] not in ep["names"]:
                        ep["names"].append(e["name"])
    return list(episodes.values())


NUMBER_WORDS = (
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
    "seventeen eighteen nineteen twenty"
).split()
TENS_WORDS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
PART_WORDS = {
    **{
        numeral: str(n)
        for n, numeral in enumerate(
            "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi xvii xviii xix xx".split(),
            1,
        )
    },
    **{word: str(n) for n, word in enumerate(NUMBER_WORDS, 1)},
    **{word: str(n) for word, n in TENS_WORDS.items()},
}
COMPOUND_PART = re.compile(
    rf"\b(?:part|pt)(?:\.?\s+|[\s:.-]+)({'|'.join(TENS_WORDS)})(?:[ \t]+|-)({'|'.join(NUMBER_WORDS[:9])})\b"
)
PART_NUMBER = re.compile(rf"\b(?:part|pt) (\d+|{'|'.join(sorted(PART_WORDS, key=len, reverse=True))})\b")


def plain_title(text: str) -> str:
    """A title to compare: no accents, case, punctuation or "(1/2)"; TVDB's part "(2)" as the services write it, "part 2"
    (one or two digits: "Special (2023)" is a year, left as it is), and so "Pt II", "Part II", or "Part Two" too (not "Malcolm X").
    "&" is "and", as 10 writes Sonarr's "Bronte & Billy"."""
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower().replace("&", " and ")
    text = re.sub(
        r"\(\s*(\d{1,2})\s*\)\s*$",
        r" part \1",
        re.sub(r"\(\s*\d+\s*/\s*\d+\s*\)", "", text).rstrip(),
    )
    text = COMPOUND_PART.sub(lambda m: f"part {TENS_WORDS[m[1]] + NUMBER_WORDS.index(m[2]) + 1}", text)
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return PART_NUMBER.sub(lambda m: f"part {PART_WORDS.get(m[1], m[1])}", text)


GENERIC_TITLE = re.compile(
    r"(tba|tbd|tbc|episode|episodio|folge|aflevering|emission)( \d+)?"
)  # MyTF1's "Émission 7" too


def usable_title(text: str | None) -> str:
    """A title worth comparing, plain; "" for none, a placeholder ("TBA", "Episode 3") or one written mostly
    in another alphabet (TMDB's Japanese title of an anime, before its translations). An episode number
    ahead of the name goes (Molotov's "E6 Franck Dubosc", TVDB's "PAGE 14 Donjon" for Netflix's "Donjon", 10's
    "S1 Ep. 1 - Bronte and Billy")."""
    letters = [c for c in text or "" if c.isalpha()]
    latin = sum(unicodedata.normalize("NFKD", c).encode("ascii", "ignore").isalpha() for c in letters)
    if letters and latin * 2 < len(letters):  # another alphabet: "修行DEディナー" is not a title "de"
        return ""
    plain = re.sub(
        r"^(s\d+ ?)?(e|ep|episode|page|chapter|chapitre|capitulo|kapitel) ?\d+ (?=\w)",
        "",
        plain_title(text or ""),
    )
    return "" if GENERIC_TITLE.fullmatch(plain) else plain  # after the number: "S1 Ep. 1 - TBA" is a placeholder too


PART_MARKER = re.compile(r"\(\s*\d+\s*/\s*\d+\s*\)")  # "(1 / 2)": a part of an episode, its slash joins no stories


def first_story(text: str | None) -> str:
    """The first of the stories a title joins with "/", plain: 9Now's "Ep 166 Pretty Little Penny/Passed in Not
    Passed Out" is "pretty little penny"; "" for a title of one story ("24/7" and "(1/2)" join none)."""
    marked = PART_MARKER.sub(lambda m: m[0].replace("/", "\0"), text or "")
    parts = re.split(r"(?<!\d)/|/(?!\d)", marked)
    return usable_title(parts[0].replace("\0", "/")) if len(parts) > 1 else ""


def stories(text: str | None) -> tuple[str, ...]:
    """The stories a title joins with "/", plain: ("night shift", "mobbed") for "Night Shift / Mobbed"; () for a title
    of one story."""
    # cut at the slashes that join stories: not one between two digits ("24/7", "(1/2)"), nor a part marker's ("(1 / 2)")
    marked = PART_MARKER.sub(lambda m: m[0].replace("/", "\0"), text or "")
    plain = tuple(usable_title(part.replace("\0", "/")) for part in re.split(r"(?<!\d)/|/(?!\d)", marked))
    return (
        plain if len(plain) > 1 and all(plain) else ()
    )  # a part that names no story ("Episode 3"): its stories are not known


TVDB_TITLES = sonarr_sync.DATA / "tvdb_titles.json"
TVDB_TITLES_DAYS = 7
TVDB_LANGUAGES = {
    "fr": "fra",
    "de": "deu",
    "es": "spa",
    "it": "ita",
    "nl": "nld",
    "pt": "por",
    "pl": "pol",
    "sv": "swe",
    "da": "dan",
    "no": "nor",
    "fi": "fin",
    "ja": "jpn",
    "ko": "kor",
}
SKYHOOK = "https://skyhook.sonarr.tv/v2/tvdb/shows"  # Sonarr's own metadata service: TheTVDB's titles in each language


def tvdb_titles(tvdb_id: int) -> dict[str, str]:
    """The episode titles TheTVDB has in the language where you watch ("S04E04": "Orelsan"), kept a week, as Sonarr 5
    reads them for a series set to that language (SkyHook, Sonarr's metadata service; no key). TheTVDB's website now
    shows its English titles whatever language is asked. Sonarr's own come in the series' language: English, unless set
    otherwise in Sonarr 5. Nothing found, or SkyHook unreachable: nothing, never worse than without."""
    coord = sonarr_sync.current_coordinator()
    settings = coord.settings()
    language = TVDB_LANGUAGES.get(COUNTRY_LANGUAGE.get(settings.get("country", ""), ""))
    if not language:
        return {}
    cache_path = coord.data_path("tvdb_titles.json")
    cache = read_json(cache_path, {})
    key = f"{tvdb_id}:{language}:skyhook"  # since the website stopped giving translations
    hit = cache.get(key)
    if hit and datetime.now(timezone.utc) - datetime.fromisoformat(hit["checked"]) < timedelta(days=TVDB_TITLES_DAYS):
        return hit["titles"]

    def read(lang: str) -> dict[str, str]:
        r = requests.get(
            f"{SKYHOOK}/{lang}/{int(tvdb_id)}/official",
            timeout=20,
            headers={"User-Agent": f"DownStream/{__version__}"},
        )
        r.raise_for_status()
        return {
            f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}": re.sub(r"\s+", " ", str(e["title"])).strip()
            for e in r.json().get("episodes") or []
            if e.get("title") and e.get("seasonNumber") is not None
        }

    titles = read(language)
    if not titles:  # SkyHook sometimes answers a series without its titles (fetching them): asked once more, never kept
        time.sleep(2)
        if not (titles := read(language)):
            return {}
    # An episode not translated yet may come with its English title: kept, it would read as a French title and
    # contradict the service's own (Ted Lasso's new season on a French Apple TV+); only true translations stay
    if language != "eng":
        english = read("eng")
        titles = {code: name for code, name in titles.items() if name.casefold() != english.get(code, "").casefold()}
    cache[key] = {"checked": datetime.now(timezone.utc).isoformat(), "titles": titles}
    write_atomic(cache_path, json.dumps(cache))
    return titles


TITLE_NUMBER = re.compile(r"(?:^|\D)(\d+)$")  # a plain title's last number: "… part 2", "… episode 2", "… 2"
# "… part two" ends a number too; after a tens word ("twenty one", 21) it is no number of its own
TITLE_NUMBER_WORD = re.compile(
    rf"(?:^|\b(twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety) | )({'|'.join(NUMBER_WORDS)})$"
)


@functools.lru_cache(maxsize=1 << 16)  # the same pairs again at the "enough" count, each probe
def same_title(a: str, b: str) -> bool:
    """Two plain titles naming the same episode: a longer one when close (accents, a typo) or one holds the
    other; a short one (a country, under 8 letters) when the same, or spelt alike from the same start (Serbie,
    Serbia) but never merely close (Mali, Malibu; Chili, Chine)."""
    if parts_conflict(a, b):
        return False
    numbers = [last_number(a), last_number(b)]
    if None not in numbers and numbers[0] != numbers[1]:
        # "the ambush part 1" is never "the ambush part 2", nor "rape on trial episode 1" "… episode 2" (0.96
        # alike: each fitted both Sonarr episodes, so neither was matched), however close the rest (by mj23au)
        return False
    if a == b:
        return True
    # compared for every pair of the service's and Sonarr's episodes: the cheap bounds first, before building a
    # matcher (its constructor indexes b, the cost of a long series: 1000 episodes asked a million pairs)
    short = min(len(a), len(b)) < 8
    if short and a[:4] != b[:4]:
        return False
    if not short and (a in b or b in a):
        return True
    at = 0.82 if short else 0.85
    if 2 * min(len(a), len(b)) / (len(a) + len(b)) < at:  # real_quick_ratio(): the lengths alone rule it out
        return False
    if 2 * sum((letters(a) & letters(b)).values()) / (len(a) + len(b)) < at:  # quick_ratio(): the letters they share
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= at


def same_stories(a: tuple[str, ...], b: tuple[str, ...], like) -> bool:
    """Two titles joining the same stories, in any order: as many, each story of one answering one story of the other
    (`like` says when two stories are one), none answering two."""
    if len(a) != len(b):
        return False
    answers: dict[int, int] = {}  # a story of b -> the story of a it answers

    def place(i: int, tried: set[int]) -> bool:
        """Give a's story i one of b's: a free one, or one whose story of a can take another. Each of b's is tried
        once a story, not once an order: many stories alike cost their square, not their factorial."""
        for j, story in enumerate(b):
            if j not in tried and like(a[i], story):
                tried.add(j)
                if j not in answers or place(answers[j], tried):
                    answers[j] = i
                    return True
        return False

    return all(place(i, set()) for i in range(len(a)))


def spelt_alike(a: str, b: str) -> bool:
    """Two stories that are one once their spaces are set aside: "runaround" is "the run around"."""
    return same_title(a, b) or (
        not parts_conflict(a, b)
        and last_number(a) == last_number(b)
        and same_title(a.replace(" ", ""), b.replace(" ", ""))
    )


def not_another(a: str, b: str) -> bool:
    """Whether two plain titles under the same number can be one episode's. A weaker question than same_title's,
    which finds a title's episode anywhere in a series: here a title that is the other's first or last words says
    no other episode ("wedding" and "the wedding", "cactus" and "cactus hour"), nor one spelt with other spaces
    ("sea dog", "seadog"). One with another number does ("the ambush", "the ambush part 2")."""
    if same_title(a, b) or spelt_alike(a, b):
        return True
    few, many = sorted((a.split(), b.split()), key=len)
    return (
        bool(few)
        and not parts_conflict(a, b)
        and last_number(a) == last_number(b)
        and few in (many[: len(few)], many[-len(few) :])
    )


@functools.lru_cache(maxsize=1 << 14)
def letters(title: str) -> collections.Counter:
    return collections.Counter(title)


PART_IN_TITLE = re.compile(r"\bpart (\d+)\b")
TRAILING_PART = re.compile(r" part \d+$")
UNTRUSTED_PAIRS_FROM = 5

TITLE_LANGUAGE_WORDS = {
    lang: frozenset(words.split())
    for lang, words in {
        "en": (
            "the of to and for with from that this into your our his her you we they "
            "who what when where how not was were are is have has but or by out over "
            "under about after before down back my it its an up off all on at"
        ),
        "fr": (
            "le la les un une des du de au aux et ou dans pour avec sur par pas plus "
            "que qui quoi ce cette ces mon ma mes son sa ses notre votre leur leurs "
            "nous vous est sont tout tous sans chez vers sous entre mais ne se à où "
            "être pilote"
        ),
        "de": (
            "der die das den dem ein eine einen einem einer und oder für mit von vom "
            "zu zum zur auf aus bei nach über unter durch gegen ohne nicht ist sind "
            "war wie was wer wo ich wir mein sein im am ins ans"
        ),
        "es": (
            "el los las un una unos unas del de en con por para sin sobre entre hacia "
            "desde que quien como donde cuando mi mis su sus es son todo todos más "
            "muy pero al qué cómo dónde"
        ),
        "it": (
            "il lo la gli le un uno una del dello della dei degli delle di da dal "
            "dalla ed nel nella con su sul sulla per tra fra che chi come dove quando "
            "non più mio mia suo tutto è sono"
        ),
        "pt": (
            "os as um uma uns umas do da dos das de em no na nos nas com por pelo "
            "pela para sem sobre entre que quem como onde quando não mais muito mas "
            "ao aos à às meu minha seu sua é são tudo todos"
        ),
        "nl": (
            "de het een van en op te voor met aan uit bij naar over door onder tegen "
            "zonder niet zijn was wie wat waar hoe mijn ons hun alle"
        ),
        "pl": (
            "na do od po za przed nad pod przez bez dla nie się to jest jak co kto "
            "gdzie kiedy albo lub ale czy ten ta te mój twój jego jej nasz wszystko"
        ),
        "sv": ("och på för med av från till om det den de en ett som inte är var att eller men över under ut upp"),
        "da": ("og på med af fra til om det den de en et som ikke er var eller men over under ud op"),
        "no": ("og på med av fra til om det den de en et som ikke er var eller men over under ut opp"),
        "fi": ("ja on ei se kun tai mutta niin oli hän me he sen ovat että kuin vain myös kaikki"),
    }.items()
}
FRENCH_ELISION = re.compile(r"\b(?:l|d|qu|j|c|n|s|m|t)['’][a-zà-ÿ]", re.IGNORECASE)
TITLE_ACCENTS = re.compile(r"[àâäçéèêëîïôöùûüÿœæñáíóúüßåøąćęłńśźż]", re.IGNORECASE)
TITLE_WORDS = re.compile(r"[a-zà-ÿąćęłńśźż]+", re.IGNORECASE)


def title_language(titles: list[str]) -> str | None:
    """Rough language tag for a list of episode titles, or None when unclear ("non-en" when clearly non-English
    by accents or tied non-English function words)."""
    counts = {lang: 0 for lang in TITLE_LANGUAGE_WORDS}
    accented = 0
    total = 0
    for raw in titles:
        if not raw or not usable_title(raw):
            continue
        total += 1
        low = raw.lower()
        if TITLE_ACCENTS.search(low):
            accented += 1
        if FRENCH_ELISION.search(low):
            counts["fr"] += 2
        for word in TITLE_WORDS.findall(low):
            for lang, vocab in TITLE_LANGUAGE_WORDS.items():
                if word in vocab:
                    counts[lang] += 1
    ranked = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
    best_lang, best_score = ranked[0]
    second_score = ranked[1][1]
    if best_lang == "en":
        if best_score >= 3 and best_score > second_score:
            return "en"
    elif best_score >= 3 and best_score > counts["en"]:
        return best_lang if best_score > second_score else "non-en"
    if accented >= 2 and accented * 5 >= total:
        return "non-en"
    return None


def same_language(service_titles: list[str], sonarr_titles: list[str]) -> bool:
    """Whether both sides' episode titles positively detect as the same language, so near-zero title agreement
    points to another programme rather than untranslated or placeholder titles."""
    a, b = title_language(service_titles), title_language(sonarr_titles)
    return bool(a and a == b and a != "non-en")


def crossover_part(raw_name: str | None, plain_target: str) -> bool:
    """Whether a slash-joined crossover name's first story equals Sonarr's title without its part number."""
    first = first_story(raw_name)
    return bool(
        first
        and TRAILING_PART.search(plain_target)
        and not parts_conflict(usable_title(raw_name), plain_target)
        and first == TRAILING_PART.sub("", plain_target)
    )


@functools.lru_cache(maxsize=1 << 14)
def part_numbers(title: str) -> tuple[int, ...]:
    return tuple(int(n) for n in PART_IN_TITLE.findall(title))


def parts_conflict(a: str, b: str) -> bool:
    pa, pb = part_numbers(a), part_numbers(b)
    if not (pa and pb):
        return False
    return pa != pb if len(pa) == len(pb) else not (set(pa) & set(pb))


@functools.lru_cache(maxsize=1 << 14)
def last_number(title: str) -> int | None:
    if m := TITLE_NUMBER.search(title):
        return int(m[1])
    if (m := TITLE_NUMBER_WORD.search(title)) and not m[1]:
        return NUMBER_WORDS.index(m[2]) + 1
    return None


def titles_of(sonarr_eps: list[dict], tmdb_eps: list[dict], own: bool = True, plain=usable_title) -> dict[int, set]:
    """Every title a Sonarr episode goes by, plain (or as `plain` makes it, `stories` for their stories): Sonarr's
    (unless own is false), and TMDB's in each language for the episode TMDB airs that day; two aired the same day
    (Futurama's S11E01 and E02) are told apart by TMDB's number."""
    by_date: dict[str, list[dict]] = {}
    for e in sonarr_eps:
        if e.get("airDate"):
            by_date.setdefault(e["airDate"], []).append(e)
    titles = {e["id"]: {plain(e.get("title"))} if own else set() for e in sonarr_eps}
    for t in tmdb_eps:
        if t.get("episodeId") in titles:  # a title for that very episode (TVDB's website, in your language)
            titles[t["episodeId"]] |= {plain(n) for n in t.get("names") or []}
            continue
        same_day = by_date.get(t.get("air_date") or "") or []
        if len(same_day) > 1:
            same_day = [
                e
                for e in same_day
                if (e.get("seasonNumber"), e.get("episodeNumber")) == (t.get("season"), t.get("number"))
            ]
        if len(same_day) == 1:
            titles[same_day[0]["id"]] |= {plain(n) for n in t.get("names") or [t.get("name")]}
    return {id_: {t for t in names if t} for id_, names in titles.items()}


def match_by_title(service_eps: list[dict], sonarr_eps: list[dict], tmdb_eps: list[dict]) -> dict[str, dict]:
    """The service's episodes found in Sonarr by their title: service episode ("S26E11", or "S26E12" for all
    its parts) -> {"episodeId", "name"}, and "added" for one only the two last rules below found. The title is looked for in Sonarr's own titles (TVDB's) and in TMDB's,
    whose air date gives the episode in Sonarr. A title that fits two episodes, or that two of the service's
    episodes share, finds nothing; of several that fit a title joining stories with "/", the one its first story
    names is taken. Two more rules then name an episode for a title that found none so, among the episodes still
    free, so they only add to what the whole titles find. A title that is exactly what Sonarr itself calls one
    episode names it, when the others fit only through a title TMDB dates to them (#321). And a title that joins
    stories is looked for by them, by the most exact evidence there is: the same stories in any order, else stories
    that are alike, else stories spelt with other spaces (#322)."""
    named = [(title, id_) for id_, titles in titles_of(sonarr_eps, tmdb_eps).items() for title in titles]
    # what Sonarr itself calls an episode: its title, and TVDB's for that very episode, never TMDB's guess by air date
    own = titles_of(sonarr_eps, [t for t in tmdb_eps if t.get("episodeId")])
    owners: dict[str, set] = {}
    for id_, titles in own.items():
        for title in titles:
            owners.setdefault(title, set()).add(id_)
    key = lambda t: f"S{t['season']:02}E{t['number']:02}"
    keys_by_name: dict[str, set] = {}
    for t in service_eps:
        keys_by_name.setdefault(usable_title(t.get("name")), set()).add(key(t))
    exact: dict[int, set] = {}  # a Sonarr episode -> the service's names that are its very title
    for title, id_ in named:
        if title in keys_by_name:
            exact.setdefault(id_, set()).add(title)

    def elsewhere(id_: int, name: str, by_own: bool = False) -> bool:
        """Whether an episode has its very title elsewhere on the service, so is that one, not `name`. For one `name`
        fits by Sonarr's own title, a title TMDB dates to it that Sonarr gives another episode is not its very title:
        where the two disagree Sonarr's holds (#103)."""
        very = {
            title
            for title in exact.get(id_, ())
            if not by_own or title in own[id_] or not owners.get(title, set()) - {id_}
        }
        return bool(very) and name not in exact[id_]

    def one_of(t: dict, name: str, ids: set[int], by_own: set[int] | frozenset[int] = frozenset()) -> set[int]:
        """Of several episodes a title fits, the one it names, when it names one (`by_own`: those it fits by Sonarr's
        own title)."""
        if len(ids) > 1:
            # one that has its very title elsewhere on the service is that one, not this: iPlayer's "Back on the
            # Psych Ward" fits Sonarr's "Back in the Psych Ward" and "On the Psych Ward", the latter its own S01E17
            # (by mj23au)
            ids = {i for i in ids if not elsewhere(i, name, i in by_own)}
        if len(ids) > 1 and (first := first_story(t.get("name"))):
            # stories joined by "/" hold both their titles: the first names the episode (9Now's RBT Ep 166 is
            # "Pretty Little Penny", its second story a 2024 episode's); none so named, nothing is picked as before.
            # An episode titled with the whole of it comes first: it is that one, not an older one named by a story
            ids = next(
                (pick for want in (name, first) if (pick := {i for title, i in named if title == want and i in ids})),
                ids,
            )
        return ids

    def agreed(found: dict[str, list]) -> dict[str, dict]:
        """The service episodes found: every part of one names the same Sonarr episode, which no other one names."""
        matches = {
            k: {
                "episodeId": hits[0][1],
                "name": re.sub(
                    r"\s*\(\s*\d+\s*/\s*\d+\s*\)$",
                    "",
                    (hits[0][2] or "")[:300].rstrip(),
                ),
            }
            for k, hits in found.items()
            if len({h[1] for h in hits}) == 1
        }
        claims = collections.Counter(m["episodeId"] for m in matches.values())
        return {
            k: m for k, m in matches.items() if claims[m["episodeId"]] == 1
        }  # one Sonarr episode, two of theirs: neither

    def found_in(ids_by_title) -> dict[str, list]:
        found: dict[str, list] = {}
        for t, ids in ids_by_title:
            if len(ids) == 1:
                found.setdefault(key(t), []).append((t.get("part"), next(iter(ids)), t.get("name")))
        return found

    listed = [(t, name) for t in service_eps if (name := usable_title(t.get("name"))) and len(keys_by_name[name]) == 1]

    part_clashes = lambda name, id_: any(parts_conflict(name, ot) for ot in own.get(id_, ()))

    def fits_title(t: dict, name: str) -> list[tuple[str, int]]:
        hits = [(other, id_) for other, id_ in named if same_title(name, other) and not part_clashes(name, id_)]
        if (first := first_story(t.get("name"))) and len(first) >= 8 and last_number(first) != last_number(name):
            seen = {id_ for _, id_ in hits}
            hits.extend(
                (other, id_)
                for other, id_ in named
                if other == first
                and id_ not in seen
                and not elsewhere(id_, name, other in own[id_])
                and not part_clashes(name, id_)
            )
        return hits

    fits = [fits_title(t, name) for t, name in listed]
    # only a fit by the very words of Sonarr's own title outranks a TMDB-dated one: "Back in the Psych Ward" merely
    # alike to the service's "Back on the Psych Ward" must not hold on to an episode against Sonarr's exact one (#103)
    whole = [
        one_of(
            t,
            name,
            {id_ for _, id_ in hits},
            {id_ for other, id_ in hits if other in own[id_] and other in (name, first_story(t.get("name")))},
        )
        for (t, name), hits in zip(listed, fits)
    ]
    matches = agreed(found_in((t, ids) for (t, _), ids in zip(listed, whole)))
    # Left over: Sonarr's title as the last part of the service's ("Brazil" for iPlayer's "Investigates: Sex in
    # Strange Places: Brazil"), when that part is the whole of one Sonarr title still unmatched, no number in it, and
    # no other service title ends so (by mj23au)
    taken = {m["episodeId"] for m in matches.values()}
    tails: dict[int, list] = {}
    for t in service_eps:
        if key(t) in matches or ":" not in str(t.get("name") or ""):
            continue
        tail = usable_title(str(t["name"]).rsplit(":", 1)[1])
        if not tail or re.search(r"\d", tail):
            continue
        ids = {id_ for title, id_ in named if title == tail and id_ not in taken}
        if len(ids) == 1:
            tails.setdefault(ids.pop(), []).append(t)
    for id_, ts in tails.items():
        if len({key(t) for t in ts}) == 1:
            matches[key(ts[0])] = {
                "episodeId": id_,
                "name": str(ts[0].get("name") or "")[:300].rstrip(),
            }

    # What follows only adds to the above: for a service episode none of whose parts named an episode, and never an
    # episode already named, even by a title that lost it to another
    settled = set(matches) | {key(t) for (t, _), ids in zip(listed, whole) if len(ids) == 1}
    taken = {m["episodeId"] for m in matches.values()} | {next(iter(ids)) for ids in whole if len(ids) == 1}
    open_ = [i for i, ((t, _), ids) in enumerate(zip(listed, whole)) if len(ids) != 1 and key(t) not in settled]
    specials = {e["id"] for e in sonarr_eps if e.get("seasonNumber") == 0}
    for i in open_:  # the one fit through Sonarr's own title, when that title is the name itself (#321)
        name, sure = (
            listed[i][1],
            whole[i] & {id_ for other, id_ in fits[i] if other in own[id_]},
        )
        if len(sure) == 1 and name in own[next(iter(sure))] and not sure & taken:
            whole[i] = sure
            continue
        # one regular episode's exact own title beats season 0 specials whose longer titles only contain it (#340)
        if len(whole[i]) > 1 and not first_story(listed[i][0].get("name")):
            exact_regular = {id_ for id_ in whole[i] if id_ not in specials and name in own[id_]}
            rivals = whole[i] - exact_regular
            if (
                len(exact_regular) == 1
                and rivals
                and not exact_regular & taken
                and all(
                    r in specials
                    and (hits_r := [other for other, id_ in fits[i] if id_ == r])
                    and all(other != name and name in other for other in hits_r)
                    for r in rivals
                )
            ):
                whole[i] = exact_regular
    taken |= {next(iter(whole[i])) for i in open_ if len(whole[i]) == 1}
    told = [(story, id_) for id_, titles in titles_of(sonarr_eps, tmdb_eps, plain=stories).items() for story in titles]
    by_stories: dict[tuple, list] = {}
    for story, id_ in told:
        by_stories.setdefault(tuple(sorted(story)), []).append(id_)
    for i in open_:
        (t, name), mine = listed[i], stories(listed[i][0].get("name"))
        if len(whole[i]) != 1 and mine:
            # by its stories, at the first level that finds any: an alike spelling never replaces an exact one, even
            # one that is not free (already named, or its very title another of the service's: both claiming it would
            # lose it for both). Then nothing is taken in its place
            levels = (
                lambda: by_stories.get(tuple(sorted(mine)), []),
                lambda: [id_ for story, id_ in told if same_stories(mine, story, same_title)],
                lambda: [id_ for story, id_ in told if same_stories(mine, story, spelt_alike)],
            )
            best = next((hits for level in levels if (hits := level())), [])
            whole[i] = one_of(
                t,
                name,
                {id_ for id_ in best if id_ not in taken and not elsewhere(id_, name) and not part_clashes(name, id_)},
            )
    # marked, so the caller can tell what it knew before from what was added
    return {
        **matches,
        **{k: {**m, "added": True} for k, m in agreed(found_in((listed[i][0], whole[i]) for i in open_)).items()},
    }


def list_titles(show: dict) -> list[dict]:
    """The series' titles on its service, with its profile, proxy and service options: nothing downloaded."""
    coord = sonarr_sync.current_coordinator()
    cfg = read_config()
    eng = coord.engine
    params = sonarr_sync.serve_params(show, cfg, eng)
    return eng.catalogue.list_titles(show["service"], str(show["title"]), options=params).titles


SEASON_MAP_FROM = 3  # episodes listed, at least, for a season map to be suggested


def season_map_holds(season: int, theirs: int, every: list[dict], available: dict) -> bool:
    """A suggested map (Sonarr's `season` as the service's `theirs`) worth offering: Sonarr's season has aired, and
    the service's season isn't already where another Sonarr season's episodes are found. Without dates, the latest
    seasons are paired in order: a season Sonarr announces and the service hasn't got yet shifted every one by one
    (Silo's 4 as 3, 3 as 2, 2 as 1, though its seasons 1 to 3 are found under their own numbers)."""
    now = datetime.now(timezone.utc).isoformat()
    if not any(e["seasonNumber"] == season and (e.get("airDateUtc") or "9") <= now for e in every):
        return False
    owner = {e["id"]: e["seasonNumber"] for e in every}
    return all(owner.get(i) == season for i, m in available.items() if int(m["service"][1:].split("E")[0]) == theirs)


def titled_elsewhere(season: int, theirs: int, every: list[dict], available: dict) -> bool:
    """A suggested map (Sonarr's `season` as the service's `theirs`) that the titles contradict: an episode of that
    season found by its very title under another number than the map would ask. A flat page (iPlayer's Stacey
    Dooley: 27 unnumbered one-offs as S01, three as S02, no dates) had the latest seasons paired in order, 9 as 1 and
    10 as 2, while S10E01's title is its S01E27 and S09E03's its S01E26, not S01E03 (by mj23au)."""
    for e in every:
        m = available.get(e["id"]) if e["seasonNumber"] == season else None
        if (
            m
            and m.get("match") == "title"
            and m.get("same")
            and m["service"].split(".")[0] != f"S{theirs:02}E{e['episodeNumber']:02}"
        ):
            return True
    return False


SEASON_STEM = re.compile(
    r"\s*[-:,]?\s*(?:\(\s*(?:part\s*)?\d+\s*\)|(?:part|episode|ep\.?|chapter)\s*\d+|\d+)\s*$",
    re.IGNORECASE,
)


def season_stem(titles: list) -> str:
    """The show's own name in a season's episode titles, when most of them share it once numbered off: "Apollo Has
    Fallen (3)" -> "Apollo Has Fallen". "" when no name stands out (titles of their own, "Pilot", "The Ride")."""
    stems = [SEASON_STEM.sub("", str(t or "")).strip(" -:,") for t in titles]
    stems = [s for s, t in zip(stems, titles) if s and s != str(t or "").strip()]  # only titles that had a number
    if not stems:
        return ""
    best = max(set(stems), key=stems.count)
    return best if stems.count(best) * 2 > len(titles) and len(best) >= 4 and usable_title(best) else ""


def page_of_season(show: dict, name: str, aired: int) -> dict | None:
    """A show of its own on the series' service for one of its seasons: one search result of that very name, not the
    series' own page, whose listing holds at least half of the season's aired episodes in one of its seasons."""
    try:
        params = sonarr_sync.sign_in_params(show, read_config())
        found = sonarr_sync.current_coordinator().engine.catalogue.search(show["service"], name, options=params)
    except EngineError as e:
        print(f"Search {show['service']} for {name!r}: {no_credentials(e)}", flush=True)
        return None
    same = [
        r
        for r in found.results
        if title_key(str(r.get("title") or "")) == title_key(name)
        and (r.get("url") or r.get("id"))
        and str(r.get("url") or r.get("id")) != str(show.get("title"))
    ]
    if len(same) != 1:
        return None
    url = str(same[0].get("url") or same[0].get("id"))
    try:
        listed = [t for t in list_titles({**show, "title": url}) if t.get("type") == "episode"]
    except (EngineError, requests.RequestException):
        return None
    counts: dict[int, int] = {}
    for t in listed:
        counts[int(t.get("season") or 0)] = counts.get(int(t.get("season") or 0), 0) + 1
    if not counts:
        return None
    season, count = max(counts.items(), key=lambda kv: kv[1])
    return (
        {
            "url": url,
            "name": str(same[0].get("title") or name),
            "count": count,
            **({"season": season} if season != 1 else {}),
        }
        if count * 2 >= aired
        else None
    )


def suggest_pages(
    show: dict,
    series_id: int,
    found: dict,
    pages: dict,
    *,
    inst: Mapping | None = None,
) -> dict:
    """Sonarr seasons aired and found nowhere on the page, with the show of their own the service has for them, by
    their episode titles' name (Has Fallen's S02, "Apollo Has Fallen (1)…(8)", is SBS's "Apollo Has Fallen"): the
    Episodes tab offers it. Only when asked from the page: a search and a listing for each such season (by mj23au)."""
    now = datetime.now(timezone.utc).isoformat()
    seasons: dict[int, list] = {}
    client = sonarr_sync._sonarr_client()
    target = sonarr_sync.sonarr_target(inst)
    for e in client.episodes(target, series_id=series_id) if series_id else []:
        if e["seasonNumber"] > 0 and e.get("airDateUtc") and e["airDateUtc"] <= now:
            seasons.setdefault(e["seasonNumber"], []).append(e)
    out = {}
    missing = [
        (s, eps)
        for s, eps in sorted(seasons.items())
        if s not in pages and not any(e["id"] in found["available"] for e in eps)
    ]
    for season, eps in missing[
        -2:
    ]:  # ponytail: the latest two only, a long series the service has little of asks no more
        if (name := season_stem([e.get("title") for e in eps])) and (page := page_of_season(show, name, len(eps))):
            out[str(season)] = page
    return out


def probe_series(
    show: dict,
    series_id: int,
    title: str = "",
    discover: bool = False,
    *,
    inst: Mapping | None = None,
) -> dict:
    """List the series on its service (nothing downloaded) and check the next episodes against Sonarr. A season on a
    page of its own (season_pages) is checked against that page alone, and the main page against the rest (by mj23au)."""
    started = time.time_ns()
    found = _probe_series(show, series_id, title, discover, inst=inst)
    found["_probe_started"] = started
    return found


def _probe_single_source(
    show: dict,
    series_id: int,
    title: str,
    discover: bool,
    *,
    inst: Mapping | None = None,
) -> dict:
    inst_kw = {"inst": inst} if inst is not None else {}
    pages = {int(k): v for k, v in (show.get("season_pages") or {}).items() if (v or {}).get("url")}
    if show.get("page_of"):
        return probe_one(show, series_id, title, {"only": {int(show["page_of"])}}, **inst_kw)
    if not pages:
        found = probe_one(show, series_id, title, None, **inst_kw)
        if discover:
            found["page_suggest"] = suggest_pages(show, series_id, found, pages, **inst_kw)
        return found
    found = probe_one(show, series_id, title, {"not": set(pages)}, **inst_kw)
    found["pages"] = {}
    for season in sorted(pages):
        try:
            part = probe_one(
                sonarr_sync.season_page(show, season),
                series_id,
                title,
                {"only": {season}},
                **inst_kw,
            )
        except (EngineError, requests.RequestException, ValueError) as e:
            if getattr(e, "retry_after", 0):
                raise  # serve's limit: no other page asked now
            found["pages"][str(season)] = {
                "url": pages[season]["url"],
                "error": no_credentials(e)[:200],
            }
            continue
        found["available"].update({i: {**match, "page": season} for i, match in part["available"].items()})
        if part.get("number_conflicts"):
            found["number_conflicts"] = sorted(set(found.get("number_conflicts", ())).union(part["number_conflicts"]))
        found["titles"] += [
            {**t, "page": season} for t in part["titles"]
        ]  # by the page's own numbering, for the page's preview
        found["checks"] = sorted(found["checks"] + part["checks"], key=lambda c: c.get("air") or "")[-4:]
        found["pages"][str(season)] = {
            "url": pages[season]["url"],
            "count": part["count"],
            "series": part.get("series"),
        }
    if discover:
        found["page_suggest"] = suggest_pages(show, series_id, found, pages, **inst_kw)
    return found


def _build_per_source_probe_entry(src: Mapping, part: Mapping) -> dict:
    return {
        "service": src["service"],
        "title": str(src["title"]),
        "available": part["available"],
        "titles": part["titles"],
        "count": part["count"],
        "series": part.get("series"),
        **({"pages": part["pages"]} if part.get("pages") else {}),
        **({"untrusted": True} if part.get("untrusted") else {}),
        **({"number_conflicts": part["number_conflicts"]} if part.get("number_conflicts") else {}),
        **({"local_titles": part["local_titles"]} if part.get("local_titles") else {}),
        **({"titled": part["titled"]} if part.get("titled") else {}),
        **({"titlesAgree": part["titlesAgree"]} if "titlesAgree" in part else {}),
        **({"checks": part["checks"]} if part.get("checks") else {}),
    }


def _merge_multi_source_probe(
    ordered: Sequence[Mapping],
    per_source: Mapping[str, Mapping],
    *,
    str_keys: bool = False,
) -> dict:
    merged_available: dict = {}
    merged_titles: list[dict] = []
    seen_title_keys: set[tuple[str, object]] = set()
    merged_local_titles: dict = {}
    merged_titled: set[str] = set()
    merged_conflicts: set[int] = set()
    checks_by_code: dict[str, dict] = {}
    ok_parts: list[Mapping] = []
    series_name = None

    unique_tags = sources.unique_service_tags(ordered)
    for src in ordered:
        tag = src["service"]
        entry = sources.lookup_source_entry(
            per_source, tag, src["title"], unique_services=unique_tags, catalog=sources.listing_key(src)[1]
        )
        if not isinstance(entry, Mapping) or entry.get("error"):
            continue
        ok_parts.append(entry)
        if series_name is None and entry.get("series"):
            series_name = entry["series"]
        for ep_id, match in (entry.get("available") or {}).items():
            key = str(ep_id) if str_keys else ep_id
            if key not in merged_available:
                merged_available[key] = {**match, "source": tag}
        for t in entry.get("titles") or []:
            tkey = (str(t.get("key") or ""), t.get("part"))
            if tkey not in seen_title_keys:
                seen_title_keys.add(tkey)
                merged_titles.append({**t, "service": tag})
        for ep_id, loc in (entry.get("local_titles") or {}).items():
            key = str(ep_id) if str_keys else ep_id
            merged_local_titles.setdefault(key, loc)
        merged_titled.update(entry.get("titled") or ())
        merged_conflicts.update(int(c) for c in (entry.get("number_conflicts") or ()) if str(c).isdigit())
        for chk in entry.get("checks") or []:
            code = str(chk.get("sxxeyy") or "")
            if not code:
                continue
            existing = checks_by_code.get(code)
            if existing is None or (not existing.get("found") and chk.get("found")):
                checks_by_code[code] = {**chk, "source": tag}

    covered_ids = {int(k) for k in merged_available if str(k).isdigit()}
    merged_conflicts.difference_update(covered_ids)
    seasons_count: dict[int, int] = {}
    for t in merged_titles:
        m = re.match(r"^S(\d+)", str(t.get("key") or ""))
        if m:
            s_num = int(m.group(1))
            seasons_count[s_num] = seasons_count.get(s_num, 0) + 1
    merged_checks = sorted(checks_by_code.values(), key=lambda c: c.get("air") or "")[-4:]
    return {
        "available": merged_available,
        "titlesAgree": any(part.get("titlesAgree", True) for part in ok_parts) if ok_parts else True,
        "untrusted": all(part.get("untrusted") for part in ok_parts) if ok_parts else False,
        **({"number_conflicts": sorted(merged_conflicts)} if merged_conflicts else {}),
        "titled": sorted(merged_titled),
        "local_titles": merged_local_titles,
        "titles": merged_titles,
        "series": series_name,
        "count": len(merged_titles),
        "seasons": [{"season": k, "episodes": v} for k, v in sorted(seasons_count.items())],
        "checks": merged_checks,
        "season_map": {},
        "sources": dict(per_source),
    }


def _probe_series(
    show: dict,
    series_id: int,
    title: str,
    discover: bool,
    *,
    inst: Mapping | None = None,
) -> dict:
    inst_kw = {"inst": inst} if inst is not None else {}
    if not sonarr_sync.is_multi_source(show):
        return _probe_single_source(sources.materialize_single_source(show), series_id, title, discover, **inst_kw)
    config = _read_config_raw()
    ordered = sources.ordered_sources(show, config)
    unique_tags = sources.unique_service_tags(ordered)
    per_source: dict[str, dict] = {}
    ok_count = 0
    last_error: Exception | None = None

    for src in ordered:
        tag = src["service"]
        skey = sources.source_key(tag, src["title"], unique_services=unique_tags, catalog=sources.listing_key(src)[1])
        try:
            part = _probe_single_source(src, series_id, title, False, **inst_kw)
        except (EngineError, requests.RequestException, ValueError) as e:
            if getattr(e, "retry_after", 0):
                raise  # serve's limit: no other source asked now
            last_error = e
            per_source[skey] = {
                "service": tag,
                "title": str(src["title"]),
                "available": {},
                "titles": [],
                "count": 0,
                "series": None,
                "error": no_credentials(e)[:200],
            }
            continue
        ok_count += 1
        per_source[skey] = _build_per_source_probe_entry(src, part)

    if ok_count == 0 and last_error is not None:
        raise last_error

    return _merge_multi_source_probe(ordered, per_source)


def probe_one(
    show: dict,
    series_id: int,
    title: str,
    seasons: dict | None,
    *,
    inst: Mapping | None = None,
) -> dict:
    """probe_series for one page: Sonarr's episodes all, or {"only": seasons} or {"not": seasons}."""
    titles = list_titles(show)
    service_eps = [t for t in titles if t.get("type") == "episode"]
    by_key = {}
    for t in service_eps:
        key = f"S{t['season']:02}E{t['number']:02}" + (f".{t['part']}" if t.get("part") else "")
        by_key[key] = t
        by_key.setdefault(f"S{t['season']:02}E{t['number']:02}", t)  # a split episode answers to its plain number too
    client = sonarr_sync._sonarr_client()
    target = sonarr_sync.sonarr_target(inst)
    all_episodes = client.episodes(target, series_id=series_id) if series_id else []
    every = all_episodes
    if seasons:  # a season on a page of its own is looked for there only
        keep = (lambda n: n in seasons["only"]) if "only" in seasons else (lambda n: n not in seasons["not"])
        every = [e for e in all_episodes if keep(e["seasonNumber"])]
    sonarr_eps_raw = [e for e in every if e["seasonNumber"] > 0]
    sonarr_eps = [
        {
            "season": e["seasonNumber"],
            "air_date": (e.get("airDateUtc") or "")[:10] or None,
        }
        for e in sonarr_eps_raw
    ]
    now = datetime.now(timezone.utc).isoformat()
    aired = sorted(
        (e for e in sonarr_eps_raw if e.get("airDateUtc") and e["airDateUtc"] <= now),
        key=lambda e: e["airDateUtc"],
    )
    coming = sorted(
        (e for e in sonarr_eps_raw if e.get("airDateUtc") and e["airDateUtc"] > now),
        key=lambda e: e["airDateUtc"],
    )
    name = show.get("file_name") or title
    dots = lambda text: re.sub(r"[^\w-]+", ".", text).strip(".")
    checked = aired[-3:] + coming[:1]  # checked below, once the titles are matched
    seasons = {}
    for t in service_eps:
        seasons[t["season"]] = seasons.get(t["season"], 0) + 1
    tmdb_eps = []  # with a TMDB key, its titles too; Sonarr's own always count
    info = client.series(target, series_id) if series_id else {}
    if tmdb_key() and (tmdb_id := info.get("tmdbId")):
        try:
            tmdb_eps = tmdb_episodes(tmdb_id)
        except requests.RequestException as e:
            print(f"TMDB: no titles for {title}: {tmdb_error(e)}", flush=True)
    local = {}  # TVDB's titles in your language, by Sonarr's episode: its own numbering, so no date is needed
    all_local = {}
    scoped_ids = {e["id"] for e in every}
    if info.get("tvdbId"):
        try:
            names = tvdb_titles(info["tvdbId"])
            all_local = {
                e["id"]: names[k]
                for e in all_episodes
                if (k := f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}") in names
            }
            local = {i: n for i, n in all_local.items() if i in scoped_ids}
        except (
            requests.RequestException,
            ValueError,
        ) as e:  # SkyHook down or answering otherwise: without them
            print(f"TVDB: no titles for {title}: {type(e).__name__}", flush=True)
    tmdb_base = tmdb_eps
    tmdb_eps = tmdb_base + [{"episodeId": i, "names": [n]} for i, n in local.items()]
    found = match_by_title(
        service_eps, every, tmdb_eps
    )  # the service's episodes found by their title, whatever their number
    # When scoped to one page's seasons, service numbers whose titles name another season's episode still belong to it
    other_titled: set[str] = set()
    if len(every) < len(all_episodes):
        all_tmdb = tmdb_base + [{"episodeId": i, "names": [n]} for i, n in all_local.items()]
        other_titled = {
            k
            for k, m in match_by_title(service_eps, all_episodes, all_tmdb).items()
            if m["episodeId"] not in scoped_ids
        }
        if other_titled:
            found = {k: m for k, m in found.items() if k not in other_titled}
    # the titles its two last rules added are laid over the result at the end: until then every episode is found as
    # before them, so an added title names its own episode and changes how no other is found
    added = {key: m for key, m in found.items() if m.get("added")}
    by_title = {key: m for key, m in found.items() if key not in added}
    titled = {m["episodeId"]: key for key, m in by_title.items()}
    # The service's titles meet ours often enough (a language in common): one that meets none of an episode's
    # titles then says another episode, whatever its number (RMC+'s S01E03 "France" is not TVDB's "Mali").
    names = [n for t in service_eps if (n := usable_title(t.get("name")))]
    enough = lambda hits: hits >= 3 and hits >= len(names) / 4
    # ...and they say so where both number an episode alike: most of those pairs then bear the same title. Words
    # alike in two languages (Jimmy, Danger, Surprise) meet often enough on a French Disney+ against English titles
    # (Shifting Gears), yet its "Aménagements" is Sonarr's "Accommodations" under the very same number
    pair_rows = [
        (raw_a, raw_b, a, b)
        for e in every
        if (
            raw_a := (
                by_key.get(sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]) or "") or {}
            ).get("name")
        )
        and (a := usable_title(raw_a))
        and (raw_b := e.get("title"))
        and (b := usable_title(raw_b))
    ]
    # ...unless the titles that do meet sit mostly under other numbers: then the numbering differs, not the language
    # (RMC+'s J'irai dormir chez vous: "Mali" is Sonarr's S01E03 and its S17E02), and a title still says another episode
    own_key = {e["id"]: sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]) for e in every}
    moved = sum(key.split(".")[0] != (own_key.get(m["episodeId"]) or "").split(".")[0] for key, m in by_title.items())
    crossover_keys = {
        key.split(".")[0]
        for e in every
        if (key := sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]))
        and key.split(".")[0] not in by_title
        and (raw_a := (by_key.get(key) or {}).get("name"))
        and (b := usable_title(e.get("title")))
        and crossover_part(raw_a, b)
    }
    agreeing = (
        not pair_rows
        or 2 * sum(same_title(a, b) or crossover_part(raw_a, b) for raw_a, _, a, b in pair_rows) >= len(pair_rows)
        or 2 * moved > len(by_title)
    )
    comparable = enough(len(by_title) + len(crossover_keys)) and agreeing
    # When both sides have enough titled episodes in the same language and almost none agree, the listing is
    # likely another programme (e.g. a spin-off on the same service page): do not trust number matches (#324)
    untrusted = (
        len(pair_rows) >= UNTRUSTED_PAIRS_FROM
        and not enough(len(by_title))
        and sum(not_another(a, b) or crossover_part(raw_a, b) for raw_a, _, a, b in pair_rows) * 10 < len(pair_rows)
        and same_language(
            [raw_a for raw_a, _, _, _ in pair_rows],
            [raw_b for _, raw_b, _, _ in pair_rows],
        )
    )
    # Sonarr's own titles weigh only in the service's language (French, J'irai dormir), not in English against
    # a French Disney+ (Futurama): there, an episode with no French title from TMDB has nothing to contradict.
    ours = {usable_title(e.get("title")) for e in every} - {""}
    known = titles_of(
        every,
        tmdb_eps,
        own=agreeing
        and enough(
            sum(
                any(same_title(n, o) for o in ours)
                for t in service_eps
                if (n := usable_title(t.get("name"))) and f"S{t['season']:02}E{t['number']:02}" not in crossover_keys
            )
            + len(crossover_keys)
        ),
    )
    own_titles = titles_of(every, tmdb_eps)  # for "same": a title match that is the episode's very title, once plain
    own_stories = titles_of(
        every, tmdb_eps, plain=lambda name: tuple(sorted(stories(name)))
    )  # and its very stories, in any order
    mapped = show.get("episode_map") or {}
    available = {}  # every Sonarr episode the service has, for the Episodes tab: by number and title, by title, by number
    number_conflicts: set[int] = set()

    def by_its_title(key: str, match: dict) -> dict:
        # "same": not merely close (by mj23au, #12); the first of its stories counts as its very title too, and so do
        # the same stories in another order (stories only alike do not)
        theirs_name, id_ = match["name"], match["episodeId"]
        same = bool(
            {usable_title(theirs_name), first_story(theirs_name)} & own_titles.get(id_, set())
            or tuple(sorted(stories(theirs_name))) in own_stories.get(id_, set())
        )
        return {
            "service": key,
            "name": theirs_name,
            "match": "title",
            **({"same": True} if same else {}),
        }

    # A season of the service the numbering gives another Sonarr season (Koh-Lanta's S34 as MyTF1's S29) is that one's:
    # Sonarr's own S29 (2023) is not asked there by its number
    claimed = {}
    for k in {e["seasonNumber"] for e in every if e["seasonNumber"] > 0}:
        if (first := sonarr_sync.service_episode(show, k, 1)) and int(first[1:].split("E")[0]) != k:
            claimed[int(first[1:].split("E")[0])] = k
    for e in every:
        sxxeyy = f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
        theirs = sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"])
        hit = by_key.get(theirs or "")
        if e["id"] in titled:
            key = titled[e["id"]]
            available[e["id"]] = by_its_title(key, by_title[key])
        elif (
            hit
            and (theirs or "").split(".")[0] not in by_title
            and claimed.get(int(theirs[1:].split("E")[0]), e["seasonNumber"]) == e["seasonNumber"]
        ):  # nor another season's
            theirs_name = usable_title(hit.get("name"))
            has_part_conflict = bool(
                comparable
                and theirs_name
                and known[e["id"]]
                and any(parts_conflict(theirs_name, t) for t in known[e["id"]])
            )
            clash = has_part_conflict or (
                comparable
                and theirs_name
                and known[e["id"]]
                and not any(not_another(theirs_name, t) or crossover_part(hit.get("name"), t) for t in known[e["id"]])
            )
            if sxxeyy in mapped or (not untrusted and not clash and (theirs or "").split(".")[0] not in other_titled):
                available[e["id"]] = {"service": theirs, "name": hit.get("name")}
            elif has_part_conflict or (theirs or "").split(".")[0] in other_titled:
                number_conflicts.add(e["id"])
    # Numbered from the series' first episode (Netflix's anime: Sonarr's S02E01, the 13th, is its S02E13; a single
    # season on 6play): by Sonarr's absolute number, in the episode's season, else in the first. Only a number no
    # other episode has there, and whose title doesn't say another episode.
    taken = {a["service"] for a in available.values()}
    for e in every:
        absolute = e.get("absoluteEpisodeNumber")
        if (
            e["id"] in available
            or not absolute
            or e["seasonNumber"] < 1
            or f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}" in mapped
        ):
            continue
        for key in dict.fromkeys((f"S{e['seasonNumber']:02}E{absolute:02}", f"S01E{absolute:02}")):
            hit = by_key.get(key)
            theirs_name = usable_title((hit or {}).get("name"))
            # the number here is worked out, not the episode's own: the title must be the episode's (same_title)
            clash = (
                comparable
                and theirs_name
                and known[e["id"]]
                and not any(same_title(theirs_name, t) for t in known[e["id"]])
            )
            if (
                not untrusted
                and hit
                and key not in taken
                and key not in by_title
                and key not in other_titled
                and not clash
            ):
                available[e["id"]] = {
                    "service": key,
                    "name": hit.get("name"),
                    "match": "absolute",
                }
                taken.add(key)
                break
    by_hand = {e["id"] for e in every if f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}" in mapped}
    for (
        key,
        match,
    ) in added.items():  # its service episode is that Sonarr episode's now, and no other's by its number
        had = [id_ for id_, have in available.items() if have["service"].split(".")[0] == key]
        if by_hand & {match["episodeId"], *had}:
            continue  # a number given by hand stands: an added title does not take it, nor move that episode
        for id_ in had:
            del available[id_]
        available[match["episodeId"]] = by_its_title(key, match)
    # A combined listing has one trust flag for its main page. Keep each season page's
    # rejected numbers by Sonarr ID so that a later lookup cannot restore them by number.
    number_conflicts.difference_update(available)
    if untrusted and show.get("page_of"):
        accepted = {i for i, match in available.items() if match.get("match") != "title" or match.get("same")}
        number_conflicts.update(scoped_ids - accepted - by_hand)
    checks = []
    owned = {a["service"] for a in available.values()}
    owned_base = {key.split(".")[0] for key in owned}
    for e in checked:  # as the sync and the Episodes tab find them: by title too, not by number alone (by mj23au)
        sxxeyy = f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
        theirs = sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"])
        if have := available.get(e["id"]):
            theirs, hit = (
                have["service"],
                by_key.get(have["service"]) or {"name": have.get("name")},
            )
        else:
            key = theirs or ""
            taken = (key in owned_base) if "." not in key else (key in owned or key.split(".")[0] in owned)
            hit = (
                None
                if taken or untrusted or e["id"] in number_conflicts or key.split(".")[0] in other_titled
                else by_key.get(key)
            )
        checks.append(
            {
                "sxxeyy": sxxeyy,
                "service": theirs,
                "aired": e["airDateUtc"] <= now,
                "air": e["airDateUtc"],
                "hasFile": e.get("hasFile"),
                "found": bool(hit),
                "name": (hit or {}).get("name"),
                "file": f"{dots(name)}.{sxxeyy}….mkv" if name else None,
            }
        )
    suggested = {
        k: v
        for k, v in suggest_season_map(sonarr_eps, service_eps).items()
        if not titled_elsewhere(k, v, every, available)
    }
    return {
        "available": available,
        # whether the service's titles and Sonarr's agree where both number an episode alike: when they don't, the
        # page offers Sonarr's titles in your language (Sonarr 5)
        "titlesAgree": agreeing,
        "untrusted": untrusted,
        **({"number_conflicts": sorted(number_conflicts)} if number_conflicts else {}),
        # the service's numbers some Sonarr episode's title points to
        "titled": sorted(
            set(by_title)
            | other_titled
            | {a["service"].split(".")[0] for a in available.values() if a.get("match") == "title"}
        ),
        "local_titles": local,  # TVDB's titles in your language, for the page to show over Sonarr's "TBA"
        # everything the service lists, as it numbers it: what a download's own numbering can ask for
        "titles": [
            {
                "key": f"S{t['season']:02}E{t['number']:02}",
                "part": t.get("part"),
                "name": t.get("name"),
            }
            for t in service_eps
        ],
        "series": service_eps[0].get("series_title") if service_eps else None,
        "count": len(service_eps),
        "seasons": [{"season": k, "episodes": v} for k, v in sorted(seasons.items())],
        "checks": checks,
        # never from a listing of one or two episodes: a link to one episode (iPlayer's /episode/) would send a whole
        # Sonarr season to that episode's season
        "season_map": {
            str(k): v
            for k, v in suggested.items()
            if (show.get("season_map") or {}).get(k) != v and season_map_holds(k, v, every, available)
        }
        if len(service_eps) >= SEASON_MAP_FROM and not untrusted
        else {},
    }


SERVICE_LISTS = sonarr_sync.DATA / "service_lists.json"  # legacy path (migrated to state.db cache_entries)
SERVICE_LISTS_STORE = state_db.SERVICE_LISTS_STORE
SERVICE_LIST_EVERY = timedelta(days=7)  # each series' listing is asked again in the background after this
SERVICE_LIST_PAUSE = 2.0  # seconds between two series asked of their services


SERVICE_LIST_FORMAT = 2  # 2: title matches say whether they are the episode's very title ("same", 1.5.0)
SERVICE_LIST_MATCHING = 2  # bump when title-matching rules change: kept listings re-list over a week


def _service_list_updated_at(entry: object) -> str:
    return str(entry.get("checked") or "") if isinstance(entry, Mapping) else ""


def _service_lists_target(
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> tuple[state_db.StateDB, str, Path]:
    if target is None:
        target = sonarr_sync.current_coordinator()
    if isinstance(target, JobCoordinator):
        db = target.state_db()
        return db, SERVICE_LISTS_STORE, db.path.parent / "service_lists.json"
    if isinstance(target, state_db.StateDB):
        return target, SERVICE_LISTS_STORE, target.path.parent / "service_lists.json"
    resolved = Path(target).resolve(strict=False)
    db = state_db.StateDB.for_path(resolved.parent / "state.db")
    store = SERVICE_LISTS_STORE if resolved.name == "service_lists.json" else f"{SERVICE_LISTS_STORE}:{resolved.name}"
    return db, store, resolved


def _ensure_service_lists_migrated(db: state_db.StateDB, store: str, legacy_path: Path) -> None:
    db.ensure_store_migrated(
        store,
        lambda target: target.migrate_json_dict_cache(
            store,
            legacy_path,
            updated_at_fn=_service_list_updated_at,
            value_filter=lambda v: isinstance(v, dict),
        ),
    )


def _read_service_list_entry(
    tvdb: int | str,
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> dict[str, object] | None:
    db, store, legacy_path = _service_lists_target(target)
    try:
        _ensure_service_lists_migrated(db, store, legacy_path)
        entry = db.get_cache_entry(store, str(tvdb))
    except OSError as error:
        print(f"Could not read {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)
        return None
    return entry if isinstance(entry, dict) else None


def _read_service_lists(
    target: JobCoordinator | state_db.StateDB | Path | None = None,
    tvdb_keys: Sequence[str] | None = None,
) -> dict[str, dict[str, object]]:
    db, store, legacy_path = _service_lists_target(target)
    try:
        _ensure_service_lists_migrated(db, store, legacy_path)
        entries = db.get_cache_entries(store, tvdb_keys)
    except OSError as error:
        print(f"Could not read {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)
        return {}
    return {k: v for k, v in entries.items() if isinstance(v, dict)}


def _write_service_list_entry(
    tvdb: int | str,
    entry: Mapping[str, object],
    target: JobCoordinator | state_db.StateDB | Path | None = None,
) -> None:
    db, store, legacy_path = _service_lists_target(target)
    _ensure_service_lists_migrated(db, store, legacy_path)
    payload = dict(entry)
    db.set_cache_entry(store, str(tvdb), payload, updated_at=_service_list_updated_at(payload))


def keep_elsewhere(tvdb: int, show: dict, elsewhere: dict, expected_checked: str, started: int) -> None:
    coord = sonarr_sync.current_coordinator()
    cfg = _read_config_raw()
    db, store, legacy_path = _service_lists_target(coord)
    key = str(tvdb)
    try:
        _ensure_service_lists_migrated(db, store, legacy_path)
        with db.write() as conn:
            listing = db.get_cache_entry_in(conn, store, key)
            if (
                isinstance(listing, dict)
                and same_listing(listing, show, config=cfg)
                and listing.get("checked") == expected_checked
            ):
                if started < listing.get("elsewhere_started", 0) <= time.time_ns():
                    return
                updated = {
                    **listing,
                    "elsewhere": elsewhere,
                    "elsewhere_checked": datetime.now(timezone.utc).isoformat(),
                    "elsewhere_started": started,
                }
                db.upsert_cache_entries_in(conn, store, {key: updated}, updated_at=_service_list_updated_at(updated))
    except OSError as error:
        print(f"Could not update {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)


def keep_service_list(
    tvdb: int,
    show: dict,
    found: dict,
    qualities: dict | None = None,
    elsewhere: dict | None = None,
    qualities_patch: dict | None = None,
    qualities_started: int = 0,
    advance_checked: bool = True,
) -> str | None:
    """The listing, each season's best quality there (season_qualities) and the seasons found on other services
    (seasons_elsewhere): a listing without them keeps the last ones for the same service and URL."""
    coord = sonarr_sync.current_coordinator()
    cfg = _read_config_raw()
    db, store, legacy_path = _service_lists_target(coord)
    key = str(tvdb)
    try:
        _ensure_service_lists_migrated(db, store, legacy_path)
    except OSError as error:
        print(f"Could not update {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)
        return None
    if qualities_patch is not None:
        try:
            with db.write() as conn:
                raw_was = db.get_cache_entry_in(conn, store, key)
                was = raw_was if isinstance(raw_was, dict) else None
                if not same_listing(was, show, config=cfg):
                    return None
                now = datetime.now(timezone.utc).isoformat()
                merged_q = dict(was.get("qualities") or {})
                q_at = dict(was.get("qualities_at") or {})
                now_ns = time.time_ns()
                applied = False
                for k, v in qualities_patch.items():
                    prev_t = q_at.get(k, 0)
                    if qualities_started and isinstance(prev_t, int) and qualities_started < prev_t <= now_ns:
                        continue
                    if v is None:
                        merged_q.pop(k, None)
                    else:
                        merged_q[k] = v
                    if qualities_started:
                        q_at[k] = qualities_started
                    applied = True
                if not applied:
                    return was.get("checked")
                checked_at = now if (advance_checked or not was.get("qualities_checked")) else was["qualities_checked"]
                updated = {
                    **was,
                    "qualities": merged_q,
                    "qualities_checked": checked_at,
                    **({"qualities_at": q_at} if q_at else {}),
                }
                db.upsert_cache_entries_in(conn, store, {key: updated}, updated_at=_service_list_updated_at(updated))
                return updated.get("checked")
        except OSError as error:
            print(f"Could not update {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)
            return None

    started = found.get("_probe_started", 0)
    multi = sonarr_sync.is_multi_source(show)
    profile_stamp = profile_fingerprint(show, cfg)
    if multi:
        ordered = sources.ordered_sources(show, cfg)
        primary_service = show.get("service") or (ordered[0]["service"] if ordered else "")
        primary_title = str(show.get("title") or (ordered[0]["title"] if ordered else ""))
        eff_show = show
        multi_fields = {
            **({"sources": found["sources"]} if "sources" in found else {}),
            "sources_signature": _sources_signature(show, cfg),
        }
    else:
        eff_show = sources.materialize_single_source(show)
        primary_service = eff_show["service"]
        primary_title = str(eff_show["title"])
        multi_fields = {}
    numbering = listing_numbering(eff_show)

    try:
        with db.write() as conn:
            now = datetime.now(timezone.utc).isoformat()
            raw_was = db.get_cache_entry_in(conn, store, key)
            was = raw_was if isinstance(raw_was, dict) else None
            # Ignore future timestamps if this machine's clock was corrected.
            if started and started < (was or {}).get("probe_started", 0) <= time.time_ns():
                return None  # another probe began later and already saved its result
            kept = (
                {
                    k: was[k]
                    for k in (
                        "qualities",
                        "qualities_checked",
                        "qualities_at",
                        "elsewhere",
                        "elsewhere_checked",
                        "elsewhere_started",
                    )
                    if k in was
                }
                if same_listing(was, show, config=cfg)
                else {}
            )
            if qualities is not None:
                merged_q = dict(kept.get("qualities") or {})
                q_at = dict(kept.get("qualities_at") or {})
                now_ns = time.time_ns()
                if qualities_started:
                    for k, v in qualities.items():
                        prev_t = q_at.get(k, 0)
                        if isinstance(prev_t, int) and qualities_started < prev_t <= now_ns:
                            continue
                        merged_q[k] = v
                        q_at[k] = qualities_started
                    for k in list(merged_q):
                        if k not in qualities:
                            prev_t = q_at.get(k, 0)
                            if not (isinstance(prev_t, int) and qualities_started < prev_t <= now_ns):
                                merged_q.pop(k, None)
                                q_at[k] = qualities_started
                    kept.update(qualities=merged_q, qualities_checked=now, **({"qualities_at": q_at} if q_at else {}))
                else:
                    kept.update(qualities=qualities, qualities_checked=now)
            if elsewhere is not None:
                kept.update(elsewhere=elsewhere, elsewhere_checked=now)
            entry = {
                "checked": now,
                **({"probe_started": started} if started else {}),
                "service": primary_service,
                "title": primary_title,
                "numbering": numbering,
                **({"profile_stamp": profile_stamp} if profile_stamp else {}),
                "pages": {
                    k: {"url": v["url"], "count": v["count"]}
                    for k, v in (found.get("pages") or {}).items()
                    if "count" in v
                },  # listed, even empty
                "available": found["available"],
                "titles": found["titles"],
                "local_titles": found.get("local_titles") or {},
                "titlesAgree": found.get("titlesAgree", True),
                **({"untrusted": True} if found.get("untrusted") else {}),
                **({"number_conflicts": sorted(found["number_conflicts"])} if found.get("number_conflicts") else {}),
                **multi_fields,
                "v": SERVICE_LIST_FORMAT,
                "matching": SERVICE_LIST_MATCHING,
                **kept,
            }
            db.upsert_cache_entries_in(conn, store, {key: entry}, updated_at=now)
            return entry["checked"]
    except OSError as error:
        print(f"Could not update {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)
        return None


def _update_multi_service_list_source(
    tvdb: int,
    saved_show: Mapping,
    single_show: Mapping,
    found: Mapping,
    cfg: Mapping,
) -> None:
    """Refresh only ``single_show`` inside an existing combined multi-source service listing."""
    coord = sonarr_sync.current_coordinator()
    ordered = sources.ordered_sources(saved_show, cfg)
    matched_src = next(
        (s for s in ordered if sources.listing_key(s) == sources.listing_key(single_show)),
        None,
    )
    if matched_src is None or listing_numbering(single_show) != listing_numbering(matched_src):
        return
    unique_tags = sources.unique_service_tags(ordered)
    skey = sources.source_key(
        matched_src["service"],
        matched_src["title"],
        unique_services=unique_tags,
        catalog=sources.listing_key(matched_src)[1],
    )
    started = int(found.get("_probe_started") or 0)
    db, store, legacy_path = _service_lists_target(coord)
    key = str(tvdb)
    try:
        _ensure_service_lists_migrated(db, store, legacy_path)
        with db.write() as conn:
            raw_was = db.get_cache_entry_in(conn, store, key)
            was = raw_was if isinstance(raw_was, dict) else None
            if not same_listing(was, dict(saved_show), config=cfg) or not isinstance(was.get("sources"), dict):
                return
            prev_started = int(was.get("probe_started") or 0)
            if started and started < prev_started <= time.time_ns():
                return
            updated_sources = dict(was["sources"])
            updated_sources[skey] = _build_per_source_probe_entry(matched_src, found)
            merged = _merge_multi_source_probe(ordered, updated_sources, str_keys=True)
            entry = {
                **was,
                **({"probe_started": max(started, prev_started)} if started else {}),
                "available": merged["available"],
                "titles": merged["titles"],
                "local_titles": merged["local_titles"],
                "titlesAgree": merged["titlesAgree"],
                "sources": updated_sources,
            }
            if merged.get("untrusted"):
                entry["untrusted"] = True
            else:
                entry.pop("untrusted", None)
            if merged.get("number_conflicts"):
                entry["number_conflicts"] = sorted(merged["number_conflicts"])
            else:
                entry.pop("number_conflicts", None)
            db.upsert_cache_entries_in(conn, store, {key: entry}, updated_at=_service_list_updated_at(entry))
    except OSError as error:
        print(f"Could not update {SERVICE_LISTS_STORE}: {type(error).__name__}", flush=True)


def title_matches(show: dict, ep: dict, *, inst: Mapping | None = None) -> dict:
    """For the sync, before a download: where the service has each Sonarr episode (by number, title or absolute
    number: Sonarr id -> {"service", "match"}), every number it lists, and untrusted=True when the listing looks like
    another programme; the list is kept for the page too."""
    inst_kw = {"inst": inst} if inst is not None else {}
    found = probe_series(show, ep["seriesId"], ep["series"]["title"], **inst_kw)
    if not inst and not show.get("page_of"):  # the page's list holds the main Sonarr's episode ids
        tvdb = ep["series"]["tvdbId"]
        cfg = _read_config_raw()
        saved_show = (cfg.get("series") or {}).get(tvdb)
        if sonarr_sync.is_multi_source(saved_show) and not sonarr_sync.is_multi_source(show):
            _update_multi_service_list_source(tvdb, saved_show, show, found, cfg)
        else:
            keep_service_list(tvdb, show, found)
    titles = [t for t in found["titles"] if not t.get("page")]  # a season page's numbers are not the main page's
    listed = {t["key"] + (f".{t['part']}" if t.get("part") else "") for t in titles} | {t["key"] for t in titles}
    return {
        "available": {int(i): m for i, m in found["available"].items()},
        "listed": listed,
        "titled": set(found.get("titled") or ()),
        **({"number_conflicts": set(found["number_conflicts"])} if found.get("number_conflicts") else {}),
        **({"untrusted": True} if found.get("untrusted") else {}),
    }  # the numbers another episode's title gives


sonarr_sync.find_by_title = title_matches


def release_learned(tvdb: int, at: str, day: int, zone: str = "") -> bool:
    """A release time the sync learnt (release_learn) on the clock of `zone`, the series' zone when it read it: in the
    series' settings, as if typed on its page. Whether it wrote it."""
    coord = sonarr_sync.current_coordinator()
    with coord.config_store.lock:
        config = read_config()
        show = config["series"].get(tvdb)
        if not show or show.get("release_time") or str(show.get("release_zone") or "") != zone:
            return False  # gone, set meanwhile (never over one by hand), or another zone now: learnt on its clock
        show["release_time"] = at
        if day:
            show["release_day"] = day
        write_config(config)
    return True


sonarr_sync.on_release_learned = release_learned


def _plain_json(value: object) -> object:
    """Convert frozen MappingProxyType / tuple views into JSON-serializable plain dict / list values."""
    if isinstance(value, Mapping):
        return {k: _plain_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_json(v) for v in value]
    return value


def _sources_signature(show: Mapping, config: Mapping | None = None) -> str:
    """Stable signature of a multi-source series' attached sources, numbering, and priority order."""
    cfg = config if config is not None else _read_config_raw()
    ordered = sources.ordered_sources(show, cfg)
    payload = {
        "priority": sources.effective_service_priority(show, cfg),
        "sources": [
            {
                "service": src["service"],
                "title": str(src["title"]),
                "catalog": sources.listing_key(src)[1],
                "numbering": {
                    k: _plain_json(src[k]) for k in (*sonarr_sync.FALLBACK_NUMBERING, "season_pages") if src.get(k)
                },
            }
            for src in ordered
        ],
    }
    return json.dumps(json.loads(json.dumps(payload)), sort_keys=True)


def listing_numbering(show: Mapping) -> str:
    """The settings a listing matched Sonarr's episodes by: changed, the listing no longer holds."""
    picked = {k: _plain_json(show[k]) for k in (*sonarr_sync.FALLBACK_NUMBERING, "season_pages") if show.get(k)}
    return json.dumps(
        json.loads(json.dumps(picked)), sort_keys=True
    )  # season numbers as text, as read back from the file


def profile_fingerprint(show: Mapping, config: Mapping) -> str:
    if not any("profile" in lad for lad in config.get("quality_ladders") or ()):
        return ""
    pages = [dict(show), *sources.series_sources(show)]
    configs = {}
    for season in ("", *(str(s) for s in show.get("season_ladders") or {})):
        for i, page in enumerate(pages):
            current = sonarr_sync.season_page(page, int(season)) if season else page
            ladder = sonarr_sync.series_ladder_of(current, dict(config))
            if ladder and "profile" in ladder:
                source = sonarr_sync.profile_source(current, dict(config))
                configs[f"{season}/{i}"] = [ladder, source["audio_accept"], source["subs_accept"]]
    if not configs:
        return ""
    return hashlib.sha256(json.dumps(_plain_json(configs), sort_keys=True).encode()).hexdigest()


def same_listing(hit: dict | None, show: dict, config: Mapping | None = None) -> bool:
    """A kept listing that is of the service, URL and numbering the series has now."""
    if not hit:
        return False
    if hit.get("profile_stamp", "") != profile_fingerprint(show, config if config is not None else _read_config_raw()):
        return False
    if sonarr_sync.is_multi_source(show):
        return hit.get("sources_signature") == _sources_signature(show, config)
    if hit.get("sources_signature"):
        return False
    eff_show = sources.materialize_single_source(show)
    return (
        hit.get("service") == eff_show.get("service")
        and hit.get("title") == str(eff_show.get("title"))
        and hit.get("numbering", "{}") == listing_numbering(eff_show)
    )


async def service_list(request):
    """The series' last check of what its service has, whatever its age (the page says it), for the service and
    URL it has now: the weekly refresh keeps it current."""
    coord = _coordinator(request)
    tvdb = _parse_positive_int_id(request.match_info["tvdb"], "series ID")
    hit = await asyncio.to_thread(_read_service_list_entry, tvdb, coord)
    with sonarr_sync.on_coordinator(coord):
        cfg = _read_config_raw()
    show = (cfg.get("series") or {}).get(tvdb) or {}
    return web.json_response(hit if same_listing(hit, show, config=cfg) else None)


EVERY_TRACK = quality.EVERY_TRACK


def _season_qualities_multi(
    show: dict,
    serie: dict,
    found: dict,
    before: dict | None = None,
    *,
    seasons: set[int] | None = None,
    pause: float | None = None,
    outcomes: dict[str, str] | None = None,
    partial: dict[str, dict] | None = None,
    inst: Mapping | None = None,
) -> dict | None:
    """Probe tracks per season across all attached sources and pick the quality-first, priority-second winner."""
    config = sonarr_sync.read_file()
    ordered = sources.ordered_sources(show, config)
    fallback_order = [s["service"] for s in ordered]
    episodes = sonarr_sync._sonarr_client().episodes(sonarr_sync.sonarr_target(inst), series_id=serie["id"])
    per_source_found = found.get("sources") or {}

    unique_tags = sources.unique_service_tags(ordered)
    per_source_latest: dict[tuple[str, str], tuple[dict, dict[str, dict], dict[int, dict]]] = {}
    all_seasons: set[int] = set()
    for src in ordered:
        tag = src["service"]
        pair = (tag, str(src["title"]))
        src_found = sources.lookup_source_entry(
            per_source_found, tag, src["title"], unique_services=unique_tags, catalog=sources.listing_key(src)[1]
        )
        if not src_found or src_found.get("error"):
            continue
        src_available = {str(k): v for k, v in (src_found.get("available") or {}).items()}
        latest: dict[int, dict] = {}
        for e in episodes:
            if (
                e["seasonNumber"] > 0
                and (seasons is None or e["seasonNumber"] in seasons)
                and str(e["id"]) in src_available
                and e["episodeNumber"] > latest.get(e["seasonNumber"], {}).get("episodeNumber", 0)
            ):
                latest[e["seasonNumber"]] = e
        if latest:
            per_source_latest[pair] = (src, src_available, latest)
            all_seasons.update(latest)

    out: dict[str, dict] = {
        k: v for k, v in (before or {}).items() if seasons is not None and k.isdigit() and int(k) not in seasons
    }
    asked, failed = 0, 0
    gap = SERVICE_LIST_PAUSE if pause is None else pause
    for season in sorted(all_seasons):
        series_ladder = sonarr_sync.series_ladder_of(show, config, season)
        season_candidates: list[dict] = []
        for src in ordered:
            tag = src["service"]
            pair = (tag, str(src["title"]))
            entry = per_source_latest.get(pair)
            if not entry or season not in entry[2]:
                continue
            src_obj, src_available, latest = entry
            e = latest[season]
            page = sonarr_sync.season_page(src_obj, season)
            ep_code = src_available[str(e["id"])]["service"]
            try:
                request = sonarr_sync.download_request(
                    page,
                    config,
                    ep_code,
                    sonarr_sync.episode_folder({**e, "series": serie}, **({"inst": inst} if inst is not None else {})),
                )
                if request.get("remote"):
                    continue
                asked += 1
                parts = sonarr_sync.list_tracks(page, config, request, EVERY_TRACK)
            except (EngineError, ValueError) as err:
                if getattr(err, "retry_after", 0):
                    raise
                print(
                    f"Qualities on {page['service']}: {serie['title']} S{season:02}: {err}",
                    flush=True,
                )
                failed += 1
                continue
            finally:
                if gap:
                    time.sleep(gap)
            best_audio = quality.best_audio_track(parts)
            estimate = None
            active = series_ladder or sonarr_sync.ladder_of(page, config)
            if active and "profile" in active:
                page = sonarr_sync.profile_page(page, active, config)
                choice = stream_profiles.select(active, tag, parts, request, sonarr_sync.profile_source(page, config))
                if choice.reasons:
                    continue
                best_audio = choice.parts[0]["audio"]
                estimate = choice.public()
            climbed = (
                (choice.tier, choice.parts[0]["video"])
                if estimate
                else (
                    quality.climb(series_ladder, parts, bool(request.get("generate_dv")))
                    if series_ladder is not None
                    else None
                )
            )
            available_video = quality.best_video_track(parts)
            step_num, selected_video = climbed if climbed is not None else (None, available_video)
            audio_str = quality.audio_label(best_audio)
            season_candidates.append(
                {
                    "service": tag,
                    "title": str(src["title"]),
                    "ladder_step": step_num,
                    "track": selected_video,
                    "video": quality.track_label(selected_video),
                    "available_video": quality.track_label(available_video),
                    "audio": audio_str,
                    **({"decision": estimate} if estimate else {}),
                }
            )
        if not season_candidates:
            if outcomes is not None:
                outcomes[str(season)] = "failed"
            if str(season) in (before or {}):
                out[str(season)] = before[str(season)]
            continue
        ranked = sources.rank_candidates(
            season_candidates,
            ladder=series_ladder,
            show=show,
            config=config,
            fallback_order=fallback_order,
        )
        by_service: dict[str, dict] = {}
        for cand in ranked:
            by_service.setdefault(
                cand["service"],
                {
                    "video": cand["video"] if cand.get("decision") else cand["available_video"],
                    "audio": cand["audio"],
                    "step": cand["ladder_step"],
                    **({"estimate": cand["decision"]} if cand.get("decision") else {}),
                },
            )
        winner = ranked[0]
        if len(ranked) == 1:
            reason = "Only available source"
        else:
            winner_prio = sources.priority_rank(winner["service"], show, config, fallback_order=fallback_order)
            beat_higher_priority = any(
                sources.priority_rank(alt["service"], show, config, fallback_order=fallback_order) < winner_prio
                for alt in ranked[1:]
            )
            if beat_higher_priority:
                reason = f"Higher quality ({winner['video']})" if winner["video"] else "Higher quality"
            else:
                reason = "Higher priority"
        entry_val = {
            "video": winner["video"],
            "audio": winner["audio"],
            "service": winner["service"],
            "step": winner["ladder_step"],
            "reason": "Season estimate" if winner.get("decision") else reason,
            **({"estimate": winner["decision"]} if winner.get("decision") else {}),
            "by_service": by_service,
        }
        out[str(season)] = entry_val
        if partial is not None:
            partial[str(season)] = entry_val
        if outcomes is not None:
            outcomes[str(season)] = "ok"
    return None if asked and failed == asked else out


def season_qualities(
    show: dict,
    serie: dict,
    found: dict,
    before: dict | None = None,
    *,
    seasons: set[int] | None = None,
    pause: float | None = None,
    outcomes: dict[str, str] | None = None,
    partial: dict[str, dict] | None = None,
    inst: Mapping | None = None,
) -> dict | None:
    """Each season's best video and audio on the service, {season: {"video", "audio"}}: the tracks of its latest
    episode the listing found, one list-tracks a season (a login each), as a service has a season in one quality.
    A season that fails keeps its answer from before; None when every season asked failed (asked again next hour)."""
    serie = {**serie, "tvdbId": serie.get("tvdbId", 0)}
    if sonarr_sync.is_multi_source(show) and isinstance(found.get("sources"), Mapping):
        return _season_qualities_multi(
            show, serie, found, before, seasons=seasons, pause=pause, outcomes=outcomes, partial=partial, inst=inst
        )
    show = sources.materialize_single_source(show)
    config, latest = sonarr_sync.read_file(), {}
    available = {
        str(k): v for k, v in found["available"].items()
    }  # Sonarr's ids: numbers until read back from the file
    for e in sonarr_sync._sonarr_client().episodes(sonarr_sync.sonarr_target(inst), series_id=serie["id"]):
        if (
            e["seasonNumber"] > 0
            and (seasons is None or e["seasonNumber"] in seasons)
            and str(e["id"]) in available
            and e["episodeNumber"] > latest.get(e["seasonNumber"], {}).get("episodeNumber", 0)
        ):
            latest[e["seasonNumber"]] = e
    out = (
        {k: v for k, v in (before or {}).items() if not (str(k).isdigit() and int(k) in seasons)}
        if seasons is not None
        else {}
    )
    wait = SERVICE_LIST_PAUSE if pause is None else pause
    asked, failed = 0, 0
    for season, e in sorted(latest.items()):
        page = sonarr_sync.season_page(show, season)
        try:
            worker_name, worker_engine = sonarr_sync.resolve_worker(str(page["service"]), config)
            dl_kwargs = {"engine": worker_engine} if worker_name else {}
            request = sonarr_sync.download_request(
                page,
                config,
                available[str(e["id"])]["service"],
                sonarr_sync.episode_folder({**e, "series": serie}, **({"inst": inst} if inst is not None else {})),
                **dl_kwargs,
            )
            if request.get("remote"):
                if outcomes is not None:
                    outcomes[str(season)] = "remote"
                continue  # a --remote download lists no tracks
            asked += 1
            parts = sonarr_sync.list_tracks(page, config, request, EVERY_TRACK, **dl_kwargs)
        except (EngineError, ValueError, sonarr_sync.JobFailed) as err:
            if getattr(err, "retry_after", 0):
                raise  # serve's limit: the pass stops (refresh_service_lists)
            print(
                f"Qualities on {page['service']}: {serie['title']} S{season:02}: {err}",
                flush=True,
            )
            failed += 1
            if outcomes is not None:
                outcomes[str(season)] = "failed"
            if str(season) in (before or {}):
                out[str(season)] = before[str(season)]
            continue
        finally:
            if wait > 0:
                time.sleep(wait)
        summary: dict = quality.summarize_tracks(parts) or {"video": "", "audio": ""}
        ladder = sonarr_sync.ladder_of(page, config)
        if ladder and "profile" in ladder:
            choice = stream_profiles.select(
                ladder, page["service"], parts, request, sonarr_sync.profile_source(page, config)
            )
            part = choice.parts[0] if not choice.reasons else {}
            summary = {
                "video": quality.track_label(part.get("video")),
                "audio": quality.audio_label(part.get("audio")),
                "estimate": choice.public(),
            }
        if outcomes is not None:
            outcomes[str(season)] = "ok"
        if partial is not None:
            partial[str(season)] = summary
        out[str(season)] = summary
    return None if asked and failed == asked else out


def refresh_service_lists(now: datetime) -> int:
    """List again each series whose listing is a week old, missing, or of another service or URL: the main Sonarr's
    series only, as the page's listings hold its episode ids. Listings saved under an older matching version get a
    fresh episode list only (no qualities or other services), spread across the weekly cycle. A failed one is asked
    again at the next hourly look. How many were listed."""
    ready = lambda show: bool(
        show and ((show.get("service") and show.get("title")) or sonarr_sync.is_multi_source(show))
    )
    cfg_full = read_config()
    coord = sonarr_sync.current_coordinator()
    series, lists = cfg_full["series"], _read_service_lists(coord)
    fresh = lambda hit, key: bool(hit.get(key)) and now - datetime.fromisoformat(hit[key]) < SERVICE_LIST_EVERY
    library = sonarr_sync._sonarr_client().series_by_tvdb(
        sonarr_sync.sonarr_target(),
        {k for k, v in series.items() if ready(v)},
        target_resolver=sonarr_sync.sonarr_target,
    )
    watched = [tvdb for tvdb in sorted(library) if ready(series.get(tvdb))]
    # a sync's listing before each download keeps "checked" new: the qualities have their own
    due, rematch = [], []
    for tvdb in watched:
        show, hit = series[tvdb], lists.get(str(tvdb))
        if not (
            same_listing(hit, show, config=cfg_full)
            and fresh(hit, "checked")
            and fresh(hit, "qualities_checked")
            and fresh(hit, "elsewhere_checked")
        ):
            due.append(tvdb)
        elif hit.get("matching") != SERVICE_LIST_MATCHING:
            rematch.append(tvdb)
    if rematch:
        passes = max(1, int(SERVICE_LIST_EVERY // timedelta(hours=1)))
        limit = (len(watched) + passes - 1) // passes
        start = (int(now.timestamp() // 3600) * limit) % len(rematch)
        due.extend((rematch[start:] + rematch[:start])[:limit])
    done = 0
    for tvdb in due:  # the whole library was looked at: its series without a service were passed over
        cfg_now = read_config()
        show = cfg_now["series"].get(tvdb)  # as it is now: one changed during a long pass is listed as changed
        if not ready(show):
            continue
        serie = library[tvdb]
        svc_label = show.get("service") or ",".join(s["service"] for s in sources.series_sources(show))
        try:
            found = probe_series(show, serie["id"], serie["title"])
            if failed := [p["error"] for p in (found.get("pages") or {}).values() if p.get("error")]:
                print(
                    f"What's on {svc_label}: {serie['title']}: a season's page failed ({failed[0]}), asked again next hour",
                    flush=True,
                )
            else:  # a season's page failed: the last whole listing stays
                keep_service_list(tvdb, show, found)  # kept first: a failure asking the qualities keeps the listing
                hit = lists.get(str(tvdb))  # its qualities only for the same service, URL and numbering
                if not (same_listing(hit, show, config=cfg_now) and fresh(hit, "qualities_checked")):
                    qualities_started = time.time_ns()
                    if (
                        qualities := season_qualities(
                            show,
                            serie,
                            found,
                            hit.get("qualities") if same_listing(hit, show, config=cfg_now) else None,
                        )
                    ) is not None:
                        keep_service_list(tvdb, show, found, qualities, qualities_started=qualities_started)
                if not (same_listing(hit, show, config=cfg_now) and fresh(hit, "elsewhere_checked")):
                    keep_service_list(
                        tvdb,
                        show,
                        found,
                        elsewhere=seasons_elsewhere(show, serie, found),
                    )
                done += 1
        except (EngineError, requests.RequestException, ValueError) as e:
            print(f"What's on {svc_label}: {serie['title']}: {e}", flush=True)
            if getattr(e, "retry_after", 0):  # serve's limit, shared with the downloads: the rest next hour
                break
        time.sleep(SERVICE_LIST_PAUSE)
    return done


def seasons_elsewhere(show: dict, serie: dict, found: dict, *, inst: Mapping | None = None) -> dict:
    """The seasons missing from the series' service found on another one, offered on its page: {season: {"service",
    "url", "count", "episode_titles"}}. Only aired seasons with none of their episodes on the service and no page of
    their own; asked of each other service that searches, by the one result of the series' title whose listing holds
    at least half of the season's aired episodes under that season's number."""
    now = datetime.now(timezone.utc).isoformat()
    available, pages = (
        {str(k) for k in found["available"]},
        {int(k) for k in show.get("season_pages") or {}},
    )
    seasons: dict[int, list] = {}
    for e in sonarr_sync._sonarr_client().episodes(sonarr_sync.sonarr_target(inst), series_id=serie["id"]):
        if e["seasonNumber"] > 0 and e.get("airDateUtc") and e["airDateUtc"] <= now:
            seasons.setdefault(e["seasonNumber"], []).append(e)
    wanted = {
        s: {e["episodeNumber"] for e in eps}
        for s, eps in seasons.items()
        if s not in pages and not any(str(e["id"]) in available for e in eps)
    }
    attached_tags = (
        {s["service"] for s in sources.series_sources(show)}
        if sonarr_sync.is_multi_source(show)
        else ({show["service"]} if show.get("service") else set())
    )
    out: dict[str, dict] = {}
    for service in sonarr_sync.all_services() if wanted else []:
        if service["tag"] in attached_tags or not service.get("has_search"):
            continue
        if not (url := search_series_url(service["tag"], serie["title"], limited_raises=True)):
            continue
        try:
            listed = [t for t in list_titles({"service": service["tag"], "title": url}) if t.get("type") == "episode"]
        except (EngineError, requests.RequestException) as e:
            if getattr(e, "retry_after", 0):
                raise  # serve's limit: the rest next hour
            print(f"What's on {service['tag']}: {serie['title']}: {e}", flush=True)
            continue
        for (
            season,
            aired,
        ) in wanted.items():  # shortcut: by the season's own numbers; a service numbering it otherwise is not found
            held = aired & {t.get("number") for t in listed if int(t.get("season") or 0) == season}
            if len(held) * 2 < len(aired):
                continue
            key = str(season)
            entry = out.setdefault(
                key,
                {
                    "service": service["tag"],
                    "url": url,
                    "count": len(held),
                    "episode_titles": {},
                    **({"season": season} if season != 1 else {}),
                },
            )
            entry["episode_titles"][service["tag"]] = availability.episode_titles(
                t for t in listed if int(t.get("season") or 0) == season
            )
        time.sleep(SERVICE_LIST_PAUSE)
    return out


async def watch_service_lists():
    """Every hour, the series whose listing is due (refresh_service_lists)."""
    while True:
        await asyncio.sleep(600)  # not at start: Sonarr and the services settle first
        try:
            if await asyncio.to_thread(read_auth) and sonarr_sync.SONARR:
                await _run_ui_sync(refresh_service_lists, datetime.now(timezone.utc))
        except Exception as e:
            print(f"Weekly service listings: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(3000)


async def in_daemon_thread(work):
    """work()'s result, from a thread the shutdown does not wait for (to_thread's are joined: a check of every
    service, stage timeouts and all, would hold the exit)."""
    loop, done = asyncio.get_running_loop(), asyncio.get_running_loop().create_future()

    def settle(result, error) -> None:
        if not done.done():
            done.set_exception(error) if error else done.set_result(result)

    def run() -> None:
        try:
            result, error = work(), None
        except Exception as e:
            result, error = None, e
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            pass  # the loop closed meanwhile: nobody waits for the answer

    threading.Thread(target=run, name="service-check", daemon=True).start()
    return await done


async def watch_service_checks():
    """Once a day, the check of each service (servicecheck.run_if_due)."""
    await asyncio.sleep(600)  # not at start: Sonarr and the services settle first
    while True:
        wait = servicecheck.RETRY_AFTER
        try:
            if await asyncio.to_thread(read_auth) and sonarr_sync.SONARR:
                wait = await in_daemon_thread(servicecheck.run_if_due)
        except Exception as e:
            print(f"Service check: {type(e).__name__}: {no_credentials(e)}", flush=True)
        await asyncio.sleep(wait)


async def service_checks(_):
    return web.json_response(servicecheck.state())


async def start_service_check(_):
    if reason := servicecheck.start():
        raise web.HTTPConflict(text=reason)
    return web.json_response(servicecheck.state(), status=202)


async def probe(request):
    coord = _coordinator(request)
    body = await json_object(request)
    show = body.get("show") or {}
    if not show.get("service") or not show.get("title"):
        raise web.HTTPBadRequest(text="Pick a service and its URL first")

    # the page holds a proxy's credentials masked: the saved series' are put back, as on save, a Sonarr renamed in the
    # page found by the Sonarr list it sends. Set Up's Check names it by savedTvdbId alone: a tvdbId also keeps the
    # listing and searches the other services
    def _opt_tvdb(raw: object, label: str) -> int | None:
        if isinstance(raw, (bool, float)):
            raise web.HTTPBadRequest(text=f"Invalid {label}")
        if raw in (None, "", 0):
            return None
        if isinstance(raw, int):
            if not (1 <= raw <= MAX_SQLITE_INT):
                raise web.HTTPBadRequest(text=f"Invalid {label}")
            return raw
        if isinstance(raw, str):
            return _parse_positive_int_id(raw.strip(), label)
        raise web.HTTPBadRequest(text=f"Invalid {label}")

    tvdb_id = _opt_tvdb(body.get("tvdbId"), "tvdbId")
    saved_tvdb_id = tvdb_id if tvdb_id is not None else _opt_tvdb(body.get("savedTvdbId"), "savedTvdbId")
    with sonarr_sync.on_coordinator(coord):
        config = read_config()
    real_series(
        show,
        config["series"].get(saved_tvdb_id) if saved_tvdb_id is not None else None,
        sonarr_was(body.get("sonarrs"), config["settings"].get("sonarrs")),
    )

    def _int_season_map(raw_map: object) -> dict[int, int]:
        if not isinstance(raw_map, Mapping):
            return {}
        try:
            return {int(k): int(v) for k, v in raw_map.items()}
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Season numbers must be whole numbers") from None

    norm_sources = None
    if isinstance(show.get("sources"), list):
        norm_sources = [
            {**entry, "season_map": _int_season_map(entry.get("season_map"))}
            if isinstance(entry, dict) and entry.get("season_map")
            else entry
            for entry in show["sources"]
        ]
    norm_fallback = (
        {**show["fallback"], "season_map": _int_season_map(show["fallback"].get("season_map"))}
        if isinstance(show.get("fallback"), dict) and show["fallback"].get("season_map")
        else None
    )
    show = {
        **show,
        "season_map": _int_season_map(show.get("season_map")),
        **({"sources": norm_sources} if norm_sources is not None else {}),
        **({"fallback": norm_fallback} if norm_fallback is not None else {}),
    }
    inst = None

    try:
        with sonarr_sync.on_coordinator(coord):
            inst = sonarr_named(str(body.get("sonarr") or ""), coordinator=coord)
            inst_kw = {"inst": inst} if inst is not None else {}
            started = time.time_ns()
            found = await _run_ui_sync(
                lambda: probe_series(
                    show,
                    int(body.get("seriesId") or 0),
                    str(body.get("title") or ""),
                    True,
                    **inst_kw,
                )
            )
            saved_qualities = {}
            if tvdb_id is not None:
                main_sonarr = inst is None
                if not main_sonarr:
                    prior = await asyncio.to_thread(_read_service_list_entry, tvdb_id, coord)
                    checked = prior.get("checked") if same_listing(prior, show) else None
                else:
                    checked = await asyncio.to_thread(keep_service_list, tvdb_id, show, found)
                elsewhere_series = {
                    "id": int(body.get("seriesId") or 0),
                    "title": str(body.get("title") or ""),
                }
                try:
                    found["elsewhere"] = await _run_ui_sync(
                        lambda: seasons_elsewhere(show, elsewhere_series, found, **inst_kw)
                    )
                except (EngineError, requests.RequestException, ValueError) as err:
                    found["elsewhere_error"] = no_credentials(err)
                    saved = await asyncio.to_thread(_read_service_list_entry, tvdb_id, coord)
                    found["elsewhere"] = saved.get("elsewhere", {}) if same_listing(saved, show) else {}
                if checked and "elsewhere_error" not in found:
                    await asyncio.to_thread(keep_elsewhere, tvdb_id, show, found["elsewhere"], checked, started)
                if main_sonarr:
                    saved_hit = await asyncio.to_thread(_read_service_list_entry, tvdb_id, coord)
                    if same_listing(saved_hit, show):
                        saved_qualities = {
                            k: saved_hit[k] for k in ("qualities", "qualities_checked") if k in saved_hit
                        }
        found.pop("_probe_started", None)
        return web.json_response({**found, **saved_qualities, "checked": datetime.now(timezone.utc).isoformat()})
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e, inst["name"] if inst else ""))


async def probe_qualities(request):
    """Best video and audio for listed seasons of a series, probing missing or refreshed seasons on demand."""
    coord = _coordinator(request)
    body = await json_object(request)

    def _int_field(val, name: str, *, min_value: int = 1) -> int:
        if isinstance(val, bool) or isinstance(val, float):
            raise web.HTTPBadRequest(text=f"{name} must be an integer >= {min_value}")
        if isinstance(val, int):
            num = val
        elif isinstance(val, str) and re.fullmatch(r"\d{1,12}", val.strip()):
            num = int(val.strip())
        else:
            raise web.HTTPBadRequest(text=f"{name} must be an integer >= {min_value}")
        if num < min_value or num > 10**12:
            raise web.HTTPBadRequest(text=f"{name} must be an integer >= {min_value}")
        return num

    raw_tvdb = body.get("tvdbId")
    tvdb = _int_field(raw_tvdb, "tvdbId") if raw_tvdb not in (None, "") else None
    raw_saved = body.get("savedTvdbId")
    saved = (
        tvdb if tvdb is not None else (_int_field(raw_saved, "savedTvdbId") if raw_saved not in (None, "") else None)
    )
    with sonarr_sync.on_coordinator(coord):
        config = read_config()
    if "show" in body and body["show"] is not None:
        if not isinstance(body["show"], dict):
            raise web.HTTPBadRequest(text="show must be a JSON object")
        show = dict(body["show"])
        real_series(
            show,
            config["series"].get(saved) if saved is not None else None,
            sonarr_was(body.get("sonarrs"), config["settings"].get("sonarrs")),
        )
    elif tvdb is not None:
        show = dict(config["series"].get(tvdb) or {})
    else:
        show = {}
    if not show.get("service") or not show.get("title"):
        raise web.HTTPBadRequest(text="Pick a service and its URL first")
    raw_smap = show.get("season_map") or {}
    if not isinstance(raw_smap, dict):
        raise web.HTTPBadRequest(text="season_map must be a JSON object")
    show = {
        **show,
        "season_map": {
            _int_field(k, "season_map", min_value=0): _int_field(v, "season_map", min_value=0)
            for k, v in raw_smap.items()
        },
        **(
            {
                "sources": [
                    {
                        **src,
                        **(
                            {
                                "season_map": {
                                    _int_field(k, "season_map", min_value=0): _int_field(v, "season_map", min_value=0)
                                    for k, v in (src.get("season_map") or {}).items()
                                }
                            }
                            if isinstance(src.get("season_map"), dict)
                            else {}
                        ),
                    }
                    if isinstance(src, dict)
                    else src
                    for src in show["sources"]
                ]
            }
            if isinstance(show.get("sources"), list)
            else {}
        ),
    }
    requested_seasons: set[int] | None = None
    if body.get("seasons") is not None:
        raw_seasons = body["seasons"]
        if not isinstance(raw_seasons, list):
            raise web.HTTPBadRequest(text="seasons must be a list of season numbers")
        if raw_seasons:
            requested_seasons = {n for item in raw_seasons if (n := _int_field(item, "seasons", min_value=0)) > 0}
    raw_series_id = body.get("seriesId")
    req_series_id = _int_field(raw_series_id, "seriesId", min_value=0) if raw_series_id not in (None, "") else 0
    refresh = bool(body.get("refresh"))
    inst = sonarr_named(str(body.get("sonarr") or ""), coordinator=coord)
    if inst:
        show = sonarr_sync.instance_config(inst, {**config, "series": {0: show}})["series"][0]

    def _work() -> dict:
        client = sonarr_sync._sonarr_client(coord)
        target = sonarr_sync.sonarr_target(inst, coordinator=coord)
        inst_kw = {"inst": inst} if inst is not None else {}
        hit = _read_service_list_entry(tvdb, coord) if (tvdb and not inst) else None
        same = same_listing(hit, show, config=config)
        before = dict(hit.get("qualities") or {}) if same else {}
        prev_checked = hit.get("qualities_checked") if same else None

        series_id = req_series_id
        title = str(body.get("title") or "")
        if (not series_id or not title) and tvdb:
            matched_series = client.series_by_tvdb(target, {tvdb}).get(tvdb)
            if not series_id:
                if not matched_series:
                    raise web.HTTPNotFound(text=f"No series with TVDB id {tvdb}")
                series_id = int(matched_series["id"])
            if not title and matched_series:
                title = str(matched_series.get("title") or "")
        if not series_id:
            raise web.HTTPBadRequest(text="Specify seriesId or tvdbId")

        persistable = False
        if same:
            found = {
                "available": dict(hit.get("available") or {}),
                "titles": list(hit.get("titles") or []),
                "local_titles": dict(hit.get("local_titles") or {}),
                "titlesAgree": hit.get("titlesAgree", True),
                "pages": dict(hit.get("pages") or {}),
                **({"sources": dict(hit["sources"])} if isinstance(hit.get("sources"), dict) else {}),
                **({"_probe_started": hit["probe_started"]} if hit.get("probe_started") else {}),
                **({"untrusted": True} if hit.get("untrusted") else {}),
                **({"number_conflicts": list(hit["number_conflicts"])} if hit.get("number_conflicts") else {}),
            }
            persistable = True
        elif isinstance(body.get("available"), dict):
            found = {"available": dict(body["available"]), "titles": []}
        else:
            found = probe_series(show, series_id, title, **inst_kw)
            if tvdb and not inst:
                keep_service_list(tvdb, show, found)
                persistable = True

        available = {str(k): v for k, v in (found.get("available") or {}).items()}
        eps_list = client.episodes(target, series_id=series_id) if available else []
        listed_seasons = {
            int(e["seasonNumber"]) for e in eps_list if e.get("seasonNumber", 0) > 0 and str(e["id"]) in available
        }
        target_seasons = listed_seasons if requested_seasons is None else (listed_seasons & requested_seasons)
        to_probe = target_seasons if refresh else {n for n in target_seasons if str(n) not in before}

        merged = dict(before)
        qualities_checked = prev_checked
        if to_probe:
            qualities_started = time.time_ns()
            outcomes: dict[str, str] = {}
            partial: dict[str, dict] = {}
            full_refresh = refresh and requested_seasons is None and to_probe >= listed_seasons

            def _build_patch() -> dict[str, dict | None]:
                p: dict[str, dict | None] = {}
                for season_key, state in outcomes.items():
                    if state == "ok" and season_key in partial:
                        p[season_key] = partial[season_key]
                    elif state == "remote":
                        p[season_key] = None
                return p

            try:
                season_qualities(
                    show,
                    {"id": series_id, "tvdbId": tvdb or 0, "title": title},
                    found,
                    before=None,
                    seasons=to_probe,
                    pause=0.0,
                    outcomes=outcomes,
                    partial=partial,
                    **inst_kw,
                )
            except EngineError:
                if persistable and tvdb and not inst and (done_patch := _build_patch()):
                    keep_service_list(
                        tvdb,
                        show,
                        found,
                        qualities_patch=done_patch,
                        qualities_started=qualities_started,
                        advance_checked=False,
                    )
                raise
            patch = _build_patch()
            if patch:
                for k, v in patch.items():
                    if v is None:
                        merged.pop(k, None)
                    else:
                        merged[k] = v
                if full_refresh or not qualities_checked:
                    qualities_checked = datetime.now(timezone.utc).isoformat()
                if persistable and tvdb and not inst:
                    keep_service_list(
                        tvdb,
                        show,
                        found,
                        qualities_patch=patch,
                        qualities_started=qualities_started,
                        advance_checked=full_refresh,
                    )
            if persistable and tvdb and not inst:
                latest_hit = _read_service_list_entry(tvdb, coord) or {}
                if same_listing(latest_hit, show):
                    merged = dict(latest_hit.get("qualities") or {})
                    qualities_checked = latest_hit.get("qualities_checked") or qualities_checked
        return {
            "qualities": merged,
            "qualities_checked": qualities_checked,
            "available": found.get("available") or {},
            **{k: found[k] for k in ("pages", "sources", "untrusted", "number_conflicts") if k in found},
        }

    def _run_scoped() -> dict:
        with sonarr_sync.on_coordinator(coord):
            return _work()

    try:
        return web.json_response(await _run_ui_sync(_run_scoped))
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e, inst["name"] if inst else ""))


async def release_seen(request):
    """When this series' episodes were seen coming out on the service, and the time that suggests."""
    tvdb = int(request.match_info["tvdb"])
    seen = await asyncio.to_thread(read_json_cached, sonarr_sync.SEEN_FILE, {})
    zone = request.query.get("zone")  # one typed in its settings, not saved yet: the time on that clock
    show = (
        {"release_zone": zone} if zone is not None else (await asyncio.to_thread(read_config))["series"].get(tvdb) or {}
    )
    entries = [e for e in seen.values() if e.get("tvdbId") == tvdb]
    suggestion = sonarr_sync.suggest_release(entries, sonarr_sync.release_zone(show))
    return web.json_response({"suggestion": suggestion, "seen": len(entries)})


async def list_leftovers(request):
    """What waits in the downloads folder, with why: the last run of that episode says it."""
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        items = await asyncio.to_thread(sonarr_sync.leftovers)
        config = read_config()
        cards = await asyncio.to_thread(run_cards)
    downloads = coord.downloads_dir()
    sonarrs_map = coord.sonarrs()
    settings = coord.settings()
    for item in items:
        last = next(
            (
                c
                for c in cards
                if c.get("tvdbId") == item["tvdbId"]
                and c.get("sxxeyy") == item["sxxeyy"]
                and c.get("ended")
                and c.get("instance", "") == item["instance"]
            ),
            None,
        )
        with sonarr_sync.on_coordinator(coord):
            sonarr_path = sonarr_sync.seen_by(
                "sonarr_downloads",
                downloads / item["folder"],
                {"sonarr_downloads": sonarrs_map[item["instance"]]["downloads"]}
                if item["instance"] in sonarrs_map
                else None,
            )
            by_hand = sonarr_sync.waits_for_hand(item["tvdbId"], config, item["instance"])
        item.update(
            series=(last or {}).get("series"),
            outcome=(last or {}).get("outcome"),
            cause=(last or {}).get("cause"),
            sonarr_path=sonarr_path,
            by_hand=by_hand,
        )
    return web.json_response({"items": items, "days": settings.get("leftovers_days")})


async def leftover_action(request):
    coord = _coordinator(request)
    body = await json_object(request)
    folder = str(body.get("folder") or "")
    delete = request.match_info["action"] == "delete"

    def act() -> bool:
        """False: a download uses the folder now (Sonarr emptied it, a new one started into it): left alone."""
        with sonarr_sync.on_coordinator(coord):
            path = sonarr_sync.leftover_path(folder)
            with sonarr_sync.episode_lock(path) as mine:
                if not mine:
                    return False
                if delete:
                    sonarr_sync.shutil.rmtree(path, True)
                else:
                    sonarr_sync.import_leftover(folder)
            return True

    try:
        done = await asyncio.to_thread(act)
    except (RuntimeError, *sonarr.SONARR_ERRORS) as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    if not done:
        raise web.HTTPConflict(text="This episode is downloading now: try again once it is done")
    return web.json_response({"done": True})


# ---- Web Push: this device's notifications ----


async def push_key(request):
    coord = _coordinator(request)
    push = coord.push()
    return web.json_response(
        {
            "key": await asyncio.to_thread(push.public_key),
            "devices": len(push.subscriptions()),
        }
    )


async def push_status(request):
    coord = _coordinator(request)
    push = coord.push()
    endpoint = str((await json_object(request)).get("endpoint") or "")
    subs = push.subscriptions()
    return web.json_response(
        {
            "devices": len(subs),
            "subscribed": bool(endpoint) and any(s["endpoint"] == endpoint for s in subs),
        }
    )


async def push_subscribe(request):
    coord = _coordinator(request)
    push = coord.push()
    lock = coord.config_store.lock
    body = await json_object(request)
    sub = body.get("subscription") or {}

    def _subscribe() -> int:
        push.check(sub)  # it resolves the endpoint's name: outside the lock, so a slow resolver holds up no Save
        with lock:
            auth = read_auth()
            if auth.get("password") and not signed_in(request, auth):
                raise web.HTTPUnauthorized(text="Sign in required")
            push.add(sub, str(body.get("label") or ""))
            return len(push.subscriptions())

    try:
        with sonarr_sync.on_coordinator(coord):
            devices = await asyncio.to_thread(_subscribe)
    except ValueError as e:
        raise web.HTTPBadRequest(text=no_credentials(e))
    except OSError as e:
        raise web.HTTPServiceUnavailable(text=f"Could not read the list of devices: {no_credentials(e)}")
    return web.json_response({"devices": devices})


async def push_unsubscribe(request):
    coord = _coordinator(request)
    push = coord.push()
    try:
        await asyncio.to_thread(
            push.unsubscribe,
            str((await json_object(request)).get("endpoint") or ""),
        )
    except OSError as e:
        raise web.HTTPServiceUnavailable(text=f"Could not read the list of devices: {no_credentials(e)}")
    return web.json_response({"devices": len(push.subscriptions())})


# ---- The bell: every notification, the actions waiting for the person first ----


async def inbox(request):
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        box = await asyncio.to_thread(sonarr_sync.read_inbox)
        due = next_sync(datetime.now(timezone.utc))
    read_at = box.get("read_at") or ""
    return web.json_response(
        {
            "lastSync": coord.last_sync.isoformat() if coord.last_sync else None,
            "nextSync": due.isoformat(),
            "items": box["items"],
            "read_at": read_at,
            "unread": sum(1 for i in box["items"] if i["at"] > read_at),
        }
    )


async def inbox_action(request):
    coord = _coordinator(request)
    if request.match_info["action"] == "read":
        change = lambda box: box.update(read_at=datetime.now(timezone.utc).isoformat())
    else:  # clear
        now = time.time()

        def change(box: dict) -> None:
            box["items"] = [
                i
                for i in box["items"]
                if (
                    i.get("action")
                    and not i["action"].get("done")
                    and not (
                        isinstance(exp := i["action"].get("expires_at"), (int, float))
                        and not isinstance(exp, bool)
                        and exp < now
                    )
                )
            ]

    with sonarr_sync.on_coordinator(coord):
        await asyncio.to_thread(sonarr_sync.change_inbox, change)
    return await inbox(request)


async def push_test(request):
    coord = _coordinator(request)
    push = coord.push()
    endpoint = str((await json_object(request)).get("endpoint") or "")
    sent = await asyncio.to_thread(
        push.send,
        "DownStream test",
        "Notifications will show up here.",
        endpoint or None,
    )
    if not sent:
        raise web.HTTPBadGateway(
            text=f"The message did not go through ({push.last_error or 'this device is no longer subscribed'}): turn notifications off and on again"
        )
    return web.json_response({"sent": sent})


def last_attempts(ids: list[int], batch: str, instance: str, *, coordinator: JobCoordinator | None = None):
    """The cards of the episodes' last attempts in that Sonarr ("" the main one; its episode ids are its own),
    newest first: each episode's last one decides."""
    active = sonarr_sync.current_coordinator(coordinator)
    seen = set()
    with sonarr_sync.on_coordinator(active):
        disk_cards = cards_on_disk()
    for card in disk_cards:
        episode = card.get("episodeId")
        if (
            episode not in ids
            or episode in seen
            or card.get("instance", "") != instance
            or (batch and card.get("batch") != batch)
        ):
            continue
        seen.add(episode)
        yield card


def retried_numbering(
    ids: list[int], batch: str, instance: str, *, coordinator: JobCoordinator | None = None
) -> dict | None:
    """The numbering a download was given for itself (from the page: by title, or set for it), which a retry
    of it repeats; None when its last attempt used the series' own. Asked per episode: one's numbering can't
    stand for another's (#108)."""
    numbering = next(
        (
            card["numbering"]
            for card in last_attempts(ids, batch, instance, coordinator=coordinator)
            if card.get("numbering") is not None
        ),
        None,
    )
    if numbering is None:
        return None
    checked = check_numbering(numbering, "the retried download")  # JSON made its season numbers text
    if svc := str(numbering.get("service") or "").strip():
        if sources.SERVICE_TAG_RE.fullmatch(svc):
            checked["service"] = svc
    if ttl := str(numbering.get("title") or "").strip():
        checked["title"] = ttl
    return checked


def retried_replace(ids: list[int], batch: str, instance: str, *, coordinator: JobCoordinator | None = None) -> bool:
    """Whether the attempts a retry repeats were picked with Replace anyway: the retry replaces too (an attempt
    the library kept the same file for is otherwise kept again)."""
    return any(card.get("replace") is True for card in last_attempts(ids, batch, instance, coordinator=coordinator))


def retried_audio(ids: list[int], batch: str, instance: str, *, coordinator: JobCoordinator | None = None) -> str:
    """The audio language a download was asked in (the API's "audio"), which a retry of it asks again; "" for the series' own."""
    return next(
        (
            card["audio_override"]
            for card in last_attempts(ids, batch, instance, coordinator=coordinator)
            if isinstance(card.get("audio_override"), str)
        ),
        "",
    )


def retried_alike(
    ids: list[int], instance: str, *, coordinator: JobCoordinator | None = None
) -> tuple[dict | None, bool, str] | None:
    """The numbering, Replace anyway and audio language an API retry repeats: its episodes' own last attempts',
    None when they differ (episodes of different jobs: one's numbering can't stand for another's)."""
    active = sonarr_sync.current_coordinator(coordinator)
    with sonarr_sync.on_coordinator(active):
        picks = [
            (
                retried_numbering([i], "", instance, coordinator=active),
                retried_replace([i], "", instance, coordinator=active),
                retried_audio([i], "", instance, coordinator=active),
            )
            for i in ids
        ]
    return picks[0] if all(p == picks[0] for p in picks) else None


_RetryGroup = tuple[list[int], dict | None, bool, str, dict | None, str]


def _previous_item_extra_and_service(
    previous: jobs.DownstreamJob | None,
    episode_id: int,
    instance: str,
) -> tuple[dict | None, str]:
    if previous is None:
        return None, ""
    item_id = jobs.episode_item(instance or None, episode_id).id
    eff = previous.request.runtime_options()
    per_item = eff.get("item_options")
    item_eff = (
        per_item.get(item_id) if isinstance(per_item, Mapping) and isinstance(per_item.get(item_id), Mapping) else eff
    )
    raw_extra = item_eff.get("extra")
    rec_extra = copy.deepcopy(dict(raw_extra)) if isinstance(raw_extra, Mapping) else None
    raw_service = item_eff.get("service")
    if not isinstance(raw_service, str) and isinstance(raw_extra, Mapping):
        raw_service = raw_extra.get("service")
    rec_service = (
        raw_service.strip()
        if isinstance(raw_service, str) and sources.SERVICE_TAG_RE.fullmatch(raw_service.strip())
        else ""
    )
    return rec_extra, rec_service


def _retried_groups(
    ids: list[int],
    batch: str,
    instance: str,
    numbering: dict | None,
    replace: bool,
    *,
    previous: jobs.DownstreamJob | None = None,
    extra: dict | None = None,
    service: str = "",
    coordinator: JobCoordinator | None = None,
) -> list[_RetryGroup]:
    """Group retried episodes by their preserved (numbering, replace, audio, extra, service) settings."""
    active = sonarr_sync.current_coordinator(coordinator)
    grouped: dict[tuple[str, bool, str, str, str], _RetryGroup] = {}
    with sonarr_sync.on_coordinator(active):
        for episode_id in ids:
            ep_num = (
                numbering
                if numbering is not None
                else retried_numbering([episode_id], batch, instance, coordinator=active)
            )
            ep_rep = replace or retried_replace([episode_id], batch, instance, coordinator=active)
            ep_aud = retried_audio([episode_id], batch, instance, coordinator=active)
            prev_extra, prev_service = _previous_item_extra_and_service(previous, episode_id, instance)
            ep_extra = extra if extra is not None else prev_extra
            ep_svc = service if service else prev_service
            key = (
                json.dumps(ep_num, sort_keys=True),
                ep_rep,
                ep_aud,
                json.dumps(ep_extra, sort_keys=True),
                ep_svc,
            )
            if key not in grouped:
                grouped[key] = ([], ep_num, ep_rep, ep_aud, ep_extra, ep_svc)
            grouped[key][0].append(episode_id)
    return list(grouped.values())


def _grouped_retry_request(
    ids: list[int],
    sonarr_name: str,
    groups: list[_RetryGroup],
    extra: dict | None,
    found_for: dict[int, int],
    target_service: str = "",
) -> jobs.NormalizedJobRequest:
    per_item: dict[str, dict[str, object]] = {}
    for g_ids, g_num, g_rep, g_aud, g_extra, g_svc in groups:
        eff_extra = g_extra if g_extra is not None else extra
        eff_svc = g_svc or target_service
        for episode_id in g_ids:
            item_id = jobs.episode_item(sonarr_name or None, episode_id).id
            item_req = download_request(
                [episode_id],
                sonarr_name,
                "retry",
                g_rep,
                g_num,
                **({"audio": g_aud} if g_aud else {}),
                **({"extra": eff_extra} if eff_extra is not None else {}),
                **({"service": eff_svc} if eff_svc else {}),
                **({"episode_file_ids": {str(episode_id): found_for[episode_id]}} if episode_id in found_for else {}),
            )
            per_item[item_id] = item_req.runtime_options()
    items = tuple(jobs.episode_item(sonarr_name or None, episode_id) for episode_id in ids)
    effective: dict[str, object] = {
        "kind": "retry",
        **({"extra": extra} if extra is not None else {}),
        **({"service": target_service} if target_service else {}),
        "item_options": per_item,
    }
    return jobs.NormalizedJobRequest(None, None, items, effective, sonarr_name or None)


def _cdm_check_engine(
    service: str,
    config: Mapping[str, object] | None = None,
    *,
    coordinator: JobCoordinator | None = None,
) -> tuple[bool, object]:
    """Return ``(routed_to_worker, engine)`` for admission-time CDM validation of ``service``."""
    coord = sonarr_sync.current_coordinator(coordinator)
    worker_name = sonarr_sync.configured_worker_for_service(service, config, coordinator=coord)
    if worker_name:
        raw_workers = (
            (config.get("settings") or {}).get("workers")
            if isinstance(config, Mapping) and isinstance(config.get("settings"), Mapping)
            else None
        )
        cfg = (
            coord.worker_config(worker_name, workers=raw_workers)
            if isinstance(raw_workers, list)
            else coord.worker_config(worker_name)
        )
        if cfg is not None and cfg.get("enabled") is not False:
            return True, coord.resolve_engine(worker_name, worker_cfg=cfg)
        return True, None
    return False, coord.engine


def cdm_refusal(
    ids: list[int],
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
    target_service: str = "",
) -> str:
    """Why these episodes can't be downloaded: a service among theirs has no CDM at all. Sonarr is asked
    which series they belong to only when a series' service lacks one."""
    active = sonarr_sync.current_coordinator(coordinator)
    with sonarr_sync.on_coordinator(active):
        config = read_config()
    shows: dict = {}
    for tvdb, raw_show in config["series"].items():
        if not sources.managed(raw_show):
            continue
        if active.series_availability:
            raw_show = sonarr_sync.selection_for_series(raw_show, tvdb, active)
        if sonarr_sync.is_multi_source(raw_show):
            shows[tvdb] = raw_show
        else:
            eff = sources.materialize_single_source(raw_show)
            if eff.get("service"):
                shows[tvdb] = eff
    services = (
        {s["service"] for s in shows.values() if s.get("service")}
        | {p["service"] for s in shows.values() for p in (s.get("season_pages") or {}).values() if p.get("service")}
        | {
            src["service"]
            for s in shows.values()
            if sonarr_sync.is_multi_source(s)
            for src in sources.series_sources(s)
        }
        | {
            p["service"]
            for s in shows.values()
            if sonarr_sync.is_multi_source(s)
            for src in sources.series_sources(s)
            for p in (src.get("season_pages") or {}).values()
            if p.get("service")
        }
    )
    target = target_service.strip() if isinstance(target_service, str) else ""
    if target:
        services.add(target)
    lacking: dict[str, str] = {}
    with sonarr_sync.on_coordinator(active):
        for svc in services:
            routed, target_eng = _cdm_check_engine(svc, config, coordinator=active)
            if routed and target_eng is None:
                continue
            why = sonarr_sync.no_cdm(svc, config, engine=target_eng) if routed else sonarr_sync.no_cdm(svc, config)
            if why:
                lacking[svc] = why
    if not lacking:
        return ""
    try:
        with sonarr_sync.on_coordinator(active):
            inst_kw = {"inst": inst} if inst is not None else {}
            episodes = sonarr_sync.chosen_episodes(ids, **inst_kw)
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e, (inst or {}).get("name", "")))
    for ep in episodes:
        show = shows.get(ep["series"]["tvdbId"])
        if not show:
            continue
        if sonarr_sync.is_multi_source(show):
            pages = [sonarr_sync.season_page(src, ep["seasonNumber"]) for src in sources.ordered_sources(show, config)]
            if target:
                matched = [p for p in pages if p["service"] == target]
                if matched:
                    for p in matched:
                        if p["service"] in lacking and not sonarr_sync.stacked(p, config)[0].get("--cdm"):
                            return lacking[p["service"]]
                elif target in lacking:
                    return lacking[target]
            else:
                usable = [
                    p for p in pages if p["service"] not in lacking or sonarr_sync.stacked(p, config)[0].get("--cdm")
                ]
                if not usable and pages:
                    return lacking[pages[0]["service"]]
            continue
        page = sonarr_sync.season_page(show, ep["seasonNumber"])
        if page["service"] in lacking and not sonarr_sync.stacked(page, config)[0].get("--cdm"):
            return lacking[page["service"]]
    return ""


_CDM_REFUSAL_IMPL = cdm_refusal


ADMISSION_TIMEOUT = 10.0
ADMISSION_ERRORS: dict[jobs.RefusalCode, tuple[type[web.HTTPException], str]] = {
    "invalid_request": (web.HTTPBadRequest, "Invalid download request"),
    "active_failed_child": (web.HTTPConflict, "Retry the failed item in Activity"),
    "partial_overlap": (web.HTTPConflict, "Episodes already belong to an active job"),
    "retry_conflict": (web.HTTPConflict, "Review the job in Activity"),
    "persistence_failed": (
        web.HTTPServiceUnavailable,
        "The download job could not be saved",
    ),
    "reconciliation_failed": (
        web.HTTPServiceUnavailable,
        "The download job could not be confirmed",
    ),
    "timeout": (web.HTTPGatewayTimeout, "The download request timed out"),
    "capacity_full": (web.HTTPTooManyRequests, "Too many downloads requested at once"),
    "legacy_queue_invalid": (
        web.HTTPServiceUnavailable,
        "Could not restore the legacy download queue",
    ),
}


def admission_refusal(result: jobs.Refused) -> web.HTTPException:
    headers = {"X-Admission-Outcome": result.outcome, "X-Admission-Code": result.code}
    if result.job_id:
        headers["X-Admission-Job-Id"] = result.job_id
    if result.child_id:
        headers["X-Admission-Child-Id"] = result.child_id
    error, fallback = ADMISSION_ERRORS[result.code]
    return error(text=result.message or fallback, headers=headers)


def download_request(
    ids: list[int],
    sonarr_name: str,
    kind: str,
    replace: bool,
    numbering: dict | None,
    **overrides: object,
) -> jobs.NormalizedJobRequest:
    items = tuple(jobs.episode_item(sonarr_name or None, episode_id) for episode_id in dict.fromkeys(ids))
    effective: dict[str, object] = {"kind": kind, **overrides}
    if kind != "audio_add":
        effective["replace"] = replace
    if numbering is not None:
        effective["numbering"] = numbering
    return jobs.NormalizedJobRequest(None, None, items, effective, sonarr_name or None)


def _capacity_limit_for(coord: JobCoordinator) -> int:
    """Honor monkeypatched ASKED_AT_ONCE overrides while respecting custom coordinator capacity_limit."""
    if ASKED_AT_ONCE != DEFAULT_ASKED_AT_ONCE:
        return ASKED_AT_ONCE
    return coord.capacity_limit


def admit_download(
    store: jobs.JobStore,
    request: jobs.NormalizedJobRequest,
    candidate: str,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
    cancel_event: threading.Event | None = None,
    check_new_job: Callable[[], None] | None = None,
    coordinator: JobCoordinator | None = None,
) -> jobs.AdmissionResult:
    active = sonarr_sync.current_coordinator(coordinator)
    return active.admit_download(
        request,
        candidate,
        store=store,
        now=now,
        deadline=deadline,
        cancel_event=cancel_event,
        check_new_job=check_new_job,
        limit=_capacity_limit_for(active),
        refusal_types=(web.HTTPException,),
    )


def start_admitted_direct_download(
    result: jobs.Added,
    *,
    reserved_slot: StartReservation | None = None,
    coordinator: JobCoordinator | None = None,
) -> bool:
    active = sonarr_sync.current_coordinator(coordinator)
    try:
        start_kw = {"reservation": reserved_slot} if reserved_slot is not None else {}
        thread = sonarr_sync.start_direct_worker(result.job_id, coordinator=active, **start_kw)
        if thread is not None:
            active.track_sync_thread(thread)
        return thread is not None
    finally:
        if reserved_slot is not None:
            reserved_slot.release()
        else:
            active.release_reserved_start(result.job_id)


def start_admitted_download(
    result: jobs.Added,
    ids: list[int],
    *,
    coordinator: JobCoordinator | None = None,
    **options,
) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    thread = None
    try:
        with sonarr_sync.on_coordinator(active):
            if options.get("kind") == "audio_add":
                thread = add_audio_soon(ids, options["audio"], batch=result.job_id)
            else:
                thread = run_sync(ids, batch=result.job_id, **options)
        if isinstance(thread, jobs.Refused):
            raise admission_refusal(thread)
    finally:
        if not isinstance(thread, threading.Thread):
            active.release_reserved_start(result.job_id)


def start_admitted_retry_groups(
    result: jobs.Added,
    groups: list[_RetryGroup],
    *,
    sonarr: str,
    extra: dict | None = None,
    service: str = "",
    coordinator: JobCoordinator | None = None,
) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    previous: threading.Thread | None = None
    any_started = False
    try:
        with sonarr_sync.on_coordinator(active):
            for g_ids, g_num, g_rep, g_aud, g_extra, g_svc in groups:
                after_kw = {"after": previous} if previous is not None else {}
                eff_extra = g_extra if g_extra is not None else extra
                eff_svc = g_svc or service
                extra_kw = {"extra": eff_extra} if eff_extra is not None else {}
                service_kw = {"service": eff_svc} if eff_svc else {}
                started = run_sync(
                    g_ids,
                    replace=g_rep,
                    kind="retry",
                    numbering=g_num,
                    batch=result.job_id,
                    sonarr=sonarr,
                    audio=g_aud,
                    **extra_kw,
                    **service_kw,
                    **after_kw,
                )
                if isinstance(started, jobs.Refused):
                    raise admission_refusal(started)
                if isinstance(started, threading.Thread):
                    any_started = True
                    previous = started
                else:
                    previous = None
    finally:
        if not any_started:
            active.release_reserved_start(result.job_id)


async def request_admission(
    store: jobs.JobStore,
    normalized: jobs.NormalizedJobRequest,
    batch: str,
    ids: list[int],
    *,
    check_new_job: Callable[[], None],
    coordinator: JobCoordinator | None = None,
    retry_groups: list[_RetryGroup] | None = None,
    **options,
) -> jobs.AdmissionResult:
    active = sonarr_sync.current_coordinator(coordinator)
    launch = (
        functools.partial(start_admitted_direct_download, coordinator=active)
        if normalized.direct
        else functools.partial(
            start_admitted_retry_groups,
            groups=retry_groups,
            sonarr=str(options.get("sonarr") or ""),
            extra=options.get("extra"),
            service=str(options.get("service") or ""),
            coordinator=active,
        )
        if retry_groups
        else functools.partial(start_admitted_download, ids=ids, coordinator=active, **options)
    )
    started_at = datetime.now(timezone.utc)
    candidate = batch or jobs.generate_job_id(started_at)
    cancelled = threading.Event()
    deadline = time.monotonic() + ADMISSION_TIMEOUT
    try:
        result = await asyncio.wait_for(
            _run_ui_sync(
                admit_download,
                store,
                normalized,
                candidate,
                now=started_at,
                deadline=deadline,
                cancel_event=cancelled,
                check_new_job=check_new_job,
                coordinator=active,
            ),
            timeout=ADMISSION_TIMEOUT,
        )
    except (asyncio.TimeoutError, TimeoutError, requests.Timeout):
        cancelled.set()
        result = await asyncio.to_thread(
            store.reconcile_admission,
            normalized,
            job_id=candidate,
            not_before=started_at,
        )
    except asyncio.CancelledError:
        cancelled.set()
        result = await asyncio.to_thread(
            store.reconcile_admission,
            normalized,
            job_id=candidate,
            not_before=started_at,
        )
        if isinstance(result, jobs.Added):
            await asyncio.to_thread(launch, result)
        raise
    if isinstance(result, jobs.Added):
        await asyncio.to_thread(launch, result)
    return result


async def run_sync_http(ids: list[int], *, coordinator: JobCoordinator | None = None, **options) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    with sonarr_sync.on_coordinator(active):
        result = await _run_ui_sync(run_sync, ids, **options)
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)


_durable_run_sync = run_sync
_durable_add_audio_soon = add_audio_soon


def v1_download_request(ids: list[int], options: dict) -> jobs.NormalizedJobRequest:
    overrides = {key: options[key] for key in ("proxy", "video", "audio", "service") if key in options}
    return download_request(
        ids,
        options.get("sonarr", ""),
        options.get("kind", "manual"),
        options.get("replace", False),
        options.get("numbering"),
        **overrides,
    )


async def admit_v1_download(
    ids: list[int],
    check_new_job: Callable[[], None],
    *,
    coordinator: JobCoordinator | None = None,
    **options,
) -> dict[str, str]:
    active = sonarr_sync.current_coordinator(coordinator)
    normalized = v1_download_request(ids, options)
    try:
        store = await asyncio.to_thread(active.job_store)
        await asyncio.to_thread(active.ensure_migrated, store)
        if run_sync is _durable_run_sync:
            result = await request_admission(
                store, normalized, "", ids, check_new_job=check_new_job, coordinator=active, **options
            )
        else:
            result = await asyncio.to_thread(store.check_admission, normalized)
            if result is None:
                with sonarr_sync.on_coordinator(active):
                    await _run_ui_sync(check_new_job)
                    result = await _run_ui_sync(run_sync, ids, **options)
    except jobs.LegacyQueueConversionError:
        raise admission_refusal(jobs.ADMISSION_MIGRATION_REFUSAL) from None
    except jobs.JobStoreError:
        raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)
    if isinstance(result, (jobs.Added, jobs.AlreadyQueued)):
        return {"outcome": result.outcome, "job_id": result.job_id}
    return {}


def admit_v1_grouped_downloads(
    groups: list[tuple[list[int], dict]],
    check_new_job: Callable[[], None],
    deadline: float,
    cancelled: threading.Event,
    audio_add: tuple[list[int], str] | None = None,
    *,
    coordinator: JobCoordinator | None = None,
) -> dict:
    active = sonarr_sync.current_coordinator(coordinator)
    if audio_add is not None and add_audio_soon is _durable_add_audio_soon:
        ids, audio = audio_add
        groups = [*groups, (ids, {"kind": "audio_add", "audio": audio})]
        audio_add = None
    requests = [v1_download_request(ids, options) for ids, options in groups]
    results: list[jobs.Added | jobs.AlreadyQueued] = []
    pending: set[str] = set()
    audio_batch = f"audio-{secrets.token_hex(16)}" if audio_add else None

    def check(
        records: tuple[jobs.DownstreamJob, ...],
    ) -> list[jobs.AlreadyQueued | None]:
        active_records = [record for record in records if record.state in jobs.ACTIVE_JOB_STATES]
        prior = []
        for request in requests:
            result = jobs._existing_admission(active_records, request)
            if isinstance(result, jobs.Refused):
                raise admission_refusal(result)
            prior.append(result)
        return prior

    refusal = None

    def merge(document: jobs.StoreDocument) -> jobs.StoreDocument:
        results.clear()
        records = list(document.jobs)
        identifiers = {record.id for record in records}
        timestamp = datetime.now(timezone.utc)
        for request, prior in zip(requests, check(document.jobs)):
            if prior is not None:
                results.append(prior)
                continue
            identifier = jobs.generate_job_id(timestamp, identifiers)
            identifiers.add(identifier)
            children = tuple(jobs.JobChild(f"{identifier}:{item.id}", item) for item in request.items)
            state = "paused" if document.paused_all else "waiting"
            records.append(
                jobs.DownstreamJob(
                    jobs.SCHEMA_VERSION,
                    identifier,
                    request,
                    children,
                    state,
                    timestamp,
                    timestamp,
                )
            )
            results.append(jobs.Added(identifier))
        return document._replace(jobs=tuple(records))

    cap_limit = _capacity_limit_for(active)

    def reserve() -> None:
        if refusal is not None:
            raise refusal
        slots = {result.job_id for result in results if isinstance(result, jobs.Added)}
        if audio_batch is not None:
            slots.add(audio_batch)
        outcome = active._reserve_slots_locked(
            slots,
            limit=cap_limit,
            deadline=deadline,
            cancel_event=cancelled,
        )
        if outcome == "capacity":
            raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
        if outcome == "timeout":
            raise admission_refusal(jobs.ADMISSION_TIMEOUT_REFUSAL)
        pending.update(slots)

    try:
        store = active.job_store() if requests else None
        if store is not None:
            snapshot = active.ensure_migrated(store)
            results.extend(result for result in check(snapshot) if result is not None)
        if audio_add or len(results) != len(requests):
            try:
                check_new_job()
            except web.HTTPException as error:
                refusal = error
        with active.jobs_lock, active.capacity_lock:
            if store is not None and len(results) != len(requests):
                store._update(merge, before_write=reserve)
            if audio_batch is not None and audio_batch not in pending:
                reserve()
        for (ids, options), result in zip(groups, results):
            if isinstance(result, jobs.Added):
                pending.remove(result.job_id)
                start_admitted_download(result, ids, coordinator=active, **options)
        if audio_add is not None and audio_batch is not None:
            with sonarr_sync.on_coordinator(active):
                add_audio_soon(*audio_add, batch=audio_batch)
    except jobs.LegacyQueueConversionError:
        raise admission_refusal(jobs.ADMISSION_MIGRATION_REFUSAL) from None
    except jobs.JobStoreError:
        raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
    finally:
        for job_id in pending:
            active.release_reserved_start(job_id)

    if len(results) <= 1:
        return {"outcome": results[0].outcome, "job_id": results[0].job_id} if results else {}
    return {
        "outcome": "added" if any(isinstance(result, jobs.Added) for result in results) else "already_queued",
        "job_ids": [result.job_id for result in results],
        "jobs": [{"outcome": result.outcome, "job_id": result.job_id} for result in results],
    }


async def admit_v1_audio_groups(
    groups: list[tuple[list[int], dict]],
    check_new_job: Callable[[], None],
    audio_add: tuple[list[int], str] | None = None,
    *,
    coordinator: JobCoordinator | None = None,
) -> dict:
    active = sonarr_sync.current_coordinator(coordinator)
    durable = run_sync is _durable_run_sync and add_audio_soon is _durable_add_audio_soon
    if audio_add or (len(groups) > 1 and run_sync is _durable_run_sync):
        cancelled = threading.Event()
        deadline = time.monotonic() + ADMISSION_TIMEOUT
        operation = asyncio.create_task(
            _run_ui_sync(
                admit_v1_grouped_downloads,
                groups,
                check_new_job,
                deadline,
                cancelled,
                audio_add,
                coordinator=active,
            )
        )
        try:
            result = await asyncio.wait_for(asyncio.shield(operation), ADMISSION_TIMEOUT)
        except asyncio.TimeoutError:
            cancelled.set()
            result = await operation
        except asyncio.CancelledError:
            cancelled.set()
            with suppress(web.HTTPException):
                await operation
            raise
        return result if durable else {}
    results = [await admit_v1_download(ids, check_new_job, coordinator=active, **options) for ids, options in groups]
    return results[0] if len(results) == 1 else {}


async def download(request):
    try:
        return await _download(request)
    except web.HTTPException as error:
        error.text = no_credentials(error.text or error.reason)
        error.headers.setdefault("X-Admission-Outcome", "refused")
        error.headers.setdefault(
            "X-Admission-Code",
            {
                400: "invalid_request",
                409: "still_on_serve",
                429: "capacity",
                502: "upstream_unavailable",
            }.get(error.status, "refused"),
        )
        raise
    except jobs.LegacyQueueConversionError:
        raise admission_refusal(jobs.ADMISSION_MIGRATION_REFUSAL) from None
    except jobs.JobStoreError:
        raise admission_refusal(jobs.ADMISSION_PERSISTENCE_FAILURE) from None
    except (*sonarr.SONARR_ERRORS, EngineError) as error:
        raise web.HTTPBadGateway(
            text=no_credentials(error) or "Downloader could not be reached",
            headers={
                "X-Admission-Outcome": "refused",
                "X-Admission-Code": "upstream_unavailable",
            },
        ) from error


DIRECT_FIELDS = {
    "service",
    "titleId",
    "items",
    "options",
    "serviceOptions",
    "outputDir",
}
DIRECT_ONLY_KEYS = {
    "titleId",
    "title_id",
    "items",
    "serviceOptions",
    "outputDir",
    "output_dir",
    "itemIds",
    "item_ids",
}
DIRECT_KEYS = DIRECT_FIELDS | DIRECT_ONLY_KEYS | {"service_options"}
SONARR_KEYS = {"episodeIds", "tvdbId", "episodes", "sonarr", "numbering", "replace"}
RESERVED_FLAGS = {
    "--wanted",
    "-w",
    "--output",
    "--output-dir",
    "-o",
    "--help",
    "-h",
    "--version",
}


def direct_options(raw: object, specs: list[dict]) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise web.HTTPBadRequest(text="Expected an options object")
    known = {flag: spec for spec in specs for flag in (spec["flag"], spec.get("short")) if flag}
    result: dict[str, object] = {}
    for flag, value in raw.items():
        spec = known.get(flag)
        if not spec or RESERVED_FLAGS.intersection((flag, spec["flag"], spec.get("short"))):
            raise web.HTTPBadRequest(text="Unsupported download option")
        kind = spec["kind"]
        explicit_empty = bool(spec.get("explicit_empty"))
        match kind:
            case "flag":
                valid = isinstance(value, bool)
            case "int":
                valid = type(value) is int
            case "number":
                valid = type(value) is int or isinstance(value, float) and math.isfinite(value)
            case "list" | "int_list":
                valid = (
                    isinstance(value, list)
                    and (bool(value) or (explicit_empty and kind == "list"))
                    and all(
                        type(v) is int
                        if kind == "int_list"
                        else isinstance(v, str) and v.isprintable() and bool(v.strip())
                        for v in value
                    )
                )
            case _:
                valid = (
                    isinstance(value, str)
                    and value.isprintable()
                    and (bool(value.strip()) or (explicit_empty and value == ""))
                )
        choices = spec.get("choices")
        if not valid or (
            choices
            and not (explicit_empty and value in ("", []))
            and any(str(v) not in choices for v in (value if isinstance(value, list) else [value]))
        ):
            raise web.HTTPBadRequest(text=f"Invalid value for {flag}")
        canonical = options.flag_of(spec["name"]) if "name" in spec else spec["flag"]
        if canonical in result or canonical in RESERVED_FLAGS:
            raise web.HTTPBadRequest(text="Duplicate or reserved download option")
        result[canonical] = value
    return result


def direct_request(body: dict, *, coordinator: JobCoordinator | None = None) -> jobs.NormalizedJobRequest:
    if body.keys() - DIRECT_FIELDS:
        raise web.HTTPBadRequest(text="Unknown direct request field")
    service, title, raw = body.get("service"), body.get("titleId"), body.get("items")
    if not isinstance(service, str) or not isinstance(title, str) or not isinstance(raw, list):
        raise web.HTTPBadRequest(text="Expected service, titleId and items")
    items = []
    for item in raw:
        if not isinstance(item, dict) or item.keys() - {"id", "selector", "label"}:
            raise web.HTTPBadRequest(text="Invalid direct item")
        identifier, selector, label = (
            item.get("id"),
            item.get("selector"),
            item.get("label"),
        )
        if (
            not isinstance(identifier, str)
            or not isinstance(label, str)
            or not (selector is None or isinstance(selector, str))
        ):
            raise web.HTTPBadRequest(text="Invalid direct item")
        items.append(jobs.DirectItemRequest(identifier, selector, label))
    active = sonarr_sync.current_coordinator(coordinator)
    try:
        selected = jobs.DirectDownloadRequest(service, title, tuple(items), output_dir=body.get("outputDir"))
        normalized = selected.to_normalized_request(active.downloads_dir())
    except jobs.DirectRequestValidationError as error:
        raise web.HTTPBadRequest(text=str(error)) from error
    dl = direct_options(body.get("options", {}), options.dl_specs())
    if "--server" in dl and dl.get("--remote") is not True:
        raise web.HTTPBadRequest(text="--server requires --remote")
    eng = active.engine
    if dl.get("--remote") is True:
        configured = list(eng.system.config().remote_services)
        target = dl.get("--server") or (configured[0] if len(configured) == 1 else None)
        if not target:
            msg = (
                f"--remote needs --server ({', '.join(configured)})"
                if configured
                else "--remote needs a server in remote_services in downstream.yaml"
            )
            raise web.HTTPBadRequest(text=msg)
        if target not in configured:
            raise web.HTTPBadRequest(text="Unknown remote server")
        server = next(
            (s for s in eng.catalogue.list_relay_services() if s.name == target),
            None,
        )
        if server is None:
            raise EngineError(APIErrorCode.SERVICE_UNAVAILABLE, f"Remote server {target} could not be reached")
        dl = {**dl, "--server": target}
        catalog = server.services
    else:
        catalog = eng.catalogue.list_services().services
    matched = next((s for s in catalog if s.get("tag") == normalized.service), None)
    if matched is None:
        raise web.HTTPBadRequest(text="Unknown service")
    return dataclasses.replace(
        normalized,
        effective_options={
            **normalized.effective_options,
            "options": dl,
            "service_options": direct_options(body.get("serviceOptions", {}), options.service_specs(matched)),
        },
    )


def check_direct_job(request: jobs.NormalizedJobRequest, *, coordinator: JobCoordinator | None = None) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    dl = request.effective_options["options"]
    with sonarr_sync.on_coordinator(active):
        if request.service and isinstance(dl, Mapping) and "--cdm" not in dl and dl.get("--remote") is not True:
            cfg = read_config()
            routed, target_eng = _cdm_check_engine(request.service, cfg, coordinator=active)
            if not routed or target_eng is not None:
                why = (
                    sonarr_sync.no_cdm(request.service, engine=target_eng)
                    if routed
                    else sonarr_sync.no_cdm(request.service)
                )
                if why:
                    raise web.HTTPBadRequest(text=why)
        why = still_on_serve([], direct=request)
    if why:
        raise web.HTTPConflict(text=why)


def direct_retry(body: dict, *, coordinator: JobCoordinator | None = None) -> jobs.Added | jobs.AlreadyQueued:
    active = sonarr_sync.current_coordinator(coordinator)
    batch = body.get("batch")
    if body.keys() - {"batch", "retry", "itemIds"} or not isinstance(batch, str) or not BATCH_ID.fullmatch(batch):
        raise web.HTTPBadRequest(text="Invalid direct retry")
    store = active.job_store()
    record = store.get_job(batch)
    if not record or not record.request.direct:
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    ids = body.get("itemIds")
    if "itemIds" in body and (
        not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids)
    ):
        raise web.HTTPBadRequest(text="Invalid itemIds")
    if ids is None:
        children = [c for c in record.children if c.state in ("failed", "stopped")]
    else:
        children = [child for identifier in ids if (child := record.find_child(identifier)) is not None]
        if len({c.id for c in children}) != len(ids):
            raise web.HTTPBadRequest(text="Invalid itemIds")
    if not children:
        raise web.HTTPBadRequest(text="No matching items to retry")
    normalized = dataclasses.replace(record.request, items=tuple(c.request for c in children))
    if jobs.activity_retry_duplicate(record, normalized):
        return jobs.AlreadyQueued(batch)
    check_direct_job(normalized, coordinator=active)
    staged = stage_activity_retry(store, batch, normalized, coordinator=active)
    if isinstance(staged, jobs.AlreadyQueued):
        return staged
    reserved, before, updated = staged
    added = jobs.Added(batch)
    try:
        start_admitted_direct_download(added, coordinator=active)
    except Exception:
        rollback_activity_retry(store, before, updated, {i.id for i in normalized.items}, coordinator=active)
        raise
    finally:
        if reserved:
            active.release_reserved_start(batch)
    return added


async def direct_download(body: dict, *, coordinator: JobCoordinator | None = None) -> web.Response:
    active = sonarr_sync.current_coordinator(coordinator)
    if body.get("retry") is True:
        result = await _run_ui_sync(direct_retry, body, coordinator=active)
    else:
        normalized = await _run_ui_sync(direct_request, body, coordinator=active)
        store = await asyncio.to_thread(active.job_store)
        await asyncio.to_thread(active.ensure_migrated, store)
        result = await request_admission(
            store,
            normalized,
            "",
            [],
            check_new_job=functools.partial(check_direct_job, normalized, coordinator=active),
            coordinator=active,
        )
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)
    return web.json_response({"running": True, "outcome": result.outcome, "job_id": result.job_id})


def file_changed(found_for: dict[int, int], *, inst: Mapping | None = None) -> str:
    """Why Replace from upgrade finds is refused: an episode's file in Sonarr is no longer the one its find
    was checked against, imported or removed while the list was open (#535). "" when each still is."""
    inst_kw = {"inst": inst} if inst is not None else {}
    now = {e["id"]: e for e in sonarr_sync.chosen_episodes(list(found_for), **inst_kw)} if found_for else {}
    moved = [now.get(i) or {} for i, file in found_for.items() if (now.get(i) or {}).get("episodeFileId") != file]
    if not moved:
        return ""
    names = (
        ", ".join(f"{e['series']['title']} S{e['seasonNumber']:02}E{e['episodeNumber']:02}" for e in moved if e)
        or "these episodes"
    )
    return (
        f"Nothing was replaced: Sonarr's {'file' if len(moved) == 1 else 'files'} for {names} "
        f"{'has' if len(moved) == 1 else 'have'} changed since this list loaded. Load the list again to see what is still worth replacing."
    )


# Retry Later's cooling-off: an episode a service did not have yet is often there within the hour
RETRY_LATER_SECONDS = 3600
_DEFERRED_LOCK = threading.Lock()
_RETRY_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _retry_lock() -> asyncio.Lock:
    """Held while a due Retry Later is admitted and while Delete or Clear drops retries, so a dropped one is never
    admitted. One per event loop: an asyncio.Lock binds to the loop it first waits on."""
    return _RETRY_LOCKS.setdefault(asyncio.get_running_loop(), asyncio.Lock())


async def forget_runs_and_retries_async(keep, coord: JobCoordinator | None = None) -> int:
    async with _retry_lock():
        return await asyncio.to_thread(forget_runs_and_retries, keep, coord)


def _deferred_file(coord: JobCoordinator | None = None) -> Path:
    return (coord or _coordinator()).data_dir() / "deferred_retries.json"


def deferred_retries(coord: JobCoordinator | None = None) -> list[dict]:
    """The episodes Retry Later put off: {"episode", "sonarr", "batch", "at"}, `at` in epoch seconds."""
    entries = read_json(_deferred_file(coord), [])
    return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []


def _keep_deferred(coord: JobCoordinator | None, keep: Callable[[dict], bool], add: Sequence[dict] = ()) -> list[dict]:
    """Rewrite the put-off episodes: those `keep` says plus `add`; returns those dropped."""
    path = _deferred_file(coord)
    with _DEFERRED_LOCK:
        entries = read_json(path, [], strict=True)
        entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
        kept = [e for e in entries if keep(e)]
        if add or len(kept) != len(entries):
            write_atomic(path, json.dumps([*kept, *add]))
    return [e for e in entries if e not in kept]


def defer_retry(body: dict, coord: JobCoordinator | None = None) -> float:
    """Retry Later: one episode retried once RETRY_LATER_SECONDS pass (watch_deferred_retries), not now."""
    ids, batch, sonarr = body.get("episodeIds"), body.get("batch", ""), body.get("sonarr", "")
    if (
        body.keys() - {"episodeIds", "retry", "defer", "batch", "sonarr"}
        or body.get("retry") is not True
        or not (isinstance(ids, list) and len(ids) == 1 and type(ids[0]) is int and ids[0] > 0)
    ):
        raise web.HTTPBadRequest(text="Only a retry of one episode can wait")
    if not isinstance(batch, str) or (batch and not BATCH_ID.fullmatch(batch)):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    if not isinstance(sonarr, str):
        raise web.HTTPBadRequest(text="Choose a Sonarr instance by name")
    at = time.time() + RETRY_LATER_SECONDS
    entry = {"episode": ids[0], "sonarr": sonarr, "batch": batch, "at": at}
    _keep_deferred(coord, lambda e: (e.get("sonarr"), e.get("episode")) != (sonarr, ids[0]), [entry])
    return at


async def run_due_retries(coord: JobCoordinator | None = None, now: float | None = None) -> None:
    """Retry each put-off episode now due, as its Retry would. Each stays saved until its download is admitted or refused
    for good, so a restart, or a refusal for want of room (429) or of a service (5xx), waits for the next look."""
    now = time.time() if now is None else now
    for entry in await asyncio.to_thread(deferred_retries, coord):
        if not (isinstance(entry.get("at"), (int, float)) and entry["at"] <= now):
            continue
        body = {
            "episodeIds": [entry.get("episode")],
            "retry": True,
            **({"batch": entry["batch"]} if entry.get("batch") else {}),
            **({"sonarr": entry["sonarr"]} if entry.get("sonarr") else {}),
        }
        async with _retry_lock():  # Delete or Clear cannot drop it between this look and its admission
            if entry not in await asyncio.to_thread(deferred_retries, coord):
                continue  # put off again, retried by hand or deleted since the list was read
            try:
                await _submit_download(coord or _coordinator(), body)
            except Exception as error:
                if isinstance(error, (web.HTTPTooManyRequests, web.HTTPServerError)) or (
                    isinstance(error, OSError) and not isinstance(error.__cause__, ValueError)
                ):
                    continue  # no room, or a service or the job store down for now: tried again at the next look
                print(
                    f"Could not retry episode {entry.get('episode')} later: {no_credentials(getattr(error, 'text', None) or str(error))}",
                    flush=True,
                )
        await asyncio.to_thread(_keep_deferred, coord, lambda e: e != entry)  # this entry only: a newer one stays


async def watch_deferred_retries(coordinator: JobCoordinator | None = None):
    while True:
        await asyncio.sleep(30)
        try:
            await run_due_retries(coordinator)
        except (OSError, ValueError) as e:
            print(f"Could not read the episodes to retry later: {no_credentials(e)}", flush=True)


async def _download(request):
    coord = _coordinator(request)
    body = await json_object(request)
    if body.get("defer") is True:
        at = await asyncio.to_thread(defer_retry, body, coord)
        return web.json_response({"deferred": True, "retry_at": at})
    ids, sonarr = body.get("episodeIds"), body.get("sonarr", "")
    put_off = (
        [
            e
            for e in await asyncio.to_thread(deferred_retries, coord)
            if e.get("sonarr") == sonarr and e.get("episode") in ids
        ]
        if isinstance(ids, list) and isinstance(sonarr, str)
        else []
    )
    response = await _submit_download(coord, body)
    if put_off:  # tried now: no longer put off, though a Retry Later made while it was admitted stays
        with suppress(OSError):  # the download is admitted all the same; a stale entry's retry is then a duplicate
            await asyncio.to_thread(_keep_deferred, coord, lambda e: e not in put_off)
    return response


async def _submit_download(coord: JobCoordinator, body: dict):
    if DIRECT_ONLY_KEYS.intersection(body) and SONARR_KEYS.intersection(body):
        raise web.HTTPBadRequest(text="Choose a direct or a Sonarr download")
    if not SONARR_KEYS.intersection(body) and (DIRECT_KEYS.intersection(body) or body.get("retry") is True):
        return await direct_download(body, coordinator=coord)
    ids = body.get("episodeIds")
    if not isinstance(ids, list) or not ids or not all(type(i) is int and i > 0 for i in ids):
        raise web.HTTPBadRequest(text="Pick at least one episode")
    ids = list(dict.fromkeys(ids))
    raw_numbering = body.get("numbering")
    if raw_numbering is not None and (
        not isinstance(raw_numbering, dict)
        or any(
            key in raw_numbering and not isinstance(raw_numbering[key], dict) for key in ("season_map", "episode_map")
        )
    ):
        raise web.HTTPBadRequest(text="Download numbering must be an object with episode and season maps")
    try:
        numbering = check_numbering(raw_numbering, "this download") if raw_numbering is not None else None
    except OverflowError as error:
        raise web.HTTPBadRequest(text="Download numbering must contain finite whole numbers") from error
    replace = body.get("replace") is True
    batch = body.get("batch", "")
    if not isinstance(batch, str) or (batch and not BATCH_ID.fullmatch(batch)):
        raise web.HTTPBadRequest(text=UNKNOWN_JOB)
    sonarr_name = body.get("sonarr", "")
    if not isinstance(sonarr_name, str):
        raise web.HTTPBadRequest(text="Choose a Sonarr instance by name")
    raw_service = body.get("service")
    if raw_service is not None and not isinstance(raw_service, str):
        raise web.HTTPBadRequest(text="Expected a service name")
    target_service = raw_service.strip() if isinstance(raw_service, str) else ""
    if target_service and not sources.SERVICE_TAG_RE.fullmatch(target_service):
        raise web.HTTPBadRequest(text="Expected a service name")
    raw_options, raw_service_options = body.get("options"), body.get("service_options")
    if (raw_options is not None and not isinstance(raw_options, dict)) or (
        raw_service_options is not None and not isinstance(raw_service_options, dict)
    ):
        raise web.HTTPBadRequest(text="Expected an options object")
    raw_bypass_ladder = body.get("bypass_ladder")
    if raw_bypass_ladder is not None and not isinstance(raw_bypass_ladder, bool):
        raise web.HTTPBadRequest(text="Expected bypass_ladder to be a boolean")
    bypass_ladder = raw_bypass_ladder is True
    if bypass_ladder and (not isinstance(raw_options, dict) or not raw_options):
        raise web.HTTPBadRequest(text="bypass_ladder requires explicit options")
    extra = None
    if isinstance(raw_options, dict) or isinstance(
        raw_service_options, dict
    ):  # Retry with options: this download's own
        known = await _known_services_async(None, coord)
        checked_options = check_options(real_options(raw_options or {}, {}), options.dl_specs(), "this download")
        if bypass_ladder and not checked_options:
            raise web.HTTPBadRequest(text="bypass_ladder requires explicit options")
        extra = {
            "options": checked_options,
            "service_options": check_options(
                real_options(raw_service_options or {}, {}, dl=False),
                (known or {}).get(target_service) if known is not None else None,
                "this download",
                free=True,
            ),
            **({"bypass_ladder": True} if bypass_ladder else {}),
        }
    extra = _listing_override(body, target_service, extra)
    store = await asyncio.to_thread(coord.job_store)
    await asyncio.to_thread(coord.ensure_migrated, store)
    previous = await asyncio.to_thread(store.get_job, batch) if batch else None
    if previous and previous.request.direct:
        raise web.HTTPBadRequest(text="Use itemIds to retry a direct download")
    inst = sonarr_named(sonarr_name, coordinator=coord)
    profile_upgrade = body.get("profile_upgrade", False)
    if not isinstance(profile_upgrade, bool):
        raise web.HTTPBadRequest(text="Expected an upgrade flag")
    stamps = body.get("profile_stamps", {})
    requested_ids = {str(i) for i in ids}
    if not isinstance(stamps, dict) or not all(
        k in requested_ids
        and v
        and all(isinstance(s, str) and re.fullmatch(r"[0-9a-f]{64}", s) for s in (v if isinstance(v, list) else [v]))
        for k, v in stamps.items()
    ):
        raise web.HTTPBadRequest(text="Invalid profile choices")
    if stamps or profile_upgrade:
        reports = await _run_ui_sync(
            profile_episodes,
            coord,
            ids,
            inst,
            service=target_service,
            extra=extra,
            numbering=numbering,
            include_current=profile_upgrade,
        )
        by_id = {str(r["id"]): r["matches"] for r in reports}
        if stamps.keys() - by_id.keys():
            raise web.HTTPConflict(text="Profile changed. Review the download again.")
        for key, choices in by_id.items():
            reviewed = stamps.get(key)
            if isinstance(reviewed, list):
                if not choices or choices[0]["stamp"] != reviewed[0]:
                    raise web.HTTPConflict(text="Recommended tracks changed. Review the download again.")
                stamps[key] = [d["stamp"] for d in choices if d["stamp"] in reviewed]
                selected = choices[0]
            else:
                selected = next((d for d in choices if not reviewed or d["stamp"] == reviewed), None)
            if not selected:
                raise web.HTTPConflict(text="No matching tracks remain. Review the download again.")
            if profile_upgrade and not selected.get("comparison", {}).get("upgrade"):
                raise web.HTTPConflict(text="The replacement no longer meets the upgrade policy. Check upgrades again.")
            if target_service or profile_upgrade:
                stamps[key] = selected["stamp"]
        if stamps:
            extra = {**(extra or {}), "profile_stamps": stamps}
    found_for = body.get("episodeFileIds", {})  # Replace from upgrade finds: the file each was checked against (#535)
    if not isinstance(found_for, dict) or not all(
        k.isascii() and k.isdigit() and len(k) < 16 and type(v) is int and v > 0 for k, v in found_for.items()
    ):
        raise web.HTTPBadRequest(text='"episodeFileIds" maps episode ids to the file id each was checked against')
    found_for = {int(k): v for k, v in found_for.items() if int(k) in ids}

    def check_new_job() -> None:
        accepts_inst = cdm_refusal is _CDM_REFUSAL_IMPL or (
            inst is not None
            and any(
                p.name == "inst" or p.kind is inspect.Parameter.VAR_KEYWORD
                for p in inspect.signature(cdm_refusal).parameters.values()
            )
        )
        inst_kw = {"inst": inst} if inst is not None and accepts_inst else {}
        with sonarr_sync.on_coordinator(coord):
            if retry_groups is not None and cdm_refusal is _CDM_REFUSAL_IMPL:
                for g_ids, _, _, _, _, g_svc in retry_groups:
                    cdm_kw = {**inst_kw, **({"target_service": g_svc} if g_svc else {})}
                    if why := cdm_refusal(g_ids, **cdm_kw):
                        raise web.HTTPBadRequest(text=why)
            else:
                cdm_kw = (
                    {**inst_kw, **({"target_service": target_service} if target_service else {})}
                    if cdm_refusal is _CDM_REFUSAL_IMPL
                    else dict(inst_kw)
                )
                if why := cdm_refusal(ids, **cdm_kw):
                    raise web.HTTPBadRequest(text=why)
            if why := still_on_serve(ids, sonarr_name):
                raise web.HTTPConflict(text=why)

    retry = body.get("retry") is True
    retry_groups: list[_RetryGroup] | None = None
    audio = ""
    if retry:
        groups = await asyncio.to_thread(
            _retried_groups,
            ids,
            batch,
            sonarr_name,
            numbering,
            replace,
            previous=previous,
            extra=extra,
            service=target_service,
            coordinator=coord,
        )
        if len(groups) > 1:
            retry_groups = groups
        else:
            _, numbering, replace, audio, extra, target_service = groups[0]
    kind = "retry" if retry else "manual"
    normalized = (
        _grouped_retry_request(ids, sonarr_name, retry_groups, extra, found_for, target_service=target_service)
        if retry_groups is not None
        else download_request(
            ids,
            sonarr_name,
            kind,
            replace,
            numbering,
            **({"audio": audio} if audio else {}),
            **({"extra": extra} if extra is not None else {}),
            **({"service": target_service} if target_service else {}),
            **(
                {"episode_file_ids": {str(i): file for i, file in found_for.items()}} if found_for else {}
            ),  # checked again on import (#570)
        )
    )
    # before admission and its deadline (Sonarr may take longer). A job it overlaps answers it as admission would, and
    # at once: that job may end before admission looks again, which would then admit it unchecked
    if found_for and (prior := await asyncio.to_thread(store.check_admission, normalized)) is not None:
        if isinstance(prior, jobs.Refused):
            raise admission_refusal(prior)
        return web.json_response({"running": True, "outcome": prior.outcome, "job_id": prior.job_id})
    if found_for:
        try:

            def _check_file_changed() -> str:
                with sonarr_sync.on_coordinator(coord):
                    inst_kw = {"inst": inst} if inst is not None else {}
                    return file_changed(found_for, **inst_kw)

            why = await asyncio.to_thread(_check_file_changed)
        except sonarr.SONARR_ERRORS as e:
            raise web.HTTPBadGateway(text=sonarr_failure(e, sonarr_name)) from e
        if why:
            raise web.HTTPConflict(text=why, headers={"X-Admission-Code": "file_changed"})
    if retry and previous:
        if jobs.activity_retry_duplicate(previous, normalized):
            return web.json_response({"running": True, "outcome": "already_queued", "job_id": batch})
        await _run_ui_sync(check_new_job)
        task = asyncio.create_task(
            retry_download(
                store,
                normalized,
                batch,
                ids,
                replace,
                numbering,
                sonarr_name,
                audio,
                extra,
                service=target_service,
                coordinator=coord,
                retry_groups=retry_groups,
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    result = await request_admission(
        store,
        normalized,
        batch if previous is None else "",
        ids,
        check_new_job=check_new_job,
        replace=replace,
        kind=kind,
        numbering=numbering,
        sonarr=sonarr_name,
        audio=audio,
        **({"extra": extra} if extra is not None else {}),
        **({"service": target_service} if target_service else {}),
        retry_groups=retry_groups,
        coordinator=coord,
    )
    if isinstance(result, jobs.Refused):
        raise admission_refusal(result)
    return web.json_response({"running": True, "outcome": result.outcome, "job_id": result.job_id})


async def retry_download(
    store: jobs.JobStore,
    normalized: jobs.NormalizedJobRequest,
    batch: str,
    ids: list[int],
    replace: bool,
    numbering: dict | None,
    sonarr_name: str,
    audio: str,
    extra: dict | None = None,
    *,
    service: str = "",
    coordinator: JobCoordinator | None = None,
    retry_groups: list[_RetryGroup] | None = None,
) -> web.Response:
    active = sonarr_sync.current_coordinator(coordinator)
    staged = await asyncio.to_thread(stage_activity_retry, store, batch, normalized, coordinator=active)
    if isinstance(staged, jobs.AlreadyQueued):
        return web.json_response({"running": True, "outcome": staged.outcome, "job_id": batch})
    reserved, before, updated = staged
    unstarted = {item.id for item in normalized.items}
    try:
        if retry_groups:
            if not reserved:
                reserved = await asyncio.to_thread(reserve_activity_retry, batch, coordinator=active)
            reserved = False
            await _run_ui_sync(
                start_admitted_retry_groups,
                jobs.Added(batch),
                retry_groups,
                sonarr=sonarr_name,
                extra=extra,
                service=service,
                coordinator=active,
            )
        else:
            remaining = []
            with sonarr_sync.on_coordinator(active):
                for i in reversed(ids):
                    if extra is None and not service and await join_job(batch, i, replace, sonarr_name, first=True):
                        unstarted.discard(jobs.episode_item(sonarr_name or None, i).id)
                    else:
                        remaining.append(i)
            if remaining:
                if not reserved:
                    reserved = await asyncio.to_thread(reserve_activity_retry, batch, coordinator=active)
                reserved = False
                await _run_ui_sync(
                    start_admitted_download,
                    jobs.Added(batch),
                    list(reversed(remaining)),
                    replace=replace,
                    kind="retry",
                    numbering=numbering,
                    sonarr=sonarr_name,
                    audio=audio,
                    **({"extra": extra} if extra is not None else {}),
                    **({"service": service} if service else {}),
                    coordinator=active,
                )
    except Exception:
        await asyncio.to_thread(rollback_activity_retry, store, before, updated, unstarted, coordinator=active)
        raise
    finally:
        if reserved:
            active.release_reserved_start(batch)
    return web.json_response({"running": True, "outcome": "added", "job_id": batch})


def reserve_activity_retry(batch: str, *, coordinator: JobCoordinator | None = None) -> bool:
    active = sonarr_sync.current_coordinator(coordinator)
    with active.jobs_lock:
        if batch in active.running_jobs:
            return False
        if not active.reserve_start(batch, _capacity_limit_for(active)):
            raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
        return True


def stage_activity_retry(
    store: jobs.JobStore,
    batch: str,
    normalized: jobs.NormalizedJobRequest,
    *,
    coordinator: JobCoordinator | None = None,
) -> tuple[bool, jobs.DownstreamJob, jobs.DownstreamJob] | jobs.AlreadyQueued:
    active = sonarr_sync.current_coordinator(coordinator)
    cap_limit = _capacity_limit_for(active)
    reserved = False

    def reserve() -> None:
        nonlocal reserved
        if batch not in active.running_jobs:
            if not active._reserve_start_locked(batch, cap_limit):
                raise admission_refusal(jobs.ADMISSION_CAPACITY_REFUSAL)
            reserved = True

    with active.jobs_lock, active.capacity_lock:
        try:
            staged = store.stage_activity_retry(batch, normalized, reserve=reserve)
        except Exception as error:
            if reserved:
                active._release_reserved_start_locked(batch)
            if not isinstance(error, jobs.JobStoreError) or not isinstance(error.__cause__, ValueError):
                raise
            raise admission_refusal(
                jobs.Refused(
                    "retry_conflict",
                    "Only failed items in this job can be retried. Reload Activity to see their current state.",
                    batch,
                )
            ) from None
        if isinstance(staged, jobs.AlreadyQueued):
            return staged
        if isinstance(staged, jobs.Refused):
            raise admission_refusal(staged)
        before, updated = staged
        if updated.state == "paused":
            active.paused_jobs.add(batch)
        return reserved, before, updated


def rollback_activity_retry(
    store: jobs.JobStore,
    before: jobs.DownstreamJob,
    staged: jobs.DownstreamJob,
    item_ids: set[str],
    *,
    coordinator: JobCoordinator | None = None,
) -> None:
    active = sonarr_sync.current_coordinator(coordinator)
    with active.jobs_lock:
        restored = store.rollback_activity_retry(before, staged, item_ids)
        if restored is not None and restored.state in jobs.TERMINAL_JOB_STATES:
            active.paused_jobs.discard(restored.id)


MISSING_SERIES_TTL = 15.0  # statistics fresh enough to skip episode fetches for complete series


def _has_no_missing_episodes(series: dict) -> bool:
    """True only when fresh Sonarr statistics prove zero monitored aired non-special episodes lack a file."""
    stats = series.get("statistics")
    if not isinstance(stats, dict):
        return False
    ep_count, file_count = stats.get("episodeCount"), stats.get("episodeFileCount")
    if not isinstance(ep_count, int) or not isinstance(file_count, int) or ep_count > file_count:
        return False
    for season in series.get("seasons") or ():
        if (season.get("seasonNumber") or 0) < 1:
            continue
        sstats = season.get("statistics")
        if not isinstance(sstats, dict):
            continue
        sc, sf = sstats.get("episodeCount"), sstats.get("episodeFileCount")
        if isinstance(sc, int) and isinstance(sf, int) and sc > sf:
            return False
    return True


def missing_of_managed(
    days: int | None,
    now: datetime | None = None,
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[dict]:
    """The episodes DownStream could catch up on: monitored, aired, without a file, of the series it downloads (not
    Sonarr's whole wanted list: other series there are for other download clients), none already waiting in the
    downloads folder; aired within `days` when given. Oldest first."""
    coord = sonarr_sync.current_coordinator(coordinator)
    config = sonarr_sync.read_file(coord) if coordinator is not None else sonarr_sync.read_file()
    now = now or datetime.now(timezone.utc)
    managed = {int(k) for k, v in (config.get("series") or {}).items() if sources.managed(v)}
    client = sonarr_sync._sonarr_client(coord)
    target = sonarr_sync.sonarr_target(inst, coordinator=coord)
    inst_kw = {"inst": inst} if inst is not None else {}
    out = []
    for tvdb, series in client.series_by_tvdb(target, managed, max_age=MISSING_SERIES_TTL).items():
        if tvdb not in managed or not series.get("monitored", True) or _has_no_missing_episodes(series):
            continue
        for ep in client.episodes(target, series_id=series["id"]):
            aired = ep.get("airDateUtc") and sonarr_sync.parse_time(ep["airDateUtc"])
            if (
                not ep.get("monitored", True)
                or ep.get("hasFile")
                or ep.get("seasonNumber", 0) < 1
                or not aired
                or aired > now
                or (days and now - aired > timedelta(days=days))
                or sonarr_sync.episode_folder({**ep, "series": series}, **inst_kw).exists()
            ):
                continue
            out.append(
                {
                    "episodeId": ep["id"],
                    "tvdbId": tvdb,
                    "series": series["title"],
                    "aired": ep["airDateUtc"],
                    "sxxeyy": f"S{ep['seasonNumber']:02}E{ep['episodeNumber']:02}",
                    "title": ep.get("title"),
                }
            )
    return sorted(out, key=lambda e: (e["aired"], e["series"]))


# Upgrades: the files of the series with a quality ladder that are not on its first step, checked against the
# service's tracks, a series' episodes UPGRADE_BATCH at a time. A list-tracks logs in to the service: a pause between two, and only
# when asked (Activity, Upgrades).
UPGRADES_FILE = (
    sonarr_sync.DATA / "upgrades_found.json"
)  # the last check's finds: {"checked", "items"}; another Sonarr's apart


def upgrades_file(name: str = "") -> Path:
    return UPGRADES_FILE.with_name(f"upgrades_found-{name}.json") if name else UPGRADES_FILE


UPGRADE_PAUSE = 2.0  # seconds between two episodes asked of a service
upgrade_scan: dict = {
    "running": False,
    "done": 0,
    "total": 0,
    "series": "",
    "errors": 0,
    "stop": False,
    "sonarr": "",
}
upgrade_errors: dict[
    str, int
] = {}  # each Sonarr's last check that ended: its failures (upgrade_scan is the one running)
upgrade_claim = (
    threading.Lock()
)  # a check's running test and its claim as one step: the scheduled check runs in a worker thread
upgrade_pending: set[int] = set()  # series set up since, to check once (upgrade_check_new), by mj23au


def kept_days(episode_id, keep_days: float) -> float:
    """How long this episode's answer is kept: upgrade_recheck_days, less up to upgrade_recheck_spread % fixed per
    episode, so answers got on one day come due over several checks, not all at once (by mj23au)."""
    spread = float(sonarr_sync.SETTINGS.get("upgrade_recheck_spread", 25) or 0) / 100
    return keep_days * (1 - spread * (zlib.crc32(str(episode_id).encode()) % 1000) / 1000)


def _shared_season_ladder(attached: list[dict], season_num: int, config: Mapping) -> dict | None:
    """Return the shared ladder for a season only when every attached source resolves to the same ladder."""
    resolved = [sonarr_sync.ladder_of(sonarr_sync.season_page(src, season_num), config) for src in attached]
    if resolved and all(lad is not None for lad in resolved) and len({lad["name"] for lad in resolved}) == 1:
        return resolved[0]
    return None


def upgrade_candidates(
    config: dict,
    only: set | None = None,
    *,
    inst: Mapping | None = None,
) -> list[tuple]:
    """Every file of a series with a ladder that is not on its first step, or, with upgrade_other_groups, from another
    release group than the series' downloads carry: (series, show, ladder, episode, track, step). track["ours"] is that
    group, track["group"] the file's other one. only: just those series (tvdb ids); the others' files aren't asked of Sonarr."""
    other_groups = bool(sonarr_sync.SETTINGS.get("upgrade_other_groups"))
    shows = {int(k): v for k, v in (config.get("series") or {}).items() if sources.managed(v)}
    client = sonarr_sync._sonarr_client()
    target = sonarr_sync.sonarr_target(inst)
    work: list[tuple] = []
    for tvdb, serie in client.series_by_tvdb(target, set(shows)).items():
        if only and tvdb not in only:
            continue
        show = shows.get(tvdb)
        if not show or show.get("skip_upgrades"):
            continue
        show = sonarr_sync.selection_for_series(show, tvdb, sonarr_sync.current_coordinator())
        if show.get("_selection") and not show.get("sources"):
            continue
        multi = sonarr_sync.is_multi_source(show)
        if multi:
            attached = sources.ordered_sources(show, config)
            series_ladder = sonarr_sync.series_ladder_of(show, config)
            season_nums = {int(n) for src in attached for n in (src.get("season_pages") or {})}
            has_ladder = bool(series_ladder or sonarr_sync.episode_profiles(show, config)) or any(
                _shared_season_ladder(attached, n, config) is not None or sonarr_sync.episode_profiles(show, config, n)
                for n in season_nums
            )
            if not has_ladder and not show.get("season_ladders") and not show.get("_selection"):
                continue
            prio_upgrade_on = sources.upgrade_by_service_priority_enabled(show, config)
        else:
            show = sources.materialize_single_source(show)
            pages = {n: sonarr_sync.season_page(show, int(n)) for n in show.get("season_pages") or {}}
            if (
                not show.get("season_ladders")
                and not sonarr_sync.episode_profiles(show, config)
                and not any(sonarr_sync.ladder_of(p, config) for p in [show, *pages.values()])
            ):
                continue  # no ladder for any of its services: Sonarr not asked
        every = client.episodes(target, series_id=serie["id"], include_subresources="episodeFile")  # one call, not two
        files = {e["episodeFile"]["id"]: e["episodeFile"] for e in every if e.get("episodeFile")}
        for e in every:
            if not e.get("hasFile") or e.get("seasonNumber", 0) < 1 or e.get("episodeFileId") not in files:
                continue
            years = float(sonarr_sync.SETTINGS.get("upgrade_max_age_years") or 0)
            if (
                years
                and e.get("airDateUtc")
                and datetime.now(timezone.utc) - sonarr_sync.parse_time(e["airDateUtc"])
                > timedelta(days=365.25 * years)
            ):
                continue
            file = files[e["episodeFileId"]]
            effective = sonarr_sync.season_page(show, e["seasonNumber"])
            active = sonarr_sync.series_ladder_of(show, config, e["seasonNumber"])
            if policies := sonarr_sync.episode_profiles(show, config, e["seasonNumber"]):
                if enabled := next((p for p in policies if p["profile"].get("upgrades")), None):
                    track = ladder_track(file.get("mediaInfo") or {})
                    work.append((serie, show, enabled, {**e, "episodeFile": file}, track, None))
                continue
            if show.get("_selection"):
                track = ladder_track(file.get("mediaInfo") or {})
                if quality.eq_height(track):
                    step = quality.step_of(active, track) if active else None
                    work.append((serie, show, active or {}, {**e, "episodeFile": file}, track, step))
                continue
            if multi:
                if effective.get("ladder") == "off":
                    continue
                ladder = active or _shared_season_ladder(attached, e["seasonNumber"], config)
                if not ladder:
                    continue
                season_pages = [sonarr_sync.season_page(src, e["seasonNumber"]) for src in attached]
                season_tags = [page["service"] for page in season_pages]
                file_group = str(file.get("releaseGroup") or "")
                track = ladder_track(file.get("mediaInfo") or {})
                track["added"] = file.get("dateAdded") or ""
                track["release_group"] = file_group
                other_group_possible = False
                if other_groups:
                    groups_stamp = sonarr_sync.release_groups_stamp(show, config, e["seasonNumber"])
                    if groups_stamp:
                        track["ours"] = groups_stamp
                    source_tags = [sonarr_sync.release_group_of(page, config)[0] for page in season_pages]
                    other_group_possible = any(tag and file_group.lower() != tag.lower() for tag in source_tags)
                current_service = sonarr_sync.file_source_service(file, season_tags)
                if current_service:
                    track["source_service"] = current_service
                step = quality.step_of(ladder, track)
                priority_eligible = (
                    prio_upgrade_on
                    and current_service is not None
                    and sources.priority_rank(current_service, show, config, fallback_order=season_tags) > 0
                )
                if step != 1 or other_group_possible or priority_eligible:
                    work.append((serie, show, ladder, e, track, step))
                continue
            page = sonarr_sync.season_page(show, e["seasonNumber"])  # its own page, maybe on another service
            if not (ladder := sonarr_sync.ladder_of(page, config)):
                continue
            ours = sonarr_sync.release_group_of(page, config)[0] if other_groups else ""
            track = ladder_track(file.get("mediaInfo") or {})
            track["added"] = file.get("dateAdded") or ""  # a download's own answer is for a file added after it
            if ours:
                track["ours"] = ours
                if str(file.get("releaseGroup") or "").lower() != ours.lower():
                    track["group"] = (
                        file.get("releaseGroup") or "no group"
                    )  # not ours: the same step from the service replaces it
            if (step := quality.step_of(ladder, track)) != 1 or track.get("group"):
                work.append((serie, page, ladder, e, track, step))
    return work


def scan_upgrades(name: str = "", only: set | None = None) -> bool:
    """Ask each candidate's service which step it has; keep those it has on an earlier step than the file. For
    another Sonarr (name), its files, placed on its own ladder. only: just those series (tvdb ids), asked afresh,
    the other series' finds left as they were."""
    inst = sonarr_sync.SONARRS.get(name) if name else None
    return scan_upgrades_in(inst, name, only)


UPGRADE_BATCH = 10  # episodes of one series asked in one list-tracks: one login for them


def upgrades_seen_file(name: str = "") -> Path:
    """Each episode's last answer, kept upgrade_recheck_days: {episode id: {"checked", "file", "item", "ladder"}}. Another Sonarr's apart."""
    return sonarr_sync.DATA / (f"upgrades_seen-{name}.json" if name else "upgrades_seen.json")


def file_label(track: dict) -> str:
    return quality.track_label(track) + (f" from {track['group']}" if track.get("group") else "")


def upgrade_item(
    serie: dict,
    ladder: dict,
    e: dict,
    track: dict,
    step: int | None,
    best,
    *,
    service: str | None = None,
    upgrade_reason: str = "quality",
    current_service: str | None = None,
) -> dict | None:
    """The episode as Upgrades lists it, when the service has it on an earlier step than its file (on the same step
    too, for a file from another release group than ours or a higher-priority service)."""
    if not best:
        return None
    number, have = best
    if (
        "profile" not in ladder
        and step is not None
        and (number > step or (number == step and not track.get("group") and upgrade_reason != "service"))
    ):
        return None
    label = file_label(track)
    item = {
        "episodeId": e["id"],
        "tvdbId": serie["tvdbId"],
        "series": serie["title"],
        "ladder": ladder["name"],
        "sxxeyy": f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}",
        "title": e.get("title"),
        "file": label,
        "group": track.get("group"),
        "fileStep": step,
        "better": quality.track_label(have),
        "betterStep": number,
        "episodeFileId": e.get("episodeFileId"),
    }
    if service:
        item["service"] = service
        item["upgrade_reason"] = upgrade_reason
        if current_service:
            item["current_service"] = current_service
    return item


def _upgrade_number_for_source(
    lists: dict,
    serie: dict,
    multi_show: dict,
    src: dict,
    e: dict,
    config: Mapping,
) -> str | None:
    """Resolve episode code on a specific attached source ``src``, consulting per-source listing if fresh."""
    page = sonarr_sync.season_page(src, e["seasonNumber"])
    own = sonarr_sync.service_episode(page, e["seasonNumber"], e["episodeNumber"])
    hit = lists.get(str(serie["tvdbId"]))
    if not same_listing(hit, multi_show, config=config) or hit.get("v") != SERVICE_LIST_FORMAT:
        return own
    unique_tags = sources.unique_service_tags(sources.series_sources(multi_show))
    src_hit = sources.lookup_source_entry(
        hit.get("sources"),
        src["service"],
        src["title"],
        unique_services=unique_tags,
        catalog=sources.listing_key(src)[1],
    )
    if not isinstance(src_hit, Mapping) or src_hit.get("error"):
        return own
    if hit.get("matching") != SERVICE_LIST_MATCHING:
        code = f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
        return (page.get("episode_map") or {}).get(code)
    available = src_hit.get("available") or {}
    found_ep = available.get(str(e["id"]))
    if found_ep and (found_ep.get("match") != "title" or found_ep.get("same")):
        return found_ep["service"]
    page_id = page.get("page_of")
    if (not page_id and src_hit.get("untrusted")) or e["id"] in (src_hit.get("number_conflicts") or ()):
        return None
    if own and any(
        m.get("page") == page_id and m.get("match") == "title" and m["service"].split(".")[0] == own.split(".")[0]
        for m in available.values()
    ):
        return None
    listed = {str(t.get("key") or "").split(".")[0] for t in src_hit.get("titles") or [] if t.get("page") == page_id}
    if own and listed and own.split(".")[0] not in listed:
        return None
    if not listed and not available and src_hit.get("count") == 0:
        return None
    return own


def upgrade_number(lists: dict, serie: dict, show: dict, e: dict) -> str | None:
    """The episode's number on the service, for Upgrades: where the series' last listing there found it by its title
    (24 Hours in Police Custody's S05E01 is Channel 4's S02E10); None when that listing gives its own number to
    another episode's title (Channel 4's S04E01 is another episode); else the series' numbering, as before."""
    page = sonarr_sync.season_page(show, e["seasonNumber"])
    own = sonarr_sync.service_episode(page, e["seasonNumber"], e["episodeNumber"])
    hit = lists.get(str(serie["tvdbId"]))
    if (
        not same_listing(hit, show) or hit.get("v") != SERVICE_LIST_FORMAT
    ):  # a 1.4.0 listing can't tell a very title from a close one
        return own  # no listing, or one of another service, URL or numbering: nothing to go by
    if hit.get("matching") != SERVICE_LIST_MATCHING:
        code = f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}"
        return (page.get("episode_map") or {}).get(code)
    available = hit.get("available") or {}
    found = available.get(str(e["id"]))
    if found and (found.get("match") != "title" or found.get("same")):  # a title only when the very title (#12)
        return found["service"]
    page_id = page.get("page_of")
    if (not page_id and hit.get("untrusted")) or e["id"] in (hit.get("number_conflicts") or ()):
        return None
    if own and any(
        m.get("page") == page_id and m.get("match") == "title" and m["service"].split(".")[0] == own.split(".")[0]
        for m in available.values()
    ):
        return None
    listed = {str(t.get("key") or "").split(".")[0] for t in hit.get("titles") or [] if t.get("page") == page_id}
    if own and listed and own.split(".")[0] not in listed:
        return None  # by mj23au: not in the service's last listing (a long series, its old seasons gone): not asked
    return own


def full_check_date(last: dict) -> str | None:
    """When the last full check of this upgrades file started, None before one. Until #525 a series checked on its own
    before any full check dated it with that series' own date: not a full check."""
    # shortcut: that series checked again on its own before #525 hides the old date until the first full check runs;
    # mark a full check in the file if that turns up
    checked = last.get("checked")
    return None if checked in (last.get("series_checked") or {}).values() else checked


def _selection_upgrade(serie, show, ladder, ep, track, step, config):
    coord = sonarr_sync.current_coordinator()
    ranked, _, _, complete = sonarr_sync._probe_and_rank_episode_sources(
        show, {**ep, "series": serie}, config, coord.downloads_dir(), coordinator=coord
    )
    pages = [sonarr_sync.season_page(s, ep["seasonNumber"]) for s in sources.series_sources(show)]
    current = sonarr_sync.file_source_service(ep["episodeFile"], [p["service"] for p in pages])
    for candidate in ranked:
        video, service = candidate["track"], candidate["service"]
        if ladder:
            better, previous = candidate["step"], step
        else:
            current_rank = quality.eq_height(track), quality.track_hdr_rank(track)
            proposed = quality.eq_height(video), quality.track_hdr_rank(video)
            if proposed < current_rank:
                continue
            better, previous = 1, 2 if proposed > current_rank else 1
        upgrade, reason = sources.should_upgrade_candidate(
            current_step=previous,
            current_service=current,
            candidate_step=better,
            candidate_service=service,
            show=show,
            config=config,
        )
        if upgrade:
            item = upgrade_item(
                serie,
                ladder or {"name": ""},
                ep,
                track,
                previous,
                (better, video),
                service=service,
                current_service=current,
                upgrade_reason=reason,
            )
            if item:
                item["listing_id"] = sources.listing_id(candidate["show"])
                if not ladder:
                    item["fileStep"] = item["betterStep"] = None
            return item, complete
    return None, complete


def scan_upgrades_in(inst: dict | None, name: str, only: set | None = None) -> bool:
    """an answer younger than upgrade_recheck_days is reused for the same file; the rest is asked
    per series, UPGRADE_BATCH episodes in one list-tracks (each answer names its season and number). False when
    Sonarr or a service could not be asked: the check is then tried again at the next hourly look."""
    config, found, failed, reused = sonarr_sync.read_file(), [], set(), {}
    config = sonarr_sync.instance_config(inst, config) if inst else config
    upgrade_scan.update(running=True, done=0, total=0, series="", errors=0, stop=False, sonarr=name)
    now = datetime.now(timezone.utc)
    other_groups = bool(sonarr_sync.SETTINGS.get("upgrade_other_groups"))
    keep_days = float(sonarr_sync.SETTINGS.get("upgrade_recheck_days", 30) or 0)
    seen = read_json(upgrades_seen_file(name), {})
    judged, elsewhere = (
        {k: v.get("ladder") for k, v in seen.items()},
        set(),
    )  # elsewhere: failed, their last find of another service, page or ladder
    lists = (
        {} if inst else _read_service_lists(sonarr_sync.current_coordinator())
    )  # kept with the main Sonarr's episode ids only
    try:
        work = upgrade_candidates(config, only, inst=inst) if inst is not None else upgrade_candidates(config, only)
        if only:
            seen = {k: v for k, v in seen.items() if k not in {str(w[3]["id"]) for w in work}}  # asked afresh
        upgrade_scan["total"] = len(work)
        ask: dict[tuple, list] = {}
        multi_ask: dict[tuple, list] = {}
        multi_state: dict[int, dict] = {}
        shows = {int(k): v for k, v in (config.get("series") or {}).items()}
        numbers = {}
        for w in work:
            e = w[3]
            if w[1].get("_selection") and "profile" not in w[2]:
                if upgrade_scan["stop"]:
                    break
                upgrade_scan["series"] = w[0]["title"]
                item, complete = _selection_upgrade(*w, config)
                if item:
                    found.append(item)
                if not complete:
                    failed.add(e["id"])
                    elsewhere.add(e["id"])
                    upgrade_scan["errors"] += 1
                upgrade_scan["done"] += 1
                if UPGRADE_PAUSE:
                    time.sleep(UPGRADE_PAUSE)
                continue
            if "profile" in w[2]:
                if upgrade_scan["stop"]:
                    break
                serie, show, ladder, _, track, _ = w
                upgrade_scan["series"] = serie["title"]
                stamp = sonarr_sync.ladder_stamp(ladder, show, config)
                fingerprint = profile_fingerprint(shows.get(serie["tvdbId"], show), config)
                file_stamp = stream_profiles.disk(ladder, e["episodeFile"])["stamp"]
                hit = seen.get(str(e["id"]))
                if (
                    keep_days
                    and hit
                    and hit.get("file") == e["episodeFileId"]
                    and hit.get("ladder") == stamp
                    and hit.get("profile_stamp") == fingerprint
                    and hit.get("file_stamp") == file_stamp
                    and now - datetime.fromisoformat(hit["checked"]) < timedelta(days=kept_days(e["id"], keep_days))
                ):
                    if hit.get("item"):
                        found.append(hit["item"])
                        reused[e["id"]] = hit["checked"]
                    upgrade_scan["done"] += 1
                    continue
                report = profile_episode(
                    show, {**e, "series": serie}, config, sonarr_sync.current_coordinator(), file=e["episodeFile"]
                )
                item = None
                if decision := next((d for d in report["matches"] if d["comparison"]["upgrade"]), None):
                    comparison = decision["comparison"]
                    item = upgrade_item(
                        serie,
                        ladder,
                        e,
                        track,
                        comparison["current"]["tier"],
                        (decision["tier"], decision["parts"][0]["video"]),
                        service=decision["service"],
                        upgrade_reason=comparison["upgrade"],
                        current_service=comparison["current"]["service"],
                    )
                    if item:
                        item["decision"] = decision
                        item["ladder"] = decision["ladder"]
                        item["profile_stamp"] = fingerprint
                        found.append(item)
                if report["complete"]:
                    seen[str(e["id"])] = {
                        "checked": now.isoformat(),
                        "file": e["episodeFileId"],
                        "item": item,
                        "ladder": stamp,
                        "file_stamp": file_stamp,
                        "profile_stamp": fingerprint,
                    }
                else:
                    failed.add(e["id"])
                    upgrade_scan["errors"] += 1
                    seen.pop(str(e["id"]), None)
                upgrade_scan["done"] += 1
                if UPGRADE_PAUSE:
                    time.sleep(UPGRADE_PAUSE)
                continue
            # Validate against the combined listing before reusing an earlier upgrade suggestion.
            show = shows.get(w[0]["tvdbId"], w[1])
            if sonarr_sync.is_multi_source(show):
                attached = sources.ordered_sources(show, config)
                src_numbers = [
                    (sonarr_sync.season_page(src, e["seasonNumber"]), code)
                    for src in attached
                    if (code := _upgrade_number_for_source(lists, w[0], show, src, e, config))
                ]
                if not src_numbers:
                    seen.pop(str(e["id"]), None)
                    upgrade_scan["done"] += 1
                    continue
                resolved_targets = sources.canonical_upgrade_targets(
                    [[page["service"], str(page.get("title") or ""), code] for page, code in src_numbers]
                )
                hit = seen.get(str(e["id"]))
                if hit and hit.get("download") and "targets" in hit and download_answer_fits(hit, w[4].get("added")):
                    hit = seen[str(e["id"])] = {k: v for k, v in hit.items() if k != "download"} | {
                        "file": e.get("episodeFileId"),
                    }
                if (
                    keep_days
                    and hit
                    and hit.get("file") == e.get("episodeFileId")
                    and hit.get("groups", "") == w[4].get("ours", "")
                    and hit.get("ladder") == sonarr_sync.ladder_stamp(w[2], show, config)
                    and sources.canonical_upgrade_targets(hit.get("targets")) == resolved_targets
                    and now - datetime.fromisoformat(hit["checked"]) < timedelta(days=kept_days(e["id"], keep_days))
                ):
                    upgrade_scan["done"] += 1
                    if hit.get("item"):
                        hit_group = hit["item"].get("group")
                        label_track = {**w[4], "group": hit_group} if hit_group else w[4]
                        found.append(
                            {
                                **hit["item"],
                                "file": file_label(label_track),
                                "episodeFileId": e.get("episodeFileId"),
                            }
                        )
                        reused[e["id"]] = hit["checked"]
                else:
                    multi_state[e["id"]] = {
                        "work": (w[0], show, w[2], e, w[4], w[5]),
                        "attached": attached,
                        "resolved_targets": resolved_targets,
                        "candidates": [],
                        "expected_sources": len(src_numbers),
                        "completed_sources": 0,
                        "failed_sources": 0,
                        "any_generate_dv": False,
                    }
                    for page, ep_code in src_numbers:
                        src_ladder = sonarr_sync.ladder_of(page, config)
                        multi_ask.setdefault((w[0]["id"], page["service"], str(page.get("title"))), []).append(
                            (e["id"], page, src_ladder, ep_code)
                        )
                continue
            eff_show = sources.materialize_single_source(show)
            number = upgrade_number(lists, w[0], eff_show, e)
            if not number:
                seen.pop(str(e["id"]), None)
                upgrade_scan["done"] += 1
                continue
            numbers[e["id"]] = number
            resolved_target = [w[1]["service"], str(w[1].get("title") or ""), number]
            hit = seen.get(str(e["id"]))
            if (
                hit and hit.get("download") and "target" in hit and download_answer_fits(hit, w[4].get("added"))
            ):  # by mj23au
                hit = seen[str(e["id"])] = {k: v for k, v in hit.items() if k != "download"} | {
                    "file": e.get("episodeFileId"),
                }
            if (
                keep_days
                and hit
                and hit.get("file") == e.get("episodeFileId")
                and hit.get("groups", "") == w[4].get("ours", "")
                and hit.get("ladder") == sonarr_sync.ladder_stamp(w[2], w[1], config)
                and hit.get("target") == resolved_target
                and now - datetime.fromisoformat(hit["checked"]) < timedelta(days=kept_days(e["id"], keep_days))
            ):
                upgrade_scan["done"] += 1  # answered lately, for this very file and ladder: not asked again
                if hit.get("item"):  # labelled as the file is labelled now, and for this very file
                    found.append(
                        {
                            **hit["item"],
                            "file": file_label(w[4]),
                            "episodeFileId": e.get("episodeFileId"),
                        }
                    )
                    reused[e["id"]] = hit["checked"]
            else:
                ask.setdefault((w[0]["id"], w[1]["service"], str(w[1].get("title"))), []).append(
                    w
                )  # per series, service and page: one listing
        for chunks in ask.values():
            show = chunks[0][1]
            size = 1 if int(show.get("parts") or 0) > 1 else UPGRADE_BATCH  # parts: one episode at a time, as before
            for start in range(0, len(chunks), size):
                if upgrade_scan["stop"]:
                    break
                chunk = chunks[start : start + size]
                serie, show, ladder = chunk[0][:3]
                upgrade_scan["series"] = serie["title"]
                wanted, asked = {}, False
                for w in chunk:
                    wanted[numbers[w[3]["id"]]] = w
                try:
                    if not wanted:
                        continue
                    first = next(iter(wanted.values()))[3]
                    request = sonarr_sync.download_request(
                        show,
                        config,
                        next(iter(wanted)),
                        sonarr_sync.episode_folder(
                            {**first, "series": serie}, **({"inst": inst} if inst is not None else {})
                        ),
                    )
                    if request.get("remote"):
                        continue  # a --remote download lists no tracks
                    request["wanted"] = list(wanted)
                    asked = True
                    listed = sonarr_sync.list_tracks(show, config, request, ladder) or []
                except (EngineError, ValueError) as err:
                    upgrade_scan["errors"] += 1
                    failed.update(w[3]["id"] for w in wanted.values())  # their last finds stay until they are asked,
                    # unless judged elsewhere (#572); --generate-dv either way, as an outage can't tell it
                    here = {sonarr_sync.ladder_stamp(ladder, show, config, dv) for dv in (False, True)} | {None}
                    elsewhere.update(w[3]["id"] for w in wanted.values() if judged.get(str(w[3]["id"])) not in here)
                    print(
                        f"Upgrades: {serie['title']} {', '.join(wanted)}: {err}",
                        flush=True,
                    )
                    continue
                finally:
                    upgrade_scan["done"] += len(chunk)
                    if asked:  # a pause between two asks of a service, none when nothing was asked
                        time.sleep(UPGRADE_PAUSE)
                by_key: dict[str, list] = {}
                for ep in listed:
                    t = ep.get("title") or {}
                    if t.get("season") is not None and t.get("number") is not None:
                        by_key.setdefault(f"S{int(t['season']):02}E{int(t['number']):02}", []).append(ep)
                if len(wanted) == 1 and listed and not by_key:  # one episode asked, its answer without a title
                    by_key[next(iter(wanted))] = listed
                stamp = sonarr_sync.ladder_stamp(
                    ladder, show, config, bool(request.get("generate_dv"))
                )  # as climb judges it
                for key, (serie_, show_, ladder_, e, track, step) in wanted.items():
                    resolved_target = [show_["service"], str(show_.get("title") or ""), key]
                    parts = by_key.get(key.split(".")[0])
                    if parts is None:  # left out of the answer, not on the service now: kept as such, asked
                        seen[str(e["id"])] = {
                            "checked": now.isoformat(),
                            "file": e.get("episodeFileId"),
                            "item": None,
                            "groups": track.get("ours", ""),
                            "ladder": stamp,
                            "target": resolved_target,
                            "absent": True,
                        }  # again once due (by mj23au)
                        continue
                    item = upgrade_item(
                        serie,
                        ladder,
                        e,
                        track,
                        step,
                        quality.climb(ladder, parts, bool(request.get("generate_dv"))),
                    )
                    seen[str(e["id"])] = {
                        "checked": now.isoformat(),
                        "file": e.get("episodeFileId"),
                        "item": item,
                        "groups": track.get("ours", ""),
                        "ladder": stamp,
                        "target": resolved_target,
                    }
                    if item:
                        found.append(item)
        for entries in multi_ask.values():
            first_page = entries[0][1]
            size = 1 if int(first_page.get("parts") or 0) > 1 else UPGRADE_BATCH
            for start in range(0, len(entries), size):
                if upgrade_scan["stop"]:
                    break
                chunk = entries[start : start + size]
                page = chunk[0][1]
                src_ladder = chunk[0][2]
                serie = multi_state[chunk[0][0]]["work"][0]
                upgrade_scan["series"] = serie["title"]
                wanted_map: dict[str, list[tuple[int, dict, dict]]] = {}
                for ep_id, entry_page, entry_ladder, ep_code in chunk:
                    wanted_map.setdefault(ep_code, []).append((ep_id, entry_page, entry_ladder))
                asked = False
                try:
                    if not wanted_map:
                        continue
                    first_ep = multi_state[chunk[0][0]]["work"][3]
                    request = sonarr_sync.download_request(
                        page,
                        config,
                        next(iter(wanted_map)),
                        sonarr_sync.episode_folder(
                            {**first_ep, "series": serie}, **({"inst": inst} if inst is not None else {})
                        ),
                    )
                    if request.get("remote"):
                        for ep_id, _, _, _ in chunk:
                            multi_state[ep_id]["completed_sources"] += 1
                        continue
                    request["wanted"] = list(wanted_map)
                    asked = True
                    listed = sonarr_sync.list_tracks(page, config, request, src_ladder or EVERY_TRACK) or []
                except (EngineError, ValueError) as err:
                    upgrade_scan["errors"] += 1
                    for ep_id, _, _, _ in chunk:
                        multi_state[ep_id]["failed_sources"] += 1
                    print(
                        f"Upgrades: {serie['title']} ({page['service']}) {', '.join(wanted_map)}: {err}",
                        flush=True,
                    )
                    continue
                finally:
                    if asked:
                        time.sleep(UPGRADE_PAUSE)
                by_key = {}
                for ep_item in listed:
                    t = ep_item.get("title") or {}
                    if t.get("season") is not None and t.get("number") is not None:
                        by_key.setdefault(f"S{int(t['season']):02}E{int(t['number']):02}", []).append(ep_item)
                if len(wanted_map) == 1 and listed and not by_key:
                    by_key[next(iter(wanted_map)).split(".")[0]] = listed
                gen_dv = bool(request.get("generate_dv"))
                for ep_code, ep_entries in wanted_map.items():
                    parts = by_key.get(ep_code.split(".")[0])
                    for ep_id, entry_page, entry_ladder in ep_entries:
                        st = multi_state[ep_id]
                        st["completed_sources"] += 1
                        if gen_dv:
                            st["any_generate_dv"] = True
                        if not parts:
                            continue
                        series_lad = st["work"][2]
                        if entry_ladder is None:
                            best_track = quality.best_video_track(parts, request)
                            if best_track is None:
                                continue
                            mapped = quality.map_tracks_to_ladder(
                                series_lad,
                                parts,
                                gen_dv,
                                selected_track=best_track,
                                req=request,
                            )
                            if mapped is None:
                                continue
                            rank_step, cand_track = mapped
                        else:
                            climbed = quality.climb(entry_ladder, parts, gen_dv)
                            if climbed is None:
                                continue
                            num_step, cand_track = climbed
                            if entry_ladder["name"] != series_lad["name"]:
                                mapped = quality.map_tracks_to_ladder(
                                    series_lad,
                                    parts,
                                    gen_dv,
                                    source_step=entry_ladder["steps"][num_step - 1],
                                    selected_track=cand_track,
                                    req=request,
                                )
                                if mapped is None:
                                    continue
                                rank_step, cand_track = mapped
                            else:
                                rank_step = num_step
                        st["candidates"].append(
                            {
                                "service": entry_page["service"],
                                "page": entry_page,
                                "ladder_step": rank_step,
                                "track": cand_track,
                            }
                        )
        for ep_id, st in multi_state.items():
            serie, multi_show, ladder, e, track, step = st["work"]
            upgrade_scan["done"] += 1
            season_pages = [sonarr_sync.season_page(src, e["seasonNumber"]) for src in st["attached"]]
            season_tags = [page["service"] for page in season_pages]
            current_service = track.get("source_service")
            item = None
            best_step: int | None = None
            best_svc = ""
            if st["candidates"]:
                ranked = sources.rank_candidates(
                    st["candidates"],
                    ladder=ladder,
                    show=multi_show,
                    config=config,
                    fallback_order=season_tags,
                )
                best = ranked[0]
                best_step = best["ladder_step"]
                best_track = best["track"]
                best_svc = best["service"]
                cand_track_info = track
                if other_groups:
                    winner_ours = sonarr_sync.release_group_of(best["page"], config)[0]
                    file_group = str(track.get("release_group") or "")
                    if winner_ours and file_group.lower() != winner_ours.lower():
                        cur_matches_own = False
                        if current_service and not sources.upgrade_by_service_priority_enabled(multi_show, config):
                            for cur_page in season_pages:
                                if cur_page["service"] == current_service:
                                    cur_ours = sonarr_sync.release_group_of(cur_page, config)[0]
                                    if cur_ours and file_group.lower() == cur_ours.lower():
                                        cur_matches_own = True
                                        break
                        if not cur_matches_own:
                            cand_track_info = {**track, "group": file_group or "no group"}
                should_up, reason = sources.should_upgrade_candidate(
                    current_step=step,
                    current_service=current_service,
                    candidate_step=best_step,
                    candidate_service=best_svc,
                    show=multi_show,
                    config=config,
                    fallback_order=season_tags,
                )
                if not should_up and best_step == step and cand_track_info.get("group"):
                    should_up, reason = True, "quality"
                if should_up:
                    item = upgrade_item(
                        serie,
                        ladder,
                        e,
                        cand_track_info,
                        step,
                        (best_step, best_track),
                        service=best_svc,
                        upgrade_reason=reason,
                        current_service=current_service,
                    )
            if item:
                found.append(item)
            incomplete = (
                st["failed_sources"] > 0 or st["completed_sources"] + st["failed_sources"] < st["expected_sources"]
            )
            best_is_top = (
                item is not None
                and best_step == 1
                and sources.priority_rank(best_svc, multi_show, config, fallback_order=season_tags) == 0
            )
            if incomplete and not best_is_top:
                if st["failed_sources"] > 0:
                    failed.add(ep_id)
                    here = {sonarr_sync.ladder_stamp(ladder, multi_show, config, dv) for dv in (False, True)} | {None}
                    if judged.get(str(ep_id)) not in here:
                        elsewhere.add(ep_id)
            else:
                stamp = sonarr_sync.ladder_stamp(ladder, multi_show, config, st["any_generate_dv"])
                seen[str(ep_id)] = {
                    "checked": now.isoformat(),
                    "file": e.get("episodeFileId"),
                    "item": item,
                    "groups": track.get("ours", ""),
                    "ladder": stamp,
                    "targets": st["resolved_targets"],
                    **({"absent": True} if not st["candidates"] else {}),
                }
        with sonarr_sync.upgrades_lock:  # a download's own answer noted while this check ran stays (by mj23au)
            for k, v in read_json(upgrades_seen_file(name), {}).items():
                if v.get("download") and v.get("checked", "") > (seen.get(k) or {}).get("checked", ""):
                    seen[k] = v
            write_atomic(upgrades_seen_file(name), json.dumps(seen))
        with sonarr_sync.upgrades_lock:  # with drop_upgrade_find: a replace that ended during the check stays done
            last = read_json(upgrades_file(name), {})
            before = last if only else {}
            if only:  # the checked series replace their own finds; the rest, and when it was checked, stay
                found = [i for i in before.get("items") or [] if i.get("tvdbId") not in only] + found
            elif failed:  # a full check a service failed keeps the last date below: what it asked is dated by this
                # check, an answer it reused by the check that made it
                found = [{**i, "checked": reused.get(i["episodeId"], now.isoformat())} for i in found]
            got = {i.get("episodeId") for i in found}
            # a find kept as its service failed keeps the date of the check that made it: Upgrades judges it by that
            dated = last.get("series_checked") or {}
            found += [
                {
                    **i,
                    "checked": i.get("checked") or dated.get(str(i.get("tvdbId"))) or last.get("checked"),
                }
                for i in last.get("items") or []
                if i.get("episodeId") in failed - elsewhere and i.get("episodeId") not in got
            ]
            # a series checked on its own keeps its own date, shown on its card; a full check starts them afresh
            alone = (
                {
                    **(before.get("series_checked") or {}),
                    **{str(t): now.isoformat() for t in only},
                }
                if only
                else {}
            )
            # the series checked (those with a file the ladder could better): Episodes then goes by what was found for them
            scanned = sorted({w[0]["tvdbId"] for w in work} | (set(before.get("scanned") or []) if only else set()))
            # a full check is dated from its start: a replace that ended during it is hidden as done. One a service
            # failed keeps the last date, so the scheduled check tries again at the next hourly look. A series checked
            # on its own never dates it (None until a full check), else the scheduler would think the rest were checked
            checked = full_check_date(last) if only or failed else now.isoformat()
            write_atomic(
                upgrades_file(name),
                json.dumps(
                    {
                        "checked": checked,
                        "items": found,
                        "stopped": upgrade_scan["stop"] or bool(before.get("stopped")),
                        "series_checked": alone,
                        "scanned": scanned,
                    }
                ),
            )
        return not failed
    except sonarr.SONARR_ERRORS as err:
        upgrade_scan["errors"] += 1
        print(f"Upgrades: {sonarr_failure(err, name)}", flush=True)
        return False
    finally:
        upgrade_errors[name] = upgrade_scan["errors"]
        upgrade_scan.update(running=False, series="")


async def upgrade_groups(_):
    """Settings › Quality, Release Groups: the release group each set-up series' downloads carry, grouped, and where it is set."""

    def found():
        config = _read_config_readonly()
        defaults = sonarr_sync.release_group_defaults()
        out, none = {}, []
        for key, show in (config.get("series") or {}).items():
            if not show.get("service"):
                continue
            tag, where = sonarr_sync.release_group_of(show, config, defaults=defaults)
            if tag:
                out.setdefault((tag, where), []).append(int(key))
            else:
                none.append(int(key))
        return [
            {"group": t, "where": w, "series": ids} for (t, w), ids in sorted(out.items(), key=lambda x: -len(x[1]))
        ], none

    groups, none = await _run_ui_sync(found)
    return web.json_response({"groups": groups, "none": none})


# ---- Languages (Sonarr 5): the library's files without an accepted or the preferred audio, from Sonarr's own tracks ----
LANGUAGES_FILE = sonarr_sync.DATA / "languages_found.json"  # the last check: {"checked", "items", "stopped"}
language_scan = {
    "running": False,
    "done": 0,
    "total": 0,
    "series": "",
    "errors": 0,
    "stop": False,
}


def file_languages(f: dict) -> tuple[list[str], list[str]]:
    """A file's audio languages and its forced subtitles' (fr, en), from Sonarr 5's tracks; "und" (no tag) left out."""
    info = f.get("mediaInfo") or {}

    # its region kept (pt-PT is not pt-BR): speaks() already takes a plain fr for fr-FR or fr-CA
    def lang(tag) -> str:  # each part on its own: eng-US is en-us, as speaks() reads it
        code, _, region = str(tag).strip(" '[]").lower().partition("-")
        code = sonarr_sync.LANGS.get(code, code)
        return f"{code}-{region}" if region else code

    audio = [
        lang(a["language"]) for a in info.get("audioStreams") or [] if a.get("language") and a["language"] != "und"
    ]
    forced = [lang(x["language"]) for x in info.get("subtitleStreams") or [] if x.get("forced") and x.get("language")]
    return list(dict.fromkeys(audio)), list(dict.fromkeys(forced))


def scan_languages() -> None:
    """Each set-up series' files, as Sonarr 5 reads their tracks: those with none of the accepted audio languages, or
    without the preferred one. One episode list and one file list per series; nothing downloaded."""
    config, found = read_config(), []
    language_scan.update(running=True, done=0, total=0, series="", errors=0)  # stop: cleared by languages_action
    try:
        shows = {int(k): v for k, v in (config.get("series") or {}).items() if v.get("service") and v.get("title")}
        client = sonarr_sync._sonarr_client()
        target = sonarr_sync.sonarr_target()
        series = [(tvdb, s) for tvdb, s in client.series_by_tvdb(target, set(shows)).items() if tvdb in shows]
        language_scan["total"] = len(series)
        for tvdb, serie in series:
            if language_scan["stop"]:
                break
            show, language_scan["series"] = shows[tvdb], serie["title"]
            try:
                pages = [
                    show,
                    *(sonarr_sync.season_page(show, int(n)) for n in show.get("season_pages") or {}),
                ]
                if any(
                    sonarr_sync.accepted_audio(s, config, serie) or sonarr_sync.preferred_audio(s, config)
                    for s in pages
                ):
                    episodes: dict[int, list[dict]] = {}  # a file holding two episodes (a double) is each one's
                    for e in client.episodes(target, series_id=serie["id"]):
                        if e.get("hasFile"):
                            episodes.setdefault(e["episodeFileId"], []).append(e)
                    for f in client.episode_files(target, serie["id"]):
                        audio, forced = file_languages(f)
                        if not audio:
                            continue  # untagged tracks say nothing either way
                        for e in episodes.get(f.get("id")) or []:
                            own = sonarr_sync.season_page(
                                show, e["seasonNumber"]
                            )  # a season on a page of its own downloads from there
                            accepted, prefer = (
                                sonarr_sync.accepted_audio(own, config, serie),
                                sonarr_sync.preferred_audio(own, config),
                            )  # orig: its own
                            lacks = (
                                "accepted"
                                if accepted and not sonarr_sync.speaks(audio, accepted)
                                else "preferred"
                                if prefer and not sonarr_sync.speaks(audio, [prefer])
                                else ""
                            )
                            if not lacks:
                                continue
                            found.append(
                                {
                                    "tvdbId": tvdb,
                                    "series": serie["title"],
                                    "episodeId": e["id"],
                                    "episodeFileId": f.get("id"),  # Download Again replaces only this file (#248)
                                    "season": e["seasonNumber"],
                                    "number": e["episodeNumber"],
                                    "sxxeyy": f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}",
                                    "file": Path(str(f.get("relativePath") or f.get("path") or "")).name,
                                    "audio": audio,
                                    "forced": forced,
                                    "lacks": lacks,
                                    "want": prefer if lacks == "preferred" else ", ".join(accepted),
                                }
                            )
            except (requests.RequestException, ValueError, KeyError) as err:
                language_scan["errors"] += 1
                print(f"Languages: {serie['title']}: {no_credentials(err)}", flush=True)
            language_scan["done"] += 1
        write_atomic(
            LANGUAGES_FILE,
            json.dumps(
                {
                    "checked": datetime.now(timezone.utc).isoformat(),
                    "items": found,
                    "stopped": language_scan["stop"],
                }
            ),
        )
    except sonarr.SONARR_ERRORS as err:
        language_scan["errors"] += 1
        print(f"Languages: {sonarr_failure(err)}", flush=True)
    finally:
        language_scan.update(running=False, series="")


async def languages(request):
    """Activity, Languages: the last check's files, each said waiting when its preferred audio is watched for."""
    last = await asyncio.to_thread(read_json, LANGUAGES_FILE, {})
    watched = await asyncio.to_thread(read_json, sonarr_sync.UPGRADES_FILE, {})
    items = [{**i, "waiting": str(i["episodeId"]) in watched} for i in last.get("items") or []]
    return web.json_response(
        {
            "scan": {k: v for k, v in language_scan.items() if k != "stop"},
            "checked": last.get("checked"),
            "items": items,
            "stopped": bool(last.get("stopped")),
        }
    )


async def languages_action(request):
    """Start a check of the files' tracks, or stop the one going on."""
    if request.match_info["action"] == "stop":
        language_scan["stop"] = True
    elif not language_scan["running"]:
        language_scan["running"] = (
            True  # before the wait below: a second click meanwhile (another tab) is not a second check
        )
        language_scan["stop"] = False  # here, not in the scan: a Stop sent during the wait ends the check
        try:  # its answer at once, not a scan that fails out of sight
            coord = _coordinator(request)
            await asyncio.to_thread(
                lambda: sonarr_sync._sonarr_client(coord).get(
                    sonarr_sync.sonarr_target(coordinator=coord), "system/status"
                )
            )
        except sonarr.SONARR_ERRORS as e:
            language_scan["running"] = False
            raise web.HTTPBadGateway(text=sonarr_failure(e)) from None
        threading.Thread(target=scan_languages, daemon=True).start()
    return web.json_response({"running": language_scan["running"]})


async def languages_wait(request):
    """The episodes picked in Languages, watched for their preferred audio: the hourly check gets it (added, or the
    episode again) once their service has it."""
    body = await json_object(request)
    ids = {int(x) for x in body.get("episodeIds") or [] if re.fullmatch(r"\d{1,9}", str(x))}
    config = read_config()
    picked = [
        i
        for i in (await asyncio.to_thread(read_json, LANGUAGES_FILE, {})).get("items") or []
        if i["episodeId"] in ids and i["lacks"] == "preferred"
    ]
    for i in picked:
        show = sonarr_sync.season_page(
            config["series"].get(i["tvdbId"]) or {}, i["season"]
        )  # as check_upgrades asks it
        if not show.get("service"):
            continue
        ep = {
            "id": i["episodeId"],
            "seasonNumber": i["season"],
            "episodeNumber": i["number"],
            "series": {"tvdbId": i["tvdbId"], "title": i["series"]},
        }
        sonarr_sync.note_upgrade(
            ep,
            show,
            sonarr_sync.service_episode(show, i["season"], i["number"]) or i["sxxeyy"],
            i["want"],
        )
    return web.json_response({"watched": len(picked)})


LIBRARY_DIRS = 500  # folders listed at most in one place


def local_dirs(path: str) -> dict:
    """The folders in a folder of DownStream's own (its container's): names only, never a file."""
    path = path or "/"
    if not posixpath.isabs(path) or ".." in path.split("/"):
        raise web.HTTPBadRequest(text=f"{path} must be a full path, from /, without ..")
    here = Path(path)
    try:
        names = sorted(
            (e.name for e in os.scandir(here) if e.is_dir() and not e.name.startswith(".")),
            key=str.lower,
        )
    except OSError as e:
        raise web.HTTPBadRequest(text=f"{path}: {e.strerror or e}") from None
    return {
        "path": str(here),
        "parent": None if str(here) == "/" else str(here.parent),
        "dirs": [str(here / n) for n in names][:LIBRARY_DIRS],
    }


def sonarr_dirs(path: str, *, inst: Mapping | None = None) -> dict:
    """The folders in a folder as Sonarr sees it, from its own folder browser (that of Add Root Folder)."""
    found = sonarr_sync._sonarr_client().filesystem(sonarr_sync.sonarr_target(inst), path)
    trim = lambda p: str(p or "").rstrip("/\\") or str(p or "")
    dirs = [trim(d.get("path")) for d in found.get("directories") or [] if d.get("path")]
    return {
        "path": trim(path),
        "parent": trim(found.get("parent")) or None if path not in ("", "/") else None,
        "dirs": dirs[:LIBRARY_DIRS],
    }


async def library_browse(request):
    """Settings › Audio, Library Folders: the folders to pick the library from, as Sonarr (side=sonarr) or DownStream sees them."""
    side, path = request.query.get("side"), request.query.get("path", "").strip()[:1024]
    inst = sonarr_named(request.query.get("sonarr", ""))  # another Sonarr's folders, as it sees them
    if side == "local":
        return web.json_response(await asyncio.to_thread(local_dirs, path))
    if side != "sonarr":
        raise web.HTTPBadRequest(text="side is sonarr or local")
    try:
        inst_kw = {"inst": inst} if inst is not None else {}
        return web.json_response(await asyncio.to_thread(lambda: sonarr_dirs(path, **inst_kw)))
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(
            text=f"Sonarr did not list {path or 'its folders'}: {no_credentials(e)}. Check that Sonarr is running, then try again."
        ) from None


LIBRARY_GUESSES = [
    "/library",
    "/media",
    "/tv",
    "/mnt",
]  # where a library is usually mounted, besides the container's mounts


def library_guess(sonarr_path: str) -> dict | None:
    """Both folders, found: the mounted folder holding the end of a real file's path as Sonarr names it (/Syno/Dessins
    Animés/… is /library/Dessins Animés/…: /Syno as Sonarr sees it, /library as DownStream does). None when none does."""
    skip = (
        "/proc",
        "/sys",
        "/dev",
        "/run",
        "/etc",
        "/boot",
        "/data",
        "/tmp",  # nosec B108 - mount-skip allowlist entry, not temp file creation
        "/downloader-config",
    )  # the system's, ours
    try:  # the container's own mounts: a library bound in at any name
        mounts = [line.split()[1].replace("\\040", " ") for line in Path("/proc/self/mounts").read_text().splitlines()]
    except OSError:
        mounts = []
    parts = PurePosixPath(sonarr_path.replace("\\", "/")).parts
    for top in dict.fromkeys([*LIBRARY_GUESSES, *(m for m in mounts if m != "/" and not m.startswith(skip))]):
        for k in range(2, len(parts) - 1):  # the shortest Sonarr folder first: it holds the most series
            try:
                found = Path(top, *parts[k:]).is_file()
            except OSError:  # a mount it may not read (/boot/efi): not there
                found = False
            if found:
                if re.match(
                    r"[A-Za-z]:[\\/]", sonarr_path
                ):  # a Windows Sonarr: its drive and separators, so the root is a prefix of its paths
                    sep = "\\" if "\\" in sonarr_path else "/"
                    return {"sonarr_root": sep.join(parts[:k]), "local_root": top}
                return {"sonarr_root": "/" + "/".join(parts[1:k]), "local_root": top}
    return None


def library_check(root: str, local: str, *, inst: Mapping | None = None) -> dict:
    """Sonarr's root folders, and whether DownStream finds a real episode file of Sonarr's with these two folders."""
    out = {"roots": [], "ok": None, "sonarr_path": "", "local_path": "", "why": ""}
    client = sonarr_sync._sonarr_client()
    target = sonarr_sync.sonarr_target(inst)
    try:
        out["roots"] = [str(r["path"]).rstrip("/\\") or r["path"] for r in client.root_folders(target) if r.get("path")]
        # several root folders: the one setting converts a single folder, their common one holds them all
        common = (
            posixpath.commonpath(out["roots"])
            if len(out["roots"]) > 1 and all(r.startswith("/") for r in out["roots"])
            else ""
        )
        out["common"] = common if common not in ("", "/") else ""
        root = root.rstrip("/\\")
        under = lambda p: not root or p == root or p.startswith(root + "/") or p.startswith(root + "\\")
        serie = next(
            (
                s
                for s in client.series_by_tvdb(target, set()).values()
                if (s.get("statistics") or {}).get("episodeFileCount") and under(str(s.get("path") or ""))
            ),
            None,
        )
        if not serie:
            out["why"] = f"Sonarr has no series with a file in {root}" if root else "Sonarr has no episode file to try"
            return out
        files = client.episode_files(target, serie["id"])
    except sonarr.SONARR_ERRORS as e:
        out["why"] = sonarr_failure(e)
        return out
    if not files:
        out["why"] = "Sonarr has no episode file to try"
        return out
    out["sonarr_path"] = str(files[0].get("path") or "")
    inst_kw = {"inst": inst} if inst is not None else {}
    found = sonarr_sync.library_file(out["sonarr_path"], (root, local), **inst_kw)
    out["local_path"], out["ok"] = str(found), found.is_file()
    if not out["ok"]:
        out["guess"] = library_guess(out["sonarr_path"])
    return out


async def library_test(request):
    q = request.query
    inst = sonarr_named(q.get("sonarr", ""))  # another Sonarr's roots and files
    inst_kw = {"inst": inst} if inst is not None else {}
    return web.json_response(
        await asyncio.to_thread(
            lambda: library_check(
                q.get("sonarr_root", "").strip()[:1024],
                q.get("local_root", "").strip()[:1024],
                **inst_kw,
            )
        )
    )


def files_now(finds: list[dict], *, inst: Mapping | None = None) -> dict[int, int | None]:
    """Each find's episode -> its file in Sonarr now. Sonarr refuses a whole ask with a 500 when one of its
    episodes is gone (a series deleted): asked again per series then, and a series it still refuses is left out once
    Sonarr no longer has it, else its finds kept as they are (a 500 of Sonarr's own)."""
    per = sonarr_sync.SONARR_IDS_PER_REQUEST
    client = sonarr_sync._sonarr_client()
    target = sonarr_sync.sonarr_target(inst)

    def ask(group: list[dict]) -> dict[int, int | None] | None:
        ids = [i["episodeId"] for i in group]
        try:
            return {
                e["id"]: e.get("episodeFileId")
                for k in range(0, len(ids), per)
                for e in client.episodes(target, episode_ids=ids[k : k + per])
            }
        except requests.HTTPError as e:
            if (
                getattr(e.response, "status_code", None) != 500
            ):  # refused whatever it is asked (its API key changed): not gone
                raise
            return None

    if (files := ask(finds)) is not None:
        return files
    files = {}
    # shortcut: one episode gone from a series Sonarr still has keeps all its finds listed, that one too, until the next check; ask per episode if that turns up
    for tvdb in dict.fromkeys(i["tvdbId"] for i in finds):
        group = [i for i in finds if i["tvdbId"] == tvdb]
        if (got := ask(group)) is None and client.series_lookup(target, tvdb_id=tvdb):
            got = {i["episodeId"]: i.get("episodeFileId") for i in group}
        files.update(got or {})
    return files


async def upgrades(request):
    """Activity, Upgrades: the last check's finds, and the check going on; another Sonarr's with ?sonarr=."""
    inst = sonarr_named(request.query.get("sonarr", ""))
    name = (inst or {}).get("name", "")
    # the check as it stands before its file is read: a check said over has written what it found (scan_upgrades_in)
    scan, errors = dict(upgrade_scan), upgrade_errors.get(name, 0)
    last = await asyncio.to_thread(read_json, upgrades_file(name), {})
    cards = await asyncio.to_thread(run_cards)
    # replaced since the check that found it (its own date when a service failed, else its series' on its own, else the
    # full check's): gone from the list; being replaced now: said so
    mine = [c for c in cards if c.get("instance", "") == name]  # that Sonarr's copies only
    alone = last.get("series_checked") or {}
    since = lambda i: i.get("checked") or alone.get(str(i["tvdbId"])) or last.get("checked") or ""
    ended = {
        (c.get("tvdbId"), c.get("sxxeyy")): c.get("ended") or ""
        for c in sorted(mine, key=lambda c: c.get("ended") or "")
        if c.get("outcome") == "downloaded"
    }  # each episode's last download
    busy = {(c.get("tvdbId"), c.get("sxxeyy")) for c in mine if c.get("outcome") == "running"}
    items = [
        {**i, "running": (i["tvdbId"], i["sxxeyy"]) in busy}
        for i in last.get("items") or []
        if ended.get((i["tvdbId"], i["sxxeyy"]), "") <= since(i)
    ]
    if any(i.get("decision") for i in items):
        config = read_config()
        if inst:
            config = sonarr_sync.instance_config(inst, config)
        items = [
            i
            for i in items
            if not i.get("decision")
            or i.get("profile_stamp") == profile_fingerprint(config["series"].get(i["tvdbId"], {}), config)
        ]
    tvdb = request.query.get("tvdb", "")
    if one := tvdb.isascii() and tvdb.isdigit():  # a series' Episodes: its finds only
        items = [i for i in items if i["tvdbId"] == int(tvdb)]
    if items:
        try:  # another file in Sonarr now (imported by itself, or none), or no episode (its series deleted): the find was for the one before
            inst_kw = {"inst": inst} if inst is not None else {}
            files = await asyncio.to_thread(lambda: files_now(items, **inst_kw))
            # a find made before the file id was kept: listed while its episode is
            items = [
                i
                for i in items
                if i["episodeId"] in files
                and (not i.get("episodeFileId") or files[i["episodeId"]] == i["episodeFileId"])
            ]
        except sonarr.SONARR_ERRORS:  # Sonarr not reached: the finds as they are, not no list
            pass
    if one:  # and whether the check covered it at all
        tvdb = int(tvdb)
        return web.json_response(
            {
                "items": items,
                "scanned": tvdb in (last.get("scanned") or []) or str(tvdb) in (last.get("series_checked") or {}),
            }
        )
    if upgrade_scan["running"]:  # and one started since is said, else the page would stop reading
        scan = dict(upgrade_scan)
    return web.json_response(
        {
            "scan": {
                **{k: v for k, v in scan.items() if k != "stop"},
                "stopping": scan["running"] and scan["stop"],
            },
            "checked": last.get("checked"),
            "items": items,
            "stopped": bool(last.get("stopped")),
            "errors": errors,
            "seriesChecked": last.get("series_checked") or {},
        }
    )


async def upgrades_action(request):
    """Start a check (in the background: it takes a pause per episode), or stop the one going on."""
    # the body first: no wait between the running test and its claim, else two checks sent together both run (#506)
    body = await json_object(request) if request.match_info["action"] == "check" and request.can_read_body else {}
    with upgrade_claim:  # no await in here: a second request would wait on the loop's own thread
        if request.match_info["action"] == "stop":
            upgrade_scan["stop"] = True
        elif upgrade_scan[
            "running"
        ]:  # by mj23au: said, not dropped without a word (a scheduled check may have started)
            raise web.HTTPConflict(
                text=f"A check of {upgrade_scan.get('sonarr') or 'Sonarr'} is running"
                f"{': ' + upgrade_scan['series'] if upgrade_scan.get('series') else ''}. Try again once it ends."
            )
        else:
            inst = sonarr_named(str(body.get("sonarr") or ""))  # the body is read: can_read_body is False by now (#565)
            listed = body.get("series") if isinstance(body.get("series"), list) else []
            only = {int(x) for x in listed if re.fullmatch(r"\d{1,9}", str(x))}  # "²" is a digit int() refuses
            if sonarr_sync.unset_ladder(inst):
                raise web.HTTPBadRequest(text=f"Choose a quality ladder for Sonarr {inst['name']} first")
            upgrade_scan["running"] = True  # at once: a second click before the thread starts is not a second check
            threading.Thread(
                target=scan_upgrades,
                args=((inst or {}).get("name", ""), only),
                daemon=True,
            ).start()
    return web.json_response({"running": upgrade_scan["running"]})


def download_answer_fits(hit: dict, added: str | None) -> bool:
    """A download's own answer (sonarr_sync.note_download_answer) is the file's when Sonarr added that file within two
    days after it: the one it brought, not an older file nor one from elsewhere much later (by mj23au)."""
    try:
        at, then = sonarr_sync.parse_time(added), datetime.fromisoformat(hit["checked"])
    except (TypeError, ValueError, KeyError):
        return False
    return then <= at <= then + timedelta(days=2)


def upgrade_check_due(now: datetime) -> list[tuple[str, set]]:
    """What the scheduled checks have to do now: each Sonarr whose last full check is upgrade_check_days old (or
    never was), and the series set up since that are waiting for theirs. [(Sonarr name, series or empty: all)]."""
    due = []
    every = float(sonarr_sync.SETTINGS.get("upgrade_check_days") or 0)
    for inst in [None, *sonarr_sync.SONARRS.values()]:
        if sonarr_sync.unset_ladder(inst):
            continue
        name = (inst or {}).get("name", "")
        last = full_check_date(read_json(upgrades_file(name), {}))
        if every and (not last or now - datetime.fromisoformat(last) >= timedelta(days=every)):
            due.append((name, set()))
        elif upgrade_pending:
            due.append((name, set(upgrade_pending)))
    return due


def run_scheduled_upgrades(now: datetime) -> None:
    pending, ok = set(upgrade_pending), True
    for name, only in upgrade_check_due(now):
        with upgrade_claim:
            if upgrade_scan["running"]:  # one clicked meanwhile: the rest next hour
                return
            upgrade_scan["running"] = True
        print(
            f"Upgrades: a scheduled check of {name or 'Sonarr'}"
            + (f", {len(only)} series just set up" if only else ""),
            flush=True,
        )
        ok = scan_upgrades(name, only or None) is not False and ok
        if upgrade_scan["stop"]:  # Stop clicked: no other Sonarr after it, the series set up still waiting
            return
    if ok:  # a full check covered them, or their own did; a failed one leaves them for the next hourly look
        upgrade_pending.difference_update(pending)


async def watch_upgrade_checks():
    """Every hour: the scheduled Upgrades check when it is due, and the series set up since (by mj23au)."""
    while True:
        await asyncio.sleep(300)  # not at start: Sonarr and the services settle first
        try:
            if await asyncio.to_thread(read_auth) and sonarr_sync.SONARR and not upgrade_scan["running"]:
                await _run_ui_sync(run_scheduled_upgrades, datetime.now(timezone.utc))
        except Exception as e:
            print(f"Scheduled upgrades check: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(3300)


async def missing(request):
    """Activity's catch-up: what missing_of_managed finds, aired within ?days= when given, in ?sonarr= when given."""
    days = request.query.get("days", "")
    if days and not (days.isascii() and days.isdigit()):
        raise web.HTTPBadRequest(text="days is a number of days")
    coord = _coordinator(request)
    inst = sonarr_named(request.query.get("sonarr", ""), coordinator=coord)
    try:
        days_arg = int(days) if days else None
        inst_kw = {"inst": inst} if inst is not None else {}
        with sonarr_sync.on_coordinator(coord):
            items = await asyncio.to_thread(lambda: missing_of_managed(days_arg, **inst_kw))
    except sonarr.SONARR_ERRORS as e:
        raise web.HTTPBadGateway(text=sonarr_failure(e, inst["name"] if inst else ""))
    return web.json_response({"items": items})


RUN_ID = re.compile(r"\d{8}-\d{6}-\d{6}-(?:\d+-S\d+E\d+|direct-[a-f0-9]{32})")
# What a diagnostic never shows: a URL's query (tokens, license contexts), long keys and hashes, e-mail addresses
# the query optional: each URL then matches once, where requiring it made every https:// of a long run of URLs
# without one scan to the run's end and fail
SECRET_LIKE = [
    (
        re.compile(r"(https?://[^\s\"'?]+)(\?[^\s\"']+)?"),
        lambda m: m[1] + ("?…" if m[2] else ""),
    ),
    (re.compile(r"[A-Za-z0-9_+/=-]{32,}"), "…"),
    # an address starts where a word does (each start inside a long token tried again was quadratic), and its
    # name takes token characters too, so a secret glued to it before the @ goes with it
    (re.compile(r"(?<![\w.+/=-])[\w.+/=-]+@[\w-]+\.[\w.]+"), "…@…"),
]


WORD_END = re.compile(r"\s|$")  # whitespace only: a password match may cross a quote, never whitespace, so none
# that starts in a hidden part ends past it


def mask_passwords(text: str) -> str:
    """Each address's password masked; one that took a ? or # took the start of a query
    (http://u:p@host?mail=a@b.com/x&token=…), so what is left of it can no longer be told from the query and goes too,
    up to the next space (addresses inside it with it). One pass: linear."""
    out, at = [], 0
    for m in CREDENTIALS.finditer(text):  # as no_credentials: through the last @ before a path
        if m.start() < at:
            continue  # inside a part already gone
        out.append(text[at : m.start()])
        if re.search(r"[?#]", m[0]):
            at = WORD_END.search(text, m.end()).start()
            out.append("//***@…")
        else:
            at = m.end()
            out.append("//***@")
    return "".join(out) + text[at:]


def scrubbed(text: str, hosts: set[str] = frozenset()) -> str:
    text = mask_credentials(
        mask_passwords(text)
    )  # mask_passwords first, while a password that took a ? or # can still be seen
    text = SECRET_LIKE[0][0].sub(
        SECRET_LIKE[0][1], text
    )  # URL queries first: an address in a URL's path takes its "//"
    text = strip_url_secrets(text, query_placeholder="?…")
    text = SECRET_LIKE[-1][0].sub(
        SECRET_LIKE[-1][1], text
    )  # then e-mail addresses: masking their domain would leave the name
    for host in sorted(hosts, key=len, reverse=True):  # before the token rule: a long host label would hide the rest
        name = re.escape(host)
        text = re.sub(
            rf"host=(['\"]){name}\1(?:, port=\d+)?", "host=…", text, flags=re.I
        )  # urllib3's HTTPConnectionPool(host='nas', port=8786)
        if ":" in host:  # IPv6, written in brackets
            name = rf"\[{name}\]"
        # a name alone ("nas", also a server's name) is masked only as an address: after // or @, with its port, or
        # quoted in an error ("Failed to resolve 'nas'")
        pattern = (
            rf"(?<![\w.-]){name}(?::\d+)?(?![\w-]|\.[\w-])"
            if "." in host or ":" in host
            else rf"(?:(?<=//)|(?<=@)){name}(?::\d+)?(?![\w.-])|(?<![\w.-]){name}:\d+|(?<='){name}(?=')"
        )
        text = re.sub(pattern, "…", text, flags=re.I)  # host names are case-insensitive
    for pattern, by in SECRET_LIKE:
        text = pattern.sub(by, text)
    return text


PROXY_OPTIONS = ("--proxy", "--proxy-download")


def host_of(address: str) -> str | None:
    try:
        return urlparse(address.strip("\"',")).hostname
    except ValueError:  # not an address after all: a passphrase may look like one (https://[x)
        return None


def hosts_in(value) -> set[str]:
    """The host of every address (http://user:pw@host:3128) in a value, at any depth."""
    if isinstance(value, str):
        return {h.lower() for v in value.split() if "://" in v and (h := host_of(v))}
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return set().union(*map(hosts_in, items))


def proxy_hosts(value) -> set[str]:
    """The hosts of the proxies given as addresses, at any depth (as no_proxy_host finds them)."""
    if isinstance(value, dict):
        return set().union(*[hosts_in(v) if k in PROXY_OPTIONS else proxy_hosts(v) for k, v in value.items()])
    return set()


def no_proxy_host(value):
    """A proxy given as an address (http://host:3128) shows as "…" at any depth (the series' options, per service,
    per Sonarr, its fallback); a provider and region (nordvpn:fr) stays: it names no machine of the user's."""
    if isinstance(value, dict):
        return {
            k: "…" if k in PROXY_OPTIONS and isinstance(v, str) and "://" in v else no_proxy_host(v)
            for k, v in value.items()
        }
    return value


def _scrub_value(value, hosts: set[str]):
    if isinstance(value, str):
        return scrubbed(value, hosts)
    if isinstance(value, list):
        return [_scrub_value(item, hosts) for item in value]
    if isinstance(value, dict):
        return {scrubbed(k, hosts) if isinstance(k, str) else k: _scrub_value(v, hosts) for k, v in value.items()}
    return value


def diagnostic(run_id: str) -> str:
    """One attempt, as an issue needs it: versions, the series' settings and the settings (secrets masked, as the
    page gets them), what was up, then the attempt's card and the end of its log, scrubbed of tokens and keys."""
    card = sonarr_sync.read_run_card(run_id)
    if card is None:
        raise FileNotFoundError(run_id)
    log = sonarr_sync.current_coordinator().runs_dir() / f"{run_id}.log"
    tail = log.read_text(encoding="utf8", errors="replace").splitlines()[-300:] if log.exists() else []
    config = public_config(read_config())
    show = config["series"].get(card.get("tvdbId")) or config["series"].get(str(card.get("tvdbId"))) or {}
    # pasted in a public issue: no address, folder, bucket or account of the user's, the other Sonarrs' and servers' names only
    private = re.compile(
        r".*_url$|.*downloads.*|backup_remote_.*|library_.*_root|proxy_auth_from|cookies_dir|cache_dir|downloader_config_dir"
    )
    settings = {k: v for k, v in config["settings"].items() if not private.fullmatch(k)}
    for key in ("sonarrs", "backends"):
        if isinstance(settings.get(key), list):
            settings[key] = [
                {
                    k: v
                    for k, v in i.items()
                    if k not in ("url", "public_url", "downloads", "api_key") and not private.fullmatch(k)
                }
                for i in settings[key]
                if isinstance(i, dict)
            ]
    show = no_proxy_host(show)
    # no host of the user's anywhere: the settings' addresses and the proxies the attempt went through
    setup = card.get("setup") or {}
    private_hosts = (
        hosts_in(sonarr_sync.load_settings(read_config()))
        | proxy_hosts(config)
        | hosts_in([card.get("proxy"), setup.get("proxy")])
        | hosts_in(
            re.findall(
                r"--proxy(?:-download)? (\S+)",
                f"{setup.get('command') or ''} {card.get('command') or ''}",
            )
        )
    )
    via = str((card.get("setup") or {}).get("via") or "")
    if via and via != "this computer" and not via.startswith("remote server"):  # another serve's host: its name only
        card = {
            **card,
            "setup": {
                **card["setup"],
                "via": via.split(" (")[0] if " (" in via else "another computer",
            },
        }
    scrubbed_show = _scrub_value(show, private_hosts)
    scrubbed_settings = _scrub_value(settings, private_hosts)
    scrubbed_card = _scrub_value({k: v for k, v in card.items() if k != "live"}, private_hosts)
    scrubbed_tail = scrubbed("\n".join(tail), private_hosts).split("\n") if tail else []
    parts = [
        scrubbed(
            f"# DownStream diagnostic: {card.get('series')} {card.get('sxxeyy')}",
            private_hosts,
        ),
        scrubbed(
            f"DownStream {__version__}{f' ({BUILD})' if BUILD else ''} · Downloader {health['downloader'].get('version') or '?'} · Python {sys.version.split()[0]}",
            private_hosts,
        ),
        f"Sonarr up: {health['sonarr'].get('ok')} · Downloader up: {health['downloader'].get('ok')}",
        "## The series' settings",
        "```json",
        json.dumps(scrubbed_show, indent=1, ensure_ascii=False),
        "```",
        "## Settings",
        "```json",
        json.dumps(scrubbed_settings, indent=1, ensure_ascii=False),
        "```",
        "## The attempt",
        "```json",
        json.dumps(scrubbed_card, indent=1, ensure_ascii=False),
        "```",
        f"## Its log (last {len(tail)} lines)",
        "```",
        *scrubbed_tail,
        "```",
    ]
    return "\n".join(parts) + "\n"


async def run_diagnostic(request):
    coord = _coordinator(request)
    run_id = request.match_info["run_id"]
    if not RUN_ID.fullmatch(run_id) or not await asyncio.to_thread(
        sonarr_sync.run_card_exists, run_id, coordinator=coord
    ):
        raise web.HTTPNotFound(text=UNKNOWN_DOWNLOAD)
    with sonarr_sync.on_coordinator(coord):
        text = await asyncio.to_thread(diagnostic, run_id)
    return web.Response(
        text=text,
        content_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="downstream-diagnostic-{run_id}.md"'},
    )


def cards_on_disk(*, coordinator: JobCoordinator | None = None) -> list[dict]:
    """Every card in the history, newest first, cached per coordinator by SQLite revision and row rev."""
    active = sonarr_sync.current_coordinator(coordinator)

    with active._cards_lock:
        db, runs_dir = sonarr_sync._runs_db(active)
        cached = active._cards_cache
        cached_dir = active._cards_dir
        entries = active._cards_entries
        if cached[0] == 0 or cached_dir != runs_dir:
            entries.clear()
            cached_token = None
        else:
            cached_token = cached[0] if isinstance(cached[0], state_db.CacheToken) else None
        token, cards, changed = db.read_runs_incremental(cached_token, entries, loads=json.loads)
        if not changed:
            return cached[1]
        if len(cards) == len(cached[1]) and all(new is old for new, old in zip(cards, cached[1])):
            cards = cached[1]
        active._cards_cache = (token, cards)
        active._cards_dir = runs_dir
        return cards


_CARDS_ON_DISK_IMPL = cards_on_disk


def still_on_serve(
    ids: list[int],
    instance: str = "",
    *,
    direct: jobs.NormalizedJobRequest | None = None,
    coordinator: JobCoordinator | None = None,
) -> str | None:
    """An unconfirmed cancellation can leave an earlier download running or completed in the same folder."""
    active = sonarr_sync.current_coordinator(coordinator)
    eng = active.engine
    latest: dict[int | str | None, dict] = {}
    targets = {i.selector for i in direct.items} if direct else set()
    title_prefix = direct.items[0].id.rsplit(":", 1)[0] + ":" if direct else ""
    if cards_on_disk is _CARDS_ON_DISK_IMPL:
        if not sonarr_sync.has_unconfirmed_runs(coordinator=active):
            return None
        if direct is None:
            latest = dict(sonarr_sync.latest_runs_for_episodes(ids, instance, coordinator=active))
        else:
            with sonarr_sync.on_coordinator(active):
                disk_cards = cards_on_disk()
            for c in disk_cards:  # newest first: keep the latest attempt per item
                if (c.get("childId") or "").startswith(f"{c.get('batch')}:{title_prefix}"):
                    selector = c.get("selector")
                    if selector is not None:
                        try:
                            selector = jobs.direct_selector(selector)
                        except (jobs.DirectRequestValidationError, TypeError):
                            continue
                    if selector in targets:
                        latest.setdefault(selector, c)
    else:
        with sonarr_sync.on_coordinator(active):
            disk_cards = cards_on_disk()
        for c in disk_cards:  # newest first: keep the latest attempt per item
            if direct and (c.get("childId") or "").startswith(f"{c.get('batch')}:{title_prefix}"):
                selector = c.get("selector")
                if selector is not None:
                    try:
                        selector = jobs.direct_selector(selector)
                    except (jobs.DirectRequestValidationError, TypeError):
                        continue
                if selector in targets:
                    latest.setdefault(selector, c)
            elif c.get("episodeId") in ids and c.get("instance", "") == instance:
                latest.setdefault(c["episodeId"], c)
    for c in latest.values():
        if not (u := c.get("unconfirmed_job")):
            continue
        label = c.get("sxxeyy") or c.get("series") or "title"
        try:
            record = eng.jobs.get(u["job_id"])
            status = "downloading" if sonarr_sync.stopping_worker(record) else record.get("status")
        except EngineError as e:
            if (
                e.http_status != 404
            ):  # unreachable, busy (429) or any other refusal says nothing of it, as in unconfirmed_still_on
                return f"Downloader doesn't answer yet: the last try of {label} may still be downloading there"
            continue  # serve answered 404 (no such job): nothing of it can still be running (by mj23au, #10)
        if status in ("queued", "downloading"):
            return f"{label} is still downloading from its last try"
        if status == "completed":
            if direct:
                return "The previous download completed. Check the output folder."
            return f"{label} finished after all: import it from Activity, Waiting in downloads"
    return None


def run_cards(*, coordinator: JobCoordinator | None = None) -> list[dict]:
    """Download attempts, newest first; one without an end that no run follows was cut off."""
    active = sonarr_sync.current_coordinator(coordinator)
    with sonarr_sync.on_coordinator(active):
        return _cards_with_queue(active, cards_on_disk(), frozenset(active.active_runs))


def _cards_with_queue(active: JobCoordinator, disk_cards: list[dict], active_runs: frozenset) -> list[dict]:
    return active.queued_cards() + _history_cards(disk_cards, active_runs)


def _history_cards(disk_cards: list[dict], active_runs: frozenset) -> list[dict]:
    return [
        card
        if card.get("ended")
        else {
            **card,
            "outcome": "running" if card["id"] in active_runs else "interrupted",
        }
        for card in disk_cards
    ]


_RUN_CARDS_IMPL = run_cards


def authentication_status(
    cards: list[dict], services: list[dict], main_services: list[dict] | None = None, *, evidence=None
) -> dict[str, dict]:
    """Read-only login evidence from service metadata, durable observations and local run cards."""
    service_methods = {
        (service["tag"], str(service.get("backend") or "")): service.get("auth_methods")
        for service in [*(main_services or []), *services]
    }
    observations, clears = evidence or _login_evidence()
    identities = {(service["tag"], str(service.get("backend") or "")) for service in services}
    successes_by_identity = collections.defaultdict(list)
    explicit_successes_by_identity = collections.defaultdict(list)
    failures_by_identity = collections.defaultdict(list)
    for card in cards:
        failures = sonarr_sync.authentication_failures(card)
        validations = sonarr_sync.authentication_validations(card, failures)
        card_identity = (card.get("service"), str(card.get("backend") or ""))
        if not validations and not failures and card_identity in service_methods:
            identities.add(card_identity)
        for tag, validation in validations.items():
            identity = (tag, validation["backend"])
            identities.add(identity)
            successes_by_identity[identity].append(validation["observed_at"])
            if isinstance(card.get("auth_validations"), dict) and tag in card["auth_validations"]:
                explicit_successes_by_identity[identity].append(validation["observed_at"])
        failure_backends = sonarr_sync.authentication_failure_backends(card, failures)
        for tag, observed_at in failures.items():
            identity = (tag, failure_backends.get(tag, ""))
            identities.add(identity)
            failures_by_identity[identity].append(observed_at)
    identities.update(
        (tag, str(backend))
        for backend, backend_observations in observations.items()
        if isinstance(backend_observations, dict)
        for tag in backend_observations
    )
    result = {}
    for tag, backend in sorted(identities):
        methods = service_methods.get((tag, backend))
        stored = (observations.get(backend) or {}).get(tag) or {}
        cleared = max(
            (clears.get(backend) or {}).get(tag, ""),
            (clears.get(backend) or {}).get(sonarr_sync.ALL_SERVICES, ""),
        )
        if stored.get("observed_at", "") <= cleared:
            stored = {}
        elif (stored.get("validated_at") or "") <= cleared:
            stored = {**stored, "validated_at": None}
        status = {
            "state": "unknown",
            "validated_at": None,
            "observed_at": None,
            "needs_user_action": None,
        }
        successes = [at for at in successes_by_identity[tag, backend] if at > cleared]
        failures = [at for at in failures_by_identity[tag, backend] if at > cleared]
        if methods is None and not stored and not failures:
            successes = [at for at in explicit_successes_by_identity[tag, backend] if at > cleared]
        if methods == []:
            status.update(state="anonymous", needs_user_action=False)
        elif methods is not None or stored or successes or failures:
            status["validated_at"] = max(
                successes + ([stored["validated_at"]] if stored.get("validated_at") else []),
                default=None,
            )
            observed = [(failure, True) for failure in failures]
            observed.extend((success, False) for success in successes)
            if stored.get("observed_at"):
                observed.append((stored["observed_at"], stored.get("state") == "needs_user_action"))
            if observed:
                observed_at, needs_user_action = max(observed, key=lambda entry: entry[0])
                status.update(
                    state="needs_user_action" if needs_user_action else "validated",
                    observed_at=observed_at,
                    needs_user_action=needs_user_action,
                )
        key = tag if not backend else f"{tag}@{backend}"
        if backend:
            status.update(service=tag, backend=backend)
        stored_is_current = stored.get("observed_at") == status["observed_at"] and (
            (stored.get("state") == "needs_user_action") == status["needs_user_action"]
        )
        if stored_is_current and stored.get("authentication"):
            status["authentication"] = stored["authentication"]
        if stored_is_current and stored.get("fallback"):
            status["fallback"] = stored["fallback"]
        result[key] = status
    return result


_AUTHENTICATION_STATUS_IMPL = authentication_status


def _login_evidence() -> tuple[dict, dict]:
    return sonarr_sync.read_authentication_observations(), sonarr_sync.read_authentication_clears()


def _service_key(services: list[dict]) -> tuple:
    return tuple(
        (s["tag"], s.get("backend"), tuple(s["auth_methods"]) if s.get("auth_methods") is not None else None)
        for s in services
    )


def _run_summary(
    coord: JobCoordinator, services: list[dict] | None = None, main_services: list[dict] | None = None
) -> RunSummary:
    """Reuse history-derived responses until the disk cards, live runs or login evidence change."""
    with sonarr_sync.on_coordinator(coord):
        cacheable = (
            run_cards is _RUN_CARDS_IMPL and authentication_status is _AUTHENTICATION_STATUS_IMPL and not coord.waiting
        )
        disk = cards_on_disk() if cacheable else []
        active = frozenset(coord.active_runs)
        cached = coord._run_summary_cache if cacheable else None
        if cached is not None and (cached.disk is not disk or cached.active != active):
            cached = None
        if cached is not None and services is None:
            return cached

        auth_key = None
        if services is not None:
            try:
                auth_key = (
                    _optional_stamp(coord.data_path("authentication.json")),
                    _optional_stamp(coord.data_path(sonarr_sync.AUTHENTICATION_CLEARS_FILE.name)),
                    _service_key(services),
                    _service_key(main_services or []),
                )
            except OSError:
                cacheable = False
            if cached is not None and auth_key is not None and cached.auth_key == auth_key:
                return cached

        if cacheable:
            cards = _cards_with_queue(coord, disk, active)
        else:
            cards = run_cards()
        health = cached.health if cached is not None else series_health(cards)
        auth, validated = {}, set()
        if services is not None:
            evidence = _login_evidence()
            validated = eligibility.validated_observed_services(*evidence, all_services_key=sonarr_sync.ALL_SERVICES)
            if authentication_status is _AUTHENTICATION_STATUS_IMPL:
                auth = authentication_status(cards, services, main_services, evidence=evidence)
            else:
                auth = authentication_status(cards, services, main_services)
        summary = RunSummary(disk, active, health, auth_key, auth, validated)
        if cacheable and not coord.waiting:
            coord._run_summary_cache = summary
        return summary


def authentication_services(services: list[dict]) -> list[dict]:
    """Return the active Engine's service contracts."""
    return list(services)


def authentication_methods(services: list[dict]) -> dict[str, list[str]]:
    """The fixed authentication methods each live service declares, by backend identity."""
    return {
        service["tag"] if not service.get("backend") else f"{service['tag']}@{service['backend']}": [
            method for method in service.get("auth_methods") or [] if method in ("pairing", "cookies", "credentials")
        ]
        for service in services
        if isinstance(service, dict) and isinstance(service.get("tag"), str)
    }


def stats_of(cards: list[dict], now: datetime) -> dict:
    """What the history adds up to: the last 30 days, 8 weeks of downloads, and each service."""

    def when(c):
        return datetime.fromisoformat(c["started"])

    ended = [c for c in cards if c.get("ended") and c.get("outcome") in ("downloaded", "failed", "kept", "import")]
    recent = [c for c in ended if now - when(c) <= timedelta(days=30)]
    took = lambda c: (datetime.fromisoformat(c["ended"]) - when(c)).total_seconds()
    local = now.astimezone(sonarr_sync.LOCAL)  # weeks start on Monday where the user is, not in UTC
    week0 = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    weeks = []
    for i in range(7, -1, -1):
        start = week0 - timedelta(weeks=i)
        these = [c for c in ended if start <= when(c) < start + timedelta(weeks=1)]
        weeks.append(
            {
                "start": start.date().isoformat(),
                **{
                    o: sum(c["outcome"] == o or (o == "kept" and c["outcome"] == "import") for c in these)
                    for o in ("downloaded", "failed", "kept")
                },
            }
        )
    services = {}
    for c in ended:
        sv = services.setdefault(
            c["service"],
            {
                "service": c["service"],
                "downloaded": 0,
                "failed": 0,
                "kept": 0,
                "last_success": None,
                "took": [],
            },
        )
        sv["kept" if c["outcome"] == "import" else c["outcome"]] += 1  # downloaded, not imported: with kept
        if c["outcome"] == "downloaded":
            sv["took"].append(took(c))
            sv["last_success"] = max(sv["last_success"] or "", c["ended"])
    for sv in services.values():
        tries = sv["downloaded"] + sv["failed"]
        sv["success"] = round(100 * sv["downloaded"] / tries) if tries else None
        sv["average"] = round(sum(sv["took"]) / len(sv["took"])) if sv["took"] else None
        del sv["took"]
    done = [c for c in recent if c["outcome"] == "downloaded"]
    tries = sum(c["outcome"] in ("downloaded", "failed") for c in recent)
    return {
        "month": {
            "downloaded": len(done),
            "failed": sum(c["outcome"] == "failed" for c in recent),
            "kept": sum(c["outcome"] in ("kept", "import") for c in recent),
            "success": round(100 * len(done) / tries) if tries else None,
            "average": round(sum(map(took, done)) / len(done)) if done else None,
        },
        "weeks": weeks,
        "services": sorted(
            services.values(),
            key=lambda v: -(v["downloaded"] + v["failed"] + v["kept"]),
        ),
        "since": min((c["started"] for c in ended), default=None),
    }


async def stats(_):
    cards = await asyncio.to_thread(run_cards)
    return web.json_response(stats_of(cards, datetime.now(timezone.utc)))


def audio_questions(coordinator: JobCoordinator | None = None) -> int:
    """The audio questions (sync.py ask_audio) not answered yet: the page's Downloads badge counts them."""
    with sonarr_sync.on_coordinator(coordinator):
        if sonarr_sync.read_inbox is sonarr_sync._READ_INBOX_IMPL:
            return sonarr_sync.inbox_audio_question_count()
        items = sonarr_sync.read_inbox()["items"]
    return _audio_question_count(items)


_AUDIO_QUESTIONS_IMPL = audio_questions


def _audio_question_count(items: list) -> int:
    return sum(
        1 for i in items if (i.get("action") or {}).get("kind") == "confirm-audio" and not i["action"].get("done")
    )


def _coordinator_running_count(coord: JobCoordinator) -> int:
    return len(coord.active_runs) if coord.active_runs else coord.running_download_count()


async def counts(request):
    """What the page's navigation counts, asked on every view and as downloads go on. Unlike /api/busy it asks Downloader
    nothing and reads no sign-in's result: that is given once, to the screen that follows the sign-in."""
    coord = _coordinator(request)
    waiting_map = coord.waiting
    running_count = _coordinator_running_count(coord)

    def inbox_counts():
        if sonarr_sync.read_inbox is sonarr_sync._READ_INBOX_IMPL:
            if audio_questions is _AUDIO_QUESTIONS_IMPL:
                return sonarr_sync.inbox_counts()
            return audio_questions(), sonarr_sync.inbox_unread_count()
        box = sonarr_sync.read_inbox()
        items = box["items"]
        questions = _audio_question_count(items) if audio_questions is _AUDIO_QUESTIONS_IMPL else audio_questions()
        return questions, sum(1 for i in items if i["at"] > (box.get("read_at") or ""))

    with sonarr_sync.on_coordinator(coord):
        questions, unread = await asyncio.to_thread(inbox_counts)
        approvals = sonarr_sync.EpisodeRun.approvals()
    return web.json_response(
        {
            "running": running_count,
            "queued": len(waiting_map),
            "approvals": approvals,
            "audio_questions": questions,
            "unread": unread,
        }
    )


async def busy(request):
    """How many downloads run and wait now: the menu's Activity says so, whatever page is open."""
    coord = _coordinator(request)
    waiting_map = coord.waiting
    running_count = _coordinator_running_count(coord)

    async def _relay_logins():
        try:
            return await _engine(request).auth.list_relay_logins()
        except EngineError:
            return []

    with sonarr_sync.on_coordinator(coord):
        remote_logins, setups, questions = await asyncio.gather(
            _relay_logins(),
            _authentication_setups_async(coord),
            asyncio.to_thread(audio_questions),
        )
        run_approvals = sonarr_sync.EpisodeRun.approvals()
        run_authentications = sonarr_sync.EpisodeRun.authentications()
    remote_approvals = [
        {"service": login.service[:64], "message": login.approval_message[:2000]}
        for login in remote_logins
        if login.service and login.approval_message
    ]
    setup_approvals = [
        {"service": setup["service"], "message": setup["approval"]["message"]}
        for setup in setups
        if setup.get("approval")
    ]
    approvals = run_approvals + remote_approvals + setup_approvals
    authentication = run_authentications + [
        {"service": login.service[:64], "observation": login.authentication.to_dict()}
        for login in remote_logins
        if login.service and login.authentication is not None
    ]
    return web.json_response(
        {
            "running": running_count,
            "queued": len(waiting_map),
            "approvals": approvals,
            "authentication": authentication,
            "authentication_setups": setups,
            "audio_questions": questions,
        }
    )


async def health_of_series(request):
    """The failing series alone, as /api/state has them: a series' page asks again once one of its downloads ends."""
    summary = await asyncio.to_thread(_run_summary, _coordinator(request))
    return web.json_response({str(k): v for k, v in summary.health.items()})


def _active_cards(coord: JobCoordinator):
    for run_id in sorted(coord.active_runs, reverse=True):
        card = coord.active_run_cards.get(run_id)
        if card is None:
            card = sonarr_sync.read_run_card(run_id, coordinator=coord)
        if isinstance(card, dict):
            yield card


def live_run_cards(*, coordinator: JobCoordinator | None = None) -> list[dict]:
    """Queued and active running cards only, without reading completed history files."""
    coord = sonarr_sync.current_coordinator(coordinator)
    queued = [c for c in list(coord.waiting.values()) if c.get("outcome") == "running"]
    return queued + [
        {**card, "outcome": "running"}
        for card in _active_cards(coord)
        if not card.get("ended") or card.get("outcome") == "running"
    ]


def _with_retries(cards: list[dict], at: dict) -> list[dict]:
    if not at:
        return cards
    return [{**c, "retry_at": t} if (t := at.get((c.get("instance") or "", c.get("episodeId")))) else c for c in cards]


def _history_json(coord: JobCoordinator) -> bytes:
    later = deferred_retries(coord)
    at = {(e.get("sonarr") or "", e.get("episode")): e.get("at") for e in later}
    if run_cards is not _RUN_CARDS_IMPL:
        return json.dumps(_with_retries(run_cards(), at)).encode()

    disk = cards_on_disk()
    active = frozenset(coord.active_runs)
    queued = copy.deepcopy(coord.queued_cards())
    cached = coord._runs_response
    if cached is not None and cached[0] is disk and cached[1:4] == (active, queued, at):
        return cached[4]
    cards = queued + _history_cards(disk, active)
    body = json.dumps(_with_retries(cards, at)).encode()
    coord._runs_response = (disk, active, queued, at, body)
    return body


def _runs_by_batches(coord: JobCoordinator, batches: list[str]) -> list[dict]:
    later = deferred_retries(coord)
    at = {(e.get("sonarr") or "", e.get("episode")): e.get("at") for e in later}
    batch_set = set(batches)
    if run_cards is not _RUN_CARDS_IMPL:
        return _with_retries([c for c in run_cards() if c.get("batch") in batch_set], at)
    active = frozenset(coord.active_runs)
    queued = [c for c in coord.queued_cards() if c.get("batch") in batch_set]
    db, runs_dir = coord.runs_state_db()
    db.ensure_store_migrated(state_db.RUNS_STORE, lambda target: target.migrate_runs_dir(runs_dir))
    disk = db.list_runs_by_batches(batches)
    return _with_retries(queued + _history_cards(disk, active), at)


def _paginated_runs_from_cards(
    all_cards: list[dict],
    *,
    limit: int,
    offset: int,
    outcome: str,
    run_id: str | None,
    at: dict,
) -> dict:
    cards = _with_retries(all_cards, at)
    queued = [c for c in cards if c.get("waiting")]
    history = [c for c in cards if not c.get("waiting") and c.get("outcome") != "running"]
    predicates = {
        "all": lambda c: True,
        "downloaded": lambda c: c.get("outcome") == "downloaded",
        "failed": lambda c: c.get("outcome") == "failed",
        "stopped": lambda c: c.get("outcome") in ("stopped", "cancelled", "interrupted"),
        "kept": lambda c: c.get("outcome") in ("kept", "import"),
        "unavailable": lambda c: c.get("outcome") == "unavailable",
    }
    counts = {k: sum(1 for c in history if fn(c)) for k, fn in predicates.items()}
    filtered = [c for c in history if predicates[outcome](c)]
    items = filtered[offset : offset + limit]
    selected = None
    if run_id and not any(c.get("id") == run_id for c in items) and not any(c.get("id") == run_id for c in queued):
        selected = next((c for c in cards if c.get("id") == run_id), None)

    paused_batches = list(dict.fromkeys(str(c["batch"]) for c in queued if c.get("paused") and c.get("batch")))
    batch_progress = {
        b: {
            "done": sum(1 for c in cards if c.get("batch") == b and c.get("outcome") == "downloaded"),
            "total": sum(1 for c in cards if c.get("batch") == b),
        }
        for b in paused_batches
    }

    page_batches = {str(c["batch"]) for c in (*items, *([selected] if selected is not None else [])) if c.get("batch")}
    active_ep_keys = {
        (str(c.get("instance") or ""), c.get("tvdbId"), str(c.get("sxxeyy") or ""))
        for c in cards
        if c.get("waiting") or c.get("outcome") == "running"
    }
    batch_failures: dict[str, list[int]] = {}
    if page_batches:
        seen_ep: set[tuple[str, int]] = set()
        for c in cards:
            b_val = c.get("batch")
            ep_id = c.get("episodeId")
            if not b_val or str(b_val) not in page_batches or type(ep_id) is not int:
                continue
            pair = (str(b_val), ep_id)
            if pair in seen_ep:
                continue
            seen_ep.add(pair)
            ep_key = (str(c.get("instance") or ""), c.get("tvdbId"), str(c.get("sxxeyy") or ""))
            if c.get("outcome") == "failed" and ep_key not in active_ep_keys:
                batch_failures.setdefault(str(b_val), []).append(ep_id)

    total = counts[outcome]
    return {
        "items": items,
        "selected": selected,
        "queued": queued,
        "counts": counts,
        "batch_progress": batch_progress,
        "batch_failures": batch_failures,
        "total": total,
        "has_more": (offset + len(items)) < total,
    }


def _paginated_runs(
    coord: JobCoordinator,
    *,
    limit: int,
    offset: int,
    outcome: str,
    run_id: str | None,
) -> dict:
    later = deferred_retries(coord)
    at = {(e.get("sonarr") or "", e.get("episode")): e.get("at") for e in later}
    if run_cards is not _RUN_CARDS_IMPL:
        return _paginated_runs_from_cards(
            run_cards(), limit=limit, offset=offset, outcome=outcome, run_id=run_id, at=at
        )
    active = frozenset(coord.active_runs)
    queued = _with_retries(copy.deepcopy(coord.queued_cards()), at)
    db, runs_dir = coord.runs_state_db()
    db.ensure_store_migrated(state_db.RUNS_STORE, lambda target: target.migrate_runs_dir(runs_dir))
    page = db.query_runs_paginated(
        limit=limit,
        offset=offset,
        outcome=outcome,
        run_id=run_id,
        active_runs=active,
        queued_cards=queued,
    )
    items = _with_retries(page["items"], at)
    selected = _with_retries([page["selected"]], at)[0] if page["selected"] is not None else None
    return {
        "items": items,
        "selected": selected,
        "queued": queued,
        "counts": page["counts"],
        "batch_progress": page["batch_progress"],
        "batch_failures": page["batch_failures"],
        "total": page["total"],
        "has_more": page["has_more"],
    }


def _parse_int_query(request, name: str, default: int, *, minimum: int, maximum: int | None = None) -> int:
    raw = request.query.get(name)
    if raw in (None, ""):
        return default
    if not (raw.isascii() and raw.isdigit()):
        raise web.HTTPBadRequest(text=f"Invalid {name}")
    value = int(raw)
    if value < minimum or (maximum is not None and value > maximum):
        raise web.HTTPBadRequest(text=f"Invalid {name}")
    return value


async def runs(request):
    """The history's cards; ?live=1: live only; ?paginated=1: SQL paginated slice; ?batch=a,b: matching batches."""
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        if request.query.get("live"):
            if run_cards is _RUN_CARDS_IMPL:
                if not coord.active_runs and not coord.waiting:
                    return web.json_response([])
                return web.json_response(await asyncio.to_thread(live_run_cards))
            cards = await asyncio.to_thread(run_cards)
            return web.json_response([c for c in cards if c.get("outcome") == "running"])
        if request.query.get("paginated") in ("1", "true"):
            limit = _parse_int_query(request, "limit", 20, minimum=1, maximum=200)
            offset = _parse_int_query(request, "offset", 0, minimum=0)
            outcome = (request.query.get("outcome") or "all").strip().lower()
            if outcome not in state_db.RUN_OUTCOME_FILTERS:
                raise web.HTTPBadRequest(text="Invalid outcome filter")
            run_id = (request.query.get("run_id") or "").strip() or None
            return web.json_response(
                await asyncio.to_thread(
                    _paginated_runs,
                    coord,
                    limit=limit,
                    offset=offset,
                    outcome=outcome,
                    run_id=run_id,
                )
            )
        if (raw_batch := request.query.get("batch")) is not None:
            batches = list(dict.fromkeys(b.strip() for b in raw_batch.split(",") if b.strip()))
            if not batches:
                return web.json_response([])
            if len(batches) > 200:
                raise web.HTTPBadRequest(text="Too many batches")
            return web.json_response(await asyncio.to_thread(_runs_by_batches, coord, batches))
        return web.Response(body=await asyncio.to_thread(_history_json, coord), content_type="application/json")


async def _stream_signed_in(request, coord: JobCoordinator | None, by_proxy: str) -> bool:
    """Re-check a streaming request's auth off the event loop."""
    active = sonarr_sync.current_coordinator(coord)

    def _check() -> bool:
        with sonarr_sync.on_coordinator(active):
            return signed_in(request, read_auth(), by_proxy)

    return await asyncio.to_thread(_check)


async def runs_live(request):
    """The downloads going on now, pushed as they change (server-sent events): Activity's bars move in real time."""
    coord = _coordinator(request)
    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
    )  # a reverse proxy must not hold it back
    await response.prepare(request)
    last, quiet, unchecked = None, 0.0, 0.0
    idle_key = None
    queue = request.headers.get(
        "Last-Event-ID", ""
    )  # the queue's mark the browser has, which it sends back on reconnecting
    by_proxy = proxy_user(request)  # whom the proxy vouched for as it let the stream in: "" for none
    try:
        with sonarr_sync.on_coordinator(coord):
            while True:
                if (
                    unchecked >= 5
                ):  # signed out, expired or a new password since it opened: the stream ends with the sign-in
                    if not await _stream_signed_in(request, coord, by_proxy):
                        break
                    unchecked = 0.0
                running = bool(coord.active_runs)
                live = await asyncio.to_thread(live_cards) if running else []
                waiting_ids = frozenset(coord.waiting)
                shelves = getattr(request, "app", {}).get(catalogue.SHELVES)
                ended = shelves["movies"].import_marker() if shelves else movies.imports_ended
                if not running and idle_key == (waiting_ids, ended):
                    data, mark = last, queue
                else:
                    idle_key = None if running else (waiting_ids, ended)
                    data = json.dumps(live)
                    # The browser reconnects with this id and refreshes the queue and movie imports when it changes.
                    ids = ",".join(sorted(waiting_ids))
                    mark = hashlib.sha256(ids.encode()).hexdigest()[:16] if ids else ""
                    mark += f"~{ended}" if ended else ""
                if data != last or mark != queue:
                    head = f"id: {mark}\n" if mark != queue else ""
                    await response.write(f"{head}data: {data}\n\n".encode())
                    last, queue, quiet = data, mark, 0.0
                elif quiet >= 15:
                    await response.write(b": still here\n\n")  # keeps proxies from closing an idle stream
                    quiet = 0.0
                await asyncio.sleep(0.5)
                quiet += 0.5
                unchecked += 0.5
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return response


def live_cards(*, coordinator: JobCoordinator | None = None) -> list[dict]:
    coord = sonarr_sync.current_coordinator(coordinator)
    return [{**card, "outcome": "running"} for card in _active_cards(coord)]


class _LogStep(NamedTuple):
    data: bytes
    exists: bool
    ended: bool


def _log_start_pos(log: Path) -> int:
    try:
        return max(0, log.stat().st_size - 3_000_000)
    except FileNotFoundError:
        return 0


def _read_log_step(log: Path, card: Path, pos: int) -> _LogStep:
    # Read the completion state before statting the log: a writer flushes final bytes before marking ended,
    # so seeing ended=True guarantees any final bytes are already visible in the stat/read below.
    ended = sonarr_sync.run_card_ended(card.stem, runs_dir=card.parent)
    try:
        size = log.stat().st_size
    except FileNotFoundError:
        return _LogStep(b"", False, ended)
    if size > pos:
        try:
            with log.open("rb") as f:
                f.seek(pos)
                data = f.read(min(size - pos, 1_000_000))
        except FileNotFoundError:
            return _LogStep(b"", False, ended)
        if data:
            return _LogStep(data, True, False)
    return _LogStep(b"", True, ended)


async def send_log(
    ws,
    run_id: str,
    *,
    coordinator: JobCoordinator | None = None,
    session_ok: Callable[[float], Awaitable[bool]] | None = None,
) -> bool:
    """One attempt's log down the socket, raw ANSI and all: live while it runs, whole once done.
    Returns False when session_ok reports the session was revoked, True otherwise."""
    active = sonarr_sync.current_coordinator(coordinator)
    runs_dir = active.runs_dir()
    active_runs = active.active_runs
    log, card = (
        runs_dir / f"{run_id}.log",
        runs_dir / f"{run_id}.json",
    )
    pos = await asyncio.to_thread(_log_start_pos, log)  # a long progress log: its end
    slept = 0.0
    while not ws.closed:
        if session_ok is not None and not await session_ok(slept):
            return False
        slept = 0.0
        running = run_id in active_runs
        step = await asyncio.to_thread(_read_log_step, log, card, pos)
        if step.data:
            if session_ok is not None and not await session_ok(0.0):
                return False
            pos += len(step.data)
            await ws.send_bytes(step.data)
            continue
        if step.ended or not step.exists or not running:
            return True  # all of it sent (an attempt cut off by a restart never ends: its log is all there is)
        await asyncio.sleep(0.25)
        slept = 0.25
    return True


BATCH_ID = jobs.BATCH_ID_PATTERN


def _terminal_query_param(query, name: str, pattern: re.Pattern[str]) -> str:
    if name not in query:
        return ""
    values = query.getall(name) if hasattr(query, "getall") else [query[name]]
    if len(values) != 1 or not pattern.fullmatch(values[0]):
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    return values[0]


async def terminal(request):
    """Stream an attempt's log (?run=), or a job's: the logs of the episodes picked together (?batch=),
    one after the other as they come, until the last is done."""
    coord = _coordinator(request)
    origin = urlparse(request.headers.get("Origin", "")).netloc
    if origin != request.host:  # other sites open in the browser must not read it
        raise web.HTTPForbidden(
            text="Terminal connection refused because the request came from another site. Open DownStream directly and try again."
        )
    run_id = _terminal_query_param(request.query, "run", RUN_ID)
    batch = _terminal_query_param(request.query, "batch", BATCH_ID)
    if not run_id and not batch:
        raise web.HTTPBadRequest(text=UNKNOWN_DOWNLOAD)
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    running_jobs = coord.running_jobs
    waiting_map = coord.waiting
    by_proxy = proxy_user(request)  # whom the proxy vouched for as it let the stream in: "" for none
    unchecked = 0.0
    last_checked = time.monotonic()

    async def session_ok(elapsed: float = 0.0) -> bool:
        nonlocal unchecked, last_checked
        unchecked += elapsed
        now = time.monotonic()
        # Check every 5 s by both sleep ticks (idle loops) and wall clock (continuous un-slept streaming).
        if unchecked < 5.0 and now - last_checked < 5.0:
            return True
        unchecked = 0.0
        last_checked = now
        return await _stream_signed_in(request, coord, by_proxy)

    try:
        with sonarr_sync.on_coordinator(coord):
            authorized = True
            if run_id:
                authorized = await send_log(ws, run_id, coordinator=coord, session_ok=session_ok)
            sent: set[str] = set()
            over = False  # the job seen ended: one more read, its last card may have come since the one before
            slept = 0.0
            while authorized and batch and not ws.closed:
                if not await session_ok(slept):
                    break
                slept = 0.0
                disk_cards = await asyncio.to_thread(run_cards)
                cards = sorted(
                    (
                        c
                        for c in disk_cards
                        if c.get("batch") == batch and not c.get("waiting") and c["outcome"] != "cancelled"
                    ),
                    key=lambda c: c["id"],
                )
                todo = [c for c in cards if c["id"] not in sent]
                if todo:
                    if not await session_ok():
                        break
                    c = todo[0]
                    await ws.send_bytes(f"\r\n\x1b[1;36m━━━ {c['series']} {c['sxxeyy']} ━━━\x1b[0m\r\n".encode())
                    authorized = await send_log(ws, c["id"], coordinator=coord, session_ok=session_ok)
                    sent.add(c["id"])
                elif batch in running_jobs or any(w.get("batch") == batch for w in list(waiting_map.values())):
                    await asyncio.sleep(
                        0.5
                    )  # the next one has not started yet (out of the queue, its log not yet made)
                    slept = 0.5
                elif not over:
                    over = True
                else:
                    break
        await ws.close()
    except ConnectionResetError:
        # A viewer can disconnect after ws.closed was checked; its job still runs.
        pass
    return ws


async def sync_log(request):
    coord = _coordinator(request)
    updated = coord.last_sync
    return web.json_response(
        {
            "running": running(coord),
            "updated": updated.isoformat() if updated else None,
        }
    )


# ---- Password, session and first-run setup ----

SESSION_COOKIE = "downloader_session"
SESSION_DAYS = 30
STATIC = {
    **{f"/services/{f.name}": "image/png" for f in (HERE / "static" / "services").glob("*.png")},
    "/apple-touch-icon.png": "image/png",
    "/wordmark.svg": "image/svg+xml",  # the logo, drawn on the sign-in screen
    "/icon-32.png": "image/png",
    "/icon-16.png": "image/png",  # the browser tab's favicon, pixel-fitted cuts
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",  # the installed app's icons, named in the manifest
    "/manifest.webmanifest": "application/manifest+json",
    "/sw.js": "text/javascript",  # shows Web Push notifications; caches nothing
}
OPEN_PATHS = {
    "/",
    "/health",
    "/api/session",
    "/api/login",
    "/api/logout",
    *STATIC,
}


def _is_open_path(path: str) -> bool:
    return path in OPEN_PATHS or path.startswith("/assets/")


SETUP_PATHS = {
    "/api/setup",
    "/api/setup/found",
    "/api/setup/backups",
    "/api/setup/restore",
    "/api/sonarr/test",
    "/api/downloader/test",
}  # open only until a password exists
failed_logins: dict[str, list[float]] = COORDINATOR.failed_logins


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32).hex()
    return f"scrypt${salt}${digest}"


def password_ok(password: str, stored: str) -> bool:
    try:
        salt = stored.split("$")[1]
    except IndexError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def session_value(auth: dict) -> str:
    secret = auth.get("secret")
    if not isinstance(secret, str) or not secret:
        raise ValueError("Invalid session secret in auth config")
    signed = f"{int(time.time()) + SESSION_DAYS * 86400}.{secrets.token_hex(8)}"  # the nonce: two sessions never share a signature
    return f"{signed}.{hmac.new(secret.encode(), signed.encode(), 'sha256').hexdigest()}"


def read_session(value: str) -> tuple[int, str, str] | None:
    """(expires, what was signed, signature) of "expires.nonce.signature", or of the older "expires.signature"."""
    signed, _, signature = value.rpartition(".")
    expires = signed.partition(".")[0]
    if not (expires.isascii() and expires.isdigit() and signature):
        return None
    return int(expires), signed, signature


def from_proxy(request) -> bool:
    """Whether the connection comes from one of the reverse proxy's addresses: the peer itself, never X-Real-IP or
    X-Forwarded-For, which anyone writes."""
    try:
        peer = ipaddress.ip_address(getattr(request, "remote", None) or "")
    except ValueError:
        return False
    settings = _coordinator(request).settings()
    return any(peer in n for n in proxy_networks(settings.get("proxy_auth_from")) if n.version == peer.version)


def proxy_networks(sources) -> list:
    """The proxy's addresses as saved, comma-separated; none when one of them can't be read."""
    try:
        return [ipaddress.ip_network(s.strip(), strict=False) for s in str(sources or "").split(",") if s.strip()]
    except ValueError:
        return []


def proxy_user(request) -> str:
    """The user a reverse proxy vouches for: its header, only on a connection from the proxy. Empty otherwise."""
    header = _coordinator(request).settings().get("proxy_auth_header")
    return (
        request.headers.get(header, "").strip()[:200]
        if isinstance(header, str) and header and from_proxy(request)
        else ""
    )


def logged_in(request, auth: dict) -> bool:
    session = read_session(request.cookies.get(SESSION_COOKIE, ""))
    secret = auth.get("secret")
    if not session or session[0] < time.time() or not isinstance(secret, str) or not secret:
        return False
    _, signed, signature = session
    expected = hmac.new(secret.encode(), signed.encode(), "sha256").hexdigest()
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        return False
    revoked = revoked_sessions(_coordinator(request))
    return revoked is not None and signature not in revoked  # a list it can't read: no session is trusted


def revoked_sessions(coord: JobCoordinator | None = None) -> dict | None:
    """The sessions closed before their end, or None when the list can't be read or makes no sense: then none is
    trusted (logged_in), and the next login with the password starts afresh (login)."""
    active = sonarr_sync.current_coordinator(coord)
    try:
        return read_json_cached(active.logged_out_file(), {}, strict=True, invalid_raises=True)
    except OSError:
        return None


def setup_code_ok(body: dict) -> bool:
    """Bytes compared: compare_digest raises on non-ASCII text, which would be a 500 instead of a wrong code."""
    return hmac.compare_digest(str(body.get("setup_code") or "").strip().encode(), SETUP_CODE.encode())


def setup_code_try(request, body: dict) -> bool:
    """Check the setup code under login's per-IP failure limit so setup endpoints cannot be brute-forced."""
    ip, now = client_ip(request), time.time()
    coord = _coordinator(request)
    failed = coord.failed_logins
    recent_failures(ip, now, coord, message="Too many wrong setup codes: wait 5 minutes")
    if setup_code_ok(body):
        failed.pop(ip, None)
        return True
    if ip not in failed and len(failed) >= FAILED_LOGIN_MAX_IPS:
        failed.pop(next(iter(failed)), None)
    failed.setdefault(ip, []).append(now)
    return False


LOGGED_OUT_FILE = COORDINATOR.logged_out_file()  # sessions closed before their end: {signature: expires}
LOGGED_OUT_LOCK = (
    COORDINATOR.logged_out_lock
)  # two logouts at once each read, then write the whole list: one would drop the other


def forget_session(value: str, coord: JobCoordinator | None = None) -> None:
    """Log out for good: the cookie, copied before, is refused until it would have expired."""
    session = read_session(value)
    if not session:
        return
    expires, _, signature = session
    active = sonarr_sync.current_coordinator(coord)
    path, lock = active.logged_out_file(), active.logged_out_lock
    with lock:
        closed = {
            sig: until
            for sig, until in read_json(path, {}, strict=True, invalid_raises=True).items()
            if until > time.time()
        }  # the expired ones go
        write_atomic(path, json.dumps({**closed, signature: expires}), PRIVATE)
        _invalidate_json_cache(path)


def with_session(request, response, auth: dict):
    https = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
    response.set_cookie(
        SESSION_COOKIE,
        session_value(auth),
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="Strict",
        secure=https,
        path="/",
    )
    return response


LOGIN_TRIES = 5  # per address, in 5 minutes
FAILED_LOGIN_MAX_IPS = 4096


def recent_failures(
    ip: str,
    now: float,
    coord: JobCoordinator | None = None,
    *,
    message: str = "Too many wrong passwords: wait 5 minutes",
) -> list[float]:
    """This address's wrong passwords of the last 5 minutes, or a 429 when there were too many. Per address only:
    a cap on all addresses together would let anyone lock the owner out."""
    failed = sonarr_sync.current_coordinator(coord).failed_logins
    for key in [k for k, times in failed.items() if not any(now - t < 300 for t in times)]:
        failed.pop(key, None)  # forgotten after 5 minutes: the table never grows
    recent = [t for t in failed.get(ip, []) if now - t < 300]
    if len(recent) >= LOGIN_TRIES:
        raise web.HTTPTooManyRequests(text=message)
    return recent


password_slots = asyncio.Semaphore(2)  # scrypt takes 16 MiB and a thread: a burst of tries waits its turn on the loop


async def password_try(request, password: str) -> bool:
    """One password check under login's limits. The try is counted before scrypt runs, so tries sent all at
    once count all the same, and a right password forgives this address's tries."""
    ip, now = client_ip(request), time.time()
    coord = _coordinator(request)
    failed = coord.failed_logins
    recent_failures(ip, now, coord)  # 429 when there were too many
    if ip not in failed and len(failed) >= FAILED_LOGIN_MAX_IPS:
        failed.pop(next(iter(failed)), None)
    failed.setdefault(ip, []).append(now)  # no await since the check: nothing slips in between
    stored = read_auth(coord).get("password")
    async with password_slots:
        ok = isinstance(stored, str) and bool(stored) and await asyncio.to_thread(password_ok, password, stored)
    if ok:
        failed.pop(ip, None)
    return ok


def client_ip(request) -> str:
    """Who is trying to log in. X-Real-IP is believed only from the proxy's listed addresses, as the proxy sets it
    itself; X-Forwarded-For never: its first entry is the client's to write, which would let anyone dodge the limit."""
    remote = getattr(request, "remote", None) or "?"
    ip = (request.headers.get("X-Real-IP", "").strip() if from_proxy(request) else "") or remote
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 6 and address.ipv4_mapped:  # an IPv4 client on a dual-stack socket: its own address
        return str(address.ipv4_mapped)
    # an IPv6 client holds a whole /64: counted per address, it would get a fresh limit for every try
    return str(ipaddress.ip_network(f"{address}/64", strict=False)) if address.version == 6 else ip


# ---- The API for other programs: /api/v1, with an API key; its answers keep their shape (docs/API.md) ----

API_KEY_HEADER = "X-Api-Key"


def api_key_ok(request, auth: dict) -> bool:
    """The key opens /api/v1 only: the password, cookies, CDM and downstream.yaml stay behind the login.
    Only its hash is kept, so the config file never holds it."""
    given = request.headers.get(API_KEY_HEADER, "")
    stored_key = auth.get("api_key")
    return bool(
        given
        and isinstance(stored_key, str)
        and stored_key
        and request.path.startswith("/api/v1/")
        and hmac.compare_digest(hashlib.sha256(given.encode()).hexdigest().encode(), stored_key.encode())
    )


async def json_object(request) -> dict:
    """The request's JSON body, an object, or a 400 saying so."""
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Send a JSON object")
    return body


async def api_key_action(request):
    """A new key (shown this once, the old one stops working) or none at all. A new one needs the password
    again: a session left open somewhere must not be enough to mint lasting access."""
    action = request.match_info["action"]
    if action == "new":
        await reauth(request, str((await json_object(request)).get("password") or ""))
    coord = _coordinator(request)

    def _apply_api_key() -> tuple[str | None, str | None]:
        with coord.config_store.lock:  # a sync's write in between would bring a revoked key back
            config = read_config()
            for k in ("api_key", "api_key_created"):
                config["auth"].pop(k, None)
            key = None
            if action == "new":
                key = secrets.token_urlsafe(32)
                config["auth"].update(
                    api_key=hashlib.sha256(key.encode()).hexdigest(),
                    api_key_created=datetime.now(timezone.utc).isoformat(),
                )
            write_config(config)
            return key, config["auth"].get("api_key_created")

    with sonarr_sync.on_coordinator(coord):
        key, created = await asyncio.to_thread(_apply_api_key)
    return web.json_response({"key": key, "created": created})


def v1_download(card: dict) -> dict:
    state = "queued" if card.get("waiting") else card.get("outcome") or "running"
    return {
        "id": card["id"],
        "series": card["series"],
        "tvdbId": card["tvdbId"],
        "episode": card["sxxeyy"],
        "episodeId": card.get("episodeId"),
        "service": card.get("service"),
        "state": state,
        "step": card.get("step") if state == "running" else None,
        "question": (card.get("prompt") or {}).get("text") if state == "running" else None,
        "started": card.get("started"),
        "ended": card.get("ended"),
        "error": card.get("cause") or None,
    }


async def v1_status(request):
    coord = _coordinator(request)

    def _unread() -> int:
        if sonarr_sync.read_inbox is sonarr_sync._READ_INBOX_IMPL:
            return sonarr_sync.inbox_unread_count()
        box = sonarr_sync.read_inbox()
        read_at = box.get("read_at") or ""
        return sum(1 for i in box["items"] if i["at"] > read_at)

    with sonarr_sync.on_coordinator(coord):
        unread = await asyncio.to_thread(_unread)
    last_ran = coord.last_sync
    waiting_map = coord.waiting
    return web.json_response(
        {
            "version": __version__,
            **{
                name: {"ok": coord.health[name].get("ok"), "error": coord.health[name].get("error")}
                for name in ("sonarr", "downloader")
            },
            "sync": {
                "running": running(coord),
                "last": last_ran.isoformat() if last_ran else None,
            },
            "downloads": {
                "running": len(coord.active_runs),
                "queued": len(waiting_map),
            },
            "unread": unread,
        }
    )


def limit_of(request, default: int = 50) -> int:
    value = request.query.get("limit", str(default))
    if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 500:
        raise web.HTTPBadRequest(text="limit must be from 1 to 500")
    return int(value)


async def v1_downloads(request):
    coord = _coordinator(request)
    limit = limit_of(request)

    def _load_v1_cards() -> list[dict]:
        with sonarr_sync.on_coordinator(coord):
            if run_cards is _RUN_CARDS_IMPL and cards_on_disk is _CARDS_ON_DISK_IMPL:
                queued = coord.queued_cards()
                remaining = max(0, limit - len(queued))
                disk = sonarr_sync.recent_run_cards(remaining, coordinator=coord) if remaining else []
                return queued + _history_cards(disk, frozenset(coord.active_runs))
            return run_cards()

    cards = await asyncio.to_thread(_load_v1_cards)
    return web.json_response([v1_download(c) for c in cards[:limit]])


def episode_ids_of(
    tvdb: int,
    episodes: list[str],
    *,
    inst: Mapping | None = None,
    coordinator: JobCoordinator | None = None,
) -> list[int]:
    """Sonarr's ids for a series' episodes named S01E02."""
    coord = sonarr_sync.current_coordinator(coordinator)
    client = sonarr_sync._sonarr_client(coord)
    target = sonarr_sync.sonarr_target(inst, coordinator=coord)
    series = client.series_lookup(target, tvdb_id=tvdb)
    if not series:
        raise web.HTTPNotFound(text=f"Sonarr has no series with TVDB id {tvdb}")
    known = {
        f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}": e["id"]
        for e in client.episodes(target, series_id=series[0]["id"])
    }
    missing = [x for x in episodes if x not in known]
    if missing:
        raise web.HTTPNotFound(text=f"Sonarr has no {', '.join(missing)} for this series")
    return [known[x] for x in episodes]


def sonarr_codes_of_service(tvdb: int, codes: list[str]) -> tuple[dict[str, str], list[str]]:
    """The service's own episode codes (Disney+'s S04E05) as the main Sonarr numbers them (S17E45): by the series' last
    listing on the service first (an episode found there by its very title), else by its numbering read backwards.
    ({service code: Sonarr code}, the codes no Sonarr episode answers to, or more than one)."""
    coord = sonarr_sync.current_coordinator()
    show = read_config()["series"].get(tvdb) or {}
    client = sonarr_sync._sonarr_client(coord)
    target = sonarr_sync.sonarr_target(coordinator=coord)
    series = client.series_lookup(target, tvdb_id=tvdb)
    if not series:
        raise web.HTTPNotFound(text=f"Sonarr has no series with TVDB id {tvdb}")
    eps = [
        e for e in client.episodes(target, series_id=series[0]["id"]) if e["seasonNumber"] > 0 or e.get("episodeNumber")
    ]
    code_of = {e["id"]: f"S{e['seasonNumber']:02}E{e['episodeNumber']:02}" for e in eps}
    hit = _read_service_list_entry(tvdb, coord) or {}
    # of the series' service, URL and numbering now: a listing kept from before a numbering change maps the old way
    compatible = same_listing(hit, show) and hit.get("v") == SERVICE_LIST_FORMAT
    stale = compatible and hit.get("matching") != SERVICE_LIST_MATCHING
    valid_listing = compatible and not stale
    listed = (hit.get("available") or {}) if valid_listing else {}
    conflicts = set(hit.get("number_conflicts") or ()) if valid_listing else set()
    untrusted_listing = bool(valid_listing and hit.get("untrusted"))
    found, missing = {}, []
    for code in codes:
        by_list = {
            int(i)
            for i, m in listed.items()
            if str(m.get("service") or "").split(".")[0] == code
            and (m.get("match") != "title" or m.get("same"))
            and int(i) in code_of
        }
        if len(by_list) == 1:
            found[code] = code_of[by_list.pop()]
            continue
        # the numbering backwards, an episode the listing puts under another number left out (it is that one, not this)
        by_number = (
            []
            if untrusted_listing
            else [
                e
                for e in eps
                if e["id"] not in conflicts
                and (not stale or code_of[e["id"]] in (show.get("episode_map") or {}))
                and (sonarr_sync.service_episode(show, e["seasonNumber"], e["episodeNumber"]) or "").split(".")[0]
                == code
                and str((listed.get(str(e["id"])) or {}).get("service") or code).split(".")[0] == code
            ]
        )
        if len(by_number) == 1 and not by_list:
            found[code] = code_of[by_number[0]["id"]]
        else:
            missing.append(code)
    return found, missing


def file_speaks(ep: dict, lang: str) -> bool | None:
    """Whether the episode's file has audio in this language, from Sonarr's media info; None: no file."""
    if not ep.get("hasFile"):
        return None
    streams = ((ep.get("episodeFile") or {}).get("mediaInfo") or {}).get("audioStreams") or []
    tags = [str(t["language"]).strip() for t in streams if str(t.get("language") or "").strip()]
    return sonarr_sync.speaks(tags, [lang])


# A download's own proxy, as Downloader's --proxy takes a provider's region: nordvpn:fr, surfshark:tw, protonvpn:us:ny
PROXY_OVERRIDE = re.compile(
    r"[a-z]+:[a-z]{2}[a-z0-9:-]{0,30}(?:@-?[\w.-]{1,40})?", re.IGNORECASE
)  # @: a network or IP (after 6.0.0)
# A download's own video codec, by its usual names, as the quality ladders call it
VCODEC_OVERRIDE = {"h.264": "AVC", "avc": "AVC", "h.265": "HEVC", "hevc": "HEVC"}


def video_override(body: dict) -> dict:
    """{"vcodec", "quality"} asked for this download, over the series' ladder; {} when neither is."""
    vcodec, quality = body.get("vcodec"), body.get("quality")
    if vcodec not in (None, "") and (not isinstance(vcodec, str) or vcodec.strip().lower() not in VCODEC_OVERRIDE):
        raise web.HTTPBadRequest(text='"vcodec" is "H.264" or "H.265"')
    if quality not in (None, "") and (type(quality) is not int or not 480 <= quality <= 4320):
        raise web.HTTPBadRequest(text='"quality" is a height from 480 to 4320, such as 1080 or 2160')
    return {
        **({"vcodec": VCODEC_OVERRIDE[vcodec.strip().lower()]} if vcodec else {}),
        **({"quality": quality} if quality else {}),
    }


async def v1_start_download(request):
    """Episodes by Sonarr's ids, or by the series' TVDB id and S01E02: downloaded as the page's Download does,
    a file Sonarr has replaced only by a better one. "sonarr": for another Sonarr (its ids), "retry": as a retry,
    "replace": Replace anyway, as the page's button, "proxy": this download's own proxy (nordvpn:fr) over the series',
    "vcodec" (H.264, H.265) and "quality" (1080): its own video, over the series' quality ladder.
    "numbering": "service": "episodes" as the series' service numbers them (Disney+'s S04E05), found in Sonarr by its
    last listing there or the series' numbering. "audio": "fr", that language just came on the service: an episode with no
    file is downloaded, one whose file has it downloaded again (the service's is better), one whose file lacks it gets
    it as the audio upgrade setting says (the track added, or the episode again)."""
    coord = _coordinator(request)
    body = await json_object(request)
    replace = body.get("replace") is True
    audio = str(body.get("audio") or "").strip().lower()
    if audio and not LANGUAGE_TAG.fullmatch(audio):
        raise web.HTTPBadRequest(text='"audio" is one language code, such as "fr"')
    head, dash, region = audio.partition("-")  # fre as fr, as speaks reads a file's tags: the same language either way
    audio = sonarr_sync.LANGS.get(head, head) + dash + region
    by_service = body.get("numbering") == "service"
    if body.get("numbering") not in (None, "", "sonarr", "service"):
        raise web.HTTPBadRequest(text='"numbering" is "service" (the service\'s own episode codes) or "sonarr"')
    proxy = body.get("proxy") or ""
    if not isinstance(proxy, str) or (proxy and not PROXY_OVERRIDE.fullmatch(proxy)):
        raise web.HTTPBadRequest(text='"proxy" is a proxy provider and a region, such as "nordvpn:fr"')
    video = video_override(body)
    ids, tvdb = body.get("episodeIds"), body.get("tvdbId")
    inst = sonarr_named(str(body.get("sonarr") or ""), coordinator=coord)  # None: the main Sonarr (by mj23au, #10)
    names = [str(x).upper() for x in body.get("episodes") or []] if isinstance(body.get("episodes"), list) else []
    if type(tvdb) is int and names and all(re.fullmatch(r"S\d+E\d+", x) for x in names):
        with sonarr_sync.on_coordinator(coord):
            cfg = read_config()
            if not (cfg["series"].get(tvdb) or {}).get("service"):
                raise web.HTTPNotFound(
                    text=f"DownStream downloads no series with TVDB id {tvdb}: set it up on its page first"
                )
            names = [f"S{int(m[1]):02}E{int(m[2]):02}" for m in (re.fullmatch(r"S(\d+)E(\d+)", x) for x in names)]
            failed_sonarr = ""
            try:
                if (
                    by_service
                ):  # the service's codes, as the main Sonarr numbers them (its listing holds the main one's ids)
                    found, missing = await asyncio.to_thread(sonarr_codes_of_service, tvdb, names)
                    if missing:
                        svc = (read_config()["series"].get(tvdb) or {}).get("service") or "the service"
                        raise web.HTTPNotFound(
                            text=f"No episode of Sonarr is {svc}'s {', '.join(missing)} for this series"
                        )
                    names = [found[x] for x in names]
                failed_sonarr = inst["name"] if inst else ""
                inst_kw = {"inst": inst} if inst is not None else {}
                ids = await asyncio.to_thread(lambda: episode_ids_of(tvdb, names, **inst_kw))
            except sonarr.SONARR_ERRORS as e:
                raise web.HTTPBadGateway(text=sonarr_failure(e, failed_sonarr))
    if not ids or not isinstance(ids, list) or not all(type(i) is int and i > 0 for i in ids):
        raise web.HTTPBadRequest(text='Give "episodeIds", or "tvdbId" and "episodes" such as ["S01E02"]')
    if len(ids) > 100:
        raise web.HTTPBadRequest(text="At most 100 episodes at a time")
    sonarr_name = inst["name"] if inst else ""

    @functools.cache
    def check_new_job() -> None:
        inst_kw = {"inst": inst} if inst is not None and cdm_refusal is _CDM_REFUSAL_IMPL else {}
        with sonarr_sync.on_coordinator(coord):
            if why := cdm_refusal(ids, **inst_kw):
                raise web.HTTPBadRequest(text=no_credentials(why))
            if why := still_on_serve(ids, sonarr_name):
                raise web.HTTPConflict(text=no_credentials(why))

    numbering = None
    if (
        body.get("retry") is True
    ):  # the same numbering, and Replace anyway, as the attempt it retries: as the page's Retry
        if not (alike := await asyncio.to_thread(retried_alike, ids, sonarr_name, coordinator=coord)):
            raise web.HTTPBadRequest(
                text="These episodes were last tried with different numbering, Replace anyway, or audio language. Retry them separately."
            )
        numbering, replace, audio = alike[0], replace or alike[1], audio or alike[2]
    common = {
        **({"kind": "retry"} if body.get("retry") is True else {}),
        **({"sonarr": sonarr_name} if inst else {}),
        **({"proxy": proxy} if proxy else {}),
        **({"video": video} if video else {}),
        **({"numbering": numbering} if numbering is not None else {}),
    }
    if not audio:
        result = await admit_v1_download(
            ids, check_new_job, coordinator=coord, **common, **({"replace": True} if replace else {})
        )
        return web.json_response({"queued": len(ids), **result})

    # that language just came on the service: DownStream decides per episode from the file Sonarr has
    def _fetch_episodes():
        with sonarr_sync.on_coordinator(coord):
            target = sonarr_sync.sonarr_target(inst, coordinator=coord)
            return sonarr_sync._sonarr_client(coord).episodes(
                target,
                episode_ids=ids,
                include_subresources="episodeFile",
            )

    eps = await asyncio.to_thread(_fetch_episodes)
    kinds = {e["id"]: file_speaks(e, audio) for e in eps}
    fresh, again, lacking = ([i for i in ids if kinds.get(i) is k] for k in (None, True, False))
    common["audio"] = audio  # each download asks it first, the series' own after it, and accepts it
    groups = []
    if fresh:
        groups.append((fresh, common))
    if again:
        groups.append((again, {**common, "replace": True}))
    add_track = lacking and coord.settings().get("upgrade_mode") == "add_track" and not inst and not video and not proxy
    if lacking and not add_track:
        kind = "retry" if body.get("retry") is True else "upgrade"
        groups.append((lacking, {**common, "replace": True, "kind": kind}))
    admission = await admit_v1_audio_groups(
        groups, check_new_job, (lacking, audio) if add_track else None, coordinator=coord
    )
    return web.json_response(
        {
            "queued": len(ids),
            "downloaded": len(fresh),
            "replaced": len(again),
            "audio_added": len(lacking),
            **admission,
        }
    )


async def v1_stop(request):
    """Stop a download: one running is cancelled, one still queued leaves the queue."""
    coord = _coordinator(request)
    if m := re.fullmatch(r"waiting-(?:([0-9a-f]+)-)?(\d+)", request.match_info["run_id"]):  # a queued card (queued_id)
        card_id = f"waiting-{m.group(1)}-{int(m.group(2))}" if m.group(1) else f"waiting-{int(m.group(2))}"
        with sonarr_sync.on_coordinator(coord):
            card = await asyncio.to_thread(sonarr_sync.take_out, card_id)
            if card is None:
                raise web.HTTPConflict(text="This download has already started")
            await asyncio.to_thread(sonarr_sync.cancel_queued, card)
        return web.json_response({"stopping": True})
    return await stop_run(request)


async def v1_notifications(request):
    coord = _coordinator(request)
    limit = limit_of(request)
    with sonarr_sync.on_coordinator(coord):
        box = await asyncio.to_thread(sonarr_sync.read_inbox)
    read_at = box.get("read_at") or ""
    return web.json_response(
        {
            "unread": sum(1 for i in box["items"] if i["at"] > read_at),
            "items": [
                {k: i.get(k) for k in ("id", "at", "level", "title", "message")} | {"unread": i["at"] > read_at}
                for i in box["items"][:limit]
            ],
        }
    )


def _authorize_request(request, coord: JobCoordinator) -> str | None:
    with sonarr_sync.on_coordinator(coord):
        auth = read_auth()
        if not auth.get("password") and coord.config_store.load_error:
            return "unavailable"
        if _is_open_path(request.path) or (request.path in SETUP_PATHS and not auth.get("password")):
            return None
        if not auth.get("password"):
            return "forbidden"
        if not signed_in(request, auth):
            return "unauthorized"
        return None


@web.middleware
async def password_required(request, handler):
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        if request.path == sonarr_events.PATH and getattr(request, "method", None) == "POST":
            return await sonarr_webhook(request)
        if _is_open_path(request.path) and request.path != "/api/login":
            try:
                return await handler(request)
            except ConfigCorruptError as e:
                raise web.HTTPServiceUnavailable(text=str(e)) from None
        denial = await asyncio.to_thread(_authorize_request, request, coord)
        if denial == "unavailable":
            raise web.HTTPServiceUnavailable(text="config.yaml could not be loaded; fix the file and reload")
        if denial == "forbidden":
            raise web.HTTPForbidden(text="Set Downloader up first")
        if denial == "unauthorized":
            raise web.HTTPUnauthorized(text="Sign in first")
        try:
            return await handler(request)
        except ConfigCorruptError as e:
            raise web.HTTPServiceUnavailable(text=str(e)) from None


def signed_in(request, auth: dict, by_proxy: str | None = None) -> bool:
    """What password_required lets in: a session, the reverse proxy's user, or the API key, once a password is set.
    runs_live and terminal ask again as they stream, so a sign-in that ends ends the stream too; they pass whom the
    proxy vouched for when it opened (by_proxy), as a header the proxy passed through before proxy sign-in was on was
    never its word."""
    if not auth.get("password"):
        return False
    if logged_in(request, auth):
        return True
    proxied = proxy_user(request)
    return bool(proxied and (by_proxy is None or proxied == by_proxy)) or api_key_ok(request, auth)


def _session_payload(request, coord: JobCoordinator) -> dict:
    with sonarr_sync.on_coordinator(coord):
        auth = read_auth(coord)
        if not auth.get("password") and coord.config_store.load_error:
            return {"configured": True, "logged_in": False, "config_error": True}
        by_proxy = proxy_user(request) if auth.get("password") else ""  # the setup comes first, whatever the proxy says
        has_cookie_session = logged_in(request, auth)
        body: dict[str, object] = {
            "configured": bool(auth.get("password")),
            "logged_in": has_cookie_session or bool(by_proxy),
        }
        if by_proxy:
            body["proxy_user"] = by_proxy
        if body["logged_in"]:  # for Settings › Account: until when, and since when the password is the same
            body["expires"] = read_session(request.cookies[SESSION_COOKIE])[0] if has_cookie_session else None
            body["password_changed"] = auth.get("changed")
            body["api_key"] = {
                "set": bool(auth.get("api_key")),
                "created": auth.get("api_key_created"),
            }
        if not body["configured"]:  # what the setup starts from; addresses and paths only with the setup code
            settings = coord.settings_snapshot().values
            body["setup"] = {
                "country": settings["country"],
                "timezone": settings["timezone"],
                "downloader_mode": "local",
            }
            if not _read_config_readonly()["settings"].get("country"):
                body["setup"]["zone_countries"] = zone_countries()
        return body


async def session(request):
    """What the page must show first: the setup, the login, or the app."""
    coord = _coordinator(request)
    return web.json_response(await asyncio.to_thread(_session_payload, request, coord))


def zone_countries() -> dict[str, str]:
    """Each time zone's country ("Australia/Melbourne": "AU"), from the system's tz database."""
    for folder in zoneinfo.TZPATH:
        try:
            lines = (Path(folder) / "zone.tab").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        rows = (line.split("\t") for line in lines if line and not line.startswith("#"))
        return {row[2]: row[0] for row in rows if len(row) >= 3}
    return {}  # shortcut: no zone.tab on this system (Windows), the setup keeps US until picked; ship one if that matters


async def setup_found(request):
    """What the environment already says for the setup (a key only as "found"), once the setup code is
    given: before, anyone who reaches a fresh install would learn its addresses and folders."""
    coord = _coordinator(request)
    body = await json_object(request)
    with sonarr_sync.on_coordinator(coord):
        config = read_config()
        if config["auth"].get("password"):
            raise web.HTTPForbidden(text=ALREADY_SET_UP)
        if not trusted(request, body):
            raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
        settings = coord.config_store.load_settings(config)
    return web.json_response(
        {
            **{
                k: settings[k]
                for k in (
                    "sonarr_url",
                    "sonarr_downloads",
                    "downloads",
                    "downloader_downloads",
                )
            },
            "downloader_url": "",
            "downloader_command": "",
            "sonarr_api_key_set": bool(settings["sonarr_api_key"]),
            "downloader_api_key_set": False,
        }
    )


# What's new: the new options a person has seen (their "New" badges gone), for the account, on every device.
# A new install sees nothing as new: its options are all new to it, so none is pointed at.
NEWS_FILE = sonarr_sync.DATA / "news_seen.json"  # {"seen": [ids], "installed": the version set up with}
NEWS_ID = re.compile(r"[a-z0-9-]{1,40}")
_NEWS_LOCK = threading.Lock()


def news_installed() -> None:
    with _NEWS_LOCK:
        write_atomic(NEWS_FILE, json.dumps({**read_json(NEWS_FILE, {}), "installed": __version__}))


def _mark_news_seen(ids: list[str]) -> dict:
    with _NEWS_LOCK:
        news = read_json(NEWS_FILE, {})
        news["seen"] = sorted(set(news.get("seen") or []) | set(ids))
        write_atomic(NEWS_FILE, json.dumps(news))
        return news


async def news_seen(request):
    """Mark news items seen ({"ids": [...]})."""
    body = await json_object(request)
    ids = [i for i in body.get("ids") or [] if isinstance(i, str) and NEWS_ID.fullmatch(i)][:50]
    news = await asyncio.to_thread(_mark_news_seen, ids)
    return web.json_response(news)


# The release notes, from the CHANGELOG shipped in the package (the repository's root when run from a checkout)
CHANGELOG_FILES = (
    Path(__file__).with_name("CHANGELOG.md"),
    Path(__file__).parents[2] / "CHANGELOG.md",
)
CHANGE_KINDS = {
    "added": "new",
    "changed": "improved",
    "fixed": "fix",
    "security": "security",
}


def changelog() -> list[dict]:
    """[{"version", "date", "changes": [{"kind": new|improved|fix|security|note, "text": markdown}]}], newest first."""
    path = next((p for p in CHANGELOG_FILES if p.is_file()), None)
    releases, kind, cur = [], "note", None
    for line in path.read_text(encoding="utf-8").splitlines() if path else []:
        if m := re.match(r"## \[([^\]]+)\](?: - (\S+))?", line):
            releases.append({"version": m[1], "date": m[2], "changes": []})
            kind, cur = "note", None
        elif not releases or line.startswith("[") and "]: " in line:
            continue
        elif line.startswith("### "):
            kind, cur = CHANGE_KINDS.get(line[4:].strip().lower(), "note"), None
        elif not line.strip() or re.fullmatch(r"\*\*[^*]+\*\*", line.strip()):  # a gap, or a group's name
            cur = None
        elif line.startswith("- "):
            cur = {"kind": kind, "text": line[2:].strip()}
            releases[-1]["changes"].append(cur)
        elif cur:  # the next line of a change
            cur["text"] += " " + line.strip()
        else:  # a paragraph of its own: a note
            cur = {"kind": "note", "text": line.strip()}
            releases[-1]["changes"].append(cur)
    return [r for r in releases if r["changes"]]


async def release_notes(request):
    releases = await asyncio.to_thread(changelog)
    return web.json_response({"installed": __version__, "releases": releases})


async def setup_backups(request):
    """The setup of a new install: the backups found in its data folder, once the setup code is given."""
    coord = _coordinator(request)
    body = await json_object(request)
    with sonarr_sync.on_coordinator(coord):
        if (await asyncio.to_thread(read_config))["auth"].get("password"):
            raise web.HTTPForbidden(text=ALREADY_SET_UP)
        if not trusted(request, body):
            raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
        info = await asyncio.to_thread(backups_info)
        return web.json_response({"saved": info["saved"]})


async def setup_restore(request):
    """The setup of a new install from a backup (one found in backups/, or a file): the setup code, a new password
    (a backup never holds one), then the backup's settings. Sonarr and Downloader are tested with the addresses it
    brings, and said how it went, but the restore is done either way: in a rebuild, one may not be back yet."""
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        config = read_config()
    if config["auth"].get("password"):
        raise web.HTTPForbidden(text=ALREADY_SET_UP)
    body = await json_object(request)
    if not setup_code_try(request, body):
        raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
    password = str(body.get("password") or "")
    if len(password) < 8:
        raise web.HTTPBadRequest(text="Password must be at least 8 characters")
    with sonarr_sync.on_coordinator(coord):
        if body.get("name"):
            text = await asyncio.to_thread(lambda: saved_backup(str(body["name"])).read_text(encoding="utf8"))
        else:
            text = str(body.get("text") or "")
        data = await asyncio.to_thread(backup_data, text, str(body.get("passphrase") or ""))
    if isinstance(data.get("settings"), dict):
        if data["settings"].get("backup_remote") and not data["settings"].get("backup_passphrase"):
            data["settings"]["backup_remote"] = ""
    hashed = await asyncio.to_thread(hash_password, password)

    def _finish_setup_restore() -> tuple[dict, dict]:
        with coord.config_store.lock:
            latest = read_config()
            if latest["auth"].get("password"):
                raise web.HTTPForbidden(text=ALREADY_SET_UP)
            auth = {
                "password": hashed,
                "secret": secrets.token_hex(32),
                "changed": datetime.now(timezone.utc).isoformat(),
            }
            write_config({**{k: data[k] for k in BACKUP_KEYS if data.get(k) is not None}, "auth": auth})
        news_installed()
        return auth, coord.config_store.load_settings(read_config())

    with sonarr_sync.on_coordinator(coord):
        auth, settings = await asyncio.to_thread(_finish_setup_restore)
    checks = {}
    coord = _coordinator(request)
    try:
        await asyncio.to_thread(_sonarr_status, settings["sonarr_url"], settings["sonarr_api_key"], coordinator=coord)
        checks["sonarr"] = {"ok": True}
    except (requests.RequestException, ValueError) as e:
        checks["sonarr"] = {"ok": False, "error": sonarr_failure(e)}
    try:
        await check_downloader_async(_engine(request))
        checks["downloader"] = {"ok": True}
    except EngineError as e:
        checks["downloader"] = {"ok": False, "error": no_credentials(e)}
    return with_session(
        request,
        web.json_response({"logged_in": True, "series": len(data.get("series") or {}), **checks}),
        auth,
    )


async def login(request):
    coord = _coordinator(request)
    password = str((await json_object(request)).get("password") or "")
    if not await password_try(request, password):
        raise web.HTTPUnauthorized(text="Wrong password")
    with sonarr_sync.on_coordinator(coord):
        auth = read_auth()
    if revoked_sessions(coord) is None or not isinstance(auth.get("secret"), str) or not auth.get("secret"):
        # revoked list lost or secret damaged: a fresh secret ends every old session and restores sign-in
        await asyncio.to_thread(restart_sessions, coord)
        with sonarr_sync.on_coordinator(coord):
            auth = read_auth()
    return with_session(request, web.json_response({"logged_in": True}), auth)


def restart_sessions(coord: JobCoordinator | None = None) -> None:
    active = sonarr_sync.current_coordinator(coord)
    with sonarr_sync.on_coordinator(active):
        with active.config_store.lock:
            config = read_config()
            config["auth"] = {**config["auth"], "secret": secrets.token_hex(32)}
            write_config(config)
    path, lock = (active.logged_out_file(), active.logged_out_lock)
    with lock:
        write_atomic(path, "{}", PRIVATE)
        _invalidate_json_cache(path)


LOGOUT_NOT_SAVED = (
    "Signed out of this browser, but DownStream couldn’t save the sign-out, so a copy of this sign-in still works "
    "until it expires. Sign in, then use Sign Out Other Devices to end it."
)


async def logout(request):
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        auth = read_auth()
    saved = True
    if logged_in(request, auth):
        try:
            await asyncio.to_thread(forget_session, request.cookies[SESSION_COOKIE], coord)
        except OSError as e:  # the cookie still goes from this browser, but the answer says the sign-out wasn't kept
            saved = False
            print(f"Logout: could not save the sign-out: {no_credentials(e)}", flush=True)
        if getattr(request, "can_read_body", False):
            raw = await request.read()
            if raw:
                try:
                    body = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    body = None
                endpoint = body.get("endpoint") if isinstance(body, dict) else None
                if isinstance(endpoint, str) and endpoint:
                    push = coord.push()
                    try:
                        await asyncio.to_thread(push.unsubscribe, endpoint)
                    except OSError as e:
                        print(f"Push: could not drop device on logout: {no_credentials(e)}", flush=True)
    response = web.json_response({"logged_in": False}) if saved else web.Response(status=503, text=LOGOUT_NOT_SAVED)
    response.del_cookie(SESSION_COOKIE, path="/")
    return response


def stored_key_for(url: str, what: str = "sonarr") -> str:
    """The saved (or environment) key of Sonarr or Radarr, only for the address it belongs to:
    a key is never sent to a URL someone typed, or the first request to a test
    could carry it off to any server."""
    if what not in ("sonarr", "radarr"):
        return ""
    settings = sonarr_sync.load_settings()
    if what == "radarr":
        saved_radarr = str(settings["radarr_url"]).strip().rstrip("/")
        return settings["radarr_api_key"] if saved_radarr and url.strip().rstrip("/") == saved_radarr else ""
    saved = str(settings["sonarr_url"]).strip().rstrip("/")
    if saved and url.strip().rstrip("/") == saved:
        return settings["sonarr_api_key"]
    others = settings.get("sonarrs") or []
    other = next((b for b in others if b["url"] == url.strip().rstrip("/")), {})
    return other.get("api_key") or ""


def trusted(request, body: dict) -> bool:
    """Signed in, as password_required accepts it, or holding the setup code. The proxy counts only once a
    password exists: the setup comes first, whatever the proxy says."""
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        auth = read_auth()
    if logged_in(request, auth) or bool(auth.get("password") and proxy_user(request)):
        return True
    return setup_code_try(request, body)


async def test_sonarr(request):
    body = await json_object(request)
    if not trusted(request, body):  # before the setup, no stranger makes this server fetch URLs
        raise web.HTTPForbidden(text="Enter the setup code first")
    url = str(body.get("sonarr_url") or "").strip()
    if not URL.fullmatch(url.rstrip("/")):
        raise web.HTTPBadRequest(text="The address must start with http:// or https://")
    url = checked_url(url, "Sonarr")  # as a save checks it: no login in the address, sent as Basic auth
    key = str(body.get("sonarr_api_key") or "").strip() or stored_key_for(url)
    if not key:
        raise web.HTTPBadRequest(text="Enter the API key to test this Sonarr")
    coord = _coordinator(request)
    try:
        version = await asyncio.to_thread(_sonarr_status, url, key, coordinator=coord)
    except (
        requests.RequestException,
        ValueError,
    ) as e:  # the setup tests here too, before there is a Settings to point to
        raise web.HTTPBadGateway(
            text=sonarr_failure(e)
            if sonarr_answered(e) or isinstance(e, SonarrKeyError)
            else f"Can't reach Sonarr. Check its address and API key, and that Sonarr is running, then try again. ({no_credentials(e)})"
        )
    return web.json_response({"version": version})


async def test_radarr(request):
    """Whether the Radarr typed in Settings answers: its version, or why not. Signed in only (not part of the setup)."""
    body = await json_object(request)
    url = str(body.get("radarr_url") or "").strip()
    if not URL.fullmatch(url.rstrip("/")):
        raise web.HTTPBadRequest(text="The address must start with http:// or https://")
    url = checked_url(url, "Radarr")  # as a save checks it: no login in the address, sent as Basic auth
    key = str(body.get("radarr_api_key") or "").strip() or stored_key_for(url, "radarr")
    if not key:
        raise web.HTTPBadRequest(text="Enter the API key to test this Radarr")
    try:
        version = await asyncio.to_thread(radarr.radarr_status, url, key)
    except (requests.RequestException, ValueError) as e:
        raise web.HTTPBadGateway(text=radarr.radarr_failure(e))
    return web.json_response({"version": version})


def service_count(services: list[dict]) -> int:
    """The services a series can use: Downloader's EXAMPLE left out, as the setup's test and Settings both count them."""
    return sum(s["tag"] != "EXAMPLE" for s in services)


async def check_downloader_async(engine: Engine | None = None) -> int:
    """Probe the in-process Engine and return its installed Service count (excluding EXAMPLE)."""
    eng = engine or sonarr_sync.async_engine()
    return service_count((await eng.catalogue.list_services()).services)


def check_downloader(_settings: dict | None = None) -> int:
    """Synchronous probe of the in-process Engine's installed Service count (excluding EXAMPLE)."""
    return service_count(sonarr_sync.current_coordinator().engine.catalogue.list_services().services)


async def test_downloader(request):
    body = await json_object(request)
    if not trusted(request, body):
        raise web.HTTPForbidden(text="Enter the setup code first")
    if (
        str(body.get("downloader_mode") or "").strip().lower() == "remote"
        or str(body.get("downloader_url") or "").strip()
    ):
        raise web.HTTPBadRequest(
            text="Remote Downloader mode is no longer supported; DownStream runs the embedded Engine in-process."
        )
    try:
        count = await check_downloader_async(_engine(request))
    except EngineError as e:
        raise web.HTTPBadGateway(text=no_credentials(e))
    if not count:
        raise web.HTTPBadGateway(text="Downloader answers, but has no services: add yours to its services folder")
    return web.json_response({"services": count})


async def test_worker(request):
    coord = _coordinator(request)
    body = await json_object(request)
    with sonarr_sync.on_coordinator(coord):
        cfg = await asyncio.to_thread(read_config)
    saved_workers = [w for w in (coord.config_store.load_settings(cfg).get("workers") or []) if isinstance(w, dict)]
    local_downloads = coord.downloads_dir()
    raw_name = str(body.get("name") or "").strip()
    raw_url = str(body.get("url") or "").strip()
    service = str(body.get("service") or "").strip() or None
    require_cdm = bool(body.get("require_cdm"))

    if raw_name and not raw_url:
        saved = next(
            (w for w in saved_workers if str(w.get("name") or "").strip().lower() == raw_name.lower()),
            None,
        )
        if saved is None:
            raise web.HTTPNotFound(text=f"Unknown worker {raw_name}")
        target = {**saved, "url": str(saved.get("url") or "").strip().rstrip("/")}
    else:
        entry = {
            "name": raw_name or "worker-probe",
            "url": raw_url,
            "api_key": body.get("api_key") or "",
            "downloads": body.get("downloads") or "",
        }
        target = check_workers([entry], saved_workers)[0]

    eng = RemoteWorkerEngine(
        target["url"],
        api_key=str(target.get("api_key") or ""),
        name=str(target.get("name") or ""),
    )
    try:
        verdict = await probe_worker(
            eng,
            service=service,
            require_cdm=require_cdm,
            local_downloads=local_downloads,
            worker_downloads=str(target.get("downloads") or ""),
        )
    except Exception as exc:
        raise web.HTTPBadGateway(text=no_credentials(exc)) from None
    finally:
        await eng.close()
    return web.json_response(verdict.to_dict())


# First-run setup needs this code, so whoever finds the page before its owner cannot claim
# it. From SETUP_TOKEN, else made at start and printed to the container's log.
SETUP_CODE = os.environ.get("SETUP_TOKEN") or secrets.token_urlsafe(9)


def announce_setup_code() -> None:
    if not read_config()["auth"].get("password") and not os.environ.get("SETUP_TOKEN"):
        print(f"DownStream is not set up yet. Setup code: {SETUP_CODE}", flush=True)


async def setup(request):
    """First run: the password, Downloader and Sonarr, in one go."""
    coord = _coordinator(request)
    with sonarr_sync.on_coordinator(coord):
        config = read_config()
    if config["auth"].get("password"):
        raise web.HTTPForbidden(text=ALREADY_SET_UP)
    body = await json_object(request)
    if not setup_code_try(request, body):
        raise web.HTTPForbidden(text=WRONG_SETUP_CODE)
    password = str(body.get("password") or "")
    if len(password) < 8:
        raise web.HTTPBadRequest(text="Password must be at least 8 characters")
    typed = {"sonarr_api_key": str(body.get("sonarr_api_key") or "").strip()}
    settings = check_settings({**coord.config_store.load_settings(config), **body, **typed}, {})
    settings["sonarr_api_key"] = typed["sonarr_api_key"] or stored_key_for(settings["sonarr_url"])
    if not settings["sonarr_api_key"]:
        raise web.HTTPBadRequest(text="Enter Sonarr's API key")
    try:
        await check_downloader_async(_engine(request))
    except EngineError as e:
        raise web.HTTPBadRequest(text=f"Could not reach Downloader with these settings: {no_credentials(e)}")
    coord = _coordinator(request)
    try:
        await asyncio.to_thread(_sonarr_status, settings["sonarr_url"], settings["sonarr_api_key"], coordinator=coord)
    except (requests.RequestException, ValueError) as e:
        raise web.HTTPBadRequest(
            text=sonarr_failure(e)
            if sonarr_answered(e) or isinstance(e, SonarrKeyError)
            else f"Could not reach Sonarr with these settings: {no_credentials(e)}"
        )
    if not settings["sonarr_downloads"]:
        raise web.HTTPBadRequest(text="Enter the downloads folder as Sonarr sees it")
    hashed = await asyncio.to_thread(hash_password, password)

    def _finish_setup() -> dict:
        with coord.config_store.lock:
            latest = read_config()
            if latest["auth"].get("password"):
                raise web.HTTPForbidden(text=ALREADY_SET_UP)
            latest["settings"] = settings
            latest["auth"] = {
                "password": hashed,
                "secret": secrets.token_hex(32),
                "changed": datetime.now(timezone.utc).isoformat(),
            }
            write_config(latest)
            auth = latest["auth"]
        news_installed()  # a new install: nothing is "new" to it
        return auth

    with sonarr_sync.on_coordinator(coord):
        auth = await asyncio.to_thread(_finish_setup)
    return with_session(request, web.json_response({"logged_in": True}), auth)


async def set_language(request):
    """The page's language, chosen in a browser, for the notifications too."""
    lang = str((await json_object(request)).get("language") or "")
    if lang not in i18n.languages():
        raise web.HTTPBadRequest(text=f"No translation for {lang!r}")
    coord = _coordinator(request)

    def _save_language() -> None:
        with coord.config_store.lock:
            config = read_config()
            config.setdefault("settings", {})["language"] = lang
            write_config(config)

    with sonarr_sync.on_coordinator(coord):
        await asyncio.to_thread(_save_language)
    return web.json_response({"ok": True})


async def change_password(request):
    body = await json_object(request)
    try:
        await reauth(request, str(body.get("current") or ""))  # login's limit on tries
    except web.HTTPForbidden:
        raise web.HTTPForbidden(text="Wrong password") from None  # not 401: the page reads that as a lost session
    new = str(body.get("new") or "")
    if len(new) < 8:
        raise web.HTTPBadRequest(text="Password must be at least 8 characters")
    hashed = await asyncio.to_thread(hash_password, new)  # scrypt off the event loop and before the lock

    coord = _coordinator(request)
    push = coord.push()

    def _save_password() -> dict:
        with coord.config_store.lock:  # a sync's write in between would bring the old password back
            config = read_config()
            try:
                push.unsubscribe_all()
            except OSError as e:
                raise web.HTTPServiceUnavailable(text=f"Could not revoke push devices: {no_credentials(e)}") from None
            # A new secret too: every other open session is logged out. The API key stays.
            config["auth"].update(
                password=hashed,
                secret=secrets.token_hex(32),
                changed=datetime.now(timezone.utc).isoformat(),
            )
            write_config(config)
            return config["auth"]

    with sonarr_sync.on_coordinator(coord):
        auth = await asyncio.to_thread(_save_password)
    return with_session(request, web.json_response({"ok": True}), auth)


async def logout_others(request):
    """A new session secret, the password kept: every device but this one logs in again."""
    coord = _coordinator(request)
    push = coord.push()

    def _rotate_secret() -> dict:
        with coord.config_store.lock:
            config = read_config()
            if request.cookies.get(SESSION_COOKIE) and not logged_in(request, config["auth"]):
                raise web.HTTPUnauthorized(text="Sign in required")
            try:
                push.unsubscribe_all()
            except OSError as e:
                raise web.HTTPServiceUnavailable(text=f"Could not revoke push devices: {no_credentials(e)}") from None
            config["auth"] = {**config["auth"], "secret": secrets.token_hex(32)}
            write_config(config)
            return config["auth"]

    with sonarr_sync.on_coordinator(coord):
        auth = await asyncio.to_thread(_rotate_secret)
    return with_session(request, web.json_response({"ok": True}), auth)


@web.middleware
async def same_origin_only(request, handler):
    # A custom header cannot be sent cross-site without a CORS preflight, which this
    # server never grants: other pages open in the browser cannot change anything. X-Api-Key is one too.
    if (
        request.method not in ("GET", "HEAD")
        and not (request.method == "POST" and request.path == sonarr_events.PATH)
        and request.headers.get("X-DownStream") != "1"
        and API_KEY_HEADER not in request.headers
    ):
        raise web.HTTPForbidden(text="Missing X-DownStream header")
    return await handler(request)


async def stop_downloader(app):
    yield
    coord = app.get("_coordinator") or sonarr_sync.COORDINATOR
    if coord is not None and hasattr(coord, "aclose_workers"):
        await coord.aclose_workers()
    eng = app.get("_explicit_engine") or sonarr_sync.async_engine()
    await eng.close()


SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",  # never inside another site's frame: no clickjacking
    "Content-Security-Policy": _csp_header(),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


async def security_headers(request, response):
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)


def _batch_has_worker_or_reservation(
    batch: str,
    *,
    allow_reserved: str | StartReservation | None = None,
    coordinator: JobCoordinator | None = None,
) -> bool:
    active = sonarr_sync.current_coordinator(coordinator)
    assert active is not None
    return active.has_worker_or_reservation(batch, allow_reserved=allow_reserved)


def _durable_record_groups(
    record: jobs.DownstreamJob,
    watched: dict | None,
    answered_audio: set[int],
    *,
    coordinator: JobCoordinator | None = None,
) -> tuple[list[tuple[dict, list[int]]], dict | None]:
    active = sonarr_sync.current_coordinator(coordinator)
    assert active is not None
    upgrades_path = active.upgrades_file()
    effective = record.request.runtime_options()
    per_item = effective.pop("item_options", {})
    groups: list[tuple[dict, list[int]]] = []
    for child in record.children:
        if child.state not in jobs.ACTIVE_CHILD_STATES or (episode_id := child.request.sonarr_episode_id) is None:
            continue
        override = per_item.get(child.request.id) if isinstance(per_item, dict) else None
        group = {
            "sonarr": record.request.sonarr,
            **(override if isinstance(override, dict) else effective),
        }
        if effective.get("kind") == "audio_add":
            if group.get("asked") is True:
                continue
            if watched is None:
                with active.upgrades_lock:
                    loaded = read_json(upgrades_path, {})
                    watched = loaded if isinstance(loaded, dict) else {}
            if audio_confirmation_pending(watched, episode_id):
                if group.get("kind") == "audio_add" and group.get("anyway") is not True:
                    continue
                if group.get("kind") == "upgrade" or group.get("anyway") is True:
                    answered_audio.add(episode_id)
        if groups and groups[-1][0] == group:
            groups[-1][1].append(episode_id)
        else:
            groups.append((group, [episode_id]))
    return groups, watched


def launch_durable_records(
    records: Sequence[jobs.DownstreamJob],
    *,
    mark_paused: bool = True,
    reserved_slot: StartReservation | None = None,
    coordinator: JobCoordinator | None = None,
) -> int:
    active = sonarr_sync.current_coordinator(coordinator)
    passes = active.audio_passes
    upgrades_path = active.upgrades_file()
    count = 0
    grouped_jobs = []
    watched = None
    answered_audio: set[int] = set()
    for record in records:
        if record.state not in jobs.ACTIVE_JOB_STATES:
            continue
        if mark_paused and (record.state == "paused" or active.pause_all_active):
            active.paused_jobs.add(record.id)
        record_slot = reserved_slot if reserved_slot is not None and reserved_slot.batch == record.id else None
        if _batch_has_worker_or_reservation(record.id, allow_reserved=record_slot, coordinator=active):
            continue
        if record.request.direct:
            with ExitStack() as direct_stack:
                direct_slot = record_slot
                if direct_slot is None:
                    direct_slot = active.claim_launch_slot(record.id)
                    if direct_slot is None:
                        continue
                    direct_stack.enter_context(direct_slot)
                if start_admitted_direct_download(jobs.Added(record.id), reserved_slot=direct_slot, coordinator=active):
                    count += sum(c.state in jobs.ACTIVE_CHILD_STATES for c in record.children)
            continue
        effective = record.request.runtime_options()
        if isinstance(override := effective.get("options"), dict):
            active.job_options[record.id] = override
        groups, watched = _durable_record_groups(record, watched, answered_audio, coordinator=active)
        if groups:
            first_kind = groups[0][0].get("kind")
            if first_kind != "audio_add":
                active.number_job(record.id, retry=first_kind == "retry")
            grouped_jobs.append((record.id, groups))
    if answered_audio:
        with active.upgrades_lock:
            watched = read_json(upgrades_path, {})
            for episode_id in answered_audio:
                (watched.get(str(episode_id)) or {}).pop("asked", None)
            write_atomic(upgrades_path, json.dumps(watched))
        with sonarr_sync.on_coordinator(active):
            for episode_id in answered_audio:
                sonarr_sync.close_question(f"audio:{episode_id}")
    for batch, groups in grouped_jobs:
        with ExitStack() as batch_stack:
            slot = reserved_slot if reserved_slot is not None and reserved_slot.batch == batch else None
            if slot is not None:
                batch_stack.enter_context(slot)
            previous = None
            if _batch_has_worker_or_reservation(batch, allow_reserved=slot, coordinator=active):
                continue
            audio_groups = [(group, ids) for group, ids in groups if group.get("kind") == "audio_add"]
            if audio_groups:
                with active.jobs_lock:
                    if _batch_has_worker_or_reservation(batch, allow_reserved=slot, coordinator=active):
                        continue
                    for group, ids in audio_groups:
                        previous = start_audio_pass(
                            ids,
                            group["audio"],
                            batch=batch,
                            anyway=group.get("anyway") is True,
                            reserved_slot=slot,
                            coordinator=active,
                        )
                        if previous is None:
                            break
                        slot = None
                        count += len(ids)
                    if previous is None:
                        continue
                    whole_group = {
                        "sonarr": None,
                        "kind": "upgrade",
                        "replace": True,
                    }
                    remaining_groups = []
                    for group, ids in groups:
                        language = group.get("audio") or ""
                        if group == whole_group or group == {
                            **whole_group,
                            "audio": language,
                        }:
                            passes[batch].whole.update(dict.fromkeys(ids, language))
                            count += len(ids)
                        else:
                            remaining_groups.append((group, ids))
                    groups = remaining_groups
            for group, ids in groups:
                if group.get("kind") == "audio_add":
                    continue
                if previous is None and slot is None:
                    slot = active.claim_launch_slot(batch)
                    if slot is None:
                        break
                    batch_stack.enter_context(slot)
                extra_kw = {"extra": extra} if isinstance(extra := group.get("extra"), dict) else {}
                service_kw = (
                    {"service": svc}
                    if isinstance(raw_svc := group.get("service"), str) and (svc := raw_svc.strip())
                    else {}
                )
                if previous is not None:
                    started = run_sync(
                        ids,
                        replace=group.get("replace") is True,
                        kind=group.get("kind") or "manual",
                        numbering=group.get("numbering"),
                        batch=batch,
                        sonarr=group.get("sonarr") or "",
                        proxy=group.get("proxy") or "",
                        video=group.get("video"),
                        audio=group.get("audio") or "",
                        after=previous,
                        coordinator=active,
                        **extra_kw,
                        **service_kw,
                    )
                else:
                    slot_kw = {"reserved_slot": slot} if slot is not None else {}
                    started = run_sync(
                        ids,
                        replace=group.get("replace") is True,
                        kind=group.get("kind") or "manual",
                        numbering=group.get("numbering"),
                        batch=batch,
                        sonarr=group.get("sonarr") or "",
                        proxy=group.get("proxy") or "",
                        video=group.get("video"),
                        audio=group.get("audio") or "",
                        coordinator=active,
                        **slot_kw,
                        **extra_kw,
                        **service_kw,
                    )
                previous = started if isinstance(started, threading.Thread) else None
                count += len(ids)
    return count


def resume_queue(coordinator: JobCoordinator | None = None) -> int:
    active = sonarr_sync.current_coordinator(coordinator)
    backends: dict[str, str] | None = None

    def probe(_job: jobs.DownstreamJob, child: jobs.JobChild) -> jobs.AttemptObservation:
        nonlocal backends
        if backends is None:
            backends = {}
            with sonarr_sync.on_coordinator(active):
                disk_cards = cards_on_disk()
            for card in disk_cards:
                if not isinstance(card, dict):
                    continue
                unconfirmed = card.get("unconfirmed_job")
                entry = unconfirmed if isinstance(unconfirmed, dict) else card
                job_id = entry.get("job_id")
                if isinstance(job_id, str) and job_id:
                    backends.setdefault(job_id, str(entry.get("backend") or ""))
        backend_name = (
            child.attempt_backend
            or (child.submission.backend if child.submission else "")
            or backends.get(child.attempt_job_id or "")
            or ""
        )
        with sonarr_sync.on_coordinator(active):
            return sonarr_sync.probe_attempt(child, backend_name)

    try:
        records = active.reconcile_startup(probe)
    except (jobs.LegacyQueueConversionError, jobs.JobStoreError) as error:
        print(f"Could not restore the download queue: {no_credentials(error)}", flush=True)
        return 0

    # Before relaunching: a publish killed part way whose worker forgot the attempt has no run left to settle it.
    sonarr_sync.settle_publish_journals(records, active)
    return launch_durable_records(records, mark_paused=True, coordinator=active)


async def restore_queue(app):
    coordinator = app.get("_coordinator") if app is not None else None
    with sonarr_sync.on_coordinator(coordinator):
        await _run_ui_sync(resume_queue)


async def watch_queue(coordinator: JobCoordinator | None = None):
    active = sonarr_sync.current_coordinator(coordinator)
    last = None
    while True:
        try:
            last = await asyncio.to_thread(active.save_queue, last)
        except (OSError, jobs.LegacyQueueConversionError) as e:
            print(f"Could not keep the queue: {no_credentials(e)}", flush=True)
        await asyncio.sleep(5)


_LOOP_EXECUTORS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, list] = weakref.WeakKeyDictionary()
_LOOP_EXECUTORS_LOCK = threading.Lock()


async def configure_executor(_app):
    """Give asyncio.to_thread enough workers that slow upstream lookups cannot starve fast routes.

    Reference-counted per event loop so out-of-order teardown across multiple servers on one loop
    never shuts down an executor still serving another app or restores a shut-down executor.
    """
    loop = asyncio.get_running_loop()
    with _LOOP_EXECUTORS_LOCK:
        entry = _LOOP_EXECUTORS.get(loop)
        if entry is None:
            prev = getattr(loop, "_default_executor", None)
            executor = ThreadPoolExecutor(
                max_workers=max(16, (os.cpu_count() or 2) * 4),
                thread_name_prefix="downstream-io",
            )
            loop.set_default_executor(executor)
            _LOOP_EXECUTORS[loop] = [1, prev, executor]
        else:
            entry[0] += 1
    try:
        yield
    finally:
        shutdown_executor: ThreadPoolExecutor | None = None
        with _LOOP_EXECUTORS_LOCK:
            entry = _LOOP_EXECUTORS.get(loop)
            if entry is not None:
                entry[0] -= 1
                if entry[0] <= 0:
                    _LOOP_EXECUTORS.pop(loop, None)
                    loop._default_executor = entry[1]
                    shutdown_executor = entry[2]
        if shutdown_executor is not None:
            shutdown_executor.shutdown(wait=False)


from downstream.server import create_app as _create_unified_app

UI_ROUTES = [
    web.get("/", index),
    *[web.get(path, static_file) for path in STATIC],
    web.get(r"/assets/{asset:[^/]+}", dist_asset),
    web.get("/api/state", state),
    web.get("/artwork/{key}", artwork.serve),
    web.get("/api/services/{tag}", service_options),
    web.get(r"/api/suggest/{tmdb_id:\d+}", suggest),
    web.get("/api/ui/config", saved_config),
    web.put("/api/ui/config", save_config),
    web.post("/api/hidden", hide_series),
    web.post("/api/profiles/preview", profile_preview),
    web.get("/api/movies", movie_list),
    web.put(r"/api/movies/{tmdb:\d{1,9}}", save_movie),
    web.post(r"/api/movies/{tmdb:\d{1,9}}/search", search_movie),
    web.post(r"/api/movies/{tmdb:\d{1,9}}/download", download_movie),
    web.post("/api/notifications/test", test_notification),
    web.get("/api/notifications/sent", sent_notifications),
    web.post("/api/sync", start_sync),
    web.post(sonarr_events.PATH, sonarr_webhook),
    web.post("/api/sonarr/connect", enable_sonarr_events),
    web.get(r"/api/series/{series_id:\d+}/episodes", episodes),
    web.get(r"/api/series/{series_id:\d+}", series_fresh),
    web.post("/api/ui/download", download),
    web.get("/api/missing", missing),
    web.get("/api/upgrades", upgrades),
    web.get("/api/languages", languages),
    web.post(r"/api/series/{tvdb:\d{1,9}}/language", series_language),
    web.post(r"/api/languages/{action:check|stop}", languages_action),
    web.post("/api/languages/wait", languages_wait),
    web.get("/api/library/browse", library_browse),
    web.get("/api/library/check", library_test),
    web.get("/api/availability/rechecks", recheck_status),
    web.post("/api/availability/rechecks", start_recheck),
    web.get("/api/upgrades/groups", upgrade_groups),
    web.post(r"/api/upgrades/{action:check|stop}", upgrades_action),
    web.post("/api/probe", probe),
    web.post("/api/probe/qualities", probe_qualities),
    web.get(r"/api/probe/{tvdb:\d+}", service_list),
    web.get("/api/push/key", push_key),
    web.post("/api/push/status", push_status),
    web.post("/api/push/subscribe", push_subscribe),
    web.post("/api/push/unsubscribe", push_unsubscribe),
    web.post("/api/push/test", push_test),
    web.get("/api/leftovers", list_leftovers),
    web.post(r"/api/leftovers/{action:import|delete}", leftover_action),
    web.get(r"/api/series/{tvdb:\d+}/release", release_seen),
    web.get(r"/api/series/{tvdb:\d+}/availability", series_availability),
    web.post(r"/api/series/{tvdb:\d+}/tracks", series_tracks),
    web.get("/api/log", sync_log),
    web.get("/api/terminal", terminal),
    web.get("/api/runs", runs),
    web.get("/api/ui/health", health_of_series),
    web.get("/api/busy", busy),
    web.get("/api/counts", counts),
    web.get("/api/runs/live", runs_live),
    web.get("/api/stats", stats),
    web.get("/api/networks", networks),
    web.get("/api/schedule", schedule),
    web.get("/api/calendar", calendar),
    web.get("/health", health_check),
    web.get("/api/session", session),
    web.post("/api/login", login),
    web.post("/api/logout", logout),
    web.post("/api/setup", setup),
    web.post("/api/setup/found", setup_found),
    web.post("/api/sonarr/test", test_sonarr),
    web.post("/api/radarr/test", test_radarr),
    web.post("/api/downloader/test", test_downloader),
    web.post("/api/workers/test", test_worker),
    web.get("/api/status", status),
    web.get("/api/service-checks", service_checks),
    web.post("/api/service-checks", start_service_check),
    web.post("/api/downloader/restart", restart_downloader),
    web.get("/api/downloader/log", downloader_log),
    web.post(r"/api/downloader/maintenance/{action}", downloader_maintenance),
    web.post(r"/api/downloader/cache/{tag}/clear", clear_cache_of),
    web.post("/api/downloader/allow-proxies", allow_proxies),
    web.post(
        r"/api/downloader/authentication/{service:[A-Za-z0-9_-]+}",
        start_authentication_setup,
    ),
    web.post(
        r"/api/downloader/authentication/{service:[A-Za-z0-9_-]+}/input",
        answer_authentication_setup,
    ),
    web.delete(
        r"/api/downloader/authentication/{service:[A-Za-z0-9_-]+}",
        cancel_authentication_setup,
    ),
    web.post(r"/api/downloader/jobs/{job_id}/cancel", cancel_job),
    web.get("/api/cookies", list_cookies),
    web.get("/api/profiles/{service}", service_profiles),
    web.post("/api/series/search", series_search),
    web.post("/api/backup", backup),
    web.post("/api/restore", restore),
    web.post("/api/backups/download", backup_download),
    web.post("/api/backup/offsite", backup_offsite),
    web.post("/api/setup/backups", setup_backups),
    web.post("/api/setup/restore", setup_restore),
    web.post("/api/news/seen", news_seen),
    web.get("/api/changelog", release_notes),
    web.post("/api/cookies", save_cookies),
    web.post("/api/cookies/delete", delete_cookies),
    web.post(r"/api/downloader/config-file/{action:open|version|save}", downloader_yaml),
    web.get("/api/downloader/settings", downloader_settings),
    web.put("/api/downloader/settings", downloader_settings),
    web.get("/api/cdm", list_cdm),
    web.get("/api/cdm/routes", list_cdm_routes),
    web.post(
        r"/api/cdm/{action:add|delete|choose|route|remote-save|remote-delete}",
        cdm_action,
    ),
    web.post("/api/cdm/test", cdm_test),
    web.post("/api/cdm/reprovision", cdm_reprovision),
    web.get("/api/inbox", inbox),
    web.post(r"/api/inbox/{action:read|clear}", inbox_action),
    web.post(r"/api/runs/{run_id}/stop", stop_run),
    web.post("/api/jobs/pause-all", pause_all_jobs),
    web.post("/api/jobs/resume-all", pause_all_jobs),
    web.post(r"/api/jobs/{batch}/stop", stop_job),
    web.delete(r"/api/jobs/{batch}", delete_job),
    web.post(r"/api/jobs/{batch}/{action:pause|resume}", pause_job),
    web.get(r"/api/jobs/{batch}/options", job_options),
    web.post(r"/api/jobs/{batch}/options", job_options),
    web.post(r"/api/queue/{episode_id:\d+}/remove", unqueue),
    web.post(r"/api/queue/{episode_id:\d+}/add", requeue),
    web.delete(r"/api/runs/{run_id}", delete_run),
    web.get(r"/api/runs/{run_id}/diagnostic", run_diagnostic),
    web.post(r"/api/runs/{run_id}/input", answer_run),
    web.post(r"/api/remote-logins/{login:[\w-]+}/input", answer_remote_login),
    web.post(r"/api/audio-upgrade/{episode_id:\d{1,9}}", confirm_audio),
    web.post("/api/runs/clear", clear_runs),
    web.post("/api/password", change_password),
    web.post("/api/logout-others", logout_others),
    web.post("/api/language", set_language),
    web.post(r"/api/api-key/{action:new|delete}", api_key_action),
]

V1_ROUTES = [
    web.get("/api/v1/status", v1_status),
    web.post("/api/v1/sync", start_sync),
    web.get("/api/v1/downloads", v1_downloads),
    web.post("/api/v1/downloads", v1_start_download),
    web.post("/api/v1/downloads/{run_id}/stop", v1_stop),
    web.post("/api/v1/downloads/{run_id}/answer", answer_run),
    web.get("/api/v1/notifications", v1_notifications),
]

_BACKGROUND_LOOPS = (
    ("watch_releases", watch_releases),
    ("run_automatic_syncs", run_automatic_syncs),
    ("watch_health", watch_health),
    ("watch_alerts", watch_alerts),
    ("watch_remote_logins", watch_remote_logins),
    ("watch_prechecks", watch_prechecks),
    ("watch_upgrades", watch_upgrades),
    ("watch_upgrade_checks", watch_upgrade_checks),
    ("watch_service_lists", watch_service_lists),
    ("watch_service_checks", watch_service_checks),
    ("watch_rechecks", watch_rechecks),
    ("watch_updates", watch_updates),
    ("watch_backups", watch_backups),
    ("watch_queue", watch_queue),
    ("watch_deferred_retries", watch_deferred_retries),
    ("watch_sonarr_events", watch_sonarr_events),
)


def register_background_loops(coordinator: JobCoordinator, *, overwrite: bool = False) -> None:
    """Register standard web scheduler background loops on ``coordinator`` without dropping custom loops."""
    existing = set(coordinator.loops.names())
    for loop_name, loop_fn in _BACKGROUND_LOOPS:
        if not overwrite and loop_name in existing:
            continue
        if loop_name in ("watch_sonarr_events", "watch_rechecks"):
            coordinator.loops.register(loop_name, functools.partial(loop_fn, coordinator))
        elif loop_name == "watch_queue":
            coordinator.loops.register(loop_name, functools.partial(watch_queue, coordinator))
        elif loop_name == "watch_alerts":
            coordinator.loops.register(loop_name, functools.partial(watch_alerts, coordinator))
        elif loop_name == "watch_deferred_retries":
            coordinator.loops.register(loop_name, functools.partial(watch_deferred_retries, coordinator))
        else:
            coordinator.loops.register(loop_name, loop_fn)


register_background_loops(COORDINATOR, overwrite=True)


def _build_app_lifecycle(coordinator: JobCoordinator) -> tuple[list, list]:
    async def rechecks(_app):
        loop = asyncio.get_running_loop()

        def discover_due(serie, show):
            future = asyncio.run_coroutine_threadsafe(_discover_due(coordinator, serie, show), loop)
            try:
                future.result(timeout=60)
            except (TimeoutError, OSError, ValueError, ConfigCorruptError, EngineError, web.HTTPException) as exc:
                future.cancel()
                print(f"Could not refresh due series: {type(exc).__name__}", flush=True)

        coordinator.series_availability = functools.partial(_read_availability_entry, coordinator)
        coordinator.discover_due = discover_due
        yield
        coordinator.discover_due = None
        coordinator.series_availability = None
        await asyncio.gather(*(runner.stop() for runner in coordinator.rechecks.values()))

    start_loops, stop_loops_ctx = coordinator.background_lifecycle()
    cleanup_ctx = [
        configure_executor,
        coordinator.state_db_cleanup_ctx(),
        functools.partial(artwork.lifecycle, coordinator),
        _catalogue_context(coordinator),
        flush_networks_on_cleanup,
        stop_downloader,
        rechecks,
        stop_loops_ctx,
    ]
    on_startup = [restore_queue, start_loops]
    return cleanup_ctx, on_startup


UI_CLEANUP_CTX, _UI_ON_STARTUP = _build_app_lifecycle(COORDINATOR)


def build_app(**options) -> web.Application:
    """Create a fresh unified thin-root aiohttp Application (used by main() and tests)."""
    require_frontend_dist()
    explicit_coordinator: JobCoordinator | None = options.pop("coordinator", None)
    register_loops: bool = options.pop("register_loops", True)
    coordinator = explicit_coordinator or sonarr_sync.COORDINATOR
    if explicit_coordinator is not None and register_loops:
        # Isolated coordinators run coordinator-scoped loops only so they never dispatch against process globals.
        if "watch_sonarr_events" not in explicit_coordinator.loops.names():
            explicit_coordinator.loops.register(
                "watch_sonarr_events", functools.partial(watch_sonarr_events, explicit_coordinator)
            )
        if "watch_rechecks" not in explicit_coordinator.loops.names():
            explicit_coordinator.loops.register(
                "watch_rechecks", functools.partial(watch_rechecks, explicit_coordinator)
            )
        if "watch_queue" not in explicit_coordinator.loops.names():
            explicit_coordinator.loops.register("watch_queue", functools.partial(watch_queue, explicit_coordinator))
        if "watch_alerts" not in explicit_coordinator.loops.names():
            explicit_coordinator.loops.register("watch_alerts", functools.partial(watch_alerts, explicit_coordinator))
        if "watch_deferred_retries" not in explicit_coordinator.loops.names():
            explicit_coordinator.loops.register(
                "watch_deferred_retries", functools.partial(watch_deferred_retries, explicit_coordinator)
            )
    scoped_engine = (
        explicit_coordinator.async_engine if (explicit_coordinator is not None and "engine" not in options) else None
    )
    if explicit_coordinator is not None:
        ui_cleanup_ctx, ui_on_startup = _build_app_lifecycle(coordinator)
    else:
        ui_cleanup_ctx, ui_on_startup = UI_CLEANUP_CTX, _UI_ON_STARTUP
    return _create_unified_app(
        ui_routes=UI_ROUTES,
        v1_routes=V1_ROUTES,
        ui_middlewares=[same_origin_only, password_required],
        v1_middlewares=[same_origin_only, password_required],
        ui_security_headers=security_headers,
        ui_cleanup_ctx=ui_cleanup_ctx,
        ui_on_startup=ui_on_startup,
        coordinator=coordinator,
        app_engine=scoped_engine,
        **options,
    )


_DEFAULT_APP: web.Application | None = None
_DEFAULT_APP_LOCK = threading.Lock()


def get_default_app() -> web.Application:
    """Lazily construct and cache the process-default aiohttp Application."""
    global _DEFAULT_APP
    if _DEFAULT_APP is None:
        with _DEFAULT_APP_LOCK:
            if _DEFAULT_APP is None:
                _DEFAULT_APP = build_app()
    return _DEFAULT_APP


def __getattr__(name: str):
    if name == "app":
        return get_default_app()
    if name == "sync_threads":
        return sonarr_sync.COORDINATOR.sync_threads
    if name == "whole_syncs":
        return sonarr_sync.COORDINATOR.whole_syncs
    if name == "last_sync":
        return sonarr_sync.COORDINATOR.last_sync
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def reset_password(password: str) -> None:
    """A new password, from the command line: the lost one cannot be read back, only replaced.
    Every open session is logged out; settings and series stay as they are."""
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")
    hashed = hash_password(password)
    with CONFIG_LOCK:  # as the server's own writes: only within this process
        config = read_config()
        config["auth"].update(
            password=hashed,
            secret=secrets.token_hex(32),
            changed=datetime.now(timezone.utc).isoformat(),
        )
        write_config(config)
    sonarr_sync.PUSH.unsubscribe_all()


def main() -> None:
    if sys.argv[1:] == ["reset-password"]:  # downstream reset-password (docker exec -it downstream …)
        import getpass

        new = getpass.getpass("New password: ")
        if new != getpass.getpass("Again: "):
            sys.exit("The two passwords differ; nothing changed.")
        try:
            reset_password(new)
        except ValueError as e:
            sys.exit(f"{e}; nothing changed.")
        print("Password changed. Sign in again on every device.")
        return
    try:
        require_frontend_dist()
    except FrontendBuildMissingError as exc:
        sys.exit(str(exc))
    cleaned = sonarr_sync.clean_approval_history()
    if any(cleaned.values()):
        counts = ", ".join(f"{name}={count}" for name, count in cleaned.items())
        print(f"Removed retained device-approval data: {counts}", flush=True)
    COORDINATOR.state_db().migrate_all()
    if partial := sonarr_sync.remove_partial_merges():
        print(f"Removed {partial} audio merge(s) cut short by the last stop", flush=True)
    announce_setup_code()
    print(f"DownStream keeps its settings in {sonarr_sync.DATA}", flush=True)
    try:
        application = build_app()
    except FrontendBuildMissingError as exc:
        sys.exit(str(exc))
    web.run_app(
        application,
        host=os.environ.get("HOST", "0.0.0.0"),  # nosec B104 - container web server listener default
        port=int(os.environ.get("PORT", "8788")),
        print=None,
    )


if __name__ == "__main__":
    main()
