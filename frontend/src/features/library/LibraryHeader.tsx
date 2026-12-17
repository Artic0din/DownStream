import { useRouter } from '@tanstack/react-router';
import { useEffect, type RefObject } from 'react';
import type { LibraryKind } from './libraryState';

export interface LibraryHeaderProps {
  readonly activeTab: LibraryKind;
  readonly hasRadarr: boolean;
  readonly headingRef?: RefObject<HTMLHeadingElement | null>;
}

export function LibraryHeader({ activeTab, hasRadarr, headingRef }: LibraryHeaderProps) {
  const router = useRouter();

  useEffect(() => {
    if (hasRadarr) {
      void router.preloadRoute({ to: activeTab === 'series' ? '/movies' : '/series' });
    }
  }, [activeTab, hasRadarr, router]);

  const navigateTab = (tab: LibraryKind) => {
    if (tab === activeTab) {
      return;
    }
    void router.navigate({
      to: tab === 'movies' ? '/movies' : '/series',
      viewTransition: true,
    });
  };

  return (
    <header className="lib-header">
      <h1 ref={headingRef} className="large lib-h1" id="view-h" tabIndex={-1}>
        Library
      </h1>
      <div className="lib-tabs" role="group" aria-label="Library section">
        <button
          type="button"
          className={activeTab === 'series' ? 'lib-tab active' : 'lib-tab'}
          aria-pressed={activeTab === 'series'}
          aria-current={activeTab === 'series' ? 'page' : undefined}
          onClick={() => {
            navigateTab('series');
          }}
        >
          TV Shows
        </button>
        {hasRadarr ? (
          <button
            type="button"
            className={activeTab === 'movies' ? 'lib-tab active' : 'lib-tab'}
            aria-pressed={activeTab === 'movies'}
            aria-current={activeTab === 'movies' ? 'page' : undefined}
            onClick={() => {
              navigateTab('movies');
            }}
          >
            Movies
          </button>
        ) : null}
      </div>
    </header>
  );
}
