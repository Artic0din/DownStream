import { useCallback, useEffect, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  EmptyState,
  FailedScreen,
  Icon,
  Skeleton,
  day,
  when,
} from '../../ui/index';

interface StatsMonth {
  downloaded: number;
  failed: number;
  kept: number;
  success?: number | null;
  average?: number | null;
}

interface StatsWeek {
  start: string;
  downloaded: number;
  failed: number;
  kept: number;
}

interface StatsServiceRow {
  service: string;
  success?: number | null;
  downloaded: number;
  failed: number;
  kept: number;
  average?: number | null;
  last_success?: string | null;
}

interface StatsPayload {
  since: string | null;
  month: StatsMonth;
  weeks: StatsWeek[];
  services: StatsServiceRow[];
}

function formatDuration(s: number | null | undefined): string {
  if (s == null) {
    return '—';
  }
  if (s < 60) {
    return `${String(s)} s`;
  }
  return `${String(Math.floor(s / 60))} min ${String(s % 60).padStart(2, '0')} s`;
}

function formatMonday(w: StatsWeek): string {
  return day(`${w.start}T12:00:00Z`, { timeZone: 'UTC', day: 'numeric', month: 'short' });
}

interface ShareSegment {
  cls: 'ok' | 'bad' | 'warn';
  x: string;
  width: string;
}

function computeShareSegments(w: StatsWeek, most: number): ShareSegment[] {
  const rawParts: Array<readonly ['ok' | 'bad' | 'warn', number]> = [
    ['ok', w.downloaded || 0],
    ['bad', w.failed || 0],
    ['warn', w.kept || 0],
  ];
  const parts = rawParts.filter(([, v]) => Number.isFinite(v) && v > 0);
  const peak = most || 0;
  if (peak <= 0 || parts.length === 0) {
    return [];
  }
  const gap = 2;
  const minW = 3;
  const total = parts.reduce((sum, [, v]) => sum + v, 0);
  const barW = Math.min(
    200,
    Math.max(parts.length * minW + gap * (parts.length - 1), (200 * total) / peak),
  );
  const avail = Math.max(parts.length * minW, barW - gap * (parts.length - 1));
  const widths = parts.map(() => 0);
  const fixed = parts.map(() => false);

  for (let pass = 0; pass < parts.length; pass += 1) {
    const used = widths.reduce((sum, width, idx) => sum + (fixed[idx] ? width : 0), 0);
    const remV = parts.reduce((sum, [, v], idx) => sum + (fixed[idx] ? 0 : v), 0);
    if (!remV) {
      break;
    }
    let clamped = false;
    for (let idx = 0; idx < parts.length; idx += 1) {
      if (fixed[idx]) {
        continue;
      }
      const part = parts[idx];
      if (!part) {
        continue;
      }
      const width = (Math.max(0, avail - used) * part[1]) / remV;
      if (width < minW) {
        widths[idx] = minW;
        fixed[idx] = true;
        clamped = true;
      } else {
        widths[idx] = width;
      }
    }
    if (!clamped) {
      break;
    }
  }

  let x = 0;
  return parts.map(([cls], idx) => {
    const width = widths[idx] ?? 0;
    const segment: ShareSegment = {
      cls,
      x: x.toFixed(1),
      width: width.toFixed(1),
    };
    x += width + gap;
    return segment;
  });
}

function ShareBar({ week, most }: { week: StatsWeek; most: number }) {
  const segments = computeShareSegments(week, most);
  return (
    <svg
      className="sbar"
      viewBox="0 0 200 10"
      preserveAspectRatio="none"
      aria-hidden="true"
    >
      {segments.map((seg) => (
        <rect
          key={seg.cls}
          className={seg.cls}
          x={seg.x}
          y="0"
          width={seg.width}
          height="10"
        />
      ))}
    </svg>
  );
}

function KpiCell({ value, label, cls = '' }: { value: string | number; label: string; cls?: string }) {
  return (
    <div className="kpi">
      <div className={`v num${cls ? ` ${cls}` : ''}`}>{value}</div>
      <div className="l">{label}</div>
    </div>
  );
}

function NumCell({ value, cls = '' }: { value: number; cls?: string }) {
  const classes = ['num', cls, value ? '' : 'z'].filter(Boolean).join(' ');
  return <td className={classes}>{value}</td>;
}

function LegendKey({ cls, word }: { cls: 'ok' | 'bad' | 'warn'; word: string }) {
  return (
    <span className="hk">
      <span className={`sw ${cls}`} aria-hidden="true" />
      {word}
    </span>
  );
}

export function StatsScreen() {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const [data, setData] = useState<StatsPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reloadSeq, setReloadSeq] = useState(0);

  useEffect(() => {
    let active = true;
    void runtime.http.request<StatsPayload>('/api/stats').then(
      (payload) => {
        if (active) {
          setData(payload);
        }
      },
      (caught: unknown) => {
        if (active) {
          setError(caught instanceof Error ? caught.message : String(caught));
        }
      },
    );
    return () => {
      active = false;
    };
  }, [runtime.http, reloadSeq]);

  const handleRetry = useCallback(() => {
    setError(null);
    setData(null);
    setReloadSeq((n) => n + 1);
  }, []);

  const backNav = (
    <div className="navrow narrow-only">
      <a className="back" href="#/downloads">
        <Icon name="back" />
        Downloads
      </a>
    </div>
  );

  if (error) {
    return (
      <>
        {backNav}
        <FailedScreen
          label="Stats"
          title="Can’t Load Stats"
          message={error}
          onRetry={handleRetry}
        />
      </>
    );
  }

  const header = (
    <>
      {backNav}
      <div className="titlebar">
        <h1 className="large" id="view-h">
          Stats
        </h1>
      </div>
    </>
  );

  if (!data) {
    return (
      <>
        {header}
        <div className="sec">
          <h2>Last 30 Days</h2>
        </div>
        <div className="group kpis" aria-hidden="true">
          {[0, 1, 2, 3, 4].map((idx) => (
            <div className="kpi" key={idx}>
              <i className="sk" />
              <i className="sk" />
            </div>
          ))}
        </div>
        <div className="sec">
          <h2>By Week</h2>
        </div>
        <Skeleton rows={5} />
        <div className="sec">
          <h2>By Service</h2>
        </div>
        <Skeleton rows={4} />
        <span className="sr" role="status">
          Loading stats
        </span>
      </>
    );
  }

  if (!data.since) {
    return (
      <>
        {header}
        <EmptyState
          icon="down"
          title="No Downloads Yet"
          text="Stats add up the download history once episodes have downloaded."
        />
      </>
    );
  }

  const month = data.month;
  const most = data.weeks.reduce(
    (max, w) => Math.max(max, (w.downloaded || 0) + (w.failed || 0) + (w.kept || 0)),
    0,
  );
  const reversedWeeks = [...data.weeks].reverse();

  return (
    <>
      {header}
      <section aria-labelledby="st-m">
        <div className="sec">
          <h2 id="st-m">Last 30 Days</h2>
        </div>
        <div className="group kpis">
          <KpiCell value={month.downloaded} label="Downloaded" />
          <KpiCell value={month.failed} label="Failed" cls={month.failed ? 'bad' : ''} />
          <KpiCell value={month.kept} label="Not Imported" />
          <KpiCell
            value={month.success == null ? '—' : `${String(month.success)}%`}
            label="Succeeded"
          />
          <KpiCell value={formatDuration(month.average)} label="Average Time" />
        </div>
      </section>

      <section aria-labelledby="st-w">
        <div className="sec">
          <h2 id="st-w">By Week</h2>
        </div>
        <div className="group tblw" tabIndex={0}>
          <table className="tbl" aria-labelledby="st-w">
            <thead>
              <tr>
                <th scope="col">Week</th>
                <th scope="col" className="barc">
                  <span className="sr">Share</span>
                </th>
                <th scope="col">
                  <LegendKey cls="ok" word="Downloaded" />
                </th>
                <th scope="col">
                  <LegendKey cls="bad" word="Failed" />
                </th>
                <th scope="col">
                  <LegendKey cls="warn" word="Not" /> Imported
                </th>
              </tr>
            </thead>
            <tbody>
              {reversedWeeks.map((w) => (
                <tr key={w.start}>
                  <th scope="row" className="num">
                    {formatMonday(w)}
                    <ShareBar week={w} most={most} />
                  </th>
                  <td className="barc">
                    <ShareBar week={w} most={most} />
                  </td>
                  <NumCell value={w.downloaded} />
                  <NumCell value={w.failed} cls={w.failed ? 'bad' : ''} />
                  <NumCell value={w.kept} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section aria-labelledby="st-s">
        <div className="sec">
          <h2 id="st-s">By Service</h2>
          <span className="quiet">Since {day(data.since)}</span>
        </div>
        <div className="group tblw" tabIndex={0}>
          <table className="tbl" aria-labelledby="st-s">
            <thead>
              <tr>
                <th scope="col">Service</th>
                <th scope="col">Succeeded</th>
                <th scope="col">Downloaded</th>
                <th scope="col">Failed</th>
                <th scope="col" className="wide-col">
                  Not Imported
                </th>
                <th scope="col" className="wide-col">
                  Average
                </th>
                <th scope="col" className="wide-col">
                  Last Downloaded
                </th>
              </tr>
            </thead>
            <tbody>
              {data.services.map((v) => (
                <tr key={v.service}>
                  <th scope="row">{svc(v.service)}</th>
                  <td className="num">
                    {v.success == null ? '—' : `${String(v.success)}%`}
                  </td>
                  <NumCell value={v.downloaded} />
                  <NumCell value={v.failed} cls={v.failed ? 'bad' : ''} />
                  <NumCell value={v.kept} cls="wide-col" />
                  <td className="num wide-col">{formatDuration(v.average)}</td>
                  <td className="num wide-col">
                    {v.last_success ? when(v.last_success) : '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </>
  );
}
