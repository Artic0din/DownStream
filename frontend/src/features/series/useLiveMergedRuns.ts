import { useEffect, useState } from 'react';
import { useAppRuntime, useLiveRuns } from '../../app/index';
import type { MergedRunCard } from './types';

function mergeCards(
  streamed: readonly MergedRunCard[],
  waiting: readonly MergedRunCard[],
  left: readonly MergedRunCard[],
): MergedRunCard[] {
  const idsNow = new Set(streamed.map((c) => c.id));
  const epKeys = new Set(streamed.map((c) => `${c.instance ?? ''}:${String(c.episodeId ?? '')}`));
  return [
    ...streamed,
    ...waiting.filter((w) => !idsNow.has(w.id)),
    ...left.filter((l) => !epKeys.has(`${l.instance ?? ''}:${String(l.episodeId ?? '')}`)),
  ];
}

export function useLiveMergedRuns(): MergedRunCard[] {
  const runtime = useAppRuntime();
  const { runs } = useLiveRuns();
  const [merged, setMerged] = useState<MergedRunCard[]>(() => runs ?? []);

  useEffect(() => {
    let alive = true;
    let polls = 0;
    let timer = 0;
    let waiting: MergedRunCard[] = [];
    let left: MergedRunCard[] = [];
    let streamed: MergedRunCard[] = runtime.getLiveRunsSnapshot().runs ?? [];

    const emit = () => {
      if (alive) {
        setMerged(mergeCards(streamed, waiting, left));
      }
    };

    const poll = () => {
      const mine = ++polls;
      window.clearTimeout(timer);
      const scheduleMore = (hadError = false) => {
        if (alive && mine === polls && (hadError || waiting.length > 0 || left.length > 0)) {
          timer = window.setTimeout(poll, 3000);
        }
      };

      void runtime.http.request<MergedRunCard[]>('/api/runs?live=1').then(
        (cards) => {
          if (!alive || mine !== polls) {
            return;
          }
          const now = cards.filter((c) => Boolean(c.waiting));
          const nowIds = new Set(now.map((c) => c.id));
          left = waiting.filter((w) => !nowIds.has(w.id));
          waiting = now;
          emit();
          scheduleMore(false);
        },
        () => {
          scheduleMore(true);
        },
      );
    };

    let lastIds: string | null = null;
    const stop = runtime.live.subscribe((cards, nextQueue) => {
      const nextSig = [nextQueue, ...cards.map((c) => c.id).sort()].join(',');
      streamed = cards;
      if (nextSig !== lastIds) {
        lastIds = nextSig;
        poll();
      }
      emit();
    });

    poll();

    return () => {
      alive = false;
      polls += 1;
      window.clearTimeout(timer);
      stop();
    };
  }, [runtime]);

  return merged;
}
