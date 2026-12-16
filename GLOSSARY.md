# DownStream

DownStream compares streaming services to find a suitable copy of an episode or movie.

## Language

**Managed series**:
A series the user has chosen for DownStream to monitor and download automatically.

**Source**:
A specific listing for a series or movie on a streaming service. One service can have several listings for the same title, each with its own coverage, quality, and numbering.

**Match**:
A link between a library title and a **Source** for that title. A match can be correct even when the service lacks a particular episode.

**Eligible source**:
A **Source** the user allows and can access without an extra payment for the requested episode or movie.

**Season coverage**:
The seasons and episodes a **Source** carries, including any gaps.

**Season quality estimate**:
The expected quality of a season on one **Source**, based on a sample episode. Individual episodes can differ.

**Mixed quality**:
A season in which verified episodes on the same **Source** differ in quality.

**Quality ladder**:
An ordered list of acceptable quality levels for an episode or movie. Several **Sources** can meet the same level.

**Service priority**:
The preferred order of streaming services for equally ranked **Sources**. With a **Quality ladder**, this preference applies within each step.
_Avoid_: Service ladder

**Fallback**:
The next acceptable **Source** for an episode when the first choice is missing or fails.

**Upgrade**:
A proposed replacement for a file on disk that improves picture quality or matches the current quality on a service with higher **Service priority**.
A streaming profile can also recommend a higher-scoring replacement within a tier, including an audio-only improvement when enabled.
