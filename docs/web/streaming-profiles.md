# Streaming profiles

Open **Settings → Download Profiles**. Choose a preset to start a draft or open a saved profile to edit it.
To convert an existing priority, open **Settings → Downloads → Quality**, choose the priority and select
**Convert to Download Profile**. Priorities keep their original order, fallback and Off behaviour until you save.

1. Put formats you consider equal in the same tier. Start at tier 1 and number tiers consecutively. Set the
   codec, dynamic range, heights and bitrate limits in kbps. For example, put 1080p HDR10 and HDR10+ in tier 1.
2. Choose required languages and compatibility checks. Required subtitles must include full dialogue. A forced
   track alone cannot qualify. You can still select forced subtitles in Choose Tracks. A Dolby Vision fallback check needs evidence of an HDR base in the listed stream.
3. Select shared rules. Editing a rule changes every profile that uses it, including copies. Give a match positive
   or negative points, or reject it. Set a minimum score if you want to rule out low scores.
4. Choose a library movie or a series and episode under **Test profile**, then select **Test Profile**. The test
   checks the services with your draft. It saves nothing and starts no download.
5. Create or save the profile. Open **Quality Assignments** and assign it under **Used By**. Default applies to TV.
   Movies can follow it, use another priority or be Off. You can override it for an individual movie, series or
   season. A separate Sonarr instance can set its own priority.

## How DownStream chooses

Quality tier first compares scores within the best eligible tier. Highest score compares all eligible tiers
and uses tier to break a tie. Existing service and track preferences settle remaining ties. A rule contributes
once to the selected stream. DownStream does not combine points from competing audio tracks. For a multipart
episode the same download filters must work across its parts. Access restrictions and rejection rules always win.

Use service tags such as `NF`, `AMZN` and `ATVP`, audio codecs such as `EC3` (Dolby Digital Plus), video codecs
such as `HEVC`, ranges such as `HDR10P` (HDR10+), and language tags such as `en` or `fr-CA`. Use `true` or `false`
for Atmos and original audio. A bitrate rule can be limited to a height and codec. Above and below are exclusive.
Disc, release-group, filename and repack scoring are outside these profiles. See [ADR 0001](../adr/0001-automatic-series-source-selection.md).

### Worked example

With 1080p Quality HDR, HEVC (+100), DD+ (+200), 5.1 or better (+150), original audio (+300)
and English subtitles (+100) give each service 850 points.

- Netflix HDR10 at 5 Mbps adds 50 for **900**.
- Amazon HDR10+ at 7 Mbps adds 75 and 300 for **1,225**.
- Apple TV+ HDR10 at 9 Mbps with Atmos adds 100, 150 and 500. The total is **1,600**.

Change HDR10+ from 300 to 676 and Amazon wins by one point. A stream below 3 Mbps loses 250 points.
Stereo loses 200 points.

## Before downloading

Season results are estimates based on sampled tracks. Check the individual episode or movie for the actual
selection, score breakdown, rejected services and available alternatives. An unknown score means a fact was
missing. DownStream checks the reviewed tracks again before queuing. If the recommendation changes, review it again.
Automatic can try other reviewed streams if a download fails. Choosing a specific listing limits the download
to that listing. If Radarr replaces a movie after your search, search again to review the new file.

Turn on **Suggest upgrades** to compare against library file metadata. You can allow audio-only and service-only
improvements separately. Minimum gain is inclusive. When both a target tier and score are set, suggestions stop
once the file meets both and includes the required languages. Missing evidence prevents an upgrade suggestion.
Approve episode replacements in **Upgrades**. For movies, **Search Services** marks the highest-ranked qualifying
improvement as recommended. Choose **Upgrade** to approve it or **Redownload** to replace the file manually.
