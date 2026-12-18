"""Populated browser destinations. Each locator is specific to the intended content."""

import json
from dataclasses import dataclass
from urllib.parse import unquote

from tools.ci.benchmark_fixture import catch_up_fanart, profile_titles


def _catch_up_checks(scale, text):
    # The episode list can render without the separately loaded catalogue.
    fanart = catch_up_fanart(scale)
    return f"""
        const visibility = {{ opacityProperty: true, visibilityProperty: true }};
        const operable = el => el?.matches(':enabled') && !el.closest('[inert]') &&
            el.checkVisibility(visibility) && getComputedStyle(el).pointerEvents !== 'none';
        if (target.innerText.trim() !== {text} || !operable(root.querySelector('#cu-days'))) return false;
        const cards = root.querySelectorAll('.scard[data-tvdb]');
        if (cards.length !== {len(fanart)}) return false;
        const expectedArt = {json.dumps(fanart)};
        const seen = new Set();
        let targetVisible = false;
        for (const card of cards) {{
            const id = card.dataset.tvdb;
            if (!Object.hasOwn(expectedArt, id) || seen.has(id)) return false;
            seen.add(id);
            const rect = card.getBoundingClientRect();
            if (rect.bottom <= 0 || rect.top >= innerHeight) continue;
            const image = card.querySelector('.sc-art img');
            const button = card.querySelector('button[data-expand]');
            if (!operable(button) || button.dataset.expand !== id) return false;
            if (!image || image.getAttribute('src') !== expectedArt[id] ||
                !image.checkVisibility(visibility)) return false;
            const art = image.getBoundingClientRect();
            if (!art.width || !art.height || art.bottom <= 0 || art.top >= innerHeight ||
                art.right <= 0 || art.left >= innerWidth) return false;
            if (card.contains(target)) targetVisible = true;
        }}
        return targetVisible;
    """


def _profile_ready(journey, shell):
    from downstream.web.profiles import templates

    key = journey.url.rsplit("/", 1)[1]
    if journey.name == "profile-new":
        name = unquote(key)
        heading = journey.text
        wrong_editor = "form.querySelector('select[name=preset]')?.value !== name"
    else:
        legacy_ladder_count = 1
        template_index = int(key) - legacy_ladder_count
        name = templates()["quality_ladders"][template_index]["name"]
        heading = name
        wrong_editor = f"target.innerText.trim() !== {json.dumps(journey.text)}"
    titles = profile_titles(journey.scale, radarr_configured=journey.radarr_configured)
    titles[""] = "Choose a title"
    return f"""(() => {{
        const expected = {json.dumps(titles, separators=(",", ":"))};
        const name = {json.dumps(name)};
        let checked, valid;
        const changes = new MutationObserver(() => checked = null);
        function complete(select) {{
            if (select.querySelector(':disabled, [hidden], [inert], [aria-disabled="true"]')) return false;
            const seen = new Set();
            for (const option of select.options) {{
                const id = option.value;
                if (expected[id] !== option.label || seen.has(id)) return false;
                seen.add(id);
            }}
            return true;
        }}
        return () => {{
            {shell}
            const form = root.querySelector('#f-profile');
            if (form?.querySelector('input[aria-label="Name"]')?.value !== name || {wrong_editor}) return false;
            if (root.querySelector('h1')?.innerText.trim() !== {json.dumps(heading)} ||
                root.querySelector('[data-refused]')?.hasChildNodes()) return false;
            const select = form.querySelector('select[name=title]');
            if (!select?.matches(':enabled') || select.closest('[inert], [aria-disabled="true"]') ||
                !select.offsetWidth || !select.offsetHeight ||
                !select.checkVisibility({{ opacityProperty: true, visibilityProperty: true }}) ||
                getComputedStyle(select).pointerEvents === 'none' || select.options.length !== {len(titles)}) return false;

            // A same-count edit can precede the mutation callback in the current task.
            if (checked !== select || changes.takeRecords().length) {{
                changes.disconnect();
                valid = complete(select);
                checked = select;
                changes.observe(select, {{ subtree: true, childList: true, attributes: true, characterData: true }});
            }}
            return valid;
        }};
    }})()"""


@dataclass(frozen=True)
class Journey:
    name: str
    path: str
    url: str
    selector: str
    text: str
    budget: int
    count: int = 0
    scale: int = 1
    radarr_configured: bool = True

    def ready_js(self):
        # A URL change alone can leave the previous view mounted while a chunk loads.
        expected = json.dumps("#/" if self.name == "fallback" else self.url.split("?")[0])
        selector = json.dumps(self.selector)
        shell = f"""
            if ((location.hash || '#/') !== {expected}) return false;
            const target = document.querySelector({selector});
            if (!target?.getClientRects().length) return false;
            const root = target.closest('dialog,main') || target;
            if (root.querySelector('[data-lazy-fallback], .sk, [aria-busy="true"], .spin')) return false;
        """
        if self.name in {"profile-edit", "profile-new"}:
            return _profile_ready(self, shell)
        text = json.dumps(self.text)
        check = _catch_up_checks(self.scale, text) if self.name == "catch-up" else "return true;"
        return f"""() => {{
            {shell}
            const content = target.matches('[role="log"]') ? target : root;
            if (!content.innerText.includes({text}) || /Checking…|Checking upcoming releases…|Loading notifications…/.test(root.innerText)) return false;
            if (target.matches('.lib-open')) {{
                const filter = location.hash === '#/movies' ? 'Filter Movies' : 'Filter TV Shows';
                if (!root.querySelector('input[aria-label="' + filter + '"]')) return false;
                if (root.querySelector('.lib-pos-text')?.innerText !== 'Title 1 of {self.count}') return false;
                if (root.querySelectorAll('.lib-open').length < 48 || !target.querySelector('img')) return false;
            }}
            {check}
        }}"""


def journey_table(run_id, profile_index=1, *, scale=1):
    # The two ladder types have separate editors but share the settings array.
    params = {
        "$tvdb": "900001",
        "$episodeId": "1003",
        "$tmdb": "700001",
        "$run": run_id,
        "$ladder": "0",
        "$preset": "1080p%20Quality%20HDR",
    }
    journeys = []

    def add(name, path, selector, text, budget=50, *, query=""):
        url = "#" + path + query
        if name == "profile-edit":
            url = url.replace("$ladder", str(profile_index))
        for token, value in params.items():
            url = url.replace(token, value)
        count = {"tv": 359, "movies": 1101}.get(name, 0) * scale
        journeys.append(Journey(name, path, url, selector, text, budget, count, scale))

    add("home", "/", '.home-metrics [href="#/services/devices"] .num', "active", 300)
    add("tv", "/series", "main .lib-open", "TV Shows")
    add("series", "/series/$tvdb", ".series-head .detail-meta", "Harbor Lights", 100)
    add("episodes", "/series/$tvdb/episodes", ".ep-list .ep-main", "Episode 3", 100)
    add("episode", "/series/$tvdb/episodes/$episodeId", "[data-found] .opt24", "S01E03", 100)
    add("series-setup", "/series/$tvdb/setup", "[data-listing]", "Harbor Lights")
    add("movies", "/movies", "main .lib-open", "Movies")
    add("movie", "/movies/$tmdb", ".detail-page [data-search]", "The Long Harbor", 100)
    add("schedule", "/schedule", "[data-schedule-key]", "Schedule")
    add("downloads", "/downloads", ".hfilters", "Downloads")
    add("waiting", "/downloads/waiting", ".leftrow", "Ready to Import")
    add(
        "run-log", "/downloads/log/$run", f'pre[role="log"][id="log-{run_id}"]', "Download failed: session expired", 100
    )
    # Catch-up sorts oldest first. This seeded series leads both fixture sizes.
    add("catch-up", "/downloads/catchup", '.scard[data-tvdb="900143"] .sc-t', "Twilight Drive 0143")
    add("upgrades", "/downloads/upgrades", ".pickrow", "Upgrades")
    add(
        "statistics",
        "/downloads/stats",
        'table[aria-labelledby="st-w"] tbody tr:nth-child(8) th[scope="row"]',
        "Downloaded",
    )
    add("languages", "/downloads/languages", '[data-aq="add"][data-ep="1001"]', "Add the French audio track?")
    add("services", "/services", '[data-service="ATVP"]', "Apple TV+")
    add(
        "service-signin",
        "/services",
        'dialog[open] input[name="response"]',
        "Disney+",
        query="?signin=DSNP&return=%23%2Fseries",
    )
    add("devices", "/services/devices", ".devcols .dev .svc-h", "On This Server")
    add("settings", "/settings", '.settings a[href="#/settings/account"]', "Account")
    for part, label in (
        ("connections", "Sonarr"),
        ("downloads", "Minimum Free Disk"),
        ("automation", "Sync Every"),
        ("availability", "Recheck Every"),
        ("maintenance", "History Days"),
        ("account", "Account & Security"),
        ("display", "Appearance"),
    ):
        add("settings-" + part, "/settings/" + part, ".settings .group", label)
    add("quality", "/settings/quality", "[data-ser]", "Quality Priorities")
    add("quality-new", "/settings/quality/new", ".lsteps .step", "New Quality Priority")
    add("quality-edit", "/settings/quality/$ladder", ".lsteps .step", "1080p")
    add("profiles", "/settings/profiles", 'a[href*="/profiles/new/"]', "Presets")
    add("profile-edit", "/settings/profiles/$ladder", '[data-act="duplicate"]', "Duplicate")
    add("profile-new", "/settings/profiles/new/$preset", "[data-formats]", "New Download Profile")
    add("audio", "/settings/audio", "main .group", "Accepted")
    add("options", "/settings/options", "main textarea", "Global Defaults")
    add("downloader", "/settings/downloader", "main .group", "Running Since")
    add("backups", "/settings/backups", "main .field", "Automatic")
    add("notifications", "/settings/notifications", "main .group", "Destinations")
    add("inbox", "/inbox", "dialog.bell-panel[open] .bell-copy", "Notifications")
    add("fallback", "/benchmark-unknown", '.home-metrics [href="#/services/devices"] .num', "active")
    return journeys
