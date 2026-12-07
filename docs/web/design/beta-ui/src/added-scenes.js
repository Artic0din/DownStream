/* ---------- Brought-back screens: every state, for the boards, the screen page and the prototype ---------- */
// Changes made inside f to the config and the series' settings are undone in place: C, SET and the series objects stay the ones the code holds
const restoreIn = (o, was) => { for (const k of Object.keys(o)) delete o[k]; return Object.assign(o, was); };
const ADDED_KEEP = f => { const c = structuredClone(C), ser = structuredClone(S.config.series);
  try { return f(); } finally { const st = c.settings; delete c.settings; restoreIn(C, c); C.settings = restoreIn(SET, st); restoreIn(S.config.series, ser); } };
const up = n => DATA.upgradesAll.items.filter(i => !i.running).slice(0, n).map(i => i.episodeId);
const R429 = 'Too many downloads requested at once: wait for some to finish';  // jobs.py capacity refusal
const LIB_FAIL = 'Sonarr did not list /tv: Connection refused. Check that Sonarr is running, then try again.';
const DEV = name => DATA.cdm.devices.find(d => d.name === name);
const yamlBad = () => DATA.yaml.text.replace('  default: pixel6_l3', '  default: "pixel6_l3');
const yamlEdit = () => DATA.yaml.text.replace('workers: 4', 'workers: 3');
// Server texts this batch shows. Places named are written as this interface has them (#465); two read badly here and show the
// wording the issue that builds the screen puts on the server (listed in the report with their handlers)
const UNREACHABLE = 'downstream-dl serve is unreachable at http://downloader:8786: Connection refused';            // backend.py:470
const CACHE_RUNNING = () => `${svcName('ATVP')} is downloading: clear its cache once it is done`;             // proposed for web.py:3849
const CACHE_UNMOUNTED = "DownStream cannot see Downloader's Cache folder: mount it and set its path in Settings › Downloader (CACHE_DIR with Docker)";
const YAML_CHANGED = 'downstream.yaml changed since you opened it (Services › Devices writes to it too): open it again';  // web.py:3770, #465
const SPREAD_RANGE = 'Spread Rechecks must be between 0 and 90';                                               // proposed for web.py:1919
const RECHECK_CLASH = 'Check automatically every 30 days is not shorter than Ask again after (30 days): each check would ask the service about every episode again. Use fewer days.';

/* Stress: a long-titled series without art, many rows, long names */
const LONG_T = 'The Remarkably Long and Winding Chronicles of the Southern Lighthouse Keepers';
function stressed(f) {
  const s = { id: 900101, tvdbId: 900101, title: LONG_T, year: 2025, status: 'continuing', network: 'Stan', poster: null, fanart: null, clearlogo: null, missing: 40 };
  S.series.push(s); S.config.series[s.tvdbId] = { service: 'STAN', title: 'https://www.stan.com.au/watch/900101', ladder: 'Archival' };
  try { return f(s); } finally { S.series.pop(); delete S.config.series[s.tvdbId]; }
}
const nOf = (n, f) => Array.from({ length: n }, (_, i) => f(i + 1));
const stressCatchup = () => stressed(s => catchup({ items: [...nOf(14, i => ({ episodeId: 990000 + i, tvdbId: s.tvdbId, series: s.title, aired: '2025-03-01T09:00:00Z',
  sxxeyy: `S01E${String(i).padStart(2, '0')}`, title: i === 2 ? 'An Exceptionally Long Episode Title That Keeps Going Past Where Most Titles End' : i === 3 ? 'TBA' : `Episode ${i}` })),
  ...DATA.missing.slice(0, 2)], sel: [990001, 990002] }));
const stressUpgrades = () => stressed(s => withU({ items: [...nOf(6, i => ({ episodeId: 991000 + i, tvdbId: s.tvdbId, series: s.title, ladder: 'Archival', sxxeyy: `S01E0${i}`,
  title: i === 1 ? 'An Exceptionally Long Episode Title That Keeps Going Past Where Most Titles End' : `Episode ${i}`,
  file: '720p AVC SDR from NTb', group: 'NTb', fileStep: 3, better: '2160p HEVC DV + HDR10', betterStep: 1, running: i === 2 })),
  ...DATA.upgradesAll.items] }, () => upgrades({ sel: [991001] })));
const stressSchedule = () => stressed(s => schedule({ list: [...DATA.calendar, ...nOf(7, i => ({ ...DATA.calendar[1], episodeId: 992000 + i, tvdbId: s.tvdbId, series: s.title,
  sxxeyy: `S01E0${i}`, title: i === 1 ? 'An Exceptionally Long Episode Title That Keeps Going Past Where Most Titles End' : 'TBA',
  airDateUtc: `2026-12-0${5 + (i % 3)}T0${i}:15:00Z`, release: null }))], sch: { nextSync: DATA.schedule.nextSync, missing: [...DATA.schedule.missing,
  { ...DATA.schedule.missing[1], tvdbId: s.tvdbId, series: s.title, title: 'An Exceptionally Long Episode Title That Keeps Going Past Where Most Titles End', run: null }] } }));
const stressQuality = () => ADDED_KEEP(() => { C.quality_ladders.push({ name: 'Everything Up to 4K, Then Whatever Is Left', steps: nOf(9, i => ({ codec: ['HEVC', 'AVC', 'AV1'][i % 3],
  range: ['DV', 'HYBRID', 'HDR10P', 'SDR'][i % 4], min: [2160, 1080, 720][i % 3], max: [0, 1080, 720][i % 3], max_kbps: i % 2 ? 24000 : 0 })) }); return quality(); });
const stressLadder = () => ADDED_KEEP(() => { C.quality_ladders.push({ name: 'Everything Up to 4K, Then Whatever Is Left', steps: nOf(6, () => ({ codec: 'HEVC', range: 'HYBRID',
  min: 2160, max: 0, max_kbps: 120000 })) }); return ladderEdit(C.quality_ladders.length - 1); });
const stressDevices = () => withCdm({ devices: [...DATA.cdm.devices, { ...DEV('pixel6_l3'), name: 'samsung_galaxy_tab_s9_ultra_android14_widevine_l3_backup_2026', used_by: [], test: null, info: null }],
  remote: [...DATA.cdm.remote, { ...DATA.cdm.remote[0], name: 'decrypt_labs_secondary_account_for_the_4k_sonarr', host: 'https://keyserver.a-very-long-subdomain.example.net:8443/api/v2/decrypt', used_by: [] }] }, () => devices());
// weeks and services count the same cards: the big service's numbers go into the weeks too
const stressStats = () => stats({ ...DATA.stats, month: { downloaded: 1250, failed: 316, kept: 49, success: 80, average: 7240 },
  weeks: DATA.stats.weeks.map((w, i) => i < 5 ? { ...w, downloaded: 0, failed: 0, kept: 0 } : i === 7 ? { ...w, downloaded: w.downloaded + 1204, failed: w.failed + 311, kept: w.kept + 47 } : w),
  services: [...DATA.stats.services, { service: 'CRKL', downloaded: 1204, failed: 311, kept: 47, last_success: '2026-12-05T03:59:00Z', success: 79, average: 7240 }] });
const stressLanguages = () => stressed(s => withL({ items: [...nOf(5, i => ({ tvdbId: s.tvdbId, series: s.title, episodeId: 993000 + i, season: 1, number: i, sxxeyy: `S01E0${i}`,
  file: `${s.title} - S01E0${i} - An Exceptionally Long Episode Title [WEBDL-2160p][DV HDR10][EAC3 Atmos 5.1]-FLUX.mkv`,
  audio: ['ko', 'ja', 'zh', 'de', 'it'], forced: ['en'], lacks: 'accepted', want: 'en, orig', waiting: false })), ...DATA.languages.items] }, () => languages({ sel: [993001] })));
const stressYaml = () => yamlPage({ text: DATA.yaml.text + `\nremote_cdm:\n  - name: decrypt_labs_secondary_account_for_the_4k_sonarr\n    host: https://keyserver.a-very-long-subdomain.example.net:8443/api/v2/decrypt/with/a/path/that/does/not/wrap/because/yaml/lines/must/not/wrap\n` + nOf(40, i => `# line ${i}`).join('\n'), caret: [96, 112] });
const stressBackups = () => backups({ B: { ...DATA.backupsInfo, saved: nOf(14, i => ({ name: `downstream-2026-11-${String(30 - i).padStart(2, '0')}-0300.yaml`, at: `2026-11-${String(30 - i).padStart(2, '0')}T16:00:00Z`, size: 18000 + i * 311 })) } });
const withSuggest = (o, f) => { const keep = DATA.suggest; DATA.suggest = { ...keep, ...o }; try { return f(); } finally { DATA.suggest = keep; } };
const stressWhere = () => withSuggest({ brands: ['iP', 'PMTP'], links: [...DATA.suggest.links,
  { service: 'STAN', url: 'https://www.stan.com.au/watch/the-lord-of-the-rings-the-rings-of-power-a-very-long-address', country: 'AU', provider: 'Stan', site: 'www.stan.com.au', kind: 'native', section: 'stream' },
  { service: 'NF', url: 'https://www.netflix.com/title/81000000', country: 'AU', provider: 'Netflix basic with Ads', site: 'www.netflix.com', kind: 'native', section: 'ads' }] }, () => setupSeries());
const withWW = (st, f) => { WW_STATE = st; try { return f(); } finally { WW_STATE = ''; } };
/* Break: the cases stress doesn't reach (break skill): one item, a hundred, nothing to choose from */
const pad2 = n => String(n).padStart(2, '0');
const breakCatchup100 = () => stressed(s => catchup({ items: nOf(100, i => ({ episodeId: 994000 + i, tvdbId: s.tvdbId, series: s.title, aired: '2024-01-01T09:00:00Z',
  sxxeyy: `S${pad2(Math.ceil(i / 10))}E${pad2((i - 1) % 10 + 1)}`, title: `Episode ${i}` })), sel: nOf(100, i => 994000 + i) }));
const breakUpgrades100 = () => stressed(s => withU({ items: nOf(100, i => ({ episodeId: 995000 + i, tvdbId: s.tvdbId, series: s.title, ladder: 'Archival',
  sxxeyy: `S${pad2(Math.ceil(i / 10))}E${pad2((i - 1) % 10 + 1)}`, title: `Episode ${i}`, file: '1080p AVC SDR', group: '', fileStep: 2, better: '2160p HEVC SDR', betterStep: 1, running: false })) }, () => upgrades()));
const breakNoLadders = () => ADDED_KEEP(() => { C.quality_ladders.length = 0; SET.quality_ladder = ''; SET.sonarrs.forEach(o => { o.quality_ladder = ''; });
  Object.values(C.service_defaults).forEach(d => { delete d.ladder; }); Object.values(S.config.series).forEach(u => { delete u.ladder; }); return quality(); });
const breakDevices12 = () => withCdm({ devices: nOf(12, i => ({ ...DEV('pixel6_l3'), name: `device_${pad2(i)}_l3`, used_by: i === 1 ? ['NF', 'default'] : [],
  test: i % 4 === 0 ? { ok: false, revoked: true, error: 'The device is revoked: the licence server refused it', keys: 0, at: '2026-12-03T01:00:00Z' } : DEV('pixel6_l3').test })) }, () => devices());
const breakJobs25 = () => { const U = DATA.downloaderFull, keep = U.jobs; U.jobs = nOf(25, i => ({ id: `job-${i}`, service: ['ATVP', 'NF', 'STAN'][i % 3],
  title: i === 1 ? `${LONG_T} S01E01` : `Slow Horses S0${1 + (i % 6)}E0${1 + (i % 6)}`, status: i < 4 ? 'downloading' : 'queued', progress: i < 4 ? i * 21 : 0 }));
  try { return downloader(); } finally { U.jobs = keep; } };
const yamlPw = (title, action, o) => yamlPage({ text: yamlEdit(), overlay: pwSheet2(title, action, o) });

const ADDED_SCREENS = {
  // Schedule
  'schedule': ['This week: up next, next sync, late, by day, a mid-season finale', () => schedule()],
  'schedule-later': ['A later week, a season finale', () => schedule({ list: DATA.calendarNext, start: '2026-12-12', later: true })],
  'schedule-hidden': ['Hide a series', () => schedule({ overlay: hiddenSheet() })],
  'schedule-nolate': ['Nothing late', () => schedule({ sch: { ...DATA.schedule, missing: [] } })],
  'schedule-empty': ['A week with nothing airing', () => schedule({ list: [], start: '2026-12-19', later: true, sch: { ...DATA.schedule, missing: [] } })],
  'schedule-loading': ['Loading', scheduleLoading], 'schedule-error': ['Sonarr can’t be reached (502)', scheduleError],
  // Downloads hub and its pages
  'downloads-hub': ['Downloads: the ways out', () => downloads()],
  'catchup': ['Missing episodes, two picked', () => catchup({ sel: [5202, 5204] })],
  'catchup-allpicked': ['A series all picked: Deselect All', () => catchup({ sel: [5202, 5204, 5205] })],
  'catchup-filtered': ['Aired in the last 30 days', () => catchup({ items: DATA.missing.filter(m => m.aired >= '2026-11-05'), days: '30' })],
  'catchup-loading': ['Loading', () => catchup({ loading: true })],
  'catchup-empty': ['Caught up', () => catchup({ items: [] })], 'catchup-empty-days': ['Nothing in 7 days, back to All Time', () => catchup({ items: [], days: '7' })],
  'catchup-refused': ['Download refused (429)', () => catchup({ sel: [5202, 5204], refused: R429 })], 'catchup-error': ['Sonarr can’t be reached (502)', catchupError],
  'upgrades': ['Upgrades across series, one picked, two not checked', () => upgrades({ sel: up(1) })],
  'upgrades-checking': ['A check running, Stop', () => withU({ scan: { running: true, series: 'Severance', done: 5, total: 9 } }, () => upgrades())],
  'upgrades-stopping': ['Stopping', () => withU({ scan: { running: true, series: 'Severance', done: 5, total: 9, stopping: true } }, () => upgrades())],
  'upgrades-refused': ['Check refused (409)', () => upgrades({ checkRefused: 'A check of 4K is running: Severance. Try again once it ends.' })],
  'upgrades-dl-refused': ['Download refused (429)', () => upgrades({ sel: up(3), refused: R429 })],
  'upgrades-none': ['Checked, none', () => withU({ items: [] }, () => upgrades())],
  'upgrades-never': ['Never checked', () => withU({ items: [], checked: null }, () => upgrades())],
  'upgrades-noladder': ['No default ladder: those series not checked', () => ADDED_KEEP(() => { SET.quality_ladder = '';
    return withU({ items: DATA.upgradesAll.items.filter(i => ladderOf(i.tvdbId).name) }, () => upgrades()); })],
  'upgrades-error': ['Error', upgradesError],
  'languages': ['A question, both kinds of row', () => languages({ sel: [DATA.languages.items[0].episodeId] })],
  'languages-answering': ['Answer sending', () => languages({ q: { 4402: { state: 'add' } } })],
  'languages-gone': ['Answer no longer wanted (404)', () => languages({ q: { 4402: { gone: true } } })],
  'languages-checking': ['A check running, Stop', () => withL({ scan: { running: true, series: 'Andor', done: 3, total: 9 } }, () => languages({ qs: [] }))],
  'languages-refused': ['Check refused (502)', () => languages({ qs: [], checkRefused: SONARR_DOWN })],
  'languages-dl-refused': ['Download Again refused (429)', () => languages({ qs: [], sel: [DATA.languages.items[2].episodeId], refused: R429 })],
  'languages-none': ['Checked, none', () => withL({ items: [] }, () => languages({ qs: [] }))],
  'languages-never': ['Never checked', () => withL({ items: [], checked: null }, () => languages({ qs: [] }))],
  'languages-nosetting': ['No languages set', () => languages({ noSetting: true })],
  'stats': ['Stats', () => stats()], 'stats-loading': ['Loading', statsLoading], 'stats-error': ['Error', statsError],
  'stats-empty': ['No history yet', () => stats({ month: { downloaded: 0, failed: 0, kept: 0, success: null, average: null }, weeks: DATA.stats.weeks.map(w => ({ ...w, downloaded: 0, failed: 0, kept: 0 })), services: [], since: null })],
  // Settings › Quality
  'quality': ['Ladders, upgrades, who uses which', () => quality()],
  'quality-edited': ['Edited', () => quality({ dirty: true })],
  'quality-refused': ['Save refused: a number out of range (400)', () => quality({ dirty: true, refused: SPREAD_RANGE })],
  'quality-clash': ['Save refused: Check Every not shorter (400)', () => quality({ dirty: true, refused: RECHECK_CLASH })],
  'quality-stale': ['Save refused: changed elsewhere (409)', () => quality({ dirty: true, refused: STALE })],
  'ladder': ['A ladder', () => ladderEdit(1)], 'ladder-new': ['New ladder, no name yet', () => ladderEdit(0, { fresh: true })],
  'ladder-moved': ['Step moved, unsaved', () => ladderEdit(1, { steps: [C.quality_ladders[1].steps[1], C.quality_ladders[1].steps[0], C.quality_ladders[1].steps[2]], dirty: true })],
  'ladder-name-err': ['Name refused (400)', () => ladderEdit(2, { name: 'Apple TV Best', refused: 'Two quality ladders are named Apple TV Best', dirty: true })],
  'ladder-step-err': ['Step refused (400)', () => ladderEdit(1, { steps: [{ ...C.quality_ladders[1].steps[0], min: 2160, max: 1080 }, ...C.quality_ladders[1].steps.slice(1)],
    refused: 'The quality ladder Apple TV Best: a step\'s lowest height is above its highest', dirty: true })],
  'ladder-stale': ['Save refused: changed elsewhere (409)', () => ladderEdit(1, { dirty: true, refused: STALE })],
  'ladder-delete': ['Delete, used by another Sonarr', () => ladderEdit(0) + confirmStatic('Delete 4K, then 1080p?', ladderDeleteText('4K, then 1080p'), 'Delete')],
  // Settings › Audio
  'audio': ['Audio: download again', () => audio()],
  'audio-track': ['Add the track, library checked', () => audio({ mode: 'add_track', check: DATA.libraryOk })],
  'audio-track-bad': ['Library check failed, a guess', () => audio({ mode: 'add_track', check: DATA.libraryBad })],
  'audio-track-checking': ['Library check running', () => audio({ mode: 'add_track', check: 'busy' })],
  'audio-err': ['Accepted refused (400)', () => audio({ accept: 'en, english', dirty: true, refused: 'Accepted audio languages of the settings: \'english\' is not a language code like fr or en-US' })],
  'audio-pref-err': ['Preferred refused (400)', () => audio({ prefer: 'en, fr', dirty: true, refused: 'The audio upgrade language of the settings must be one language, like fr' })],
  'audio-stale': ['Save refused: changed elsewhere (409)', () => audio({ dirty: true, refused: STALE })],
  'audio-browse': ['Folder picker', () => audio({ mode: 'add_track', overlay: folderSheet('local') })],
  'audio-browse-sonarr-err': ['Folder picker: Sonarr refused (502)', () => audio({ mode: 'add_track', overlay: folderSheet('sonarr', { B: { path: '/tv', parent: '/', dirs: [] }, err: LIB_FAIL }) })],
  'audio-browse-loading': ['Folder picker: loading', () => audio({ mode: 'add_track', overlay: folderSheet('local', { loading: true }) })],
  // Services › Devices
  'devices': ['Devices, in use, remote', () => devices()],
  'devices-inuse': ['In Use, as the phone’s switch shows it', () => devices({ tab: 'use' })],
  'devices-testing': ['Testing', () => devices({ st: { pixel6_l3: 'testing' } })],
  'devices-del-refused': ['Delete refused: in use (400)', () => devices({ errs: { pixel6_l3: 'pixel6_l3 is used by ATVP, NF, STAN, default: pick another device for them first' } })],
  'devices-delete': ['Delete', () => devices({ overlay: confirmStatic('Delete chromecast_l3?', '', 'Delete') })],
  'devices-add-err': ['Add refused (400)', () => devices({ addErr: 'The file did not arrive whole: pick it again' })],
  'devices-write-refused': ['A change refused: not safe to edit (400)', () => devices({ refused: 'Could not change downstream.yaml safely: change it by hand' })],
  'devices-remote': ['Edit a remote device', () => devices({ overlay: remoteSheet(DATA.cdm.remote[0]) })],
  'devices-remote-new': ['Add Remote: Save off until Host', () => devices({ overlay: remoteSheet() })],
  'devices-reprovision': ['Reprovision (not destructive)', () => devices({ overlay: confirmStatic('Reprovision hisense_sl2000?', 'DownStream keeps a copy of the current file first.', 'Reprovision', false) })],
  'devices-readonly': ['Read only', () => withCdm({ read_only: true }, () => devices())],
  'devices-details-err': ['Not described or tested', () => withCdm({ details_error: 'This Downloader cannot describe or test its devices: it needs the /api/cdm routes (a newer Downloader)' }, () => devices())],
  'devices-empty': ['None', () => withCdm({ devices: [], remote: [] }, () => devices())],
  'devices-error': ['Can’t read', () => withCdm({ folder: null, error: "DownStream cannot see Downloader's config: mount its folder (downstream.yaml, WVDs, PRDs) and set its path in Settings › Downloader (DOWNLOADER_CONFIG_DIR with Docker)" }, () => devices())],
  // Settings › Downloader
  'downloader': ['Remote Downloader: jobs, log, tools', () => downloader()],
  'downloader-local': ['Local: Restart', () => downloader({ U: { ...DATA.downloaderFull, mode: 'local', address: '', since: '2026-12-05T01:12:00Z' } })],
  'downloader-restarting': ['Restarting', () => downloader({ U: { ...DATA.downloaderFull, mode: 'local', address: '', since: '2026-12-05T01:12:00Z' }, restarting: true })],
  'downloader-restart-refused': ['Restart refused: still downloading (502)', () => downloader({ U: { ...DATA.downloaderFull, mode: 'local', address: '', since: '2026-12-05T01:12:00Z' },
    restartErr: 'Downloader is still downloading: restart it once it is done' })],
  'downloader-actions': ['Freed, refreshing, cache refused (409)', () => downloader({ maint: { 'clear-temp': { freed: 340e6 }, 'refresh-services': 'busy' },
    cache: { NF: { freed: 12.4e6 }, ATVP: { err: CACHE_RUNNING() }, DSNP: { busy: true } } })],
  'downloader-refused': ['Maintenance and cache refused (502)', () => downloader({ maint: { 'clear-finished': { err: UNREACHABLE } }, cache: { NF: { err: CACHE_UNMOUNTED } } })],
  'downloader-clear-confirm': ['Clear the cache and sign-ins', () => downloader() + confirmStatic('Clear Downloader’s Cache?', 'Services sign in and fetch their keys again on the next download.', 'Clear Cache')],
  'downloader-nolog': ['Log unavailable (400)', () => downloader({ U: { ...DATA.downloaderFull, caps: DATA.downloaderFull.caps.map(c => c.name === 'Dashboard' ? { ...c, ok: false } : c) },
    logErr: 'To view a remote Downloader log, set serve.dashboard.key in downstream.yaml (requires Downloader 6.0.1 or newer), then restart Downloader.' })],
  'downloader-loading': ['Loading', downloaderLoading],
  'downloader-error': ['Can’t reach', () => downloader({ U: { ...DATA.downloaderFull, ok: false, error: UNREACHABLE } })],
  // Settings › Downloader › downstream.yaml: the password with every open, version and save
  'yaml-locked': ['Password on open', () => yamlLocked()], 'yaml-wrongpw': ['Wrong password (403)', () => yamlLocked('Wrong password')],
  'yaml': ['Open', () => yamlPage({ caret: [12, 3] })], 'yaml-edited': ['Edited', () => yamlPage({ text: yamlEdit(), caret: [8, 15] })],
  'yaml-save-pw': ['Save: what changes, then the password', () => yamlPw('Save downstream.yaml', 'Save', { changes: yamlChanges(DATA.yaml.text, yamlEdit()) })],
  'yaml-save-wrongpw': ['Save: wrong password (403)', () => yamlPw('Save downstream.yaml', 'Save', { err: 'Wrong password', changes: yamlChanges(DATA.yaml.text, yamlEdit()) })],
  'yaml-saving': ['Saving', () => yamlPage({ text: yamlEdit(), state: 'saving' })],
  // yaml_problem (web.py:3717) on yamlBad(): PyYAML's problem and its mark, checked by running it on this text
  'yaml-invalid': ['Not valid (400)', () => yamlPage({ text: yamlBad(), state: 'invalid', caret: [21, 12],
    msg: 'Not valid YAML, line 41, column 1: found unexpected end of stream' })],
  'yaml-large': ['Too large (400)', () => yamlPage({ text: yamlEdit(), state: 'large', msg: 'That is too large for downstream.yaml' })],
  'yaml-conflict': ['Changed since opened (409)', () => yamlPage({ text: yamlEdit(), state: 'conflict', msg: YAML_CHANGED })],
  'yaml-version-pw': ['An earlier version: password', () => yamlPage({ overlay: pwSheet2('Open This Version', 'Open') })],
  'yaml-version': ['An earlier version, Save on', () => yamlPage({ version: { ...DATA.yaml.versions[1], text: DATA.yaml.text.replace('workers: 4', 'workers: 2') } })],
  'yaml-gone': ['Version no longer kept (404)', () => yamlPage({ state: 'gone', msg: 'That saved version is no longer available. Reopen downstream.yaml to refresh the list.' })],
  'yaml-versions': ['Versions (narrow)', yamlVersions],
  'yaml-saved': ['Saved, nothing to restart', () => yamlPage({ state: 'saved' })],
  'yaml-saved-restart': ['Saved, serve: changed, local: Restart', () => { const U = DATA.downloaderFull, m = U.mode; U.mode = 'local';
    try { return yamlPage({ state: 'saved', restart: true }); } finally { U.mode = m; } }],
  'yaml-saved-remote': ['Saved, serve: changed, remote', () => yamlPage({ state: 'saved', restart: true })],
  'yaml-missing': ['No file (404)', () => shell('settings', `${backTo('#/settings/downloader', 'Downloader')}${pageHead('downstream.yaml')}${empty('file', 'No downstream.yaml', 'No downstream.yaml in /downstream-config')}`)],
  // Settings › Backups: two saves
  'backups': ['Automatic, offsite, saved', () => backups()],
  'backups-auto-edited': ['Every changed: its own Save, no password', () => backups({ autoDirty: true })],
  'backups-off': ['Offsite off', () => ADDED_KEEP(() => { SET.backup_remote = ''; return backups(); })],
  'backups-s3': ['Switching to S3: empty fields', () => backups({ kind: 's3', offDirty: true })],
  'backups-failed': ['Last send failed, send again', () => backups({ B: { ...DATA.backupsInfo, offsite: { ok: false, error: 'The WebDAV server refused the user name or password', at: '2026-12-04T16:00:09Z' } } })],
  'backups-pass-err': ['Passphrase refused (400)', () => backups({ offDirty: true, refused: 'The passphrase must be at least 12 characters: a few words are easy to remember' })],
  'backups-stale': ['Save refused: changed elsewhere (409)', () => backups({ autoDirty: true, refused: STALE })],
  'backups-save': ['Save and send: password', () => backups({ offDirty: true, overlay: pwSheet2('Save and Send a Backup', 'Save and Send') })],
  'backups-sending': ['Sending', () => backups({ offDirty: true, overlay: pwSheet2('Save and Send a Backup', 'Save and Send', { busy: 'Sending' }) })],
  'backups-download': ['Download: password', () => backups({ overlay: pwSheet2('Download Backup', 'Download') })],
  'backups-wrongpw': ['Wrong password (403)', () => backups({ overlay: pwSheet2('Download Backup', 'Download', { err: 'Wrong password' }) })],
  'backups-empty': ['None saved yet', () => backups({ B: { ...DATA.backupsInfo, count: 0, latest: null, saved: [], offsite: {} } })],
  // Settings, Services, set up: the base screens with their hooks
  'settings-more': ['Settings: the new rows', () => settings()],
  'settings-others': ['Sign out other devices', () => settings(confirmStatic('Sign Out Other Devices?', 'Every other browser signed in to DownStream has to sign in again.', 'Sign Out'))],
  'services-devices': ['Services: Devices', () => services()],
  'where': ['Where to watch', () => setupSeries()],
  'where-loading': ['Loading', () => withWW('loading', setupSeries)],
  'where-none': ['No service in the region', () => withSuggest({ links: [] }, setupSeries)],
  'where-error': ['TMDB failed (502)', () => withWW('error', setupSeries)],
  'where-region': ['Region: any country, chosen first', () => setupSeries() + regionSheet()],
  'where-region-none': ['Region: none chosen, Save off', () => ADDED_KEEP(() => { const under = setupSeries(); C.tmdb_countries = []; return under + regionSheet(); })],
  // Stress
  'stress-schedule': ['Long title, no art, crowded days', stressSchedule], 'stress-catchup': ['Many rows, long titles', stressCatchup],
  'stress-upgrades': ['Long titles, long file lines', stressUpgrades], 'stress-languages': ['Long paths, many languages', stressLanguages],
  'stress-stats': ['Zero weeks, big numbers', stressStats], 'stress-quality': ['Long ladder name, many steps', stressQuality],
  'stress-ladder': ['Long ladder name, editor', stressLadder], 'stress-devices': ['Long device names and hosts', stressDevices],
  'stress-yaml': ['Long lines, far caret', stressYaml], 'stress-backups': ['Many backups', stressBackups], 'stress-where': ['More links, brands, ads', stressWhere],
  // Break: one, a hundred, none
  'break-schedule-one': ['One episode this week', () => schedule({ list: [shownCal(DATA.calendar)[0]], sch: { ...DATA.schedule, missing: [] } })],
  'break-catchup-one': ['One missing episode', () => catchup({ items: [DATA.missing[0]] })],
  'break-catchup-hundred': ['A hundred missing, all picked', breakCatchup100],
  'break-upgrades-hundred': ['A hundred upgrades', breakUpgrades100],
  'break-languages-one': ['One episode without its audio', () => withL({ items: [DATA.languages.items[0]] }, () => languages({ qs: [] }))],
  'break-quality-none': ['No ladders yet', breakNoLadders],
  'break-devices-twelve': ['Twelve devices, three revoked', breakDevices12],
  'break-downloader-jobs': ['Twenty-five jobs, a long title', breakJobs25],
};
Object.assign(SCREENS, ADDED_SCREENS);
