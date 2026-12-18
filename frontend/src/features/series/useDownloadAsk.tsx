import { useCallback, useRef, useState } from 'react';
import { useAppRuntime, useAppState } from '../../app/index';
import {
  ProfileReviewSheet,
  plural,
  type DownloadPreviewBody,
  type ProfileReport,
} from '../../ui/index';
import { asAppState } from './seriesHelpers';

export interface AskDownloadOptions {
  sonarr?: string;
  retry?: boolean;
  replace?: boolean;
  files?: (episodeIds: number[]) => Record<string, number>;
  service?: string;
  listingId?: string;
  options?: Record<string, unknown>;
  bypassLadder?: boolean;
  upgrade?: boolean;
}

export interface AskDownloadResult {
  queued: number[];
  job: string | undefined;
  refusal: string;
  words: string;
}

interface PendingReview {
  body: DownloadPreviewBody;
  reports: ProfileReport[];
  resolve: (groups: DownloadPreviewBody[]) => void;
}

export function useDownloadAsk() {
  const runtime = useAppRuntime();
  const { state: rawState, svc } = useAppState();
  const state = asAppState(rawState);
  const [review, setReview] = useState<PendingReview | null>(null);
  const reviewRef = useRef<PendingReview | null>(null);

  const settleReview = useCallback((groups: DownloadPreviewBody[]) => {
    const current = reviewRef.current;
    if (!current) {
      return;
    }
    reviewRef.current = null;
    setReview(null);
    current.resolve(groups);
  }, []);

  const reviewDownload = useCallback(
    async (body: DownloadPreviewBody): Promise<DownloadPreviewBody[]> => {
      const reports = await runtime.http.request<ProfileReport[]>('/api/profiles/preview', {
        method: 'POST',
        body,
      });
      if (!reports.length) {
        return [body];
      }
      return new Promise<DownloadPreviewBody[]>((resolve) => {
        const next: PendingReview = { body, reports, resolve };
        reviewRef.current = next;
        setReview(next);
      });
    },
    [runtime],
  );

  const ask = useCallback(
    async (
      ids: number[] | number[][],
      opts: AskDownloadOptions = {},
    ): Promise<AskDownloadResult> => {
      const {
        sonarr = '',
        retry = false,
        replace = false,
        files,
        service = '',
        options,
        bypassLadder = false,
        upgrade = false,
      } = opts;
      const batches: number[][] = Array.isArray(ids[0])
        ? (ids as number[][])
        : [ids as number[]];
      const queued: number[] = [];
      let refusal = '';
      let job: string | undefined;
      const hasProfile = Boolean(state?.config.quality_ladders?.some((l) => Boolean(l.profile)));

      for (const episodeIds of batches) {
        if (!episodeIds.length) {
          continue;
        }
        const body: DownloadPreviewBody = {
          episodeIds,
          ...(sonarr ? { sonarr } : {}),
          ...(retry ? { retry } : {}),
          ...(replace ? { replace } : {}),
          ...(service ? { service } : {}),
          ...(opts.listingId ? { listing_id: opts.listingId } : {}),
          ...(options ? { options } : {}),
          ...(bypassLadder ? { bypass_ladder: true } : {}),
          ...(files ? { episodeFileIds: files(episodeIds) } : {}),
          ...(upgrade ? { profile_upgrade: true } : {}),
        };
        try {
          const groups = hasProfile ? await reviewDownload(body) : [body];
          if (!groups.length) {
            break;
          }
          for (const group of groups) {
            const numericIds = group.episodeIds.map(Number);
            const finalGroup: DownloadPreviewBody = files
              ? { ...group, episodeFileIds: files(numericIds) }
              : group;
            const res = await runtime.http.request<{ job_id?: string } | null>('/api/ui/download', {
              method: 'POST',
              body: finalGroup,
            });
            if (res?.job_id) {
              job = res.job_id;
            }
            queued.push(...numericIds);
          }
        } catch (caught: unknown) {
          refusal = caught instanceof Error ? caught.message : String(caught);
          break;
        }
      }

      const words = [
        queued.length > 0 ? `${plural(queued.length, 'episode', 'episodes')} queued` : '',
        refusal,
      ]
        .filter(Boolean)
        .join('. ');

      return { queued, job, refusal, words };
    },
    [reviewDownload, runtime, state],
  );

  const reviewSheet = (
    <ProfileReviewSheet
      open={review !== null}
      body={review?.body ?? null}
      reports={review?.reports ?? []}
      resolveServiceName={svc}
      onConfirm={(groups) => {
        settleReview(groups);
      }}
      onClose={() => {
        settleReview([]);
      }}
    />
  );

  return { ask, reviewSheet };
}
