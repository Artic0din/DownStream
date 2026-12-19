from types import SimpleNamespace

import pytest

from tests.downloader.remote.sessions import launch_session
from downstream.downloader.core.api import auth_policy, http, key_policy, service_launch, service_options
from downstream.downloader.core.api.errors import APIError
from downstream.downloader.core.config import config
from downstream.downloader.core.remote_protocol import APIErrorCode, Licensor
from downstream.downloader.core.services import Services


@pytest.fixture
def accounts(monkeypatch):
    monkeypatch.setattr(
        config, "credentials", {"EX": {"ca_main": "a:b", "eu_box": "c:d", "shared": "e:f"}, "SINGLE": "u:p"}
    )
    monkeypatch.setattr(
        config,
        "serve",
        {
            "server_accounts": {
                "EX": {"ca_main": "ca", "eu_box": ["gb", "fr", "de"], "shared": "global"},
                "SINGLE": True,
            }
        },
    )
    monkeypatch.setattr(Services, "get_tag", staticmethod(lambda s: s))
    monkeypatch.setattr(Services, "get_tags", staticmethod(lambda: ["EX", "SINGLE"]))
    auth_policy._account_counters.clear()


def test_pool_filters_by_region(accounts):
    assert auth_policy.server_account_pool("EX", "gb") == ["eu_box", "shared"]
    assert auth_policy.server_account_pool("EX", "CA") == ["ca_main", "shared"]
    assert auth_policy.server_account_pool("EX", "jp") == ["shared"]
    assert auth_policy.server_account_pool("SINGLE", None) == [None]
    assert auth_policy.server_account_pool("OTHER", "gb") is None


def test_round_robin_and_empty_pool(accounts):
    assert [auth_policy.next_server_profile("EX", "gb") for _ in range(3)] == ["eu_box", "shared", "eu_box"]
    config.serve["server_accounts"]["EX"].pop("shared")
    with pytest.raises(APIError):
        auth_policy.next_server_profile("EX", "jp")


def test_advertised_regions(accounts):
    assert auth_policy.server_account_regions("EX") == {"regions": ["ca", "de", "fr", "gb"], "global": True}
    assert auth_policy.server_account_regions("SINGLE") == {"regions": [], "global": True}
    assert auth_policy.server_account_regions("OTHER") is None


def test_falsy_or_malformed_spec_is_off(accounts):
    config.serve["server_accounts"]["EX"] = False
    assert auth_policy.server_account_spec("EX") is None
    config.serve["server_accounts"]["EX"] = "ca"
    assert auth_policy.server_account_spec("EX") is None
    assert auth_policy.server_account_regions("EX") is None
    with pytest.raises(ValueError):
        auth_policy.validate_server_accounts()


def test_validate_rejects_unknown_profile(accounts, tmp_path, monkeypatch):
    monkeypatch.setattr(config.directories, "cookies", tmp_path)
    config.serve["server_accounts"]["EX"]["typo"] = "ca"
    with pytest.raises(ValueError, match="typo"):
        auth_policy.validate_server_accounts()
    (tmp_path / "EX").mkdir()
    (tmp_path / "EX" / "typo.txt").write_text("# Netscape HTTP Cookie File\n")
    auth_policy.validate_server_accounts()


def test_single_account_always_same(accounts):
    config.serve["server_accounts"]["EX"].pop("shared")
    assert [auth_policy.next_server_profile("EX", "ca") for _ in range(3)] == ["ca_main"] * 3
    assert auth_policy.next_server_profile("SINGLE", None) is None


def test_per_key_gate(accounts, monkeypatch):
    class Req:
        def __init__(self, key):
            self.headers = {"X-Secret-Key": key}

    monkeypatch.setattr(http, "request_secret_key", lambda r: r.headers["X-Secret-Key"])
    config.serve["users"] = {"k1": {}, "k2": {"server_accounts": True}, "k3": {"server_accounts": ["EX"]}}
    assert auth_policy.server_account_for(auth_policy.request_policy(Req("k1")), "EX") is False
    assert auth_policy.server_account_for(auth_policy.request_policy(Req("k2")), "EX") is True
    assert auth_policy.server_account_for(auth_policy.request_policy(Req("k2")), "OTHER") is False


def test_server_account_ignores_client_credentials(monkeypatch, accounts):
    monkeypatch.setattr(key_policy, "load_service_config", lambda s: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a: None)
    monkeypatch.setattr(Services, "load", staticmethod(lambda s: object()))
    monkeypatch.setattr(service_options, "instantiate_service", lambda *a: SimpleNamespace())
    monkeypatch.setattr(auth_policy, "server_account_cookies", lambda s, p: "server-jar")
    data = {"credentials": {"username": "old", "password": "client"}, "cookies": "AAAA", "cache": {"x": "y"}}
    _, cookies, cred, _ = launch_session("EX", "t", data, "ca_main", server_account=True)
    assert cookies == "server-jar"
    assert cred.username == "a" and cred.password == "b"


def test_validate_rejects_bad_region_values(accounts):
    config.serve["server_accounts"]["EX"]["ca_main"] = ["gb", False]
    with pytest.raises(ValueError, match="quote"):
        auth_policy.validate_server_accounts()
    config.serve["server_accounts"]["EX"]["ca_main"] = "canada"
    with pytest.raises(ValueError):
        auth_policy.validate_server_accounts()


def test_server_cdm_ignores_client_cdm_type(monkeypatch):
    """A server_cdm tier licenses with the server's own device, so the client's CDM type must
    not swap it for a stub of the other DRM system."""
    seen = []
    monkeypatch.setattr(key_policy, "load_service_config", lambda s: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda s, p, t=None, app_config=None: seen.append(t))
    monkeypatch.setattr(Services, "load", staticmethod(lambda s: object()))
    monkeypatch.setattr(service_options, "instantiate_service", lambda *a: SimpleNamespace())
    data = {"cdm_type": "playready"}
    launch_session("OTHER", "t", data, licensor=Licensor.SERVER_CDM)
    launch_session("OTHER", "t", data)
    assert seen == [None, "playready"]


class _LangOptionService:
    def __init__(self, ctx, title, lang):
        self.parent_params = ctx.parent.params
        self.lang = lang


def _lang_option_module():
    import click

    @click.command()
    @click.argument("title")
    @click.option("--lang", type=int, default=None)
    @click.pass_context
    def cli(ctx, **kwargs):
        return _LangOptionService(ctx, **kwargs)

    return type("Module", (), {"cli": cli})


def _create_with_real_ctx(monkeypatch, data):
    monkeypatch.setattr(key_policy, "load_service_config", lambda s: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a: None)
    monkeypatch.setattr(Services, "load", staticmethod(lambda s: _lang_option_module()))
    return launch_session("OTHER", "t", data).service


DL_DEFAULTS = {
    "lang": ["orig"],
    "v_lang": [],
    "a_lang": [],
    "s_lang": ["all"],
    "acodec": [],
    "forced_subs": False,
    "exact_lang": False,
}


def test_nested_dl_params_reach_the_parent_ctx(monkeypatch):
    from downstream.downloader.core.tracks import Audio

    data = {
        "dl_params": {
            "lang": ["es-419", "en"],
            "v_lang": ["ja"],
            "a_lang": ["es-419"],
            "s_lang": ["ko"],
            "acodec": ["EC3", "AAC"],
            "forced_subs": True,
            "exact_lang": True,
        }
    }
    svc = _create_with_real_ctx(monkeypatch, data)
    assert svc.parent_params["lang"] == ["es-419", "en"]
    assert svc.parent_params["v_lang"] == ["ja"]
    assert svc.parent_params["a_lang"] == ["es-419"]
    assert svc.parent_params["s_lang"] == ["ko"]
    assert svc.parent_params["acodec"] == [Audio.Codec.EC3, Audio.Codec.AAC]
    assert svc.parent_params["forced_subs"] is True
    assert svc.parent_params["exact_lang"] is True


def test_a_service_lang_option_never_gets_the_dl_lang(monkeypatch):
    svc = _create_with_real_ctx(monkeypatch, {"dl_params": {"lang": ["en"]}})
    assert svc.lang is None
    assert svc.parent_params["lang"] == ["en"]
    assert "dl_params" in service_options.SESSION_TRANSPORT_KEYS


def test_dl_params_that_are_not_an_object_are_ignored(monkeypatch):
    svc = _create_with_real_ctx(monkeypatch, {"dl_params": "en"})
    selection = {k: svc.parent_params[k] for k in (*DL_DEFAULTS,)}
    assert selection == DL_DEFAULTS


@pytest.mark.parametrize(
    "dl_params", [{"a_lang": {"x": 1}}, {"acodec": ["EC3", "NOPE"]}, {"acodec": [3]}, {"forced_subs": "maybe"}]
)
def test_a_malformed_dl_param_is_refused(monkeypatch, dl_params):
    with pytest.raises(APIError) as exc:
        _create_with_real_ctx(monkeypatch, {"dl_params": dl_params})
    assert exc.value.error_code is APIErrorCode.INVALID_PARAMETERS


def test_profile_reaches_the_parent_ctx_params(monkeypatch):
    monkeypatch.setattr(key_policy, "load_service_config", lambda s: {})
    monkeypatch.setattr(service_launch, "load_full_cdm", lambda *a: None)
    monkeypatch.setattr(Services, "load", staticmethod(lambda s: _lang_option_module()))
    svc = launch_session("OTHER", "t", {}, "work").service
    assert svc.parent_params["profile"] == "work"


def _snapshot_services_registry():
    import sys

    import downstream.services as services_pkg
    from downstream.downloader.core import services as services_mod

    return {
        "SERVICES": list(services_mod.SERVICES),
        "MODULES": dict(services_mod.MODULES),
        "ALIASES": dict(services_mod.ALIASES),
        "LOAD_ERRORS": list(services_mod.LOAD_ERRORS),
        "SHADOWED": list(services_mod.SHADOWED),
        "DIRTY_REPOS": list(services_mod.DIRTY_REPOS),
        "PENDING": set(services_mod.PENDING),
        "PENDING_SINCE": dict(services_mod.PENDING_SINCE),
        "LOADED_COMMITS": dict(services_mod.LOADED_COMMITS),
        "pkg_attrs": set(vars(services_pkg)),
        "service_sys_modules": {k for k in sys.modules if k.startswith("downstream.services.")},
    }


@pytest.mark.parametrize("reloading", [False, True], ids=["startup", "reload"])
def test_boolean_account_names_an_installed_service(tmp_path, monkeypatch, reloading):
    """``TAG: true`` must match a service by tag or alias, in any letter case, like the accounts lookup that uses it."""
    import sys

    import downstream.services as services_pkg
    from downstream.downloader.core import services as services_mod

    init = tmp_path / "services" / "BOOLSVC" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text(
        "from pathlib import Path\nPath(__file__).with_name('ran').touch()\nclass BOOLSVC:\n    ALIASES = ('Bool-Plus',)\n"
    )
    monkeypatch.setattr(services_mod, "SERVICES", [] if reloading else [init])
    monkeypatch.setattr(services_mod, "MODULES", {})
    monkeypatch.setattr(services_mod, "ALIASES", {})
    monkeypatch.setattr(services_mod, "LOAD_ERRORS", [])
    directories = SimpleNamespace(services=[init.parent.parent], cookies=tmp_path / "cookies", data=tmp_path / "data")

    def check(accounts):
        serve = {"server_accounts": accounts}
        cfg = SimpleNamespace(serve=serve, credentials={}, directories=directories)
        metadata = services_mod.CandidateServiceMetadata.for_server_accounts(directories, serve) if reloading else None
        return auth_policy.validate_server_accounts(
            cfg, resolve_candidate_services=reloading, candidate_services=metadata
        )

    for name in ("OLDALIAS", "BOOL", 9):
        with pytest.raises(
            ValueError, match=rf"serve\.server_accounts\.{name}: DownStream has no service with this tag or alias"
        ):
            check({"BOOLSVC": True, name: True})
    for name in ("BOOLSVC", "boolsvc", "Bool-Plus", "BOOL-PLUS"):
        assert check({name: True}) == {name: True}
        if not reloading:
            assert auth_policy.server_account_spec("BOOLSVC", {"server_accounts": {name: True}}) is True
    with pytest.raises(ValueError, match="BOOLSVC: expected true or a mapping"):
        check({"BOOLSVC": False})
    assert (init.parent / "ran").exists() is not reloading  # a reload's check never runs the service
    sys.modules.pop("downstream.services.BOOLSVC", None)
    vars(services_pkg).pop("BOOLSVC", None)


@pytest.mark.parametrize("name", ["BROKENSVC", "Broken-Plus"])
def test_boolean_account_for_a_service_that_fails_to_load_is_accepted_at_startup(tmp_path, monkeypatch, name):
    from downstream.downloader.core import services as services_mod

    init = tmp_path / "services" / "BROKENSVC" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text("import no_such_module\nclass BROKENSVC:\n    ALIASES = ('broken-plus',)\n")
    monkeypatch.setattr(services_mod, "SERVICES", [init])
    monkeypatch.setattr(services_mod, "MODULES", {})
    monkeypatch.setattr(services_mod, "ALIASES", {})
    monkeypatch.setattr(services_mod, "LOAD_ERRORS", [])
    cfg = SimpleNamespace(serve={"server_accounts": {name: True}}, credentials={})
    assert auth_policy.validate_server_accounts(cfg, resolve_candidate_services=False) == {name: True}
    cfg.serve["server_accounts"]["no-such-alias"] = True
    with pytest.raises(ValueError, match="no-such-alias: DownStream has no service"):
        auth_policy.validate_server_accounts(cfg, resolve_candidate_services=False)


def test_boolean_account_under_an_alias_a_failed_reload_did_not_bring_in_is_refused(tmp_path, monkeypatch):
    from downstream.downloader.core import services as services_mod

    init = tmp_path / "services" / "RUNSVC" / "__init__.py"
    init.parent.mkdir(parents=True)
    init.write_text("import no_such_module\nclass RUNSVC:\n    ALIASES = ('new-alias',)\n")
    monkeypatch.setattr(services_mod, "SERVICES", [init])
    monkeypatch.setattr(services_mod.config.directories, "services", [str(init.parent.parent)])
    monkeypatch.setattr(services_mod, "MODULES", {"RUNSVC": object()})
    monkeypatch.setattr(services_mod, "ALIASES", {"RUNSVC": ("old-alias",)})
    monkeypatch.setattr(services_mod, "LOAD_ERRORS", ["RUNSVC: failed to import"])
    cfg = SimpleNamespace(serve={"server_accounts": {"old-alias": True}}, credentials={}, directories=None)
    assert auth_policy.validate_server_accounts(cfg, resolve_candidate_services=False) == {"old-alias": True}
    cfg.serve["server_accounts"] = {"new-alias": True}
    with pytest.raises(ValueError, match="new-alias: DownStream has no service"):
        auth_policy.validate_server_accounts(cfg, resolve_candidate_services=False)


def test_validate_server_accounts_resolves_candidate_service_alias_without_mutating_registry(tmp_path):
    from downstream.downloader.core.api.auth_policy import validate_server_accounts
    from downstream.downloader.core.services import Services

    extra_dir = tmp_path / "extra_services"
    svc_dir = extra_dir / "CANDSVC"
    svc_dir.mkdir(parents=True)
    (svc_dir / "__init__.py").write_text(
        "class CANDSVC:\n    ALIASES = ('candalias', 'Cand-Plus')\n",
        encoding="utf-8",
    )
    cookies_dir = tmp_path / "cookies"
    (cookies_dir / "CANDSVC").mkdir(parents=True)
    (cookies_dir / "CANDSVC" / "cookie_prof.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    before = _snapshot_services_registry()
    candidate_cfg = SimpleNamespace(
        serve={
            "server_accounts": {
                "candalias": {"us_main": "us", "cookie_prof": "au"},
                "CAND-PLUS": {"us_main": "global"},
            }
        },
        credentials={"CANDSVC": {"us_main": "user:pass"}},
        directories=SimpleNamespace(services=[extra_dir], cookies=cookies_dir, data=tmp_path / "data"),
    )

    result = validate_server_accounts(candidate_cfg)
    assert result == candidate_cfg.serve["server_accounts"]
    assert _snapshot_services_registry() == before

    # Failing validation resolves the canonical tag for error reporting and never mutates live registry.
    bad_cfg = SimpleNamespace(
        serve={"server_accounts": {"candalias": {"ghost": "us"}}},
        credentials={"CANDSVC": {"us_main": "user:pass"}},
        directories=SimpleNamespace(services=[extra_dir], cookies=cookies_dir, data=tmp_path / "data"),
    )
    with pytest.raises(ValueError, match=r"credentials\.CANDSVC"):
        validate_server_accounts(bad_cfg)
    assert _snapshot_services_registry() == before
    assert "CANDSVC" not in Services.get_tags()
    assert Services.get_tag("candalias") == "candalias"


def test_validate_server_accounts_candidate_alias_precedence_reexport_and_broken_sibling(tmp_path, monkeypatch):
    from downstream.downloader.core import service_repo
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.auth_policy import validate_server_accounts

    # 1. Higher-priority candidate dir shadows a lower-priority dir and updates aliases;
    #    a real tag beats another service's alias; broken siblings are skipped safely.
    high_dir = tmp_path / "high"
    low_dir = tmp_path / "low"
    for d in (high_dir, low_dir):
        d.mkdir()

    (low_dir / "SVCA").mkdir()
    (low_dir / "SVCA" / "__init__.py").write_text(
        "class SVCA:\n    ALIASES = ('old_a', 'SVCB')\n",
        encoding="utf-8",
    )
    (high_dir / "SVCA").mkdir()
    (high_dir / "SVCA" / "__init__.py").write_text(
        "EXTRA = ('new_a',)\n"
        "class _Base:\n"
        "    ALIASES: tuple[str, ...] = ('base_a',) + EXTRA\n"
        "class SVCA(_Base):\n"
        "    pass\n",
        encoding="utf-8",
    )
    (low_dir / "SVCB").mkdir()
    (low_dir / "SVCB" / "__init__.py").write_text("class SVCB:\n    ALIASES = ()\n", encoding="utf-8")

    # Re-exported service class from sibling module inside the same service package.
    (high_dir / "REEXP").mkdir()
    (high_dir / "REEXP" / "impl.py").write_text(
        "class ReexpImpl:\n    ALIASES = ('reexp_alias',)\n",
        encoding="utf-8",
    )
    (high_dir / "REEXP" / "__init__.py").write_text(
        "from .impl import ReexpImpl as REEXP\n",
        encoding="utf-8",
    )

    # Broken sibling services (syntax error and sys.exit) must not break validation or pollute LOAD_ERRORS.
    (high_dir / "BROKEN_SYNTAX").mkdir()
    (high_dir / "BROKEN_SYNTAX" / "__init__.py").write_text("def oops(:\n", encoding="utf-8")
    (high_dir / "BROKEN_EXIT").mkdir()
    (high_dir / "BROKEN_EXIT" / "__init__.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")

    # Pre-cloned git repo spec under candidate repos_base resolves without invoking git.
    repo_spec = "https://github.com/example/cand-services.git"
    _, _, repo_slug = service_repo.parse_spec(repo_spec)
    repo_clone = high_dir / "_repos" / repo_slug
    (repo_clone / "REPOSVC").mkdir(parents=True)
    (repo_clone / "REPOSVC" / "__init__.py").write_text(
        "class REPOSVC:\n    ALIASES = ('repo_alias',)\n",
        encoding="utf-8",
    )

    # Also test a service present in live registry but absent from candidate directories.services.
    monkeypatch.setattr(services_mod, "SERVICES", [*services_mod.SERVICES, tmp_path / "LIVEONLY" / "__init__.py"])
    monkeypatch.setattr(services_mod, "ALIASES", {**services_mod.ALIASES, "LIVEONLY": ("live_alias",)})

    before = _snapshot_services_registry()
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir()
    candidate_dirs = SimpleNamespace(
        services=[high_dir, repo_spec, low_dir], cookies=cookies_dir, data=tmp_path / "data"
    )

    valid_cfg = SimpleNamespace(
        serve={
            "server_accounts": {
                "new_a": {"p1": "us"},
                "base_a": {"p1": "gb"},
                "svcb": {"pb": "au"},
                "reexp_alias": {"pr": "ca"},
                "repo_alias": {"pg": "de"},
            }
        },
        credentials={
            "SVCA": {"p1": "u:p"},
            "SVCB": {"pb": "u:p"},
            "REEXP": {"pr": "u:p"},
            "REPOSVC": {"pg": "u:p"},
        },
        directories=candidate_dirs,
    )
    validate_server_accounts(valid_cfg)
    assert _snapshot_services_registry() == before

    # Shadowed lower-priority alias 'old_a' no longer resolves to SVCA.
    shadowed_cfg = SimpleNamespace(
        serve={"server_accounts": {"old_a": {"p1": "us"}}},
        credentials={"SVCA": {"p1": "u:p"}},
        directories=candidate_dirs,
    )
    with pytest.raises(ValueError, match=r"old_a"):
        validate_server_accounts(shadowed_cfg)

    # Removed live-only service alias must NOT resolve against candidate directories.services.
    removed_cfg = SimpleNamespace(
        serve={"server_accounts": {"live_alias": {"p1": "us"}}},
        credentials={"LIVEONLY": {"p1": "u:p"}},
        directories=candidate_dirs,
    )
    with pytest.raises(ValueError, match=r"live_alias"):
        validate_server_accounts(removed_cfg)
    assert _snapshot_services_registry() == before


def test_validate_server_accounts_ast_order_empty_base_loaded_local_and_symlink_loop(tmp_path, monkeypatch):
    from pathlib import Path

    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.auth_policy import validate_server_accounts
    from downstream.downloader.core.server_runtime import prepare_serve_config

    svc_dir = tmp_path / "svcs"
    svc_dir.mkdir()
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir()

    # 1. Module constant rebound after class definition: only the pre-class value applies.
    (svc_dir / "REBIND").mkdir()
    (svc_dir / "REBIND" / "__init__.py").write_text(
        "X = ('before_alias',)\nclass REBIND:\n    ALIASES = X\nX = ('after_alias',)\n",
        encoding="utf-8",
    )

    # 2. First base explicitly defines empty ALIASES = (), shadowing second base's ALIASES.
    (svc_dir / "EMPTYBASE").mkdir()
    (svc_dir / "EMPTYBASE" / "__init__.py").write_text(
        "class BaseEmpty:\n    ALIASES = ()\n"
        "class BaseSecond:\n    ALIASES = ('blocked_alias',)\n"
        "class EMPTYBASE(BaseEmpty, BaseSecond):\n    pass\n",
        encoding="utf-8",
    )

    # 3. Already-loaded local plugin edited in place stays validated against its loaded class.
    (svc_dir / "LOADED").mkdir()
    loaded_init = svc_dir / "LOADED" / "__init__.py"
    loaded_init.write_text("class LOADED:\n    ALIASES = ('disk_only_alias',)\n", encoding="utf-8")
    monkeypatch.setattr(services_mod, "SERVICES", [*services_mod.SERVICES, loaded_init])
    monkeypatch.setattr(services_mod, "MODULES", {**services_mod.MODULES, "LOADED": object()})
    monkeypatch.setattr(services_mod, "ALIASES", {**services_mod.ALIASES, "LOADED": ("loaded_alias",)})

    # 4. Symlink loop RuntimeError (Python 3.11 behavior) on one service does not abort scanning others.
    (svc_dir / "ALOOP").mkdir()
    loop_init = svc_dir / "ALOOP" / "__init__.py"
    loop_init.write_text("from .loop import ALOOP\n", encoding="utf-8")
    real_resolve = Path.resolve

    def _resolve_with_loop(self, strict=False):
        if self.name == "loop.py":
            raise RuntimeError("Symlink loop from loop.py")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _resolve_with_loop)

    dirs = SimpleNamespace(services=[svc_dir], cookies=cookies_dir, data=tmp_path / "data")
    validate_server_accounts(
        SimpleNamespace(
            serve={"server_accounts": {"before_alias": {"p1": "us"}, "loaded_alias": {"p2": "gb"}}},
            credentials={"REBIND": {"p1": "u:p"}, "LOADED": {"p2": "u:p"}},
            directories=dirs,
        )
    )

    for rejected_alias, cred_tag in (
        ("after_alias", "REBIND"),
        ("blocked_alias", "EMPTYBASE"),
        ("disk_only_alias", "LOADED"),
    ):
        with pytest.raises(ValueError, match=rejected_alias):
            validate_server_accounts(
                SimpleNamespace(
                    serve={"server_accounts": {rejected_alias: {"p1": "us"}}},
                    credentials={cred_tag: {"p1": "u:p"}},
                    directories=dirs,
                )
            )

    # 5. Conditional ALIASES override in class body and diamond multiple inheritance are treated as unresolved.
    (svc_dir / "CONDCLS").mkdir()
    (svc_dir / "CONDCLS" / "__init__.py").write_text(
        "class CONDCLS:\n    ALIASES = ('stale_cond',)\n    if True:\n        ALIASES = ('real_cond',)\n",
        encoding="utf-8",
    )
    (svc_dir / "DIAMOND").mkdir()
    (svc_dir / "DIAMOND" / "__init__.py").write_text(
        "class Root:\n    ALIASES = ('root_alias',)\n"
        "class Left(Root):\n    pass\n"
        "class Right(Root):\n    ALIASES = ('right_alias',)\n"
        "class DIAMOND(Left, Right):\n    pass\n",
        encoding="utf-8",
    )
    for unproven_alias, cred_tag in (("stale_cond", "CONDCLS"), ("root_alias", "DIAMOND")):
        with pytest.raises(ValueError, match=unproven_alias):
            validate_server_accounts(
                SimpleNamespace(
                    serve={"server_accounts": {unproven_alias: {"p1": "us"}}},
                    credentials={cred_tag: {"p1": "u:p"}},
                    directories=dirs,
                )
            )

    # 6. Switching an already-loaded service to a symlinked services dir triggers reload, so candidate source wins.
    symlink_root = tmp_path / "svcs_link"
    symlink_root.symlink_to(svc_dir)
    validate_server_accounts(
        SimpleNamespace(
            serve={"server_accounts": {"disk_only_alias": {"p2": "gb"}}},
            credentials={"LOADED": {"p2": "u:p"}},
            directories=SimpleNamespace(services=[symlink_root], cookies=cookies_dir, data=tmp_path / "data"),
        )
    )

    # 7. Flat first mixin without ALIASES falls through to second mixin; ALIASES += preserves class_env binding;
    #    unchanged failed plugin in LOAD_ERRORS does not steal a working plugin's alias.
    (svc_dir / "MIXINOK").mkdir()
    (svc_dir / "MIXINOK" / "__init__.py").write_text(
        "class EmptyMixin:\n    pass\n"
        "class AliasMixin:\n    ALIASES = ('mixin_alias',)\n"
        "class MIXINOK(EmptyMixin, AliasMixin):\n    pass\n",
        encoding="utf-8",
    )
    (svc_dir / "AUGCHAIN").mkdir()
    (svc_dir / "AUGCHAIN" / "__init__.py").write_text(
        "class AUGCHAIN:\n    ALIASES = ('aug1',)\n    ALIASES += ('aug2',)\n    ALIASES = (*ALIASES, 'aug3')\n",
        encoding="utf-8",
    )
    (svc_dir / "AAFAILED").mkdir()
    failed_init = svc_dir / "AAFAILED" / "__init__.py"
    failed_init.write_text("class AAFAILED:\n    ALIASES = ('shared_alias',)\n", encoding="utf-8")
    (svc_dir / "ZZGOOD").mkdir()
    (svc_dir / "ZZGOOD" / "__init__.py").write_text(
        "class ZZGOOD:\n    ALIASES = ('shared_alias',)\n", encoding="utf-8"
    )
    monkeypatch.setattr(services_mod, "SERVICES", [*services_mod.SERVICES, failed_init])
    monkeypatch.setattr(services_mod, "LOAD_ERRORS", [*services_mod.LOAD_ERRORS, "AAFAILED: failed to import - boom"])

    precomputed = services_mod.CandidateServiceMetadata.for_server_accounts(
        dirs,
        {
            "server_accounts": {
                "mixin_alias": {"p1": "us"},
                "aug3": {"p2": "us"},
                "shared_alias": {"p3": "us"},
            }
        },
    )
    assert precomputed is not None
    validate_server_accounts(
        SimpleNamespace(
            serve={
                "server_accounts": {
                    "mixin_alias": {"p1": "us"},
                    "aug3": {"p2": "us"},
                    "shared_alias": {"p3": "us"},
                }
            },
            credentials={"MIXINOK": {"p1": "u:p"}, "AUGCHAIN": {"p2": "u:p"}, "ZZGOOD": {"p3": "u:p"}},
            directories=dirs,
        ),
        candidate_services=precomputed,
    )

    # 8. Preserve Service's empty ALIASES before later mixins; invalidate module constants rebound inside
    #    compound statements; fall back to an existing live git clone when adding the first local services dir.
    from downstream.downloader.core import service_repo

    (svc_dir / "SVCFIRST").mkdir()
    (svc_dir / "SVCFIRST" / "__init__.py").write_text(
        "from downstream.downloader.core.service import Service\n"
        "class AliasMixin:\n    ALIASES = ('blocked_by_service',)\n"
        "class SVCFIRST(Service, AliasMixin):\n    pass\n",
        encoding="utf-8",
    )
    (svc_dir / "MIXINFIRST").mkdir()
    (svc_dir / "MIXINFIRST" / "__init__.py").write_text(
        "from downstream.downloader.core.service import Service\n"
        "class AliasMixin:\n    ALIASES = ('allowed_before_service',)\n"
        "class MIXINFIRST(AliasMixin, Service):\n    pass\n",
        encoding="utf-8",
    )
    (svc_dir / "MODCOND").mkdir()
    (svc_dir / "MODCOND" / "__init__.py").write_text(
        "NAMES = ('stale_mod_alias',)\n"
        "if True:\n    NAMES = ('real_mod_alias',)\n"
        "class MODCOND:\n    ALIASES = NAMES\n",
        encoding="utf-8",
    )
    validate_server_accounts(
        SimpleNamespace(
            serve={"server_accounts": {"allowed_before_service": {"p1": "us"}}},
            credentials={"MIXINFIRST": {"p1": "u:p"}},
            directories=dirs,
        )
    )
    for rejected_alias, cred_tag in (
        ("blocked_by_service", "SVCFIRST"),
        ("stale_mod_alias", "MODCOND"),
    ):
        with pytest.raises(ValueError, match=rejected_alias):
            validate_server_accounts(
                SimpleNamespace(
                    serve={"server_accounts": {rejected_alias: {"p1": "us"}}},
                    credentials={cred_tag: {"p1": "u:p"}},
                    directories=dirs,
                )
            )

    reloc_spec = "https://github.com/example/relocated-plugins.git"
    _, _, reloc_slug = service_repo.parse_spec(reloc_spec)
    old_data_dir = tmp_path / "old_data"
    old_clone = old_data_dir / "services_repos" / reloc_slug
    (old_clone / "STREAMER").mkdir(parents=True)
    (old_clone / "STREAMER" / "__init__.py").write_text(
        "class STREAMER:\n    ALIASES = ('stream',)\n", encoding="utf-8"
    )
    monkeypatch.setattr(config.directories, "services", [reloc_spec])
    monkeypatch.setattr(config.directories, "data", old_data_dir)
    first_local_dir = tmp_path / "first_local_services"
    first_local_dir.mkdir()
    validate_server_accounts(
        SimpleNamespace(
            serve={"server_accounts": {"stream": {"p1": "us"}}},
            credentials={"STREAMER": {"p1": "u:p"}},
            directories=SimpleNamespace(
                services=[first_local_dir, reloc_spec],
                cookies=cookies_dir,
                data=old_data_dir,
            ),
        )
    )

    # 9. Package __init__.py takes precedence over sibling module .py on relative re-exports.
    (svc_dir / "PKGWINS").mkdir()
    (svc_dir / "PKGWINS" / "impl.py").write_text("class PKGWINS:\n    ALIASES = ('module_alias',)\n", encoding="utf-8")
    (svc_dir / "PKGWINS" / "impl").mkdir()
    (svc_dir / "PKGWINS" / "impl" / "__init__.py").write_text(
        "class PKGWINS:\n    ALIASES = ('pkg_alias',)\n", encoding="utf-8"
    )
    (svc_dir / "PKGWINS" / "__init__.py").write_text("from .impl import PKGWINS\n", encoding="utf-8")
    validate_server_accounts(
        SimpleNamespace(
            serve={"server_accounts": {"pkg_alias": {"p1": "us"}}},
            credentials={"PKGWINS": {"p1": "u:p"}},
            directories=dirs,
        )
    )
    with pytest.raises(ValueError, match="module_alias"):
        validate_server_accounts(
            SimpleNamespace(
                serve={"server_accounts": {"module_alias": {"p1": "us"}}},
                credentials={"PKGWINS": {"p1": "u:p"}},
                directories=dirs,
            )
        )

    # 10. Loaded git-backed service whose HEAD changed reloads, so disk ALIASES win over stale live ALIASES.
    git_root = tmp_path / "git_svcs"
    (git_root / ".git").mkdir(parents=True)
    git_init = git_root / "GITSVC" / "__init__.py"
    git_init.parent.mkdir(parents=True)
    git_init.write_text("class GITSVC:\n    ALIASES = ('new_git_alias',)\n", encoding="utf-8")
    monkeypatch.setattr(services_mod, "SERVICES", [*services_mod.SERVICES, git_init])
    monkeypatch.setattr(services_mod, "MODULES", {**services_mod.MODULES, "GITSVC": object()})
    monkeypatch.setattr(services_mod, "ALIASES", {**services_mod.ALIASES, "GITSVC": ("old_git_alias",)})
    monkeypatch.setattr(services_mod, "LOADED_COMMITS", {**services_mod.LOADED_COMMITS, "GITSVC": "old-sha"})
    monkeypatch.setattr(services_mod, "head", lambda dest: "new-sha" if dest == git_root else None)
    git_dirs = SimpleNamespace(services=[git_root], cookies=cookies_dir, data=tmp_path / "data")
    validate_server_accounts(
        SimpleNamespace(
            serve={"server_accounts": {"new_git_alias": {"p1": "us"}}},
            credentials={"GITSVC": {"p1": "u:p"}},
            directories=git_dirs,
        )
    )
    with pytest.raises(ValueError, match="old_git_alias"):
        validate_server_accounts(
            SimpleNamespace(
                serve={"server_accounts": {"old_git_alias": {"p1": "us"}}},
                credentials={"GITSVC": {"p1": "u:p"}},
                directories=git_dirs,
            )
        )

    # 11. Startup prepare_serve_config defaults to live Services.get_tag (e.g. compiled/dynamic plugins).
    monkeypatch.setattr(services_mod.Services, "get_tag", staticmethod(lambda s: "COMPILED" if s == "comp" else s))
    startup_cfg = SimpleNamespace(
        serve={"server_accounts": {"comp": {"p1": "us"}}},
        credentials={"COMPILED": {"p1": "u:p"}},
        directories=SimpleNamespace(
            wvds=tmp_path / "wvds",
            prds=tmp_path / "prds",
            cookies=cookies_dir,
            services=[svc_dir],
            data=tmp_path / "data",
        ),
    )
    prepared = prepare_serve_config(dict(startup_cfg.serve), app_config=startup_cfg, validate=True)
    assert prepared.server_accounts == {"comp": {"p1": "us"}}


@pytest.mark.parametrize("account", [{"p1": "us"}, True], ids=["profiles", "boolean"])
def test_validate_server_accounts_resolves_alias_from_staged_uncloned_repo(tmp_path, account):
    from downstream.downloader.core import service_repo
    from downstream.downloader.core import services as services_mod
    from downstream.downloader.core.api.auth_policy import validate_server_accounts

    spec = "https://github.com/example/brand-new-services.git"
    _, _, slug = service_repo.parse_spec(spec)
    staged = tmp_path / "data" / "services_repos" / ".staging-x" / slug
    (staged / "NEWSVC").mkdir(parents=True)
    (staged / "NEWSVC" / "__init__.py").write_text("class NEWSVC:\n    ALIASES = ('fresh',)\n", encoding="utf-8")
    directories = SimpleNamespace(services=[spec], cookies=tmp_path / "cookies", data=tmp_path / "data")
    serve = {"server_accounts": {"fresh": account}}
    cfg = SimpleNamespace(serve=serve, credentials={"NEWSVC": {"p1": "u:p"}}, directories=directories)
    before = _snapshot_services_registry()

    # Without the staged clone, the uncloned spec has no services and the alias is unknown.
    assert services_mod.discover_candidate_service_paths([spec], data_dir=directories.data) == []
    with pytest.raises(ValueError, match="fresh"):
        validate_server_accounts(
            cfg, candidate_services=services_mod.CandidateServiceMetadata.for_server_accounts(directories, serve)
        )

    overrides = {slug: staged}
    assert services_mod.discover_candidate_service_paths([spec], data_dir=directories.data, staged=overrides) == [
        staged / "NEWSVC" / "__init__.py"
    ]
    metadata = services_mod.CandidateServiceMetadata.for_server_accounts(directories, serve, staged=overrides)
    assert validate_server_accounts(cfg, candidate_services=metadata) == serve["server_accounts"]
    assert _snapshot_services_registry() == before
    assert not (tmp_path / "data" / "services_repos" / slug).exists()


def test_staged_clone_stands_in_for_its_stale_live_clone(tmp_path):
    from downstream.downloader.core import service_repo
    from downstream.downloader.core import services as services_mod

    spec = "https://github.com/example/stale-services.git"
    _, _, slug = service_repo.parse_spec(spec)
    repos = tmp_path / "data" / "services_repos"
    staged = repos / ".staging-x" / slug
    for root, alias in ((repos / slug, "stale"), (staged, "fresh")):
        (root / "NEWSVC").mkdir(parents=True)
        (root / "NEWSVC" / "__init__.py").write_text(f"class NEWSVC:\n    ALIASES = ('{alias}',)\n", encoding="utf-8")
    directories = SimpleNamespace(services=[spec], data=tmp_path / "data")

    assert services_mod.discover_candidate_service_paths([spec], data_dir=directories.data, staged={slug: staged}) == [
        staged / "NEWSVC" / "__init__.py"
    ]
    metadata = services_mod.CandidateServiceMetadata.from_directories(directories, staged={slug: staged})
    assert metadata.get_tag("fresh") == "NEWSVC"
    assert metadata.get_tag("stale") == "stale"
