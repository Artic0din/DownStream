import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from 'react';
import { createPortal } from 'react-dom';
import { useAppRuntime, useAppState, useSetupDrafts } from '../../app/index';
import type { SetupDraft } from '../../query/index';
import { buildSignInHref } from '../../ui/AvailabilityParts';
import {
  SafeImage,
  ServiceLogo,
  plural,
  posterHue,
  say,
  seat,
  unseatFrom,
  type ServiceNameResolver,
} from '../../ui/index';
import { RemoteAskBanner } from './RemoteAskBanner';
import { held, home, listed, orderName } from './seriesHelpers';
import type {
  AppConfigSnapshot,
  AppStateData,
  ProbeResult,
  SearchResultItem,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesItem,
} from './types';

export type PanelMode =
  | 'edit'
  | 'confirm-save'
  | 'confirm-keep'
  | 'confirm-discard'
  | 'confirm-stop';

export interface SeasonRowInfo {
  readonly season: number;
  readonly count: number;
}

export interface MatchDraft {
  readonly service: string;
  readonly title: string;
  readonly seasonMap: Readonly<Record<string, string>>;
  readonly fallbackService: string;
  readonly fallbackTitle: string;
}

export interface SeriesMatchPanelProps {
  readonly open: boolean;
  readonly state: AppStateData;
  readonly series: SeriesItem;
  readonly config: SeriesConfigEntry | undefined;
  readonly episodes: readonly SeriesEpisode[] | null;
  readonly triggerRef?: RefObject<HTMLElement | null>;
  readonly onClose: () => void;
  readonly onSavedForRecheck: (tvdbId: number) => void;
  readonly onConfigUpdated: () => void;
  readonly onStoppedManaging?: (() => void) | undefined;
}

function capitalize(text: string): string {
  return text ? text.charAt(0).toUpperCase() + text.slice(1) : '';
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function titleInitials(title: string): string {
  return title
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0]?.toUpperCase() ?? '')
    .join('');
}

function openDialogModal(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeDialogModal(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

export function deriveSonarrSeasons(
  series: SeriesItem,
  episodes: readonly SeriesEpisode[] | null,
  config: SeriesConfigEntry | undefined,
  probe: ProbeResult | null,
): SeasonRowInfo[] {
  const counts = new Map<number, number>();
  for (const ep of episodes ?? []) {
    if (ep.seasonNumber > 0) {
      counts.set(ep.seasonNumber, (counts.get(ep.seasonNumber) ?? 0) + 1);
    }
  }
  if (!counts.size) {
    const count = series.seasonCount ?? 0;
    for (let i = 1; i <= count; i += 1) {
      counts.set(i, 0);
    }
    for (const key of Object.keys(config?.season_map ?? {})) {
      const n = Number(key);
      if (Number.isInteger(n) && n > 0 && !counts.has(n)) {
        counts.set(n, 0);
      }
    }
    for (const key of Object.keys(probe?.season_map ?? {})) {
      const n = Number(key);
      if (Number.isInteger(n) && n > 0 && !counts.has(n)) {
        counts.set(n, 0);
      }
    }
  }
  return [...counts.entries()]
    .sort(([a], [b]) => a - b)
    .map(([season, count]) => ({ season, count }));
}

export function buildSavedMatchDraft(
  series: SeriesItem,
  config: SeriesConfigEntry | undefined,
  seasons: readonly SeasonRowInfo[],
): MatchDraft {
  const seasonMap: Record<string, string> = {};
  for (const { season } of seasons) {
    const key = String(season);
    const configured = config?.season_map?.[key];
    if (configured != null && String(configured).trim() !== '') {
      seasonMap[key] = String(configured);
    } else if (config?.service) {
      seasonMap[key] = key;
    } else {
      seasonMap[key] = '';
    }
  }
  const extraSource =
    !config?.fallback?.service && (config?.sources?.length ?? 0) > 1
      ? config?.sources?.[1]
      : undefined;
  return {
    service: config?.service ?? '',
    title: config?.title ?? series.title,
    seasonMap,
    fallbackService: config?.fallback?.service ?? extraSource?.service ?? '',
    fallbackTitle: config?.fallback?.title ?? extraSource?.title ?? '',
  };
}

export function applyRestoredDraft(
  saved: MatchDraft,
  restored: SetupDraft | null,
  defaultService: string,
): MatchDraft {
  if (restored) {
    return {
      ...saved,
      service: restored.service || saved.service,
      title: restored.title || saved.title,
    };
  }
  if (!saved.service && defaultService) {
    return {
      ...saved,
      service: defaultService,
    };
  }
  return saved;
}

export function isMatchDraftDirty(
  draft: MatchDraft,
  saved: MatchDraft,
  seasons: readonly SeasonRowInfo[],
): boolean {
  if (
    draft.service !== saved.service ||
    draft.title.trim() !== saved.title.trim() ||
    draft.fallbackService !== saved.fallbackService ||
    draft.fallbackTitle.trim() !== saved.fallbackTitle.trim()
  ) {
    return true;
  }
  for (const { season } of seasons) {
    const key = String(season);
    if ((draft.seasonMap[key] ?? '') !== (saved.seasonMap[key] ?? '')) {
      return true;
    }
  }
  return false;
}

export function validateMatchDraft(
  draft: MatchDraft,
  seasons: readonly SeasonRowInfo[],
): string {
  if (!draft.service) {
    return 'Choose a service before continuing.';
  }
  if (!draft.title.trim()) {
    return 'Enter a title or URL before continuing.';
  }
  if (seasons.length > 0 && seasons.some(({ season }) => !draft.seasonMap[String(season)])) {
    return seasons.length === 1
      ? 'Map the season before continuing.'
      : 'Map all seasons before continuing.';
  }
  return '';
}

export function buildMatchSaveEdits(
  draft: MatchDraft,
  series: SeriesItem,
  config: SeriesConfigEntry | undefined,
  seasons: readonly SeasonRowInfo[],
): Record<string, unknown> {
  const changedPage =
    draft.service !== config?.service || draft.title.trim() !== (config.title ?? '').trim();
  const hasHiddenNumbering = Boolean(
    config?.season_offset ||
      config?.episode_offset ||
      Object.keys(config?.episode_map ?? {}).length > 0,
  );
  const mapped: Record<string, number> = {};
  if (!changedPage && config.season_map) {
    const shown = new Set(seasons.map(({ season }) => String(season)));
    for (const [k, v] of Object.entries(config.season_map)) {
      const num = Number(v);
      if (!shown.has(k) && Number.isInteger(num) && num > 0 && String(num) !== k) {
        mapped[k] = num;
      }
    }
  }
  for (const { season } of seasons) {
    const raw = draft.seasonMap[String(season)];
    const num = Number(raw);
    if (Number.isInteger(num) && num > 0 && num !== season) {
      mapped[String(season)] = num;
    }
  }
  const changedService = draft.service !== config?.service;
  const fallbackEdit = draft.fallbackService
    ? {
        fallback: {
          service: draft.fallbackService,
          title: draft.fallbackTitle.trim() || draft.title.trim(),
        },
      }
    : config?.fallback
      ? { fallback: null }
      : {};
  const edits = {
    service: draft.service,
    title: draft.title.trim(),
    season_map: mapped,
    ...(changedPage && config?.title ? {
      season_pages: {}, episode_map: {}, season_offset: 0, season_offset_from: 1, episode_offset: 0,
      service_options: changedService ? {} : config.service_options,
    } : {}),
    ...(hasHiddenNumbering ? {} : { sonarr_order: series.order || 'official' }),
    ...(changedService ? { release_time: '', release_day: 0, release_zone: '' } : {}),
    ...fallbackEdit,
  };
  if (!config?.sources?.length) return edits;
  const next = config.sources.map(src =>
    src.service === config.service && src.title === config.title &&
    src.service_options?.['--catalog'] === config.service_options?.['--catalog']
      ? { ...src, ...edits }
      : src);
  return { ...edits, sources: next };
}

export function formatMappingSummary(
  draft: MatchDraft,
  seasons: readonly SeasonRowInfo[],
  svc: ServiceNameResolver,
): string {
  const serviceLabel = draft.service ? svc(draft.service) : 'No service';
  const mapParts = seasons
    .map(({ season }) => {
      const mapped = draft.seasonMap[String(season)];
      return mapped ? `S${String(season)} → S${mapped}` : `S${String(season)} unmapped`;
    });
  const fallbackLabel = draft.fallbackService
    ? `Fallback ${svc(draft.fallbackService)}`
    : 'Fallback off';
  return [serviceLabel, ...mapParts, fallbackLabel].filter(Boolean).join(' · ');
}

export function formatLiveMappingPreview(
  draft: MatchDraft,
  seasons: readonly SeasonRowInfo[],
): string {
  if (!seasons.length) {
    return 'No seasons listed in Sonarr';
  }
  const unmapped = seasons.filter(({ season }) => !draft.seasonMap[String(season)]);
  if (unmapped.length > 0) {
    return seasons.length === 2 && unmapped.length === 2
      ? 'Check both seasons'
      : `Check ${plural(unmapped.length, 'unmapped season', 'unmapped seasons')}`;
  }
  const shifted = seasons.find(
    ({ season }) => Number(draft.seasonMap[String(season)]) !== season,
  );
  const sample = shifted ?? seasons[seasons.length - 1] ?? seasons[0];
  if (!sample) {
    return '';
  }
  const target = Number(draft.seasonMap[String(sample.season)] || sample.season);
  return `S${pad2(sample.season)}E01 → S${pad2(target)}E01`;
}

function SeriesMatchPanelContent({
  state,
  series,
  config,
  episodes,
  triggerRef,
  onClose,
  onSavedForRecheck,
  onConfigUpdated,
  onStoppedManaging,
}: Omit<SeriesMatchPanelProps, 'open'>) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const drafts = useSetupDrafts();

  const baseConfigRef = useRef<AppConfigSnapshot>(state.config);
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const alertRef = useRef<HTMLDivElement | null>(null);
  const fallbackTriggerRef = useRef<HTMLElement | null>(
    typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null,
  );
  const mountedRef = useRef(true);
  const opSeqRef = useRef(0);

  const [restoredDraft] = useState(() => drafts.getSetupDraft(series.tvdbId));
  useEffect(() => {
    if (restoredDraft) {
      drafts.takeSetupDraft(series.tvdbId);
    }
  }, [drafts, restoredDraft, series.tvdbId]);

  const where = useMemo(() => home(state, series), [state, series]);
  const [probe, setProbe] = useState<ProbeResult | null>(null);
  const seasons = useMemo(
    () => deriveSonarrSeasons(series, episodes, config, probe),
    [series, episodes, config, probe],
  );

  const savedBaseline = useMemo(
    () => buildSavedMatchDraft(series, config, seasons),
    [series, config, seasons],
  );

  const defaultService = state.network_services[String(series.tvdbId)] ?? '';
  const [rawDraft, setDraft] = useState<MatchDraft>(() =>
    applyRestoredDraft(savedBaseline, restoredDraft, defaultService),
  );
  const [mode, setMode] = useState<PanelMode>('edit');
  const [manualOpen, setManualOpen] = useState<boolean>(
    () => !config?.service || Boolean(restoredDraft),
  );
  const [searching, setSearching] = useState(false);
  const [searchResults, setSearchResults] = useState<SearchResultItem[] | null>(null);
  const [searchError, setSearchError] = useState('');
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState('');
  const [validationError, setValidationError] = useState('');
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');

  // Fill any newly loaded Sonarr seasons into the view draft without mutating refs during render.
  const draft = useMemo<MatchDraft>(() => {
    let missing = false;
    for (const { season } of seasons) {
      if (!(String(season) in rawDraft.seasonMap)) {
        missing = true;
        break;
      }
    }
    if (!missing) {
      return rawDraft;
    }
    const merged: Record<string, string> = { ...rawDraft.seasonMap };
    for (const { season } of seasons) {
      const k = String(season);
      if (!(k in merged)) {
        merged[k] = savedBaseline.seasonMap[k] ?? '';
      }
    }
    return { ...rawDraft, seasonMap: merged };
  }, [rawDraft, seasons, savedBaseline]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      opSeqRef.current += 1;
    };
  }, []);

  const isHeld = held(state, series, config);
  const dirty = isMatchDraftDirty(draft, savedBaseline, seasons);
  const dirtyRef = useRef(dirty);
  const modeRef = useRef(mode);
  const savingRef = useRef(saving);
  useEffect(() => {
    dirtyRef.current = dirty;
    modeRef.current = mode;
    savingRef.current = saving;
  }, [dirty, mode, saving]);

  const finishClose = useCallback(() => {
    onClose();
    const target = triggerRef?.current ?? fallbackTriggerRef.current;
    if (target?.isConnected) {
      queueMicrotask(() => {
        if (target.isConnected) {
          target.focus({ preventScroll: true });
        }
      });
    }
  }, [onClose, triggerRef]);

  const requestClose = useCallback(() => {
    if (savingRef.current) {
      return;
    }
    if (
      modeRef.current === 'confirm-save' ||
      modeRef.current === 'confirm-keep' ||
      modeRef.current === 'confirm-stop'
    ) {
      setMode('edit');
      setSaveError('');
      return;
    }
    if (modeRef.current === 'confirm-discard') {
      setMode('edit');
      return;
    }
    if (!dirtyRef.current) {
      finishClose();
      return;
    }
    setMode('confirm-discard');
  }, [finishClose]);

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return undefined;
    }
    openDialogModal(dialog);
    seat();
    headingRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      requestClose();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      closeDialogModal(dialog);
      seat();
    };
  }, [requestClose]);

  useEffect(() => {
    const el = alertRef.current;
    if ((validationError || saveError || checkError) && el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ block: 'nearest' });
    }
  }, [validationError, saveError, checkError]);

  const sortedServices = useMemo(
    () => [...(state.services ?? [])].sort((a, b) => svc(a).localeCompare(svc(b))),
    [state.services, svc],
  );

  const needsSignIn = Boolean(
    draft.service && state.authentication?.[draft.service]?.needs_user_action,
  );

  const serviceSeasonCount = useMemo(() => {
    let maxS = 1;
    for (const { season } of seasons) {
      if (season > maxS) {
        maxS = season;
      }
    }
    for (const val of Object.values(draft.seasonMap)) {
      const n = Number(val);
      if (Number.isInteger(n) && n > maxS) {
        maxS = n;
      }
    }
    for (const val of Object.values(probe?.season_map ?? {})) {
      const n = Number(val);
      if (Number.isInteger(n) && n > maxS) {
        maxS = n;
      }
    }
    for (const t of probe?.titles ?? []) {
      const n = t.page ?? Number(t.key?.match(/^S(\d+)/)?.[1]);
      if (Number.isFinite(n) && n > maxS) {
        maxS = n;
      }
    }
    return maxS;
  }, [seasons, draft.seasonMap, probe]);

  const serviceSeasonOptions = useMemo(
    () => Array.from({ length: serviceSeasonCount }, (_, i) => i + 1),
    [serviceSeasonCount],
  );

  const dropPendingOps = useCallback(() => {
    opSeqRef.current += 1;
    setSearching(false);
    setChecking(false);
    setSearchError('');
    setCheckError('');
    setSaveError('');
    setValidationError('');
  }, []);

  const handleServiceChange = (nextService: string) => {
    dropPendingOps();
    setSearchResults(null);
    setProbe(null);
    const clearedMap: Record<string, string> = {};
    for (const { season } of seasons) {
      clearedMap[String(season)] = '';
    }
    setDraft((prev) => ({
      ...prev,
      service: nextService,
      seasonMap: clearedMap,
      fallbackService: prev.fallbackService === nextService ? '' : prev.fallbackService,
      fallbackTitle: prev.fallbackService === nextService ? '' : prev.fallbackTitle,
    }));
  };

  const handleSignInClick = () => {
    if (!draft.service) {
      return;
    }
    drafts.setSetupDraft(series.tvdbId, {
      service: draft.service,
      title: draft.title,
    });
    const href = buildSignInHref(draft.service, `#/series/${String(series.tvdbId)}/setup`);
    if (typeof window !== 'undefined') {
      window.location.hash = href.slice(1);
    }
  };

  const handleSearch = () => {
    if (!draft.service || !draft.title.trim() || searching || checking) {
      return;
    }
    const myOp = ++opSeqRef.current;
    setSearching(true);
    setSearchError('');
    void runtime.http
      .request<{ results: SearchResultItem[] }>('/api/series/search', {
        method: 'POST',
        body: { show: { service: draft.service }, query: draft.title.trim() },
      })
      .then(
        (answer) => {
          if (!mountedRef.current || myOp !== opSeqRef.current) {
            return;
          }
          setSearching(false);
          setSearchResults(answer.results);
          setProbe(null);
          say(plural(answer.results.length, 'result', 'results'));
        },
        (caught: unknown) => {
          if (!mountedRef.current || myOp !== opSeqRef.current) {
            return;
          }
          setSearching(false);
          setSearchError(caught instanceof Error ? caught.message : String(caught));
        },
      );
  };

  const handleCheckMatch = () => {
    if (!draft.service || !draft.title.trim() || needsSignIn || checking || searching) {
      return;
    }
    const myOp = ++opSeqRef.current;
    setChecking(true);
    setCheckError('');
    setValidationError('');
    const show: SeriesConfigEntry = {
      ...config,
      service: draft.service,
      title: draft.title.trim(),
      ...(draft.service !== config?.service || draft.title.trim() !== config.title
        ? { season_map: {} }
        : {}),
    };
    void runtime.http
      .request<ProbeResult>('/api/probe', {
        method: 'POST',
        body: {
          show,
          seriesId: where.id,
          title: series.title,
          savedTvdbId: series.tvdbId,
          ...(where.sonarr ? { sonarr: where.sonarr } : {}),
        },
      })
      .then(
        (p) => {
          if (!mountedRef.current || myOp !== opSeqRef.current) {
            return;
          }
          setChecking(false);
          setProbe(p);
          say(p.titles.length ? listed(p.titles) : 'No episodes found');
        },
        (caught: unknown) => {
          if (!mountedRef.current || myOp !== opSeqRef.current) {
            return;
          }
          setChecking(false);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setCheckError(msg);
          say(msg);
        },
      );
  };

  const handleUseSuggested = () => {
    setValidationError('');
    const changedPage =
      draft.service !== config?.service || draft.title.trim() !== (config.title ?? '').trim();
    const nextMap: Record<string, string> = {};
    for (const { season } of seasons) {
      const k = String(season);
      const suggested = probe?.season_map?.[k];
      const kept = !changedPage ? config.season_map?.[k] : undefined;
      nextMap[k] =
        suggested != null && String(suggested).trim() !== ''
          ? String(suggested)
          : kept != null && String(kept).trim() !== ''
            ? String(kept)
            : k;
    }
    setDraft((prev) => ({ ...prev, seasonMap: nextMap }));
  };

  const handleReviewChanges = () => {
    const err = validateMatchDraft(draft, seasons);
    if (err) {
      setValidationError(err);
      say(err);
      return;
    }
    setValidationError('');
    setSaveError('');
    setMode('confirm-save');
  };

  const handleSaveMatch = () => {
    if (saving) {
      return;
    }
    setSaving(true);
    setSaveError('');
    const edits = buildMatchSaveEdits(draft, series, config, seasons);
    void runtime
      .saveConfig<AppConfigSnapshot>(
        baseConfigRef.current,
        `series:${String(series.tvdbId)}`,
        edits,
      )
      .then(
        () => {
          if (!mountedRef.current) {
            return;
          }
          setSaving(false);
          say(config ? 'Saved' : `Managing ${series.title}`);
          onSavedForRecheck(series.tvdbId);
          onConfigUpdated();
          finishClose();
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setSaving(false);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setSaveError(msg);
          say(msg);
        },
      );
  };

  const handleKeepNumbering = () => {
    if (saving) {
      return;
    }
    setSaving(true);
    setSaveError('');
    void runtime
      .saveConfig<AppConfigSnapshot>(baseConfigRef.current, `series:${String(series.tvdbId)}`, {
        sonarr_order: series.order || 'official',
      })
      .then(
        () => {
          if (!mountedRef.current) {
            return;
          }
          setSaving(false);
          say('Numbering kept');
          onConfigUpdated();
          finishClose();
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setSaving(false);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setSaveError(msg);
          say(msg);
        },
      );
  };

  const handleStopManaging = () => {
    if (saving) {
      return;
    }
    setSaving(true);
    setSaveError('');
    void runtime
      .saveConfig<AppConfigSnapshot>(baseConfigRef.current, `series:${String(series.tvdbId)}`, null)
      .then(
        () => {
          if (!mountedRef.current) {
            return;
          }
          setSaving(false);
          say(`Stopped managing ${series.title}`);
          onConfigUpdated();
          onClose();
          if (onStoppedManaging) {
            onStoppedManaging();
          } else if (typeof window !== 'undefined') {
            window.location.hash = '#/series';
          }
        },
        (caught: unknown) => {
          if (!mountedRef.current) {
            return;
          }
          setSaving(false);
          const msg = caught instanceof Error ? caught.message : String(caught);
          setSaveError(msg);
          say(msg);
        },
      );
  };

  const serviceName = draft.service ? svc(draft.service) : 'Choose service';
  const currentOrderLabel = orderName(series, series.order);
  const savedOrderLabel = orderName(series, config?.sonarr_order);
  const fallbackOptions = sortedServices.filter((tag) => tag !== draft.service);
  const livePreview = formatLiveMappingPreview(draft, seasons);
  const saveSummary = formatMappingSummary(draft, seasons, svc);

  const dialogNode = (
    <dialog
      ref={dialogRef}
      className="match-panel"
      aria-labelledby="match-panel-title"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          requestClose();
        }
      }}
    >
      <div className="m31">
        <div className="m31-line">
          <div className="m31-poster">
            {series.poster ? (
              <SafeImage src={series.poster} alt="" />
            ) : (
              <div
                className="detail-poster-faux"
                data-hue={posterHue(series.tvdbId)}
                aria-hidden="true"
              >
                {titleInitials(series.title)}
              </div>
            )}
          </div>
          <div className="m31-line-grow">
            <small>{series.title}</small>
            <h2 id="match-panel-title" ref={headingRef} tabIndex={-1}>
              Episode matching
            </h2>
          </div>
          <button
            className="btn sm"
            type="button"
            data-match-close=""
            disabled={saving}
            onClick={requestClose}
          >
            Close
          </button>
        </div>

        {mode === 'edit' ? (
          <>
            <div className={isHeld ? 'm31-warn m31-line' : 'm31-card m31-line'}>
              <div className="m31-line-grow">
                {isHeld ? (
                  <>
                    <b>New episodes held</b>
                    <small>
                      {`Sonarr now uses ${currentOrderLabel}. Your saved match uses ${savedOrderLabel}.`}
                    </small>
                  </>
                ) : config ? (
                  <>
                    <strong>{capitalize(currentOrderLabel)}</strong>
                    <small>Downloads enabled</small>
                  </>
                ) : (
                  <>
                    <strong>Not managed yet</strong>
                    <small>Match a service and confirm seasons to enable downloads.</small>
                  </>
                )}
              </div>
              {isHeld ? (
                <button
                  className="btn sm"
                  type="button"
                  data-match-keep=""
                  onClick={() => {
                    setSaveError('');
                    setMode('confirm-keep');
                  }}
                >
                  Keep numbering
                </button>
              ) : null}
            </div>

            <div className="m31-card">
              <div className="m31-line">
                {draft.service ? (
                  <ServiceLogo tag={draft.service} resolveServiceName={svc} />
                ) : null}
                <div className="m31-line-grow">
                  <h3>{serviceName}</h3>
                  <small>
                    {[draft.title || series.title, series.year ? String(series.year) : '']
                      .filter(Boolean)
                      .join(' · ')}
                  </small>
                </div>
                <button
                  className="btn sm"
                  type="button"
                  data-match-manual=""
                  onClick={() => {
                    setManualOpen((v) => !v);
                  }}
                >
                  {manualOpen ? 'Done' : 'Match manually'}
                </button>
              </div>

              {manualOpen ? (
                <>
                  <label className="m31-field">
                    <span>Service</span>
                    <select
                      aria-label="Service"
                      value={draft.service}
                      onChange={(event) => {
                        handleServiceChange(event.target.value);
                      }}
                    >
                      <option value="">Choose a service</option>
                      {sortedServices.map((tag) => (
                        <option key={tag} value={tag}>
                          {svc(tag)}
                        </option>
                      ))}
                    </select>
                  </label>

                  {sortedServices.length === 0 && state.downloader_error ? (
                    <div role="alert" ref={alertRef}>
                      {state.downloader_error}
                    </div>
                  ) : null}

                  {needsSignIn ? (
                    <div className="m31-line m31-mt-12">
                      <small className="m31-line-grow">
                        {`${svc(draft.service)} requires sign-in before checking matches.`}
                      </small>
                      <button
                        className="btn sm warn-pill"
                        type="button"
                        data-match-signin={draft.service}
                        onClick={handleSignInClick}
                      >
                        Sign in
                      </button>
                    </div>
                  ) : null}

                  <div className="m31-search-row">
                    <input
                      type="text"
                      aria-label="Title or URL"
                      placeholder={series.title}
                      value={draft.title}
                      onChange={(event) => {
                        const nextTitle = event.target.value;
                        dropPendingOps();
                        setDraft((prev) => ({ ...prev, title: nextTitle }));
                        setProbe(null);
                      }}
                    />
                    <button
                      className="btn sm"
                      type="button"
                      data-match-search=""
                      disabled={
                        !draft.service || !draft.title.trim() || needsSignIn || searching || checking
                      }
                      aria-busy={searching ? 'true' : undefined}
                      aria-label={searching ? 'Searching' : undefined}
                      onClick={handleSearch}
                    >
                      {searching ? <span className="spin" /> : 'Search'}
                    </button>
                  </div>

                  {searchError ? (
                    <div role="alert" ref={alertRef}>
                      {searchError}
                    </div>
                  ) : null}

                  {searchResults ? (
                    searchResults.length > 0 ? (
                      <div className="m31-results" role="list">
                        {searchResults.map((item, idx) => {
                          const targetVal = item.url || item.title;
                          const selected = draft.title.trim() === targetVal;
                          return (
                            <button
                              key={`${item.id ?? item.title}-${String(idx)}`}
                              className="m31-result-btn"
                              type="button"
                              aria-pressed={selected}
                              onClick={() => {
                                dropPendingOps();
                                setDraft((prev) => ({ ...prev, title: targetVal }));
                                setProbe(null);
                              }}
                            >
                              <div>{item.title}</div>
                              {item.label || item.description ? (
                                <small>{item.label || item.description}</small>
                              ) : null}
                            </button>
                          );
                        })}
                      </div>
                    ) : (
                      <small className="m31-mt-8">No search results found.</small>
                    )
                  ) : null}
                </>
              ) : null}

              <RemoteAskBanner
                active={checking}
                series={series}
                services={draft.service ? [draft.service] : []}
                waitingLabel="Checking match"
              />

              <div className="m31-line m31-mt-14">
                <button
                  className="btn sm"
                  type="button"
                  data-match-check=""
                  disabled={
                    !draft.service || !draft.title.trim() || needsSignIn || checking || searching
                  }
                  aria-busy={checking ? 'true' : undefined}
                  aria-label={checking ? 'Checking match' : undefined}
                  onClick={handleCheckMatch}
                >
                  {checking ? <span className="spin" /> : 'Check match'}
                </button>
                {probe ? (
                  <small className="m31-good">
                    {probe.titles.length ? listed(probe.titles) : 'No episodes found'}
                  </small>
                ) : null}
              </div>

              {checkError ? (
                <div role="alert" ref={alertRef}>
                  {checkError}
                </div>
              ) : null}
            </div>

            <div className="m31-card">
              <h3>Season mapping</h3>
              {seasons.length > 0 ? (
                <div className="m31-mapping">
                  <small>{`Sonarr · ${currentOrderLabel}`}</small>
                  <small>{draft.service ? svc(draft.service) : 'Service'}</small>
                  {seasons.map(({ season, count }) => {
                    const key = String(season);
                    return (
                      <Fragment key={season}>
                        <div>
                          {`Season ${key}`}
                          <small>
                            {count > 0 ? plural(count, 'episode', 'episodes') : 'Season'}
                          </small>
                        </div>
                        <select
                          aria-label={`Season ${key} mapping`}
                          value={draft.seasonMap[key] ?? ''}
                          onChange={(event) => {
                            const val = event.target.value;
                            setValidationError('');
                            setDraft((prev) => ({
                              ...prev,
                              seasonMap: { ...prev.seasonMap, [key]: val },
                            }));
                          }}
                        >
                          <option value="">Not mapped</option>
                          {serviceSeasonOptions.map((opt) => (
                            <option key={opt} value={String(opt)}>
                              {`Season ${String(opt)}`}
                            </option>
                          ))}
                        </select>
                      </Fragment>
                    );
                  })}
                </div>
              ) : (
                <small className="m31-mt-8">No seasons listed yet.</small>
              )}
              <div className="m31-line m31-mt-14">
                <button
                  className="btn sm"
                  type="button"
                  data-match-suggest=""
                  disabled={seasons.length === 0}
                  onClick={handleUseSuggested}
                >
                  Use suggested
                </button>
                <small>{livePreview}</small>
              </div>
            </div>

            <details className="m31-card" open={Boolean(draft.fallbackService) || undefined}>
              <summary>Service overrides</summary>
              <label className="m31-field">
                <span>Fallback service</span>
                <select
                  aria-label="Fallback service"
                  value={draft.fallbackService}
                  onChange={(event) => {
                    const nextFb = event.target.value;
                    setDraft((prev) => ({
                      ...prev,
                      fallbackService: nextFb,
                      fallbackTitle: nextFb ? prev.fallbackTitle : '',
                    }));
                  }}
                >
                  <option value="">None</option>
                  {fallbackOptions.map((tag) => (
                    <option key={tag} value={tag}>
                      {svc(tag)}
                    </option>
                  ))}
                </select>
              </label>
              {draft.fallbackService ? (
                <label className="m31-field">
                  <span>Fallback title or URL</span>
                  <input
                    type="text"
                    aria-label="Fallback title or URL"
                    placeholder={series.title}
                    value={draft.fallbackTitle}
                    onChange={(event) => {
                      const nextTitle = event.target.value;
                      setDraft((prev) => ({ ...prev, fallbackTitle: nextTitle }));
                    }}
                  />
                </label>
              ) : null}
            </details>

            {validationError ? (
              <div role="alert" ref={alertRef}>
                {validationError}
              </div>
            ) : null}

            <footer className="m31-footer">
              {config ? (
                <button
                  className="btn sm danger"
                  type="button"
                  data-match-stop=""
                  onClick={() => {
                    setSaveError('');
                    setMode('confirm-stop');
                  }}
                >
                  Stop Managing
                </button>
              ) : null}
              <button
                className="btn sm primary"
                type="button"
                data-match-review=""
                onClick={handleReviewChanges}
              >
                Review changes
              </button>
            </footer>
          </>
        ) : mode === 'confirm-save' ? (
          <>
            <div className="m31-card">
              <h3>Save this match?</h3>
              <small className="m31-mt-6">{saveSummary}</small>
              {isHeld ? <p className="m31-mt-10">New episodes will resume.</p> : null}
              {saveError ? (
                <div role="alert" ref={alertRef}>
                  {saveError}
                </div>
              ) : null}
            </div>
            <footer className="m31-footer">
              <button
                className="btn sm"
                type="button"
                disabled={saving}
                onClick={() => {
                  setSaveError('');
                  setMode('edit');
                }}
              >
                Cancel
              </button>
              <button
                className="btn sm primary"
                type="button"
                data-match-confirm-save=""
                disabled={saving}
                aria-busy={saving ? 'true' : undefined}
                aria-label={saving ? 'Saving match' : undefined}
                onClick={handleSaveMatch}
              >
                {saving ? <span className="spin" /> : 'Save match'}
              </button>
            </footer>
          </>
        ) : mode === 'confirm-keep' ? (
          <>
            <div className="m31-card">
              <h3>Keep saved numbering?</h3>
              <small className="m31-mt-6">
                {`Keep the saved season map for ${currentOrderLabel}. Any draft edits will be discarded.`}
              </small>
              <p className="m31-mt-10">New episodes will resume.</p>
              {saveError ? (
                <div role="alert" ref={alertRef}>
                  {saveError}
                </div>
              ) : null}
            </div>
            <footer className="m31-footer">
              <button
                className="btn sm"
                type="button"
                disabled={saving}
                onClick={() => {
                  setSaveError('');
                  setMode('edit');
                }}
              >
                Cancel
              </button>
              <button
                className="btn sm primary"
                type="button"
                data-match-confirm-keep=""
                disabled={saving}
                aria-busy={saving ? 'true' : undefined}
                aria-label={saving ? 'Keeping numbering' : undefined}
                onClick={handleKeepNumbering}
              >
                {saving ? <span className="spin" /> : 'Keep and resume'}
              </button>
            </footer>
          </>
        ) : mode === 'confirm-stop' ? (
          <>
            <div className="m31-card">
              <h3>{`Stop Managing ${series.title}?`}</h3>
              <small className="m31-mt-6">
                {`DownStream forgets its ${(config?.sources?.length ?? 0) > 1 ? 'service links' : `${config?.service ? svc(config.service) : 'service'} link`} and stops downloading new episodes. Episodes already in Sonarr stay.`}
              </small>
              {saveError ? (
                <div role="alert" ref={alertRef}>
                  {saveError}
                </div>
              ) : null}
            </div>
            <footer className="m31-footer">
              <button
                className="btn sm"
                type="button"
                disabled={saving}
                onClick={() => {
                  setSaveError('');
                  setMode('edit');
                }}
              >
                Cancel
              </button>
              <button
                className="btn sm danger"
                type="button"
                data-match-confirm-stop=""
                disabled={saving}
                aria-busy={saving ? 'true' : undefined}
                aria-label={saving ? 'Stopping' : undefined}
                onClick={handleStopManaging}
              >
                {saving ? <span className="spin" /> : 'Stop Managing'}
              </button>
            </footer>
          </>
        ) : (
          <>
            <div className="m31-card">
              <h3>Discard unsaved changes?</h3>
              <small className="m31-mt-6">The saved match will stay unchanged.</small>
            </div>
            <footer className="m31-footer">
              <button
                className="btn sm"
                type="button"
                onClick={() => {
                  setMode('edit');
                }}
              >
                Cancel
              </button>
              <button
                className="btn sm primary"
                type="button"
                data-match-confirm-discard=""
                onClick={finishClose}
              >
                Discard
              </button>
            </footer>
          </>
        )}
      </div>
    </dialog>
  );

  const portalTarget = typeof document !== 'undefined' ? document.getElementById('app') : null;
  return portalTarget ? createPortal(dialogNode, portalTarget) : dialogNode;
}

export function SeriesMatchPanel({ open, ...rest }: SeriesMatchPanelProps) {
  if (!open) {
    return null;
  }
  return <SeriesMatchPanelContent {...rest} />;
}
