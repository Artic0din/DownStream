// Episode range parser, compact span formatter, track-to-flag translator, and Choose Tracks sheet.
import { api, esc, ic, say, svc } from 'app';
import { code, plural } from './series.js';

const cmpPos = (aS, aE, bS, bE) => aS - bS || aE - bE;
const pad2 = n => String(n).padStart(2, '0');
const seasonLabel = n => n ? `Season ${n}` : 'Specials';

function matchRangeToken(body) {
  let m;
  if (/^(?:all|\*)$/i.test(body)) return () => true;
  if ((m = body.match(/^S(\d+)E(\d+)\s*[-–]\s*S(\d+)E(\d+)$/i))) {
    const [s1, e1, s2, e2] = m.slice(1).map(Number);
    const rev = cmpPos(s1, e1, s2, e2) > 0;
    const [aS, aE, bS, bE] = rev ? [s2, e2, s1, e1] : [s1, e1, s2, e2];
    return e => cmpPos(e.seasonNumber, e.episodeNumber, aS, aE) >= 0 && cmpPos(e.seasonNumber, e.episodeNumber, bS, bE) <= 0;
  }
  if ((m = body.match(/^S(\d+)E(\d+)\s*[-–]\s*E?(\d+)$/i))) {
    const [s1, e1, e2] = m.slice(1).map(Number), lo = Math.min(e1, e2), hi = Math.max(e1, e2);
    return e => e.seasonNumber === s1 && e.episodeNumber >= lo && e.episodeNumber <= hi;
  }
  if ((m = body.match(/^S(\d+)E(\d+)\s*[-–]$/i))) {
    const [s1, e1] = m.slice(1).map(Number);
    return e => cmpPos(e.seasonNumber, e.episodeNumber, s1, e1) >= 0;
  }
  if ((m = body.match(/^S(\d+)E(\d+)$/i))) {
    const [s1, e1] = m.slice(1).map(Number);
    return e => e.seasonNumber === s1 && e.episodeNumber === e1;
  }
  if ((m = body.match(/^S(\d+)\s*[-–]\s*S?(\d+)$/i))) {
    const [s1, s2] = m.slice(1).map(Number), lo = Math.min(s1, s2), hi = Math.max(s1, s2);
    return e => e.seasonNumber >= lo && e.seasonNumber <= hi;
  }
  if ((m = body.match(/^S(\d+)\s*[-–]$/i))) {
    const s1 = Number(m[1]);
    return e => e.seasonNumber >= s1;
  }
  if ((m = body.match(/^S(\d+)$/i))) {
    const s1 = Number(m[1]);
    return e => e.seasonNumber === s1;
  }
  if ((m = body.match(/^E(\d+)\s*[-–]\s*E?(\d+)$/i))) {
    const [e1, e2] = m.slice(1).map(Number), lo = Math.min(e1, e2), hi = Math.max(e1, e2);
    return e => e.episodeNumber >= lo && e.episodeNumber <= hi;
  }
  if ((m = body.match(/^E(\d+)\s*[-–]$/i))) {
    const e1 = Number(m[1]);
    return e => e.episodeNumber >= e1;
  }
  if ((m = body.match(/^E(\d+)$/i))) {
    const e1 = Number(m[1]);
    return e => e.episodeNumber === e1;
  }
  return null;
}

export function parseRangeExpr(text, selectableEps) {
  const raw = String(text || '').trim();
  if (!raw) return null;
  const parts = raw.split(',').map(p => p.trim());
  if (parts.some(p => !p)) return null;
  const tokens = [];
  for (const part of parts) {
    const exclude = /^[-!]/.test(part);
    const body = (exclude ? part.slice(1) : part).trim();
    const match = body ? matchRangeToken(body) : null;
    if (!match) return null;
    tokens.push({ exclude, match });
  }
  const eps = selectableEps || [];
  const inc = tokens.filter(t => !t.exclude), exc = tokens.filter(t => t.exclude);
  const res = inc.length ? new Set() : new Set(eps.map(e => e.id));
  for (const { match } of inc) for (const e of eps) if (match(e)) res.add(e.id);
  for (const { match } of exc) for (const e of eps) if (match(e)) res.delete(e.id);
  return res;
}

export function formatEpisodeSpans(selectedEps) {
  if (!selectedEps?.length) return '';
  const sorted = [...selectedEps].sort((a, b) => cmpPos(a.seasonNumber, a.episodeNumber, b.seasonNumber, b.episodeNumber));
  const runs = [];
  for (const e of sorted) {
    const cur = runs.at(-1);
    if (cur && cur.s === e.seasonNumber && e.episodeNumber === cur.end) continue;
    if (cur && cur.s === e.seasonNumber && e.episodeNumber === cur.end + 1) cur.end = e.episodeNumber;
    else runs.push({ s: e.seasonNumber, start: e.episodeNumber, end: e.episodeNumber });
  }
  const spans = runs.map(r => r.start === r.end ? `S${pad2(r.s)}E${pad2(r.start)}` : `S${pad2(r.s)}E${pad2(r.start)}–E${pad2(r.end)}`);
  return spans.length <= 4 ? spans.join(', ') : `${spans.slice(0, 4).join(', ')} … +${spans.length - 4} more`;
}

export function buildTrackOptions(sel, data, { bulk = false } = {}) {
  const opts = {};
  const videos = data?.video || [], audios = data?.audio || [], subs = data?.subtitles || [];
  if (!sel.video) {
    opts['--no-video'] = true;
  } else {
    const v = videos.find(t => t.id === sel.video);
    if (v) {
      const normH = t => bulk ? (t.eq_height || t.height || 0) : (t.height || t.eq_height || 0);
      const qH = normH(v);
      if (qH > 0) opts['--quality'] = String(qH);
      if (v.codec) opts['--vcodec'] = v.codec;
      const isHybrid = sel.video === data?.defaults?.video && data?.defaults?.video_range === 'HYBRID';
      if (isHybrid) opts['--range'] = 'HYBRID';
      else if (v.range) opts['--range'] = v.range === 'HDR10P' ? 'HDR10+' : v.range;
      const peers = videos.filter(
        t => normH(t) === qH && (t.codec || '') === (v.codec || '') && (t.range || '') === (v.range || ''),
      );
      if (isHybrid) {
        const hybridMax = Number(data?.defaults?.video_max_kbps) || 0;
        if (hybridMax > 0) {
          opts['--vbitrate-range'] = `0-${Math.round(hybridMax)}`;
        } else if (v.bitrate > 0 && peers.some(p => (p.bitrate || 0) > v.bitrate)) {
          const isDv = (v.range || '').toUpperCase() === 'DV';
          const hdrSet = new Set(['HDR10', 'HDR10P', 'HDR10+', 'HLG']);
          const comps = videos.filter(t => normH(t) === qH && (t.codec || '') === (v.codec || '')
            && (isDv ? hdrSet.has((t.range || '').toUpperCase()) : (t.range || '').toUpperCase() === 'DV'));
          const compBrs = comps.map(t => Number(t.bitrate) || 0).filter(b => b > 0);
          let cap = Math.ceil(v.bitrate * 1.05);
          if (compBrs.length && !compBrs.some(b => b <= cap)) cap = Math.ceil(Math.min(...compBrs) * 1.05);
          if (peers.some(p => (p.bitrate || 0) > cap)) opts['--vbitrate-range'] = `0-${cap}`;
        }
      } else if (v.bitrate > 0 && peers.some(p => (p.bitrate || 0) > v.bitrate)) {
        if (bulk) opts['--vbitrate-range'] = `0-${Math.ceil(v.bitrate * 1.05)}`;
        else opts['--vbitrate'] = Math.round(v.bitrate);
      }
    }
  }
  const pickedAudio = audios.filter(t => sel.audio.has(t.id));
  if (!pickedAudio.length) {
    opts['--no-audio'] = true;
  } else {
    const langs = [...new Set(pickedAudio.map(t => t.language).filter(Boolean))];
    if (langs.length) opts['--a-lang'] = langs.join(',');
    const descCount = pickedAudio.filter(t => t.descriptive).length;
    if (descCount === pickedAudio.length) opts['--audio-description-only'] = true;
    else if (descCount > 0) opts['--audio-description'] = true;
    const langSet = new Set(langs);
    const langPool = langSet.size ? audios.filter(t => langSet.has(t.language)) : audios;
    if (langPool.some(t => t.atmos) && !pickedAudio.some(t => t.atmos)) opts['--noatmos'] = true;
    const pickedCodecs = [...new Set(pickedAudio.map(t => t.codec).filter(Boolean))];
    const poolCodecs = new Set(langPool.map(t => t.codec).filter(Boolean));
    if (pickedCodecs.length > 1) opts['--acodec'] = pickedCodecs.join(',');
    else if (pickedCodecs.length === 1 && poolCodecs.size > 1) opts['--acodec'] = pickedCodecs[0];
    const pickedCh = [...new Set(pickedAudio.map(t => String(t.channels || '').trim()).filter(Boolean))];
    const poolCh = new Set(langPool.map(t => String(t.channels || '').trim()).filter(Boolean));
    if (pickedCh.length === 1 && poolCh.size > 1 && /^\d+(?:\.\d+)?$/.test(pickedCh[0])) {
      const chNum = Number(pickedCh[0]);
      if (Number.isFinite(chNum) && chNum > 0) opts['--channels'] = chNum;
    }
    const pickedBrs = [...new Set(pickedAudio.map(t => Number(t.bitrate) || 0))];
    if (pickedBrs.length === 1 && pickedBrs[0] > 0) {
      const br = pickedBrs[0];
      const hasHigherPeer = pickedAudio.some(t => audios.some(
        p => (p.language || '') === (t.language || '') && (p.codec || '') === (t.codec || '')
          && String(p.channels || '').trim() === String(t.channels || '').trim()
          && Boolean(p.atmos) === Boolean(t.atmos) && Boolean(p.descriptive) === Boolean(t.descriptive)
          && (Number(p.bitrate) || 0) > br,
      ));
      if (hasHigherPeer) {
        if (bulk) opts['--abitrate-range'] = `0-${Math.ceil(br * 1.05)}`;
        else opts['--abitrate'] = Math.round(br);
      }
    }
  }
  const pickedSubs = subs.filter(t => sel.subtitles.has(t.id));
  if (!pickedSubs.length) {
    opts['--no-subs'] = true;
  } else {
    const forced = pickedSubs.filter(t => t.forced);
    const nonForced = pickedSubs.filter(t => !t.forced);
    const fLangs = [...new Set(forced.map(t => t.language).filter(Boolean))];
    const nfLangs = [...new Set(nonForced.map(t => t.language).filter(Boolean))];
    if (!nonForced.length) {
      opts['--forced-subs-only'] = true;
      if (fLangs.length) opts['--forced-s-lang'] = fLangs.join(',');
    } else {
      if (nfLangs.length) opts['--s-lang'] = nfLangs.join(',');
      if (forced.length) {
        opts['--forced-subs'] = true;
        const same = fLangs.length === nfLangs.length && fLangs.every(l => nfLangs.includes(l));
        if (fLangs.length && !same) opts['--forced-s-lang'] = fLangs.join(',');
      }
      const nfSet = new Set(nfLangs);
      const nfPool = subs.filter(t => !t.forced && (!nfSet.size || nfSet.has(t.language)));
      if (nfPool.some(t => t.sdh || t.cc) && nfPool.some(t => !t.sdh && !t.cc)) {
        const pickedSdh = nonForced.some(t => t.sdh || t.cc);
        const pickedPlain = nonForced.some(t => !t.sdh && !t.cc);
        if (pickedSdh && !pickedPlain) opts['--sdh-mode'] = 'instead';
        else if (!pickedSdh && pickedPlain) opts['--sdh-mode'] = 'off';
        else if (pickedSdh && pickedPlain) opts['--sdh-mode'] = 'in_addition';
      }
    }
  }
  if ((data?.chapters || []).length > 0 && !sel.chapters) opts['--no-chapters'] = true;
  return opts;
}

const fmtBytes = bytes => !bytes || bytes <= 0 ? ''
  : bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB`
  : bytes >= 1e6 ? `${Math.round(bytes / 1e6)} MB`
  : `${Math.ceil(bytes / 1e3)} KB`;

const fmtBitrate = (kbps, mbps = false) => !kbps || kbps <= 0 ? ''
  : mbps || kbps >= 1000 ? `${(kbps / 1000).toFixed(1)} Mbps` : `${Math.round(kbps)} kbps`;

const rangeCls = b => b === 'DV' || b === 'Hybrid' ? 'trk-b-dv' : /HDR|HLG/i.test(b) ? 'trk-b-hdr' : '';

const trackHaystack = (kind, t) => kind === 'video'
  ? [t.label, t.resolution, t.codec, t.codec_display, t.range, t.range_display, ...(t.range_badges || []), t.drm].filter(Boolean).join(' ').toLowerCase()
  : kind === 'audio'
    ? [t.language, t.language_name, t.codec, t.codec_display, t.channels, t.atmos ? 'atmos' : '', t.descriptive ? 'ad descriptive' : '',
      t.is_original ? 'original' : '', t.track_name].filter(Boolean).join(' ').toLowerCase()
    : [t.language, t.language_name, t.kind, t.codec, t.forced ? 'forced' : '', t.sdh ? 'sdh' : '', t.cc ? 'cc' : '', t.track_name].filter(Boolean).join(' ').toLowerCase();

const defaultSel = d => ({
  video: d?.defaults?.video || null,
  audio: new Set(d?.defaults?.audio || []),
  subtitles: new Set(d?.defaults?.subtitles || []),
  chapters: Boolean(d?.defaults?.chapters),
});

const audioGroupKey = t => `${t.language || ''}|${t.codec || ''}|${t.descriptive ? '1' : '0'}`;

const hasMedia = st => Boolean(st.sel.video) || st.sel.audio.size > 0 || st.sel.subtitles.size > 0;

function videoRow(v, checked, isHybrid = false) {
  const rawBadges = v.range_badges?.length ? v.range_badges : [v.range_display || v.range];
  const rangeBadges = isHybrid && !rawBadges.some(b => /hybrid/i.test(b)) ? [...rawBadges, 'Hybrid'] : rawBadges;
  const badges = [
    v.codec_display || v.codec ? `<span class="trk-badge">${esc(v.codec_display || v.codec)}</span>` : '',
    ...rangeBadges.filter(Boolean).map(b => `<span class="trk-badge ${rangeCls(b)}">${esc(b)}</span>`),
  ].join('');
  const meta = [v.resolution && v.resolution.replace('x', '×'), fmtBitrate(v.bitrate, true), v.fps && `${v.fps} fps`, v.drm].filter(Boolean).join(' · ');
  const sz = fmtBytes(v.estimated_bytes), br = fmtBitrate(v.bitrate, true);
  return `<label class="trk-row${checked ? ' on' : ''}"><input class="tick" type="checkbox" data-trk-kind="video" value="${esc(v.id)}"${checked ? ' checked' : ''}>
    <span class="trk-main"><span class="trk-top"><span class="trk-lbl">${esc(v.label || (v.height ? `${v.height}p` : 'Video'))}</span>
    <span class="trk-badges">${badges}</span></span>${meta ? `<span class="trk-meta num">${esc(meta)}</span>` : ''}</span>
    <span class="trk-side num">${sz ? `<span class="trk-sz">${esc(sz)}</span>` : ''}${br ? `<span class="trk-br">${esc(br)}</span>` : ''}</span></label>`;
}

function audioRow(a, checked) {
  const badges = [
    a.codec_display || a.codec ? `<span class="trk-badge${a.atmos ? ' trk-b-dv' : ''}">${esc(a.codec_display || a.codec)}</span>` : '',
    a.channels ? `<span class="trk-badge">${esc(a.channels)}</span>` : '',
    a.is_original ? '<span class="trk-badge trk-b-ok">Original</span>' : '',
    a.descriptive ? '<span class="trk-badge trk-b-hdr">AD</span>' : '',
  ].join('');
  const meta = [fmtBitrate(a.bitrate), a.language, a.track_name].filter(Boolean).join(' · ');
  const sz = fmtBytes(a.estimated_bytes);
  return `<label class="trk-row${checked ? ' on' : ''}"><input class="tick" type="checkbox" data-trk-kind="audio" value="${esc(a.id)}"${checked ? ' checked' : ''}>
    <span class="trk-main"><span class="trk-top"><span class="trk-lbl">${esc(a.language_name || a.language || 'Unknown')}</span>
    <span class="trk-badges">${badges}</span></span>${meta ? `<span class="trk-meta num">${esc(meta)}</span>` : ''}</span>
    <span class="trk-side num">${sz ? `<span class="trk-sz">${esc(sz)}</span>` : ''}</span></label>`;
}

function subtitleRow(sub, checked) {
  const kind = sub.kind || 'Subtitle';
  const kCls = sub.forced ? ' trk-b-hdr' : sub.sdh || sub.cc ? ' trk-b-dv' : '';
  const meta = [sub.language, sub.codec, sub.track_name].filter(Boolean).join(' · ');
  return `<label class="trk-row${checked ? ' on' : ''}"><input class="tick" type="checkbox" data-trk-kind="subtitles" value="${esc(sub.id)}"${checked ? ' checked' : ''}>
    <span class="trk-main"><span class="trk-top"><span class="trk-lbl">${esc(sub.language_name || sub.language || 'Unknown')}</span>
    <span class="trk-badges"><span class="trk-badge${kCls}">${esc(kind)}</span></span></span>
    ${meta ? `<span class="trk-meta">${esc(meta)}</span>` : ''}</span><span class="trk-side"></span></label>`;
}

export function openTrackPicker({ s, u, where, selectedEps, onConfirm }) {
  const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const app = document.getElementById('app');
  const sortedEps = [...selectedEps].sort((a, b) => cmpPos(a.seasonNumber, a.episodeNumber, b.seasonNumber, b.episodeNumber));
  const seasons = [...new Set(sortedEps.map(e => e.seasonNumber))].sort((a, b) => a - b);
  const seasonState = new Map(seasons.map(n => {
    const eps = sortedEps.filter(e => e.seasonNumber === n);
    return [n, { season: n, eps, service: u?.service || '', loading: true, error: '', data: null, sel: defaultSel(null), seq: 0 }];
  }));
  let activeSeason = seasons[0], activeTab = 'video', filterText = '', services = [], chaptersOpen = false;

  const dialog = document.createElement('dialog');
  dialog.className = 'sheet track-sheet';
  dialog.setAttribute('aria-labelledby', 'trk-t');
  dialog.innerHTML = `<div class="grab"></div>
    <div class="bar-h"><span><button class="btn sm" type="button" data-close>Cancel</button></span>
    <h2 id="trk-t" tabindex="-1">Choose Tracks</h2><span class="trk-head-cnt num">${plural(sortedEps.length, 'episode', 'episodes')}</span></div>
    <div class="trk-seasons" data-trk-seasons hidden></div>
    <div class="trk-panel" id="trk-season-panel">
      <div class="trk-meta-bar" data-trk-meta></div>
      <div class="trk-tabs" data-trk-tabs></div>
      <div class="trk-tools" data-trk-tools hidden>
        <div class="trk-search">${ic('search')}<input type="search" data-trk-q aria-label="Filter tracks"
          placeholder="Filter by quality, codec, language, or SDH…" autocomplete="off" spellcheck="false"></div>
        <div class="trk-quick"><button class="btn sm" type="button" data-trk-all>Select All</button>
          <button class="btn sm" type="button" data-trk-clear>Clear</button></div>
      </div>
      <div class="trk-body" id="trk-media-panel" data-trk-body></div>
    </div>
    <div class="trk-foot" data-trk-foot></div>`;
  app.append(dialog);

  const elSeasons = dialog.querySelector('[data-trk-seasons]');
  const elSeasonPanel = dialog.querySelector('#trk-season-panel');
  const elMeta = dialog.querySelector('[data-trk-meta]');
  const elTabs = dialog.querySelector('[data-trk-tabs]');
  const elTools = dialog.querySelector('[data-trk-tools]');
  const elSearch = dialog.querySelector('[data-trk-q]');
  const elBody = dialog.querySelector('[data-trk-body]');
  const elFoot = dialog.querySelector('[data-trk-foot]');

  const filtered = (st, kind) => {
    const q = filterText.trim().toLowerCase(), list = st.data?.[kind] || [];
    return q ? list.filter(t => trackHaystack(kind, t).includes(q)) : list;
  };

  function applySeasonData(st, sData) {
    st.loading = false;
    st.data = sData || null;
    st.service = sData?.service || st.service;
    st.error = sData?.error || '';
    st.sel = defaultSel(sData);
  }

  async function probeSeasons(targetSeasons, service = '', restoreFocus = '') {
    const episodeIds = Object.fromEntries(targetSeasons.map(n => [String(n), seasonState.get(n).eps.map(e => e.id)]));
    const seqs = new Map();
    for (const n of targetSeasons) {
      const st = seasonState.get(n);
      st.loading = true;
      st.error = '';
      if (service) st.service = service;
      seqs.set(n, ++st.seq);
    }
    paint();
    try {
      const res = await api(`/api/series/${s.tvdbId}/tracks`, {
        seasons: targetSeasons, episodeIds, ...(service ? { service } : {}), ...(where.sonarr ? { sonarr: where.sonarr } : {}),
      });
      if (!dialog.isConnected) return;
      if (Array.isArray(res?.services) && res.services.length) services = res.services;
      for (const n of targetSeasons) {
        const st = seasonState.get(n);
        if (st.seq !== seqs.get(n)) continue;
        applySeasonData(st, res?.seasons?.[String(n)] || { error: `No track data returned for ${seasonLabel(n)}` });
      }
    } catch (err) {
      if (!dialog.isConnected) return;
      for (const n of targetSeasons) {
        const st = seasonState.get(n);
        if (st.seq !== seqs.get(n)) continue;
        st.loading = false;
        st.error = err.message || 'Failed to load tracks';
      }
    }
    if (dialog.isConnected) {
      paint();
      if (restoreFocus && (!document.activeElement || document.activeElement === document.body)) {
        dialog.querySelector(restoreFocus)?.focus({ preventScroll: true });
      }
    }
  }

  function paintBody(st) {
    if (st.loading) {
      elBody.removeAttribute('role');
      elBody.removeAttribute('aria-labelledby');
      elBody.innerHTML = `<div class="trk-state" role="status"><span class="spin" aria-hidden="true"></span><span>Inspecting tracks…</span></div>`;
      return;
    }
    if (st.error) {
      elBody.removeAttribute('role');
      elBody.removeAttribute('aria-labelledby');
      elBody.innerHTML = `<div class="group"><div class="inline-err" role="alert">${ic('alert')}<span>${esc(st.error)}</span></div>
        <button class="cell go" type="button" data-trk-retry><span>Try Again</span>${ic('chev', 'chev')}</button></div>`;
      return;
    }
    elBody.setAttribute('role', 'tabpanel');
    elBody.setAttribute('aria-labelledby', `trk-mt-${activeTab}`);
    const vList = filtered(st, 'video'), aList = filtered(st, 'audio'), sList = filtered(st, 'subtitles');
    const hybridVid = st.data?.defaults?.video_range === 'HYBRID' ? st.data?.defaults?.video : null;
    const secBlock = (heading, html) => html ? `<div class="trk-sec-h">${heading}</div><div class="group trk-list">${html}</div>` : '';
    let content = '';
    if (activeTab === 'video') content = vList.length ? `<div class="group trk-list">${vList.map(v => videoRow(v, st.sel.video === v.id, v.id === hybridVid)).join('')}</div>` : '';
    else if (activeTab === 'audio') content = aList.length ? `<div class="group trk-list">${aList.map(a => audioRow(a, st.sel.audio.has(a.id))).join('')}</div>` : '';
    else if (activeTab === 'subtitles') content = sList.length ? `<div class="group trk-list">${sList.map(t => subtitleRow(t, st.sel.subtitles.has(t.id))).join('')}</div>` : '';
    else content = [
      secBlock('Video', vList.map(v => videoRow(v, st.sel.video === v.id, v.id === hybridVid)).join('')),
      secBlock('Audio', aList.map(a => audioRow(a, st.sel.audio.has(a.id))).join('')),
      secBlock('Subtitles', sList.map(t => subtitleRow(t, st.sel.subtitles.has(t.id))).join('')),
    ].join('');
    if (!content) content = `<p class="trk-empty quiet">${filterText.trim() ? 'No tracks match your filter.' : 'No tracks available in this category.'}</p>`;
    const ch = st.data?.chapters || [];
    const chHtml = ch.length ? `<div class="group trk-ch"><div class="trk-ch-head">
      <label class="trk-ch-toggle"><input class="tick" type="checkbox" data-trk-chapters${st.sel.chapters ? ' checked' : ''}><span>Include Chapters</span></label>
      <button class="btn sm" type="button" data-trk-ch-exp aria-expanded="${chaptersOpen}" aria-controls="trk-ch-list">Chapters (${ch.length})</button></div>
      <ol class="trk-ch-list" id="trk-ch-list"${chaptersOpen ? '' : ' hidden'}>${ch.map(c =>
        `<li><span class="num">${esc(c.timestamp || '')}</span><span>${esc(c.name || '')}</span></li>`).join('')}</ol></div>` : '';
    const estimate = st.data?.defaults?.estimate;
    const note = estimate && (estimate.reasons.join(', ') || (estimate.score == null ? 'Score unknown' : estimate.score + ' points'));
    elBody.innerHTML = (note ? `<p class="fnote">Season estimate · ${esc(note)}</p>` : '') + content + chHtml;
  }

  function paintFoot(st) {
    const vCount = st.sel.video ? 1 : 0, aCount = st.sel.audio.size, sCount = st.sel.subtitles.size;
    const chCount = (st.data?.chapters || []).length > 0 && st.sel.chapters ? 1 : 0;
    const total = vCount + aCount + sCount + chCount;
    const parts = [
      `${total} selected`, vCount ? `${vCount} video` : '', aCount ? `${aCount} audio` : '',
      sCount ? `${plural(sCount, 'sub', 'subs')}` : '', chCount ? 'chapters' : '',
    ].filter(Boolean).join(' · ');
    const ready = seasons.every(n => { const x = seasonState.get(n); return !x.loading && !x.error && x.data && hasMedia(x); });
    const canEdit = !st.loading && !st.error && !!st.data;
    elFoot.innerHTML = `<span class="trk-sum num">${esc(st.loading ? 'Loading tracks…' : st.error ? 'Resolve season error to continue' : parts)}</span>
      <span class="trk-foot-acts">
        <button class="btn sm" type="button" data-trk-reset${canEdit ? '' : ' disabled'}>Reset</button>
        <button class="btn sm" type="button" data-trk-clear-all${canEdit ? '' : ' disabled'}>Clear All</button>
        <button class="btn primary" type="button" data-trk-submit${ready ? '' : ' disabled'}>${ic('down')}Start Download (${sortedEps.length})</button>
      </span>`;
  }

  function focusSelector() {
    const el = document.activeElement;
    if (!(el instanceof HTMLElement) || !dialog.contains(el)) return null;
    if (el.id) return `#${CSS.escape(el.id)}`;
    if (el.dataset.trkKind) return `[data-trk-kind="${CSS.escape(el.dataset.trkKind)}"][value="${CSS.escape(el.value)}"]`;
    const attrs = ['data-trk-chapters', 'data-trk-ch-exp', 'data-trk-svc', 'data-trk-q', 'data-trk-reset', 'data-trk-clear-all', 'data-trk-submit', 'data-trk-retry'];
    for (const a of attrs) if (el.hasAttribute(a)) return `[${a}]`;
    return null;
  }

  function paint() {
    const refocus = focusSelector();
    const st = seasonState.get(activeSeason);
    elSeasons.hidden = seasons.length <= 1;
    if (seasons.length > 1) {
      elSeasons.innerHTML = `<div class="trk-tablist" role="tablist" aria-label="Seasons">${seasons.map(n => {
        const x = seasonState.get(n), on = n === activeSeason;
        const bad = !x.loading && (!!x.error || !hasMedia(x));
        return `<button class="trk-tab${on ? ' on' : ''}" id="trk-st-${n}" type="button" role="tab" aria-selected="${on}"
          tabindex="${on ? '0' : '-1'}" aria-controls="trk-season-panel" data-trk-season="${n}">${esc(seasonLabel(n))} · <span class="num">${plural(x.eps.length, 'ep', 'eps')}</span>${
          bad ? '<span class="trk-dot" aria-hidden="true"></span><span class="sr"> (needs attention)</span>' : ''}</button>`;
      }).join('')}</div>`;
      elSeasonPanel.setAttribute('role', 'tabpanel');
      elSeasonPanel.setAttribute('aria-labelledby', `trk-st-${activeSeason}`);
    } else {
      elSeasonPanel.removeAttribute('role');
      elSeasonPanel.removeAttribute('aria-labelledby');
    }
    const repCode = st.data?.episode || code(st.eps[0]);
    const svcName = services.find(x => x.tag === st.service)?.name || (st.service ? svc(st.service) : '');
    const caption = st.eps.length > 1
      ? `From ${repCode}${svcName ? ` · ${svcName}` : ''} · applies to ${plural(st.eps.length, 'episode', 'episodes')}`
      : `${repCode}${svcName ? ` · ${svcName}` : ''}`;
    const svcSelect = services.length > 1
      ? `<select class="field trk-svc" data-trk-svc aria-label="Service"${st.loading ? ' disabled' : ''}>${services.map(x =>
        `<option value="${esc(x.tag)}"${x.tag === st.service ? ' selected' : ''}>${esc(x.name || svc(x.tag))}</option>`).join('')}</select>` : '';
    elMeta.innerHTML = `<span class="trk-cap">${esc(caption)}</span>${svcSelect}`;

    const ready = !st.loading && !st.error && !!st.data;
    elTabs.hidden = !ready;
    elTools.hidden = !ready;
    if (ready) {
      const vN = st.data.video.length, aN = st.data.audio.length, sN = st.data.subtitles.length;
      const vS = st.sel.video ? 1 : 0, aS = st.sel.audio.size, sS = st.sel.subtitles.size;
      const tabs = [
        ['video', `Video ${vS}/${vN}`], ['audio', `Audio ${aS}/${aN}`],
        ['subtitles', `Subtitles ${sS}/${sN}`], ['all', `All ${vN + aN + sN}`],
      ];
      elTabs.innerHTML = `<div class="trk-tablist" role="tablist" aria-label="Track type">${tabs.map(([k, lbl]) => {
        const on = k === activeTab;
        return `<button class="trk-tab${on ? ' on' : ''}" id="trk-mt-${k}" type="button" role="tab" aria-selected="${on}"
          tabindex="${on ? '0' : '-1'}" aria-controls="trk-media-panel" data-trk-tab="${k}">${esc(lbl)}</button>`;
      }).join('')}</div>`;
    }
    paintBody(st);
    paintFoot(st);
    if (refocus) {
      const target = dialog.querySelector(refocus);
      if (target && !target.disabled && !target.closest('[hidden]') && document.activeElement !== target) {
        target.focus({ preventScroll: true });
      }
    }
  }

  dialog.addEventListener('change', e => {
    const t = e.target, st = seasonState.get(activeSeason);
    if (t.matches('[data-trk-svc]')) return void probeSeasons([activeSeason], t.value, '[data-trk-svc]');
    if (t.matches('[data-trk-chapters]')) {
      st.sel.chapters = t.checked;
      return paintFoot(st);
    }
    if (t.dataset.trkKind) {
      const kind = t.dataset.trkKind, id = t.value;
      if (kind === 'video') {
        st.sel.video = t.checked ? id : null;
      } else if (kind === 'audio' && t.checked) {
        const list = st.data?.audio || [], picked = list.find(a => a.id === id);
        if (picked) {
          const gk = audioGroupKey(picked);
          list.forEach(a => { if (a.id !== id && audioGroupKey(a) === gk) st.sel.audio.delete(a.id); });
        }
        st.sel.audio.add(id);
      } else {
        t.checked ? st.sel[kind].add(id) : st.sel[kind].delete(id);
      }
      paint();
    }
  });

  elSearch.addEventListener('input', () => {
    filterText = elSearch.value;
    paintBody(seasonState.get(activeSeason));
  });

  dialog.addEventListener('keydown', e => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
    const tab = e.target.closest?.('[role="tab"]');
    if (!tab) return;
    const list = [...tab.parentElement.querySelectorAll('[role="tab"]')];
    const next = list[(list.indexOf(tab) + (e.key === 'ArrowRight' ? 1 : -1) + list.length) % list.length];
    if (next) { e.preventDefault(); next.focus(); next.click(); }
  });

  dialog.addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    const st = seasonState.get(activeSeason);
    if (b.matches('[data-close]')) return dialog.close();
    if (b.dataset.trkSeason != null) {
      activeSeason = Number(b.dataset.trkSeason);
      chaptersOpen = false;
      paint();
      return;
    }
    if (b.dataset.trkTab) {
      activeTab = b.dataset.trkTab;
      paint();
      return;
    }
    if (b.matches('[data-trk-ch-exp]')) {
      chaptersOpen = !chaptersOpen;
      paintBody(st);
      dialog.querySelector('[data-trk-ch-exp]')?.focus();
      return;
    }
    if (b.matches('[data-trk-retry]')) return void probeSeasons([activeSeason], st.service, '[data-trk-retry], #trk-mt-video, #trk-t');
    if (b.matches('[data-trk-all]')) {
      const pickAudio = () => {
        const used = new Set((st.data?.audio || []).filter(a => st.sel.audio.has(a.id)).map(audioGroupKey));
        filtered(st, 'audio').forEach(t => {
          const gk = audioGroupKey(t);
          if (!used.has(gk)) { used.add(gk); st.sel.audio.add(t.id); }
        });
      };
      const pickSubs = () => filtered(st, 'subtitles').forEach(t => st.sel.subtitles.add(t.id));
      const pickVideo = () => { const v = filtered(st, 'video')[0]; if (v) st.sel.video = v.id; };
      if (activeTab === 'video') pickVideo();
      else if (activeTab === 'audio') pickAudio();
      else if (activeTab === 'subtitles') pickSubs();
      else { pickVideo(); pickAudio(); pickSubs(); }
      paint();
      return;
    }
    if (b.matches('[data-trk-clear]')) {
      if (activeTab === 'video') st.sel.video = null;
      else if (activeTab === 'audio') filtered(st, 'audio').forEach(t => st.sel.audio.delete(t.id));
      else if (activeTab === 'subtitles') filtered(st, 'subtitles').forEach(t => st.sel.subtitles.delete(t.id));
      else { st.sel.video = null; st.sel.audio.clear(); st.sel.subtitles.clear(); }
      paint();
      return;
    }
    if (b.matches('[data-trk-reset]')) {
      st.sel = defaultSel(st.data);
      paint();
      say('Tracks reset to defaults');
      return;
    }
    if (b.matches('[data-trk-clear-all]')) {
      st.sel = { video: null, audio: new Set(), subtitles: new Set(), chapters: false };
      paint();
      return;
    }
    if (b.matches('[data-trk-submit]')) {
      const plans = seasons.map(n => {
        const x = seasonState.get(n), bulk = x.eps.length > 1;
        return { season: n, service: x.service, options: buildTrackOptions(x.sel, x.data, { bulk }), episodeIds: x.eps.map(ep => ep.id), bulk };
      });
      dialog.close('ok');
      onConfirm(plans);
    }
  });

  dialog.addEventListener('close', () => {
    const live = dialog.querySelector('#live');
    if (live) document.body.append(live);
    const ok = dialog.returnValue === 'ok';
    dialog.remove();
    if (!ok && opener?.isConnected) opener.focus();
  }, { once: true });

  paint();
  import('./drag.js').then(m => m?.drag?.(dialog), () => {});
  dialog.showModal();
  dialog.querySelector('#trk-t')?.focus({ preventScroll: true });
  probeSeasons(seasons);
  return dialog;
}
