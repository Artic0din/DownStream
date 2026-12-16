"""OpenAPI 3.0 specification loader and aiohttp-swagger3 integration backed by ``openapi.yaml``."""

from __future__ import annotations

import functools
from collections import defaultdict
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


def _safe_yaml_load(data: str | bytes) -> Any:
    if hasattr(yaml, "CSafeLoader"):
        return yaml.load(data, Loader=yaml.CSafeLoader)
    return yaml.safe_load(data)


@functools.lru_cache(maxsize=1)
def _load_openapi_document() -> dict[str, Any]:
    raw = _safe_yaml_load(OPENAPI_SPEC_PATH.read_bytes())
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
    return op.copy() if isinstance(op, dict) else None


@functools.cache
def _schema_validator() -> Any:
    # aiohttp-swagger3 compiles the same OpenAPI meta-schema for every application.
    return SwaggerDocs(web.Application(), validate=False).spec_validate


class DownStreamSwaggerDocs(SwaggerDocs):
    """``SwaggerDocs`` that resolves operation specs from ``openapi.yaml`` with docstring fallback."""

    def __init__(
        self,
        app: web.Application,
        *,
        validate: bool = True,
        info: SwaggerInfo | None = None,
        swagger_ui_settings: SwaggerUiSettings | None = None,
        **kwargs: Any,
    ) -> None:
        if validate or kwargs:
            super().__init__(app, validate=validate, info=info, swagger_ui_settings=swagger_ui_settings, **kwargs)
            return

        # Documentation-only apps need neither request handlers nor an eagerly compiled schema.
        self._app = app
        self.validate = False
        self.request_key = "data"
        self.handlers = defaultdict(dict)
        self.spec_validate = lambda spec: _schema_validator()(spec)
        self.spec = {
            "openapi": "3.0.0",
            "info": (info or SwaggerInfo(title="OpenAPI3", version="1.0.0")).to_json(),
            "paths": defaultdict(dict),
        }
        if swagger_ui_settings is not None:
            self._register_ui(swagger_ui_settings)
        app[_SWAGGER_SPECIFICATION] = self.spec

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
            if validate:
                return super()._wrap_handler(method, path, handler, is_method=is_method, validate=True)
            doc = handler.__doc__ or ""
            if "---" not in doc:
                return handler
            method_spec = _safe_yaml_load(doc.rsplit("---", 1)[1])
        if self.spec["paths"].get(normalized_path, {}).get(method) is not None:
            raise Exception(f"{method} {normalized_path} already exists")
        self.spec["paths"][normalized_path][method] = method_spec
        try:
            if validate:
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
    sw.spec_validate(sw.spec)
    return dict(sw.spec)
