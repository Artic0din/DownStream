import { useState } from 'react';
import type { ServiceNameResolver } from './AvailabilityParts';
import { codecName, codecRuleName } from './codecs';
import { Sheet } from './Sheet';

export interface ProfileTrackVideo {
  height?: number | null;
  codec?: string | null;
  range?: string | null;
  bitrate?: number | null;
}

export interface ProfileTrackAudio {
  language?: string | null;
  codec?: string | null;
  channels?: string | null;
  atmos?: boolean;
  bitrate?: number | null;
  is_original?: boolean;
}

export interface ProfileTrackSubtitle {
  language: string;
  forced?: boolean;
}

export interface ProfilePart {
  video: ProfileTrackVideo;
  audio: ProfileTrackAudio;
  other_audio?: ProfileTrackAudio[] | null;
  subtitles?: ProfileTrackSubtitle[] | null;
}

export interface ProfileContribution {
  name: string;
  points: number;
}

export interface ProfileCurrentDecision {
  score?: number | null;
  service?: string | null;
  tier?: string | number | null;
  parts: ProfilePart[];
  unknown: string[];
}

export interface ProfileComparison {
  current: ProfileCurrentDecision;
  gain?: number | null;
  reason: string;
}

export interface ProfileDecision {
  listing_id?: string;
  service: string;
  tier: string | number;
  score?: number | null;
  stamp?: unknown;
  parts: ProfilePart[];
  unknown: string[];
  contributions: ProfileContribution[];
  comparison?: ProfileComparison | null;
}

export interface ProfileFailure {
  service: string;
  reason: string;
}

export interface ProfileReport {
  id: number | string;
  code?: string | null;
  complete?: boolean;
  matches: ProfileDecision[];
  failures: ProfileFailure[];
}

export interface DownloadPreviewBody {
  episodeIds: Array<number | string>;
  sonarr?: string;
  retry?: boolean;
  replace?: boolean;
  service?: string;
  listing_id?: string;
  options?: unknown;
  bypass_ladder?: boolean;
  episodeFileIds?: unknown;
  profile_upgrade?: boolean;
  profile_stamps?: Record<string, unknown>;
}

const identityServiceName: ServiceNameResolver = (tag) => tag;

function formatPoints(decision: { score?: number | null }): string {
  return decision.score == null
    ? 'Score unknown'
    : `${decision.score.toLocaleString('en-AU')} points`;
}

function formatSigned(value: number): string {
  return value.toLocaleString('en-AU', { signDisplay: 'always' });
}

function formatTracks(part: ProfilePart | undefined): string {
  if (!part) {
    return '';
  }
  const { video: v, audio: a, other_audio: extra, subtitles: s } = part;
  const videoText = [
    v.height ? `${String(v.height)}p` : '',
    codecName(v.codec),
    v.range === 'HDR10P' ? 'HDR10+' : (v.range ?? ''),
    v.bitrate ? `${String(v.bitrate)} kbps` : '',
  ]
    .filter(Boolean)
    .join(' ');
  const audioText = [
    a.language ?? '',
    codecName(a.codec),
    a.channels ?? '',
    a.atmos ? 'Atmos' : '',
    a.bitrate ? `${String(a.bitrate)} kbps` : '',
    a.is_original ? 'Original' : '',
  ]
    .filter(Boolean)
    .join(' ');
  const extraAudioText =
    extra
      ?.map((t) => [t.language, codecName(t.codec), t.channels].filter(Boolean).join(' '))
      .filter(Boolean)
      .join(', ') ?? '';
  const subtitlesText = s?.length
    ? `Subtitles ${s.map((t) => `${t.language}${t.forced ? ' (forced)' : ''}`).join(', ')}`
    : '';
  return [videoText, audioText, extraAudioText, subtitlesText].filter(Boolean).join(' · ');
}

export interface DecisionViewProps {
  decision: ProfileDecision;
  recommended?: boolean;
  resolveServiceName?: ServiceNameResolver;
}

export function DecisionView({
  decision,
  recommended = false,
  resolveServiceName = identityServiceName,
}: DecisionViewProps) {
  const comparison = decision.comparison;
  const currentPart = comparison?.current.parts[0];
  const currentSummary = comparison
    ? [
        comparison.current.service ? resolveServiceName(comparison.current.service) : '',
        comparison.current.tier ? `Tier ${String(comparison.current.tier)}` : '',
        formatTracks(currentPart),
      ]
        .filter(Boolean)
        .join(' · ')
    : '';

  return (
    <>
      <div className="t">
        {recommended ? 'Recommended · ' : ''}
        Tier {String(decision.tier)} · {formatPoints(decision)}
      </div>
      {decision.parts.map((part, index) => (
        <div className="s" key={index}>
          {decision.parts.length > 1 ? `Part ${String(index + 1)} · ` : ''}
          {formatTracks(part)}
        </div>
      ))}
      {decision.unknown.length > 0 ? (
        <div className="s">Unknown · {decision.unknown.map(codecRuleName).join(', ')}</div>
      ) : null}
      <details>
        <summary>Score breakdown</summary>
        {decision.contributions.length > 0
          ? decision.contributions.map((contrib, index) => (
              <div className="s" key={`${contrib.name}-${String(index)}`}>
                {codecRuleName(contrib.name)} {formatSigned(contrib.points)}
              </div>
            ))
          : 'No matches'}
      </details>
      {comparison ? (
        <>
          <div className="t">On disk · {formatPoints(comparison.current)}</div>
          <div className="s">{currentSummary}</div>
          {comparison.current.unknown.length > 0 ? (
            <div className="s">Unknown · {comparison.current.unknown.map(codecRuleName).join(', ')}</div>
          ) : null}
          <div className="s">
            {comparison.gain == null ? '' : `${formatSigned(comparison.gain)} · `}
            {comparison.reason}
          </div>
        </>
      ) : null}
    </>
  );
}

export interface ProfileReportSectionProps {
  report: ProfileReport;
  choose?: boolean;
  selectedIndex?: string;
  onSelectSource?: ((reportId: string, index: string) => void) | undefined;
  resolveServiceName?: ServiceNameResolver;
}

export function ProfileReportSection({
  report,
  choose = false,
  selectedIndex = '',
  onSelectSource,
  resolveServiceName = identityServiceName,
}: ProfileReportSectionProps) {
  const listingName = (decision: ProfileDecision, index: number): string => {
    const duplicate = report.matches.some(
      (other, otherIndex) => otherIndex !== index && other.service === decision.service,
    );
    const label = resolveServiceName(decision.service);
    return duplicate ? `${label} · Listing ${String(index + 1)}` : label;
  };

  const emptyMessage = report.complete === false ? 'Check incomplete' : 'No eligible source';
  const reportKey = String(report.id);

  return (
    <section>
      <div className="sec">
        <h2>{report.code || 'Movie'}</h2>
      </div>
      <div className="group">
        {report.matches.length > 0 ? (
          report.matches.map((decision, index) => (
            <div className="cell" key={`${decision.service}-${String(index)}`}>
              <div>
                <h3>{listingName(decision, index)}</h3>
                <DecisionView
                  decision={decision}
                  recommended={index === 0}
                  resolveServiceName={resolveServiceName}
                />
              </div>
            </div>
          ))
        ) : (
          <div className="cell">{emptyMessage}</div>
        )}
        {report.failures.map((failure, index) => (
          <div className="cell" key={`${failure.service}-${String(index)}`}>
            <span className="bad">
              {resolveServiceName(failure.service)} · {failure.reason}
            </span>
          </div>
        ))}
        {choose && report.matches.length > 1 ? (
          <label className="cell">
            Source
            <select
              className="field inline"
              name={`source-${reportKey}`}
              value={selectedIndex}
              onChange={(event) => {
                onSelectSource?.(reportKey, event.target.value);
              }}
            >
              <option value="">Automatic</option>
              {report.matches.map((decision, index) => (
                <option value={String(index)} key={`${decision.service}-${String(index)}`}>
                  {listingName(decision, index)}
                </option>
              ))}
            </select>
          </label>
        ) : null}
      </div>
    </section>
  );
}

export interface ProfilePreviewProps {
  reports: readonly ProfileReport[];
  choose?: boolean;
  selectedSources?: Record<string, string>;
  onSelectSource?: (reportId: string, index: string) => void;
  resolveServiceName?: ServiceNameResolver;
}

export function ProfilePreview({
  reports,
  choose = false,
  selectedSources = {},
  onSelectSource,
  resolveServiceName = identityServiceName,
}: ProfilePreviewProps) {
  return (
    <div className="stack">
      {reports.map((report) => {
        const key = String(report.id);
        return (
          <ProfileReportSection
            key={key}
            report={report}
            choose={choose}
            selectedIndex={selectedSources[key] ?? ''}
            onSelectSource={onSelectSource}
            resolveServiceName={resolveServiceName}
          />
        );
      })}
    </div>
  );
}

export function buildDownloadGroups(
  body: DownloadPreviewBody,
  reports: readonly ProfileReport[],
  selectedSources: Record<string, string>,
): DownloadPreviewBody[] {
  const groups = new Map<string, DownloadPreviewBody>();
  for (const id of body.episodeIds) {
    const key = String(id);
    const report = reports.find((r) => String(r.id) === key);
    const index = selectedSources[key] ?? '';
    const manual = Boolean(index || body.service || body.profile_upgrade);
    const chosen = manual ? report?.matches[Number(index || 0)] : null;
    const service = chosen?.service || body.service || '';
    const listing = chosen?.listing_id || body.listing_id;
    const groupKey = listing ?? service;
    let group = groups.get(groupKey);
    if (!group) {
      group = {
        ...body,
        episodeIds: [],
        ...(service ? { service } : {}),
        ...(listing ? { listing_id: listing } : {}),
      };
      groups.set(groupKey, group);
    }
    group.episodeIds.push(id);
    if (report) {
      const stamps = group.profile_stamps ?? {};
      stamps[key] = chosen?.stamp ?? report.matches.map((d) => d.stamp);
      group.profile_stamps = stamps;
    }
  }
  return [...groups.values()];
}

export interface ProfileReviewSheetProps {
  open: boolean;
  body: DownloadPreviewBody | null;
  reports: readonly ProfileReport[];
  resolveServiceName?: ServiceNameResolver;
  onConfirm: (groups: DownloadPreviewBody[]) => void | Promise<void>;
  onClose: () => void;
}

function ProfileReviewSheetContent({
  body,
  reports,
  resolveServiceName = identityServiceName,
  onConfirm,
  onClose,
}: Omit<ProfileReviewSheetProps, 'open' | 'body'> & { body: DownloadPreviewBody }) {
  const [selectedSources, setSelectedSources] = useState<Record<string, string>>({});

  const ready = reports.every((r) => r.matches.length > 0);
  const title = body.replace ? 'Review Redownload' : 'Review Download';
  const action = ready ? (body.replace ? 'Redownload' : 'Download') : '';

  return (
    <Sheet
      open
      title={title}
      action={action}
      onClose={onClose}
      onSubmit={async () => {
        const groups = buildDownloadGroups(body, reports, selectedSources);
        await onConfirm(groups);
      }}
    >
      <ProfilePreview
        reports={reports}
        choose={!body.service}
        selectedSources={selectedSources}
        onSelectSource={(reportId, index) => {
          setSelectedSources((prev) => ({ ...prev, [reportId]: index }));
        }}
        resolveServiceName={resolveServiceName}
      />
    </Sheet>
  );
}

export function ProfileReviewSheet({
  open,
  body,
  ...rest
}: ProfileReviewSheetProps) {
  if (!open || !body) {
    return null;
  }
  return <ProfileReviewSheetContent body={body} {...rest} />;
}
