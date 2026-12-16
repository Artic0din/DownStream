import { esc, img, svc } from 'app';

export function serviceLogo(tag, description = '', decorative = false) {
  const name = svc(tag), key = tag.toUpperCase(), title = [name, description].filter(Boolean).join(' · ');
  const attrs = decorative ? 'aria-hidden="true"' : `role="img" aria-label="${esc(name)}" title="${esc(title)}"${
    description ? ` aria-description="${esc(description)}"` : ''}`;
  return `<span class="service-logo" ${attrs} data-tag="${esc(key.slice(0, 4))}">${
    /^[A-Z0-9_-]{1,32}$/.test(key) ? img(`/services/${key}.png`, name, 'aria-hidden="true"') : ''}</span>`;
}
document.addEventListener('error', e => {
  if (e.target.matches?.('.service-logo img')) e.target.hidden = true;
}, true);
export function serviceLogos(tags) {
  const logos = [...new Set(tags)].map(tag => serviceLogo(tag)).join('');
  return logos ? `<span class="service-logos">${logos}</span>` : '';
}
const pageTag = (source, n) => source.season_pages?.[n]?.service || source.service;
export function qualityName(text = '') {
  return String(text || '').replace(/\b(?:AVC|H264)\b/gi, 'H.264').replace(/\b(?:HEVC|H265)\b/gi, 'H.265')
    .replace(/\b(?:E-?AC-?3|EC-?3|DDP)\b|\bDD\+/gi, 'Dolby Digital+').replace(/\bAC-?3\b|\bDD\b/gi, 'Dolby Digital')
    .replace(/\batmos\b/gi, 'ATMOS').replace(/\bDV\b/g, 'Dolby Vision').replace(/\bHDR10P\b/g, 'HDR10+');
}
export function fullFile(f) {
  if (!f) return '';
  const br = f.videoBitrate || f.averageBitrate;
  return [f.height && `${f.height}p`, qualityName(f.video), f.track?.range !== 'SDR' && qualityName(f.track?.range),
    br && `${(br / 1e6).toFixed(1)} Mbps`, qualityName([f.audio, f.channels].filter(Boolean).join(' ')), f.audioLanguages?.join('/'),
    f.subtitles?.length && `Subs: ${f.subtitles.slice(0, 3).join('/')}`, f.size && `${(f.size / 1e9).toFixed(1)} GB`, f.releaseGroup
  ].filter(Boolean).join(' · ');
}
const qualityText = q => qualityName([q?.video || (q?.height && `${q.height}p`), q?.audio].filter(Boolean).join(' · '));
export function resolutionOf(text) {
  return text?.match(/\b\d+p\b/i)?.[0];
}
function upgradeChange(up) {
  if (up.decision) return `${up.decision.comparison.reason} · +${up.decision.comparison.gain} points`;
  if (up.upgrade_reason === 'service') return 'Preferred service';
  const next = resolutionOf(up.better), before = resolutionOf(up.file);
  if (next && (!before || parseInt(next, 10) > parseInt(before, 10))) return `Upgrade to ${next}`;
  if (next && next !== before) return `Switch to ${next}`;
  const current = qualityName(up.file).split(' from ')[0];
  const extra = qualityName(up.better).match(/Dolby Vision|HDR10\+?|HLG|ATMOS|H\.26[45]|AV1/g)?.findLast(x => !current.includes(x));
  if (extra) return `Upgrade to ${extra}`;
  return up.group && up.fileStep === up.betterStep ? 'Preferred release' : 'Preferred quality';
}
export function upgradeDescription(up, fallback) {
  const name = svc(up.service || fallback);
  return up.upgrade_reason === 'service' && name ? `Switch to ${name}` : upgradeChange(up) + (name ? ` on ${name}` : '');
}
const height = q => Number(q?.video?.match(/\b(\d+)p\b/i)?.[1] || q?.height || 0);
function uniqueTitles(values, title) {
  const names = new Map();
  for (const value of values) {
    const key = title(value)?.trim().toLowerCase();
    if (key) names.set(key, names.has(key) ? null : value);
  }
  return names;
}

export function seriesAvailability(u, eps, probe, cached, upgrades) {
  const services = new Set(), seasons = new Map(), episodes = new Map(), catalogEps = new Map();
  const found = (cached?.services || []).filter(r => r.status === 'found');
  const catalogs = (tag, n, epId) => {
    const rows = found.filter(r => r.service === tag);
    const seasonRows = rows.filter(r => r.seasons?.[n]);
    const tags = (seasonRows.length ? seasonRows : rows.length === 1 ? rows : []).map(r => r.display_service || tag);
    const matched = epId != null && seasonRows.length > 1
      ? tags.filter(t => !catalogEps.has(`${n}:${t}`) || catalogEps.get(`${n}:${t}`).has(epId)) : [];
    return matched.length ? matched : tags.length ? tags : [tag];
  };
  const configs = u.sources?.length ? u.sources : [u];
  const sources = Object.entries(probe?.sources || {}).map(([key, listing]) => {
    const tag = listing.service || key.split(':')[0];
    const config = configs.find(x => x.service === tag && (!listing.title || String(x.title) === listing.title)) || { service: tag };
    return { config, listing };
  });
  const season = n => {
    if (!seasons.has(n)) seasons.set(n, { services: new Set(), samples: new Map(), byEpisodeId: new Map() });
    return seasons.get(n);
  };
  const localTitles = new Map();
  const matchEpisodes = (n, titles) => {
    if (!titles?.length) return [];
    if (!localTitles.has(n)) localTitles.set(n, uniqueTitles((eps || []).filter(e => e.seasonNumber === n), e => e.title));
    return [...uniqueTitles(titles, t => t)].map(([key, title]) => title && localTitles.get(n).get(key)).filter(Boolean);
  };
  const addSeason = (n, tag, sample, titles) => {
    if (!tag) return;
    const entry = season(n);
    services.add(tag);
    entry.services.add(tag);
    if (sample && qualityText(sample)) entry.samples.set(tag, sample);
    for (const ep of matchEpisodes(n, titles)) {
      if (!entry.byEpisodeId.has(ep.id)) entry.byEpisodeId.set(ep.id, new Set());
      entry.byEpisodeId.get(ep.id).add(tag);
    }
  };
  const addSource = (n, tag, sample, titles) => {
    const list = catalogs(tag, n), one = list.length === 1;
    for (const d of list) addSeason(n, d, sample && (one || !season(n).samples.has(d)) ? sample : null, one ? titles : null);
  };
  const failed = (listing, config, n) => listing?.error || listing?.pages?.[n]?.error
    || (config.season_pages?.[n]?.url && !Object.hasOwn(listing?.pages?.[n] || {}, 'count'));
  const attached = sources.length ? sources : configs.map(config => ({ config, listing: probe }));
  const seasonBySonarrId = new Map((eps || []).map(e => [String(e.id), e.seasonNumber]));
  const confirmed = match => match?.service && (match.match !== 'title' || match.same);
  const accepts = (listing, config, n, id, match) => !listing.number_conflicts?.includes(+id)
    && (!listing.untrusted || config.season_pages?.[n]?.url || confirmed(match));
  const listed = new Map();
  const listsSeason = (listing, config, n) => {
    if (failed(listing, config, n)) return false;
    if (listing?.pages?.[n]?.count > 0 || (!listing?.untrusted && (!listing?.available || !eps))) return true;
    if (!listed.has(listing)) listed.set(listing, new Map());
    const byConfig = listed.get(listing);
    if (!byConfig.has(config)) {
      const seasons = new Set();
      for (const [id, match] of Object.entries(listing?.available || {})) {
        const season = seasonBySonarrId.get(id);
        if (season != null && accepts(listing, config, season, id, match)) seasons.add(season);
      }
      byConfig.set(config, seasons);
    }
    return byConfig.get(config).has(n);
  };
  for (const { config, listing } of attached) {
    for (const [key, page] of Object.entries(listing?.pages || {})) {
      if (page.count > 0 && !failed(listing, config, key)) addSource(+key, pageTag(config, key));
    }
  }
  for (const row of found) {
    const display = row.display_service || row.service;
    if (!Object.keys(row.seasons || {}).length) services.add(display);
    for (const [key, info] of Object.entries(row.seasons || {})) {
      const n = +key, tag = row.service;
      const matching = attached.filter(x => x.config.service === tag || pageTag(x.config, n) === tag);
      if (matching.length && !matching.some(x => listsSeason(x.listing, x.config, n) && pageTag(x.config, n) === tag)) continue;
      if (info.episode_titles?.length) catalogEps.set(`${n}:${display}`, new Set(matchEpisodes(n, info.episode_titles).map(ep => ep.id)));
      const titles = matching.length || configs.some(x => x.service === tag) ? null : info.episode_titles;
      addSeason(n, display, info.quality && { ...info.quality, episode: info.sample_episode }, titles);
    }
  }
  for (const [key, other] of Object.entries(probe?.elsewhere || {})) {
    addSource(+key, other.service);
    for (const [tag, titles] of Object.entries(other.episode_titles || {})) addSource(+key, tag, null, titles);
  }
  for (const [key, q] of Object.entries(probe?.qualities || {})) {
    const n = +key, winner = q.service || pageTag(u, n);
    const samples = qualityText(q) ? { [winner]: q, ...q.by_service } : q.by_service || {};
    for (const [tag, sample] of Object.entries(samples)) {
      const matching = sources.filter(x => x.config.service === tag);
      if (matching.length) {
        for (const { config, listing } of matching) if (listsSeason(listing, config, n)) addSource(n, pageTag(config, n), sample);
      } else if (listsSeason(probe, u, n)) addSource(n, tag, sample);
    }
  }
  const byId = new Map(upgrades.map(item => [item.episodeId, item]));
  for (const e of eps || []) {
    const n = e.seasonNumber, entry = season(n), offers = new Map(), item = byId.get(e.id);
    const upgrade = e.hasFile && item && (!item.episodeFileId || !e.episodeFileId || e.episodeFileId === item.episodeFileId) ? item : null;
    const addOffer = (service, confirmed, change) => {
      addSeason(n, service);
      const sample = entry.samples.get(service), res = Math.max(height(confirmed), height(sample));
      offers.set(service, { service, change, resolution: res ? `${res}p` : '', sample: confirmed && height(confirmed) >= height(sample) ? null : sample });
    };
    const add = tag => {
      if (!tag) return;
      for (const service of catalogs(tag, n, e.id)) addOffer(service);
    };
    const addSonarrMatch = (listing, config, match = listing.available?.[e.id]) => {
      if (!failed(listing, config, n) && accepts(listing, config, n, e.id, match)) add(pageTag(config, n));
    };
    const matches = sources.filter(x => x.listing.available?.[e.id]);
    for (const { listing, config } of matches) addSonarrMatch(listing, config);
    const merged = probe?.available?.[e.id], tag = merged?.source || u.service;
    if (merged && (!matches.length || merged.source && !matches.some(x => x.config.service === tag))) {
      const matching = sources.filter(x => x.config.service === tag);
      if (!matching.length) addSonarrMatch(probe, configs.find(x => x.service === tag) || { service: tag });
      else if (matching.length === 1 && accepts(probe, u, n, e.id, merged)) addSonarrMatch(matching[0].listing, matching[0].config, merged);
    }
    for (const tag of entry.byEpisodeId.get(e.id) || []) addOffer(tag);
    if (upgrade) {
      const tag = upgrade.service || pageTag(u, n), list = tag ? catalogs(tag, n, e.id) : [];
      const up = { video: upgrade.better }, w = cached?.configured_winners?.[n], wd = w?.service === tag && (w.display_service || w.service);
      const target = list.find(s => s === upgrade.display_service)
        || (wd && list.includes(wd) && height(entry.samples.get(wd)) >= height(up) && wd)
        || (height(up) && list.find(s => height(entry.samples.get(s)) >= height(up))) || list[0];
      if (target) addOffer(target, up, !upgrade.running && upgradeChange(upgrade));
    }
    episodes.set(e.id, { services: [...offers.values()], upgrade });
  }
  for (const [n, entry] of seasons) {
    const w = cached?.configured_winners?.[n];
    const [winner] = catalogs(probe?.qualities?.[n]?.service || w?.display_service || w?.service || pageTag(u, n), n);
    entry.winner = entry.samples.has(winner) ? winner : [...entry.samples].sort((a, b) => height(b[1]) - height(a[1]))[0]?.[0];
  }
  return { services, seasons, episodes };
}

export function seasonPills(season, checking) {
  const q = qualityText(season.samples.get(season.winner));
  if (!q) return checking ? '<span class="qpill muted" aria-hidden="true">Checking quality…</span>' : '';
  const tokens = (q.match(/Dolby Digital\+?|Dolby Vision|\S+/g) || []).filter(x => !['·', '+', '?', '?p'].includes(x));
  const estimate = season.samples.get(season.winner)?.estimate;
  if (estimate) tokens.unshift('Season estimate · ' + (estimate.score == null ? 'Score unknown' : estimate.score + ' points'));
  const label = esc(`Season sample from ${svc(season.winner)}`);
  return `<span class="season-quality" role="group" aria-label="${label}" title="${label}">${tokens.map(x => `<span class="qpill">${esc(x)}</span>`).join('')}</span>`;
}
export function availLine(list, disk, busy = false) {
  if (!list.length) return '';
  return `<span class="qavail">${list.map(({ service, resolution, sample, change }) => {
    const note = sample ? [`Season sample${sample.episode ? ` (${sample.episode})` : ''}`, qualityText(sample) || resolution].filter(Boolean).join(' · ') : '';
    const available = parseInt(resolution, 10);
    const comparison = !disk || !available ? '' : available > disk ? 'Higher resolution than on disk' : available < disk ? 'Lower resolution than on disk' : 'Same resolution as on disk';
    const label = !change || busy ? resolution : resolution && !change.endsWith(resolution) ? `${resolution} · ${change}` : change;
    return `<span class="offer">${serviceLogo(service, [note, comparison].filter(Boolean).join(' · '))}<span>${esc(label)}</span></span>`;
  }).join('')}</span>`;
}
