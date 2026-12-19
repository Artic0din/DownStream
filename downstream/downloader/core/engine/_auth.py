"""Embedded Engine implementation for profiles, interactive auth sessions, and Relay logins."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from downstream.downloader.core.api import (
    auth_policy,
    http,
    relay_pool,
    request_cache,
    service_options,
    session_handlers,
    session_store,
)
from downstream.downloader.core.api.errors import EngineError
from downstream.downloader.core.api.key_policy import KeyPolicy
from downstream.downloader.core.api.session_store import PendingCreate
from downstream.downloader.core.config import config
from downstream.downloader.core.engine.runtime import EngineRuntime
from downstream.downloader.core.engine.types import AuthSessionCreated, PromptState, RelayLogin
from downstream.downloader.core.remote_protocol import APIErrorCode, AuthStatus
from downstream.downloader.core.service import AUTH_ONLY_TITLE
from downstream.downloader.core.services import Services


class EmbeddedAuth:
    """In-process credential profiles, authentication sessions, and Relay login prompts."""

    def __init__(self, runtime: EngineRuntime) -> None:
        self._runtime = runtime

    async def list_profiles(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, list[str]]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, list[str]]:
            allowed = eff_policy.services
            profiles: dict[str, list[str]] = {}
            for service, creds in (config.credentials or {}).items():
                if not isinstance(creds, dict):
                    continue
                tag = Services.get_tag(str(service))
                if allowed is not None and tag not in allowed:
                    continue
                profiles[tag] = sorted(str(name) for name in creds)
            return profiles

        return await self._runtime.run("profiles", _op, policy=policy)

    async def create_session(
        self,
        service: str,
        *,
        title_id: str | None = None,
        auth_only: bool = False,
        options: Mapping[str, Any] | None = None,
        policy: KeyPolicy | None = None,
    ) -> AuthSessionCreated:
        async def _op(eff_policy: KeyPolicy) -> AuthSessionCreated:
            session_store.refuse_while_draining()
            data: dict[str, Any] = dict(options or {})
            data["service"] = service
            if title_id is not None:
                data["title_id"] = title_id
            data["auth_only"] = auth_only

            session_id = session_handlers.new_session_id(data)
            profile = http.client_profile(data)
            if not isinstance(service, str) or not service.strip():
                raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required parameter: service")
            if not isinstance(auth_only, bool):
                raise EngineError(APIErrorCode.INVALID_INPUT, "auth_only must be a boolean")

            resolved_title = title_id
            if auth_only:
                if resolved_title is not None and (not isinstance(resolved_title, str) or resolved_title.strip()):
                    raise EngineError(APIErrorCode.INVALID_INPUT, "auth_only sessions must not provide title_id")
                resolved_title = AUTH_ONLY_TITLE
            elif not isinstance(resolved_title, str) or not resolved_title.strip():
                raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required parameter: title_id")

            normalized_service = auth_policy.validate_service(service, eff_policy)
            if not normalized_service:
                service_options.request_locale(data)
                raise EngineError(
                    APIErrorCode.INVALID_SERVICE,
                    f"Invalid or unavailable service: {service}",
                    details={"service": service},
                )
            service_options.request_locale(
                data, service_options.loaded_service_locale_option_names(normalized_service, data)
            )

            pending = PendingCreate(
                session_id,
                normalized_service,
                eff_policy.owner_key,
                eff_policy.remote_addr,
                "session_id" in data,
            )
            try:
                async with session_store.get_session_store().creating(pending):
                    created = await session_handlers.create_session_payload(
                        data, eff_policy, resolved_title, profile, pending
                    )
            except EngineError:
                raise
            except (Exception, SystemExit) as exc:
                from downstream.downloader.core.api.errors import categorize_exception

                err_ctx: dict[str, Any] = {"operation": "session_create", "service": service}
                if auth_only:
                    err_ctx["auth_only"] = True
                else:
                    err_ctx["title_id"] = resolved_title
                raise categorize_exception(exc, context=err_ctx) from None
            raw_payload = dict(created)
            raw_status = raw_payload.get("status", AuthStatus.AUTHENTICATING)
            status_enum = raw_status if isinstance(raw_status, AuthStatus) else AuthStatus(str(raw_status))
            return AuthSessionCreated(
                session_id=str(raw_payload["session_id"]),
                service=str(raw_payload["service"]),
                status=status_enum,
                payload=raw_payload,
            )

        return await self._runtime.run("session_create", _op, policy=policy, categorize_unknown=False)

    async def get_prompt(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> PromptState:
        async def _op(eff_policy: KeyPolicy) -> PromptState:
            session = await session_handlers.get_validated_session(session_id, eff_policy, needs_channel=False)
            bridge = session.input_bridge
            observation = bridge.get_authentication_observation() if bridge else None

            def _approval() -> dict[str, str] | None:
                if not bridge:
                    return None
                return relay_pool.serialize_approval(bridge.get_pending_approval())

            if bridge and (cdm_ask := bridge.get_pending_cdm_ask()) and cdm_ask.cdm_call is not None:
                return PromptState(
                    status=AuthStatus.PENDING_INPUT,
                    prompt=bridge.get_pending_prompt(),
                    ask_id=cdm_ask.id,
                    cdm_call=cdm_ask.cdm_call,
                    authentication=observation,
                )

            if session.auth_status == AuthStatus.AUTHENTICATED:
                return PromptState(
                    status=AuthStatus.AUTHENTICATED,
                    approval=_approval(),
                    authentication=observation,
                )

            if session.auth_status == AuthStatus.FAILED:
                return PromptState(
                    status=AuthStatus.FAILED,
                    error=session.auth_error or "unknown error",
                    authentication=observation,
                )

            if bridge and (ask := bridge.get_pending_ask()) and ask.prompt:
                return PromptState(
                    status=AuthStatus.PENDING_INPUT,
                    prompt=ask.prompt,
                    ask_id=ask.id,
                    qr=ask.qr,
                    authentication=observation,
                )

            return PromptState(
                status=AuthStatus.AUTHENTICATING,
                approval=_approval(),
                authentication=observation,
            )

        return await self._runtime.run("session_prompt_get", _op, policy=policy)

    async def submit_prompt(
        self,
        session_id: str,
        response: str | None,
        *,
        ask_id: Any = None,
        policy: KeyPolicy | None = None,
    ) -> None:
        async def _op(eff_policy: KeyPolicy) -> None:
            session = await session_handlers.get_validated_session(session_id, eff_policy, needs_channel=False)
            if response is None:
                raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
            if ask_id is not None and not isinstance(ask_id, str):
                raise EngineError(APIErrorCode.INVALID_INPUT, "ask_id must be a string")
            bridge = session.input_bridge
            if bridge is None or bridge.status != AuthStatus.PENDING_INPUT:
                raise EngineError(APIErrorCode.INVALID_INPUT, "No prompt pending for this session")
            if not bridge.submit_response(str(response), ask_id):
                raise EngineError(APIErrorCode.INVALID_INPUT, "No prompt pending for this session")

        await self._runtime.run("session_prompt_submit", _op, policy=policy, context={"session_id": session_id})

    async def close_session(
        self,
        session_id: str,
        *,
        policy: KeyPolicy | None = None,
    ) -> dict[str, str]:
        async def _op(eff_policy: KeyPolicy) -> dict[str, str]:
            store = session_store.get_session_store()
            ended = store.end_pending(session_id, eff_policy.owner_key, eff_policy.remote_addr)
            if ended and store.peek(session_id) is None:
                return {}
            session = await session_handlers.get_validated_session(session_id, eff_policy, needs_channel=False)
            session.end()
            cache_tag = session.cache_tag
            cache_data = (
                request_cache.collect_cache_files(cache_tag, cache_roots=session.cache_roots)
                if cache_tag and session_handlers.client_owns_login(session)
                else {}
            )
            await store.delete(session_id)
            # the service can take the server's device until here, and its files are the server's from then on
            return dict(cache_data) if session_handlers.client_owns_login(session) else {}

        return await self._runtime.run("session_delete", _op, policy=policy, categorize_unknown=False)

    async def list_relay_logins(
        self,
        *,
        policy: KeyPolicy | None = None,
    ) -> list[RelayLogin]:
        async def _op(eff_policy: KeyPolicy) -> list[RelayLogin]:
            owner, admin = eff_policy.owner_key, eff_policy.admin
            logins: list[RelayLogin] = []
            for entry in list(relay_pool._remote_logins.values()):
                if not (admin or entry.owner == owner):
                    continue
                ask = entry.bridge.get_pending_ask()
                approval = relay_pool.serialize_approval(entry.bridge.get_pending_approval())
                observation = entry.bridge.get_authentication_observation()
                logins.append(
                    RelayLogin(
                        id=entry.id,
                        remote=entry.remote,
                        service=entry.service,
                        title_id=entry.title_id,
                        prompt=ask.prompt if ask else None,
                        notice=entry.instance.auth_notice,
                        qr=ask.qr if ask else entry.instance.auth_qr,
                        approval=approval,
                        authentication=observation,
                    )
                )
            return logins

        return await self._runtime.run("remote_logins", _op, policy=policy)

    async def submit_relay_login_input(
        self,
        login_id: str,
        response: str | None,
        *,
        policy: KeyPolicy | None = None,
    ) -> None:
        async def _op(eff_policy: KeyPolicy) -> None:
            login = relay_pool._remote_logins.get(login_id)
            if login is None or not (eff_policy.admin or login.owner == eff_policy.owner_key):
                raise EngineError(APIErrorCode.NOT_FOUND, "Remote login not found", details={"login_id": login_id})
            if response is None:
                raise EngineError(APIErrorCode.INVALID_INPUT, "Missing required field: response")
            if not login.bridge.submit_response(str(response)):
                raise EngineError(APIErrorCode.CONFLICT, "This remote login is not asking anything")

        await self._runtime.run("remote_login_input", _op, policy=policy, context={"login_id": login_id})
