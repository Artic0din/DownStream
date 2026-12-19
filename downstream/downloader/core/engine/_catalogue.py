"""Embedded Engine implementation for Service catalogue, search, titles, tracks, and Relay discovery."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from typing import Any

import click

from downstream.downloader.core import config as core_config_module
from downstream.downloader.core import services as services_module
from downstream.downloader.core.api import (
    auth_policy,
    http,
    relay_pool,
    request_cache as request_cache_mod,
    service_catalogue as service_catalogue_mod,
    service_launch,
    service_options,
)
from downstream.downloader.core.api.errors import EngineError, filters_rejected
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.engine.runtime import EngineRuntime
from downstream.downloader.core.engine.types import (
    RefreshResult,
    RelayServices,
    SearchResult,
    ServiceCatalogue,
    TitlesResult,
    TrackList,
)
from downstream.downloader.core.remote_protocol import APIErrorCode
from downstream.downloader.core.services import Services
from downstream.downloader.core.titles import Episode, Song
from downstream.downloader.core.utils.click_types import SEASON_RANGE
from downstream.downloader.core.utils.redact import redact_path
from downstream.downloader.core.wire import serialize_title, serialize_tracks

log = logging.getLogger("downstream.engine")


class EmbeddedCatalogue:
    """In-process Service catalogue, search, titles, tracks, and Relay listing."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self._runtime = runtime

    async def list_services(
        self,
        *,
        remote: str | None = None,
        policy: KeyPolicy | None = None,
    ) -> ServiceCatalogue:
        async def _op(eff_policy: KeyPolicy) -> ServiceCatalogue:
            service_tags = Services.get_tags()
            allowed = eff_policy.services
            if allowed is not None:
                service_tags = [t for t in service_tags if t in allowed]
            if remote:
                remote_info = await asyncio.to_thread(relay_pool.remote_services_info, remote, allowed)
                return ServiceCatalogue(services=remote_info, load_errors=[])

            catalogue = service_catalogue_mod.cached_catalogue(service_tags)
            if catalogue is None:
                catalogue = await asyncio.to_thread(service_catalogue_mod.service_catalogue, service_tags)
            services_info: list[dict[str, Any]] = []
            for tag in service_tags:
                service_data: dict[str, Any] = {**catalogue[tag]}
                if tag in services_module.PENDING:
                    service_data["pending_update"] = True
                if (
                    eff_policy.allows("server_accounts", tag)
                    and (server_accounts := auth_policy.server_account_regions(tag)) is not None
                ):
                    service_data["server_accounts"] = server_accounts
                services_info.append(service_data)

            load_errors = (
                [redact_path(re.sub(r" \([^()]*\)$", "", err)) for err in services_module.LOAD_ERRORS]
                if eff_policy.admin
                else []
            )
            return ServiceCatalogue(services=services_info, load_errors=load_errors)

        return await self._runtime.run("list_services", _op, policy=policy)

    async def list_relay_services(
        self,
        *,
        force_refresh: bool = False,
        policy: KeyPolicy | None = None,
    ) -> list[RelayServices]:
        async def _op(eff_policy: KeyPolicy) -> list[RelayServices]:
            use_cache = eff_policy.is_internal and not force_refresh
            if use_cache:
                cached = self._runtime.get_cached_relay_services()
                if cached is not None:
                    return cached

            gen = self._runtime.relay_cache_generation
            names = list(core_config_module.config.remote_services or {})
            allowed = eff_policy.services
            servers: list[RelayServices] = []
            keep_ttl = 600.0
            for name in names:
                try:
                    svcs = await asyncio.to_thread(relay_pool.remote_services_info, name, allowed)
                    servers.append(RelayServices(name=name, services=svcs))
                except EngineError:
                    keep_ttl = 60.0
            if eff_policy.is_internal:
                self._runtime.set_cached_relay_services(servers, keep_ttl, generation=gen)
            return servers

        return await self._runtime.run("list_relay_services", _op, policy=policy)

    async def search(
        self,
        service: str,
        query: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> SearchResult:
        async def _op(eff_policy: KeyPolicy) -> SearchResult:
            ctx_holder: dict[str, Any] = {}
            data = self._runtime.resolve_relay_payload(options, remote)
            data["service"] = service
            data["query"] = query
            service_options.request_locale(data)

            if not service:
                raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required 'service' field")
            if not query:
                raise EngineError(APIErrorCode.INVALID_PARAMETERS, "Missing required 'query' field")

            remote_match = (
                await asyncio.to_thread(relay_pool.remote_server, data, eff_policy) if data.get("remote") else None
            )
            if remote_match:
                data = {**data, "service": remote_match[1]["tag"]}
                try:
                    payload = await asyncio.to_thread(
                        relay_pool.remote_search, data, remote_match[0], query, eff_policy
                    )
                except SystemExit:
                    if not eff_policy.is_internal:
                        raise
                    raise
                return SearchResult(results=list(payload["results"]), count=int(payload["count"]))

            normalized_service = auth_policy.validate_service(service, eff_policy)
            if not normalized_service:
                raise EngineError(
                    APIErrorCode.INVALID_SERVICE,
                    f"Service '{service}' not found",
                    details={"service": service},
                )
            ctx_holder["service"] = normalized_service

            request_cache = request_cache_mod.RequestCache()
            try:
                results = await asyncio.to_thread(
                    service_launch.run_service_search, data, normalized_service, query, eff_policy, request_cache
                )
                payload = await request_cache.finalize_payload({"results": results, "count": len(results)})
                return SearchResult(
                    results=list(payload["results"]),
                    count=int(payload["count"]),
                    cache=payload.get("cache"),
                )
            except EngineError:
                raise
            except (Exception, SystemExit) as exc:
                from downstream.downloader.core.api.errors import categorize_exception

                raise categorize_exception(exc, context={"operation": "search", **ctx_holder}) from None
            finally:
                await request_cache.cleanup()

        return await self._runtime.run("search", _op, policy=policy, categorize_unknown=False)

    async def list_titles(
        self,
        service: str,
        title_id: str,
        *,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TitlesResult:
        async def _op(eff_policy: KeyPolicy) -> TitlesResult:
            data = self._runtime.resolve_relay_payload(options, remote)
            data["service"] = service
            data["title_id"] = title_id
            http.require_fields(data, "service", "title_id")
            profile = http.client_profile(data)

            server, info, data = await relay_pool.relay_target(data, eff_policy)
            normalized_service = info["tag"] if info else auth_policy.validate_service(service, eff_policy)
            if not normalized_service:
                service_options.request_locale(data)
                raise EngineError(
                    APIErrorCode.INVALID_SERVICE,
                    f"Invalid or unavailable service: {service}",
                    details={"service": service},
                )
            service_options.request_locale(
                data,
                service_options.remote_locale_option_names(info, data)
                if server and info
                else service_options.loaded_service_locale_option_names(normalized_service, data),
            )

            request_cache = request_cache_mod.RequestCache()
            lease = None
            try:
                if server and info:
                    lease, titles = await relay_pool.leased_titles(
                        data,
                        server,
                        info,
                        profile,
                        title_id,
                        eff_policy,
                        True,
                        relay_stop=self._runtime.relay_stop,
                    )
                    service_instance = lease.service
                else:
                    launched = await asyncio.to_thread(
                        service_launch.launch_served,
                        service_launch.LIST_TITLES,
                        data,
                        normalized_service,
                        title_id,
                        profile,
                        eff_policy,
                        request_cache,
                    )
                    service_instance = launched.service
                    titles = await asyncio.to_thread(service_instance.get_titles)

                title_list = [serialize_title(t, service_instance) for t in service_options.listed_titles(titles)]
                payload = await request_cache.finalize_payload({"titles": title_list})
                return TitlesResult(titles=list(payload["titles"]), cache=payload.get("cache"))
            finally:
                if lease is not None:
                    await relay_pool.release_remote_service(lease)
                await request_cache.cleanup()

        return await self._runtime.run(
            "list_titles", _op, policy=policy, context={"service": service, "title_id": title_id}
        )

    async def list_tracks(
        self,
        service: str,
        title_id: str,
        *,
        wanted: Sequence[str] | str | None = None,
        options: Mapping[str, Any] | None = None,
        remote: str | bool | None = None,
        policy: KeyPolicy | None = None,
    ) -> TrackList:
        async def _op(eff_policy: KeyPolicy) -> TrackList:
            data = self._runtime.resolve_relay_payload(options, remote)
            data["service"] = service
            data["title_id"] = title_id
            effective_wanted = wanted if wanted is not None else data.get("wanted")
            if effective_wanted is not None:
                if isinstance(effective_wanted, str):
                    data["wanted"] = effective_wanted
                elif (
                    isinstance(effective_wanted, Sequence)
                    and not isinstance(effective_wanted, (bytes, bytearray))
                    and all(isinstance(item, str) for item in effective_wanted)
                ):
                    data["wanted"] = list(effective_wanted)
                else:
                    raise EngineError(
                        APIErrorCode.INVALID_PARAMETERS,
                        "Invalid wanted parameter: must be a string or sequence of strings",
                        details={"service": service},
                    )
            http.require_fields(data, "service", "title_id")
            profile = http.client_profile(data)

            server, info, data = await relay_pool.relay_target(data, eff_policy)
            normalized_service = info["tag"] if info else auth_policy.validate_service(service, eff_policy)
            if not normalized_service:
                service_options.request_locale(data)
                raise EngineError(
                    APIErrorCode.INVALID_SERVICE,
                    f"Invalid or unavailable service: {service}",
                    details={"service": service},
                )
            service_options.request_locale(
                data,
                service_options.remote_locale_option_names(info, data)
                if server and info
                else service_options.loaded_service_locale_option_names(normalized_service, data),
            )

            request_cache = request_cache_mod.RequestCache()
            lease = None
            try:
                if server and info:
                    lease, titles = await relay_pool.leased_titles(
                        data,
                        server,
                        info,
                        profile,
                        title_id,
                        eff_policy,
                        False,
                        relay_stop=self._runtime.relay_stop,
                    )
                    service_instance = lease.service
                    call: Callable[..., Any] = partial(relay_pool.remote_call, lease)
                else:
                    launched = await asyncio.to_thread(
                        service_launch.launch_served,
                        service_launch.LIST,
                        data,
                        normalized_service,
                        title_id,
                        profile,
                        eff_policy,
                        request_cache,
                    )
                    service_instance = launched.service
                    call = asyncio.to_thread
                    titles = await call(service_instance.get_titles)

                wanted_param = data.get("wanted")
                season = data.get("season")
                episode = data.get("episode")
                part = data.get("part")

                if hasattr(titles, "__iter__") and not isinstance(titles, str):
                    titles_list = list(titles)
                    parsed_wanted = None
                    if wanted_param:
                        try:
                            parsed_wanted = SEASON_RANGE.convert(wanted_param)
                        except click.BadParameter as e:
                            raise EngineError(
                                APIErrorCode.INVALID_PARAMETERS,
                                f"Invalid wanted parameter: {e.message}",
                                details={"wanted": wanted_param, "service": normalized_service},
                            ) from e
                    elif season is not None and episode is not None:
                        parsed_wanted = [service_options.discrete_episode_key(season, episode, part)]

                    if parsed_wanted:
                        matching_titles: list[Any] = []
                        for title in titles_list:
                            if isinstance(title, (Episode, Song)):
                                if title.matches_wanted(parsed_wanted):
                                    matching_titles.append(title)
                            else:
                                matching_titles.append(title)

                        if not matching_titles:
                            raise EngineError(
                                APIErrorCode.NO_CONTENT,
                                "No titles found matching wanted criteria",
                                details={
                                    "service": normalized_service,
                                    "title_id": title_id,
                                    "wanted": wanted_param or parsed_wanted[0],
                                },
                            )

                        if len(matching_titles) > 1 and all(isinstance(t, Episode) for t in matching_titles):
                            episodes_data = []
                            failed_episodes = []
                            refused_episodes = []
                            sorted_titles = sorted(matching_titles, key=lambda t: (t.season, t.number, t.part or 0))
                            for title in sorted_titles:
                                try:
                                    tracks = await call(service_launch.followed_tracks, service_instance, title)
                                    episodes_data.append(
                                        {
                                            "title": serialize_title(title, service_instance),
                                            **serialize_tracks(tracks, title),
                                        }
                                    )
                                except (SystemExit, Exception) as exc:
                                    key = f"S{title.season}E{title.number:02d}{service_options.part_key_suffix(title.part)}"
                                    failed_episodes.append(key)
                                    if filters_rejected(exc):
                                        refused_episodes.append(key)
                                    log.debug("Skipping unavailable episode %sx%s: %s", title.season, title.number, exc)
                                    continue

                            if episodes_data:
                                response: dict[str, Any] = {"episodes": episodes_data}
                                if failed_episodes:
                                    response["unavailable_episodes"] = failed_episodes
                                return TrackList(raw=await request_cache.finalize_payload(response))
                            if refused_episodes:  # whether the service has these is not known yet
                                raise EngineError(
                                    APIErrorCode.FILTERS_REJECTED,
                                    f"{normalized_service} refused the codec or range for {', '.join(refused_episodes)}. "
                                    "Ask again without vcodec and range_.",
                                    details={
                                        "service": normalized_service,
                                        "title_id": title_id,
                                        "refused_episodes": refused_episodes,
                                        "unavailable_episodes": [
                                            e for e in failed_episodes if e not in refused_episodes
                                        ],
                                    },
                                )
                            raise EngineError(
                                APIErrorCode.NO_CONTENT,
                                f"No available episodes found. Unavailable: {', '.join(failed_episodes)}",
                                details={
                                    "service": normalized_service,
                                    "title_id": title_id,
                                    "unavailable_episodes": failed_episodes,
                                },
                            )
                        first_title = matching_titles[0]
                    else:
                        first_title = titles_list[0]
                else:
                    first_title = titles

                tracks = await call(service_launch.followed_tracks, service_instance, first_title)
                response = {
                    "title": serialize_title(first_title, service_instance),
                    **serialize_tracks(tracks, first_title),
                }
                return TrackList(raw=await request_cache.finalize_payload(response))
            finally:
                if lease is not None:
                    await relay_pool.release_remote_service(lease)
                await request_cache.cleanup()

        return await self._runtime.run(
            "list_tracks", _op, policy=policy, context={"service": service, "title_id": title_id}
        )

    async def refresh_services(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> RefreshResult:
        async def _op(eff_policy: KeyPolicy) -> RefreshResult:
            from downstream.downloader.core.api.download_manager import busy_services
            from downstream.downloader.core.api.events import publish_refresh_events
            from downstream.downloader.core.services import refresh_and_reload

            auth_policy.require_admin(eff_policy)
            repos = await asyncio.to_thread(refresh_and_reload, busy_services())
            publish_refresh_events(repos)
            self._runtime.invalidate_relay_cache()
            return RefreshResult(refreshed=all(r["updated"] for r in repos), repos=repos)

        return await self._runtime.run("refresh_services", _op, policy=policy)
