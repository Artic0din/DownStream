"""SABnzbd download-client protocol emulation backed by the shared deduplicated JobQueue."""

from __future__ import annotations

import urllib.parse
from collections.abc import Sequence
from typing import Any

from downstream.config_store import DownloadClientConfig
from downstream.newznab import ReleaseCache, ReleaseDescriptor, decode_stub_nzb
from downstream.queue import EnqueueResult, JobQueue, JobRecord, MediaIdentity

SABNZBD_EMULATED_VERSION = "4.3.2"


def build_get_config_payload(cfg: DownloadClientConfig) -> dict[str, Any]:
    """Return SABnzbd `mode=get_config` payload recognized by Sonarr v5 and Radarr v3."""
    return {
        "config": {
            "misc": {"complete_dir": cfg.complete_dir},
            "categories": [
                {"name": cfg.tv_category, "dir": f"{cfg.complete_dir}/{cfg.tv_category}"},
                {"name": cfg.movie_category, "dir": f"{cfg.complete_dir}/{cfg.movie_category}"},
            ],
        }
    }


def enqueue_from_descriptor(desc: ReleaseDescriptor, queue: JobQueue) -> EnqueueResult:
    """Enqueue an `*arr`-owned grab onto the shared canonical dedupe queue."""
    if desc.media_type == "episode" and desc.season is not None and desc.episode is not None:
        identity = MediaIdentity.for_episode(
            title=desc.title,
            season=desc.season,
            episode=desc.episode,
            tvdb_id=desc.tvdb_id,
        )
    else:
        identity = MediaIdentity.for_movie(title=desc.title, year=desc.year, tmdb_id=desc.tmdb_id)
    return queue.enqueue(
        identity=identity,
        service=desc.service,
        provider_title_id=desc.title_id,
        request_origin="arr",
    )


def parse_addfile_payload(raw_body: bytes) -> ReleaseDescriptor:
    """Extract and validate a DownStream stub NZB from raw XML or multipart body bytes."""
    start = raw_body.find(b"<nzb")
    if start == -1:
        start = raw_body.find(b"<?xml")
    end = raw_body.rfind(b"</nzb>")
    if start == -1 or end == -1:
        raise ValueError("Request body does not contain a valid NZB document")
    return decode_stub_nzb(raw_body[start : end + len(b"</nzb>")])


def resolve_addurl_descriptor(url: str, cache: ReleaseCache) -> ReleaseDescriptor:
    """Resolve a Newznab `t=get&id=<release_id>` URL from the release cache."""
    parsed = urllib.parse.urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    release_ids = params.get("id")
    if not release_ids or not release_ids[0]:
        raise ValueError("Download URL missing release id parameter")
    desc = cache.get(release_ids[0])
    if desc is None:
        raise KeyError(f"Release not found in cache: {release_ids[0]}")
    return desc


def format_queue_response(jobs: Sequence[JobRecord], cfg: DownloadClientConfig) -> dict[str, Any]:
    """Serialize active (`queued` / `running`) jobs into SABnzbd `mode=queue` JSON."""
    slots: list[dict[str, Any]] = []
    for job in jobs:
        if job.state not in {"queued", "running"}:
            continue
        cat = cfg.tv_category if job.media_type == "episode" else cfg.movie_category
        slots.append(
            {
                "nzo_id": job.job_id,
                "filename": job.title,
                "status": "Downloading" if job.state == "running" else "Queued",
                "cat": cat,
                "percentage": "50" if job.state == "running" else "0",
            }
        )
    return {"queue": {"status": "Downloading" if slots else "Idle", "slots": slots}}


def format_history_response(jobs: Sequence[JobRecord], cfg: DownloadClientConfig) -> dict[str, Any]:
    """Serialize terminal (`completed` / `failed`) jobs into SABnzbd `mode=history` JSON."""
    slots: list[dict[str, Any]] = []
    for job in jobs:
        if job.state not in {"completed", "failed"}:
            continue
        cat = cfg.tv_category if job.media_type == "episode" else cfg.movie_category
        slots.append(
            {
                "nzo_id": job.job_id,
                "name": job.title,
                "category": cat,
                "status": "Completed" if job.state == "completed" else "Failed",
                "storage": job.output_path or "",
                "fail_message": job.error_message or "",
            }
        )
    return {"history": {"slots": slots}}
