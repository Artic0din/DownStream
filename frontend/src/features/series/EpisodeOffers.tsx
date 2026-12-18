import { useEffect, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  ServiceOfferList,
  qualityName,
  type ServiceOfferActionKind,
} from '../../ui/AvailabilityParts';
import type { UpgradeCandidate } from '../../ui/index';
import type { AvailabilityResponse, EpisodeCheck, SeriesEpisode } from './types';

export interface EpisodeChoice {
  tag: string;
  listingId: string;
  serviceName: string;
  kind: ServiceOfferActionKind;
  targetQuality: string;
  upgrade: UpgradeCandidate | null;
}

interface Props {
  tvdb: number;
  sonarr: string;
  episode: SeriesEpisode;
  upgrade: UpgradeCandidate | null;
  onSelect: (choice: EpisodeChoice) => void;
  variant: 'cards' | 'list';
  disabled?: boolean;
  busyTag?: string | null;
}

export function EpisodeOffers({
  tvdb,
  sonarr,
  episode,
  upgrade,
  onSelect,
  variant,
  disabled,
  busyTag,
}: Props) {
  const runtime = useAppRuntime();
  const { svc } = useAppState();
  const [report, setReport] = useState<EpisodeCheck | null>(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let active = true;
    const query = new URLSearchParams({ episode: String(episode.id), sonarr });
    if (retry) query.set('refresh', '1');
    void runtime.http
      .request<AvailabilityResponse>(
        '/api/series/' + String(tvdb) + '/availability?' + query.toString(),
      )
      .then(
        (result) => {
          if (active)
            setReport(result.episode ?? { state: 'Check incomplete', offers: [], failures: [] });
        },
        () => {
          if (active) setReport({ state: 'Check incomplete', offers: [], failures: [] });
        },
      );
    return () => {
      active = false;
    };
  }, [runtime, episode.id, tvdb, sonarr, retry]);

  if (!report) return <p role="status">Checking episode access and quality</p>;
  const winner = report.offers[0];
  const display = (service: string, catalog: string) => (catalog === 'itunes' ? 'ITUNES' : service);
  const items = report.offers.map((offer) => {
    const tag = offer.service;
    const displayTag = display(tag, offer.catalog);
    const listingId = offer.listing_id;
    const serviceName = displayTag === 'ITUNES' ? 'iTunes' : svc(displayTag);
    const targetQuality = qualityName(offer.video);
    const isUpgrade =
      upgrade &&
      upgrade.service === tag &&
      (!upgrade.listing_id || upgrade.listing_id === listingId);
    const kind: ServiceOfferActionKind = !episode.hasFile
      ? 'download'
      : isUpgrade
        ? 'upgrade'
        : 'replace';
    return {
      key: listingId,
      tag,
      displayTag,
      serviceName,
      facts: [targetQuality, offer.code],
      actionKind: kind,
      actionDisabled: Boolean(disabled),
      actionBusy: busyTag === tag,
      onAction: () => {
        onSelect({
          tag,
          serviceName,
          kind,
          targetQuality,
          listingId,
          upgrade: isUpgrade ? upgrade : null,
        });
      },
    };
  });
  return (
    <>
      <p role="status">
        {winner
          ? 'Available · ' +
            (items[0]?.serviceName ?? winner.service) +
            ' · ' +
            qualityName(winner.video)
          : report.state}
      </p>
      {items.length > 0 && (
        <ServiceOfferList items={items} variant={variant} resolveServiceName={svc} />
      )}
      {report.failures.map(({ service, reason }, i) => (
        <p key={service + String(i)}>
          {svc(service)} · {reason}
        </p>
      ))}
      <button
        className="btn sm"
        type="button"
        onClick={() => {
          setReport(null);
          setRetry((n) => n + 1);
        }}
      >
        Check again
      </button>
    </>
  );
}
