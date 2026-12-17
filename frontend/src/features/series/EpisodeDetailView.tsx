import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type SyntheticEvent,
} from 'react';
import { HttpError } from '../../api/index';
import { useAppRuntime, useAppState, useNavigation } from '../../app/index';
import {
  ServiceOfferList,
  buildSignInHref,
  formatDiskPills,
  offerActionLabel,
  qualitySummaryFromSample,
  type ServiceOfferActionKind,
  type ServiceOfferItem,
} from '../../ui/AvailabilityParts';
import {
  EmptyState,
  FailedScreen,
  Icon,
  SafeImage,
  Skeleton,
  day,
  posterHue,
  say,
  seat,
  unseatFrom,
  type UpgradeCandidate,
} from '../../ui/index';
import { getEpisodeTrailNode } from './SeriesHero';
import {
  aired,
  asAppState,
  code,
  episodesPath,
  home,
  later,
  release,
  uses,
} from './seriesHelpers';
import type {
  AvailabilityResponse,
  MergedRunCard,
  SeriesConfigEntry,
  SeriesEpisode,
  SeriesItem,
  UpgradesSeriesResponse,
} from './types';
import { useDownloadAsk, type AskDownloadOptions } from './useDownloadAsk';
import { useLiveMergedRuns } from './useLiveMergedRuns';
import { useQualityTracker } from './useQualityTracker';

export interface EpisodeDetailViewProps {
  tvdb: string;
  episodeId: string;
}

interface PendingEpisodeOffer {
  readonly tag: string;
  readonly serviceName: string;
  readonly kind: ServiceOfferActionKind;
  readonly targetQuality: string;
  readonly upgrade: UpgradeCandidate | null;
}

const EMPTY_CONFIG: SeriesConfigEntry = {};

function titleInitials(title: string): string {
  return title
    .trim()
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0]?.toUpperCase() ?? '')
    .join('');
}

function openDialog(dialog: HTMLDialogElement): void {
  if (dialog.open) {
    return;
  }
  if (typeof dialog.showModal === 'function') {
    dialog.showModal();
  } else {
    dialog.setAttribute('open', '');
  }
}

function closeDialog(dialog: HTMLDialogElement): void {
  if (!dialog.open) {
    return;
  }
  if (typeof dialog.close === 'function') {
    dialog.close();
  } else {
    dialog.removeAttribute('open');
  }
}

interface EpisodeDetailLoadedProps {
  readonly tvdb: string;
  readonly numericEpisodeId: number;
  readonly state: NonNullable<ReturnType<typeof asAppState>>;
  readonly series: SeriesItem;
  readonly config: SeriesConfigEntry | undefined;
}

function EpisodeDetailLoaded({
  tvdb,
  numericEpisodeId,
  state,
  series,
  config,
}: EpisodeDetailLoadedProps) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const { setActiveTitleLabel, goBackTo } = useNavigation();
  const { ask, reviewSheet } = useDownloadAsk();
  const allLiveCards = useLiveMergedRuns();

  const where = useMemo(() => home(state, series), [state, series]);
  const managed = Boolean(config?.service || config?.sources?.length);

  const [episodes, setEpisodes] = useState<SeriesEpisode[] | null>(null);
  const [episodesError, setEpisodesError] = useState('');
  const [availRows, setAvailRows] = useState<AvailabilityResponse['services']>([]);
  const [sentIds, setSentIds] = useState<Set<number>>(() => new Set());
  const [busyTag, setBusyTag] = useState<string | null>(null);
  const [downloadError, setDownloadError] = useState('');
  const [pendingOffer, setPendingOffer] = useState<PendingEpisodeOffer | null>(null);

  const mountedRef = useRef(true);
  const episodesSeqRef = useRef(0);
  const previewDialogRef = useRef<HTMLDialogElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const qt = useQualityTracker({
    series,
    config: config ?? EMPTY_CONFIG,
    where,
    episodes,
    probeIfMissing: managed,
  });
  const qtRef = useRef(qt);
  useEffect(() => {
    qtRef.current = qt;
  }, [qt]);

  const epUrl = episodesPath(state, series);
  const fetchEpisodes = useCallback(() => {
    const mine = ++episodesSeqRef.current;
    void runtime.http.request<SeriesEpisode[]>(epUrl).then(
      (answer) => {
        if (!mountedRef.current || mine !== episodesSeqRef.current) {
          return;
        }
        setEpisodesError('');
        setEpisodes(answer);
      },
      (caught: unknown) => {
        if (!mountedRef.current || mine !== episodesSeqRef.current) {
          return;
        }
        setEpisodes(null);
        setEpisodesError(caught instanceof Error ? caught.message : String(caught));
      },
    );
  }, [runtime, epUrl]);

  useEffect(() => {
    fetchEpisodes();
    void runtime.http
      .request<AvailabilityResponse>(`/api/series/${String(series.tvdbId)}/availability?cached=1`)
      .then(
        (res) => {
          if (mountedRef.current && Array.isArray(res.services)) {
            setAvailRows(res.services);
          }
        },
        () => {},
      );
    if (managed) {
      void qtRef.current
        .readMainListing()
        .then(
          (probe) => {
            if (mountedRef.current) {
              qtRef.current.onProbeLoaded(probe);
            }
          },
          () => {},
        );
      const sonarrQuery = where.sonarr ? `&sonarr=${encodeURIComponent(where.sonarr)}` : '';
      void runtime.http
        .request<UpgradesSeriesResponse>(
          `/api/upgrades?tvdb=${String(series.tvdbId)}${sonarrQuery}`,
        )
        .then(
          (answer) => {
            if (mountedRef.current) {
              qtRef.current.setUpgrades(answer.items);
            }
          },
          () => {},
        );
    }
  }, [fetchEpisodes, managed, runtime, series.tvdbId, where.sonarr]);

  const episode = useMemo(
    () => (episodes ?? []).find((e) => e.id === numericEpisodeId) ?? null,
    [episodes, numericEpisodeId],
  );

  useEffect(() => {
    if (episode) {
      setActiveTitleLabel(`${series.title} · ${code(episode)}`);
    } else {
      setActiveTitleLabel(series.title);
    }
  }, [episode, series.title, setActiveTitleLabel]);

  const cardMap = useMemo(() => {
    const map = new Map<number, MergedRunCard>();
    for (const c of allLiveCards) {
      if (
        (c.instance ?? '') === where.sonarr &&
        c.tvdbId === series.tvdbId &&
        c.episodeId != null &&
        !map.has(c.episodeId)
      ) {
        map.set(c.episodeId, c);
      }
    }
    return map;
  }, [allLiveCards, where.sonarr, series.tvdbId]);

  const closePreview = useCallback(() => {
    setPendingOffer(null);
  }, []);

  useLayoutEffect(() => {
    const dialog = previewDialogRef.current;
    if (!dialog) {
      return undefined;
    }
    if (!pendingOffer) {
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
      return undefined;
    }
    const returnFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    openDialog(dialog);
    seat();
    const onCancel = (event: Event) => {
      event.preventDefault();
      closePreview();
    };
    dialog.addEventListener('cancel', onCancel);
    return () => {
      dialog.removeEventListener('cancel', onCancel);
      unseatFrom(dialog);
      closeDialog(dialog);
      seat();
      if (returnFocus?.isConnected) {
        queueMicrotask(() => {
          if (returnFocus.isConnected) {
            returnFocus.focus({ preventScroll: true });
          }
        });
      }
    };
  }, [pendingOffer, closePreview]);

  const seriesHref = `#/series/${encodeURIComponent(tvdb)}`;
  const handleBack = (event: SyntheticEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    goBackTo(`/series/${encodeURIComponent(tvdb)}`);
  };

  if (episodesError) {
    return (
      <FailedScreen
        label={series.title}
        title="Can’t Load Episode"
        message={episodesError}
        onRetry={fetchEpisodes}
      />
    );
  }

  if (!episodes) {
    return (
      <div className="detail-page">
        <div className="detail-nav">
          <a className="back" href={seriesHref} onClick={handleBack}>
            <Icon name="back" />
            {`Back to ${series.title}`}
          </a>
        </div>
        <Skeleton rows={4} />
      </div>
    );
  }

  if (!episode) {
    return (
      <FailedScreen
        label={series.title}
        title="Can’t Find This Episode"
        message="Sonarr doesn’t list this episode any more."
        onRetry={fetchEpisodes}
      />
    );
  }

  const diskPills = formatDiskPills(episode.file);
  const epAvail = qt.listing.episodes.get(episode.id);
  const seasonAvail = qt.listing.seasons.get(episode.seasonNumber);
  const epTrail = getEpisodeTrailNode(episode, cardMap, sentIds);
  const isBusy = Boolean(epTrail) || Boolean(epAvail?.upgrade?.running);
  const isAired = aired(episode);
  const epRel = episode.airDateUtc ? release(state, series.tvdbId, episode.airDateUtc) : null;
  const returnHash = `#/series/${encodeURIComponent(tvdb)}/episodes/${String(episode.id)}`;

  const seenTags = new Set<string>();
  const offerItems: ServiceOfferItem[] = [];

  const pushOffer = (
    tag: string,
    qualityFact: string,
    secondaryLine: string | null,
    forceSignIn = false,
  ) => {
    if (!tag || seenTags.has(tag)) {
      return;
    }
    seenTags.add(tag);
    const needsSignIn =
      forceSignIn || Boolean(state.authentication?.[tag]?.needs_user_action);
    const up = epAvail?.upgrade ?? null;
    const isUp =
      Boolean(up) && (!up?.service || up.service === tag || up.display_service === tag);
    const kind: ServiceOfferActionKind = !episode.hasFile
      ? 'download'
      : isUp
        ? 'upgrade'
        : 'replace';
    const disabled = isBusy || !managed || !isAired;

    offerItems.push({
      key: `${String(episode.id)}-${tag}`,
      tag,
      facts: qualityFact ? [qualityFact] : [],
      secondaryLine,
      needsSignIn,
      signInHref: buildSignInHref(tag, returnHash),
      actionKind: kind,
      actionDisabled: disabled,
      actionBusy: busyTag === tag,
      onAction: () => {
        setPendingOffer({
          tag,
          serviceName: svc(tag),
          kind,
          targetQuality: qualityFact || svc(tag),
          upgrade: isUp ? up : null,
        });
      },
    });
  };

  for (const offer of epAvail?.services ?? []) {
    const qText = qualitySummaryFromSample(offer.sample, offer.resolution);
    const changeNote = typeof offer.change === 'string' ? offer.change : null;
    pushOffer(offer.service, qText, changeNote);
  }

  for (const row of availRows) {
    if (row.status === 'needs_auth') {
      pushOffer(row.service, 'Sign in to check availability', null, true);
    } else if (row.status === 'found' && row.seasons?.[String(episode.seasonNumber)]) {
      const seasonInfo = row.seasons[String(episode.seasonNumber)];
      const tag = row.display_service || row.service;
      pushOffer(tag, qualitySummaryFromSample(seasonInfo?.quality ?? null), null);
    }
  }

  if (!offerItems.length && config) {
    for (const tag of [...new Set(uses(config))]) {
      const sample = seasonAvail?.samples.get(tag);
      pushOffer(tag, qualitySummaryFromSample(sample), null);
    }
  }

  const handleConfirmOffer = async () => {
    if (!pendingOffer) {
      return;
    }
    const chosen = pendingOffer;
    closePreview();
    setBusyTag(chosen.tag);
    setDownloadError('');
    const isReplace = episode.hasFile;
    const fid = chosen.upgrade?.episodeFileId || episode.episodeFileId;
    const opts: AskDownloadOptions = {
      sonarr: where.sonarr,
      ...(isReplace ? { replace: true } : {}),
      ...(chosen.upgrade?.decision ? { upgrade: true } : { service: chosen.tag }),
      ...(isReplace && fid ? { files: () => ({ [String(episode.id)]: fid }) } : {}),
    };
    const res = await ask([episode.id], opts);
    if (!mountedRef.current) {
      return;
    }
    setBusyTag(null);
    if (res.refusal) {
      setDownloadError(res.refusal);
      say(res.refusal);
    }
    if (res.queued.length) {
      setSentIds((prev) => {
        const next = new Set(prev);
        for (const id of res.queued) {
          next.add(id);
        }
        return next;
      });
      say(res.words || `${code(episode)} queued`);
    }
  };

  const subtitleParts = [
    series.title,
    code(episode),
    episode.airDateUtc ? day(episode.airDateUtc) : '',
  ].filter(Boolean);

  return (
    <div className="detail-page">
      <div className="detail-nav">
        <a className="back" href={seriesHref} onClick={handleBack}>
          <Icon name="back" />
          {`Back to ${series.title}`}
        </a>
      </div>

      <section className="detail-head" aria-labelledby="view-h">
        <div className="detail-poster">
          {series.poster ? (
            <SafeImage src={series.poster} alt={`${series.title} poster`} />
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
        <div className="detail-head-body">
          <h1 id="view-h" tabIndex={-1}>
            {episode.title || code(episode)}
          </h1>
          <p className="detail-meta">{subtitleParts.join(' · ')}</p>
          <div className="detail-pills">
            {episode.hasFile ? (
              <>
                <span className="detail-pill good">On disk</span>
                {diskPills.video ? <span className="detail-pill">{diskPills.video}</span> : null}
                {diskPills.audio ? <span className="detail-pill">{diskPills.audio}</span> : null}
                {diskPills.size ? <span className="detail-pill">{diskPills.size}</span> : null}
              </>
            ) : epTrail ? (
              <span className="detail-pill">{epTrail}</span>
            ) : isAired ? (
              <span className="detail-pill warn">Missing</span>
            ) : (
              <span className="detail-pill">{epRel ? later(epRel) : 'Upcoming'}</span>
            )}
          </div>
        </div>
      </section>

      <section data-found="" aria-labelledby="ep-found">
        <div className="sec">
          <h2 id="ep-found">Available On</h2>
          {!managed ? (
            <a className="btn sm primary" href={`#/series/${encodeURIComponent(tvdb)}/setup`}>
              Set up service
            </a>
          ) : null}
        </div>

        {offerItems.length > 0 ? (
          <ServiceOfferList items={offerItems} variant="cards" resolveServiceName={svc} />
        ) : (
          <EmptyState
            icon="search"
            title={managed ? 'No Available Offers Yet' : 'Series Not Set Up'}
            action={
              !managed ? (
                <a className="btn primary" href={`#/series/${encodeURIComponent(tvdb)}/setup`}>
                  Set up service
                </a>
              ) : undefined
            }
          />
        )}

        {downloadError ? (
          <p className="fnote bad" role="alert">
            <Icon name="alert" />
            {downloadError}
          </p>
        ) : null}
      </section>

      <dialog
        ref={previewDialogRef}
        className="detail-dialog"
        aria-labelledby="ep-preview-title"
        onClick={(event) => {
          if (event.target === previewDialogRef.current) {
            closePreview();
          }
        }}
      >
        {pendingOffer ? (
          <>
            <header>
              <div>
                <h2 id="ep-preview-title">
                  {`${offerActionLabel(pendingOffer.kind)} preview`}
                </h2>
                <span className="detail-dialog-sub">{pendingOffer.serviceName}</span>
              </div>
              <button className="btn sm" type="button" onClick={closePreview}>
                Close
              </button>
            </header>
            <div className="detail-dialog-body">
              <strong>{series.title}</strong>
              <span>{`${code(episode)} · ${episode.title}`}</span>
              <p>
                {episode.hasFile
                  ? `Replace ${diskPills.summary || 'file on disk'} with ${pendingOffer.targetQuality}`
                  : `Download ${pendingOffer.targetQuality}`}
              </p>
            </div>
            <div className="detail-dialog-footer">
              <button className="btn sm" type="button" onClick={closePreview}>
                Cancel
              </button>
              <button
                className="btn sm primary"
                type="button"
                data-ep-confirm-download=""
                onClick={() => {
                  void handleConfirmOffer();
                }}
              >
                {offerActionLabel(pendingOffer.kind)}
              </button>
            </div>
          </>
        ) : null}
      </dialog>

      {reviewSheet}
    </div>
  );
}

export function EpisodeDetailView({ tvdb, episodeId }: EpisodeDetailViewProps) {
  const { state: rawState, isError, error, refetch } = useAppState();
  const state = asAppState(rawState);

  const numericTvdb = Number(tvdb);
  const numericEpisodeId = Number(episodeId);

  if (!state && isError) {
    const status = error instanceof HttpError ? error.status : 0;
    const message = error instanceof Error ? error.message : String(error);
    return (
      <FailedScreen
        label="Series"
        title={status === 502 ? 'Can’t Reach Sonarr' : 'Can’t Load Series'}
        message={message}
        onRetry={() => {
          void refetch();
        }}
      />
    );
  }

  if (!state) {
    return (
      <div className="detail-page">
        <h1 className="sr" id="view-h" tabIndex={-1}>
          Episode
        </h1>
        <Skeleton rows={4} />
      </div>
    );
  }

  const series = state.series.find((s) => s.tvdbId === numericTvdb);
  if (!series) {
    return (
      <FailedScreen
        label="Series"
        title="Can’t Find This Series"
        message="Sonarr doesn’t list it any more."
        onRetry={() => {
          void refetch();
        }}
      />
    );
  }

  return (
    <EpisodeDetailLoaded
      key={`${tvdb}-${episodeId}`}
      tvdb={tvdb}
      numericEpisodeId={numericEpisodeId}
      state={state}
      series={series}
      config={state.config.series?.[tvdb]}
    />
  );
}
