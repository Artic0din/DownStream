# Stan Android TV API contract (mined from Stan. (Android TV) 5.24.0, `au.com.stan.and`, APKMirror)

Source: APKM bundle `stan-tv-5.24.0.apk` (arm64-v8a + arm-v7a), decompiled with jadx 1.5.6.
Artifact kept at `/tmp/stan-apk/` (APK + `decompiled/`). SHA-256 prefix: `294784256e605acc`.
Key classes: `StanServicesRepositoryImpl`, `BasicLoginRepository`, `BasicLoginActivationManager`,
`RetrofitLoginService`, `ServiceOnlyConcurrencyRepository`, `RetrofitConcurrencyService`,
`BasicGetManifestProxyUrl`, `AndroidDeviceManager`, `TvEnvFlags`.

## Service discovery

- TV: `GET https://api.stan.com.au/stan/config/tv/android.json` (path is
  `/{brandName.toLowerCase()}/config/tv/android.json`; brand "Stan"). Verified fetchable
  anonymously. Accepts an optional `jwToken` query param (`getJwTokenForServiceDiscovery`)
  and `appVersion`.
- Web (existing adapter): `GET https://api.stan.com.au/config/web/app.json` — **now returns
  the same flat shape directly** (the nested `endpoints.config` indirection is gone).
- Flat groups (identical between TV and web configs):
  - `concurrency.v1` → `https://api.stan.com.au/concurrency/v1`
  - `login.v1` → `https://api.stan.com.au/login/v1`
  - `cat.v12` → `https://api.stan.com.au/programs/v1/legacy`
  - `search.v12` → `https://api.stan.com.au/search/v12`
  - `manifestproxy.v1` → `https://api.stan.com.au/manifest/v1`
  - `devices.v3`, `downloads.v1`, `resume.v1`, `accounts.v1`, `analytics.v1` (features)

## Device identity (TV profile)

`DeviceSpec` values used by the TV app (`AndroidDeviceManager.getDeviceSpec()`):

- `appName` = `Stan-AndroidTV` (`TvEnvFlags.getAppName()` = brand + "-AndroidTV")
- `appVersion` = app version (e.g. `5.24.0`)
- `os` = `Android-{VERSION.RELEASE}` (e.g. `Android-12`)
- `sdk` = `Build.VERSION.SDK_INT` as string
- `type` = `tv` (or `console`; from `TvInputManager` probe)
- `manufacturer`/`model`/`product` = Android `Build.*`
- `screenSize` = display metrics; `pixelDensity` = dpi
- `drm` = best available DRM system (Widevine on real devices)
- `videoCodecs` = comma-joined supported video codecs (e.g. `h264,h265`)
- `audioCodecs`, `colorSpace` (HDR capabilities), `hdcpVersion`

## Pairing / device activation (Disney-style bootstrap)

1. **Guest session**: `POST {login_v1}/sessions/guest` — form fields (same login body minus
   credentials): appName, appVersion, clientId, colorSpace, device, deviceID, drm,
   hdcpVersion, manufacturer, model, os, product, screenSize, timezone, type, videoCodec,
   audioCodec → `UserSession(jwToken, mpxToken)`. (`BasicLoginRepository`, GUEST_ENDPOINT
   `/sessions/guest`, role "guest".)
2. **Activation code**: `POST {login_v1}/activation-codes/` — form fields:
   `generate=true`, `jwToken` (guest token), `appName` →
   `ActivationCode { url, code, qrCodeUrl }` (the poll URL field is `url`).
   - The QR shown on TV: `{login_v1}/activation-qr-code?code={code}` (sample string in APK).
   - User opens `https://stan.com.au/activate`, signs in, enters `code`.
3. **Poll**: `GET {url}` (from step 2) → `ActivationSession { jwToken, profileId }`
   once approved. 204, 403 or 404 until approved (TV retries with a delay).
4. **Renew**: `POST {login_v1}/sessions/app` with `jwToken` + `profileId` + device fields →
   fresh `UserSession` (also `renewSession`).
   The time zone field on this request is `tz`, not `timezone`.

Direct login (no pairing) also exists: `POST {login_v1}/sessions/app` form fields: appName,
appVersion, audioCodec, clientId, colorSpace, device, deviceID, drm, email, hdcpVersion,
manufacturer, model, os, password, playIntegrityNonce, playIntegrityToken, product,
screenSize, timezone, type, videoCodec.

## Streams (the fix for our 404)

`RetrofitConcurrencyService.getStreams`:

```
@FormUrlEncoded @POST {concurrency_v1}/streams
```

**All parameters are FORM BODY fields, not query params** (our web adapter sends them as
query params — the shape to change or confirm against the live web player).

Fields:
- `jwToken` — session token
- `programId`
- `appName` (`Stan-AndroidTV`), `appVersion`
- `quality` — from user preference / VideoFallback (`sd` in safe mode)
- `format` — `dash` (or `hls,dash` in safe mode)
- `capabilities.audioCodec`, `capabilities.drm`, `capabilities.screenSize`,
  `capabilities.videoCodec`
- `clientId` — stable per-install device id
- `features`
- `manufacturer`, `model`, `os`, `sdk`, `type`
- `colorSpace`
- `mediapackagev2` — boolean (`true`/`false` as strings)
- `encryption` (e.g. `cenc`), `insertionMode` (e.g. `STITCHED`)
- `rdid`, `rdidtype` — advertising id (empty/dnt when tracking off)
- `dnt` — Boolean
- `position` — long (resume position, `0` for start)

Response `ConcurrencyStreamsEntity`:
- `concurrency` — lock info (`ConcurrencyEntity`: `lockID`, `lockSequenceToken`, `updateInterval`, encryptedLock, …)
- `media` — playback media (`MediaEntity`: videoUrl/manifest, drm, captions, ads, …)

**Important**: the response carries a `common-access-token` **response header**
(`ConcurrencyFrameworkModule.HEADER_COMMON_ACCESS_TOKEN`), stored and echoed on heartbeat.

## Heartbeat / release

- Heartbeat: `PUT {concurrency_v1}/update` — query params: `_clientId`, `_id` (`lockID`),
  `_sequenceToken` (`lockSequenceToken`), `_encryptedLock`, `appName`, `jwToken`; header
  `common-access-token: {stored}` → `ConcurrencyUpdateEntity`.
  The next `_sequenceToken` is `updateResponse.lockSequenceToken`, and beats run every `updateInterval` seconds.
- Release: `DELETE {concurrency_v1}/unlock` — same query params + `appName`, `jwToken`, and the stored `common-access-token` header.

### Deliberate differences in the adapter

- `_encryptedLock` is sent as the constant `STAN`, not a value read from the stream response.
- The adapter fetches `media.videoUrl` directly instead of routing it through the manifest proxy below.

## Manifest proxy (TV)

The TV app does not load `media.videoUrl` directly; it routes through the manifest proxy:

```
GET {manifest_v1}/{path}/androidtv
  ?url={videoUrl}
  &type={deviceSpec.type} &model={model} &manufacturer={manufacturer}
  &appVersion={appVersion} &osVersion={osVersion} &audioCodecs={audioCodecs}
  &drm={drm} &screenSize={screenSize} &hdcpVersion={hdcpVersion}
  &colorSpace={colorSpace} [&audioType={...}]
```

## DRM licensing

TV app licenses Widevine through **DRM Today**:
`https://lic.drmtoday.com/license-proxy-widevine/cenc?specConform=true`
(staging variant exists), with `dt-custom-data` header — same custom-data convention the
web media payload provides.

## Other findings

- `registerDevice` → `devices.v3` (registers friendly device name "{profile}'s {deviceName}").
- Features service: `https://api.stan.com.au/features/v2/update`.
- Player: Bitmovin (analytics `analytics-ingress-global.bitmovin.com`), Youbora/NPAW beacons.
- Test/staging hosts baked in: `api.test.streamco.com.au`, `play.test.streamco.com.au`,
  `lic.staging...` — do not use.
