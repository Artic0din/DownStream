/* ---------- Board and prototype scenarios: states drawn from the renderers in app.js ---------- */
const detailNoArt = () => detail(byTvdb(392768));
const setupSeriesError = () => setupSeries(byTvdb(367506), { err: true });
const episodesLoading = () => episodes(byTvdb(372264), { loading: true });
const epId = (sn, n) => DATA.episodes.find(e => e.seasonNumber === sn && e.episodeNumber === n).id;
const episodesMixed = () => episodes(byTvdb(372264), { pick: [ep6(6), ep6(2), epId(5, 1)] });
// Upgrades states drawn on other series: a check running on this one, none found (Andor), and another Sonarr with no ladder
const withScan = (scan, f) => { const keep = DATA.upgradeScan; DATA.upgradeScan = { ...keep, ...scan }; try { return f(); } finally { DATA.upgradeScan = keep; } };
const detailUpgChecking = () => withScan({ running: true, series: 'Wednesday', done: 4, total: 9 }, () => detail(byTvdb(397060)));
const detailUpgNone = () => detail(byTvdb(393189));
const detailUpgNever = () => detail(byTvdb(397060));
const detailNoLadder = () => detail(byTvdb(397060), { noLadder: true });
const downloadsLog = () => downloads({ sel: DATA.history[1].id });
const signIn = () => services(signInSheet('DSNP'));
const signInPairing = () => services(pairingSheet());
const addCookies = (err = false) => services(cookieSheet('NF', err));
const settingsTesting = () => settings('', { testing: true, dirty: true });
const settingsPassword = () => settings(pwSheet());
const settingsKeyAsk = () => settings(keySheet());
const settingsKeyShown = () => settings(keySheet(true));
const settingsBackup = () => settings(backupSheet());
const settingsRestore = () => settings(restoreSheet());
function dlApproval() {
  const c = prompts()[0];
  return downloads({ approval: DATA.approval, asks: [], extra: askCard(c, { value: '481 2', sending: true })
    + askCard({ ...c, prompt: { ...c.prompt, id: 'x2' } }, { gone: true }) });
}
function detailProbeError() {
  const s = byTvdb(372264);
  const err = '<div><div class="status bad">' + glyph('bad', 'x') + 'Check Failed</div><div class="s">ATVP through Downloader: HTTP 502: Bad Gateway</div></div>';
  return shell('series', `${detailHero(s, { acts: epLink(s) })}<div class="after-hero"><div class="cols">
    <div><div class="sec"><h2>Missing</h2></div><div class="group"><div class="inline-err">${ic('alert')}<span>Sonarr refused the API key.
    Copy it again from Sonarr’s Settings › General, then try again.</span></div><button class="cell go">Try Again</button></div></div>
    <div><div class="sec"><h2>Service</h2></div>${serviceGroup(s, { check: err })}</div></div></div>`);
}
const waitingBusy = () => shell('downloads', `${subNav}${waitingRegion(`<div class="group">${leftoverRows(undefined, 'S04E01')}</div>`, 'h1')}`);

/* ---------- Every screen by key: the boards, the single-screen page and the screenshot run all read this ---------- */
const SH = () => byTvdb(372264);
const SCREENS = {
  'login': ['Sign in', () => login()], 'login-wrong': ['Wrong password', () => login(true)], 'login-busy': ['Signing in', () => login(false, true)],
  'setup-code': ['1 · Setup code', () => setupCode()], 'setup-code-wrong': ['1 · Setup code wrong', () => setupCode(true)],
  'setup-password': ['2 · Password', setupPassword], 'setup-sonarr': ['3 · Sonarr, from the environment', () => setupSonarr()],
  'setup-sonarr-testing': ['3 · Testing', () => setupSonarr(false)], 'setup-downloader': ['4 · Downloader, key refused', () => setupDownloader()],
  'setup-downloader-local': ['4 · Downloader local, tested', () => setupDownloader(true)], 'setup-restore': ['Restore from backup', setupRestore],
  'setup-restored': ['Restored', setupRestored],
  'series': ['Library: the hero needs an answer', () => series()],
  'series-run': ['Hero: the download', () => series({ pick: { kind: 'run', s: SH(), c: DATA.live[1] } })],
  'series-next': ['Hero: the next airing', () => series({ pick: { kind: 'next', s: byTvdb(397424) } })],
  'series-loading': ['Loading', seriesLoading], 'series-empty': ['Empty', seriesEmpty], 'series-nomatch': ['No search results', seriesNoMatch],
  'series-error': ['Error', seriesError],
  'detail': ['Managed, downloading, upgrades found', () => detail()], 'detail-loading': ['Loading episodes', () => detail(SH(), { loading: true })],
  'detail-failing': ['Failing, next airing', () => detailFailing()], 'detail-noart': ['No art at all', detailNoArt],
  'detail-probe-error': ['Errors', detailProbeError], 'detail-upg-never': ['Upgrades never checked', detailUpgNever],
  'detail-upg-checking': ['Upgrades: a check running', detailUpgChecking], 'detail-upg-none': ['Upgrades: checked, none found', detailUpgNone],
  'detail-noladder': ['Upgrades: no ladder, no action', detailNoLadder],
  'setup-series': ['Search', () => setupSeries()], 'setup-series-checked': ['Checked', () => setupSeries(byTvdb(367506), { checked: true })],
  'setup-series-picker': ['Service picker', () => setupSeries() + servicePicker()], 'setup-series-error': ['Search refused', setupSeriesError],
  'episodes': ['Missing and upgrades', () => episodes()], 'episodes-mixed': ['A mixed selection', episodesMixed],
  'episodes-loading': ['Loading, toolbar disabled', episodesLoading], 'episodes-none': ['Empty', () => episodesNone()],
  'episodes-error': ['Error', () => episodesError()],
  'downloads': ['Question, live, queued, paused, history', () => downloads()], 'downloads-log': ['A run’s log, opened in place', downloadsLog],
  'downloads-approval': ['Approval, answer sending, question gone', dlApproval], 'downloads-log-pushed': ['Run log', () => runLog()],
  'downloads-syncing': ['Syncing', dlSyncing], 'downloads-empty': ['Empty', dlEmpty], 'downloads-error': ['Error', dlError],
  'waiting': ['Downloads folder', waiting], 'waiting-busy': ['Import refused', waitingBusy], 'waiting-empty': ['Empty', waitingEmpty],
  'services': ['Services in use', () => services()], 'services-signin': ['Sign in: the service asks', signIn],
  'services-pairing': ['Sign in: approve on a device', signInPairing], 'services-cookies': ['Add cookies', () => addCookies()],
  'services-cookies-err': ['Cookies refused', () => addCookies(true)], 'services-loading': ['Loading', svcLoading], 'services-empty': ['Empty', svcEmpty],
  'services-error': ['Error', svcError],
  'settings': ['Settings', () => settings()], 'settings-testing': ['Edited, testing, key refused', settingsTesting],
  'settings-password': ['Change password', settingsPassword], 'settings-key': ['New API key: password', settingsKeyAsk],
  'settings-key-shown': ['New API key: shown once', settingsKeyShown], 'settings-backup': ['Download backup', settingsBackup],
  'settings-restore': ['Restore', settingsRestore], 'settings-loading': ['Loading', settingsLoading],
};
const AUTH = k => /^(login|setup-(?!series))/.test(k);
