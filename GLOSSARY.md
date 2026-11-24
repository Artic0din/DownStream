# Molt domain glossary

Molt provides streaming service adapters for Unshackle.
This glossary covers the terms used to describe provider access, media discovery, and the handoff to a media library.

## Language

### Providers and services

**Provider**:
The streaming platform that offers the catalogue and media, such as Netflix or ABC iview.
_Avoid_: Adapter, service tag.

**Service adapter**:
An Unshackle plugin that translates a provider's catalogue, authentication, and media delivery into Unshackle's service contract.
_Avoid_: Provider, downloader.

**Service tag**:
The canonical identifier Unshackle uses to refer to a service adapter, such as `NF` for Netflix.
_Avoid_: Provider name, title ID.

**Service directory**:
A source of service adapters that Unshackle can load, such as the Molt repository.
Unshackle uses the first configured service directory that supplies a given tag.

### Authentication and access

**Provider account**:
An identity held with the streaming provider.
The account can have subscriptions, profiles, or other access rights.

**Provider profile**:
A viewing identity within a provider account, where the provider supports profiles.
_Avoid_: Account, Unshackle configuration profile.

**Credentials**:
The provider username and password used by adapters that support password sign-in.
_Avoid_: Cookies, session, Unshackle API key.

**Provider cookies**:
Cookie values from a provider sign-in that a compatible service adapter can use to resume access.
_Avoid_: Credentials, paired session.

**Device pairing**:
A provider sign-in flow in which a person authorises a device session, typically by entering a code or approving a prompt.
_Avoid_: Session renewal.

**Provider session**:
The provider-issued state that carries an authenticated account or device identity across requests.
A paired session is one established through device pairing.
_Avoid_: Provider account, Unshackle API session.

**Session file**:
A private, owner-only (`0600`) saved copy of a provider session stored outside this repository that a compatible adapter can restore on a later run.
_Avoid_: Cookie file, CDM file, token file, auth cache.

**Session Store**:
The shared module (`session_files.py`) responsible for validating a Session file's path, serializing concurrent access across threads and processes, enforcing file-safety checks, reading and atomically writing state, and retaining unsaved state in memory when a disk write fails.
_Avoid_: Session helper, file wrapper, lock manager.

**Provider outage**:
A retryable upstream failure (`5xx`, `429`, `408`, `425`, timeout, dropped connection, or exhausted retries) reported as `ProviderUnavailableError` without leaking request URLs or sign-in keywords so callers and schedulers retry rather than re-pair.
_Avoid_: Login failure, generic ValueError.

**Provider transport fault**:
A non-retryable transport failure (`ProxyError`, TLS/SSL error, or malformed URL) reported as `ProviderTransportError` without leaking request URLs so dead proxies trigger rotation and broken TLS fails fast instead of waiting out pairing or retry loops.
_Avoid_: Transient error, temporary outage.

**Payload validator**:
The shared zero-I/O module (`payloads.py`) that validates untrusted JSON types, strict HTTPS and trusted-host URLs without userinfo, whitespace, backslashes, or malformed ports, and 3-segment JWT claims and finite `exp` timestamps.
_Avoid_: Schema helper, parser utils, dict guard.

**Session renewal**:
The provider's exchange of existing session state for fresh session state.
_Avoid_: Re-pairing, password sign-in.

**Unshackle API key**:
The credential DownStream uses to authenticate to an Unshackle server.
_Avoid_: Provider credentials, provider session.

**Entitlement**:
A right the provider grants to an account to access specific content or a tier of service.
Authentication establishes the identity used to check that right.

**Geofence**:
A provider restriction that limits access to a supported country or region.
_Avoid_: Sign-in failure, missing title.

### Catalogue and titles

**Catalogue**:
The collection of titles a provider lists for a given request context, such as region or account.

**Provider availability**:
Whether a provider offers a title or episode in the market and access context being checked.
A season can have different availability from the rest of its series.
_Avoid_: Service assignment, library presence, track quality.

**Search result**:
A catalogue match with a display name and a provider reference that can point to a film or a series page.
A result identifies a candidate for title resolution.
_Avoid_: Resolved title, playable episode.

**Anonymous search**:
A catalogue search that needs no provider sign-in or previously authenticated state.
The same adapter can require authentication to discover tracks for a result.

**Title reference**:
A provider ID or URL that an adapter accepts as the starting point for resolving titles.
A series page can resolve to several episodes, each with its own provider identity.
_Avoid_: Title ID when referring to a series URL, TVDB ID.

**Title**:
One resolved media item, such as a movie or an episode, associated with its service adapter and provider ID.
_Avoid_: Search result, series page.

**Series**:
A show whose episodes are grouped in a provider catalogue or a Sonarr library.
The provider and Sonarr can group or number the same episodes differently.

**Episode part**:
One portion of an episode delivered separately by a provider.
Parts can correspond to one Sonarr episode or to separate entries, depending on how the library numbers them.

### Tracks and protected media

**Manifest**:
A provider description of media streams and how to retrieve them for a particular request.
_Avoid_: Media file, DRM licence.

**Track**:
One video, audio, or subtitle stream associated with a title.
A dub is an audio track in a language other than the title's original language.

**Chapter**:
A named or numbered position on a title's timeline.
_Avoid_: Track, episode part.

**Track discovery**:
The identification of video, audio, and subtitle tracks an adapter can find for a resolved title in a given request context.
_Avoid_: Download, playback verification.

**Discovered quality**:
The video quality evidenced by the tracks returned for a particular title and request.
_Avoid_: Provider-wide maximum, completed download quality.

**DRM**:
The protection system that controls access to encrypted media, such as Widevine or PlayReady.

**Content decryption module (CDM)**:
The component Unshackle uses to process a licence for a particular DRM system.
A CDM device is the identity used for that licence exchange, which is separate from the device identity used for provider pairing.

**DRM licence**:
A DRM response that grants access to protected media subject to the provider's conditions.
_Avoid_: Provider session, entitlement, manifest.

**Licence acquisition**:
The successful exchange with the DRM system for a licence for the protected media under test.
_Avoid_: Decryption, completed download, observed playback.

**Decryption**:
The conversion of an encrypted track into media that can be decoded.
_Avoid_: Licence acquisition, decode validation.

**Muxing**:
The packaging of selected video, audio, subtitles, and any chapters into one output container.

### Download, import, and evidence

**Unshackle**:
The runtime that loads a service adapter and owns track selection, DRM handling, media download, and muxing.

**DownStream (Unshacklarr)**:
The application that matches Sonarr's library needs to providers, requests Unshackle downloads, and coordinates import into Sonarr.
DownStream is the app name and Unshacklarr is the repository name.

**Sonarr**:
The library manager that records which episodes have aired, which are missing or below its quality cutoff, and which files it has imported.

**Service assignment**:
The chosen service tag and title reference for a managed series or one of its seasons.
_Avoid_: Provider availability, episode match.

**Episode mapping**:
The correspondence between a Sonarr episode and the provider's episode or parts when their numbering or grouping differs.
_Avoid_: Service assignment.

**Quality ladder**:
DownStream's ordered list of acceptable video choices, such as 4K followed by 1080p.
It is a download preference applied to discovered tracks.
_Avoid_: Provider quality ceiling, Sonarr quality profile.

**Download job**:
A request tracked by Unshackle's API to obtain media with the given service, title reference, and options.
_Avoid_: Sonarr import.

**Completed download**:
A media download that finished and produced its expected output file or files.
_Avoid_: Imported episode, verified playback.

**Library import**:
The acceptance of a downloaded file into the intended Sonarr library for the matched episode.
_Avoid_: Completed download.

**Decode validation**:
A check that the resulting media file can be decoded.
_Avoid_: Observed playback.

**Observed playback**:
Evidence of the resulting media playing in the player and environment used for the check.
_Avoid_: Decode validation, track discovery.
