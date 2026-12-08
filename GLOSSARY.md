# DownStream

DownStream is a single-process media archival application combining streaming extraction, DRM device management, and automated library scheduling.

## Language

**Engine**:
The single in-process core responsible for catalogue queries, authentication sessions, DRM device operations, and download execution.
_Avoid_: backend, downloader serve, downloader daemon

**Service**:
A streaming platform integration (such as Netflix or Prime Video) that supplies catalogue lookup, authentication, and DRM licence acquisition for one platform.
_Avoid_: provider, plugin, site

**Relay**:
An external peer server that runs platform authentication, metadata lookup, and licence acquisition on behalf of the local Engine while media downloads still execute locally.
_Avoid_: remote backend, secondary backend

**Job**:
An isolated, cancellable media download execution tracked by the Engine from queued state through completion, cancellation, or failure.
_Avoid_: task, download worker
