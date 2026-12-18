import { useState, type SubmitEvent } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import { ServiceLogo, buildSignInHref, qualityName } from '../../ui/AvailabilityParts';
import { fmtKV, parseKV, pickSrc, seasonRange } from './seriesHelpers';
import type {
  AppStateData,
  AvailabilityServiceRow,
  SeriesConfigEntry,
  SeriesItem,
  SeriesSourceEntry,
} from './types';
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

function savedListings(config: SeriesConfigEntry | undefined): SeriesSourceEntry[] {
  if (config?.sources?.length) return config.sources;
  const entries: SeriesSourceEntry[] = [];
  if (config?.service && config.title) {
    const entry = pickSrc(config);
    delete entry.ladder;
    delete entry.options;
    entries.push(entry);
  }
  if (config?.fallback?.service && config.fallback.title) {
    entries.push({
      ...config.fallback,
      service: config.fallback.service,
      title: config.fallback.title,
    });
  }
  return entries;
}

function sameListing(item: SeriesSourceEntry, row: AvailabilityServiceRow) {
  const catalog =
    item.service_options?.['--catalog'] ?? (item.service === 'ATVP' ? 'subscription' : '');
  const rowCatalog = row.catalog ?? (row.service === 'ATVP' ? 'subscription' : '');
  return item.service === row.service && item.title === row.url && catalog === rowCatalog;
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
  onSaved: () => void;
}

export function AvailableServices({ state, series, config, tracker, onSaved }: Props) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const managed = config?.managed ?? Boolean(config?.service || config?.sources?.length);
  const saved = savedListings(config);
  const rows = tracker.availability?.services ?? [];
  const priority = tracker.availability?.priority ?? [];
  const rank = (tag: string) => (priority.includes(tag) ? priority.indexOf(tag) : priority.length);
  const services = [
    ...new Set(
      rows
        .filter((r) => r.status !== 'not_found' || r.configured || r.candidates?.length)
        .map((r) => r.service),
    ),
  ].sort((a, b) => rank(a) - rank(b) || a.localeCompare(b));

  async function save(edits: Record<string, unknown>) {
    setSaving(true);
    setError('');
    try {
      await runtime.saveConfig(state.config, 'series:' + String(series.tvdbId), edits);
      onSaved();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Could not save this change');
    } finally {
      setSaving(false);
    }
  }

  function saveListings(items: SeriesSourceEntry[]) {
    const primary = items[0];
    void save({
      managed: true,
      sources: items,
      service: primary?.service ?? '',
      title: primary?.title ?? '',
      fallback: null,
      service_options: primary?.service_options ?? {},
      season_map: {},
      episode_map: {},
      season_pages: {},
      episode_offset: 0,
      season_offset: 0,
      sonarr_order: series.order || 'official',
    });
  }

  function correct(
    event: SubmitEvent<HTMLFormElement>,
    row: AvailabilityServiceRow,
    index: number,
  ) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const value = (name: string) => {
      const val = fields.get(name);
      return typeof val === 'string' ? val.trim() : '';
    };
    const title = value('title');
    if (!title) return;
    const same = title === row.url;
    const item = saved[index];
    const next: SeriesSourceEntry = {
      ...(same ? item : {}),
      service: row.service,
      title,
      service_options: {
        ...item?.service_options,
        ...(row.catalog ? { '--catalog': row.catalog } : {}),
      },
    };
    if (same || !item) {
      for (const key of ['season_map', 'episode_map'] as const) {
        const parsed = parseKV(value(key));
        if (
          Object.keys(parsed).length !==
          value(key)
            .split('\n')
            .filter((l) => l.trim()).length
        ) {
          setError('Enter one distinct mapping per line.');
          return;
        }
        next[key] = parsed;
      }
    }
    const items = [...saved];
    items[index < 0 ? items.length : index] = next;
    saveListings(items);
  }

  return (
    <section aria-labelledby="available-services" className="series-services">
      <div className="sec">
        <h2 id="available-services">Available Services</h2>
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
        {!managed && (
          <button
            className="btn sm primary"
            type="button"
            disabled={saving}
            onClick={() => void save({ managed: true })}
          >
            Start Managing
          </button>
        )}
      </div>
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
                const index = saved.findIndex((s) => sameListing(s, row));
                const item = saved[index];
                const label =
                  row.catalog === 'itunes'
                    ? 'iTunes'
                    : row.catalog === 'subscription'
                      ? 'Subscription'
                      : row.label;
                const statesSeen = new Set(
                  Object.values(row.seasons ?? {}).flatMap((s) => Object.values(s?.access ?? {})),
                );
                return (
                  <div className="series-listing" key={row.listing_id ?? row.catalog ?? tag}>
                    {label && <strong>{label}</strong>}
                    {row.url && rows.filter((r) => r.service === tag).length > 1 && (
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
                    {managed && (
                      <details>
                        <summary>
                          {item ? 'Edit match and numbering' : 'Confirm or correct match'}
                        </summary>
                        <form
                          onSubmit={(event) => {
                            correct(event, row, index);
                          }}
                        >
                          <label>
                            Listing URL or ID
                            <input
                              required
                              name="title"
                              defaultValue={row.url ?? ''}
                              list={row.listing_id ?? 'candidates-' + tag}
                            />
                          </label>
                          <datalist id={row.listing_id ?? 'candidates-' + tag}>
                            {row.candidates?.map((c) => (
                              <option key={c.url || c.id} value={c.url || c.id}>
                                {c.title} {c.label}
                              </option>
                            ))}
                          </datalist>
                          <label>
                            Season map
                            <textarea
                              name="season_map"
                              placeholder="1: 2"
                              defaultValue={fmtKV(item?.season_map)}
                            />
                          </label>
                          <label>
                            Episode map
                            <textarea
                              name="episode_map"
                              placeholder="S01E01: S02E03"
                              defaultValue={fmtKV(item?.episode_map)}
                            />
                          </label>
                          <button className="btn sm" disabled={saving} type="submit">
                            Save match
                          </button>
                          {item && (
                            <button
                              className="btn sm"
                              disabled={saving}
                              type="button"
                              onClick={() => {
                                saveListings(saved.filter((_, i) => i !== index));
                              }}
                            >
                              Forget match
                            </button>
                          )}
                        </form>
                      </details>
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
