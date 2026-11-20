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


def test_yaml_roundtrip_preserves_comments_order_quotes_and_rejects_invalid(tmp_path: Path) -> None:
    cfg_path = tmp_path / "unshackle.yaml"
    cfg_path.write_text(REPRESENTATIVE_UNSHACKLE_YAML, encoding="utf-8")

    update_yaml_preserving(cfg_path, {"tag": "DSGRP", "dl": {"workers": 12}})
    after = cfg_path.read_text(encoding="utf-8")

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
        update_yaml_preserving(cfg_path, {"dl": {"workers": "bad"}})
    assert cfg_path.read_text(encoding="utf-8") == after

    # Invalid YAML syntax fails visibly and leaves the file untouched.
    broken = tmp_path / "broken.yaml"
    broken_raw = "tag: OK\noutput_template:\n  movies: [unterminated\n"
    broken.write_text(broken_raw, encoding="utf-8")
    with pytest.raises(YAMLError):
        update_yaml_preserving(broken, {"tag": "NEW"})
    assert broken.read_text(encoding="utf-8") == broken_raw


def test_same_pid_hot_reload_picks_up_same_second_init_and_submodule_edits(tmp_path: Path) -> None:
    pid_before = os.getpid()
    pkg = tmp_path / "FAKE_ADAPTER"
    pkg.mkdir()
    init_py = pkg / "__init__.py"
    helper_py = pkg / "helper.py"
    (pkg / "config.yaml").write_text("device: v1-device\n", encoding="utf-8")

    helper_py.write_text('HELPER_VER = "v1"\n', encoding="utf-8")
    init_py.write_text(
        'from FAKE_ADAPTER.helper import HELPER_VER\n'
        'INIT_VER = "v1"\n'
        'def describe(): return f"{INIT_VER}:{HELPER_VER}"\n',
        encoding="utf-8",
    )

    try:
        mod1, cfg1 = hot_reload_adapter(tmp_path, "FAKE_ADAPTER")
        assert mod1.describe() == "v1:v1"
        assert cfg1["device"] == "v1-device"

        # Same-size, same-second edit to both __init__.py and imported submodule helper.py.
        helper_py.write_text('HELPER_VER = "v2"\n', encoding="utf-8")
        init_py.write_text(
            'from FAKE_ADAPTER.helper import HELPER_VER\n'
            'INIT_VER = "v2"\n'
            'def describe(): return f"{INIT_VER}:{HELPER_VER}"\n',
            encoding="utf-8",
        )
        (pkg / "config.yaml").write_text("device: v2-device\n", encoding="utf-8")

        mod2, cfg2 = hot_reload_adapter(tmp_path, "FAKE_ADAPTER")
        assert mod2 is not mod1
        assert mod2.describe() == "v2:v2"
        assert cfg2["device"] == "v2-device"
        assert os.getpid() == pid_before
    finally:
        evict_adapter(tmp_path, "FAKE_ADAPTER", remove_path=True)


@pytest.mark.skipif(not _has_unshackle() or _molt_dir() is None, reason="Requires unshackle and DOWNSTREAM_MOLT_DIR")
def test_unmodified_molt_adapters_signin_licence_and_hot_reload(tmp_path: Path) -> None:
    import click

    molt_dir = _molt_dir()
    assert molt_dir is not None

    # 1. Load unmodified AUBC and exercise sign-in/approval callback + 0600 session write (synthetic).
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
        prompts: list[str] = []
        orig_obs = svc.observe_authentication
        svc.observe_authentication = lambda obs: (states.append(str(obs.state.value)), orig_obs(obs))[1]
        svc.wait_for_approval = lambda msg, poll_fn, timeout=0, interval=0: (prompts.append(msg), poll_fn())[1]
        svc._input_bridge = MagicMock(can_prompt=True)

        fake_pairing = MagicMock()
        fake_pairing.check.return_value = None
        fake_pairing.approval_url = "https://iview.abc.net.au/activate"
        fake_pairing.code = "TEST-1234"
        fake_pairing.expires_in = 60
        fake_pairing.poll.return_value = SimpleNamespace(uid="synthetic-uid")

        with patch.object(svc, "_device_pairing", return_value=fake_pairing):
            svc.authenticate()

        assert session_file.exists()
        assert oct(session_file.stat().st_mode)[-3:] == "600"
        assert "ready" in states and "authenticated" in states
        assert prompts and "TEST-1234" in prompts[0]

        # 2. Load unmodified SEVEN and exercise Widevine licence callback contract (synthetic).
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
        assert mock_post.call_count == 1
    finally:
        evict_adapter(molt_dir, "AUBC")
        evict_adapter(molt_dir, "SEVEN", remove_path=True)
        for shared_mod in ("session_files", "retry_log_filter"):
            sys.modules.pop(shared_mod, None)

    # 3. Same-PID hot reload on a temporary copy of real AUBC (__init__.py + pairing.py).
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
        init_py.write_text(src + '\nSPIKE_VER = "v2"\n', encoding="utf-8")
        pairing_py.write_text(psrc + '\nPAIR_VER = "v2"\n', encoding="utf-8")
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
