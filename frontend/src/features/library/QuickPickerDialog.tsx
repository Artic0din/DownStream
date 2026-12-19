import { useLayoutEffect, useRef, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  Icon,
  ServiceLogo,
  ServiceLogos,
  fullFile,
  plural,
  qualityName,
  say,
} from '../../ui/index';
import {
  UNSEARCHED_FILE,
  displayTag,
  isUpgradeHit,
  searchCoversFile,
  searchedAnotherFile,
  spokenLine,
  statusWord,
  type MovieItem,
  type MovieSearchMatch,
} from '../movies/movieHelpers';
import { isManaged, unmonitored, uses } from '../series/seriesHelpers';
import type { SeriesConfigEntry, SeriesItem } from '../series/types';
import { closeNativeDialog, openNativeDialog } from './libraryState';

export type QuickPickerTarget =
  | {
      readonly kind: 'movie';
      readonly movie: MovieItem;
    }
  | {
      readonly kind: 'series';
      readonly series: SeriesItem;
      readonly config: SeriesConfigEntry | undefined;
      readonly statusSummary: string;
    };

export interface QuickPickerDialogProps {
  readonly target: QuickPickerTarget | null;
  readonly onClose: () => void;
  readonly onMoviesChanged?: (refresh?: boolean) => void;
  readonly onDownloadSeriesMissing?: (series: SeriesItem) => Promise<void> | void;
  readonly seriesDownloadBusy?: boolean;
  readonly onNavigateDetail?: (href: string, key: string) => void;
}

export function QuickPickerDialog({
  target,
  onClose,
  onMoviesChanged,
  onDownloadSeriesMissing,
  seriesDownloadBusy = false,
  onNavigateDetail,
}: QuickPickerDialogProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);

  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const open = target !== null;

  useLayoutEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) {
      return;
    }
    if (!open) {
      closeNativeDialog(dialog);
      return;
    }
    openNativeDialog(dialog);
    closeBtnRef.current?.focus({ preventScroll: true });

    const onCancel = (event: Event) => {
      event.preventDefault();
      onClose();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      closeNativeDialog(dialog);
    };
  }, [open, onClose]);

  if (!target) {
    return null;
  }

  const handleClose = () => {
    setErrorMsg(null);
    setBusyKey(null);
    onClose();
  };

  if (target.kind === 'movie') {
    const { movie } = target;
    const imported = movie.status === 'imported';
    const downloading = movie.status === 'downloading';
    const covered = searchCoversFile(movie);
    const disk = fullFile(movie.file);
    const matches = movie.search?.matches ?? [];
    const failures = movie.search?.failures ?? [];
    const statusLine = disk ? `On disk · ${disk}` : statusWord(movie);

    const handleMovieDownload = (hit: MovieSearchMatch, idx: number) => {
      if (busyKey !== null || downloading) {
        return;
      }
      const actionKey = `dl:${hit.service}:${String(idx)}`;
      setBusyKey(actionKey);
      setErrorMsg(null);
      const body: Record<string, unknown> = {
        service: hit.service,
        title: hit.title,
        ...(hit.catalog ? { catalog: hit.catalog } : {}),
        ...(hit.decision?.stamp !== undefined ? { profile_stamp: hit.decision.stamp } : {}),
        ...(imported
          ? { replace: true, movieFileId: hit.decision?.movieFileId ?? movie.search?.movie_file_id }
          : {}),
        ...(isUpgradeHit(hit) ? { profile_upgrade: true } : {}),
      };
      void runtime.http
        .request(`/api/movies/${String(movie.tmdbId)}/download`, {
          method: 'POST',
          body,
        })
        .then(
          () => {
            setBusyKey(null);
            say(`${movie.title} queued`);
            onMoviesChanged?.();
            handleClose();
          },
          (caught: unknown) => {
            setBusyKey(null);
            setErrorMsg(caught instanceof Error ? caught.message : String(caught));
          },
        );
    };

    const handleMovieSearch = () => {
      if (busyKey !== null) {
        return;
      }
      setBusyKey('search');
      setErrorMsg(null);
      void runtime.http
        .request(`/api/movies/${String(movie.tmdbId)}/search`, {
          method: 'POST',
          body: {},
        })
        .then(
          (answer) => {
            setBusyKey(null);
            say(`Checked availability for ${movie.title}`);
            onMoviesChanged?.(searchedAnotherFile(answer, movie));
          },
          (caught: unknown) => {
            setBusyKey(null);
            setErrorMsg(caught instanceof Error ? caught.message : String(caught));
          },
        );
    };

    return (
      <dialog
        ref={dialogRef}
        className="lib-dialog lib-picker-dialog"
        aria-labelledby="lib-picker-title"
        onClick={(event) => {
          if (event.target === dialogRef.current) {
            handleClose();
          }
        }}
      >
        <div className="lib-dialog-head">
          <div className="lib-picker-heading">
            <h2 id="lib-picker-title">{movie.title}</h2>
            <small className="lib-picker-sub">{statusLine}</small>
            {covered || errorMsg ? null : <small className="lib-picker-sub">{UNSEARCHED_FILE}</small>}
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            className="lib-pill-btn"
            onClick={handleClose}
          >
            Close
          </button>
        </div>

        {errorMsg ? (
          <p className="lib-dialog-err" role="alert">
            {errorMsg}
          </p>
        ) : null}

        <div className="lib-picker-body">
          {matches.length > 0 ? (
            matches.map((hit, idx) => {
              const tag = displayTag(hit);
              const qText = qualityName(hit.quality) || (hit.height ? `${String(hit.height)}p` : 'Available');
              const tracks = [
                spokenLine('Audio', hit.audio),
                spokenLine('Subs', hit.subtitles),
              ]
                .filter(Boolean)
                .join(' · ');
              const actionLabel = downloading
                ? 'Downloading'
                : !imported
                  ? 'Download'
                  : isUpgradeHit(hit)
                    ? 'Upgrade'
                    : 'Replace';
              const rowKey = `dl:${hit.service}:${String(idx)}`;

              return (
                <div className="lib-offer" key={`${hit.service}-${String(idx)}`}>
                  <ServiceLogo tag={tag} resolveServiceName={svc} />
                  <div className="lib-offer-info">
                    <strong>{svc(tag)}</strong>
                    <small>{qText}</small>
                    {tracks ? <small>{tracks}</small> : null}
                  </div>
                  <button
                    type="button"
                    className="lib-pill-btn primary"
                    disabled={downloading || !covered || busyKey !== null}
                    aria-busy={busyKey === rowKey ? 'true' : undefined}
                    onClick={() => {
                      handleMovieDownload(hit, idx);
                    }}
                  >
                    {busyKey === rowKey ? 'Queuing…' : actionLabel}
                  </button>
                </div>
              );
            })
          ) : (
            <div className="lib-picker-empty">
              <p>
                {movie.search
                  ? 'No matching streaming offers found yet.'
                  : 'Availability has not been checked for this movie yet.'}
              </p>
              {failures.length > 0 ? (
                <small>
                  {failures.map((f) => `${svc(f.service)}: ${f.reason}`).join(' · ')}
                </small>
              ) : null}
            </div>
          )}
        </div>

        <div className="lib-dialog-foot">
          <button
            type="button"
            className="lib-pill-btn"
            disabled={busyKey !== null}
            aria-busy={busyKey === 'search' ? 'true' : undefined}
            onClick={handleMovieSearch}
          >
            <Icon name="search" />
            <span>{busyKey === 'search' ? 'Checking…' : 'Check availability'}</span>
          </button>
          <a
            className="lib-pill-btn"
            href={`#/movies/${String(movie.tmdbId)}`}
            onClick={(event) => {
              if (onNavigateDetail) {
                event.preventDefault();
                handleClose();
                onNavigateDetail(`/movies/${String(movie.tmdbId)}`, String(movie.tmdbId));
              } else {
                handleClose();
              }
            }}
          >
            Open details
          </a>
        </div>
      </dialog>
    );
  }

  const { series, config, statusSummary } = target;
  const serviceTags = uses(config);
  const managed = isManaged(config);
  const missingCount = managed && !unmonitored(series) ? (series.missing ?? 0) : 0;
  const detailHref = `/series/${String(series.tvdbId)}`;
  const servicesHref = `/series/${String(series.tvdbId)}/setup`;

  return (
    <dialog
      ref={dialogRef}
      className="lib-dialog lib-picker-dialog"
      aria-labelledby="lib-picker-title"
      onClick={(event) => {
        if (event.target === dialogRef.current) {
          handleClose();
        }
      }}
    >
      <div className="lib-dialog-head">
        <div className="lib-picker-heading">
          <h2 id="lib-picker-title">{series.title}</h2>
          <small className="lib-picker-sub">{statusSummary}</small>
        </div>
        <button
          ref={closeBtnRef}
          type="button"
          className="lib-pill-btn"
          onClick={handleClose}
        >
          Close
        </button>
      </div>

      {serviceTags.length > 0 ? (
        <div className="lib-picker-services">
          <ServiceLogos tags={serviceTags} resolveServiceName={svc} />
          <small>{serviceTags.map((t) => svc(t)).join(' · ')}</small>
        </div>
      ) : null}

      <div className="lib-picker-actions">
        {managed ? (
          <>
            {missingCount > 0 && onDownloadSeriesMissing ? (
              <button
                type="button"
                className="lib-pill-btn primary"
                disabled={seriesDownloadBusy}
                aria-busy={seriesDownloadBusy ? 'true' : undefined}
                onClick={() => {
                  handleClose();
                  void onDownloadSeriesMissing(series);
                }}
              >
                <Icon name="down" />
                <span>
                  {seriesDownloadBusy
                    ? 'Checking episodes…'
                    : `Download ${plural(missingCount, 'missing episode', 'missing episodes')}`}
                </span>
              </button>
            ) : null}
            <a
              className={missingCount > 0 ? 'lib-pill-btn' : 'lib-pill-btn primary'}
              href={`#${detailHref}`}
              onClick={(event) => {
                if (onNavigateDetail) {
                  event.preventDefault();
                  handleClose();
                  onNavigateDetail(detailHref, String(series.tvdbId));
                } else {
                  handleClose();
                }
              }}
            >
              Open episodes
            </a>
            <a
              className="lib-pill-btn"
              href={`#${servicesHref}`}
              onClick={(event) => {
                if (onNavigateDetail) {
                  event.preventDefault();
                  handleClose();
                  onNavigateDetail(servicesHref, String(series.tvdbId));
                } else {
                  handleClose();
                }
              }}
            >
              Available Services
            </a>
          </>
        ) : (
          <>
            <a
              className="lib-pill-btn primary"
              href={`#${servicesHref}`}
              onClick={(event) => {
                if (onNavigateDetail) {
                  event.preventDefault();
                  handleClose();
                  onNavigateDetail(servicesHref, String(series.tvdbId));
                } else {
                  handleClose();
                }
              }}
            >
              Available Services
            </a>
            <a
              className="lib-pill-btn"
              href={`#${detailHref}`}
              onClick={(event) => {
                if (onNavigateDetail) {
                  event.preventDefault();
                  handleClose();
                  onNavigateDetail(detailHref, String(series.tvdbId));
                } else {
                  handleClose();
                }
              }}
            >
              Open details
            </a>
          </>
        )}
      </div>
    </dialog>
  );
}
