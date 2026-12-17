import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type SyntheticEvent } from 'react';
import { useNavigate } from '@tanstack/react-router';
import { useAppRuntime, useAppState, useSetupDrafts } from '../../app/index';
import {
  Field,
  Glyph,
  Icon,
  ServiceLogo,
  Sheet,
  plural,
  qualityName,
  say,
} from '../../ui/index';
import { RemoteAskBanner } from './RemoteAskBanner';
import { SeriesHero } from './SeriesHero';
import {
  bestVideo,
  effectiveOrder,
  fmtKV,
  home,
  listed,
  numbering,
  pages,
  parseKV,
  pickSrc,
  seasonRange,
} from './seriesHelpers';
import type {
  AppConfigSnapshot,
  AppStateData,
  AvailabilityResponse,
  AvailabilityServiceRow,
  ProbeResult,
  SearchResultItem,
  SeriesConfigEntry,
  SeriesItem,
  SeriesSourceEntry,
} from './types';

const URLISH = /^https?:\/\//i;

function dropMap(src: SeriesSourceEntry): SeriesSourceEntry {
  const rest = { ...src };
  delete rest.season_map;
  return rest;
}

export interface SeriesSetupViewProps {
  state: AppStateData;
  series: SeriesItem;
  config: SeriesConfigEntry | undefined;
  onSavedForRecheck: (tvdbId: number) => void;
}

export function SeriesSetupView({
  state,
  series,
  config: u,
  onSavedForRecheck,
}: SeriesSetupViewProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const drafts = useSetupDrafts();
  const navigate = useNavigate();

  // Capture base config at open time so 409 conflict detection compares against what the user started from.
  const baseConfigRef = useRef<AppConfigSnapshot>(state.config);
  const where = useMemo(() => home(state, series), [state, series]);

  const hadFallback = Boolean(
    !u?.sources?.length && u?.fallback?.service && u.fallback.title,
  );

  const initSources = useMemo<SeriesSourceEntry[]>(() => {
    if (u?.sources?.length) {
      return u.sources.map((x) => structuredClone(x));
    }
    if (u?.service && u.title) {
      const list: SeriesSourceEntry[] = [pickSrc(u)];
      if (
        hadFallback &&
        u.fallback &&
        (u.fallback.service !== u.service || u.fallback.title !== u.title)
      ) {
        list.push(pickSrc(u.fallback as Record<string, unknown>));
      }
      return list;
    }
    return [];
  }, [u, hadFallback]);

  const origUrls = useMemo(
    () => new Map<string, string>(initSources.map((x) => [x.service, x.title])),
    [initSources],
  );
  const origUrl = useCallback((tag: string) => origUrls.get(tag) ?? '', [origUrls]);

  // Read draft non-destructively during render and consume it in an effect after commit
  // so discarded concurrent renders / transitions never wipe the in-memory draft.
  const [restoredDraft] = useState(() => drafts.getSetupDraft(series.tvdbId));

  useEffect(() => {
    if (restoredDraft) {
      drafts.takeSetupDraft(series.tvdbId);
    }
  }, [drafts, restoredDraft, series.tvdbId]);

  const [service, setService] = useState<string>(
    () =>
      restoredDraft?.service ??
      u?.service ??
      state.network_services[String(series.tvdbId)] ??
      '',
  );
  const [title, setTitle] = useState<string>(
    () => restoredDraft?.title ?? u?.title ?? series.title,
  );
  const [sources, setSources] = useState<SeriesSourceEntry[]>(() =>
    Array.isArray(restoredDraft?.sources)
      ? (restoredDraft.sources as SeriesSourceEntry[])
      : initSources,
  );
  const [priority, setPriority] = useState<string[]>(() =>
    Array.isArray(restoredDraft?.priority)
      ? [...restoredDraft.priority]
      : [...(u?.service_priority ?? [])],
  );
  const [srcDirty, setSrcDirty] = useState<boolean>(() => Boolean(restoredDraft?.srcDirty));
  const [prioDirty, setPrioDirty] = useState(false);
  const [userEdited, setUserEdited] = useState<boolean>(() => Boolean(restoredDraft));

  const [results, setResults] = useState<SearchResultItem[] | null>(null);
  const [pickedIndex, setPickedIndex] = useState<number | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [searchError, setSearchError] = useState('');
  const [searching, setSearching] = useState(false);

  const [probe, setProbe] = useState<ProbeResult | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState('');

  const [numberingChoice, setNumberingChoice] = useState('');
  const [numberingError, setNumberingError] = useState('');
  const [mapText, setMapText] = useState('');
  const [mapError, setMapError] = useState('');

  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');
  const [pickerOpen, setPickerOpen] = useState(false);

  const [avail, setAvail] = useState<AvailabilityResponse | Error | null>(null);
  const [refreshSvc, setRefreshSvc] = useState('');
  const [svcQueue, setSvcQueue] = useState<string[]>([]);
  const [rowErr, setRowErr] = useState<Record<string, string>>({});

  const mountedRef = useRef(true);
  const opSeqRef = useRef(0);
  const looksRef = useRef(0);
  const prioPendingRef = useRef(false);
  const refreshSvcRef = useRef('');
  const svcQueueRef = useRef<string[]>([]);
  const availRef = useRef<AvailabilityResponse | Error | null>(null);
  const prioDirtyRef = useRef(false);
  const priorityRef = useRef<string[]>(priority);
  const titleInputRef = useRef<HTMLInputElement | null>(null);
  const formRef = useRef<HTMLFormElement | null>(null);
  const numberingFieldsetRef = useRef<HTMLFieldSetElement | null>(null);
  const editGroupRef = useRef<HTMLDivElement | null>(null);
  const saveBtnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    priorityRef.current = priority;
  }, [priority]);
  useEffect(() => {
    prioDirtyRef.current = prioDirty;
  }, [prioDirty]);
  useEffect(() => {
    availRef.current = avail;
  }, [avail]);

  // Sync with refreshed /api/state config when it arrives after opening Setup and the user hasn't edited yet.
  const syncedConfigRef = useRef<SeriesConfigEntry | undefined>(u);
  useEffect(() => {
    if (
      u === syncedConfigRef.current ||
      userEdited ||
      srcDirty ||
      prioDirty ||
      saving ||
      results !== null ||
      probe !== null
    ) {
      return;
    }
    syncedConfigRef.current = u;
    baseConfigRef.current = state.config;
    setService(u?.service ?? state.network_services[String(series.tvdbId)] ?? '');
    setTitle(u?.title ?? series.title);
    setSources(initSources);
    setPriority([...(u?.service_priority ?? [])]);
  }, [
    u,
    state.config,
    state.network_services,
    series.tvdbId,
    series.title,
    initSources,
    userEdited,
    srcDirty,
    prioDirty,
    saving,
    results,
    probe,
  ]);

  // Scroll the Numbering choice (or Save button) clear of floating bottom bars once a probe completes.
  useEffect(() => {
    if (!probe) {
      return;
    }
    (numberingFieldsetRef.current ?? saveBtnRef.current)?.scrollIntoView({
      block: 'nearest',
    });
  }, [probe]);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      opSeqRef.current += 1;
    };
  }, []);

  const signInTag =
    service && state.authentication?.[service]?.needs_user_action ? service : '';

  const isMulti =
    (sources.length > 1 && !hadFallback) ||
    (hadFallback && srcDirty) ||
    Boolean(u?.sources?.length) ||
    priority.length > 0 ||
    Boolean(u?.service_priority?.length);

  const canSave =
    Boolean(probe) ||
    (sources.length > 1 && (!hadFallback || srcDirty)) ||
    ((Boolean(u?.sources?.length) || (hadFallback && srcDirty)) && sources.length >= 1) ||
    (Boolean(u) && priority.length > 0 && sources.length >= 1);

  const checkable = Boolean(title.trim() || results?.length);

  const origService = u?.service;
  const origTitle = u?.title;
  const movedObj = useCallback(
    (curService: string, curTitle: string): { season_map?: Record<string, number> } =>
      curService !== origService || curTitle.trim() !== origTitle ? { season_map: {} } : {},
    [origService, origTitle],
  );

  const dropPendingOps = useCallback(() => {
    opSeqRef.current += 1;
    setSearching(false);
    setChecking(false);
    setSearchError('');
    setCheckError('');
    setSaveError('');
    setNumberingError('');
    setMapError('');
  }, []);

  const look = useCallback(
    (
      initialRefresh = false,
      initialPreview = false,
      initialService = '',
      initialOverridePriority?: string[],
    ) => {
      const run = (
        refresh: boolean,
        preview: boolean,
        targetService: string,
        overridePriority?: string[],
      ) => {
        if (targetService && refreshSvcRef.current) {
          if (
            refreshSvcRef.current !== targetService &&
            !svcQueueRef.current.includes(targetService)
          ) {
            svcQueueRef.current = [...svcQueueRef.current, targetService];
            setSvcQueue(svcQueueRef.current);
          }
          return;
        }
        if (preview && refreshSvcRef.current) {
          prioPendingRef.current = true;
          return;
        }

        const mine = ++looksRef.current;
        const qs = new URLSearchParams();
        if (refresh) {
          qs.set('refresh', '1');
        }
        if (targetService) {
          qs.set('service', targetService);
        }
        const activePrio = overridePriority ?? priorityRef.current;
        if (preview || prioDirtyRef.current) {
          qs.set('priority', activePrio.join(','));
        }

        if (!targetService && !preview) {
          svcQueueRef.current = [];
          if (availRef.current !== null) {
            setSvcQueue([]);
            setRowErr({});
            availRef.current = null;
            setAvail(null);
          }
          prioPendingRef.current = false;
        }
        if (targetService) {
          setRowErr((prev) => {
            if (!(targetService in prev)) {
              return prev;
            }
            const next: Record<string, string> = {};
            for (const [k, v] of Object.entries(prev)) {
              if (k !== targetService) {
                next[k] = v;
              }
            }
            return next;
          });
        }

        if (refreshSvcRef.current !== targetService) {
          refreshSvcRef.current = targetService;
          setRefreshSvc(targetService);
        }

        const base = `/api/series/${String(series.tvdbId)}/availability`;
        const url = qs.toString() ? `${base}?${qs.toString()}` : base;

        void runtime.http
          .request<AvailabilityResponse>(url)
          .then(
            (answer) => {
              if (mine !== looksRef.current || !mountedRef.current) {
                return;
              }
              refreshSvcRef.current = '';
              setRefreshSvc('');
              const prevAvail = availRef.current;
              const prevRow =
                targetService && prevAvail && !(prevAvail instanceof Error)
                  ? prevAvail.services.find((r) => r.service === targetService)
                  : null;
              const nextRow = targetService
                ? answer.services.find((r) => r.service === targetService)
                : null;
              if (targetService && prevRow?.status === 'found' && nextRow?.status === 'error') {
                const msg = nextRow.error || 'Check failed';
                setRowErr((prev) => ({ ...prev, [targetService]: msg }));
                say(msg);
              } else {
                availRef.current = answer;
                setAvail(answer);
                if (targetService && nextRow?.status === 'found' && nextRow.error) {
                  const errText = nextRow.error;
                  setRowErr((prev) => ({ ...prev, [targetService]: errText }));
                  say(errText);
                }
              }
            },
            (caught: unknown) => {
              if (mine !== looksRef.current || !mountedRef.current) {
                return;
              }
              refreshSvcRef.current = '';
              setRefreshSvc('');
              const errObj = caught instanceof Error ? caught : new Error(String(caught));
              if (targetService) {
                setRowErr((prev) => ({ ...prev, [targetService]: errObj.message }));
              } else {
                availRef.current = errObj;
                setAvail(errObj);
              }
              say(errObj.message);
            },
          )
          .finally(() => {
            if (mine !== looksRef.current || !mountedRef.current) {
              return;
            }
            if (svcQueueRef.current.length > 0) {
              const [nextTag, ...rest] = svcQueueRef.current;
              svcQueueRef.current = rest;
              setSvcQueue(rest);
              if (nextTag) {
                run(false, false, nextTag);
              }
            } else if (prioPendingRef.current) {
              prioPendingRef.current = false;
              run(false, true, '');
            }
          });
      };
      run(initialRefresh, initialPreview, initialService, initialOverridePriority);
    },
    [runtime, series.tvdbId],
  );

  useEffect(() => {
    look();
  }, [look]);

  const runSearch = useCallback(
    (targetService: string, targetTitle: string) => {
      const q = targetTitle.trim();
      const myOp = ++opSeqRef.current;
      setSearching(true);
      setSearchError('');
      setSearchQuery(q);
      void runtime.http
        .request<{ results: SearchResultItem[] }>('/api/series/search', {
          method: 'POST',
          body: { show: { service: targetService }, query: q },
        })
        .then(
          (answer) => {
            if (!mountedRef.current || myOp !== opSeqRef.current) {
              return;
            }
            setSearching(false);
            setResults(answer.results);
            setPickedIndex(null);
            setProbe(null);
            formRef.current?.scrollIntoView({ block: 'nearest' });
            say(plural(answer.results.length, 'result', 'results'));
          },
          (caught: unknown) => {
            if (!mountedRef.current || myOp !== opSeqRef.current) {
              return;
            }
            setSearching(false);
            const msg = caught instanceof Error ? caught.message : String(caught);
            setSearchError(msg);
            window.setTimeout(() => {
              titleInputRef.current?.focus();
            }, 0);
          },
        );
    },
    [runtime],
  );

  // Auto-search on open for unmanaged series if a service is preselected and title is not a URL.
  const didInitialSearchRef = useRef(false);
  useEffect(() => {
    if (didInitialSearchRef.current) {
      return;
    }
    didInitialSearchRef.current = true;
    if (!u && service && !signInTag && title.trim() && !URLISH.test(title.trim())) {
      const targetService = service;
      const targetTitle = title;
      const timer = window.setTimeout(() => {
        runSearch(targetService, targetTitle);
      }, 0);
      return () => {
        window.clearTimeout(timer);
      };
    }
    return undefined;
  }, [u, service, signInTag, title, runSearch]);

  const handleSearchSubmit = (event: SyntheticEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (searching || checking) {
      return;
    }
    runSearch(service, title);
  };

  const handleTitleChange = (nextVal: string) => {
    setUserEdited(true);
    setTitle(nextVal);
    setPickedIndex(null);
    setSearchError('');
    dropPendingOps();
    setProbe(null);
    setSources((prev) =>
      prev.map((x) => (x.service === service ? { ...x, title: nextVal.trim() } : x)),
    );
  };

  const handlePickResultChange = (event: React.ChangeEvent<HTMLInputElement>) => {
    const idx = Number(event.currentTarget.dataset['result'] ?? -1);
    const val = event.currentTarget.value;
    setPickedIndex(idx >= 0 ? idx : null);
    setUserEdited(true);
    setTitle(val);
    setSearchError('');
    dropPendingOps();
    setProbe(null);
    setSources((prev) =>
      prev.map((x) => (x.service === service ? { ...x, title: val.trim() } : x)),
    );
    window.setTimeout(() => {
      document
        .querySelector<HTMLElement>('[data-check]')
        ?.scrollIntoView({ block: 'nearest' });
    }, 0);
  };

  const handleSelectService = (nextTag: string) => {
    setPickerOpen(false);
    if (!nextTag || nextTag === service) {
      return;
    }
    setUserEdited(true);
    setService(nextTag);
    setResults(null);
    setPickedIndex(null);
    setProbe(null);
    setSearchError('');
    dropPendingOps();
    setSources((prev) =>
      prev.length === 1 ? [{ service: nextTag, title: title.trim() }] : prev,
    );
    const nextNeedsSignIn = Boolean(state.authentication?.[nextTag]?.needs_user_action);
    if (!nextNeedsSignIn && title.trim() && !URLISH.test(title.trim())) {
      window.setTimeout(() => {
        runSearch(nextTag, title);
      }, 0);
    }
  };

  const removeSource = (tag: string) => {
    const nextSources = sources.filter((x) => x.service !== tag);
    const nextPriority = priority.filter((x) => x !== tag);
    setSources(nextSources);
    setPriority(nextPriority);
    setSrcDirty(true);
    if (service === tag) {
      const nextPrimary = effectiveOrder(state, nextSources, nextPriority)[0];
      setService(nextPrimary?.service ?? '');
      setTitle(nextPrimary?.title ?? series.title);
    }
    setResults(null);
    setPickedIndex(null);
    setProbe(null);
    dropPendingOps();
    say(`${svc(tag)} removed`);
  };

  const handleToggleAvailSource = (tag: string, url: string) => {
    if (sources.some((x) => x.service === tag)) {
      removeSource(tag);
      return;
    }
    const nextSources = [...sources];
    if (!nextSources.length && service && URLISH.test(title.trim()) && service !== tag) {
      nextSources.push({ service, title: title.trim() });
    }
    const wasEmpty = nextSources.length === 0;
    nextSources.push({ service: tag, title: url });
    setSources(nextSources);
    setSrcDirty(true);
    if (priority.length > 0 && !priority.includes(tag)) {
      setPriority([...priority, tag]);
    }
    dropPendingOps();
    if (wasEmpty) {
      setService(tag);
      setTitle(url);
      setResults(null);
      setPickedIndex(null);
      setProbe(null);
      setSearchError('');
      window.setTimeout(() => {
        titleInputRef.current?.focus();
      }, 0);
    }
    say(`${svc(tag)} added`);
  };

  const handleMovePriority = (idx: number, delta: number) => {
    const tags = effectiveOrder(state, sources, priority).map((x) => x.service);
    const target = idx + delta;
    if (target < 0 || target >= tags.length) {
      return;
    }
    const movedTag = tags[idx];
    const swapTag = tags[target];
    if (!movedTag || !swapTag) {
      return;
    }
    tags[idx] = swapTag;
    tags[target] = movedTag;
    setPriority(tags);
    setPrioDirty(true);
    setSrcDirty(true);
    say(`${svc(movedTag)} moved to ${String(target + 1)}`);
    look(false, true, '', tags);
    window.setTimeout(() => {
      const btn =
        document.querySelector<HTMLButtonElement>(
          `[data-sp-mv="${String(delta)}"][data-i="${String(target)}"]:not(:disabled)`,
        ) ??
        document.querySelector<HTMLButtonElement>(
          `[data-sp-mv][data-i="${String(target)}"]:not(:disabled)`,
        );
      btn?.focus();
    }, 0);
  };

  const handleResetPriority = () => {
    setPriority([]);
    setPrioDirty(true);
    say('Using default order');
    look(false, true, '', []);
  };

  const buildProbeShow = (): SeriesConfigEntry => {
    const probeSrcs = sources.map((x) => (x.title !== origUrl(x.service) ? dropMap(x) : x));
    return {
      ...u,
      service,
      title: title.trim(),
      ...movedObj(service, title),
      ...(isMulti
        ? {
            sources: probeSrcs,
            service_priority: priority,
            ...(hadFallback && srcDirty ? { fallback: null } : {}),
          }
        : {}),
    };
  };

  const handleCheck = () => {
    if (searching || checking) {
      return;
    }
    const myOp = ++opSeqRef.current;
    setChecking(true);
    setCheckError('');
    const show = buildProbeShow();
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
          setNumberingChoice('');
          setNumberingError('');
          setMapError('');
          const moved = Object.keys(movedObj(service, title)).length > 0;
          setMapText(fmtKV({ ...(moved ? {} : u?.season_map), ...p.season_map }));
          say(p.titles.length ? listed(p.titles) : 'No Episodes Found');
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

  const pairs = useMemo(() => Object.entries(probe?.season_map ?? {}), [probe]);

  const computeNumbered = useCallback((): Record<string, unknown> => {
    const moved = movedObj(service, title);
    const unseen = Boolean(
      u?.season_offset || u?.episode_offset || Object.keys(u?.episode_map ?? {}).length,
    );
    let map: Record<string, number | string> | null = null;
    if (numberingChoice === 'suggested' && probe) {
      map = {
        ...(Object.keys(moved).length ? {} : u?.season_map),
        ...(probe.season_map ?? {}),
      };
    } else if (numberingChoice === 'edit') {
      const entries = Object.entries(parseKV(mapText)).filter(
        ([a, b]) => /^\d+$/.test(a) && /^\d+$/.test(b),
      );
      map = Object.fromEntries(entries.map(([a, b]) => [a, Number(b)]));
    }
    return {
      ...moved,
      ...(map ? { season_map: map, ...(unseen ? {} : { sonarr_order: series.order }) } : {}),
    };
  }, [movedObj, service, title, u, numberingChoice, probe, mapText, series.order]);

  const handleSave = () => {
    if (saving) {
      return;
    }
    setSaveError('');
    if (pairs.length > 0 && !numberingChoice) {
      setNumberingError('Choose how its seasons are numbered');
      say('Choose how its seasons are numbered');
      numberingFieldsetRef.current?.querySelector<HTMLInputElement>('input')?.focus();
      return;
    }
    if (numberingChoice === 'edit') {
      const entries = Object.entries(parseKV(mapText));
      const nonEmptyLines = mapText.split('\n').filter((l) => l.trim().length > 0);
      const valid =
        entries.length === nonEmptyLines.length &&
        entries.every(([a, b]) => /^\d+$/.test(a) && /^\d+$/.test(b));
      if (!valid) {
        setMapError('Write each season as sonarr: service, such as 1: 2');
        say('Write each season as sonarr: service, such as 1: 2');
        editGroupRef.current?.querySelector<HTMLTextAreaElement>('textarea')?.focus();
        return;
      }
    }

    let edits: Record<string, unknown>;
    if (!isMulti) {
      const hour =
        service !== u?.service ? { release_time: '', release_day: 0, release_zone: '' } : {};
      edits = {
        service,
        title: title.trim(),
        ...computeNumbered(),
        ...hour,
      };
    } else {
      const ordered = effectiveOrder(state, sources, priority);
      const primary: SeriesSourceEntry = ordered[0] ?? { service, title: title.trim() };
      const hour =
        primary.service !== u?.service
          ? { release_time: '', release_day: 0, release_zone: '' }
          : {};
      const survMoved = sources.length === 1 && primary.title !== origUrl(primary.service);
      const num: Record<string, unknown> =
        probe && (numberingChoice === 'suggested' || numberingChoice === 'edit')
          ? computeNumbered()
          : probe && (!sources.length || survMoved)
            ? { season_map: {} }
            : {};
      const numMap = num['season_map'] as Record<string, number | string> | undefined;
      const surv: SeriesSourceEntry = numMap
        ? Object.keys(numMap).length > 0
          ? { ...primary, season_map: numMap }
          : dropMap(primary)
        : primary;
      const topOwn =
        sources.length === 1
          ? {
              service_options: surv.service_options ?? {},
              season_map: surv.season_map ?? {},
              season_offset: surv.season_offset ?? 0,
              season_offset_from: surv.season_offset_from ?? 1,
              episode_offset: surv.episode_offset ?? 0,
              episode_map: surv.episode_map ?? {},
              season_pages: surv.season_pages ?? {},
              programmes: Boolean(surv.programmes),
              programme_map: surv.programme_map ?? {},
              fallback_profiles: surv.fallback_profiles ?? '',
              ...(surv.ladder ? { ladder: surv.ladder } : {}),
            }
          : {};
      const cleanSrcs = sources.map((x) => (x.title !== origUrl(x.service) ? dropMap(x) : x));
      const hasOwn =
        cleanSrcs.length === 1 &&
        Object.keys(surv).some((k) => k !== 'service' && k !== 'title');
      const saveSources =
        cleanSrcs.length > 1 ? cleanSrcs : cleanSrcs.length === 1 && hasOwn ? [surv] : [];
      edits = {
        service: surv.service,
        title: surv.title,
        ...topOwn,
        sources: saveSources,
        service_priority: priority,
        ...(hadFallback && srcDirty ? { fallback: null } : {}),
        ...num,
        ...hour,
      };
    }

    setSaving(true);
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
          say(u ? 'Saved' : `Managing ${series.title}`);
          onSavedForRecheck(series.tvdbId);
          void navigate({
            to: '/series/$tvdb',
            params: { tvdb: String(series.tvdbId) },
          });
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

  const saveDraftBeforeSignIn = () => {
    drafts.setSetupDraft(series.tvdbId, {
      service,
      title,
      sources,
      priority,
      srcDirty,
    });
  };

  const orderedSources = useMemo(
    () => effectiveOrder(state, sources, priority),
    [state, sources, priority],
  );
  const attachedSet = useMemo(() => new Set(sources.map((x) => x.service)), [sources]);

  const shownAvailRows = useMemo<AvailabilityServiceRow[]>(() => {
    if (!avail || avail instanceof Error) {
      return [];
    }
    return avail.services.filter((r) =>
      ['found', 'needs_auth', 'error'].includes(r.status),
    );
  }, [avail]);

  const seasonPlanGroups = useMemo(() => {
    if (!avail || avail instanceof Error) {
      return [];
    }
    const foundCount = avail.services.filter((r) => r.status === 'found').length;
    if (sources.length < 2 && foundCount < 2) {
      return [];
    }
    const raw = avail.winners ?? avail.configured_winners ?? {};
    const attached = sources.length >= 2 ? attachedSet : null;
    const nums = Object.keys(raw)
      .map(Number)
      .filter((n) => n > 0)
      .sort((a, b) => a - b);
    const groups: Array<{
      from: number;
      to: number;
      service: string;
      display: string;
      name: string;
      video: string;
    }> = [];
    for (const n of nums) {
      const entry = raw[String(n)];
      const winner = attached
        ? [entry, ...(entry?.alternatives ?? [])].find(
            (c) => Boolean(c?.service) && attached.has(c?.service ?? ''),
          )
        : entry;
      if (!winner?.service) {
        continue;
      }
      const last = groups[groups.length - 1];
      const display = winner.display_service ?? '';
      const name = winner.name || svc(display || winner.service);
      const video = qualityName(winner.video);
      if (
        last &&
        n === last.to + 1 &&
        winner.service === last.service &&
        display === last.display &&
        video === last.video
      ) {
        last.to = n;
      } else {
        groups.push({ from: n, to: n, service: winner.service, display, name, video });
      }
    }
    return groups;
  }, [avail, sources.length, attachedSet, svc]);

  const summaryRows = useMemo<Array<[string, string]>>(() => {
    const numPreview =
      pairs.length > 0 && !numberingChoice
        ? 'Not Chosen'
        : numbering({ ...u, service, ...computeNumbered() }, svc) || 'Same as Sonarr';
    if (sources.length > 1) {
      return [
        ['Services', orderedSources.map((x) => svc(x.service)).join(' · ')],
        ...(probe ? [['Numbering', numPreview] as [string, string]] : []),
      ];
    }
    return [
      ['Service', service ? svc(service) : ''],
      ['Series', title.trim()],
      ['Numbering', numPreview],
    ];
  }, [pairs.length, numberingChoice, u, service, computeNumbered, svc, sources.length, orderedSources, probe, title]);

  const groupedResults = Boolean(results?.some((r) => Boolean(r.display_service)));
  const resultTags = useMemo(
    () => [
      ...new Set([
        service,
        ...(results ?? [])
          .map((r) => r.display_service)
          .filter((t): t is string => Boolean(t)),
      ]),
    ],
    [service, results],
  );

  const remoteAskServices = useMemo(() => {
    if (checking) {
      return pages(buildProbeShow())
        .map((p) => p.service)
        .filter((t): t is string => Boolean(t));
    }
    return service ? [service] : [];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [checking, service, sources, priority, u]);

  const returnHash = `#/series/${String(series.tvdbId)}/setup`;
  const sortedServices = useMemo(
    () => [...(state.services ?? [])].sort((a, b) => svc(a).localeCompare(svc(b))),
    [state.services, svc],
  );

  const renderRefreshBtn = (tag: string, name: string, retry = false) => {
    const busySvc = refreshSvc === tag || svcQueue.includes(tag);
    const lbl = `${retry ? 'Retry' : 'Refresh'} ${name}`;
    return (
      <button
        type="button"
        className={retry ? 'btn sm' : 'icon-btn'}
        data-refresh-svc={tag}
        aria-label={lbl}
        aria-busy={busySvc ? 'true' : undefined}
        disabled={busySvc}
        onClick={() => {
          look(false, false, tag);
        }}
      >
        {busySvc ? (
          <>
            <span className="spin" aria-hidden="true" />
            {retry ? 'Retry' : ''}
          </>
        ) : retry ? (
          'Retry'
        ) : (
          <Icon name="sync" />
        )}
      </button>
    );
  };

  return (
    <>
      <SeriesHero
        series={series}
        showActions={false}
        back={u ? [`#/series/${String(series.tvdbId)}`, series.title] : ['#/series', 'Series']}
      />

      <div className="cols">
        <div>
          <section aria-labelledby="su-svc">
            <div className="sec">
              <h2 id="su-svc">Choose Service</h2>
            </div>
            <div data-svc="">
              <div className="group">
                <button
                  className="cell"
                  type="button"
                  data-pick=""
                  onClick={() => {
                    setPickerOpen(true);
                  }}
                >
                  <span className="t">Service</span>
                  <span className="trail">
                    {service ? svc(service) : 'Choose'}
                    <Icon name="chev" className="chev" />
                  </span>
                </button>
              </div>
              {!service ? (
                <div className="stack">
                  <button
                    className="btn primary block lg"
                    type="button"
                    data-pick=""
                    onClick={() => {
                      setPickerOpen(true);
                    }}
                  >
                    Choose Service
                  </button>
                </div>
              ) : signInTag ? (
                <div className="stack">
                  <a
                    className="btn primary block lg"
                    data-signin=""
                    href={`#/services?signin=${encodeURIComponent(signInTag)}&return=${encodeURIComponent(returnHash)}`}
                    onClick={saveDraftBeforeSignIn}
                  >
                    {`Sign In to ${svc(service)}`}
                  </a>
                </div>
              ) : null}
            </div>
          </section>

          <section aria-labelledby="su-prio" data-prio="" hidden={sources.length < 2}>
            {sources.length >= 2 ? (
              <>
                <div className="sec">
                  <h2 id="su-prio">Priority Order</h2>
                  {priority.length > 0 ? (
                    <button
                      type="button"
                      className="btn sm"
                      data-sp-reset=""
                      onClick={handleResetPriority}
                    >
                      Use Default Order
                    </button>
                  ) : null}
                </div>
                <div className="group">
                  {orderedSources.map((src, i) => (
                    <div className="cell lead prio-row" key={src.service}>
                      <span className="prio-n num" aria-hidden="true">
                        {i + 1}
                      </span>
                      <div>
                        <div className="t">{svc(src.service)}</div>
                        <div className="s ell">
                          {src.title.replace(/^https?:\/\//, '')}
                        </div>
                      </div>
                      <div className="prio-a">
                        <button
                          type="button"
                          className="icon-btn"
                          data-sp-mv="-1"
                          data-i={i}
                          aria-label={`Move ${svc(src.service)} Up`}
                          disabled={i === 0}
                          onClick={() => {
                            handleMovePriority(i, -1);
                          }}
                        >
                          <Icon name="up" className="b" />
                        </button>
                        <button
                          type="button"
                          className="icon-btn"
                          data-sp-mv="1"
                          data-i={i}
                          aria-label={`Move ${svc(src.service)} Down`}
                          disabled={i === orderedSources.length - 1}
                          onClick={() => {
                            handleMovePriority(i, 1);
                          }}
                        >
                          <Icon name="up" className="b flip" />
                        </button>
                        <button
                          type="button"
                          className="icon-btn"
                          data-sp-rm={src.service}
                          aria-label={`Remove ${svc(src.service)}`}
                          onClick={() => {
                            removeSource(src.service);
                          }}
                        >
                          <Icon name="trash" />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </>
            ) : null}
          </section>

          <section aria-labelledby="av-h" data-where="">
            <div className="sec">
              <h2 id="av-h">Available On</h2>
              <button
                type="button"
                className="btn sm"
                data-refresh-avail=""
                disabled={!avail}
                onClick={() => {
                  look(true);
                }}
              >
                <Icon name="sync" />
                Refresh
              </button>
            </div>
            <div className="group">
              {!avail ? (
                <>
                  <div className="cell" aria-hidden="true">
                    <div>
                      <i className="sk" />
                      <i className="sk" />
                    </div>
                  </div>
                  <div className="cell" aria-hidden="true">
                    <div>
                      <i className="sk" />
                      <i className="sk" />
                    </div>
                  </div>
                  <span className="sr" role="status">
                    Checking configured services
                  </span>
                </>
              ) : avail instanceof Error ? (
                <>
                  <div className="inline-err">
                    <Icon name="alert" />
                    <span>{avail.message}</span>
                  </div>
                  <button
                    type="button"
                    className="cell go"
                    data-look=""
                    onClick={() => {
                      look();
                    }}
                  >
                    <span>Try Again</span>
                    <Icon name="chev" className="chev" />
                  </button>
                </>
              ) : shownAvailRows.length === 0 ? (
                <div className="cell">
                  <span className="quiet">No Configured Services Found</span>
                </div>
              ) : (
                shownAvailRows.map((r) => {
                  const tag = r.service;
                  const display = r.display_service || tag;
                  const name = r.name || svc(display);
                  const err = rowErr[tag] || (r.status === 'found' && r.error) || '';

                  if (r.status === 'needs_auth') {
                    return (
                      <div className="cell lead wrow" key={`${tag}-${display}`}>
                        <ServiceLogo tag={display} resolveServiceName={svc} />
                        <div>
                          <div className="t">{name}</div>
                          <div className="s">Sign in required</div>
                          {err ? <div className="s bad">{err}</div> : null}
                        </div>
                        <span className="trail">
                          {renderRefreshBtn(tag, name)}
                          <a
                            className="btn sm"
                            data-signin=""
                            href={`#/services?signin=${encodeURIComponent(tag)}&return=${encodeURIComponent(returnHash)}`}
                            onClick={saveDraftBeforeSignIn}
                          >
                            Sign In
                          </a>
                        </span>
                      </div>
                    );
                  }

                  if (r.status === 'error') {
                    return (
                      <div className="cell lead wrow" key={`${tag}-${display}`}>
                        <ServiceLogo tag={display} resolveServiceName={svc} />
                        <div>
                          <div className="t">{name}</div>
                          <div className="s bad">{err || r.error || 'Check failed'}</div>
                        </div>
                        <span className="trail">{renderRefreshBtn(tag, name, true)}</span>
                      </div>
                    );
                  }

                  const isAdded = attachedSet.has(tag);
                  const sub = [
                    seasonRange(Object.keys(r.seasons ?? {})),
                    bestVideo(r.seasons),
                  ]
                    .filter(Boolean)
                    .join(' · ');

                  return (
                    <div className="cell lead wrow" key={`${tag}-${display}`}>
                      <ServiceLogo tag={display} resolveServiceName={svc} />
                      <div>
                        <div className="t">
                          {name}
                          {r.label ? (
                            <>
                              {' '}
                              <span className="qpill">{r.label}</span>
                            </>
                          ) : null}
                        </div>
                        <div className="s">{sub}</div>
                        {err ? <div className="s bad">{err}</div> : null}
                      </div>
                      <span className="trail">
                        {renderRefreshBtn(tag, name)}
                        <button
                          type="button"
                          className="btn sm"
                          data-toggle-src={tag}
                          data-url={r.url ?? ''}
                          aria-pressed={isAdded}
                          aria-label={`${isAdded ? 'Added' : 'Add'} ${name}`}
                          onClick={() => {
                            handleToggleAvailSource(tag, r.url ?? '');
                          }}
                        >
                          {isAdded ? (
                            <>
                              <Icon name="check" />
                              Added
                            </>
                          ) : (
                            'Add'
                          )}
                        </button>
                      </span>
                    </div>
                  );
                })
              )}
            </div>
          </section>

          <section aria-labelledby="sp-h" data-plan="" hidden={seasonPlanGroups.length === 0}>
            {seasonPlanGroups.length > 0 ? (
              <>
                <div className="sec">
                  <h2 id="sp-h">Season Plan</h2>
                </div>
                <div className="group">
                  {seasonPlanGroups.map((g) => {
                    const range =
                      g.from === g.to
                        ? `Season ${String(g.from)}`
                        : `Seasons ${String(g.from)}–${String(g.to)}`;
                    return (
                      <div className="cell" key={`${String(g.from)}-${g.service}`}>
                        <div className="t">
                          {`${range}: ${g.name}${g.video ? ` · ${g.video}` : ''}`}
                        </div>
                      </div>
                    );
                  })}
                </div>
              </>
            ) : null}
          </section>
        </div>

        <div>
          <section aria-labelledby="su-match" data-match="" hidden={!service || Boolean(signInTag)}>
            <div className="sec">
              <h2 id="su-match">Match Series</h2>
            </div>
            <form ref={formRef} className="group" noValidate onSubmit={handleSearchSubmit}>
              <Field
                name="title"
                label="Series"
                value={title}
                onChange={(event) => {
                  handleTitleChange(event.target.value);
                }}
                error={searchError || undefined}
                placeholder="Title or URL"
                autoComplete="off"
                spellCheck={false}
                inputRef={titleInputRef}
                trail={
                  <button
                    className="btn sm"
                    type="submit"
                    aria-busy={searching ? 'true' : undefined}
                    aria-label={searching ? 'Searching' : undefined}
                  >
                    {searching ? <span className="spin" /> : 'Search'}
                  </button>
                }
              />
            </form>

            <div data-results="">
              {results !== null ? (
                results.length === 0 ? (
                  <p className="quiet">{`No Results for “${searchQuery}”`}</p>
                ) : (
                  resultTags.map((tag) => {
                    const hits = results.filter((r) => (r.display_service || service) === tag);
                    if (!hits.length) {
                      return null;
                    }
                    return (
                      <fieldset className="group" key={tag}>
                        {groupedResults ? (
                          <legend className="subh res-h">
                            <ServiceLogo tag={tag} decorative resolveServiceName={svc} />
                            <span>{svc(tag)}</span>
                          </legend>
                        ) : (
                          <legend className="sr">Results</legend>
                        )}
                        {hits.map((item) => {
                          const idx = results.indexOf(item);
                          const val = item.url || item.id || '';
                          return (
                            <label className="cell lead" key={idx}>
                              <input
                                className="tick"
                                type="radio"
                                name="pick"
                                value={val}
                                data-result={idx}
                                checked={pickedIndex === idx}
                                onChange={handlePickResultChange}
                              />
                              <div>
                                <div className="t">{item.title}</div>
                                <div className="s clamp2">
                                  {[item.label, item.description].filter(Boolean).join(' · ')}
                                </div>
                              </div>
                              <span />
                            </label>
                          );
                        })}
                      </fieldset>
                    );
                  })
                )
              ) : null}

              {!probe && checkable ? (
                <>
                  <div className="stack">
                    <button
                      className={`btn ${sources.length > 1 ? '' : 'primary '}block lg`}
                      type="button"
                      data-check=""
                      aria-busy={checking ? 'true' : undefined}
                      aria-label={checking ? 'Checking' : undefined}
                      onClick={handleCheck}
                    >
                      {checking ? <span className="spin" /> : 'Check Episodes'}
                    </button>
                  </div>
                  {checkError ? (
                    <p className="fnote bad">
                      <Icon name="alert" />
                      {checkError}
                    </p>
                  ) : null}
                </>
              ) : null}
            </div>
          </section>

          <RemoteAskBanner
            active={searching || checking}
            series={series}
            services={remoteAskServices}
            waitingLabel={checking ? 'Listing episodes' : 'Searching'}
          />

          <div data-review="">
            {canSave ? (
              <>
                {probe ? (
                  <section aria-labelledby="su-review">
                    <div className="sec">
                      <h2 id="su-review">Review Episodes</h2>
                    </div>
                    <div className="group">
                      <div className="cell">
                        <div>
                          {probe.titles.length > 0 ? (
                            <div className="t">{listed(probe.titles)}</div>
                          ) : (
                            <div className="status warn">
                              <Glyph tone="warn" icon="alert" />
                              No Episodes Found
                            </div>
                          )}
                          <div className="s">{probe.series ?? ''}</div>
                        </div>
                        {probe.titles.length > 0 ? (
                          <div className="trail">
                            <Glyph tone="ok" icon="check" />
                            <span className="sr">Found</span>
                          </div>
                        ) : null}
                      </div>
                    </div>

                    {pairs.length > 0 ? (
                      <>
                        <fieldset ref={numberingFieldsetRef} className="group" data-numbering="">
                          <legend className="subh">Numbering</legend>
                          <label className="cell lead">
                            <input
                              className="tick"
                              type="radio"
                              name="numbering"
                              value="suggested"
                              checked={numberingChoice === 'suggested'}
                              onChange={() => {
                                setNumberingChoice('suggested');
                                setNumberingError('');
                              }}
                            />
                            <div>
                              <div className="t">Use Suggested Numbering</div>
                              <div className="s">
                                {pairs.map(([a, b], idx) => (
                                  <Fragment key={a}>
                                    {idx > 0 ? <br /> : null}
                                    {`Sonarr season ${a} is season ${String(b)} on ${svc(service)}`}
                                  </Fragment>
                                ))}
                              </div>
                            </div>
                            <span />
                          </label>
                          <label className="cell lead">
                            <input
                              className="tick"
                              type="radio"
                              name="numbering"
                              value="original"
                              checked={numberingChoice === 'original'}
                              onChange={() => {
                                setNumberingChoice('original');
                                setNumberingError('');
                              }}
                            />
                            <div>
                              <div className="t">Keep Original Numbering</div>
                              <div className="s">
                                {numbering(
                                  {
                                    ...u,
                                    service,
                                    ...movedObj(service, title),
                                  },
                                  svc,
                                ) || 'Same as Sonarr'}
                              </div>
                            </div>
                            <span />
                          </label>
                          <label className="cell lead">
                            <input
                              className="tick"
                              type="radio"
                              name="numbering"
                              value="edit"
                              checked={numberingChoice === 'edit'}
                              onChange={() => {
                                setNumberingChoice('edit');
                                setNumberingError('');
                              }}
                            />
                            <div>
                              <div className="t">Edit Numbering</div>
                            </div>
                            <span />
                          </label>
                        </fieldset>
                        {numberingError ? (
                          <p className="fnote bad">
                            <Icon name="alert" />
                            {numberingError}
                          </p>
                        ) : null}

                        <div
                          ref={editGroupRef}
                          className="group"
                          data-edit=""
                          hidden={numberingChoice !== 'edit'}
                        >
                          <Field
                            name="season_map"
                            label="Season Map (sonarr: service)"
                            type="textarea"
                            value={mapText}
                            onChange={(event) => {
                              setMapText(event.target.value);
                              setMapError('');
                            }}
                          />
                        </div>
                        {mapError ? (
                          <p className="fnote bad">
                            <Icon name="alert" />
                            {mapError}
                          </p>
                        ) : null}
                      </>
                    ) : null}
                  </section>
                ) : null}

                <section aria-labelledby="su-start">
                  <div className="sec">
                    <h2 id="su-start">Start Managing</h2>
                  </div>
                  <div className="group" data-summary="">
                    {summaryRows.map(([k, v]) => (
                      <div className="cell" key={k}>
                        <div>
                          <div className="t">{k}</div>
                          <div className={k === 'Series' ? 's ell' : 's'}>{v}</div>
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="stack">
                    <button
                      ref={saveBtnRef}
                      className="btn primary block lg"
                      type="button"
                      data-save=""
                      aria-busy={saving ? 'true' : undefined}
                      aria-label={saving ? 'Saving' : undefined}
                      onClick={handleSave}
                    >
                      {saving ? <span className="spin" /> : u ? 'Save' : 'Start Managing'}
                    </button>
                  </div>
                  {saveError ? (
                    <p className="fnote bad">
                      <Icon name="alert" />
                      {saveError}
                    </p>
                  ) : null}
                </section>
              </>
            ) : null}
          </div>
        </div>
      </div>

      <Sheet
        open={pickerOpen}
        title="Service"
        onClose={() => {
          setPickerOpen(false);
        }}
      >
        {sortedServices.length > 0 || !state.downloader_error ? (
          <div className="group">
            {sortedServices.map((tag) => (
              <button
                key={tag}
                className="cell"
                type="button"
                aria-pressed={tag === service}
                value={tag}
                onClick={() => {
                  handleSelectService(tag);
                }}
              >
                <span>{svc(tag)}</span>
                <span className="trail">{tag === service ? <Icon name="check" /> : null}</span>
              </button>
            ))}
          </div>
        ) : (
          <p className="fnote bad">
            <Icon name="alert" />
            {state.downloader_error}
          </p>
        )}
      </Sheet>
    </>
  );
}
