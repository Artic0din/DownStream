import { language, type EpisodeFileInfo, type ProfileDecision } from '../../ui/index';

export interface MovieDecision extends ProfileDecision {
  movieFileId?: number | null;
  comparison?: ProfileDecision['comparison'] & {
    upgrade?: boolean;
  };
}

export interface MovieSearchMatch {
  service: string;
  display_service?: string;
  title?: string;
  catalog?: string;
  height?: number | null;
  quality?: string | null;
  track_error?: string | null;
  ladder_fit?: boolean;
  ladder_step?: number | string | null;
  step_label?: string | null;
  audio?: string[];
  subtitles?: string[];
  decision?: MovieDecision | null;
}

export interface MovieSearchFailure {
  service: string;
  reason: string;
}

export interface MovieSearchInfo {
  searched: string[];
  searched_at: number;
  matches: MovieSearchMatch[];
  failures: MovieSearchFailure[];
  ladder_name?: string;
  movie_file_id?: number | null;
}

export interface MovieSetup {
  ladder?: string;
  [key: string]: unknown;
}

export interface MovieItem {
  monitored?: boolean;
  movieFileId?: number | null;
  id?: number;
  tmdbId: number;
  title: string;
  year?: number | string | null;
  overview?: string | null;
  poster?: string | null;
  fanart?: string | null;
  status: string;
  why?: string | null;
  waiting?: boolean;
  inCinemas?: string | null;
  digitalRelease?: string | null;
  physicalRelease?: string | null;
  file?: EpisodeFileInfo | null;
  search?: MovieSearchInfo | null;
  setup?: MovieSetup;
}

export interface TypedMoviesPayload {
  radarr: boolean;
  ended?: number;
  movies: MovieItem[];
}

export const STATUS_LABELS: Record<string, string> = {
  missing: 'Missing',
  downloading: 'Downloading',
  imported: 'On Disk',
};

export function statusWord(m: MovieItem): string {
  if (m.why && m.status === 'missing') {
    return 'Failed';
  }
  return STATUS_LABELS[m.status] ?? m.status;
}

export function displayTag(h: MovieSearchMatch): string {
  return h.display_service || h.service;
}

export function isUpgradeHit(hit: MovieSearchMatch | null | undefined): boolean {
  return Boolean(hit?.decision?.comparison?.upgrade);
}

export const UNSEARCHED_FILE =
  'The last search doesn’t cover the file Radarr has now. Search again before replacing it.';

/** As the server decides it: a search approves a replacement only for the file it was made for. */
export function searchCoversFile(m: MovieItem): boolean {
  return (
    m.status !== 'imported' || !m.search || (m.search.movie_file_id ?? null) === (m.movieFileId ?? null)
  );
}

/** The search just answered saw a file the page doesn't list yet. */
export function searchedAnotherFile(answer: unknown, m: MovieItem): boolean {
  const fileId = (answer as Partial<MovieSearchInfo> | null)?.movie_file_id ?? null;
  return fileId !== (m.movieFileId ?? null);
}

export function suggestionHit(search: MovieSearchInfo | null | undefined): MovieSearchMatch | undefined {
  return search?.matches.find((h) => Boolean(h.ladder_fit) && isUpgradeHit(h));
}

export function bestHit(m: MovieItem): MovieSearchMatch | undefined {
  if (m.status === 'downloading' || !searchCoversFile(m)) {
    return undefined;
  }
  return suggestionHit(m.search) ?? m.search?.matches.find((h) => Boolean(h.ladder_fit));
}

export function endedMarker(queue: string): number {
  const parts = queue.split('~');
  return Number(parts[1] || 0);
}

export function movieRunIds(
  cards: ReadonlyArray<{ id: string; tvdbId?: unknown; episodeId?: unknown; childId?: unknown }>,
  tmdb = '',
): string {
  return cards
    .filter(
      (c) =>
        c.tvdbId == null &&
        c.episodeId == null &&
        (!tmdb ||
          !c.childId ||
          c.childId === `tmdb-${tmdb}` ||
          (typeof c.childId === 'string' && c.childId.endsWith(`:tmdb-${tmdb}`))),
    )
    .map((c) => c.id)
    .sort()
    .join(',');
}

export function spokenLine(label: string, codes: readonly string[] | undefined): string {
  if (!codes?.length) {
    return '';
  }
  return `${label}: ${codes.slice(0, 4).map(language).join(', ')}${
    codes.length > 4 ? ` +${String(codes.length - 4)}` : ''
  }`;
}

export function asMoviesPayload(raw: unknown): TypedMoviesPayload | undefined {
  if (!raw || typeof raw !== 'object') {
    return undefined;
  }
  const obj = raw as Partial<TypedMoviesPayload>;
  if (typeof obj.radarr !== 'boolean' || !Array.isArray(obj.movies)) {
    return undefined;
  }
  return obj as TypedMoviesPayload;
}
