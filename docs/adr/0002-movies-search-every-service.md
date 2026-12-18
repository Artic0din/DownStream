# Movies search every configured service

A movie is not tied to a service. DownStream searches every configured service for it, shows every match with its quality, and ranks them the way [ADR 0001](0001-automatic-series-source-selection.md) ranks episode sources. The same movie often sits on several services at different qualities, and the right one changes over time, so choosing a service per movie would keep missing better copies.

## Considered Options

- **Choose a service per movie, like the original series setup.** Built first and dropped on 15 December 2026: it forced a guess before DownStream knew where the movie was or at what quality.
