"""OpenAPI 3.0 specification loader and aiohttp-swagger3 integration backed by ``openapi.yaml``."""

from __future__ import annotations

import copy
import functools
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import fastjsonschema
import yaml
from aiohttp import web
from aiohttp_swagger3 import SwaggerDocs, SwaggerInfo, SwaggerUiSettings
from aiohttp_swagger3.swagger_docs import _PATH_VAR_REGEX, _SWAGGER_SPECIFICATION

from downstream.downloader.core import __version__

OPENAPI_SPEC_PATH = Path(__file__).with_name("openapi.yaml")


@functools.lru_cache(maxsize=1)
def _load_openapi_document() -> dict[str, Any]:
    raw = yaml.safe_load(OPENAPI_SPEC_PATH.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def openapi_paths() -> dict[str, dict[str, dict[str, Any]]]:
    """Return the path-operation mapping loaded from ``openapi.yaml``."""
    paths = _load_openapi_document().get("paths")
    return paths if isinstance(paths, dict) else {}


def _operation_spec(path: str, method: str) -> dict[str, Any] | None:
    """Look up an operation spec in ``openapi.yaml`` (matching aiohttp-swagger3's HEAD-mirrors-GET behavior)."""
    path_ops = openapi_paths().get(path)
    if not isinstance(path_ops, dict):
        return None
    op = path_ops.get(method)
    if op is None and method == "head":
        op = path_ops.get("get")
    return copy.deepcopy(op) if isinstance(op, dict) else None


class DownStreamSwaggerDocs(SwaggerDocs):
    """``SwaggerDocs`` that resolves operation specs from ``openapi.yaml`` with docstring fallback."""

    def _wrap_handler(
        self,
        method: str,
        path: str,
        handler: Any,
        *,
        is_method: bool,
        validate: bool,
    ) -> Any:
        normalized_path = _PATH_VAR_REGEX.sub(r"{\1}\2", path)
        method_spec = _operation_spec(normalized_path, method)
        if method_spec is None:
            return super()._wrap_handler(method, path, handler, is_method=is_method, validate=validate)
        if self.spec["paths"].get(normalized_path, {}).get(method) is not None:
            raise Exception(f"{method} {normalized_path} already exists")
        self.spec["paths"][normalized_path][method] = method_spec
        try:
            self.spec_validate(self.spec)
        except fastjsonschema.exceptions.JsonSchemaException as exc:
            fn_name = getattr(handler, "__name__", repr(handler))
            raise Exception(
                f"Invalid schema for handler '{fn_name}' {method.upper()} {normalized_path} - {exc}"
            ) from exc
        self._app[_SWAGGER_SPECIFICATION] = self.spec
        return handler


def swagger_docs(app: web.Application) -> SwaggerDocs:
    """The Swagger UI at /api/docs/, backed by ``openapi.yaml`` (with docstring fallback)."""
    return DownStreamSwaggerDocs(
        app,
        validate=False,
        swagger_ui_settings=SwaggerUiSettings(path="/api/docs/"),
        info=SwaggerInfo(
            title="DownStream REST API",
            version=__version__,
            description="REST API for DownStream - Modular Movie, TV, and Music Archival Software",
        ),
    )


def build_openapi_spec(routes: Sequence[tuple[str, str, Any, bool]]) -> dict[str, Any]:
    """Build the validated OpenAPI 3.0 specification dict for *routes*."""
    scratch = web.Application()
    sw = swagger_docs(scratch)
    for method, path, handler, _remote in routes:
        getattr(sw, f"add_{method.lower()}")(path, handler)
    return dict(sw.spec)
