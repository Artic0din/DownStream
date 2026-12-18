import { useCallback, useEffect, useRef, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import { ServiceLogo, buildSignInHref, qualityName } from '../../ui/AvailabilityParts';
import { ConfirmDialog, say } from '../../ui/index';
import { SeriesMatchPanel } from './SeriesMatchPanel';
import { listingLabel, savedListings, sameListing } from './listingEdits';
import { held, isManaged, numbering, orderName, seasonRange } from './seriesHelpers';
import type { AppStateData, AvailabilityServiceRow, SeriesConfigEntry, SeriesItem } from './types';
import type { QualityTrackerHandle } from './useQualityTracker';

export function seasonLines(row: AvailabilityServiceRow) {
  const lines: { seasons: number[]; label: string; verified: Record<string, string> }[] = [];
  for (const [key, season] of Object.entries(row.seasons ?? {})) {
    const n = Number(key);
    if (!season || !Number.isInteger(n) || n < 1) continue;
    const verified = season.verified ?? {};
    const mixed = new Set(Object.values(verified)).size > 1;
    const sample = qualityName(season.quality?.video);
    const label = mixed
      ? 'Mixed Quality'
      : season.quality_stale
        ? 'Check incomplete'
        : sample
          ? sample + ' (estimate)'
          : 'Quality unknown';
    const last = lines.at(-1);
    if (sample && !mixed && last?.label === label && last.seasons.at(-1) === n - 1) {
      last.seasons.push(n);
      Object.assign(last.verified, verified);
    } else {
      lines.push({ seasons: [n], label, verified: { ...verified } });
    }
  }
  return lines;
}

const states: Record<string, string> = {
  needs_confirmation: 'Needs Confirmation',
  excluded: 'Excluded',
  check_incomplete: 'Check incomplete',
  denied: 'Access denied',
  payment_required: 'Payment required',
  unavailable: 'Unavailable',
};

interface Props {
  state: AppStateData;
  config: SeriesConfigEntry | undefined;
  series: SeriesItem;
  tracker: QualityTrackerHandle;
  focusServices: boolean;
  onSaved: () => void;
  onSavedForRecheck: (tvdbId: number) => void;
}

export function AvailableServices({
  state,
  series,
  config,
  tracker,
  focusServices,
  onSaved,
  onSavedForRecheck,
}: Props) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  const [confirm, setConfirm] = useState<'stop' | 'numbering' | null>(null);
  const [editing, setEditing] = useState<AvailabilityServiceRow | null>(null);
  const closeEditor = useCallback(() => {
    setEditing(null);
  }, []);
  const managed = isManaged(config);
  const isHeld = held(state, series, config);
  const order = orderName(series, series.order);
  const saved = savedListings(config);
  const rows = (tracker.availability?.services ?? []).filter(
    (row) => row.status !== 'not_found' || row.configured || row.candidates?.length,
  );
  // A refresh failure must not make saved corrections impossible to inspect or remove.
  for (const item of saved) {
    if (!rows.some((row) => sameListing(item, row))) {
      const catalog = item.service_options?.['--catalog'];
      rows.push({
        service: item.service,
        url: item.title,
        configured: true,
        status: 'saved',
        ...(typeof catalog === 'string' ? { catalog } : {}),
      });
    }
  }

  useEffect(() => {
    if (!focusServices) return;
    const frame = requestAnimationFrame(() => {
      const draft = runtime.drafts.getSetupDraft(series.tvdbId);
      if (draft) {
        setEditing((open) =>
          open ?? {
            service: draft.service,
            status: 'draft',
            ...(draft.catalog ? { catalog: draft.catalog } : {}),
            ...(draft.url ? { url: draft.url } : {}),
          },
        );
        return;
      }
      heading.current?.focus({ preventScroll: true });
      heading.current?.scrollIntoView({ block: 'start' });
    });
    return () => {
      cancelAnimationFrame(frame);
    };
  }, [focusServices, runtime.drafts, series.tvdbId]);

  const priority = tracker.availability?.priority ?? [];
  const rank = (tag: string) => (priority.includes(tag) ? priority.indexOf(tag) : priority.length);
  const services = [...new Set(rows.map((r) => r.service))].sort(
    (a, b) => rank(a) - rank(b) || a.localeCompare(b),
  );

  async function save(edits: Record<string, unknown>, announcement: string) {
    setSaving(true);
    setError('');
    try {
      await runtime.saveConfig(state.config, 'series:' + String(series.tvdbId), edits);
      say(announcement);
      onSaved();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not save this change');
    } finally {
      setSaving(false);
    }
  }

  return (
    <section aria-labelledby="available-services" className="series-services">
      <div className="sec">
        <h2 id="available-services" tabIndex={-1} ref={heading}>
          Available Services
        </h2>
        <button
          className="btn sm"
          type="button"
          disabled={tracker.refreshing}
          onClick={() => {
            tracker.refresh('?refresh=1');
          }}
        >
          Refresh
        </button>
        <button
          className={managed ? 'btn sm' : 'btn sm primary'}
          type="button"
          disabled={saving}
          onClick={() => {
            if (managed) setConfirm('stop');
            else void save({ managed: true }, `Managing ${series.title}`);
          }}
        >
          {managed ? 'Stop Managing' : 'Start Managing'}
        </button>
      </div>
      {isHeld && (
        <div className="match-banner warn" data-match-banner="">
          <div className="match-banner-copy">
            <b>New episodes held</b>
            <small>{`Sonarr changed from ${orderName(series, config?.sonarr_order)} to ${order}.`}</small>
            {saved
              .map((item) => numbering(item, svc))
              .filter(Boolean)
              .map((summary, index) => (
                <small key={index}>{summary}</small>
              ))}
          </div>
          <button
            className="btn sm primary"
            type="button"
            disabled={saving}
            onClick={() => {
              setConfirm('numbering');
            }}
          >
            Check numbering
          </button>
        </div>
      )}
      {confirm && (
        <ConfirmDialog
          open
          danger={confirm === 'stop'}
          title={confirm === 'stop' ? `Stop Managing ${series.title}?` : 'Keep saved numbering?'}
          text={
            confirm === 'stop'
              ? 'Automatic downloads will stop. Saved matches, settings and existing episodes will stay.'
              : `Apply the saved numbering to ${order} on all listings and resume downloads?`
          }
          action={confirm === 'stop' ? 'Stop Managing' : 'Keep and resume'}
          onResolve={(accepted) => {
            setConfirm(null);
            if (!accepted) return;
            if (confirm === 'stop')
              void save({ managed: false }, `Stopped managing ${series.title}`);
            else void save({ sonarr_order: series.order || 'official' }, 'Numbering confirmed');
          }}
        />
      )}
      {managed && editing && config && (
        <SeriesMatchPanel
          row={editing}
          state={state}
          series={series}
          config={config}
          onClose={closeEditor}
          onSavedForRecheck={onSavedForRecheck}
          onConfigUpdated={onSaved}
        />
      )}
      {state.downloader_error && !state.services?.length && (
        <p role="alert" className="fnote bad">
          {state.downloader_error}
        </p>
      )}
      {tracker.refreshing && <p role="status">Checking configured services</p>}
      {(error || tracker.error) && (
        <p className="fnote bad" role="alert">
          {error || tracker.error}
          {tracker.error && (
            <button
              className="btn sm"
              type="button"
              onClick={() => {
                tracker.refresh();
              }}
            >
              Try Again
            </button>
          )}
        </p>
      )}
      {!tracker.refreshing && !tracker.error && !services.length && (
        <p>No matching services found</p>
      )}
      <div className="group">
        {services.map((tag) => (
          <section key={tag} className="series-service" aria-label={svc(tag)}>
            <div className="series-service-head">
              <ServiceLogo tag={tag} resolveServiceName={svc} decorative />
              <h3>{svc(tag)}</h3>
              <button
                className="btn sm"
                type="button"
                disabled={tracker.refreshing}
                aria-label={'Refresh ' + svc(tag)}
                onClick={() => {
                  tracker.refresh('?refresh=1&service=' + encodeURIComponent(tag));
                }}
              >
                Refresh
              </button>
            </div>
            {rows
              .filter((r) => r.service === tag)
              .map((row) => {
                const item = saved.find((s) => sameListing(s, row));
                const label = listingLabel(row);
                const summary = item && numbering(item, svc);
                const statesSeen = new Set(
                  Object.values(row.seasons ?? {}).flatMap((s) => Object.values(s?.access ?? {})),
                );
                return (
                  <div
                    className="series-listing"
                    key={row.listing_id ?? JSON.stringify([tag, row.catalog, row.url])}
                  >
                    {label && <strong>{label}</strong>}
                    {row.url &&
                      (row.status === 'saved' ||
                        rows.filter((r) => r.service === tag).length > 1) && (
                        <small>{row.url}</small>
                      )}
                    {states[row.eligibility ?? ''] && <p>{states[row.eligibility ?? '']}</p>}
                    {row.error && <p className="fnote bad">{row.error}</p>}
                    {row.status === 'needs_auth' && (
                      <a
                        className="btn sm"
                        href={buildSignInHref(tag, '#/series/' + String(series.tvdbId))}
                      >
                        Sign in
                      </a>
                    )}
                    {seasonLines(row).map((line) => {
                      const text = seasonRange(line.seasons) + ' · ' + line.label;
                      return Object.keys(line.verified).length ? (
                        <details key={text}>
                          <summary>{text}</summary>
                          {Object.entries(line.verified)
                            .sort()
                            .map(([code, video]) => (
                              <div key={code}>
                                {code} · {qualityName(video)}
                              </div>
                            ))}
                        </details>
                      ) : (
                        <div key={text}>{text}</div>
                      );
                    })}
                    {[...statesSeen]
                      .filter((s) => s !== row.eligibility && states[s])
                      .map((s) => (
                        <small key={s}>{states[s]}</small>
                      ))}
                    {summary && !isHeld && <small>Saved numbering · {summary}</small>}
                    {managed && (
                      <button
                        type="button"
                        className="btn sm"
                        disabled={saving}
                        aria-description={[svc(tag), label, row.url].filter(Boolean).join(' · ')}
                        onClick={() => {
                          setEditing(row);
                        }}
                      >
                        {item ? 'Edit match and numbering' : 'Confirm or correct match'}
                      </button>
                    )}
                  </div>
                );
              })}
          </section>
        ))}
      </div>
    </section>
  );
}
