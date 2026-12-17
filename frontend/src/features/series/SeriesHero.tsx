import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { Glyph, Icon, SafeImage, day, fullFile, plural } from '../../ui/index';
import { code, mux, pct, progress, queued, running } from './seriesHelpers';
import type { MergedRunCard, SeriesEpisode, SeriesItem } from './types';

export interface SeriesHeroProps {
  series: SeriesItem;
  actions?: ReactNode;
  showActions?: boolean;
  back?: readonly [string, string];
}

export function SeriesHero({
  series,
  actions,
  showActions = true,
  back = ['#/series', 'Series'],
}: SeriesHeroProps) {
  const overRef = useRef<HTMLParagraphElement | null>(null);
  const moreBtnRef = useRef<HTMLButtonElement | null>(null);
  const [expandedKey, setExpandedKey] = useState('');
  const overviewKey = `${String(series.tvdbId)}:${series.overview ?? ''}`;
  const expanded = expandedKey === overviewKey;

  useEffect(() => {
    const p = overRef.current;
    const btn = moreBtnRef.current;
    if (!p || !btn || expanded) {
      return;
    }
    btn.hidden = p.scrollHeight <= p.clientHeight;
  }, [overviewKey, expanded]);

  const metaParts: ReactNode[] = [];
  if (series.year) {
    metaParts.push(String(series.year));
  }
  if (series.certification) {
    metaParts.push(
      <span className="cert" key="cert">
        {series.certification}
      </span>,
    );
  }
  if (series.genres?.length) {
    metaParts.push(series.genres.slice(0, 2).join(', '));
  }
  if (series.seasonCount) {
    metaParts.push(plural(series.seasonCount, 'Season', 'Seasons'));
  }

  const ambientSrc = series.fanart || series.poster;
  const isLong = Array.from(series.title).length > 24;

  return (
    <>
      <div className="navrow wide-only">
        <a className="back" href={back[0]}>
          <Icon name="back" />
          {back[1]}
        </a>
      </div>
      <section className="stage hero" aria-labelledby="view-h">
        <div className="in">
          {ambientSrc ? (
            <div className="amb" aria-hidden="true">
              <SafeImage src={ambientSrc} alt="" />
            </div>
          ) : null}
          {series.fanart ? (
            <div className="art">
              <SafeImage src={series.fanart} alt="" />
            </div>
          ) : null}
          <a
            className="icon-btn glass backbtn narrow-only"
            href={back[0]}
            aria-label={`Back to ${back[1]}`}
          >
            <Icon name="back" />
          </a>
          <div className="copy">
            <h1 className="logo" id="view-h" tabIndex={-1}>
              {series.clearlogo ? (
                <SafeImage src={series.clearlogo} alt={series.title} />
              ) : (
                <span className={isLong ? 'tt long' : 'tt'}>{series.title}</span>
              )}
            </h1>
            <div className="meta">
              {metaParts.map((part, idx) => (
                <Fragment key={idx}>
                  {idx > 0 ? <span aria-hidden="true">·</span> : null}
                  {part}
                </Fragment>
              ))}
            </div>
            {series.overview ? (
              <>
                <p
                  ref={overRef}
                  className={expanded ? 'over' : 'over clamp3'}
                  id="over"
                  tabIndex={expanded ? -1 : undefined}
                >
                  {series.overview}
                </p>
                {!expanded ? (
                  <button
                    ref={moreBtnRef}
                    className="more"
                    type="button"
                    aria-expanded="false"
                    aria-controls="over"
                    onClick={() => {
                      setExpandedKey(overviewKey);
                      window.setTimeout(() => {
                        overRef.current?.focus();
                      }, 0);
                    }}
                  >
                    More
                  </button>
                ) : null}
              </>
            ) : null}
            {showActions ? (
              <div className="acts" data-k="acts">
                {actions}
              </div>
            ) : null}
          </div>
        </div>
      </section>
    </>
  );
}

export function EpisodeStill({ episode, series }: { episode: SeriesEpisode; series: SeriesItem }) {
  if (episode.still) {
    return (
      <div className="thumb">
        <SafeImage src={episode.still} alt="" />
      </div>
    );
  }
  if (series.fanart) {
    return (
      <div className="thumb alt">
        <SafeImage src={series.fanart} alt="" />
      </div>
    );
  }
  return (
    <div className="thumb none" aria-hidden="true">
      <Icon name="series" />
    </div>
  );
}

export function EpisodeMetaText({ episode }: { episode: SeriesEpisode }) {
  return (
    <>
      {episode.combined || code(episode)}
      {episode.airDateUtc ? ` · ${day(episode.airDateUtc)}` : ''}
      {episode.runtime ? (
        <span className="wide-only">{` · ${String(episode.runtime)} min`}</span>
      ) : null}
    </>
  );
}

export function OnDiskMeta({
  episode,
  hasPill = false,
}: {
  episode: SeriesEpisode;
  hasPill?: boolean;
}) {
  const details = fullFile(episode.file);
  if (!episode.hasFile || (hasPill && !details)) {
    return null;
  }
  return (
    <span className="qmeta">
      <strong>On disk</strong>
      {details ? ` · ${details}` : ''}
    </span>
  );
}

export function getEpisodeTrailNode(
  episode: SeriesEpisode,
  cardMap: ReadonlyMap<number, MergedRunCard>,
  sent: ReadonlySet<number>,
): ReactNode {
  const c = cardMap.get(episode.id);
  if (c?.prompt) {
    return (
      <span className="status warn">
        <Glyph tone="warn" icon="ask" />
        Needs your answer
      </span>
    );
  }
  if (c && running(c)) {
    const p = Math.max(0, Math.min(100, progress(c)));
    return (
      <>
        <span className="num">{pct(p)}</span>
        <svg className="ring" viewBox="0 0 24 24" role="img" aria-label={`Downloading ${pct(p)}`}>
          <circle className="ring-track" cx="12" cy="12" r="9.5" />
          <circle
            className="ring-fill"
            cx="12"
            cy="12"
            r="9.5"
            pathLength={100}
            strokeDasharray={`${String(p)} 100`}
          />
        </svg>
      </>
    );
  }
  if (c) {
    return (
      <span className="status">
        {queued(c) ? (c.paused ? 'Paused' : 'Queued') : mux(c) ? 'Muxing' : 'Finishing'}
      </span>
    );
  }
  return sent.has(episode.id) ? <span className="status">Queued</span> : null;
}
