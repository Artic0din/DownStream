# Choose a source for each episode

Services carry different seasons of a series, and a saved link can miss new episodes available elsewhere.
DownStream will discover sources automatically and choose a source for each episode. A saved match identifies a listing without restricting the series to that service.

## What changes for managed series

Adding a series to Sonarr leaves automatic downloads off. **Start Managing** turns them on without requiring a service choice.
Existing managed series will use automatic selection too. Keep their saved matches, custom episode numbering, and preferences.
A saved Disney+ match for *9-1-1* still identifies the correct listing when another service carries a newer season.

## Which sources can compete

Accept confident matches automatically. If a match is ambiguous or episode access is uncertain, show **Needs Confirmation** on that service.
Exclude the uncertain result from automatic downloads and continue with verified alternatives.
Check access for each episode. Include subscriptions, purchases the user already owns, and free episodes. Skip offers that require payment.

Users can change service priority or exclude services for a series. Choosing a source for one download leaves those preferences unchanged.

## Keep availability current

Discover sources when the user selects **Start Managing** and refresh them daily. Allow manual refresh at any time.
At each scheduled sync, recheck episodes due for download even if the daily results are still fresh.

## Show coverage and quality together

Replace the single service card on the series page with **Available Services**. Keep overrides in **Series Settings**.
List each matched service once in priority order. Group its sources under that row, keeping each listing's coverage, quality, and episode numbering separate.

One service can carry every season at different qualities. Group consecutive seasons only when their displayed quality estimates agree.
For example, a single service covering nine seasons could show both of these lines.

- Seasons 1–4 · 720p
- Seasons 5–9 · 1080p

Start a new range after a gap or a change in quality. Never fill an unknown season with a neighbouring season's quality.
Label sampled quality as an estimate and verify the individual episode before downloading.
When verified episodes on the same listing differ in quality within a season, show **Mixed Quality** for that season.
Expanding the season shows the quality of each checked episode.

## Show what each check established

Show **Available** with the winning service and quality when a verified copy meets the requirements.
If a service check fails, retry it automatically. For automatic downloads, use the best verified alternative immediately, even if a higher priority service failed.

If no verified copy qualifies, explain what prevented the download.

- Show **Check incomplete** for failed checks and **Needs Confirmation** for unresolved matches or access.
- For a listed copy that fails a requirement, show the reason, such as **720p · Below minimum** or **Required audio unavailable**.
- Reserve **Unavailable** for a completed search in which no eligible source carries the episode. Offers requiring a new payment do not count.

## Download the best acceptable copy now

An episode can appear on one service days before another. Download the best acceptable copy now. Always enforce required languages.
When a quality ladder is set, only consider copies that meet one of its steps.
If no copy qualifies, wait and check again. For example, skip a 720p release when the lowest acceptable step is 1080p.

Compare acceptable copies in order, using each successive criterion only to break a tie.

| Quality ladder | Ranking order |
| --- | --- |
| Streaming profile | Quality tier, then stream score (or score first when selected), then service priority, resolution, dynamic range and bitrate |
| Existing ladder | Ladder step, service priority, resolution, dynamic range, bitrate |
| Unset | Resolution, dynamic range, service priority, bitrate |

An empty priority list gives every service equal priority. Use alphabetical service order for any remaining tie between services.
If two listings on the same service tie, prefer a verified saved match. If the edition is ambiguous, ask for confirmation before using it.

If an automatically selected source fails, try the next acceptable source in order.
If the user explicitly chose a source for this download, stop on failure and offer alternatives.

## Require approval to replace an existing file

Discover upgrades automatically and always ask before replacing a file.

- With a [streaming profile](../web/streaming-profiles.md), compare verified tracks with the file on disk.
  Honour the profile's targets, minimum gain and audio-only and service-only switches, including within a tier.
  Missing evidence cannot justify replacing a file.
- With an existing quality ladder, suggest a quality upgrade for a better ladder step.
- Without a ladder, suggest a higher resolution or, at equal resolution, a better dynamic range.

Without a streaming profile, for equal quality, suggest a service change only if the user enabled service upgrades and explicitly prefers the new service.
Equal quality means the same ladder step or, without a ladder, the same resolution and dynamic range.
Bitrate alone and alphabetical order can break a tie for a first download. Neither justifies a replacement.

## Keep release scoring separate

An existing file can have a release name and group that a streaming listing lacks.
Keep future release scoring separate from the quality ladder and service priority. A missing score says nothing about quality.
Streaming profiles score listed tracks and services. They use no release parser or release scoring rules.

## Episode access in bundled services

A series match, account sign-in, catalogue entry, manifest or list of tracks alone cannot establish access.
The adapters below use the existing signed-in playback response for the requested episode. They make no extra requests.
The embedded engine serializes the episode after the adapter checks playback. Only `availability.access` and `availability.paid` can cross that boundary.

| Service | Evidence required for automatic selection |
| --- | --- |
| Apple TV+ and iTunes | Apple confirms `isEntitledToPlay` for the exact canonical episode ID in the chosen catalogue. A subscription needs Apple-hosted HLS. An iTunes purchase needs an owned redownload offer or a purchase entitlement with Apple-hosted HLS. A show or season purchase alone never qualifies an episode. |
| Disney+ | A single episode playback action identifies the resource. The signed-in playback request for that resource returns a complete stream. Trailer actions do not qualify. |
| Stan | The programme lookup identifies that episode. The account receives a stream lease with media for that programme and the session stays current. |
| Binge | The account receives a playback lock and playback details for the episode asset. |
| Hayu | The episode's authenticated release response contains a release ID and a complete concurrency lock. Anonymous catalogue availability cannot qualify a title. |
| Prime Video | Web playback requires an unambiguous full-title action for the episode and a video-on-demand session handoff. TV playback requires the account's playback envelope and the main title in the playlist. Acquisition offers and preview actions do not qualify. |
| HBO Max | The signed-in playback response for the episode edit contains one main video and its primary manifest. |
| 7plus | The signed-in on-demand playback response returns media for the exact episode reference. |
| SBS On Demand | The signed-in stream response for the media ID supplies an episode stream with matching season and episode numbers. |
| 10 Play | The signed-in playback endpoint issues an `X-DAI-AUTH` authorization for the episode. Stream identifiers alone do not qualify. |

Four adapters still report **Needs Confirmation**. ABC iview signs the programme for a device and 9Now uses a Brightcove player policy.
Neither response identifies the viewer's entitlement or explicitly marks the episode free.
Netflix returns manifest data without a separate episode access decision. Paramount+ supplies a catalogue streaming URL without confirming access for the account.

An exact episode check can resolve an unknown listing. A denial always wins. A paid offer needs its own explicit grant.
Every requested part must match the listing and qualify independently. Sampling one episode leaves the others unchecked.
Correcting a listing or its numbering changes what gets checked. It never grants access.
These checks establish eligibility for selection only. They do not test licence issuance or whether a download will finish.
