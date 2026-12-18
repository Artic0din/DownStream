import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useAppRuntime, useAppState } from '../../app/index';
import { codecName } from '../../ui/codecs';
import { Icon, attachSheetDrag, plural, say, seat, unseatFrom } from '../../ui/index';

export interface SelectableEpisode {
  id: number;
  seasonNumber: number;
  episodeNumber: number;
}

export interface TrackVideoItem {
  id: string;
  label?: string | null;
  height?: number | null;
  eq_height?: number | null;
  resolution?: string | null;
  codec?: string | null;
  codec_display?: string | null;
  range?: string | null;
  range_display?: string | null;
  range_badges?: string[] | null;
  bitrate?: number | null;
  fps?: number | string | null;
  drm?: string | null;
  estimated_bytes?: number | null;
}

export interface TrackAudioItem {
  id: string;
  language?: string | null;
  language_name?: string | null;
  codec?: string | null;
  codec_display?: string | null;
  channels?: string | number | null;
  bitrate?: number | null;
  atmos?: boolean;
  descriptive?: boolean;
  is_original?: boolean;
  track_name?: string | null;
  estimated_bytes?: number | null;
}

export interface TrackSubtitleItem {
  id: string;
  language?: string | null;
  language_name?: string | null;
  kind?: string | null;
  codec?: string | null;
  forced?: boolean;
  sdh?: boolean;
  cc?: boolean;
  track_name?: string | null;
}

export interface TrackChapterItem {
  timestamp?: string | null;
  name?: string | null;
}

export interface TrackEstimate {
  score?: number | null;
  reasons: string[];
}

export interface TrackDefaults {
  video?: string | null;
  video_range?: string | null;
  video_max_kbps?: number | null;
  audio?: string[] | null;
  subtitles?: string[] | null;
  chapters?: boolean;
  estimate?: TrackEstimate | null;
}

export interface SeasonTrackData {
  service?: string | null;
  episode?: string | null;
  error?: string | null;
  video?: TrackVideoItem[];
  audio?: TrackAudioItem[];
  subtitles?: TrackSubtitleItem[];
  chapters?: TrackChapterItem[];
  defaults?: TrackDefaults | null;
}

export interface TrackServiceEntry {
  tag: string;
  name?: string | null;
}

export interface TracksApiResponse {
  services?: TrackServiceEntry[];
  seasons?: Record<string, SeasonTrackData>;
}

export interface TrackSelection {
  video: string | null;
  audio: Set<string>;
  subtitles: Set<string>;
  chapters: boolean;
}

export interface TrackDownloadPlan {
  season: number;
  service: string;
  options: Record<string, unknown>;
  episodeIds: number[];
  bulk: boolean;
}

export interface TrackPickerSheetProps {
  open: boolean;
  tvdbId: number;
  defaultService?: string;
  sonarr?: string;
  selectedEps: readonly SelectableEpisode[];
  onConfirm: (plans: TrackDownloadPlan[]) => void;
  onClose: () => void;
}

function cmpPos(aS: number, aE: number, bS: number, bE: number): number {
  return aS - bS || aE - bE;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function episodeCode(e: SelectableEpisode): string {
  return `S${pad2(e.seasonNumber)}E${pad2(e.episodeNumber)}`;
}

function seasonLabel(n: number): string {
  return n ? `Season ${String(n)}` : 'Specials';
}

function matchRangeToken(body: string): ((e: SelectableEpisode) => boolean) | null {
  if (/^(?:all|\*)$/i.test(body)) {
    return () => true;
  }
  let m = /^S(\d+)E(\d+)\s*[-–]\s*S(\d+)E(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    const s2 = Number(m[3]);
    const e2 = Number(m[4]);
    const rev = cmpPos(s1, e1, s2, e2) > 0;
    const [aS, aE, bS, bE] = rev ? [s2, e2, s1, e1] : [s1, e1, s2, e2];
    return (e) =>
      cmpPos(e.seasonNumber, e.episodeNumber, aS, aE) >= 0 &&
      cmpPos(e.seasonNumber, e.episodeNumber, bS, bE) <= 0;
  }
  m = /^S(\d+)E(\d+)\s*[-–]\s*E?(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    const e2 = Number(m[3]);
    const lo = Math.min(e1, e2);
    const hi = Math.max(e1, e2);
    return (e) => e.seasonNumber === s1 && e.episodeNumber >= lo && e.episodeNumber <= hi;
  }
  m = /^S(\d+)E(\d+)\s*[-–]$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    return (e) => cmpPos(e.seasonNumber, e.episodeNumber, s1, e1) >= 0;
  }
  m = /^S(\d+)E(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const e1 = Number(m[2]);
    return (e) => e.seasonNumber === s1 && e.episodeNumber === e1;
  }
  m = /^S(\d+)\s*[-–]\s*S?(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    const s2 = Number(m[2]);
    const lo = Math.min(s1, s2);
    const hi = Math.max(s1, s2);
    return (e) => e.seasonNumber >= lo && e.seasonNumber <= hi;
  }
  m = /^S(\d+)\s*[-–]$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    return (e) => e.seasonNumber >= s1;
  }
  m = /^S(\d+)$/i.exec(body);
  if (m) {
    const s1 = Number(m[1]);
    return (e) => e.seasonNumber === s1;
  }
  m = /^E(\d+)\s*[-–]\s*E?(\d+)$/i.exec(body);
  if (m) {
    const e1 = Number(m[1]);
    const e2 = Number(m[2]);
    const lo = Math.min(e1, e2);
    const hi = Math.max(e1, e2);
    return (e) => e.episodeNumber >= lo && e.episodeNumber <= hi;
  }
  m = /^E(\d+)\s*[-–]$/i.exec(body);
  if (m) {
    const e1 = Number(m[1]);
    return (e) => e.episodeNumber >= e1;
  }
  m = /^E(\d+)$/i.exec(body);
  if (m) {
    const e1 = Number(m[1]);
    return (e) => e.episodeNumber === e1;
  }
  return null;
}

export function parseRangeExpr(
  text: string | null | undefined,
  selectableEps: readonly SelectableEpisode[] | null | undefined,
): Set<number> | null {
  const raw = (text ?? '').trim();
  if (!raw) {
    return null;
  }
  const parts = raw.split(',').map((p) => p.trim());
  if (parts.some((p) => !p)) {
    return null;
  }
  const tokens: Array<{ exclude: boolean; match: (e: SelectableEpisode) => boolean }> = [];
  for (const part of parts) {
    const exclude = /^[-!]/.test(part);
    const body = (exclude ? part.slice(1) : part).trim();
    const match = body ? matchRangeToken(body) : null;
    if (!match) {
      return null;
    }
    tokens.push({ exclude, match });
  }
  const eps = selectableEps ?? [];
  const inc = tokens.filter((t) => !t.exclude);
  const exc = tokens.filter((t) => t.exclude);
  const res = inc.length ? new Set<number>() : new Set<number>(eps.map((e) => e.id));
  for (const { match } of inc) {
    for (const e of eps) {
      if (match(e)) {
        res.add(e.id);
      }
    }
  }
  for (const { match } of exc) {
    for (const e of eps) {
      if (match(e)) {
        res.delete(e.id);
      }
    }
  }
  return res;
}

export function formatEpisodeSpans(
  selectedEps: readonly SelectableEpisode[] | null | undefined,
): string {
  if (!selectedEps?.length) {
    return '';
  }
  const sorted = [...selectedEps].sort((a, b) =>
    cmpPos(a.seasonNumber, a.episodeNumber, b.seasonNumber, b.episodeNumber),
  );
  const runs: Array<{ s: number; start: number; end: number }> = [];
  for (const e of sorted) {
    const cur = runs[runs.length - 1];
    if (cur && cur.s === e.seasonNumber && e.episodeNumber === cur.end) {
      continue;
    }
    if (cur && cur.s === e.seasonNumber && e.episodeNumber === cur.end + 1) {
      cur.end = e.episodeNumber;
    } else {
      runs.push({ s: e.seasonNumber, start: e.episodeNumber, end: e.episodeNumber });
    }
  }
  const spans = runs.map((r) =>
    r.start === r.end
      ? `S${pad2(r.s)}E${pad2(r.start)}`
      : `S${pad2(r.s)}E${pad2(r.start)}–E${pad2(r.end)}`,
  );
  return spans.length <= 4
    ? spans.join(', ')
    : `${spans.slice(0, 4).join(', ')} … +${String(spans.length - 4)} more`;
}

export function buildTrackOptions(
  sel: TrackSelection,
  data: SeasonTrackData | null | undefined,
  { bulk = false }: { bulk?: boolean } = {},
): Record<string, unknown> {
  const opts: Record<string, unknown> = {};
  const videos = data?.video ?? [];
  const audios = data?.audio ?? [];
  const subs = data?.subtitles ?? [];

  if (!sel.video) {
    opts['--no-video'] = true;
  } else {
    const v = videos.find((t) => t.id === sel.video);
    if (v) {
      const normH = (t: TrackVideoItem): number =>
        bulk ? (t.eq_height ?? t.height ?? 0) : (t.height ?? t.eq_height ?? 0);
      const qH = normH(v);
      if (qH > 0) {
        opts['--quality'] = String(qH);
      }
      if (v.codec) {
        opts['--vcodec'] = v.codec;
      }
      const defaults = data?.defaults;
      const isHybrid = Boolean(
        defaults && sel.video === defaults.video && defaults.video_range === 'HYBRID',
      );
      if (isHybrid) {
        opts['--range'] = 'HYBRID';
      } else if (v.range) {
        opts['--range'] = v.range === 'HDR10P' ? 'HDR10+' : v.range;
      }
      const peers = videos.filter(
        (t) =>
          normH(t) === qH &&
          (t.codec ?? '') === (v.codec ?? '') &&
          (t.range ?? '') === (v.range ?? ''),
      );
      const vBitrate = v.bitrate ?? 0;
      if (isHybrid && defaults) {
        const hybridMax = Number(defaults.video_max_kbps) || 0;
        if (hybridMax > 0) {
          opts['--vbitrate-range'] = `0-${String(Math.round(hybridMax))}`;
        } else if (vBitrate > 0 && peers.some((p) => (p.bitrate ?? 0) > vBitrate)) {
          const isDv = (v.range ?? '').toUpperCase() === 'DV';
          const hdrSet = new Set(['HDR10', 'HDR10P', 'HDR10+', 'HLG']);
          const comps = videos.filter(
            (t) =>
              normH(t) === qH &&
              (t.codec ?? '') === (v.codec ?? '') &&
              (isDv
                ? hdrSet.has((t.range ?? '').toUpperCase())
                : (t.range ?? '').toUpperCase() === 'DV'),
          );
          const compBrs = comps.map((t) => Number(t.bitrate) || 0).filter((b) => b > 0);
          let cap = Math.ceil(vBitrate * 1.05);
          if (compBrs.length && !compBrs.some((b) => b <= cap)) {
            cap = Math.ceil(Math.min(...compBrs) * 1.05);
          }
          if (peers.some((p) => (p.bitrate ?? 0) > cap)) {
            opts['--vbitrate-range'] = `0-${String(cap)}`;
          }
        }
      } else if (vBitrate > 0 && peers.some((p) => (p.bitrate ?? 0) > vBitrate)) {
        if (bulk) {
          opts['--vbitrate-range'] = `0-${String(Math.ceil(vBitrate * 1.05))}`;
        } else {
          opts['--vbitrate'] = Math.round(vBitrate);
        }
      }
    }
  }

  const pickedAudio = audios.filter((t) => sel.audio.has(t.id));
  if (!pickedAudio.length) {
    opts['--no-audio'] = true;
  } else {
    const langs = [
      ...new Set(pickedAudio.map((t) => t.language).filter((x): x is string => Boolean(x))),
    ];
    if (langs.length) {
      opts['--a-lang'] = langs.join(',');
    }
    const descCount = pickedAudio.filter((t) => t.descriptive).length;
    if (descCount === pickedAudio.length) {
      opts['--audio-description-only'] = true;
    } else if (descCount > 0) {
      opts['--audio-description'] = true;
    }
    const langSet = new Set(langs);
    const langPool = langSet.size
      ? audios.filter((t) => Boolean(t.language) && langSet.has(t.language as string))
      : audios;
    if (langPool.some((t) => t.atmos) && !pickedAudio.some((t) => t.atmos)) {
      opts['--noatmos'] = true;
    }
    const pickedCodecs = [
      ...new Set(pickedAudio.map((t) => t.codec).filter((x): x is string => Boolean(x))),
    ];
    const poolCodecs = new Set(
      langPool.map((t) => t.codec).filter((x): x is string => Boolean(x)),
    );
    if (pickedCodecs.length > 1) {
      opts['--acodec'] = pickedCodecs.join(',');
    } else if (pickedCodecs.length === 1 && poolCodecs.size > 1) {
      opts['--acodec'] = pickedCodecs[0];
    }
    const pickedCh = [
      ...new Set(
        pickedAudio.map((t) => String(t.channels ?? '').trim()).filter(Boolean),
      ),
    ];
    const poolCh = new Set(
      langPool.map((t) => String(t.channels ?? '').trim()).filter(Boolean),
    );
    const firstCh = pickedCh[0];
    if (pickedCh.length === 1 && poolCh.size > 1 && firstCh && /^\d+(?:\.\d+)?$/.test(firstCh)) {
      const chNum = Number(firstCh);
      if (Number.isFinite(chNum) && chNum > 0) {
        opts['--channels'] = chNum;
      }
    }
    const pickedBrs = [...new Set(pickedAudio.map((t) => Number(t.bitrate) || 0))];
    const br = pickedBrs[0] ?? 0;
    if (pickedBrs.length === 1 && br > 0) {
      const hasHigherPeer = pickedAudio.some((t) =>
        audios.some(
          (p) =>
            (p.language ?? '') === (t.language ?? '') &&
            (p.codec ?? '') === (t.codec ?? '') &&
            String(p.channels ?? '').trim() === String(t.channels ?? '').trim() &&
            Boolean(p.atmos) === Boolean(t.atmos) &&
            Boolean(p.descriptive) === Boolean(t.descriptive) &&
            (Number(p.bitrate) || 0) > br,
        ),
      );
      if (hasHigherPeer) {
        if (bulk) {
          opts['--abitrate-range'] = `0-${String(Math.ceil(br * 1.05))}`;
        } else {
          opts['--abitrate'] = Math.round(br);
        }
      }
    }
  }

  const pickedSubs = subs.filter((t) => sel.subtitles.has(t.id));
  if (!pickedSubs.length) {
    opts['--no-subs'] = true;
  } else {
    const forced = pickedSubs.filter((t) => t.forced);
    const nonForced = pickedSubs.filter((t) => !t.forced);
    const fLangs = [
      ...new Set(forced.map((t) => t.language).filter((x): x is string => Boolean(x))),
    ];
    const nfLangs = [
      ...new Set(nonForced.map((t) => t.language).filter((x): x is string => Boolean(x))),
    ];
    if (!nonForced.length) {
      opts['--forced-subs-only'] = true;
      if (fLangs.length) {
        opts['--forced-s-lang'] = fLangs.join(',');
      }
    } else {
      if (nfLangs.length) {
        opts['--s-lang'] = nfLangs.join(',');
      }
      if (forced.length) {
        opts['--forced-subs'] = true;
        const same =
          fLangs.length === nfLangs.length && fLangs.every((l) => nfLangs.includes(l));
        if (fLangs.length && !same) {
          opts['--forced-s-lang'] = fLangs.join(',');
        }
      }
      const nfSet = new Set(nfLangs);
      const nfPool = subs.filter(
        (t) => !t.forced && (!nfSet.size || (Boolean(t.language) && nfSet.has(t.language as string))),
      );
      if (
        nfPool.some((t) => t.sdh || t.cc) &&
        nfPool.some((t) => !t.sdh && !t.cc)
      ) {
        const pickedSdh = nonForced.some((t) => t.sdh || t.cc);
        const pickedPlain = nonForced.some((t) => !t.sdh && !t.cc);
        if (pickedSdh && !pickedPlain) {
          opts['--sdh-mode'] = 'instead';
        } else if (!pickedSdh && pickedPlain) {
          opts['--sdh-mode'] = 'off';
        } else if (pickedSdh && pickedPlain) {
          opts['--sdh-mode'] = 'in_addition';
        }
      }
    }
  }

  if ((data?.chapters?.length ?? 0) > 0 && !sel.chapters) {
    opts['--no-chapters'] = true;
  }
  return opts;
}

function fmtBytes(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) {
    return '';
  }
  if (bytes >= 1e9) {
    return `${(bytes / 1e9).toFixed(1)} GB`;
  }
  if (bytes >= 1e6) {
    return `${String(Math.round(bytes / 1e6))} MB`;
  }
  return `${String(Math.ceil(bytes / 1e3))} KB`;
}

function fmtBitrate(kbps: number | null | undefined, mbps = false): string {
  if (!kbps || kbps <= 0) {
    return '';
  }
  return mbps || kbps >= 1000
    ? `${(kbps / 1000).toFixed(1)} Mbps`
    : `${String(Math.round(kbps))} kbps`;
}

function rangeCls(b: string): string {
  if (b === 'DV' || b === 'Hybrid') {
    return 'trk-b-dv';
  }
  return /HDR|HLG/i.test(b) ? 'trk-b-hdr' : '';
}

function videoHaystack(t: TrackVideoItem): string {
  return [
    t.label,
    t.resolution,
    t.codec,
    t.codec_display,
    codecName(t.codec_display || t.codec),
    t.range,
    t.range_display,
    ...(t.range_badges ?? []),
    t.drm,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
}

function audioHaystack(t: TrackAudioItem): string {
  return [
    t.language,
    t.language_name,
    t.codec,
    t.codec_display,
    codecName(t.codec_display || t.codec),
    t.channels != null ? String(t.channels) : '',
    t.atmos ? 'atmos' : '',
    t.descriptive ? 'ad descriptive' : '',
    t.is_original ? 'original' : '',
    t.track_name,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
}

function subtitleHaystack(t: TrackSubtitleItem): string {
  return [
    t.language,
    t.language_name,
    t.kind,
    t.codec,
    t.forced ? 'forced' : '',
    t.sdh ? 'sdh' : '',
    t.cc ? 'cc' : '',
    t.track_name,
  ]
    .filter(Boolean)
    .join(' ')
    .toLowerCase();
}

function defaultSelection(d: SeasonTrackData | null | undefined): TrackSelection {
  return {
    video: d?.defaults?.video ?? null,
    audio: new Set(d?.defaults?.audio ?? []),
    subtitles: new Set(d?.defaults?.subtitles ?? []),
    chapters: Boolean(d?.defaults?.chapters),
  };
}

function audioGroupKey(t: TrackAudioItem): string {
  return `${t.language ?? ''}|${t.codec ?? ''}|${t.descriptive ? '1' : '0'}`;
}

interface SeasonState {
  season: number;
  eps: SelectableEpisode[];
  service: string;
  loading: boolean;
  error: string;
  data: SeasonTrackData | null;
  sel: TrackSelection;
}

function hasMedia(st: SeasonState): boolean {
  return Boolean(st.sel.video) || st.sel.audio.size > 0 || st.sel.subtitles.size > 0;
}

type MediaTab = 'video' | 'audio' | 'subtitles' | 'all';

function TrackPickerContent({
  tvdbId,
  defaultService = '',
  sonarr = '',
  selectedEps,
  onConfirm,
  onClose,
}: Omit<TrackPickerSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const grabRef = useRef<HTMLDivElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const seqRef = useRef<Map<number, number>>(new Map());
  const mountedRef = useRef(true);

  const sortedEps = useMemo(
    () =>
      [...selectedEps].sort((a, b) =>
        cmpPos(a.seasonNumber, a.episodeNumber, b.seasonNumber, b.episodeNumber),
      ),
    [selectedEps],
  );
  const seasons = useMemo(
    () => [...new Set(sortedEps.map((e) => e.seasonNumber))].sort((a, b) => a - b),
    [sortedEps],
  );

  const [seasonMap, setSeasonMap] = useState<Map<number, SeasonState>>(() => {
    const map = new Map<number, SeasonState>();
    for (const n of seasons) {
      map.set(n, {
        season: n,
        eps: sortedEps.filter((e) => e.seasonNumber === n),
        service: defaultService,
        loading: true,
        error: '',
        data: null,
        sel: defaultSelection(null),
      });
    }
    return map;
  });
  const [activeSeason, setActiveSeason] = useState<number>(() => seasons[0] ?? 1);
  const [activeTab, setActiveTab] = useState<MediaTab>('video');
  const [filterText, setFilterText] = useState('');
  const [services, setServices] = useState<TrackServiceEntry[]>([]);
  const [chaptersOpen, setChaptersOpen] = useState(false);

  const fetchSeasonTracks = useCallback(
    async (targetSeasons: number[], service = '') => {
      const episodeIds: Record<string, number[]> = {};
      const seqs = new Map<number, number>();
      for (const n of targetSeasons) {
        const eps = sortedEps.filter((e) => e.seasonNumber === n);
        episodeIds[String(n)] = eps.map((e) => e.id);
        const nextSeq = (seqRef.current.get(n) ?? 0) + 1;
        seqRef.current.set(n, nextSeq);
        seqs.set(n, nextSeq);
      }

      try {
        const res = await runtime.http.request<TracksApiResponse>(
          `/api/series/${String(tvdbId)}/tracks`,
          {
            method: 'POST',
            body: {
              seasons: targetSeasons,
              episodeIds,
              ...(service ? { service } : {}),
              ...(sonarr ? { sonarr } : {}),
            },
          },
        );
        if (!mountedRef.current) {
          return;
        }
        if (Array.isArray(res.services) && res.services.length > 0) {
          setServices(res.services);
        }
        setSeasonMap((prev) => {
          const next = new Map(prev);
          for (const n of targetSeasons) {
            if (seqRef.current.get(n) !== seqs.get(n)) {
              continue;
            }
            const cur = next.get(n);
            if (!cur) {
              continue;
            }
            const sData = res.seasons?.[String(n)] ?? {
              error: `No track data returned for ${seasonLabel(n)}`,
            };
            next.set(n, {
              ...cur,
              loading: false,
              data: sData,
              service: sData.service ?? cur.service,
              error: sData.error ?? '',
              sel: defaultSelection(sData),
            });
          }
          return next;
        });
      } catch (caught: unknown) {
        if (!mountedRef.current) {
          return;
        }
        const message = caught instanceof Error ? caught.message : 'Failed to load tracks';
        setSeasonMap((prev) => {
          const next = new Map(prev);
          for (const n of targetSeasons) {
            if (seqRef.current.get(n) !== seqs.get(n)) {
              continue;
            }
            const cur = next.get(n);
            if (!cur) {
              continue;
            }
            next.set(n, {
              ...cur,
              loading: false,
              error: message,
            });
          }
          return next;
        });
      }
    },
    [runtime.http, sonarr, sortedEps, tvdbId],
  );

  const probeSeasons = useCallback(
    async (targetSeasons: number[], service = '') => {
      setSeasonMap((prev) => {
        const next = new Map(prev);
        for (const n of targetSeasons) {
          const cur = next.get(n);
          if (cur) {
            next.set(n, {
              ...cur,
              loading: true,
              error: '',
              service: service || cur.service,
            });
          }
        }
        return next;
      });
      await fetchSeasonTracks(targetSeasons, service);
    },
    [fetchSeasonTracks],
  );

  useEffect(() => {
    mountedRef.current = true;
    const episodeIds: Record<string, number[]> = {};
    const seqs = new Map<number, number>();
    for (const n of seasons) {
      const eps = sortedEps.filter((e) => e.seasonNumber === n);
      episodeIds[String(n)] = eps.map((e) => e.id);
      const nextSeq = (seqRef.current.get(n) ?? 0) + 1;
      seqRef.current.set(n, nextSeq);
      seqs.set(n, nextSeq);
    }
    void runtime.http
      .request<TracksApiResponse>(`/api/series/${String(tvdbId)}/tracks`, {
        method: 'POST',
        body: {
          seasons,
          episodeIds,
          ...(sonarr ? { sonarr } : {}),
        },
      })
      .then(
        (res) => {
          if (!mountedRef.current) {
            return;
          }
          if (Array.isArray(res.services) && res.services.length > 0) {
            setServices(res.services);
          }
          setSeasonMap((prev) => {
            const next = new Map(prev);
            for (const n of seasons) {
              if (seqRef.current.get(n) !== seqs.get(n)) {
                continue;
              }
              const cur = next.get(n);
              if (!cur) {
                continue;
              }
              const sData = res.seasons?.[String(n)] ?? {
                error: `No track data returned for ${seasonLabel(n)}`,
              };
              next.set(n, {
                ...cur,
                loading: false,
                data: sData,
                service: sData.service ?? cur.service,
                error: sData.error ?? '',
                sel: defaultSelection(sData),
              });
            }
            return next;
          });
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          const message = caught instanceof Error ? caught.message : 'Failed to load tracks';
          setSeasonMap((prev) => {
            const next = new Map(prev);
            for (const n of seasons) {
              if (seqRef.current.get(n) !== seqs.get(n)) {
                continue;
              }
              const cur = next.get(n);
              if (!cur) {
                continue;
              }
              next.set(n, {
                ...cur,
                loading: false,
                error: message,
              });
            }
            return next;
          });
        },
      );
    return () => {
      mountedRef.current = false;
    };
  }, [runtime.http, seasons, sonarr, sortedEps, tvdbId]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return undefined;
    }
    if (!dialog.open) {
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
      }
    }
    seat();
    const grab = grabRef.current;
    const detachDrag = grab ? attachSheetDrag(dialog, grab) : null;
    headingRef.current?.focus({ preventScroll: true });

    const handleCancel = (event: Event) => {
      event.preventDefault();
      onClose();
    };
    dialog.addEventListener('cancel', handleCancel);

    return () => {
      detachDrag?.();
      dialog.removeEventListener('cancel', handleCancel);
      unseatFrom(dialog);
      if (dialog.open && typeof dialog.close === 'function') {
        dialog.close();
      }
      seat();
    };
  }, [onClose]);

  const currentSeason = seasonMap.get(activeSeason);
  if (!currentSeason) {
    return null;
  }

  const updateCurrentSel = (updater: (sel: TrackSelection, st: SeasonState) => TrackSelection) => {
    setSeasonMap((prev) => {
      const cur = prev.get(activeSeason);
      if (!cur) {
        return prev;
      }
      const next = new Map(prev);
      next.set(activeSeason, { ...cur, sel: updater(cur.sel, cur) });
      return next;
    });
  };

  const q = filterText.trim().toLowerCase();
  const filteredVideos = (currentSeason.data?.video ?? []).filter(
    (v) => !q || videoHaystack(v).includes(q),
  );
  const filteredAudios = (currentSeason.data?.audio ?? []).filter(
    (a) => !q || audioHaystack(a).includes(q),
  );
  const filteredSubs = (currentSeason.data?.subtitles ?? []).filter(
    (t) => !q || subtitleHaystack(t).includes(q),
  );

  const hybridVid =
    currentSeason.data?.defaults?.video_range === 'HYBRID'
      ? (currentSeason.data.defaults.video ?? null)
      : null;

  const isSeasonReady = !currentSeason.loading && !currentSeason.error && Boolean(currentSeason.data);
  const allReady = seasons.every((n) => {
    const x = seasonMap.get(n);
    return Boolean(x && !x.loading && !x.error && x.data && hasMedia(x));
  });

  const repCode =
    currentSeason.data?.episode ??
    (currentSeason.eps[0] ? episodeCode(currentSeason.eps[0]) : '');
  const svcName =
    services.find((x) => x.tag === currentSeason.service)?.name ??
    (currentSeason.service ? svc(currentSeason.service) : '');
  const caption =
    currentSeason.eps.length > 1
      ? `From ${repCode}${svcName ? ` · ${svcName}` : ''} · applies to ${plural(currentSeason.eps.length, 'episode')}`
      : `${repCode}${svcName ? ` · ${svcName}` : ''}`;

  const vCount = currentSeason.sel.video ? 1 : 0;
  const aCount = currentSeason.sel.audio.size;
  const sCount = currentSeason.sel.subtitles.size;
  const chCount = (currentSeason.data?.chapters?.length ?? 0) > 0 && currentSeason.sel.chapters ? 1 : 0;
  const totalSelected = vCount + aCount + sCount + chCount;
  const footParts = [
    `${String(totalSelected)} selected`,
    vCount ? `${String(vCount)} video` : '',
    aCount ? `${String(aCount)} audio` : '',
    sCount ? plural(sCount, 'sub') : '',
    chCount ? 'chapters' : '',
  ]
    .filter(Boolean)
    .join(' · ');

  const estimate = currentSeason.data?.defaults?.estimate;
  const estimateNote = estimate
    ? estimate.reasons.join(', ') ||
      (estimate.score == null ? 'Score unknown' : `${String(estimate.score)} points`)
    : '';

  const renderVideoRow = (v: TrackVideoItem) => {
    const checked = currentSeason.sel.video === v.id;
    const isHybrid = v.id === hybridVid;
    const rawBadges = v.range_badges?.length
      ? v.range_badges
      : [v.range_display ?? v.range ?? ''].filter(Boolean);
    const rangeBadges =
      isHybrid && !rawBadges.some((b) => /hybrid/i.test(b))
        ? [...rawBadges, 'Hybrid']
        : rawBadges;
    const meta = [
      v.resolution ? v.resolution.replace('x', '×') : '',
      fmtBitrate(v.bitrate, true),
      v.fps ? `${String(v.fps)} fps` : '',
      v.drm ?? '',
    ]
      .filter(Boolean)
      .join(' · ');
    const sz = fmtBytes(v.estimated_bytes);
    const br = fmtBitrate(v.bitrate, true);
    return (
      <label className={`trk-row${checked ? ' on' : ''}`} key={v.id}>
        <input
          className="tick"
          type="checkbox"
          data-trk-kind="video"
          value={v.id}
          checked={checked}
          onChange={(e) => {
            const on = e.target.checked;
            updateCurrentSel((sel) => ({ ...sel, video: on ? v.id : null }));
          }}
        />
        <span className="trk-main">
          <span className="trk-top">
            <span className="trk-lbl">
              {v.label ?? (v.height ? `${String(v.height)}p` : 'Video')}
            </span>
            <span className="trk-badges">
              {v.codec_display || v.codec ? (
                <span className="trk-badge">{codecName(v.codec_display || v.codec)}</span>
              ) : null}
              {rangeBadges.map((b, idx) => (
                <span className={`trk-badge ${rangeCls(b)}`.trim()} key={`${b}-${String(idx)}`}>
                  {b}
                </span>
              ))}
            </span>
          </span>
          {meta ? <span className="trk-meta num">{meta}</span> : null}
        </span>
        <span className="trk-side num">
          {sz ? <span className="trk-sz">{sz}</span> : null}
          {br ? <span className="trk-br">{br}</span> : null}
        </span>
      </label>
    );
  };

  const renderAudioRow = (a: TrackAudioItem) => {
    const checked = currentSeason.sel.audio.has(a.id);
    const meta = [fmtBitrate(a.bitrate), a.language ?? '', a.track_name ?? '']
      .filter(Boolean)
      .join(' · ');
    const sz = fmtBytes(a.estimated_bytes);
    return (
      <label className={`trk-row${checked ? ' on' : ''}`} key={a.id}>
        <input
          className="tick"
          type="checkbox"
          data-trk-kind="audio"
          value={a.id}
          checked={checked}
          onChange={(e) => {
            const on = e.target.checked;
            updateCurrentSel((sel, st) => {
              const nextAudio = new Set(sel.audio);
              if (on) {
                const gk = audioGroupKey(a);
                for (const other of st.data?.audio ?? []) {
                  if (other.id !== a.id && audioGroupKey(other) === gk) {
                    nextAudio.delete(other.id);
                  }
                }
                nextAudio.add(a.id);
              } else {
                nextAudio.delete(a.id);
              }
              return { ...sel, audio: nextAudio };
            });
          }}
        />
        <span className="trk-main">
          <span className="trk-top">
            <span className="trk-lbl">{a.language_name ?? a.language ?? 'Unknown'}</span>
            <span className="trk-badges">
              {a.codec_display || a.codec ? (
                <span className={`trk-badge${a.atmos ? ' trk-b-dv' : ''}`}>
                  {codecName(a.codec_display || a.codec)}
                </span>
              ) : null}
              {a.channels ? <span className="trk-badge">{String(a.channels)}</span> : null}
              {a.is_original ? <span className="trk-badge trk-b-ok">Original</span> : null}
              {a.descriptive ? <span className="trk-badge trk-b-hdr">AD</span> : null}
            </span>
          </span>
          {meta ? <span className="trk-meta num">{meta}</span> : null}
        </span>
        <span className="trk-side num">{sz ? <span className="trk-sz">{sz}</span> : null}</span>
      </label>
    );
  };

  const renderSubRow = (sub: TrackSubtitleItem) => {
    const checked = currentSeason.sel.subtitles.has(sub.id);
    const kind = sub.kind ?? 'Subtitle';
    const kCls = sub.forced ? ' trk-b-hdr' : sub.sdh || sub.cc ? ' trk-b-dv' : '';
    const meta = [sub.language ?? '', codecName(sub.codec), sub.track_name ?? '']
      .filter(Boolean)
      .join(' · ');
    return (
      <label className={`trk-row${checked ? ' on' : ''}`} key={sub.id}>
        <input
          className="tick"
          type="checkbox"
          data-trk-kind="subtitles"
          value={sub.id}
          checked={checked}
          onChange={(e) => {
            const on = e.target.checked;
            updateCurrentSel((sel) => {
              const nextSubs = new Set(sel.subtitles);
              if (on) {
                nextSubs.add(sub.id);
              } else {
                nextSubs.delete(sub.id);
              }
              return { ...sel, subtitles: nextSubs };
            });
          }}
        />
        <span className="trk-main">
          <span className="trk-top">
            <span className="trk-lbl">{sub.language_name ?? sub.language ?? 'Unknown'}</span>
            <span className="trk-badges">
              <span className={`trk-badge${kCls}`}>{kind}</span>
            </span>
          </span>
          {meta ? <span className="trk-meta">{meta}</span> : null}
        </span>
        <span className="trk-side" />
      </label>
    );
  };

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLDialogElement>) => {
    if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') {
      return;
    }
    const target = e.target;
    if (!(target instanceof HTMLElement)) {
      return;
    }
    const tab = target.closest<HTMLElement>('[role="tab"]');
    if (!tab?.parentElement) {
      return;
    }
    const list = [...tab.parentElement.querySelectorAll<HTMLElement>('[role="tab"]')];
    const idx = list.indexOf(tab);
    const next = list[(idx + (e.key === 'ArrowRight' ? 1 : -1) + list.length) % list.length];
    if (next) {
      e.preventDefault();
      next.focus();
      next.click();
    }
  };

  const chapters = currentSeason.data?.chapters ?? [];
  const hasVisibleContent =
    activeTab === 'video'
      ? filteredVideos.length > 0
      : activeTab === 'audio'
        ? filteredAudios.length > 0
        : activeTab === 'subtitles'
          ? filteredSubs.length > 0
          : filteredVideos.length + filteredAudios.length + filteredSubs.length > 0;

  const vN = currentSeason.data?.video?.length ?? 0;
  const aN = currentSeason.data?.audio?.length ?? 0;
  const sN = currentSeason.data?.subtitles?.length ?? 0;

  const dialogNode = (
    <dialog
      ref={dialogRef}
      className="sheet track-sheet"
      aria-labelledby="trk-t"
      onKeyDown={handleTabKeyDown}
    >
      <div ref={grabRef} className="grab" />
      <div className="bar-h">
        <span>
          <button className="btn sm" type="button" data-close="" onClick={onClose}>
            Cancel
          </button>
        </span>
        <h2 ref={headingRef} id="trk-t" tabIndex={-1}>
          Choose Tracks
        </h2>
        <span className="trk-head-cnt num">{plural(sortedEps.length, 'episode')}</span>
      </div>

      <div className="trk-seasons" data-trk-seasons="" hidden={seasons.length <= 1}>
        {seasons.length > 1 ? (
          <div className="trk-tablist" role="tablist" aria-label="Seasons">
            {seasons.map((n) => {
              const x = seasonMap.get(n);
              const on = n === activeSeason;
              const bad = Boolean(x && !x.loading && (Boolean(x.error) || !hasMedia(x)));
              return (
                <button
                  key={n}
                  className={`trk-tab${on ? ' on' : ''}`}
                  id={`trk-st-${String(n)}`}
                  type="button"
                  role="tab"
                  aria-selected={on}
                  tabIndex={on ? 0 : -1}
                  aria-controls="trk-season-panel"
                  data-trk-season={String(n)}
                  onClick={() => {
                    setActiveSeason(n);
                    setChaptersOpen(false);
                  }}
                >
                  {seasonLabel(n)} ·{' '}
                  <span className="num">{plural(x?.eps.length ?? 0, 'ep')}</span>
                  {bad ? (
                    <>
                      <span className="trk-dot" aria-hidden="true" />
                      <span className="sr"> (needs attention)</span>
                    </>
                  ) : null}
                </button>
              );
            })}
          </div>
        ) : null}
      </div>

      <div
        className="trk-panel"
        id="trk-season-panel"
        role={seasons.length > 1 ? 'tabpanel' : undefined}
        aria-labelledby={seasons.length > 1 ? `trk-st-${String(activeSeason)}` : undefined}
      >
        <div className="trk-meta-bar" data-trk-meta="">
          <span className="trk-cap">{caption}</span>
          {services.length > 1 ? (
            <select
              className="field trk-svc"
              data-trk-svc=""
              aria-label="Service"
              disabled={currentSeason.loading}
              value={currentSeason.service}
              onChange={(e) => {
                void probeSeasons([activeSeason], e.target.value);
              }}
            >
              {services.map((x) => (
                <option value={x.tag} key={x.tag}>
                  {x.name ?? svc(x.tag)}
                </option>
              ))}
            </select>
          ) : null}
        </div>

        <div className="trk-tabs" data-trk-tabs="" hidden={!isSeasonReady}>
          {isSeasonReady ? (
            <div className="trk-tablist" role="tablist" aria-label="Track type">
              {(
                [
                  ['video', `Video ${String(vCount)}/${String(vN)}`],
                  ['audio', `Audio ${String(aCount)}/${String(aN)}`],
                  ['subtitles', `Subtitles ${String(sCount)}/${String(sN)}`],
                  ['all', `All ${String(vN + aN + sN)}`],
                ] as const
              ).map(([k, lbl]) => {
                const on = k === activeTab;
                return (
                  <button
                    key={k}
                    className={`trk-tab${on ? ' on' : ''}`}
                    id={`trk-mt-${k}`}
                    type="button"
                    role="tab"
                    aria-selected={on}
                    tabIndex={on ? 0 : -1}
                    aria-controls="trk-media-panel"
                    data-trk-tab={k}
                    onClick={() => {
                      setActiveTab(k);
                    }}
                  >
                    {lbl}
                  </button>
                );
              })}
            </div>
          ) : null}
        </div>

        <div className="trk-tools" data-trk-tools="" hidden={!isSeasonReady}>
          <div className="trk-search">
            <Icon name="search" />
            <input
              type="search"
              data-trk-q=""
              aria-label="Filter tracks"
              placeholder="Filter by quality, codec, language, or SDH…"
              autoComplete="off"
              spellCheck={false}
              value={filterText}
              onChange={(e) => {
                setFilterText(e.target.value);
              }}
            />
          </div>
          <div className="trk-quick">
            <button
              className="btn sm"
              type="button"
              data-trk-all=""
              onClick={() => {
                updateCurrentSel((sel, st) => {
                  let nextVideo = sel.video;
                  const nextAudio = new Set(sel.audio);
                  const nextSubs = new Set(sel.subtitles);
                  const pickVideo = () => {
                    const first = filteredVideos[0];
                    if (first) {
                      nextVideo = first.id;
                    }
                  };
                  const pickAudio = () => {
                    const used = new Set(
                      (st.data?.audio ?? [])
                        .filter((a) => nextAudio.has(a.id))
                        .map(audioGroupKey),
                    );
                    for (const t of filteredAudios) {
                      const gk = audioGroupKey(t);
                      if (!used.has(gk)) {
                        used.add(gk);
                        nextAudio.add(t.id);
                      }
                    }
                  };
                  const pickSubs = () => {
                    for (const t of filteredSubs) {
                      nextSubs.add(t.id);
                    }
                  };
                  if (activeTab === 'video') {
                    pickVideo();
                  } else if (activeTab === 'audio') {
                    pickAudio();
                  } else if (activeTab === 'subtitles') {
                    pickSubs();
                  } else {
                    pickVideo();
                    pickAudio();
                    pickSubs();
                  }
                  return { ...sel, video: nextVideo, audio: nextAudio, subtitles: nextSubs };
                });
              }}
            >
              Select All
            </button>
            <button
              className="btn sm"
              type="button"
              data-trk-clear=""
              onClick={() => {
                updateCurrentSel((sel) => {
                  let nextVideo = sel.video;
                  const nextAudio = new Set(sel.audio);
                  const nextSubs = new Set(sel.subtitles);
                  if (activeTab === 'video') {
                    nextVideo = null;
                  } else if (activeTab === 'audio') {
                    for (const t of filteredAudios) {
                      nextAudio.delete(t.id);
                    }
                  } else if (activeTab === 'subtitles') {
                    for (const t of filteredSubs) {
                      nextSubs.delete(t.id);
                    }
                  } else {
                    nextVideo = null;
                    nextAudio.clear();
                    nextSubs.clear();
                  }
                  return { ...sel, video: nextVideo, audio: nextAudio, subtitles: nextSubs };
                });
              }}
            >
              Clear
            </button>
          </div>
        </div>

        <div
          className="trk-body"
          id="trk-media-panel"
          data-trk-body=""
          role={isSeasonReady ? 'tabpanel' : undefined}
          aria-labelledby={isSeasonReady ? `trk-mt-${activeTab}` : undefined}
        >
          {currentSeason.loading ? (
            <div className="trk-state" role="status">
              <span className="spin" aria-hidden="true" />
              <span>Inspecting tracks…</span>
            </div>
          ) : currentSeason.error ? (
            <div className="group">
              <div className="inline-err" role="alert">
                <Icon name="alert" />
                <span>{currentSeason.error}</span>
              </div>
              <button
                className="cell go"
                type="button"
                data-trk-retry=""
                onClick={() => {
                  void probeSeasons([activeSeason], currentSeason.service);
                }}
              >
                <span>Try Again</span>
                <Icon name="chev" className="chev" />
              </button>
            </div>
          ) : (
            <>
              {estimateNote ? <p className="fnote">Season estimate · {estimateNote}</p> : null}
              {!hasVisibleContent ? (
                <p className="trk-empty quiet">
                  {filterText.trim()
                    ? 'No tracks match your filter.'
                    : 'No tracks available in this category.'}
                </p>
              ) : activeTab === 'video' ? (
                <div className="group trk-list">{filteredVideos.map(renderVideoRow)}</div>
              ) : activeTab === 'audio' ? (
                <div className="group trk-list">{filteredAudios.map(renderAudioRow)}</div>
              ) : activeTab === 'subtitles' ? (
                <div className="group trk-list">{filteredSubs.map(renderSubRow)}</div>
              ) : (
                <>
                  {filteredVideos.length > 0 ? (
                    <>
                      <div className="trk-sec-h">Video</div>
                      <div className="group trk-list">{filteredVideos.map(renderVideoRow)}</div>
                    </>
                  ) : null}
                  {filteredAudios.length > 0 ? (
                    <>
                      <div className="trk-sec-h">Audio</div>
                      <div className="group trk-list">{filteredAudios.map(renderAudioRow)}</div>
                    </>
                  ) : null}
                  {filteredSubs.length > 0 ? (
                    <>
                      <div className="trk-sec-h">Subtitles</div>
                      <div className="group trk-list">{filteredSubs.map(renderSubRow)}</div>
                    </>
                  ) : null}
                </>
              )}
              {chapters.length > 0 ? (
                <div className="group trk-ch">
                  <div className="trk-ch-head">
                    <label className="trk-ch-toggle">
                      <input
                        className="tick"
                        type="checkbox"
                        data-trk-chapters=""
                        checked={currentSeason.sel.chapters}
                        onChange={(e) => {
                          const checked = e.target.checked;
                          updateCurrentSel((sel) => ({ ...sel, chapters: checked }));
                        }}
                      />
                      <span>Include Chapters</span>
                    </label>
                    <button
                      className="btn sm"
                      type="button"
                      data-trk-ch-exp=""
                      aria-expanded={chaptersOpen}
                      aria-controls="trk-ch-list"
                      onClick={() => {
                        setChaptersOpen((v) => !v);
                      }}
                    >
                      Chapters ({chapters.length})
                    </button>
                  </div>
                  <ol className="trk-ch-list" id="trk-ch-list" hidden={!chaptersOpen}>
                    {chapters.map((c, idx) => (
                      <li key={idx}>
                        <span className="num">{c.timestamp ?? ''}</span>
                        <span>{c.name ?? ''}</span>
                      </li>
                    ))}
                  </ol>
                </div>
              ) : null}
            </>
          )}
        </div>
      </div>

      <div className="trk-foot" data-trk-foot="">
        <span className="trk-sum num">
          {currentSeason.loading
            ? 'Loading tracks…'
            : currentSeason.error
              ? 'Resolve season error to continue'
              : footParts}
        </span>
        <span className="trk-foot-acts">
          <button
            className="btn sm"
            type="button"
            data-trk-reset=""
            disabled={!isSeasonReady}
            onClick={() => {
              updateCurrentSel((_sel, st) => defaultSelection(st.data));
              say('Tracks reset to defaults');
            }}
          >
            Reset
          </button>
          <button
            className="btn sm"
            type="button"
            data-trk-clear-all=""
            disabled={!isSeasonReady}
            onClick={() => {
              updateCurrentSel(() => ({
                video: null,
                audio: new Set(),
                subtitles: new Set(),
                chapters: false,
              }));
            }}
          >
            Clear All
          </button>
          <button
            className="btn primary"
            type="button"
            data-trk-submit=""
            disabled={!allReady}
            onClick={() => {
              const plans: TrackDownloadPlan[] = seasons.map((n) => {
                const x = seasonMap.get(n);
                const bulk = (x?.eps.length ?? 0) > 1;
                return {
                  season: n,
                  service: x?.service ?? '',
                  options: x ? buildTrackOptions(x.sel, x.data, { bulk }) : {},
                  episodeIds: x?.eps.map((ep) => ep.id) ?? [],
                  bulk,
                };
              });
              onConfirm(plans);
              onClose();
            }}
          >
            <Icon name="down" />
            Start Download ({sortedEps.length})
          </button>
        </span>
      </div>
    </dialog>
  );

  const portalTarget = typeof document !== 'undefined' ? document.getElementById('app') : null;
  return portalTarget ? createPortal(dialogNode, portalTarget) : dialogNode;
}

export function TrackPickerSheet({ open, ...rest }: TrackPickerSheetProps) {
  if (!open) {
    return null;
  }
  return <TrackPickerContent {...rest} />;
}
