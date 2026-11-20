"""Verification tests for the Phase 3 (#4) Pure Python runtime spike."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from spike_helpers import (
    evict_adapter,
    hot_reload_adapter,
    load_adapter_module,
    update_yaml_preserving,
)

REPRESENTATIVE_UNSHACKLE_YAML = """\
# unshackle configuration (sanitized representative fixture, no credentials)
tag: "NOGRP"

# --- Output filename & folder templates ---
output_template:
  movies: "{title}.{year?}.{quality}.{source}.WEB-DL.{video}-{tag}"
  series: "{title}.{year?}.{season_episode}.{quality}.{source}.WEB-DL.{video}-{tag}"

# --- DRM / CDM ---
cdm:
  default: WVD_1

key_vaults:
  - type: SQLite
    name: Local
    path: key_store.db

dl:
  workers: 8  # concurrent segment workers
  lang: "no"  # quoted Norwegian ISO tag must remain a string

services:
  AUBC:
    device: android-tablet  # public device profile
"""


def _molt_dir() -> Path | None:
    env = os.environ.get("DOWNSTREAM_MOLT_DIR")
    if not env:
        return None
    path = Path(env)
    return path if (path / "AUBC" / "__init__.py").is_file() else None


def _has_unshackle() -> bool:
    try:
        import click  # noqa: F401
        import unshackle.core.service  # noqa: F401
    except ImportError:
        return False
    return True


def test_yaml_roundtrip_preserves_comments_order_quotes_symlinks_and_rejects_invalid(tmp_path: Path) -> None:
    real_cfg = tmp_path / "real-unshackle.yaml"
    real_cfg.write_text(REPRESENTATIVE_UNSHACKLE_YAML, encoding="utf-8")
    link_cfg = tmp_path / "unshackle.yaml"
    link_cfg.symlink_to(real_cfg)

    update_yaml_preserving(link_cfg, {"tag": "DSGRP", "dl": {"workers": 12}})
    assert link_cfg.is_symlink()
    after = real_cfg.read_text(encoding="utf-8")

    for comment in (
        "# unshackle configuration (sanitized representative fixture, no credentials)",
        "# --- Output filename & folder templates ---",
        "# --- DRM / CDM ---",
        "# concurrent segment workers",
        "# quoted Norwegian ISO tag must remain a string",
        "# public device profile",
    ):
        assert comment in after

    parsed = YAML(typ="rt").load(after)
    assert list(parsed.keys()) == ["tag", "output_template", "cdm", "key_vaults", "dl", "services"]
    assert parsed["tag"] == "DSGRP"
    assert parsed["dl"]["workers"] == 12
    assert 'lang: "no"' in after
    assert parsed["dl"]["lang"] == "no" and isinstance(parsed["dl"]["lang"], str)
    assert parsed["services"]["AUBC"]["device"] == "android-tablet"

    # Invalid typed value fails visibly and leaves the file untouched.
    with pytest.raises(ValueError, match="dl.workers must be a positive integer"):
        update_yaml_preserving(link_cfg, {"dl": {"workers": "bad"}})
    assert real_cfg.read_text(encoding="utf-8") == after

    # Custom schema validator rejects invalid fields before writing.
    def reject_empty_tag(doc: dict[str, object]) -> None:
        if not doc.get("tag"):
            raise ValueError("tag must be non-empty")

    with pytest.raises(ValueError, match="tag must be non-empty"):
        update_yaml_preserving(link_cfg, {"tag": ""}, validator=reject_empty_tag)
    assert real_cfg.read_text(encoding="utf-8") == after

    # Invalid YAML syntax fails visibly and leaves the file untouched.
    broken = tmp_path / "broken.yaml"
    broken_raw = "tag: OK\noutput_template:\n  movies: [unterminated\n"
    broken.write_text(broken_raw, encoding="utf-8")
    with pytest.raises(YAMLError):
        update_yaml_preserving(broken, {"tag": "NEW"})
    assert broken.read_text(encoding="utf-8") == broken_raw


def test_same_pid_hot_reload_defeats_mtime_cache_trap_and_reloads_shared_helpers(tmp_path: Path) -> None:
    pid_before = os.getpid()
    shared_py = tmp_path / "spike_shared_util.py"
    pkg = tmp_path / "FAKE_ADAPTER"
    pkg.mkdir()
    init_py = pkg / "__init__.py"
    helper_py = pkg / "helper.py"
    (pkg / "config.yaml").write_text("device: v1-device\n", encoding="utf-8")

    shared_v1 = 'SHARED_VER = "v1"\n'
    shared_v2 = 'SHARED_VER = "v2"\n'
    helper_v1 = 'HELPER_VER = "v1"\n'
    helper_v2 = 'HELPER_VER = "v2"\n'
    init_v1 = (
        "from FAKE_ADAPTER.helper import HELPER_VER\n"
        "from spike_shared_util import SHARED_VER\n"
        'INIT_VER = "v1"\n'
        'def describe(): return f"{INIT_VER}:{HELPER_VER}:{SHARED_VER}"\n'
    )
    init_v2 = (
        "from FAKE_ADAPTER.helper import HELPER_VER\n"
        "from spike_shared_util import SHARED_VER\n"
        'INIT_VER = "v2"\n'
        'def describe(): return f"{INIT_VER}:{HELPER_VER}:{SHARED_VER}"\n'
    )
    assert len(shared_v1) == len(shared_v2)
    assert len(helper_v1) == len(helper_v2)
    assert len(init_v1) == len(init_v2)

    shared_py.write_text(shared_v1, encoding="utf-8")
    helper_py.write_text(helper_v1, encoding="utf-8")
    init_py.write_text(init_v1, encoding="utf-8")

    other_root = tmp_path / "other_services"
    (other_root / "FAKE_ADAPTER").mkdir(parents=True)
    (other_root / "FAKE_ADAPTER" / "__init__.py").write_text('INIT_VER = "other"\n', encoding="utf-8")

    try:
        mod1, cfg1 = hot_reload_adapter(tmp_path, "FAKE_ADAPTER")
        assert mod1.describe() == "v1:v1:v1"
        assert cfg1["device"] == "v1-device"

        # Loading the same tag from a second directory without eviction must fail loudly.
        with pytest.raises(RuntimeError, match="already loaded"):
            load_adapter_module(other_root, "FAKE_ADAPTER")

        # Force exact same mtime + exact same byte length to deterministically exercise
        # CPython's 1-second .pyc cache trap across __init__.py, submodule, and root helper.
        shared_st = shared_py.stat()
        helper_st = helper_py.stat()
        init_st = init_py.stat()

        shared_py.write_text(shared_v2, encoding="utf-8")
        helper_py.write_text(helper_v2, encoding="utf-8")
        init_py.write_text(init_v2, encoding="utf-8")
        os.utime(shared_py, ns=(shared_st.st_atime_ns, shared_st.st_mtime_ns))
        os.utime(helper_py, ns=(helper_st.st_atime_ns, helper_st.st_mtime_ns))
        os.utime(init_py, ns=(init_st.st_atime_ns, init_st.st_mtime_ns))
        (pkg / "config.yaml").write_text("device: v2-device\n", encoding="utf-8")

        mod2, cfg2 = hot_reload_adapter(tmp_path, "FAKE_ADAPTER")
        assert mod2 is not mod1
        assert mod2.describe() == "v2:v2:v2"
        assert cfg2["device"] == "v2-device"
        assert os.getpid() == pid_before
    finally:
        evict_adapter(tmp_path, "FAKE_ADAPTER", remove_path=True)
        sys.modules.pop("spike_shared_util", None)


@pytest.mark.skipif(
    not _has_unshackle() or _molt_dir() is None, reason="Requires unshackle and DOWNSTREAM_MOLT_DIR"
)
def test_unmodified_molt_adapters_signin_licence_hot_reload_and_real_yaml(tmp_path: Path) -> None:
    import click
    import unshackle.core.service

    molt_dir = _molt_dir()
    assert molt_dir is not None

    # 1. Round-trip a copy of the real upstream unshackle-example.yaml preserving all comments & key order.
    upstream_yaml = Path(unshackle.core.service.__file__).resolve().parents[1] / "unshackle-example.yaml"
    assert upstream_yaml.is_file()
    real_copy = tmp_path / "unshackle-example.yaml"
    shutil.copy(upstream_yaml, real_copy)
    before_comments = [
        line for line in real_copy.read_text(encoding="utf-8").splitlines() if line.lstrip().startswith("#")
    ]
    before_keys = list(YAML(typ="rt").load(real_copy.read_text(encoding="utf-8")).keys())

    update_yaml_preserving(real_copy, {"tag": "DSGRP", "cdm": {"default": "WVD_2"}})
    after_real = real_copy.read_text(encoding="utf-8")
    for comment_line in before_comments:
        assert comment_line in after_real
    parsed_real = YAML(typ="rt").load(after_real)
    assert list(parsed_real.keys()) == before_keys
    assert parsed_real["tag"] == "DSGRP"
    assert parsed_real["cdm"]["default"] == "WVD_2"

    # 2. Load unmodified AUBC and exercise real wait_for_approval + sign-in observation + 0600 session write.
    try:
        aubc_mod, aubc_cfg = load_adapter_module(molt_dir, "AUBC")
        aubc_cls = aubc_mod.AUBC
        session_file = tmp_path / "aubc-session.json"
        ctx = click.Context(aubc_cls.cli)
        ctx.obj = SimpleNamespace(
            config={**aubc_cfg, "session_file": str(session_file), "profile_api_key": "synthetic-key"},
            cdm=None,
            proxy_providers=[],
            profile="default",
        )
        svc = aubc_cls(ctx, "https://iview.abc.net.au/show/bluey/series/1/video/CH1702Q005S00")

        states: list[str] = []
        orig_obs = svc.observe_authentication
        svc.observe_authentication = lambda obs: (states.append(str(obs.state.value)), orig_obs(obs))[1]
        input_bridge = MagicMock(can_prompt=True)
        svc._input_bridge = input_bridge

        fake_pairing = MagicMock()
        fake_pairing.check.return_value = None
        fake_pairing.approval_url = "https://iview.abc.net.au/activate"
        fake_pairing.code = "TEST-1234"
        fake_pairing.expires_in = 60
        fake_pairing.poll.side_effect = [None, SimpleNamespace(uid="synthetic-uid")]

        with (
            patch.object(svc, "_device_pairing", return_value=fake_pairing),
            patch("unshackle.core.service.time.sleep", return_value=None),
        ):
            svc.authenticate()

        assert session_file.exists()
        assert oct(session_file.stat().st_mode)[-3:] == "600"
        assert "ready" in states and "authenticated" in states
        assert fake_pairing.poll.call_count == 2
        assert input_bridge.ensure_active.call_count >= 2
        assert input_bridge.set_approval.call_count == 2
        first_notice = input_bridge.set_approval.call_args_list[0].args[0]
        assert first_notice is not None and "TEST-1234" in str(first_notice.message)
        assert input_bridge.set_approval.call_args_list[1].args[0] is None

        # 3. Load unmodified SEVEN and exercise Widevine licence request & response contract (synthetic).
        seven_mod, seven_cfg = load_adapter_module(molt_dir, "SEVEN")
        seven_cls = seven_mod.SEVEN
        seven_ctx = click.Context(seven_cls.cli)
        seven_ctx.obj = SimpleNamespace(config=seven_cfg, cdm=None, proxy_providers=[], profile="default")
        seven_svc = seven_cls(seven_ctx, "https://7plus.com.au/test-show")
        seven_svc._widevine_license_url = "https://license.example.invalid/wv"
        fake_resp = SimpleNamespace(status_code=200, content=b"\x08\x01SYNTHETIC-LICENSE")
        with patch.object(seven_svc.session, "post", return_value=fake_resp) as mock_post:
            licence = seven_svc.get_widevine_license(
                challenge=b"\x08\x04SYNTHETIC-CHALLENGE",
                title=SimpleNamespace(id="t1"),
                track=SimpleNamespace(id="v1"),
            )
        assert licence == b"\x08\x01SYNTHETIC-LICENSE"
        mock_post.assert_called_once_with(
            "https://license.example.invalid/wv",
            data=b"\x08\x04SYNTHETIC-CHALLENGE",
            headers={"Content-Type": "application/octet-stream"},
        )
    finally:
        evict_adapter(molt_dir, "AUBC")
        evict_adapter(molt_dir, "SEVEN", remove_path=True)
        for shared_mod in ("session_files", "retry_log_filter"):
            sys.modules.pop(shared_mod, None)

    # 4. Same-PID hot reload on a temporary copy of real AUBC (__init__.py + pairing.py).
    reload_root = tmp_path / "reload_services"
    reload_root.mkdir()
    shutil.copy(molt_dir / "session_files.py", reload_root / "session_files.py")
    shutil.copy(molt_dir / "retry_log_filter.py", reload_root / "retry_log_filter.py")
    shutil.copytree(molt_dir / "AUBC", reload_root / "AUBC")
    init_py = reload_root / "AUBC" / "__init__.py"
    pairing_py = reload_root / "AUBC" / "pairing.py"
    src = init_py.read_text(encoding="utf-8")
    psrc = pairing_py.read_text(encoding="utf-8")
    init_py.write_text(src + '\nSPIKE_VER = "v1"\n', encoding="utf-8")
    pairing_py.write_text(psrc + '\nPAIR_VER = "v1"\n', encoding="utf-8")

    try:
        pid = os.getpid()
        m1, _ = hot_reload_adapter(reload_root, "AUBC")
        assert m1.SPIKE_VER == "v1"
        assert sys.modules["AUBC.pairing"].PAIR_VER == "v1"
        init_st = init_py.stat()
        pair_st = pairing_py.stat()
        init_py.write_text(src + '\nSPIKE_VER = "v2"\n', encoding="utf-8")
        pairing_py.write_text(psrc + '\nPAIR_VER = "v2"\n', encoding="utf-8")
        os.utime(init_py, ns=(init_st.st_atime_ns, init_st.st_mtime_ns))
        os.utime(pairing_py, ns=(pair_st.st_atime_ns, pair_st.st_mtime_ns))
        m2, _ = hot_reload_adapter(reload_root, "AUBC")
        assert m2 is not m1
        assert m2.SPIKE_VER == "v2"
        assert sys.modules["AUBC.pairing"].PAIR_VER == "v2"
        assert os.getpid() == pid
    finally:
        evict_adapter(reload_root, "AUBC", remove_path=True)
        for shared_mod in ("session_files", "retry_log_filter"):
            sys.modules.pop(shared_mod, None)


@pytest.mark.live
@pytest.mark.skipif(
    os.environ.get("DOWNSTREAM_LIVE_TESTS") != "1" or not _has_unshackle() or _molt_dir() is None,
    reason="Opt-in live check (set DOWNSTREAM_LIVE_TESTS=1 and DOWNSTREAM_MOLT_DIR)",
)
def test_live_aubc_bluey_metadata_and_tracks() -> None:
    import click

    molt_dir = _molt_dir()
    assert molt_dir is not None
    try:
        aubc_mod, aubc_cfg = load_adapter_module(molt_dir, "AUBC")
        aubc_cls = aubc_mod.AUBC
        ctx = click.Context(aubc_cls.cli)
        ctx.obj = SimpleNamespace(config=aubc_cfg, cdm=None, proxy_providers=[], profile="default")
        svc = aubc_cls(ctx, "https://iview.abc.net.au/show/bluey/series/1/video/CH1702Q005S00")
        titles = svc.get_titles()
        assert len(titles) == 1
        assert titles[0].id == "CH1702Q005S00"
        tracks = svc.get_tracks(titles[0])
        assert len(tracks.videos) >= 1
        assert len(tracks.audio) >= 1
        assert len(tracks.subtitles) >= 1
    finally:
        evict_adapter(molt_dir, "AUBC", remove_path=True)
        for shared_mod in ("session_files", "retry_log_filter"):
            sys.modules.pop(shared_mod, None)
