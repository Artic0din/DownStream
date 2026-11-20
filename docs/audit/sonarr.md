# Source Inventory 6: Sonarr (Live Instance + Official OpenAPI)

- **Live container:** `sonarr` (`lscr.io/linuxserver/sonarr:develop`, image label `5.0.0.2997-ls210`, image revision `37c89b25ab07455a88a27b84f8369502587a0986`)
- **Live application version:** `5.0.0.2997` (build time `2026-11-17T19:16:42Z`, .NET `10.0.15`, Alpine `3.24.4`, `authentication: forms`)
- **Live API version probe (`GET /api`):** `{"current":"v5","deprecated":["v3"]}` — **confirms `/api/v5` is the active target API** (and `/api/v3`, which `Unshacklarr` currently calls, is officially deprecated in Sonarr 5).
- **Official OpenAPI pin:** `Sonarr/Sonarr@develop` commit `51a2412af235197ce15d7d4a17c053a8e2c26609` — `src/Sonarr.Api.V5/openapi.json` (OpenAPI `3.0.4`, API version `5.0.0`, 169 paths, Git blob SHA `8762f561c80472ff3120074dba466c06b6ac2f28`). Live `/docs/v5/openapi.json` returns the SPA HTML shell rather than raw JSON.

## 1. Live verified `/api/v5` routes (read-only audit on 2026-11-20)

| Route | Live HTTP | Verified response shape / notes |
| --- | ---: | --- |
| `GET /ping` | 200 | `{"status":"OK"}` (unauthenticated) |
| `GET /api` | 200 | `{"current":"v5","deprecated":["v3"]}` (`X-Api-Key` required) |
| `GET /api/v5/system/status` | 200 | `appName`, `version`, `branch`, `buildTime`, `appData`, `authentication`, `migrationVersion` |
| `GET /api/v5/rootfolder` | 200 | List (1 root folder): `id`, `path`, `accessible`, `freeSpace`, `totalSpace`, `unmappedFolders` |
| `GET /api/v5/qualityprofile` | 200 | List (3 profiles): `id`, `name`, `cutoff`, `items`, `upgradeAllowed`, `formatItems` |
| `GET /api/v5/tag` | 200 | List (28 tags): `id`, `label` |
| `GET /api/v5/settings/naming` | 200 | **Breaking v5 path change** (replaces v3 `/config/naming`, which returns `404` on `/api/v5/config/naming`): `standardEpisodeFormat`, `dailyEpisodeFormat`, `animeEpisodeFormat`, `seriesFolderFormat`, `seasonFolderFormat`, `renameEpisodes` |
| `GET /api/v5/settings/downloadclient` | 200 | **Breaking v5 path change** (`enableCompletedDownloadHandling`, `checkForFinishedDownloadInterval`, `autoRedownloadFailed`, `downloadClientWorkingFolders`) |
| `GET /api/v5/settings/indexer` | 200 | **Breaking v5 path change** (`rssSyncInterval`, `minimumAge`, `retention`, `maximumSize`) |
| `GET /api/v5/series` | 200 | List (336 series; response took >30s on full library — client timeouts must account for large libraries): `id`, `title`, `tvdbId`, `tmdbId`, `imdbId`, `path`, `rootFolderPath`, `qualityProfileId`, `monitored`, `seasons`, `seasonType`, `seasonTypes`, `tags`, `airTime`, `useSceneNumbering` |
| `GET /api/v5/series/{id}` | 200 | Single series object with full metadata, `seasons`, `seasonType`, `tags` |
| `GET /api/v5/episode?seriesId={id}` | 200 | List of episodes: `id`, `seriesId`, `tvdbId`, `seasonNumber`, `episodeNumber`, `title`, `airDate`, `airDateUtc`, `hasFile`, `episodeFileId`, `monitored`, `unverifiedSceneNumbering` |
| `GET /api/v5/episodefile?seriesId={id}` | 200 | List of episode files: `id`, `seriesId`, `seasonNumber`, `path`, `relativePath`, `size`, `quality`, `languages`, `mediaInfo`, `releaseGroup`, `sceneName`, `customFormats` |
| `GET /api/v5/wanted/missing?page=1&pageSize=1` | 200 | Paginated (`page`, `pageSize`, `totalRecords`, `records`; 260 missing) |
| `GET /api/v5/calendar` | 200 | List (20 items) of upcoming/recent episodes |
| `GET /api/v5/queue` | 200 | Paginated active queue (`page`, `pageSize`, `totalRecords`, `records`) |
| `GET /api/v5/history?page=1&pageSize=1` | 200 | Paginated history (`page`, `pageSize`, `totalRecords`, `records`) |
| `GET /api/v5/command` | 200 | List of commands (`id`, `name`, `commandName`, `status`, `result`, `trigger`, `body`) — `POST /api/v5/command` triggers `DownloadedEpisodesScan` (OpenAPI-confirmed; not invoked during read-only audit) |
| `GET /api/v5/manualimport` | 500 | Requires non-empty `path` query parameter (OpenAPI-confirmed; route is active on v5) |
| `GET /api/v5/parse?title=...` | 200 | `parsedEpisodeInfo`, `episodes`, `languages`, `customFormats`, `customFormatScore` |

## 2. Live indexer & download-client schemas

- **Existing live setup (non-secret summary):** 8 configured indexers (7 `Newznab` `usenet`, 1 `Torznab` `torrent`, all `tags: []`, `downloadClientId: 0`) and 1 configured download client (`Nzbget`, `protocol: usenet`, `tags: []`). No `Sabnzbd` client is currently configured.
- **`Newznab` indexer schema (`GET /api/v5/indexer/schema`):**
  - `protocol: usenet`, `supportsRss: true`, `supportsSearch: true`, `tags` field present (`has_tags=True`), `downloadClientId` field present (allows binding DownStream's Newznab indexer directly to DownStream's SABnzbd client).
  - Fields: `baseUrl`, `apiPath`, `apiKey` (`privacy: apiKey`), `categories`, `animeCategories`, `animeStandardFormatSearch`, `additionalParameters`, `multiLanguages`, `failDownloads`.
- **`Sabnzbd` download client schema (`GET /api/v5/downloadclient/schema`):**
  - `protocol: usenet`, `tags` field present (`has_tags=True`), `removeCompletedDownloads`, `removeFailedDownloads`, `priority`.
  - Fields: `host`, `port`, `useSsl`, `urlBase`, `apiKey` (`privacy: apiKey`), `username`, `password`, `tvCategory`, `recentTvPriority`, `olderTvPriority`.
- **`Nzbget` download client schema (`GET /api/v5/downloadclient/schema`):**
  - `protocol: usenet`, `tags` field present, XML-RPC / JSON-RPC auth via `username` + `password` (no `apiKey` field).

## 3. Proof limits

- Verified read-only against live Sonarr `5.0.0.2997` and `Sonarr/Sonarr@51a2412af235` OpenAPI.
- Write routes (`POST /api/v5/command` for `DownloadedEpisodesScan`, `POST /api/v5/indexer`, `POST /api/v5/downloadclient`) were **not** executed during this read-only audit.
- Tag-based isolation (`tags` on `Newznab` + `Sabnzbd`) is **schema-verified only**; live routing enforcement (confirming untagged series never query or grab from a tagged DownStream indexer/client) must be proven in Phases 17–18 (`#18–#19`) before connecting to live libraries.
