import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useAppRuntime, useAppState, useSetupDrafts } from '../../app/index';
import { buildSignInHref } from '../../ui/AvailabilityParts';
import { SafeImage, ServiceLogo, plural, posterHue, say, seat, unseatFrom } from '../../ui/index';
import { RemoteAskBanner } from './RemoteAskBanner';
import { listingEdits, listingLabel, sameListing, savedListings } from './listingEdits';
import { fmtKV, held, home, listed, orderName, parseKV } from './seriesHelpers';
import type {
  AppConfigSnapshot,
  AppStateData,
  ProbeResult,
  SearchResultItem,
  SeriesConfigEntry,
  AvailabilityServiceRow,
  SeriesSourceEntry,
  SeriesItem,
} from './types';

type PanelMode = 'edit' | 'confirm-save' | 'confirm-discard' | 'confirm-forget';

interface SeriesMatchPanelProps {
  row: AvailabilityServiceRow;
  state: AppStateData;
  series: SeriesItem;
  config: SeriesConfigEntry;
  onClose: () => void;
  onSavedForRecheck: (tvdbId: number) => void;
  onConfigUpdated: () => void;
}

function numberingFields(item?: SeriesSourceEntry) {
  return {
    season_map: fmtKV(item?.season_map),
    episode_map: fmtKV(item?.episode_map),
    season_offset: String(item?.season_offset ?? 0),
    season_offset_from: String(item?.season_offset_from ?? 1),
    episode_offset: String(item?.episode_offset ?? 0),
    programmes: Boolean(item?.programmes),
    programme_map: fmtKV(item?.programme_map),
    season_pages: Object.entries(item?.season_pages ?? {})
      .map(([key, page]) => `${key}: ${page.service ? page.service + '|' : ''}${page.url ?? ''}`)
      .join('\n'),
  };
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

export function SeriesMatchPanel({
  row,
  state,
  series,
  config,
  onClose,
  onSavedForRecheck,
  onConfigUpdated,
}: SeriesMatchPanelProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const drafts = useSetupDrafts();
  const [base] = useState(() => ({ config, snapshot: state.config }));
  const item = savedListings(base.config).find((entry) => sameListing(entry, row));
  const serviceName = [svc(row.service), listingLabel(row)].filter(Boolean).join(' · ');
  const catalog = row.catalog || (row.display_service === 'ITUNES' ? 'itunes' : '');
  const initialTitle = row.url || (row.candidates?.length ? '' : series.title);
  const [restored] = useState(() =>
    row.status === 'draft' ? drafts.getSetupDraft(series.tvdbId) : null,
  );
  useEffect(() => {
    if (restored) drafts.takeSetupDraft(series.tvdbId);
  }, [drafts, restored, series.tvdbId]);

  const [draft, setDraft] = useState(() => ({
    title: restored?.title ?? initialTitle,
    ...numberingFields(item),
    ...restored?.numbering,
  }));
  const samePage = draft.title.trim() === initialTitle;
  const dirty =
    JSON.stringify(draft) !== JSON.stringify({ title: initialTitle, ...numberingFields(item) });
  const [mode, setMode] = useState<PanelMode>('edit');
  const [replacement, setReplacement] = useState<SeriesSourceEntry | null>(null);
  const [probe, setProbe] = useState<ProbeResult | null>(null);
  const where = home(state, series);
  const serviceOptions = {
    ...item?.service_options,
    ...(catalog ? { '--catalog': catalog } : {}),
  };
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const alertRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLElement | null>(
    typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null,
  );
  const mountedRef = useRef(true);
  const opSeqRef = useRef(0);

  const [searching, setSearching] = useState(false);
  const [searchResults, setSearchResults] = useState<SearchResultItem[] | null>(null);
  const [searchError, setSearchError] = useState('');
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState('');
  const [validationError, setValidationError] = useState<{
    field: keyof typeof draft;
    message: string;
  } | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState('');

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      opSeqRef.current += 1;
    };
  }, []);

  const isHeld = held(state, series, config);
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
    const target = triggerRef.current;
    if (target?.isConnected) {
      queueMicrotask(() => {
        if (target.isConnected) {
          target.focus({ preventScroll: true });
        }
      });
    }
  }, [onClose]);

  const requestClose = useCallback(() => {
    if (savingRef.current) {
      return;
    }
    if (modeRef.current === 'confirm-save' || modeRef.current === 'confirm-forget') {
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

  useLayoutEffect(() => {
    if (mode !== 'edit') {
      dialogRef.current?.querySelector<HTMLElement>('h3')?.focus();
    }
  }, [mode]);

  useEffect(() => {
    if (validationError) {
      const input = dialogRef.current?.querySelector<HTMLElement>('[aria-invalid="true"]');
      const group = input?.closest('details');
      if (group) group.open = true;
      input?.focus();
      if (typeof input?.scrollIntoView === 'function') input.scrollIntoView({ block: 'center' });
      return;
    }
    const el = alertRef.current;
    if ((saveError || checkError || searchError) && el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ block: 'nearest' });
    }
  }, [validationError, saveError, checkError, searchError]);

  const needsSignIn = Boolean(state.authentication?.[row.service]?.needs_user_action);
  const busy = !draft.title.trim() || needsSignIn || searching || checking;

  const dropPendingOps = useCallback(() => {
    opSeqRef.current += 1;
    setSearching(false);
    setChecking(false);
    setSearchError('');
    setCheckError('');
    setSaveError('');
    setValidationError(null);
  }, []);

  const changeTitle = (title: string) => {
    dropPendingOps();
    setProbe(null);
    setDraft({ title, ...numberingFields(title.trim() === initialTitle ? item : undefined) });
  };

  const handleSignInClick = () => {
    const { title, ...numbering } = draft;
    drafts.setSetupDraft(series.tvdbId, {
      service: row.service,
      title,
      numbering,
      ...(row.url ? { url: row.url } : {}),
      ...(catalog ? { catalog } : {}),
    });
    const href = buildSignInHref(row.service, `#/series/${String(series.tvdbId)}/setup`);
    if (typeof window !== 'undefined') {
      window.location.hash = href.slice(1);
    }
  };

  const handleSearch = () => {
    if (busy) {
      return;
    }
    const myOp = ++opSeqRef.current;
    setSearching(true);
    setSearchError('');
    setCheckError('');
    void runtime.http
      .request<{ results: SearchResultItem[] }>('/api/series/search', {
        method: 'POST',
        body: {
          show: { service: row.service, service_options: serviceOptions },
          query: draft.title.trim(),
        },
      })
      .then(
        (answer) => {
          if (!mountedRef.current || myOp !== opSeqRef.current) {
            return;
          }
          setSearching(false);
          const results = answer.results.filter(
            (hit) =>
              row.service !== 'ATVP' ||
              (hit.display_service === 'ITUNES') === (catalog === 'itunes'),
          );
          setSearchResults(results);
          setProbe(null);
          say(plural(results.length, 'result', 'results'));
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
    if (busy) {
      return;
    }
    const listing = readListing();
    if (!listing) return;
    const myOp = ++opSeqRef.current;
    setChecking(true);
    setSearchError('');
    setCheckError('');
    setValidationError(null);

    const show = { ...listing, options: { ...base.config.options, ...listing.options } };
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

  const suggestions = useMemo(() => {
    const listedSeasons = new Set(
      (probe?.titles ?? []).map(
        (episode) => episode.page ?? Number(episode.key?.match(/^S(\d+)/)?.[1]),
      ),
    );
    return Object.fromEntries(
      Object.entries(probe?.season_map ?? {}).filter(([, target]) =>
        listedSeasons.has(Number(target)),
      ),
    );
  }, [probe]);

  function readListing(): SeriesSourceEntry | undefined {
    const title = draft.title.trim();
    if (!title) {
      setValidationError({ field: 'title', message: 'Enter the listing URL or ID.' });
      return;
    }
    for (const key of ['season_map', 'episode_map', 'season_pages', 'programme_map'] as const) {
      const text = draft[key];
      const parsed = parseKV(text);
      if (
        Object.keys(parsed).length !== text.split('\n').filter((line) => line.trim()).length ||
        Object.values(parsed).some((val) => !val)
      ) {
        setValidationError({ field: key, message: 'Enter one distinct mapping per line.' });
        return;
      }
      if (
        key === 'episode_map' &&
        Object.entries(parsed).some(
          ([a, b]) => !/^S\d+E\d+$/i.test(a) || !/^S\d+E\d+(?:\.\d+)?$/i.test(b),
        )
      ) {
        setValidationError({ field: key, message: 'Use episode codes such as S01E01 = S02E03.' });
        return;
      }
      if (
        key === 'season_map' &&
        Object.entries(parsed).some(([a, b]) => !/^\d+$/.test(a) || !/^\d+$/.test(b))
      ) {
        setValidationError({ field: key, message: 'Enter whole season numbers.' });
        return;
      }
    }
    for (const key of ['season_offset', 'season_offset_from', 'episode_offset'] as const) {
      if (
        !Number.isInteger(Number(draft[key])) ||
        (key === 'season_offset_from' && Number(draft[key]) < 1)
      ) {
        setValidationError({
          field: key,
          message:
            key === 'season_offset_from'
              ? 'Enter a starting season of 1 or more.'
              : 'Enter a whole number.',
        });
        return;
      }
    }
    const season_pages = Object.fromEntries(
      Object.entries(parseKV(draft.season_pages)).map(([key, value]) => {
        const [first = '', url] = value.split('|').map((v) => v.trim());
        const season = samePage ? item?.season_pages?.[key]?.season : undefined;
        return [
          key,
          {
            ...(season ? { season } : {}),
            ...(url ? { service: first, url } : { url: value }),
          },
        ];
      }),
    );
    return {
      ...item,
      service: row.service,
      title,
      service_options: serviceOptions,
      season_map: parseKV(draft.season_map),
      episode_map: parseKV(draft.episode_map),
      season_offset: Number(draft.season_offset),
      season_offset_from: Number(draft.season_offset_from),
      episode_offset: Number(draft.episode_offset),
      programmes: draft.programmes,
      programme_map: parseKV(draft.programme_map),
      season_pages,
    };
  }

  const handleReviewChanges = () => {
    const listing = readListing();
    if (!listing) return;
    setReplacement(listing);
    setValidationError(null);
    setSaveError('');
    setMode('confirm-save');
  };

  const save = async () => {
    if (saving) return;
    setSaving(true);
    setSaveError('');
    try {
      const next = mode === 'confirm-forget' ? null : replacement;
      const edits = listingEdits(base.config, row, next, series.order || 'official');
      await runtime.saveConfig<AppConfigSnapshot>(
        base.snapshot,
        `series:${String(series.tvdbId)}`,
        edits,
      );
      if (!mountedRef.current) return;
      say(next ? 'Match saved' : 'Match forgotten');
      if (next) onSavedForRecheck(series.tvdbId);
      onConfigUpdated();
      finishClose();
    } catch (caught) {
      if (!mountedRef.current) return;
      setSaving(false);
      const message = caught instanceof Error ? caught.message : String(caught);
      setSaveError(message);
      say(message);
    }
  };

  const validationProps = (key: keyof typeof draft) =>
    validationError?.field === key
      ? { 'aria-invalid': true, 'aria-describedby': 'match-validation-error' }
      : {};
  const field = (
    key: Exclude<keyof typeof draft, 'title' | 'programmes'>,
    label: string,
    placeholder?: string,
  ) => {
    const props = {
      ...validationProps(key),
      name: key,
      value: draft[key],
      onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
        setValidationError(null);
        setDraft({ ...draft, [key]: event.target.value });
      },
    };
    return (
      <label className="m31-field">
        <span>{label}</span>
        {placeholder ? (
          <textarea {...props} placeholder={placeholder} />
        ) : (
          <input {...props} type="number" min={key === 'season_offset_from' ? 1 : undefined} />
        )}
      </label>
    );
  };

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
              {serviceName}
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
            <div className="m31-card">
              <div className="m31-line">
                <ServiceLogo tag={row.service} resolveServiceName={svc} decorative />
                <h3>Listing URL or ID</h3>
              </div>
              {needsSignIn ? (
                <div className="m31-line m31-mt-12">
                  <small className="m31-line-grow">
                    {`${svc(row.service)} requires sign-in before checking matches.`}
                  </small>
                  <button
                    className="btn sm warn-pill"
                    type="button"
                    data-match-signin={row.service}
                    onClick={handleSignInClick}
                  >
                    Sign in
                  </button>
                </div>
              ) : null}

              <div className="m31-search-row">
                <input
                  type="text"
                  aria-label="Listing URL or ID"
                  {...validationProps('title')}
                  list="listing-candidates"
                  placeholder={series.title}
                  value={draft.title}
                  onChange={(event) => {
                    changeTitle(event.target.value);
                    setSearchResults(null);
                  }}
                />
                <button
                  className="btn sm"
                  type="button"
                  data-match-search=""
                  disabled={busy}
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
                  <div className="m31-results">
                    {searchResults.map((item, idx) => {
                      const targetVal = item.url || item.id || item.title;
                      const selected = draft.title.trim() === targetVal;
                      return (
                        <button
                          key={`${item.id ?? item.title}-${String(idx)}`}
                          className="m31-result-btn"
                          type="button"
                          aria-pressed={selected}
                          onClick={() => {
                            changeTitle(targetVal);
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

              <datalist id="listing-candidates">
                {row.candidates?.map((candidate) => (
                  <option key={candidate.url || candidate.id} value={candidate.url || candidate.id}>
                    {candidate.title} {candidate.label}
                  </option>
                ))}
              </datalist>
              <RemoteAskBanner
                active={checking}
                series={series}
                services={[row.service]}
                waitingLabel="Checking match"
              />

              <div className="m31-line m31-mt-14">
                <button
                  className="btn sm"
                  type="button"
                  data-match-check=""
                  disabled={busy}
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
              <h3>Numbering</h3>
              <small>{`Sonarr · ${orderName(series, series.order)}`}</small>
              {field('season_map', 'Season map', '1: 2')}
              {Object.keys(suggestions).length > 0 && (
                <div className="m31-line m31-mt-12">
                  <button
                    type="button"
                    className="btn sm"
                    data-match-suggest=""
                    onClick={() => {
                      setValidationError(null);
                      setDraft({
                        ...draft,
                        season_map: fmtKV({ ...parseKV(draft.season_map), ...suggestions }),
                      });
                    }}
                  >
                    Use suggested
                  </button>
                  <small>
                    {Object.entries(suggestions)
                      .map(([a, b]) => `S${a} → S${String(b)}`)
                      .join(' · ')}
                  </small>
                </div>
              )}
              {field('episode_map', 'Episode map', 'S01E01: S02E03')}
              <details className="m31-mt-12">
                <summary>Advanced numbering</summary>
                {field('season_offset', 'Season offset')}
                {field('season_offset_from', 'Season offset from')}
                {field('episode_offset', 'Episode offset')}
                {field('season_pages', 'Season pages', '2: service|url')}
                <label className="m31-field">
                  <input
                    type="checkbox"
                    checked={draft.programmes}
                    onChange={(event) => {
                      setDraft({ ...draft, programmes: event.target.checked });
                    }}
                  />
                  Each episode is a separate programme
                </label>
                {field('programme_map', 'Programme map', 'S01E01: url')}
              </details>
            </div>
            {validationError ? (
              <div role="alert" id="match-validation-error">
                {validationError.message}
              </div>
            ) : null}

            <footer className="m31-footer">
              {item && (
                <button
                  type="button"
                  className="btn sm danger"
                  onClick={() => {
                    setMode('confirm-forget');
                  }}
                >
                  Forget match
                </button>
              )}
              <button
                className="btn sm primary"
                type="button"
                data-match-review=""
                disabled={searching || checking}
                onClick={handleReviewChanges}
              >
                Review changes
              </button>
            </footer>
          </>
        ) : mode === 'confirm-save' || mode === 'confirm-forget' ? (
          <>
            <div className="m31-card">
              <h3 tabIndex={-1}>
                {mode === 'confirm-save' ? 'Save this match?' : 'Forget this match?'}
              </h3>
              <p>{mode === 'confirm-save' ? draft.title.trim() : item?.title}</p>
              {mode === 'confirm-save' && (
                <>
                  {draft.season_map && <small>Season map · {draft.season_map}</small>}
                  {draft.episode_map && <small>Episode map · {draft.episode_map}</small>}
                  {item && !samePage && <small>The old listing’s numbering will be removed.</small>}
                </>
              )}
              {isHeld && <p>Check numbering in Available Services to resume downloads.</p>}
              {saveError && (
                <div role="alert" ref={alertRef}>
                  {saveError}
                </div>
              )}
            </div>
            <footer className="m31-footer">
              <button className="btn sm" type="button" disabled={saving} onClick={requestClose}>
                Cancel
              </button>
              <button
                type="button"
                className={mode === 'confirm-save' ? 'btn sm primary' : 'btn sm danger'}
                data-match-confirm-save=""
                disabled={saving}
                aria-busy={saving || undefined}
                onClick={() => {
                  void save();
                }}
              >
                {mode === 'confirm-save' ? 'Save match' : 'Forget match'}
              </button>
            </footer>
          </>
        ) : (
          <>
            <div className="m31-card">
              <h3 tabIndex={-1}>Discard unsaved changes?</h3>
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
