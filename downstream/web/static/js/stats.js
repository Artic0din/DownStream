// Stats (#461): what the download history adds up to (GET /api/stats): the last 30 days, eight weeks, and each service.
import { S, api, day, empty, esc, failed, ic, paint, skeleton, state, svc, when } from 'app';

const back = `<div class="navrow narrow-only"><a class="back" href="#/downloads">${ic('back')}Downloads</a></div>`;
const head = `${back}<div class="titlebar"><h1 class="large" id="view-h">Stats</h1></div>`;
const dur = s => s == null ? '—' : s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, '0')} s`;
const sec = (id, title, trail = '') => `<div class="sec"><h2 ${id && `id="${id}"`}>${title}</h2>${trail}</div>`;
const kpi = (v, label, cls = '') => `<div class="kpi"><div class="v num ${cls}">${v}</div><div class="l">${label}</div></div>`;
const n = (v, cls = '') => `<td class="num ${cls} ${v ? '' : 'z'}">${v}</td>`;  // a zero recedes
// A week's share of the busiest week, in its outcomes' colours; the table says the same in numbers
function share(w, most) {
  const parts = [['ok', w.downloaded], ['bad', w.failed], ['warn', w.kept]]
    .map(([c, v]) => [c, Number(v) || 0])
    .filter(([, v]) => Number.isFinite(v) && v > 0);
  const peak = Number(most) || 0;
  if (peak <= 0 || !parts.length) return '<svg class="sbar" viewBox="0 0 200 10" preserveAspectRatio="none" aria-hidden="true"></svg>';
  const gap = 2, minW = 3, total = parts.reduce((sum, [, v]) => sum + v, 0);
  const barW = Math.min(200, Math.max(parts.length * minW + gap * (parts.length - 1), 200 * total / peak));
  const avail = Math.max(parts.length * minW, barW - gap * (parts.length - 1));
  const widths = parts.map(() => 0), fixed = parts.map(() => false);
  for (let pass = 0; pass < parts.length; pass++) {
    const used = widths.reduce((sum, w, idx) => sum + (fixed[idx] ? w : 0), 0);
    const remV = parts.reduce((sum, [, v], idx) => sum + (fixed[idx] ? 0 : v), 0);
    if (!remV) break;
    let clamped = false;
    for (let idx = 0; idx < parts.length; idx++) {
      if (fixed[idx]) continue;
      const w = Math.max(0, avail - used) * parts[idx][1] / remV;
      if (w < minW) { widths[idx] = minW; fixed[idx] = true; clamped = true; }
      else widths[idx] = w;
    }
    if (!clamped) break;
  }
  let x = 0;
  const rects = parts.map(([c], idx) => {
    const rect = `<rect class="${c}" x="${x.toFixed(1)}" y="0" width="${widths[idx].toFixed(1)}" height="10"/>`;
    x += widths[idx] + gap;
    return rect;
  }).join('');
  return `<svg class="sbar" viewBox="0 0 200 10" preserveAspectRatio="none" aria-hidden="true">${rects}</svg>`;
}
const key = (cls, word) => `<span class="hk"><span class="sw ${cls}" aria-hidden="true"></span>${word}</span>`;
// A week starts on its Monday (stats_of); format its YYYY-MM-DD in UTC so local offsets never shift the date
const monday = w => day(`${w.start}T12:00:00Z`, { timeZone: 'UTC', day: 'numeric', month: 'short' });

function stats(St) {
  if (!St.since) return `${head}${empty('down', 'No Downloads Yet', 'Stats add up the download history once episodes have downloaded.')}`;
  const M = St.month, most = Math.max(...St.weeks.map(w => w.downloaded + w.failed + w.kept));
  const weeks = St.weeks.slice().reverse().map(w => `<tr><th scope="row" class="num">${monday(w)}${share(w, most)}</th><td class="barc">${share(w, most)}</td>
    ${n(w.downloaded)}${n(w.failed, w.failed ? 'bad' : '')}${n(w.kept)}</tr>`).join('');
  const services = St.services.map(v => `<tr><th scope="row">${esc(svc(v.service))}</th><td class="num">${v.success == null ? '—' : `${v.success}%`}</td>
    ${n(v.downloaded)}${n(v.failed, v.failed ? 'bad' : '')}${n(v.kept, 'wide-col')}<td class="num wide-col">${dur(v.average)}</td>
    <td class="num wide-col">${v.last_success ? when(v.last_success) : '—'}</td></tr>`).join('');
  return `${head}<section aria-labelledby="st-m">${sec('st-m', 'Last 30 Days')}<div class="group kpis">${kpi(M.downloaded, 'Downloaded')}
    ${kpi(M.failed, 'Failed', M.failed ? 'bad' : '')}${kpi(M.kept, 'Not Imported')}${kpi(M.success == null ? '—' : `${M.success}%`, 'Succeeded')}
    ${kpi(dur(M.average), 'Average Time')}</div></section>
    <section aria-labelledby="st-w">${sec('st-w', 'By Week')}<div class="group tblw" tabindex="0"><table class="tbl" aria-labelledby="st-w"><thead><tr><th scope="col">Week</th>
      <th scope="col" class="barc"><span class="sr">Share</span></th><th scope="col">${key('ok', 'Downloaded')}</th><th scope="col">${key('bad', 'Failed')}</th>
      <th scope="col">${key('warn', 'Not')} Imported</th></tr></thead><tbody>${weeks}</tbody></table></div></section>
    <section aria-labelledby="st-s">${sec('st-s', 'By Service', `<span class="quiet">Since ${day(St.since)}</span>`)}<div class="group tblw" tabindex="0"><table class="tbl" aria-labelledby="st-s">
      <thead><tr><th scope="col">Service</th><th scope="col">Succeeded</th><th scope="col">Downloaded</th><th scope="col">Failed</th>
      <th scope="col" class="wide-col">Not Imported</th><th scope="col" class="wide-col">Average</th><th scope="col" class="wide-col">Last Downloaded</th></tr></thead>
      <tbody>${services}</tbody></table></div></section>`;
}

export function render(root) {
  root.innerHTML = `${head}${sec('', 'Last 30 Days')}<div class="group kpis" aria-hidden="true">${'<div class="kpi"><i class="sk"></i><i class="sk"></i></div>'
    .repeat(5)}</div>${sec('', 'By Week')}${skeleton(5)}${sec('', 'By Service')}${skeleton(4)}<span class="sr" role="status">Loading stats</span>`;
  // the services' names come with /api/state: without it, their tags show
  Promise.all([api('/api/stats'), S || state().catch(() => {})]).then(([St]) => root.isConnected && paint(root, stats(St)),
    e => root.isConnected && paint(root, `${back}${failed('Stats', 'Can’t Load Stats', e.message)}`));
}
