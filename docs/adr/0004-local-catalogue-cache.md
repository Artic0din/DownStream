# Browse from a local catalogue and artwork cache

Library pages, posters and episode details come from DownStream's own SQLite database and artwork cache, kept current by background delta sync from Sonarr and Radarr. Browsing never waits on a live Sonarr or Radarr call. Library data rarely changes once it exists, and only new additions need syncing, while live calls made every page slower than Plex or Silo on the same network.

## Consequences

- A title added in Sonarr or Radarr appears after the next sync, not instantly.
