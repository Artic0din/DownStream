// Brought-back screens: sample data in the shapes the routes return. Values are made up; every field is one the
// handler sends (each block names the route and its handler in downstream/web.py). PASS-THROUGH marks a field
// Sonarr or Downloader has that DownStream would add to the payload. "Now" is data-v5.js's NOW (5 Dec 15:00 Melbourne).
const SHE = (s, n) => shEpisodes.find(e => e.seasonNumber === s && e.episodeNumber === n);

// config in GET /api/state (state, web.py:1181: public_config, web.py:867), which the shell already loads; saved with PUT /api/config.
// The keys these screens read and save.
// quality_ladders as check_ladders (web.py:1532) keeps them: name, steps [{codec, range, min, max, max_kbps?}], and audio, subtitles,
// blind when set (web.py:1558): the editor shows none of those and keeps them as they are.
DATA.config = {
  settings: {
    quality_ladder: '4K, then 1080p',
    sonarrs: [{ name: '4K', url: 'http://sonarr-4k:8989', api_key_set: true, downloads: '/downloads-4k', quality_ladder: '4K, then 1080p', download_only: false }],
    upgrade_recheck_days: 30, upgrade_max_age_years: 0, upgrade_check_days: 7, upgrade_recheck_spread: 25, upgrade_check_new: false, upgrade_other_groups: false,
    audio_accept: 'en, orig', audio_prefer: 'en', upgrade_days: 30, upgrade_mode: 'redownload', add_track_other_source: 'ask',
    library_sonarr_root: '/tv', library_local_root: '/library',
    backup_every_days: 7, backup_keep: 14,
    backup_remote: 'webdav', backup_remote_url: 'https://cloud.example.net/remote.php/dav/files/me/downstream', backup_remote_user: 'downstream',
    backup_remote_bucket: '', backup_remote_region: '', backup_remote_secret_set: true, backup_passphrase_set: true,
  },
  service_defaults: { ATVP: { options: {}, service_options: {}, ladder: 'Apple TV Best' }, iP: { options: {}, service_options: {}, ladder: '1080p' } },
  tmdb_countries: ['AU'],
  hidden_series: [353546],
  quality_ladders: [
    { name: '4K, then 1080p', steps: [{ codec: '', range: 'DV', min: 2160, max: 0 }, { codec: '', range: 'HDR10', min: 2160, max: 0 },
      { codec: '', range: 'SDR', min: 2160, max: 0 }, { codec: '', range: 'SDR', min: 1080, max: 1080 }] },
    { name: 'Apple TV Best', audio: ['en', 'orig'], subtitles: ['en'], steps: [{ codec: 'HEVC', range: 'DV', min: 2160, max: 0 }, { codec: 'HEVC', range: 'HDR10', min: 2160, max: 0, max_kbps: 16000 },
      { codec: 'HEVC', range: 'SDR', min: 1080, max: 1080 }] },
    { name: '1080p', steps: [{ codec: 'AVC', range: 'SDR', min: 1080, max: 1080 }, { codec: 'HEVC', range: 'SDR', min: 1080, max: 1080 },
      { codec: 'AVC', range: 'SDR', min: 720, max: 720 }, { codec: 'HEVC', range: 'SDR', min: 720, max: 720 }] },
    { name: 'Archival', steps: [{ codec: '', range: '', min: 0, max: 0 }] },
  ],
};
// config.series[tvdb].ladder and .skip_upgrades on the units data-v5.js already has
Object.assign(DATA.state.config.series[445535], { ladder: '1080p' });
Object.assign(DATA.state.config.series[383203], { skip_upgrades: true });
Object.assign(DATA.state.config.series[392768], { ladder: 'off' });

// GET /api/upgrades (upgrades, web.py:7241): the last check's finds across the main Sonarr, and the check going on.
// Items as upgrade_item (web.py:6869) writes them: file is file_label (track_label, sync.py:4768, then " from {group}" when there is one),
// better is track_label; running: being replaced now.
const upItem = (tvdbId, series, ladder, e, file, group, fileStep, better, betterStep, running = false) =>
  ({ episodeId: e.id, tvdbId, series, ladder, sxxeyy: e.sxxeyy, title: e.title, file, group, fileStep, better, betterStep, running });
DATA.upgradesAll = {
  scan: { running: false, done: 0, total: 0, series: '', errors: 0, sonarr: '', stopping: false },
  checked: '2026-12-04T11:00:00Z', stopped: false, seriesChecked: {},
  items: [
    ...[1, 2, 3].map(n => upItem(372264, 'Slow Horses', 'Apple TV Best', { id: SHE(5, n).id, sxxeyy: `S05E0${n}`, title: SHE(5, n).title },
      '2160p HEVC SDR from NTb', 'NTb', 3, '2160p HEVC DV', 1)),
    upItem(372264, 'Slow Horses', 'Apple TV Best', { id: SHE(6, 2).id, sxxeyy: 'S06E02', title: SHE(6, 2).title }, '2160p HEVC HDR10', null, 2, '2160p HEVC DV', 1),
    upItem(371980, 'Severance', 'Apple TV Best', { id: 1201, sxxeyy: 'S02E01', title: 'Hello, Ms. Cobel' }, '2160p HEVC HDR10 from FLUX', 'FLUX', 2, '2160p HEVC DV', 1),
    upItem(371980, 'Severance', 'Apple TV Best', { id: 1202, sxxeyy: 'S02E02', title: 'Goodbye, Mrs. Selvig' }, '2160p HEVC HDR10 from FLUX', 'FLUX', 2, '2160p HEVC DV', 1, true),
    upItem(397060, 'Wednesday', '4K, then 1080p', { id: 3201, sxxeyy: 'S02E01', title: 'Here We Woe Again' }, '1080p AVC SDR', null, 4, '2160p HEVC DV', 1),
  ],
};
// GET /api/upgrades/groups (upgrade_groups, web.py:7012)
DATA.groups = { groups: [{ group: 'NTb', where: 'Download options', series: [372264, 371980, 383203] },
  { group: 'DS', where: "Downloader's downstream.yaml (dl:)", series: [397060, 393189] }], none: [445535, 400187, 397424, 392768] };

// GET /api/languages (languages, web.py:7099); items as scan_languages writes them (web.py:7079), waiting from UPGRADES_FILE
DATA.languages = {
  scan: { running: false, done: 0, total: 0, series: '', errors: 0 }, checked: '2026-12-05T01:12:00Z', stopped: false,
  items: [
    { tvdbId: 396423, series: '모범택시', episodeId: 9301, season: 3, number: 1, sxxeyy: 'S03E01', file: 'Taxi.Driver.S03E01.1080p.WEB-DL.mkv', audio: ['ko'], forced: [], lacks: 'preferred', want: 'en', waiting: false },
    { tvdbId: 396423, series: '모범택시', episodeId: 9302, season: 3, number: 2, sxxeyy: 'S03E02', file: 'Taxi.Driver.S03E02.1080p.WEB-DL.mkv', audio: ['ko'], forced: [], lacks: 'preferred', want: 'en', waiting: true },
    { tvdbId: 393189, series: 'Andor', episodeId: 5203, season: 2, number: 3, sxxeyy: 'S02E03', file: 'Andor.S02E03.2160p.DSNP.WEB-DL.mkv', audio: ['es-419'], forced: ['es-419'], lacks: 'accepted', want: 'en, orig', waiting: false },
    { tvdbId: 445535, series: 'Population: 11', episodeId: 7002, season: 1, number: 2, sxxeyy: 'S01E02', file: 'Population.11.S01E02.1080p.STAN.mkv', audio: ['fr'], forced: [], lacks: 'accepted', want: 'en, orig', waiting: false },
  ],
};
// GET /api/inbox (inbox, web.py:6052): only items whose action is confirm-audio and not done (sync.py ask_audio, :4362)
const audioQ = (ep, svc, label, file) => ({ id: `q${ep}`, at: '2026-12-05T02:40:00Z', level: 'warning', title: `Audio to add: ${label}`,
  message: '', action: { kind: 'confirm-audio', id: `audio:${ep}`, episode: ep, service: svc, label,
    text: `The en audio is on ${svc}, but the file you have (${file}) doesn't say it comes from ${svc}. If its source is another one, the added audio may be a few seconds out of step; another team's release of the same stream is fine. Add the audio to it, or download the whole episode again?` } });
DATA.inbox = { items: [audioQ(4402, 'iP', 'Blue Lights S04E02', 'Blue.Lights.S04E02.1080p.HDTV.x264-ORGANiC.mkv')], read_at: '', unread: 1 };
// GET /api/busy (busy, web.py:7732) plus this batch's one backend addition, made with its test by #459: audio_questions, the number of
// inbox items whose action.kind is confirm-audio and not done (web.py:6066, sync.py:4362). Every screen already asks for /api/busy,
// so the Downloads badge counts the questions with no other call. Here it starts equal to the fake inbox above.
DATA.busy.audio_questions = DATA.inbox.items.filter(i => i.action.kind === 'confirm-audio' && !i.action.done).length;

// GET /api/library/browse?side=sonarr|local&path= (library_browse, web.py:7165): {path, parent, dirs}
DATA.browse = { path: '/library', parent: '/', dirs: ['/library/Anime', '/library/Documentaries', '/library/TV', '/library/TV (4K)'] };
// GET /api/library/check (library_test → library_check, web.py:7202)
DATA.libraryOk = { roots: ['/tv'], ok: true, common: '', why: '', sonarr_path: '/tv/Slow Horses/Season 6/Slow Horses - S06E03 - Resurrection.mkv',
  local_path: '/library/Slow Horses/Season 6/Slow Horses - S06E03 - Resurrection.mkv' };
DATA.libraryBad = { roots: ['/tv'], ok: false, common: '', why: '', sonarr_path: '/tv/Slow Horses/Season 6/Slow Horses - S06E03 - Resurrection.mkv',
  local_path: '/media/Slow Horses/Season 6/Slow Horses - S06E03 - Resurrection.mkv', guess: { sonarr_root: '/tv', local_root: '/library/TV' } };

// GET /api/calendar?start=YYYY-MM-DD&days=7 (calendar, web.py:4462): describe_episode (web.py:4401) per episode, all_series.
// release: DownStream's own slot (sync.py release_slot) where the series has a release time. PASS-THROUGH: none; art comes from /api/state.
let calId = 80000;
const cal = (tvdbId, sxxeyy, title, air, o = {}) => {
  const show = DATA.state.config.series[tvdbId], s = DATA.state.series.find(x => x.tvdbId === tvdbId);
  return { episodeId: ++calId, tvdbId, series: s.title, sxxeyy, title, airDateUtc: air, hasFile: false,
    ...(show ? { managed: true, service: show.service, serviceEpisode: sxxeyy, waitingImport: false, firstTry: o.release || null, release: o.release || null,
      command: null, run: null } : { managed: false }), ...o };
};
DATA.calendar = [
  cal(353546, 'S03E52', 'Surprise!', '2026-12-04T23:00:00Z', { hasFile: true }),
  cal(445535, 'S01E07', 'The Big Smoke', '2026-12-05T09:00:00Z', { release: '2026-12-05T09:00:00Z' }),
  cal(400187, 'S04E03', 'Hush', '2026-12-05T10:00:00Z', { release: '2026-12-05T21:00:00Z' }),
  cal(396423, 'S03E05', 'Episode 5', '2026-12-06T12:50:00Z'),
  cal(393813, 'S03E04', 'Fever Pitch', '2026-12-06T09:30:00Z'),
  cal(397060, 'S02E07', 'Woe Thyself', '2026-12-08T08:00:00Z', { release: '2026-12-08T08:00:00Z' }),
  cal(371980, 'S03E01', 'TBA', '2026-12-08T02:00:00Z'),
  cal(423058, 'S02E01', 'The Tide Line', '2026-12-10T09:30:00Z', { finale: undefined }),
  cal(383203, 'S04E02', 'Sweet Caroline', '2026-12-10T02:00:00Z'),
  cal(367506, 'S03E08', 'The Last Ship', '2026-12-11T02:00:00Z', { finale: 'midseason' }),
].map(e => (e.finale === undefined && delete e.finale, e));
// The page after: GET /api/calendar?start=2026-12-12&days=7
DATA.calendarNext = [cal(397424, 'S03E01', 'TBA', '2026-12-14T01:00:00Z', { release: '2026-12-15T06:00:00Z' }),
  cal(445535, 'S01E08', 'Dingo Fence', '2026-12-12T09:00:00Z', { release: '2026-12-12T09:00:00Z', finale: 'season' })];
// GET /api/schedule (schedule, web.py:4437): the next sync and the late episodes it will retry
// nextSync: next_sync (web.py:2211) is on the hour: 16:00 in Melbourne
DATA.schedule = { nextSync: '2026-12-05T05:00:00Z', missing: [
  { ...cal(397424, 'S02E08', 'Handsome Touched Me', '2026-11-30T02:00:00Z', { release: '2026-12-01T06:00:00Z' }), firstTry: null, run: '20261205-023902-397424-S02E08' },
  { ...cal(445535, 'S01E06', 'Brittany', '2026-11-28T09:00:00Z', { release: '2026-11-28T09:00:00Z' }), firstTry: null },
] };

// GET /api/missing?days= (missing, web.py:7342) answers {items: [...]}: these are its items, oldest first (missing_of_managed, web.py:6762)
DATA.missing = [
  { episodeId: 5202, tvdbId: 393189, series: 'Andor', aired: '2025-04-22T01:00:00Z', sxxeyy: 'S02E02', title: 'Sagrona Teema' },
  { episodeId: 5204, tvdbId: 393189, series: 'Andor', aired: '2025-04-29T01:00:00Z', sxxeyy: 'S02E04', title: 'Ever Been to Ghorman?' },
  { episodeId: 5205, tvdbId: 393189, series: 'Andor', aired: '2025-04-29T01:00:00Z', sxxeyy: 'S02E05', title: 'I Have Friends Everywhere' },
  { episodeId: 3204, tvdbId: 397060, series: 'Wednesday', aired: '2025-08-06T07:00:00Z', sxxeyy: 'S02E04', title: 'If These Woes Could Talk' },
  { episodeId: 9202, tvdbId: 392768, series: 'Bump', aired: '2025-12-01T09:00:00Z', sxxeyy: 'S05E02', title: 'Lucky' },
  { episodeId: 9203, tvdbId: 392768, series: 'Bump', aired: '2025-12-01T09:00:00Z', sxxeyy: 'S05E03', title: 'The Swap' },
  { episodeId: SHE(6, 5).id, tvdbId: 372264, series: 'Slow Horses', aired: SHE(6, 5).airDateUtc, sxxeyy: 'S06E05', title: SHE(6, 5).title },
  { episodeId: SHE(6, 6).id, tvdbId: 372264, series: 'Slow Horses', aired: SHE(6, 6).airDateUtc, sxxeyy: 'S06E06', title: SHE(6, 6).title },
  { episodeId: 6208, tvdbId: 397424, series: 'Landman', aired: '2026-11-30T02:00:00Z', sxxeyy: 'S02E08', title: 'Handsome Touched Me' },
  { episodeId: 7006, tvdbId: 445535, series: 'Population: 11', aired: '2026-11-28T09:00:00Z', sxxeyy: 'S01E06', title: 'Brittany' },
];

// GET /api/stats (stats → stats_of, web.py:7673): the last 30 days, 8 weeks (Monday first, local), each service
DATA.stats = {
  month: { downloaded: 46, failed: 5, kept: 2, success: 90, average: 251 },
  weeks: [['2026-10-12', 9, 0, 0], ['2026-10-19', 12, 1, 0], ['2026-10-26', 7, 0, 1], ['2026-11-02', 14, 2, 0], ['2026-11-09', 10, 0, 0],
    ['2026-11-16', 11, 1, 1], ['2026-11-23', 13, 2, 0], ['2026-11-30', 8, 2, 1]].map(([start, downloaded, failed, kept]) => ({ start, downloaded, failed, kept })),
  services: [
    { service: 'ATVP', downloaded: 31, failed: 0, kept: 1, last_success: '2026-12-04T22:12:40Z', success: 100, average: 312 },
    { service: 'STAN', downloaded: 22, failed: 1, kept: 0, last_success: '2026-12-05T03:02:10Z', success: 96, average: 148 },
    { service: 'NF', downloaded: 18, failed: 2, kept: 1, last_success: '2026-12-01T19:20:00Z', success: 90, average: 205 },
    { service: 'DSNP', downloaded: 9, failed: 3, kept: 0, last_success: '2026-12-05T02:21:58Z', success: 75, average: 266 },
    { service: 'PMTP', downloaded: 4, failed: 2, kept: 0, last_success: '2026-11-24T06:40:00Z', success: 67, average: 340 },
    { service: 'iP', downloaded: 0, failed: 0, kept: 1, last_success: null, success: null, average: null },
  ],
  since: '2026-10-12T08:10:00Z',  // the oldest card: weeks and services count the same 95 cards (84 downloaded, 8 failed, 3 kept)
};

// GET /api/cdm (list_cdm → cdm_state, web.py:3325): devices (cdm.describe, cdm.py:135) with used_by, info (CDM_DEVICE_INFO keys,
// from serve) and the last test; remote (cdm.remote_view, cdm.py:1117: never the secret, only has_secret); map; routes; read_only.
// read_only (cdm.py:565): the devices can't be changed in place; details_error (web.py:3333): why serve couldn't describe or test them
DATA.cdm = {
  folder: '/downstream-config', read_only: false, details_error: null, services: ['AMZN', 'ATVP', 'DSNP', 'NF', 'PMTP', 'STAN', 'iP'],
  devices: [
    { name: 'pixel6_l3', kind: 'Widevine', level: 'L3', type: 'Android', folder: false, size: 5820, routable: true, used_by: ['ATVP', 'NF', 'STAN', 'default'],
      info: { company: 'Google', model: 'Pixel 6', system_id: 22590, level: 'L3', created: '2025-02-11T00:00:00Z' },
      test: { ok: true, revoked: false, error: null, keys: 4, at: '2026-12-05T01:20:00Z' } },
    { name: 'chromecast_l3', kind: 'Widevine', level: 'L3', type: 'Android', folder: false, size: 5812, routable: true, used_by: [],
      info: { company: 'Google', model: 'Chromecast', system_id: 8159, level: 'L3' },
      test: { ok: false, revoked: true, error: 'The device is revoked: the licence server refused it', keys: 0, at: '2026-12-03T09:10:00Z' } },
    { name: 'hisense_sl2000', kind: 'PlayReady', level: 'SL2000', type: '', folder: false, size: 9411, routable: true, used_by: ['AMZN', 'ATVP'],
      info: { company: 'Hisense', model: 'Smart TV', level: 'SL2000', expires: '2027-03-01T00:00:00Z', reprovisionable: true }, test: null },
  ],
  remote: [{ name: 'decryptlabs', kind: 'Widevine', type: 'decrypt_labs', label: 'Decrypt Labs', editable: true, has_secret: true,
    host: 'https://keyxtractor.decryptlabs.com', device_name: 'L1', used_by: ['DSNP'] }],
  map: { default: 'pixel6_l3', NF: 'pixel6_l3', STAN: 'pixel6_l3', AMZN: 'hisense_sl2000', DSNP: 'decryptlabs' },
  routes: {
    default: { service: 'default', widevine: 'pixel6_l3', playready: null, preferred: null, advanced: false, no_cdm: false, devices: ['pixel6_l3'] },
    NF: { service: 'NF', widevine: 'pixel6_l3', playready: null, preferred: null, advanced: false, no_cdm: false, devices: ['pixel6_l3'] },
    STAN: { service: 'STAN', widevine: 'pixel6_l3', playready: null, preferred: null, advanced: false, no_cdm: false, devices: ['pixel6_l3'] },
    AMZN: { service: 'AMZN', widevine: null, playready: 'hisense_sl2000', preferred: null, advanced: false, no_cdm: false, devices: ['hisense_sl2000'] },
    DSNP: { service: 'DSNP', widevine: 'decryptlabs', playready: null, preferred: null, advanced: false, no_cdm: false, devices: ['decryptlabs'] },
    iP: { service: 'iP', widevine: null, playready: null, preferred: null, advanced: false, no_cdm: true, devices: [] },
    ATVP: { service: 'ATVP', widevine: 'pixel6_l3', playready: 'hisense_sl2000', preferred: null, advanced: true, no_cdm: false, devices: ['pixel6_l3', 'hisense_sl2000'] },
  },
};

// GET /api/status?full=1 (status, web.py:3024): the health envelope's downloader part (downloader_health, web.py:2782), flattened here:
// version, jobs, errors, sessions, caps (always four, web.py:3099), tools
DATA.downloaderFull = {
  mode: 'remote', ok: true, address: 'http://downloader:8786', version: '6.1.0', latest: '6.2.0', services: 12, checked: '2026-12-05T03:58:00Z',
  queue: { downloading: 2, queued: 1 },
  jobs: [{ id: '7d1c9a2e-4b1f-4c55-9d0e-2a6b1f3c8e01', service: 'ATVP', title: 'Slow Horses S06E04', status: 'downloading', progress: 64 },
    { id: 'a90f2b11-77c3-4e0a-b2d4-5e1c0f9a4d27', service: 'NF', title: 'Wednesday S02E03', status: 'downloading', progress: 100 },
    { id: 'c3e47d55-0a19-4f62-8b3e-91d2f6a7b508', service: 'ATVP', title: 'Slow Horses S06E05', status: 'queued', progress: 0 }],
  errors: { DSNP: 3, PMTP: 2 }, sessions: [],
  caps: [{ name: 'Download questions', ok: true, why: 'Needs Downloader 6' }, { name: '--remote', ok: true, why: 'Needs Downloader after 6.0.0' },
    { name: 'Remote logins', ok: false, why: 'Needs Downloader after 6.0.0' }, { name: 'Dashboard', ok: true, why: 'Needs serve: dashboard: key:' }],
  tools: [{ name: 'ffmpeg', installed: true, required: true }, { name: 'mkvmerge', installed: true, required: true }, { name: 'shaka-packager', installed: true, required: true },
    { name: 'dovi_tool', installed: false, required: false }, { name: 'mkvmerge (for DownStream)', installed: true, required: true },
    { name: 'mkvpropedit (for DownStream)', installed: true, required: true }],
};
// GET /api/downloader/log (downloader_log, web.py:3889): {log}, at most 400 lines
DATA.downloaderLog = `14:58:02 INFO downstream.downloader.serve: GET /api/download/jobs 200
14:58:40 INFO downstream.services.ATVP: Slow Horses S06E04: 3 of 5 tracks
14:59:11 WARNING downstream.services.DSNP: token refresh failed, signing in again
14:59:12 ERROR downstream.services.DSNP: 401 Unauthorized from disney.api.edge.bamgrid.com
15:00:03 INFO downstream.downloader.serve: job a90f2b11 muxing
15:00:05 INFO downloader.core.tracks: Wednesday S02E03: muxing 1.21 of 1.90 GB`;

// POST /api/downloader/config-file/open (downloader_yaml, web.py:3739): {text, base, path, versions}
DATA.yaml = { path: '/downstream-config/downstream.yaml', base: '3f9a1c07be52d8e4', text: `# downstream.yaml
directories:
  downloads: /downloads
  temp: /tmp/downloader

serve:
  host: 0.0.0.0
  port: 8786
  dashboard:
    key: !secret dashboard_key
  users:
    downstream:
      server_proxy: true

dl:
  tag: DS
  sub_format: srt
  workers: 4

cdm:
  default: pixel6_l3
  NF: pixel6_l3
  STAN: pixel6_l3
  AMZN: hisense_sl2000
  DSNP: decryptlabs
  iP: none
  ATVP:
    widevine: pixel6_l3
    playready: hisense_sl2000

remote_cdm:
  - name: decryptlabs
    type: decrypt_labs
    host: https://keyxtractor.decryptlabs.com
    device_name: L1
    secret: !secret decryptlabs

proxy_providers:
  basic:
    AU: http://proxy.lan:8888
`, versions: [{ id: '20261204-221012-118204', at: '2026-12-04T22:10:12Z', size: 1102 }, { id: '20261201-090233-551930', at: '2026-12-01T09:02:33Z', size: 1068 },
    { id: '20261120-180540-004112', at: '2026-11-20T18:05:40Z', size: 990 }] };

// GET /api/state backups (backups_info, web.py:3612): names, times and sizes only; offsite: the last send (web.py:3623)
DATA.backupsInfo = { count: 3, folder: '/data/backups', latest: '2026-12-04T16:00:00Z', offsite: { ok: true, name: 'downstream-2026-12-05-0300.yaml', at: '2026-12-04T16:00:12Z' },
  saved: [{ name: 'downstream-2026-12-05-0300.yaml', at: '2026-12-04T16:00:00Z', size: 18930 }, { name: 'downstream-2026-11-28-0300.yaml', at: '2026-11-27T16:00:00Z', size: 18720 },
    { name: 'downstream-2026-11-21-0300.yaml', at: '2026-11-20T16:00:00Z', size: 18410 }] };

// GET /api/suggest/{tmdb_id} (suggest, web.py:2015): {links, brands, checked}. Links reach the page only for installed services
// (installed_links, web.py:2195), kind native, section stream | free | ads; brands: installed services a Channel listing names (web.py:244)
DATA.suggest = { checked: '2026-12-02T08:00:00Z', brands: [], links: [
  { service: 'AMZN', url: 'https://www.primevideo.com/detail/0QN8OAYNT0QTOVF3B5Q8F4RKTE', country: 'AU', provider: 'Amazon Prime Video', site: 'www.primevideo.com', kind: 'native', section: 'stream' },
] };
// tmdb_id is a PASS-THROUGH on /api/state's series (Sonarr's SeriesResource tmdbId)
