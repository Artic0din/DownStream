// Shelf v5 sample data. Same payload shapes as data-v4.js (each block names its route); series, titles, art and
// metadata are real (skyhook, via meta-gen.js), state values (missing counts, downloads, history) are made up.
// PASS-THROUGH marks a field Sonarr already has that DownStream would add to its payload; everything else is sent today.
// "Now" for the mock is 2026-12-05 15:00 Melbourne time.
const NOW = '2026-12-05T04:00:00Z';

// series_entry() (web.py:1055) builds each series from Sonarr's SeriesResource. Already sent: id, tvdbId, title, year,
// status, runtime, network, missing, poster (remoteUrl of coverType poster), language, altTitles.
// PASS-THROUGH from the same SeriesResource: fanart and clearlogo (remoteUrl of those coverTypes), overview, genres,
// certification, seasonCount (statistics.seasonCount), nextAiring and airTime.
// PASS-THROUGH from Sonarr's calendar (GET /api/v3/calendar, as web.py calendar() already asks it): nextEpisode
// {sxxeyy, title} of the episode at nextAiring. Absent when Sonarr lists none.
const entry = (id, tvdbId, extra = {}) => {
  const m = META[tvdbId];
  return { id, tvdbId, title: m.title, year: m.year, status: m.status, network: m.network, runtime: m.runtime, missing: 0,
    poster: m.poster, fanart: m.fanart, clearlogo: m.clearlogo, overview: m.overview, genres: m.genres,
    certification: m.certification, seasonCount: m.seasonCount, nextAiring: null, airTime: null, ...extra };
};
// Slow Horses' episodes as GET /api/series/2/episodes returns them. PASS-THROUGH per episode (Sonarr v5
// includeSubresources=episodeFile,images): still (remoteUrl of coverType screenshot), overview, runtime.
const SH_ID = n => 2000 + n;
const shEpisodes = SH_EPISODES.map((e, i) => {
  const late = e.seasonNumber === 6 && e.episodeNumber >= 4;
  return { id: SH_ID(i), seasonNumber: e.seasonNumber, episodeNumber: e.episodeNumber, title: e.title, airDateUtc: e.airDateUtc,
    hasFile: !late, monitored: true, file: late ? null : { height: e.seasonNumber >= 4 ? 2160 : 1080, video: e.seasonNumber >= 4 ? 'H.265' : 'H.264', size: (e.seasonNumber >= 4 ? 3.1e9 : 1.6e9) + i * 23e6 },
    still: e.still, overview: e.overview, runtime: e.runtime };
});
const ep = (s, n) => shEpisodes.find(e => e.seasonNumber === s && e.episodeNumber === n).id;

const DATA = {
  // GET /api/session
  session: { configured: true, logged_in: true, password_changed: '2026-11-15T02:10:00Z', api_key: { set: true, created: '2026-12-03T09:20:00Z' } },

  // GET /api/state (fields the UI reads)
  state: {
    version: '1.9.0',
    series: [
      entry(7, 445535, { missing: 2 }),                                   // Population: 11 — needs an answer
      entry(2, 372264, { missing: 3 }),                                   // Slow Horses — downloading, the detail example
      entry(3, 397060, { missing: 2 }),                                   // Wednesday — muxing
      entry(4, 400187, { missing: 2 }),                                   // Blue Lights — joining; S04E01 waits to import
      entry(5, 393189, { missing: 3 }),                                   // Andor — paused by the proxy
      entry(6, 397424, { missing: 1, nextAiring: '2026-12-14T01:00:00Z', airTime: '20:00', nextEpisode: { sxxeyy: 'S03E01', title: 'TBA' } }),
      // Landman — failing; next airing is a mock value
      entry(1, 371980),                                                   // Severance — light fanart
      entry(8, 383203),                                                   // Ted Lasso — light fanart
      entry(9, 392768, { missing: 2, poster: null, fanart: null, clearlogo: null }), // Bump — simulates a series with no art yet
      entry(10, 367506, { missing: 4 }),                                  // The Rings of Power — long title, not managed
      entry(11, 393813),                                                  // The Newsreader — not managed
      // Sonarr 5 titles a series in its own language when set (series_entry sends language + altTitles).
      // shortcut: skyhook only serves English, so this Korean title is typed by hand.
      entry(12, 396423, { title: '모범택시', altTitles: ['Taxi Driver'], language: 'Korean' }),
      entry(13, 353546),                                                  // Bluey — the lightest art
      entry(14, 423058),                                                  // Bay of Fires — no clearlogo; fanart is a black title card
    ],
    config: { series: { // config.series: the managed ones, each unit whole
      445535: { service: 'STAN', title: 'https://www.stan.com.au/watch/population-11', since: '2026-11-20T00:00:00Z', release_time: '20:00' },
      372264: { service: 'ATVP', title: 'https://tv.apple.com/au/show/slow-horses/umc.cmc.2szz3fdt71tl1ulnbp8utgq5o', since: '2026-09-01T00:00:00Z', release_time: '17:00' },
      397060: { service: 'NF', title: 'https://www.netflix.com/title/81231974', since: '2026-10-10T00:00:00Z', release_time: '19:00' },
      400187: { service: 'iP', title: 'https://www.bbc.co.uk/iplayer/episodes/m001kg2s/blue-lights', since: '2026-08-01T00:00:00Z', release_time: '08:00' },
      393189: { service: 'DSNP', title: 'https://www.disneyplus.com/series/andor/3xsQKWG00GL5', since: '2026-11-01T00:00:00Z' },
      397424: { service: 'PMTP', title: 'https://www.paramountplus.com/shows/landman/', since: '2026-07-01T00:00:00Z', release_time: '17:00', release_day: 1 },
      371980: { service: 'ATVP', title: 'https://tv.apple.com/au/show/severance/umc.cmc.1srk2goyh2q2zdxcx605w8vtx', since: '2025-01-01T00:00:00Z' },
      383203: { service: 'ATVP', title: 'https://tv.apple.com/au/show/ted-lasso/umc.cmc.vtoh0mn0xn7t3c643xqonfzy', since: '2026-08-01T00:00:00Z' },
      392768: { service: 'STAN', title: 'https://www.stan.com.au/watch/bump', since: '2026-06-01T00:00:00Z' },
    } },
    services: ['AMZN', 'ATVP', 'DSNP', 'NF', 'PMTP', 'STAN', 'iP'],
    service_names: { AMZN: 'Prime Video', ATVP: 'Apple TV', DSNP: 'Disney+', NF: 'Netflix', PMTP: 'Paramount+', STAN: 'Stan', iP: 'BBC iPlayer' },
    network_services: { 367506: 'AMZN' },
    health: { 397424: { failing: 3, cause: 'Paramount+ returned 403 Forbidden', since: '2026-12-03T03:40:00Z' } },
    authentication: {
      ATVP: { state: 'validated', validated_at: '2026-12-03T09:00:00Z', observed_at: '2026-12-03T09:00:00Z', needs_user_action: false },
      NF: { state: 'needs_user_action', validated_at: '2026-11-02T09:00:00Z', observed_at: '2026-12-04T22:10:00Z', needs_user_action: true },
      DSNP: { state: 'needs_user_action', validated_at: null, observed_at: '2026-12-05T01:30:00Z', needs_user_action: true },
      PMTP: { state: 'validated', validated_at: '2026-12-01T09:00:00Z', observed_at: '2026-12-01T09:00:00Z', needs_user_action: false },
      STAN: { state: 'validated', validated_at: '2026-12-05T03:50:00Z', observed_at: '2026-12-05T03:50:00Z', needs_user_action: false },
      iP: { state: 'anonymous', validated_at: null, observed_at: null, needs_user_action: false },
    },
    authentication_methods: { ATVP: ['cookies'], NF: ['cookies'], DSNP: ['credentials'], PMTP: ['cookies'], STAN: ['pairing'], iP: [], AMZN: ['cookies'] },
    authentication_setups: [{ service: 'DSNP', backend: '', state: 'waiting', method: 'credentials', prompt: 'Enter the one-time code sent to your email' }],
    // A pairing sign-in's approval, in the Open:/Code: lines sync.py approval_from_job writes (the activation sheet only)
    pairing: { service: 'STAN', backend: '', state: 'authenticating', approval: { message: 'Approve this device\nOpen: https://www.stan.com.au/activate\nCode: 7KQ2-X9' } },
    downloader_error: null,
  },

  // GET /api/status
  status: {
    sonarr: { ok: true, version: '5.0.0.2997', checked: '2026-12-05T03:58:00Z' },
    downloader: { mode: 'remote', ok: true, version: '6.1.0', services: 12, address: 'http://downloader:8786', proxy_refused: '2026-12-05T02:12:00Z', checked: '2026-12-05T03:58:00Z' },
  },

  // GET /api/busy
  busy: { running: 4, queued: 3, approvals: [] },
  // A run's approval as GET /api/busy lists it (sync.py EpisodeRun.set_approval: run, service, message); the boards' approval state only
  approval: { run: '20261205-033512-000002-372264-S06E04', service: 'ATVP', message: 'Approve this sign-in on a device signed in to your Apple Account' },

  // GET /api/log
  log: { running: false, updated: '2026-12-05T03:05:12Z' },

  // GET /api/runs?live=1, then SSE /api/runs/live (queued cards have waiting:true).
  // PASS-THROUGH (from v3): title on every card; pause on a paused job's waiting cards (jobs.py child.failure {scope, code}).
  live: [
    { id: '20261205-034102-000001-445535-S01E05', series: 'Population: 11', tvdbId: 445535, sxxeyy: 'S01E05', title: 'Confession', service: 'STAN', episodeId: 7005, step: 'downloading',
      live: { status: 'downloading', progress: 0, speed: '', completed_tracks: 0, total_tracks: 0, phase: '' },
      prompt: { id: 'a81c2e04b7d1', text: 'Enter the 6-digit code sent to your phone', service: 'STAN', run: '20261205-034102-000001-445535-S01E05' } },
    { id: '20261205-033512-000002-372264-S06E04', series: 'Slow Horses', tvdbId: 372264, sxxeyy: 'S06E04', title: 'Lost & Found', service: 'ATVP', episodeId: ep(6, 4), step: 'downloading', batch: '20261205-033510-b1c2d3',
      live: { status: 'downloading', progress: 64.2, speed: '8.4 MB/s', completed_tracks: 3, total_tracks: 5, phase: '' } },
    { id: '20261205-032001-000003-397060-S02E03', series: 'Wednesday', tvdbId: 397060, sxxeyy: 'S02E03', title: 'Call of the Woe', service: 'NF', episodeId: 3203, step: 'downloading',
      live: { status: 'downloading', progress: 100, speed: '', completed_tracks: 6, total_tracks: 6, phase: 'muxing' }, mux: { done: 1210000000, total: 1900000000 } },
    { id: '20261205-031044-000004-400187-S04E02', series: 'Blue Lights', tvdbId: 400187, sxxeyy: 'S04E02', title: 'Numbers', service: 'iP', episodeId: 4402, step: 'joining', parts: 2,
      live: { status: 'completed', progress: 100, speed: '', completed_tracks: 4, total_tracks: 4, phase: '' } },
    { id: 'waiting-sh605', series: 'Slow Horses', tvdbId: 372264, sxxeyy: 'S06E05', title: 'Sayonara', service: 'ATVP', episodeId: ep(6, 5), step: 'queued', waiting: true, batch: '20261205-033510-b1c2d3', live: {} },
    { id: 'waiting-5203', series: 'Andor', tvdbId: 393189, sxxeyy: 'S02E03', title: 'Harvest', service: 'DSNP', episodeId: 5203, step: 'queued', waiting: true, paused: true, pause: { scope: 'shared', code: 'proxy' }, batch: '20261205-021500-f9e8d7', live: {} },
    { id: 'waiting-5204', series: 'Andor', tvdbId: 393189, sxxeyy: 'S02E04', title: 'Ever Been to Ghorman?', service: 'DSNP', episodeId: 5204, step: 'queued', waiting: true, paused: true, pause: { scope: 'shared', code: 'proxy' }, batch: '20261205-021500-f9e8d7', live: {} },
  ],

  // GET /api/runs (ended cards, newest first)
  history: [
    { id: '20261205-030200-445535-S01E04', series: 'Population: 11', tvdbId: 445535, sxxeyy: 'S01E04', title: 'Sweet ’N’ Sour Dingo', service: 'STAN', episodeId: 7004, outcome: 'downloaded', cause: '', ended: '2026-12-05T03:02:10Z' },
    { id: '20261205-023902-397424-S02E08', series: 'Landman', tvdbId: 397424, sxxeyy: 'S02E08', title: 'Handsome Touched Me', service: 'PMTP', episodeId: 6208, outcome: 'failed', cause: 'Paramount+ returned 403 Forbidden', ended: '2026-12-05T02:40:18Z' },
    { id: '20261205-022210-393189-S02E02', series: 'Andor', tvdbId: 393189, sxxeyy: 'S02E02', title: 'Sagrona Teema', service: 'DSNP', episodeId: 5202, batch: '20261205-021500-f9e8d7', outcome: 'failed', cause: 'Proxy refused the connection (502 Bad Gateway)', ended: '2026-12-05T02:31:40Z' },
    { id: '20261205-021502-393189-S02E01', series: 'Andor', tvdbId: 393189, sxxeyy: 'S02E01', title: 'One Year Later', service: 'DSNP', episodeId: 5201, batch: '20261205-021500-f9e8d7', outcome: 'downloaded', cause: '', ended: '2026-12-05T02:21:58Z' },
    { id: '20261204-221100-372264-S06E03', series: 'Slow Horses', tvdbId: 372264, sxxeyy: 'S06E03', title: 'Resurrection', service: 'ATVP', episodeId: ep(6, 3), outcome: 'downloaded', cause: '', ended: '2026-12-04T22:12:40Z' },
    { id: '20261204-201500-400187-S04E01', series: 'Blue Lights', tvdbId: 400187, sxxeyy: 'S04E01', title: 'Eyes', service: 'iP', episodeId: 4401, outcome: 'import', cause: "Sonarr's import is still running after 5 min: check Activity in Sonarr", ended: '2026-12-04T20:31:00Z' },
    { id: '20261204-120000-397060-S02E04', series: 'Wednesday', tvdbId: 397060, sxxeyy: 'S02E04', title: 'If These Woes Could Talk', service: 'NF', episodeId: 3204, outcome: 'unavailable', cause: 'Not on NF yet', ended: '2026-12-04T12:00:31Z' },
    { id: '20261204-094000-445535-S01E03', series: 'Population: 11', tvdbId: 445535, sxxeyy: 'S01E03', title: 'Who’s Jeff', service: 'STAN', episodeId: 7003, outcome: 'stopped', cause: '', ended: '2026-12-04T09:44:02Z' },
  ],

  // WebSocket /api/terminal?run=<id>: raw ANSI, rendered as plain text; Landman's failed run (the others are drawn from their history cards)
  runLogs: { '20261205-023902-397424-S02E08': [
    '── Sat 05 Dec 13:39:02 · auto ──',
    '▸ Landman S02E08 on PMTP',
    '  downstream-dl serve took it as job 7f3a9c21e0b4',
    'queued Landman',
    'downloading Landman S02E08',
    '  INFO : Getting tracks for S02E08',
    '  ERROR : Paramount+ returned 403 Forbidden',
    'failed',
    '✗ Download failed: Paramount+ returned 403 Forbidden',
  ] },

  // GET /api/leftovers
  leftovers: { days: 14, items: [
    { folder: 'downloader-400187-S04E01', instance: '', tvdbId: 400187, sxxeyy: 'S04E01', files: ['Blue.Lights.S04E01.1080p.WEB-DL.mkv'], size: 1620000000, since: 1796416260,
      series: 'Blue Lights', outcome: 'import', cause: "Sonarr's import is still running after 5 min: check Activity in Sonarr" },
    { folder: 'downloader-397424-S02E07', instance: '', tvdbId: 397424, sxxeyy: 'S02E07', files: ['Landman.S02E07.2160p.WEB-DL.mkv'], size: 4310000000, since: 1796180000,
      series: 'Landman', outcome: 'kept', cause: 'Download only: not imported' },
  ] },

  // Missing episodes of series with no download or history yet (GET /api/missing rows); Bump has no art at all
  missingEps: { 392768: [{ sxxeyy: 'S05E09', title: 'Episode 9', airDateUtc: '2024-12-26T00:00:00Z', runtime: 31 },
    { sxxeyy: 'S05E10', title: 'Episode 10', airDateUtc: '2024-12-26T00:00:00Z', runtime: 33 }] },

  // GET /api/upgrades?tvdb=<id> per series: {items, scanned} (web.py upgrades). Each item is web.py upgrade_item:
  // file is file_label (track_label + " from <group>"), better is sync.py track_label. Series not listed: scanned false.
  upgrades: {
    372264: { scanned: true, items: [
      ...[1, 2, 3].map(n => ({ episodeId: ep(5, n), sxxeyy: `S05E0${n}`, file: '2160p H.265 SDR from NTb', group: 'NTb', fileStep: 2,
        better: '2160p H.265 DV', betterStep: 1 })),
      { episodeId: ep(6, 2), sxxeyy: 'S06E02', file: '2160p H.265 SDR', group: null, fileStep: 2, better: '2160p H.265 DV', betterStep: 1 },
    ].map(i => ({ ...i, tvdbId: 372264, series: 'Slow Horses', ladder: 'Best', running: false,
      title: shEpisodes.find(e => e.id === i.episodeId).title })) },
    393189: { scanned: true, items: [] },
  },
  // GET /api/upgrades without tvdb: the check going on (web.py upgrade_scan); series is the one being checked
  upgradeScan: { running: false, series: '', done: 0, total: 0, stopping: false },

  // What the Add Cookies sheet shows pasted
  cookieText: `# Netscape HTTP Cookie File
.netflix.com	TRUE	/	TRUE	1803000000	NetflixId	v%3D3%26ct%3DBgjHlOvc...
.netflix.com	TRUE	/	TRUE	1803000000	SecureNetflixId	v%3D3%26mac%3DAQEAEQAB...`,

  // GET /api/series/2/episodes (Slow Horses)
  episodes: shEpisodes,

  // GET /api/probe/372264: the last listing ("available" is keyed by Sonarr episode id)
  listing: { checked: '2026-12-05T01:00:00Z', service: 'ATVP', available: Object.fromEntries(shEpisodes.map(e => [e.id, { service: '' }])) },
  // POST /api/probe for Slow Horses (the same listing, asked again)
  probe: { series: 'Slow Horses', count: 36, seasons: [1, 2, 3, 4, 5, 6].map(season => ({ season, episodes: 6 })), season_map: {}, checked: '2026-12-05T01:00:00Z' },

  // Set up The Rings of Power: POST /api/series/search, then POST /api/probe (numbering suggestion is a mock value)
  search: { results: [
    { id: 'amzn1.dv.gti.0a2f', title: 'The Lord of the Rings: The Rings of Power', label: 'Series', description: 'Epic drama set thousands of years before the events of The Hobbit and The Lord of the Rings.', url: 'https://www.primevideo.com/detail/0QN8OAYNT0QTOVF3B5QJ5CQLXV' },
    { id: 'amzn1.dv.gti.9b1c', title: 'The Lord of the Rings: The Rings of Power – Behind the Scenes', label: 'Special', description: 'How the series was made.', url: 'https://www.primevideo.com/detail/0RINGSBTS' },
  ] },
  setupProbe: { series: 'The Lord of the Rings: The Rings of Power', count: 24, seasons: [{ season: 1, episodes: 8 }, { season: 2, episodes: 8 }, { season: 4, episodes: 8 }], season_map: { 3: 4 }, checked: NOW },

  // GET /api/cookies
  cookies: { folder: '/config/downloader/cookies', used: ['ATVP', 'DSNP', 'NF', 'PMTP', 'STAN', 'iP'], wants: ['AMZN', 'ATVP', 'NF', 'PMTP'], files: {
    ATVP: [{ profile: '', count: 14, updated: 1796300000, expires: 1807000000, session: 0, expired: false }],
    NF: [{ profile: '', count: 9, updated: 1788000000, expires: 1796300000, session: 0, expired: true }],
    PMTP: [{ profile: '', count: 11, updated: 1795900000, expires: 1803000000, session: 0, expired: false }, { profile: 'kids', count: 11, updated: 1795900000, expires: 1803000000, session: 0, expired: false }],
  } },

  // GET /api/service-checks
  checks: { last_run: '2026-12-05T00:30:00Z', running: false, services: {
    ATVP: { checked: '2026-12-05T00:30:00Z', ok: true, failed: [], stages: {} },
    NF: { checked: '2026-12-05T00:31:00Z', ok: false, failed: ['list'], stages: { list: { ok: false, code: 'AUTH_FAILED', message: 'Netflix: your session has expired, log in again' } } },
    DSNP: { checked: '2026-12-05T00:32:00Z', ok: false, failed: ['search', 'list'], stages: { search: { ok: false, code: 'AUTH_FAILED', message: 'Disney+: sign-in refused' } } },
    PMTP: { checked: '2026-12-05T00:33:00Z', ok: true, failed: [], stages: {} },
    STAN: { checked: '2026-12-05T00:34:00Z', ok: true, failed: [], stages: {} },
    iP: { checked: '2026-12-05T00:35:00Z', ok: true, failed: [], stages: {} },
  } },

  // Settings: public_config(...).settings
  settings: { sonarr_url: 'http://sonarr:8989', sonarr_api_key_set: true, sonarr_downloads: '/downloads', downloader_mode: 'remote', downloader_url: 'http://downloader:8786', downloader_api_key_set: true, downloader_command: '' },

  // POST /api/setup/found (after the setup code)
  found: { sonarr_url: 'http://sonarr:8989', sonarr_downloads: '/downloads', downloader_url: 'http://downloader:8786', downloader_command: '', downloads: '/downloads', downloader_downloads: '', sonarr_api_key_set: true, downloader_api_key_set: false },
  // POST /api/setup/backups
  backups: { saved: [{ name: 'downstream-2026-12-01-0300.yaml', at: '2026-11-30T16:00:00Z', size: 18400 }, { name: 'downstream-2026-11-24-0300.yaml', at: '2026-11-23T16:00:00Z', size: 18110 }] },
};
