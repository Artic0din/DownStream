# Source Inventory 7: Radarr (Live Instance + Official OpenAPI)

- **Live container:** `radarr` (`lscr.io/linuxserver/radarr:develop`, image label `7.0.3.10918-ls278`, image revision `05672f677a03d3ddc9993a774ffcb4083c3e1159`)
- **Live application version:** `7.0.3.10918` (build time `2026-11-15T19:19:14Z`, Alpine `3.24.4`, SQLite `3.53.4`, `authentication: forms`)
- **Live API version probe (`GET /api`):** `{"current":"v3","deprecated":[]}` (and `GET /api/v5/system/status` returns `404`) — **confirms `/api/v3` is the active target API**.
- **Official OpenAPI pin:** `Radarr/Radarr@develop` commit `c482b3262e2aeedbd11d5491310060193ecd8967` — `src/Radarr.Api.V3/openapi.json` (OpenAPI `3.0.4`, API version `3.0.0`, 166 paths, Git blob SHA `9b67712f3c1ade355625186583c4944e5f0c856f`). Live `/docs/v3/openapi.json` returns the SPA HTML shell rather than raw JSON.

## 1. Live verified `/api/v3` routes (read-only audit on 2026-11-20)

| Route | Live HTTP | Verified response shape / notes |
| --- | ---: | --- |
| `GET /ping` | 200 | `{"status":"OK"}` (unauthenticated) |
| `GET /api` | 200 | `{"current":"v3","deprecated":[]}` (`X-Api-Key` required) |
| `GET /api/v3/system/status` | 200 | `appName`, `version`, `branch`, `buildTime`, `appData`, `authentication`, `databaseType`, `databaseVersion` |
| `GET /api/v3/rootfolder` | 200 | List (1 root folder): `id`, `path`, `accessible`, `freeSpace`, `unmappedFolders` |
| `GET /api/v3/qualityprofile` | 200 | List (6 profiles): `id`, `name`, `cutoff`, `items`, `language`, `upgradeAllowed`, `formatItems` |
| `GET /api/v3/tag` | 200 | List (34 tags): `id`, `label` |
| `GET /api/v3/config/naming` | 200 | `renameMovies`, `replaceIllegalCharacters`, `colonReplacementFormat`, `standardMovieFormat`, `movieFolderFormat` |
| `GET /api/v3/config/downloadclient` | 200 | `enableCompletedDownloadHandling`, `checkForFinishedDownloadInterval`, `autoRedownloadFailed`, `downloadClientWorkingFolders` |
| `GET /api/v3/config/indexer` | 200 | `rssSyncInterval`, `minimumAge`, `retention`, `maximumSize`, `availabilityDelay`, `preferIndexerFlags` |
| `GET /api/v3/movie` | 200 | List (1,096 movies): `id`, `title`, `cleanTitle`, `tmdbId`, `imdbId`, `folderName`, `hasFile`, `monitored`, `isAvailable`, `digitalRelease`, `inCinemas`, `tags`, `qualityProfileId` |
| `GET /api/v3/moviefile` | 400 | Requires `movieId` or `movieFileIds` query parameter (`BadRequest: movieId or movieFileIds must be provided`) |
| `GET /api/v3/wanted/missing?page=1&pageSize=1` | 200 | Paginated (`page`, `pageSize`, `totalRecords`, `records`) |
| `GET /api/v3/calendar` | 200 | List of upcoming/recent releases (0 items in default window) |
| `GET /api/v3/queue` | 200 | Paginated active queue (`page`, `pageSize`, `totalRecords`, `records`) |
| `GET /api/v3/history?page=1&pageSize=1` | 200 | Paginated history (`page`, `pageSize`, `totalRecords`, `records`) |
| `GET /api/v3/command` | 200 | List (15 items) of commands — `POST /api/v3/command` triggers `DownloadedMoviesScan` (OpenAPI-confirmed; not invoked during read-only audit) |
| `GET /api/v3/manualimport` | 500 | Requires non-empty `path` query parameter (OpenAPI-confirmed; route is active on v3) |
| `GET /api/v3/parse?title=...` | 200 | `parsedMovieInfo`, `languages`, `customFormats`, `customFormatScore` |

## 2. Live indexer & download-client schemas

- **Existing live setup (non-secret summary):** 8 configured indexers (7 `Newznab` `usenet`, 1 `Torznab` `torrent`, all `tags: []`, `downloadClientId: 0`) and 1 configured download client (`Nzbget`, `protocol: usenet`, `tags: []`). No `Sabnzbd` client is currently configured.
- **`Newznab` indexer schema (`GET /api/v3/indexer/schema`):**
  - `protocol: usenet`, `supportsRss: true`, `supportsSearch: true`, `tags` field present (`has_tags=True`), `downloadClientId` field present (allows binding DownStream's Newznab indexer directly to DownStream's SABnzbd client).
  - Fields: `baseUrl`, `apiPath`, `apiKey` (`privacy: apiKey`), `categories`, `additionalParameters`, `multiLanguages`, `failDownloads`, `removeYear`.
- **`Sabnzbd` download client schema (`GET /api/v3/downloadclient/schema`):**
  - `protocol: usenet`, `tags` field present (`has_tags=True`), `removeCompletedDownloads`, `removeFailedDownloads`, `priority`.
  - Fields: `host`, `port`, `useSsl`, `urlBase`, `apiKey` (`privacy: apiKey`), `username`, `password`, `movieCategory`, `recentMoviePriority`, `olderMoviePriority`.
- **`Nzbget` download client schema (`GET /api/v3/downloadclient/schema`):**
  - `protocol: usenet`, `tags` field present, XML-RPC / JSON-RPC auth via `username` + `password` (no `apiKey` field).

## 3. Proof limits

- Verified read-only against live Radarr `7.0.3.10918` and `Radarr/Radarr@c482b3262e2a` OpenAPI.
- Write routes (`POST /api/v3/command` for `DownloadedMoviesScan`, `POST /api/v3/indexer`, `POST /api/v3/downloadclient`) were **not** executed during this read-only audit.
- Tag-based isolation (`tags` on `Newznab` + `Sabnzbd`) is **schema-verified only**; live routing enforcement (confirming untagged movies never query or grab from a tagged DownStream indexer/client) must be proven in Phases 17–18 (`#18–#19`) before connecting to live libraries.
