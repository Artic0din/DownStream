import { Link } from '@tanstack/react-router';
import { useAppState, useCounts } from '../../app/index';
import { Icon } from '../../ui/index';

export function HomeScreen() {
  const { state, hasRadarr } = useAppState();
  const { counts } = useCounts();
  const seriesCount = state?.series?.length ?? 0;
  const activeCount = counts ? counts.running + counts.queued : 0;

  return (
    <div className="home-grid">
      <div className="titlebar">
        <h1 className="large" id="view-h" tabIndex={-1}>
          Home
        </h1>
      </div>

      <section aria-labelledby="home-quick-h">
        <div className="sec">
          <h2 id="home-quick-h">Library</h2>
        </div>
        <div className="group">
          <Link className="cell go" to="/series">
            <div>
              <div className="t">TV Shows</div>
              <div className="s num">
                {seriesCount === 1 ? '1 show' : `${String(seriesCount)} shows`}
              </div>
            </div>
            <span className="trail">
              <Icon name="chev" className="chev" />
            </span>
          </Link>
          {hasRadarr ? (
            <Link className="cell go" to="/movies">
              <div>
                <div className="t">Movies</div>
                <div className="s">Browse Radarr movies</div>
              </div>
              <span className="trail">
                <Icon name="chev" className="chev" />
              </span>
            </Link>
          ) : null}
          <Link className="cell go" to="/schedule">
            <div>
              <div className="t">Schedule</div>
              <div className="s">Upcoming episodes and releases</div>
            </div>
            <span className="trail">
              <Icon name="chev" className="chev" />
            </span>
          </Link>
          <Link className="cell go" to="/downloads">
            <div>
              <div className="t">Downloads</div>
              <div className="s num">
                {activeCount > 0 ? `${String(activeCount)} active` : 'No active downloads'}
              </div>
            </div>
            <span className="trail">
              <Icon name="chev" className="chev" />
            </span>
          </Link>
        </div>
      </section>
    </div>
  );
}
