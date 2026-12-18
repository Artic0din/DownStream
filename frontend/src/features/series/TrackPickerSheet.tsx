import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useAppRuntime, useAppState } from '../../app/index';
import { codecName } from '../../ui/codecs';
import { Icon, attachSheetDrag, plural, say, seat, unseatFrom } from '../../ui/index';
import {
  buildTrackOptions,
  cmpPos,
  code,
  type TrackSelection,
} from './seriesHelpers';
import type {
  SeasonTrackData,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesItem,
  TrackAudioItem,
  TrackPlan,
  TrackServiceOption,
  TrackSubtitleItem,
  TrackVideoItem,
} from './types';

function seasonLabel(n: number): string {
  return n ? `Season ${String(n)}` : 'Specials';
}

function fmtBytes(bytes: number | undefined): string {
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

function fmtBitrate(kbps: number | undefined, mbps = false): string {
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
    t.channels,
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

function defaultSel(data: SeasonTrackData | null): TrackSelection {
  return {
    video: data?.defaults?.video ?? null,
    audio: new Set(data?.defaults?.audio ?? []),
    subtitles: new Set(data?.defaults?.subtitles ?? []),
    chapters: Boolean(data?.defaults?.chapters),
  };
}

function audioGroupKey(t: TrackAudioItem): string {
  return `${t.language ?? ''}|${t.codec ?? ''}|${t.descriptive ? '1' : '0'}`;
}

interface SeasonTrackState {
  season: number;
  eps: SeriesEpisode[];
  service: string;
  loading: boolean;
  error: string;
  data: SeasonTrackData | null;
  sel: TrackSelection;
  seq: number;
}

function hasMedia(st: SeasonTrackState): boolean {
  return Boolean(st.sel.video) || st.sel.audio.size > 0 || st.sel.subtitles.size > 0;
}

type TrackTab = 'video' | 'audio' | 'subtitles' | 'all';

export interface TrackPickerSheetProps {
  open: boolean;
  series: SeriesItem;
  config: SeriesConfigEntry;
  sonarr: string;
  selectedEps: readonly SeriesEpisode[];
  onConfirm: (plans: TrackPlan[]) => void;
  onClose: () => void;
}

interface TracksApiResponse {
  services?: TrackServiceOption[];
  seasons?: Record<string, SeasonTrackData | undefined>;
}

function TrackPickerContent({
  series,
  config,
  sonarr,
  selectedEps,
  onConfirm,
  onClose,
}: Omit<TrackPickerSheetProps, 'open'>) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();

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

  const [seasonStates, setSeasonStates] = useState<Map<number, SeasonTrackState>>(() => {
    const map = new Map<number, SeasonTrackState>();
    for (const n of seasons) {
      map.set(n, {
        season: n,
        eps: sortedEps.filter((e) => e.seasonNumber === n),
        service: config.service ?? '',
        loading: true,
        error: '',
        data: null,
        sel: defaultSel(null),
        seq: 0,
      });
    }
    return map;
  });

  const [activeSeason, setActiveSeason] = useState<number>(seasons[0] ?? 1);
  const [activeTab, setActiveTab] = useState<TrackTab>('video');
  const [filterText, setFilterText] = useState('');
  const [services, setServices] = useState<TrackServiceOption[]>([]);
  const [chaptersOpen, setChaptersOpen] = useState(false);

  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const grabRef = useRef<HTMLDivElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const seqRef = useRef<Map<number, number>>(new Map());
  const mountedRef = useRef(true);
  const seasonStatesRef = useRef(seasonStates);
  useEffect(() => {
    seasonStatesRef.current = seasonStates;
  }, [seasonStates]);

  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  const probeSeasons = useCallback(
    async (targetSeasons: number[], service = '', restoreFocus = '') => {
      const episodeIds: Record<string, number[]> = {};
      const seqs = new Map<number, number>();
      for (const n of targetSeasons) {
        const cur = seasonStatesRef.current.get(n);
        if (cur) {
          episodeIds[String(n)] = cur.eps.map((e) => e.id);
        }
        const nextSeq = (seqRef.current.get(n) ?? 0) + 1;
        seqRef.current.set(n, nextSeq);
        seqs.set(n, nextSeq);
      }

      setSeasonStates((prev) => {
        const next = new Map(prev);
        for (const n of targetSeasons) {
          const cur = next.get(n);
          if (!cur) {
            continue;
          }
          next.set(n, {
            ...cur,
            loading: true,
            error: '',
            service: service || cur.service,
            seq: seqs.get(n) ?? cur.seq,
          });
        }
        return next;
      });

      try {
        const res = await runtime.http.request<TracksApiResponse>(
          `/api/series/${String(series.tvdbId)}/tracks`,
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
        setSeasonStates((prev) => {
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
              video: [],
              audio: [],
              subtitles: [],
            };
            next.set(n, {
              ...cur,
              loading: false,
              data: sData,
              service: sData.service || cur.service,
              error: sData.error ?? '',
              sel: defaultSel(sData),
            });
          }
          return next;
        });
      } catch (caught: unknown) {
        if (!mountedRef.current) {
          return;
        }
        const message = caught instanceof Error ? caught.message : 'Failed to load tracks';
        setSeasonStates((prev) => {
          const next = new Map(prev);
          for (const n of targetSeasons) {
            if (seqRef.current.get(n) !== seqs.get(n)) {
              continue;
            }
            const cur = next.get(n);
            if (!cur) {
              continue;
            }
            next.set(n, { ...cur, loading: false, error: message });
          }
          return next;
        });
      }

      if (restoreFocus) {
        window.setTimeout(() => {
          if (!mountedRef.current) {
            return;
          }
          const dialog = dialogRef.current;
          if (
            dialog &&
            (!document.activeElement || document.activeElement === document.body)
          ) {
            dialog.querySelector<HTMLElement>(restoreFocus)?.focus({ preventScroll: true });
          }
        }, 0);
      }
    },
    [runtime, series.tvdbId, sonarr],
  );

  useEffect(() => {
    mountedRef.current = true;
    const timer = window.setTimeout(() => {
      void probeSeasons(seasons);
    }, 0);
    return () => {
      mountedRef.current = false;
      window.clearTimeout(timer);
    };
  }, [probeSeasons, seasons]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!dialog.open) {
      if (typeof dialog.showModal === 'function') {
        dialog.showModal();
      } else {
        dialog.setAttribute('open', '');
      }
    }
    seat();
    const detachDrag = grabRef.current ? attachSheetDrag(dialog, grabRef.current) : null;
    headingRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      onCloseRef.current();
    };
    dialog.addEventListener('cancel', onCancel);

    return () => {
      detachDrag?.();
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      if (dialog.open) {
        if (typeof dialog.close === 'function') {
          dialog.close();
        } else {
          dialog.removeAttribute('open');
        }
      }
      seat();
      if (opener?.isConnected && dialog.returnValue !== 'ok') {
        opener.focus();
      }
    };
  }, []);

  const st = seasonStates.get(activeSeason) ?? seasonStates.values().next().value;
  if (!st) {
    return null;
  }

  const updateCurrentSeason = (updater: (prev: SeasonTrackState) => SeasonTrackState) => {
    setSeasonStates((prev) => {
      const cur = prev.get(activeSeason);
      if (!cur) {
        return prev;
      }
      const next = new Map(prev);
      next.set(activeSeason, updater(cur));
      return next;
    });
  };

  const q = filterText.trim().toLowerCase();
  const vList = (st.data?.video ?? []).filter((t) => !q || videoHaystack(t).includes(q));
  const aList = (st.data?.audio ?? []).filter((t) => !q || audioHaystack(t).includes(q));
  const sList = (st.data?.subtitles ?? []).filter((t) => !q || subtitleHaystack(t).includes(q));

  const ready = !st.loading && !st.error && Boolean(st.data);
  const allReady = seasons.every((n) => {
    const x = seasonStates.get(n);
    return Boolean(x && !x.loading && !x.error && x.data && hasMedia(x));
  });

  const repCode = st.data?.episode || (st.eps[0] ? code(st.eps[0]) : '');
  const svcName =
    services.find((x) => x.tag === st.service)?.name || (st.service ? svc(st.service) : '');
  const caption =
    st.eps.length > 1
      ? `From ${repCode}${svcName ? ` · ${svcName}` : ''} · applies to ${plural(st.eps.length, 'episode', 'episodes')}`
      : `${repCode}${svcName ? ` · ${svcName}` : ''}`;

  const hybridVid =
    st.data?.defaults?.video_range === 'HYBRID' ? st.data.defaults.video : null;

  const vN = st.data?.video.length ?? 0;
  const aN = st.data?.audio.length ?? 0;
  const sN = st.data?.subtitles.length ?? 0;
  const vS = st.sel.video ? 1 : 0;
  const aS = st.sel.audio.size;
  const sS = st.sel.subtitles.size;
  const chapters = st.data?.chapters ?? [];
  const chCount = chapters.length > 0 && st.sel.chapters ? 1 : 0;
  const totalSelected = vS + aS + sS + chCount;
  const footSummary = st.loading
    ? 'Loading tracks…'
    : st.error
      ? 'Resolve season error to continue'
      : [
          `${String(totalSelected)} selected`,
          vS ? `${String(vS)} video` : '',
          aS ? `${String(aS)} audio` : '',
          sS ? plural(sS, 'sub', 'subs') : '',
          chCount ? 'chapters' : '',
        ]
          .filter(Boolean)
          .join(' · ');

  const handleTabArrowKey = (event: React.KeyboardEvent<HTMLDialogElement>) => {
    if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') {
      return;
    }
    const target = event.target instanceof HTMLElement ? event.target.closest<HTMLElement>('[role="tab"]') : null;
    if (!target || !target.parentElement) {
      return;
    }
    const list = [...target.parentElement.querySelectorAll<HTMLElement>('[role="tab"]')];
    const idx = list.indexOf(target);
    const next = list[(idx + (event.key === 'ArrowRight' ? 1 : -1) + list.length) % list.length];
    if (next) {
      event.preventDefault();
      next.focus();
      next.click();
    }
  };

  const renderVideoRow = (v: TrackVideoItem) => {
    const checked = st.sel.video === v.id;
    const isHybrid = v.id === hybridVid;
    const rawBadges = v.range_badges?.length
      ? v.range_badges
      : [v.range_display || v.range].filter((b): b is string => Boolean(b));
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
      <label className={checked ? 'trk-row on' : 'trk-row'} key={v.id}>
        <input
          className="tick"
          type="checkbox"
          data-trk-kind="video"
          value={v.id}
          checked={checked}
          onChange={(event) => {
            const on = event.target.checked;
            updateCurrentSeason((cur) => ({
              ...cur,
              sel: { ...cur.sel, video: on ? v.id : null },
            }));
          }}
        />
        <span className="trk-main">
          <span className="trk-top">
            <span className="trk-lbl">
              {v.label || (v.height ? `${String(v.height)}p` : 'Video')}
            </span>
            <span className="trk-badges">
              {v.codec_display || v.codec ? (
                <span className="trk-badge">{codecName(v.codec_display || v.codec)}</span>
              ) : null}
              {rangeBadges.map((badge, idx) => (
                <span className={`trk-badge ${rangeCls(badge)}`} key={`${badge}-${String(idx)}`}>
                  {badge}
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
    const checked = st.sel.audio.has(a.id);
    const meta = [fmtBitrate(a.bitrate), a.language, a.track_name].filter(Boolean).join(' · ');
    const sz = fmtBytes(a.estimated_bytes);

    return (
      <label className={checked ? 'trk-row on' : 'trk-row'} key={a.id}>
        <input
          className="tick"
          type="checkbox"
          data-trk-kind="audio"
          value={a.id}
          checked={checked}
          onChange={(event) => {
            const on = event.target.checked;
            updateCurrentSeason((cur) => {
              const nextAudio = new Set(cur.sel.audio);
              if (on) {
                const gk = audioGroupKey(a);
                for (const other of cur.data?.audio ?? []) {
                  if (other.id !== a.id && audioGroupKey(other) === gk) {
                    nextAudio.delete(other.id);
                  }
                }
                nextAudio.add(a.id);
              } else {
                nextAudio.delete(a.id);
              }
              return { ...cur, sel: { ...cur.sel, audio: nextAudio } };
            });
          }}
        />
        <span className="trk-main">
          <span className="trk-top">
            <span className="trk-lbl">{a.language_name || a.language || 'Unknown'}</span>
            <span className="trk-badges">
              {a.codec_display || a.codec ? (
                <span className={a.atmos ? 'trk-badge trk-b-dv' : 'trk-badge'}>
                  {codecName(a.codec_display || a.codec)}
                </span>
              ) : null}
              {a.channels ? <span className="trk-badge">{a.channels}</span> : null}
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

  const renderSubtitleRow = (sub: TrackSubtitleItem) => {
    const checked = st.sel.subtitles.has(sub.id);
    const kind = sub.kind || 'Subtitle';
    const kCls = sub.forced ? ' trk-b-hdr' : sub.sdh || sub.cc ? ' trk-b-dv' : '';
    const meta = [sub.language, codecName(sub.codec), sub.track_name].filter(Boolean).join(' · ');

    return (
      <label className={checked ? 'trk-row on' : 'trk-row'} key={sub.id}>
        <input
          className="tick"
          type="checkbox"
          data-trk-kind="subtitles"
          value={sub.id}
          checked={checked}
          onChange={(event) => {
            const on = event.target.checked;
            updateCurrentSeason((cur) => {
              const nextSubs = new Set(cur.sel.subtitles);
              if (on) {
                nextSubs.add(sub.id);
              } else {
                nextSubs.delete(sub.id);
              }
              return { ...cur, sel: { ...cur.sel, subtitles: nextSubs } };
            });
          }}
        />
        <span className="trk-main">
          <span className="trk-top">
            <span className="trk-lbl">{sub.language_name || sub.language || 'Unknown'}</span>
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

  const estimate = st.data?.defaults?.estimate;
  const estimateNote = estimate
    ? estimate.reasons.join(', ') ||
      (estimate.score == null ? 'Score unknown' : `${String(estimate.score)} points`)
    : '';

  const hasContent =
    activeTab === 'video'
      ? vList.length > 0
      : activeTab === 'audio'
        ? aList.length > 0
        : activeTab === 'subtitles'
          ? sList.length > 0
          : vList.length + aList.length + sList.length > 0;

  const dialogNode = (
    <dialog
      ref={dialogRef}
      className="sheet track-sheet"
      aria-labelledby="trk-t"
      onKeyDown={handleTabArrowKey}
    >
      <div ref={grabRef} className="grab" />
      <div className="bar-h">
        <span>
          <button
            className="btn sm"
            type="button"
            data-close=""
            onClick={() => {
              onClose();
            }}
          >
            Cancel
          </button>
        </span>
        <h2 ref={headingRef} id="trk-t" tabIndex={-1}>
          Choose Tracks
        </h2>
        <span className="trk-head-cnt num">{plural(sortedEps.length, 'episode', 'episodes')}</span>
      </div>

      <div className="trk-seasons" data-trk-seasons="" hidden={seasons.length <= 1}>
        {seasons.length > 1 ? (
          <div className="trk-tablist" role="tablist" aria-label="Seasons">
            {seasons.map((n) => {
              const x = seasonStates.get(n);
              const on = n === activeSeason;
              const bad = Boolean(x && !x.loading && (Boolean(x.error) || !hasMedia(x)));
              return (
                <button
                  key={n}
                  className={on ? 'trk-tab on' : 'trk-tab'}
                  id={`trk-st-${String(n)}`}
                  type="button"
                  role="tab"
                  aria-selected={on}
                  tabIndex={on ? 0 : -1}
                  aria-controls="trk-season-panel"
                  data-trk-season={n}
                  onClick={() => {
                    setActiveSeason(n);
                    setChaptersOpen(false);
                  }}
                >
                  {`${seasonLabel(n)} · `}
                  <span className="num">{plural(x?.eps.length ?? 0, 'ep', 'eps')}</span>
                  {bad ? (
                    <>
                      <span className="trk-dot" aria-hidden="true" />
                      <span className="sr">{' (needs attention)'}</span>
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
              disabled={st.loading}
              value={st.service}
              onChange={(event) => {
                void probeSeasons([activeSeason], event.target.value, '[data-trk-svc]');
              }}
            >
              {services.map((x) => (
                <option key={x.tag} value={x.tag}>
                  {x.name || svc(x.tag)}
                </option>
              ))}
            </select>
          ) : null}
        </div>

        <div className="trk-tabs" data-trk-tabs="" hidden={!ready}>
          {ready ? (
            <div className="trk-tablist" role="tablist" aria-label="Track type">
              {(
                [
                  ['video', `Video ${String(vS)}/${String(vN)}`],
                  ['audio', `Audio ${String(aS)}/${String(aN)}`],
                  ['subtitles', `Subtitles ${String(sS)}/${String(sN)}`],
                  ['all', `All ${String(vN + aN + sN)}`],
                ] as const
              ).map(([k, lbl]) => {
                const on = k === activeTab;
                return (
                  <button
                    key={k}
                    className={on ? 'trk-tab on' : 'trk-tab'}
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

        <div className="trk-tools" data-trk-tools="" hidden={!ready}>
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
              onChange={(event) => {
                setFilterText(event.target.value);
              }}
            />
          </div>
          <div className="trk-quick">
            <button
              className="btn sm"
              type="button"
              data-trk-all=""
              onClick={() => {
                updateCurrentSeason((cur) => {
                  const nextSel: TrackSelection = {
                    video: cur.sel.video,
                    audio: new Set(cur.sel.audio),
                    subtitles: new Set(cur.sel.subtitles),
                    chapters: cur.sel.chapters,
                  };
                  const pickVideo = () => {
                    const first = vList[0];
                    if (first) {
                      nextSel.video = first.id;
                    }
                  };
                  const pickAudio = () => {
                    const used = new Set(
                      (cur.data?.audio ?? [])
                        .filter((a) => nextSel.audio.has(a.id))
                        .map(audioGroupKey),
                    );
                    for (const t of aList) {
                      const gk = audioGroupKey(t);
                      if (!used.has(gk)) {
                        used.add(gk);
                        nextSel.audio.add(t.id);
                      }
                    }
                  };
                  const pickSubs = () => {
                    for (const t of sList) {
                      nextSel.subtitles.add(t.id);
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
                  return { ...cur, sel: nextSel };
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
                updateCurrentSeason((cur) => {
                  const nextSel: TrackSelection = {
                    video: cur.sel.video,
                    audio: new Set(cur.sel.audio),
                    subtitles: new Set(cur.sel.subtitles),
                    chapters: cur.sel.chapters,
                  };
                  if (activeTab === 'video') {
                    nextSel.video = null;
                  } else if (activeTab === 'audio') {
                    for (const t of aList) {
                      nextSel.audio.delete(t.id);
                    }
                  } else if (activeTab === 'subtitles') {
                    for (const t of sList) {
                      nextSel.subtitles.delete(t.id);
                    }
                  } else {
                    nextSel.video = null;
                    nextSel.audio.clear();
                    nextSel.subtitles.clear();
                  }
                  return { ...cur, sel: nextSel };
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
          role={ready ? 'tabpanel' : undefined}
          aria-labelledby={ready ? `trk-mt-${activeTab}` : undefined}
        >
          {st.loading ? (
            <div className="trk-state" role="status">
              <span className="spin" aria-hidden="true" />
              <span>Inspecting tracks…</span>
            </div>
          ) : st.error ? (
            <div className="group">
              <div className="inline-err" role="alert">
                <Icon name="alert" />
                <span>{st.error}</span>
              </div>
              <button
                className="cell go"
                type="button"
                data-trk-retry=""
                onClick={() => {
                  void probeSeasons([activeSeason], st.service, '[data-trk-retry], #trk-mt-video, #trk-t');
                }}
              >
                <span>Try Again</span>
                <Icon name="chev" className="chev" />
              </button>
            </div>
          ) : (
            <>
              {estimateNote ? <p className="fnote">{`Season estimate · ${estimateNote}`}</p> : null}
              {!hasContent ? (
                <p className="trk-empty quiet">
                  {filterText.trim()
                    ? 'No tracks match your filter.'
                    : 'No tracks available in this category.'}
                </p>
              ) : activeTab === 'video' ? (
                <div className="group trk-list">{vList.map(renderVideoRow)}</div>
              ) : activeTab === 'audio' ? (
                <div className="group trk-list">{aList.map(renderAudioRow)}</div>
              ) : activeTab === 'subtitles' ? (
                <div className="group trk-list">{sList.map(renderSubtitleRow)}</div>
              ) : (
                <>
                  {vList.length > 0 ? (
                    <>
                      <div className="trk-sec-h">Video</div>
                      <div className="group trk-list">{vList.map(renderVideoRow)}</div>
                    </>
                  ) : null}
                  {aList.length > 0 ? (
                    <>
                      <div className="trk-sec-h">Audio</div>
                      <div className="group trk-list">{aList.map(renderAudioRow)}</div>
                    </>
                  ) : null}
                  {sList.length > 0 ? (
                    <>
                      <div className="trk-sec-h">Subtitles</div>
                      <div className="group trk-list">{sList.map(renderSubtitleRow)}</div>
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
                        checked={st.sel.chapters}
                        onChange={(event) => {
                          const on = event.target.checked;
                          updateCurrentSeason((cur) => ({
                            ...cur,
                            sel: { ...cur.sel, chapters: on },
                          }));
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
                        setChaptersOpen((prev) => !prev);
                      }}
                    >
                      {`Chapters (${String(chapters.length)})`}
                    </button>
                  </div>
                  <ol className="trk-ch-list" id="trk-ch-list" hidden={!chaptersOpen}>
                    {chapters.map((ch, idx) => (
                      <li key={idx}>
                        <span className="num">{ch.timestamp ?? ''}</span>
                        <span>{ch.name ?? ''}</span>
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
        <span className="trk-sum num">{footSummary}</span>
        <span className="trk-foot-acts">
          <button
            className="btn sm"
            type="button"
            data-trk-reset=""
            disabled={!ready}
            onClick={() => {
              updateCurrentSeason((cur) => ({ ...cur, sel: defaultSel(cur.data) }));
              say('Tracks reset to defaults');
            }}
          >
            Reset
          </button>
          <button
            className="btn sm"
            type="button"
            data-trk-clear-all=""
            disabled={!ready}
            onClick={() => {
              updateCurrentSeason((cur) => ({
                ...cur,
                sel: { video: null, audio: new Set(), subtitles: new Set(), chapters: false },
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
              const plans: TrackPlan[] = seasons.map((n) => {
                const x = seasonStates.get(n);
                const eps = x?.eps ?? [];
                const bulk = eps.length > 1;
                return {
                  season: n,
                  service: x?.service ?? '',
                  options: x ? buildTrackOptions(x.sel, x.data, { bulk }) : {},
                  episodeIds: eps.map((ep) => ep.id),
                  bulk,
                };
              });
              if (dialogRef.current) {
                dialogRef.current.returnValue = 'ok';
              }
              onClose();
              onConfirm(plans);
            }}
          >
            <Icon name="down" />
            {`Start Download (${String(sortedEps.length)})`}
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
