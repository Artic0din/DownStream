import type { ConfigSnapshot, LiveRunCard } from '../../api/index';
import type {
  AvailabilityEpisode,
  CachedAvailability,
  EpisodeFileInfo,
  ProbeListing,
  SeriesSourceConfig,
  UpgradeCandidate,
} from '../../ui/index';

export interface SonarrExtraInstance {
  name: string;
  url?: string;
  quality_ladder?: string;
  [key: string]: unknown;
}

export interface SonarrSeriesEntry {
  id: number;
  name: string;
  url?: string;
  slug?: string;
  missing?: number;
  monitored?: boolean;
}

export interface BroadcastConfig {
  start?: string;
  from?: string;
  time?: string;
  every?: string;
  days?: Array<number | string>;
  per_evening?: number;
  gap?: number;
}

export interface FallbackConfig {
  service?: string;
  title?: string;
  options?: Record<string, unknown>;
  service_options?: Record<string, unknown>;
}

export interface SeriesSourceEntry extends Omit<SeriesSourceConfig, 'sources'> {
  service: string;
  title: string;
  options?: Record<string, unknown>;
  service_options?: Record<string, unknown>;
  season_map?: Record<string, number | string>;
  season_offset?: number;
  season_offset_from?: number;
  episode_offset?: number;
  episode_map?: Record<string, string>;
  season_pages?: Record<string, { service?: string; url?: string; season?: number }>;
  programmes?: boolean;
  programme_map?: Record<string, string>;
  fallback_profiles?: string;
  ladder?: string;
  [key: string]: unknown;
}

export interface SeriesConfigEntry extends SeriesSourceConfig {
  managed?: boolean;
  excluded_services?: string[];
  service?: string;
  title?: string;
  sources?: SeriesSourceEntry[];
  service_priority?: string[];
  season_ladders?: Record<string, string>;
  season_pages?: Record<string, { service?: string; url?: string; season?: number }>;
  season_map?: Record<string, number | string>;
  season_offset?: number;
  season_offset_from?: number;
  episode_offset?: number;
  episode_map?: Record<string, string>;
  parts?: number | null;
  join_parts?: boolean;
  episode_name?: string;
  file_name?: string;
  programmes?: boolean;
  programme_map?: Record<string, string>;
  options?: Record<string, unknown>;
  service_options?: Record<string, unknown>;
  fallback_profiles?: string;
  fallback?: FallbackConfig | null;
  main_off?: boolean;
  sonarrs?: Record<string, Record<string, unknown>> | null;
  sonarr_order?: string;
  since?: string;
  release_time?: string;
  release_zone?: string;
  release_day?: number;
  release_gap?: number;
  broadcast?: BroadcastConfig | null;
  ladder?: string;
  skip_upgrades?: boolean;
  upgrade_by_service_priority?: boolean | null;
  download_only?: boolean | null;
  audio_accept?: string;
  audio_prefer?: string;
  subs_accept?: string;
  [key: string]: unknown;
}

export interface QualityLadderEntry {
  name: string;
  profile?: unknown;
  [key: string]: unknown;
}

export interface ExplicitEmptySpec {
  flag: string;
  kind?: string;
  explicit_empty?: boolean;
}

export interface AppSettingsConfig {
  timezone?: string;
  quality_ladder?: string;
  service_priority?: string[];
  sonarr_url?: string;
  sonarr_public_url?: string;
  radarr_url?: string;
  sonarrs?: SonarrExtraInstance[];
  [key: string]: unknown;
}

export interface AppConfigSnapshot extends ConfigSnapshot {
  settings?: AppSettingsConfig;
  series?: Record<string, SeriesConfigEntry | undefined>;
  service_defaults?: Record<string, { ladder?: string; options?: Record<string, unknown>; service_options?: Record<string, unknown> } | undefined>;
  quality_ladders?: QualityLadderEntry[];
  hidden_series?: number[];
}

export interface SeriesItem {
  id: number | null;
  tvdbId: number;
  tmdbId?: number | null;
  title: string;
  altTitles?: string[];
  titleSlug?: string;
  year?: number | string | null;
  certification?: string | null;
  genres?: string[];
  seasonCount?: number;
  overview?: string | null;
  network?: string | null;
  poster?: string | null;
  fanart?: string | null;
  clearlogo?: string | null;
  firstAired?: string | null;
  diskHeights?: number[];
  nextAiring?: string | null;
  missing?: number;
  monitored?: boolean;
  order?: string;
  orders?: Record<string, string>;
}

export interface SeriesHealthEntry {
  failing: number;
  cause?: string;
}

export interface AppStateData {
  config: AppConfigSnapshot;
  series: SeriesItem[];
  services?: string[];
  service_names: Record<string, string>;
  authentication?: Record<string, { needs_user_action?: boolean; [key: string]: unknown }>;
  health: Record<string, SeriesHealthEntry | undefined>;
  sonarrs_of: Record<string, SonarrSeriesEntry[] | undefined>;
  network_services: Record<string, string | undefined>;
  dl_options?: ExplicitEmptySpec[];
  downloader_error?: string;
}

export interface SeriesEpisode extends AvailabilityEpisode {
  id: number;
  seasonNumber: number;
  episodeNumber: number;
  title: string;
  combined?: string | null;
  airDateUtc?: string | null;
  hasFile: boolean;
  monitored: boolean;
  episodeFileId?: number | null;
  runtime?: number | null;
  still?: string | null;
  file?: EpisodeFileInfo | null;
}

export interface MergedRunCard extends LiveRunCard {
  id: string;
  tvdbId?: number;
  episodeId?: number;
  instance?: string;
  sxxeyy?: string;
  title?: string;
  service?: string;
  step?: string;
  waiting?: boolean;
  paused?: boolean;
  live?: {
    progress?: number;
    phase?: string;
    [key: string]: unknown;
  };
}

export interface ProbeTitleEntry {
  page?: number | null;
  key?: string | null;
  [key: string]: unknown;
}

export interface ProbeResult extends ProbeListing {
  titles: ProbeTitleEntry[];
  checked?: string | number;
  series?: string;
  season_map?: Record<string, number | string>;
}

export interface VerifiedOffer {
  service: string;
  listing_id: string;
  catalog: string;
  video: string;
  code: string;
}

export interface EpisodeCheck {
  state: string;
  offers: VerifiedOffer[];
  failures: { service: string; reason: string }[];
}

export interface AvailabilityServiceRow {
  listing_id?: string;
  catalog?: string;
  eligibility?: string;
  excluded?: boolean;
  configured?: boolean;
  candidates?: { title: string; id: string; url: string; label: string }[];
  service: string;
  display_service?: string;
  name?: string;
  status: string;
  url?: string;
  label?: string;
  error?: string;
  seasons?: Record<
    string,
    {
      episode_titles?: string[] | null;
      verified?: Record<string, string>;
      access?: Record<string, string>;
      quality_stale?: boolean;
      quality?: {
        video?: string | null;
        audio?: string | null;
        height?: number | null;
        step?: number | null;
        estimate?: { score?: number | null } | null;
      } | null;
      sample_episode?: string | null;
    } | undefined
  >;
}

export interface AvailabilityWinnerEntry {
  service?: string;
  display_service?: string;
  name?: string;
  video?: string;
  alternatives?: AvailabilityWinnerEntry[];
}

export interface AvailabilityResponse extends CachedAvailability {
  episode?: EpisodeCheck;
  priority?: string[];
  services: AvailabilityServiceRow[];
  winners?: Record<string, AvailabilityWinnerEntry | undefined>;
  configured_winners?: Record<string, AvailabilityWinnerEntry | undefined>;
}

export interface UpgradeScanStatus {
  running?: boolean;
  stopping?: boolean;
  sonarr?: string;
  series?: string;
}

export interface UpgradesAllResponse {
  scan: UpgradeScanStatus;
  checked?: string;
  errors?: unknown;
  items?: UpgradeCandidate[];
}

export interface UpgradesSeriesResponse {
  items: UpgradeCandidate[];
  scanned?: boolean;
}

export interface SearchResultItem {
  id?: string;
  url?: string;
  title: string;
  label?: string;
  description?: string;
  display_service?: string;
}

export interface TrackVideoItem {
  id: string;
  label?: string;
  resolution?: string;
  height?: number;
  eq_height?: number;
  width?: number;
  codec?: string;
  codec_display?: string;
  range?: string;
  range_display?: string;
  range_badges?: string[];
  bitrate?: number;
  fps?: number;
  drm?: string;
  estimated_bytes?: number;
}

export interface TrackAudioItem {
  id: string;
  language?: string;
  language_name?: string;
  codec?: string;
  codec_display?: string;
  channels?: string;
  atmos?: boolean;
  descriptive?: boolean;
  is_original?: boolean;
  bitrate?: number;
  track_name?: string;
  estimated_bytes?: number;
}

export interface TrackSubtitleItem {
  id: string;
  language?: string;
  language_name?: string;
  kind?: string;
  codec?: string;
  forced?: boolean;
  sdh?: boolean;
  cc?: boolean;
  track_name?: string;
}

export interface TrackChapterItem {
  timestamp?: string;
  name?: string;
}

export interface SeasonTrackData {
  service?: string;
  episode?: string;
  error?: string;
  video: TrackVideoItem[];
  audio: TrackAudioItem[];
  subtitles: TrackSubtitleItem[];
  chapters?: TrackChapterItem[];
  defaults?: {
    video?: string | null;
    video_range?: string | null;
    video_max_kbps?: number | null;
    audio?: string[];
    subtitles?: string[];
    chapters?: boolean;
    estimate?: {
      reasons: string[];
      score?: number | null;
    } | null;
  };
}

export interface TrackServiceOption {
  tag: string;
  name?: string;
}

export interface TrackPlan {
  season: number;
  service: string;
  options: Record<string, unknown>;
  episodeIds: number[];
  bulk: boolean;
}
