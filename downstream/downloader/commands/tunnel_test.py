import logging

import click
import requests

from downstream.downloader.core import process_exit
from downstream.downloader.core.proxies.resolve import load_proxy_providers
from downstream.downloader.core.remote_service import remote_client, resolve_proxy_arg, start_tunnel
from downstream.downloader.core.tunnel import CHECK_ROUTE
from downstream.downloader.core.utils import run_proxy
from downstream.downloader.core.utils.ip_info import get_ip_info
from downstream.downloader.core.utils.redact import safe_display_url


@click.command(short_help="Check that a remote server can send its requests through this machine.")
@click.option(
    "--server", type=str, default=None, help="Name of the remote server from remote_services config (if multiple)."
)
@click.option(
    "--proxy", type=str, default=None, help="Check the tunnel through this proxy, as --local-proxy --proxy does."
)
@process_exit.unwinding()
def tunnel_test(server: str | None, proxy: str | None) -> None:
    """Check --local-proxy before a real --remote run.

    The command finds the exit IP of this machine (through --proxy when given), opens a tunnel to the server,
    and makes the server look up its exit IP through the tunnel. The two must match.
    """
    log = logging.getLogger("tunnel-test")

    providers = load_proxy_providers() if proxy else []
    try:
        proxy = resolve_proxy_arg(proxy, providers) if proxy else None
        session = None
        try:
            if proxy:
                session = requests.Session()
                session.proxies["all"] = proxy
                run_proxy.pin(session)
            local = get_ip_info(session)
        finally:
            if session is not None:
                session.close()
        if not local:
            raise click.ClickException("Step 1 failed: an IP lookup from this machine did not work.")
        log.info(f"Step 1: this machine exits at {local['ip']} ({str(local.get('country', '?')).upper()})")

        client = remote_client(server)
        try:
            tunnel = start_tunnel(client, proxy)
            log.info(f"Step 2: opened a tunnel to {safe_display_url(client.server_url)}")
            remote = client.get(f"{CHECK_ROUTE}?id={tunnel.id}")
        finally:
            if client.tunnel:
                client.tunnel.stop()
            client.close()
    finally:
        for provider in providers:
            close = getattr(provider, "close", None)
            if callable(close):
                close()

    country = str(remote.get("country", "?")).upper()
    # one exit can answer over IPv4 here and IPv6 there, so a matching country also passes
    if remote.get("ip") != local["ip"] and remote.get("country") != local.get("country"):
        raise click.ClickException(
            f"Step 3 failed: the server's requests exit at {remote.get('ip')} ({country}), not at this machine's exit"
        )
    log.info(f"Step 3: the server's requests exit at {remote['ip']} ({country}), {remote.get('ms')} ms for one lookup")
    log.info("The tunnel works. Add --local-proxy to a --remote command.")
