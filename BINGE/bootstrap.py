"""Import a captured Binge browser session into a private 0600 session file.

The adapter renews the imported token on every run, so one successful import
seeds a self-sustaining private session. Capture a fresh token shortly before
importing: sign in at https://binge.com.au, open the browser developer tools
network panel, filter for ``indazn``, and copy the ``Authorization`` header
value and the ``x-dazn-device`` header value from any API request.

Run from the repository root:

    uv run python -m BINGE.bootstrap --output ~/.config/unshackle/binge-session.json

The token and device values are prompted for with hidden input, are never
printed, and the output file is always created with mode 0600 outside this
repository.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Callable

REFRESH_ENDPOINT = "https://ott-authz-bff-prod.ar.indazn.com/v5/RefreshAccessToken"
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def _renew_token(session: object, token: str, device_id: str) -> str:
    """Prove the captured pair is live and return a freshly renewed token."""
    response = session.post(
        REFRESH_ENDPOINT,
        json={"DeviceId": device_id},
        headers={
            "Authorization": f"Bearer {token}",
            "X-BRAND": "binge",
            "x-correlation-id": str(uuid.uuid4()),
        },
        timeout=30,
    )
    if response.status_code != 200:
        raise SystemExit("Binge rejected the captured token; capture a fresh one and import it promptly")
    try:
        renewed = response.json()["AuthToken"]["Token"]
    except (TypeError, KeyError, ValueError):
        raise SystemExit("Binge returned an unexpected refresh response") from None
    if not isinstance(renewed, str) or not renewed:
        raise SystemExit("Binge returned an unexpected refresh response")
    return renewed


def _write_session_file(path: Path, *, token: str, device_id: str, profile: str | None) -> None:
    state = {"device_id": device_id, "profile": profile, "token": token}
    file_descriptor, temporary_path = tempfile.mkstemp(dir=path.parent)
    try:
        os.fchmod(file_descriptor, 0o600)
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
            json.dump(state, temporary_file)
        os.replace(temporary_path, path)
    except BaseException:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
        raise


def main(
    argv: list[str] | None = None,
    *,
    session: object | None = None,
    prompt: Callable[[str], str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="binge-session-import",
        description="Import a captured Binge browser session into a private 0600 session file.",
    )
    parser.add_argument("--output", required=True, help="destination session_file path, outside this repository")
    parser.add_argument("--force", action="store_true", help="replace an existing session file")
    parser.add_argument("--profile", default=None, help="optional profile name stored unused in the session file")
    args = parser.parse_args(argv)

    target = Path(args.output).expanduser()
    if REPOSITORY_ROOT in target.resolve().parents or target.resolve() == REPOSITORY_ROOT:
        raise SystemExit("The session file must live outside this repository")
    if target.is_symlink():
        raise SystemExit("Refusing to write through a symbolic link")
    if target.exists() and not args.force:
        raise SystemExit("The session file already exists; pass --force to replace it")
    target.parent.mkdir(parents=True, exist_ok=True)

    hidden = prompt or getpass.getpass
    token = hidden("Authorization Bearer token (input hidden): ").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    device_id = hidden("x-dazn-device value (input hidden): ").strip()
    if not token or not device_id:
        raise SystemExit("Both the bearer token and the device value are required")

    if session is None:
        from . import BINGE

        session = BINGE.get_session()
    renewed = _renew_token(session, token, device_id)
    _write_session_file(target, token=renewed, device_id=device_id, profile=args.profile)

    mode = stat.S_IMODE(target.stat().st_mode)
    print(f"Binge session imported to {target} (mode {mode:03o}).")
    print("Point services.BINGE.session_file at this path in your private unshackle configuration.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
