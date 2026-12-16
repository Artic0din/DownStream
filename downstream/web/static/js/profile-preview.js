import { S, api, esc, sheet, svc } from 'app';
import { plural } from './series.js';

const points = d => d.score == null ? 'Score unknown' : `${d.score.toLocaleString('en-AU')} points`;
const signed = n => n.toLocaleString('en-AU', { signDisplay: 'always' });
const tracks = ({ video: v, audio: a, other_audio: extra, subtitles: s }) => [
  [v.height && v.height + 'p', v.codec, v.range === 'HDR10P' ? 'HDR10+' : v.range, v.bitrate && v.bitrate + ' kbps'].filter(Boolean).join(' '),
  [a.language, a.codec, a.channels, a.atmos && 'Atmos', a.bitrate && a.bitrate + ' kbps', a.is_original && 'Original'].filter(Boolean).join(' '),
  extra?.map(t => [t.language, t.codec, t.channels].filter(Boolean).join(' ')).join(', '),
  s?.length && 'Subtitles ' + s.map(t => t.language + (t.forced ? ' (forced)' : '')).join(', '),
].filter(Boolean).join(' · ');
const unknown = d => d.unknown.length ? `<div class="s">Unknown · ${esc(d.unknown.join(', '))}</div>` : '';
export function decisionView(d, recommended = false) {
  const c = d.comparison;
  return `<div class="t">${recommended ? 'Recommended · ' : ''}Tier ${esc(d.tier)} · ${esc(points(d))}</div>
    ${d.parts.map((p, i) => `<div class="s">${d.parts.length > 1 ? 'Part ' + (i + 1) + ' · ' : ''}${esc(tracks(p))}</div>`).join('')}${unknown(d)}
    <details><summary>Score breakdown</summary>${d.contributions.map(r => `<div class="s">${esc(r.name)} ${esc(signed(r.points))}</div>`).join('') || 'No matches'}</details>
    ${c ? `<div class="t">On disk · ${esc(points(c.current))}</div>
      <div class="s">${esc([c.current.service && svc(c.current.service), c.current.tier && 'Tier ' + c.current.tier, tracks(c.current.parts[0])].filter(Boolean).join(' · '))}</div>
      ${unknown(c.current)}
      <div class="s">${c.gain == null ? '' : esc(signed(c.gain)) + ' · '}${esc(c.reason)}</div>` : ''}`;
}

export function profileReport(report, choose = false) {
  const name = (d, i) => report.matches.some((other, n) => n !== i && other.service === d.service)
    ? `${svc(d.service)} · Listing ${i + 1}` : svc(d.service);
  const empty = report.complete === false ? 'Check incomplete' : 'No eligible source';
  return `<section><div class="sec"><h2>${esc(report.code || 'Movie')}</h2></div><div class="group">
    ${report.matches.map((d, i) => `<div class="cell"><div><h3>${esc(name(d, i))}</h3>${decisionView(d, !i)}</div></div>`).join('') || `<div class="cell">${empty}</div>`}
    ${report.failures.map(r => `<div class="cell"><span class="bad">${esc(svc(r.service))} · ${esc(r.reason)}</span></div>`).join('')}
    ${choose && report.matches.length > 1 ? `<label class="cell">Source<select class="field inline" name="source-${esc(report.id)}"><option value="">Automatic</option>
      ${report.matches.map((d, i) => `<option value="${i}">${esc(name(d, i))}</option>`).join('')}</select></label>` : ''}
    </div></section>`;
}
export async function reviewDownload(body) {
  const reports = await api('/api/profiles/preview', body);
  if (!reports.length) return [body];
  return new Promise(resolve => {
    const ready = reports.every(r => r.matches.length);
    const dialog = sheet(body.replace ? 'Review Redownload' : 'Review Download', `<div class="stack">${reports.map(r => profileReport(r, !body.service)).join('')}</div>`, {
      action: ready ? body.replace ? 'Redownload' : 'Download' : '',
      submit(form) {
        const groups = new Map();
        for (const id of body.episodeIds) {
          const report = reports.find(r => r.id === id), index = form.elements['source-' + id]?.value;
          const manual = index || body.service || body.profile_upgrade;
          const chosen = manual ? report?.matches[Number(index || 0)] : null;
          const service = chosen?.service || body.service || '';
          if (!groups.has(service)) groups.set(service, { ...body, episodeIds: [], ...(service && { service }) });
          const group = groups.get(service);
          group.episodeIds.push(id);
          if (report) (group.profile_stamps ??= {})[id] = chosen?.stamp || report.matches.map(d => d.stamp);
        }
        resolve([...groups.values()]);
      },
    });
    dialog.addEventListener('close', () => resolve([]), { once: true });
  });
}

export async function ask(ids, { sonarr = '', retry = false, replace = false, files, service = '', options, bypassLadder = false, upgrade = false } = {}) {
  const queued = [];
  let refusal = '', job;
  for (const episodeIds of Array.isArray(ids[0]) ? ids : [ids]) {
    const body = {
      episodeIds, ...(sonarr ? { sonarr } : {}), ...(retry ? { retry } : {}), ...(replace ? { replace } : {}),
      ...(service ? { service } : {}), ...(options ? { options } : {}), ...(bypassLadder ? { bypass_ladder: true } : {}),
      ...(files && { episodeFileIds: files(episodeIds) }), ...(upgrade && { profile_upgrade: true }),
    };
    try {
      const groups = S?.config.quality_ladders.some(l => l.profile) ? await reviewDownload(body) : [body];
      if (!groups.length) break;
      for (const group of groups) {
        if (files) group.episodeFileIds = files(group.episodeIds);
        job = (await api('/api/ui/download', group))?.job_id;
        queued.push(...group.episodeIds);
      }
    } catch (e) { refusal = e.message; break; }
  }
  return { queued, job, refusal, words: [queued.length && `${plural(queued.length, 'episode', 'episodes')} queued`, refusal].filter(Boolean).join('. ') };
}
