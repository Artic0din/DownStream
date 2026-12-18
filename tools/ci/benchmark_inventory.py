#!/usr/bin/env python3
"""Print the offline benchmark inventory with the project's test and frontend dependencies.

Run ``uv run --group test python tools/ci/benchmark_inventory.py`` after the frontend install.
Each ID names an unmeasured case. Source entry points include conditional and shared UI,
so they are candidates for a journey, never proof of reachability or permission to run live.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "frontend/src"
BETA = ROOT / "tests/web/beta"
ROUTER = "frontend/src/router/router.tsx"
Entry = dict[str, Any]


def _case(key: str, source: str, label: str, completion: str, **fields: Any) -> Entry:
    return {
        "id": key,
        "source": source,
        "label": label,
        "completion": completion,
        "environment": "isolated",
        "status": "unmeasured",
        **fields,
    }


def _registries() -> dict[str, Any]:
    """Inspect real mounts in a fresh interpreter. Never start the app, resolve a request or load a device."""
    sys.path.insert(0, str(BETA))
    import test_beta_late_answers as beta
    from beta_harness import episodes
    from downstream.server import create_app
    from downstream.web import web

    def mounted(remote: bool) -> dict[tuple[str, str], Entry]:
        data = Path(os.environ["DOWNSTREAM_DATA"])
        app = create_app(
            ui_routes=web.UI_ROUTES,
            v1_routes=web.V1_ROUTES,
            ui_middlewares=(),
            v1_middlewares=(),
            ui_security_headers=web.security_headers,
            serve_cfg={"remote_only": remote},
            enable_dashboard=True,
            enable_docs=True,
            wvd_devices=[data / "fixture.wvd"],
            prd_devices=[data / "fixture.prd"],
        )
        found = {}
        for route in app.router.routes():
            if route.method == "HEAD":  # aiohttp adds these to GET declarations.
                continue
            path = route.resource.canonical
            family = app["_route_families"].get(route.resource)
            if not family:
                family = next(
                    value
                    for prefix, value in app["_subapp_families"].items()
                    if path == prefix or path.startswith(prefix + "/")
                )
            key = (route.method, path)
            if key in found:
                raise ValueError(f"Duplicate mount {key}")
            pattern = route.resource.get_info().get("pattern")
            found[key] = dict(
                family=family,
                method=route.method,
                path=path,
                handler=route.handler.__name__,
                pattern=pattern.pattern if pattern else re.escape(path),
            )
        return found

    full, remote = mounted(False), mounted(True)
    combined = full | remote
    for key, entry in combined.items():
        entry["remote_only"] = key in remote
        entry["full"] = key in full
    params = {**beta.PARAMS, "episodeId": str(episodes(1)[2]["id"])}
    # The late-answer helper fills both numeric series tokens with the TVDB ID.
    views = [
        re.sub(r"(?<=/episodes/)\d+$", params["episodeId"], view).replace("/profiles/0", "/profiles/1")
        for pattern, _ in beta.ROUTES
        for view in beta.every(pattern)
    ]
    return {"endpoints": [value for _, value in sorted(combined.items())], "params": params, "views": views}


def _backend() -> dict[str, Any]:
    # Importing web modules in the caller can read its install or bind globals to the wrong test fixture.
    with tempfile.TemporaryDirectory(prefix="benchmark-inventory-") as folder:
        env = {"HOME": folder, "DOWNSTREAM_DATA": folder, "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        script = (
            "import contextlib,json,sys\n"
            "from tools.ci.benchmark_inventory import _registries\n"
            "with contextlib.redirect_stdout(sys.stderr): data = _registries()\n"
            "print(json.dumps(data))"
        )
        return json.loads(subprocess.check_output([sys.executable, "-c", script], cwd=ROOT, env=env))


def _endpoints(rows: list[Entry]) -> tuple[list[Entry], list[Entry]]:
    sources = {
        "ui": "downstream/web/web.py",
        "v1": "downstream/web/web.py",
        "downloader_api": "downstream/downloader/core/api/routes.py",
        "dashboard": "downstream/downloader/core/api/routes.py",
        "docs": "downstream/server.py",
        "playready_cdm": "downstream/downloader/core/server_runtime.py",
        "widevine_cdm": "downstream/downloader/core/server_runtime.py",
    }
    apis: list[Entry] = []
    assets: list[Entry] = []
    for row in rows:
        family, method, path = row["family"], row["method"], row["path"]
        asset = row["handler"] in {"index", "dist_asset", "static_file"} and family == "ui"
        group = "asset" if asset else "api"
        label = row["handler"].strip("_").replace("_", " ").capitalize()
        goal = f"Verify the expected {method} status and response content for the requested fixture."
        if path in {"/api/runs/live", "/api/terminal"} or path.endswith(("/events", "/channel")):
            goal = "Receive the first valid current event or message without waiting for the connection to close."
        (assets if asset else apis).append(
            _case(
                f"{group}:{method} {path}",
                sources[family],
                label,
                goal,
                optional=family in {"dashboard", "docs", "widevine_cdm", "playready_cdm"},
                **row,
            )
        )
    return apis, assets


# A populated destination needs its own positive signal. These are additional to the common paint/interaction gate.
_GOALS = {
    "/": "The selected title, Catch-up, Upgrades and device totals and the upcoming rows match the fixture.",
    "/series": "The series count and visible posters match the seeded library.",
    "/series/$tvdb": "The requested series, season rows and available services are current.",
    "/series/$tvdb/episodes": "The managed series shows the expected season and selectable episodes.",
    "/series/$tvdb/episodes/$episodeId": "Episode 1003, its parent series and episode actions match the fixture.",
    "/series/$tvdb/setup": "The requested series opens at Available Services with its matching controls.",
    "/movies": "Movie count, visible posters and filters match the Radarr fixture.",
    "/movies/$tmdb": "The selected movie and its service availability match the fixture.",
    "/schedule": "The selected dates and scheduled titles match the local calendar.",
    "/downloads": "Current jobs, progress and history match the seeded runs.",
    "/downloads/waiting": "Expected pending imports and their review actions are visible.",
    "/downloads/log/$run": "The requested run and its seeded log lines are visible.",
    "/downloads/catchup": "The expected missing episodes and selection actions are visible.",
    "/downloads/upgrades": "The expected upgrade groups and review controls are populated.",
    "/downloads/stats": "The selected period shows the seeded totals and breakdowns.",
    "/downloads/languages": "Language checks show the expected results and available actions.",
    "/services": "Configured services display current sign-in states and actions.",
    "/services/devices": "Device count, names, statuses and routes match the isolated fixture.",
    "/settings": "The expected settings sections and current summaries are visible.",
    "/settings/connections": "Saved connections and worker rows match the configuration.",
    "/settings/downloads": "Current download preferences and quality links are available.",
    "/settings/automation": "Saved automation and sync intervals populate the form.",
    "/settings/availability": "Current availability settings populate the form.",
    "/settings/maintenance": "Current maintenance settings and actions are available.",
    "/settings/account": "Account and session controls reflect current permissions.",
    "/settings/display": "Display preferences match the saved values.",
    "/settings/quality": "Quality assignments and existing ladder names match the fixture.",
    "/settings/quality/new": "An editable new quality priority is open.",
    "/settings/quality/$ladder": "The selected ladder name and ordered steps are editable.",
    "/settings/profiles": "Saved profiles and the expected presets are listed.",
    "/settings/profiles/$ladder": "The selected saved profile has its current name, rules and Duplicate action.",
    "/settings/profiles/new/$preset": "The selected preset populates the new profile editor.",
    "/settings/audio": "Saved audio languages and language selection controls are available.",
    "/settings/options": "Download options reflect the saved defaults and service overrides.",
    "/settings/downloader": "Downloader settings and current status are available.",
    "/settings/backups": "Expected backups and their restore and download actions are listed.",
    "/settings/notifications": "Saved destinations and quiet hours are visible.",
    "/inbox": "The notification bell is open over Home with the expected inbox entries.",
    "$": "The invalid path redirects to Home with current library content.",
}


def _routes(frontend: Entry, registries: Entry) -> list[Entry]:
    rules = frontend["rules"]
    params = registries["params"]
    if set(frontend["children"]) != set(frontend["routes"]):
        raise ValueError("Mounted router children and declared routes disagree")
    patterns = {spec["pattern"] for spec in frontend["routes"].values()}
    if patterns != set(_GOALS):
        raise ValueError(f"Router paths and benchmark goals disagree on {sorted(patterns ^ set(_GOALS))}")
    routes = []
    for name in frontend["children"]:
        spec = frontend["routes"][name]
        pattern = spec["pattern"]
        values = {**params, "ladder": "1"} if pattern == "/settings/profiles/$ladder" else params
        path = re.sub(r"\$(\w+)", lambda m, values=values: values[m[1]], pattern)
        fallback = pattern == "$"
        if fallback:
            path = "/benchmark-unknown"
            label, screen = "Fallback to Home", "home"
        else:
            matches = [(label, screen) for rx, label, screen in rules if re.fullmatch(rx, path)]
            if len(matches) != 1:
                raise ValueError(f"{pattern} matched {len(matches)} rules in routeMeta.ts")
            label, screen = matches[0]
            label = frontend["settings"].get(path, label)
        requires = {
            "/settings/profiles/$ladder": "Saved streaming profile at index 1 from profiles.templates()",
            "/settings/quality/$ladder": "Built-in legacy ladder at index 0",
            "/downloads/log/$run": "Failed run from beta_harness.seed_downloads",
            "/inbox": "Seeded inbox over Home",
        }.get(pattern, "Populated isolated library with Sonarr and Radarr")
        routes.append(
            _case(
                f"route:{name}",
                ROUTER,
                label,
                _GOALS[pattern],
                kind="fallback" if fallback else "destination",
                hash="#" + path,
                expected_hash="#/" if fallback else "#" + path,
                screen=screen,
                requires=requires,
                **spec,
            )
        )
    services = next(r for r in routes if r["pattern"] == "/services")
    routes.append(
        {
            **services,
            "kind": "variant",
            "id": "route:services-signin",
            "label": "Services sign-in",
            "hash": "#/services?" + params["query"],
            "requires": "Isolated signed-out DSNP fixture",
            "completion": "Services removes the query and opens the requested sign-in sheet with a usable prompt.",
        }
    )
    if Counter(row["hash"] for row in routes if row["kind"] != "fallback") != Counter(registries["views"]):
        raise ValueError("Mounted paths and expanded routeMeta.ts views disagree")
    # The browser harness stamps its run ID on import. Use that exact seed when running inside the harness.
    if harness := sys.modules.get("beta_harness"):
        log = next(row for row in routes if row["pattern"] == "/downloads/log/$run")
        log["hash"] = log["expected_hash"] = "#/downloads/log/" + harness.FAILED_RUN
    return routes


# Use the project's TypeScript parser so JSX expressions, multiline attributes, comments and test fixtures
# cannot masquerade as entry points. Only read source trees, never evaluate application code.
_SCAN = r"""
const ts = require('typescript');
const fs = require('node:fs');
const result = {routes: {}, rules: [], settings: {}, children: [], entries: [], screens: {}, states: {}};
const prop = (obj, key) => obj?.properties?.find(p => p.name?.getText() === key)?.initializer;
const value = n => n?.text ?? n?.getText();
const words = name => name.replace(/([a-z])([A-Z])/g, '$1 $2');
function caption(n) {
    if (!n) return '';
    if (ts.isStringLiteralLike(n) || ts.isJsxText(n)) return n.text.trim();
    if (ts.isTemplateExpression(n))
        return [n.head.text, ...n.templateSpans.map(part => part.literal.text)].join(' ').replace(/\s+\?/g,'?').trim();
    if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken)
        return caption(n.left) || caption(n.right);
    if (ts.isConditionalExpression(n)) return [caption(n.whenTrue), caption(n.whenFalse)].filter(Boolean).join(' or ');
    if (ts.isJsxExpression(n) || ts.isParenthesizedExpression(n)) return caption(n.expression);
    if (ts.isJsxElement(n) && !['select','form','dialog','Sheet'].includes(n.openingElement.tagName.getText()))
        return n.children.map(caption).filter(Boolean).join(' ');
    return '';
}
function destination(n) {
    if (!n) return '';
    if (ts.isCallExpression(n)) {
        if (n.expression.getText() === 'buildSignInHref') return '/services?signin={value}&return={value}';
        return n.expression.expression?.getText() || n.expression.getText();
    }
    if (ts.isObjectLiteralExpression(n)) return 'to';
    if (ts.isTemplateExpression(n) && n.head.text === '#' && n.templateSpans.length === 1)
        return value(n.templateSpans[0].expression);
    if (ts.isTemplateExpression(n))
        return [n.head.text, ...n.templateSpans.map(part => part.literal.text)].join('{value}');
    return value(n);
}
const files = fs.readdirSync('src', {recursive:true}).filter(p => /\.tsx?$/.test(p) && !/\.(test|spec|d)\.tsx?$/.test(p));
for (const file of files.sort()) {
    const path = 'src/' + file;
    const tree = ts.createSourceFile(path, fs.readFileSync(path, 'utf8'), ts.ScriptTarget.Latest, true);
    if (tree.parseDiagnostics.length) throw Error('Cannot parse ' + path);
    let settings;
    function visit(n, owner) {
        if ((ts.isFunctionDeclaration(n) || ts.isFunctionExpression(n)) && n.name) {
            owner = n.name.text;
            if (/^[A-Z].*(Screen|View)$/.test(owner)) result.screens[owner] = 'frontend/' + path;
            if (owner === 'createSettingsSectionRoute') {
                const route = n.body.statements.find(ts.isReturnStatement).expression.arguments[0];
                settings = {pattern:destination(prop(route,'path')), component:prop(route,'loader').expression.text};
            }
        }
        if (ts.isArrowFunction(n) && ts.isVariableDeclaration(n.parent) && /^handle/.test(n.parent.name.getText()))
            owner = n.parent.name.getText();
        const add = (group, tag, label, target) => {
            const line = tree.getLineAndCharacterOfPosition(n.getStart()).line + 1;
            result.entries.push({group, tag, owner, line, source:'frontend/' + path, label:label || words(owner), target});
        };
        function link(tag, expr) {
            if (!expr || expr.kind === ts.SyntaxKind.NullKeyword) return;
            if (ts.isConditionalExpression(expr)) {
                link(tag, expr.whenTrue);
                link(tag, expr.whenFalse);
                return;
            }
            if (ts.isParenthesizedExpression(expr) || ts.isJsxExpression(expr)) return link(tag, expr.expression);
            if (ts.isArrowFunction(expr)) return link(tag, expr.body);
            if (ts.isBinaryExpression(expr) && expr.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken)
                return link(tag, expr.right);
            const target = destination(expr).replace(/^#/, '');
            if (target && !/^(https?:|\/api\/)/.test(target)) add('transitions', tag, words(owner), target);
        }
        if (ts.isVariableDeclaration(n)) {
            const name = n.name.getText(), init = n.initializer;
            if (/^(href|nextHash|targetHash|targetPath|backTo|listPath|\w+Href)$/.test(name) &&
                init && !ts.isCallExpression(init) && init.getText().includes('/') && file !== 'router/router.tsx')
                link('destination', init);
            if (file === 'router/router.tsx' && init && ts.isCallExpression(init)) {
                const callee = init.expression.getText(), arg = init.arguments[0];
                if (callee === 'createRoute') {
                    const pattern = prop(arg, 'path').text;
                    const component = prop(arg, 'loader')?.expression?.text;
                    if (pattern === '$' && !prop(arg, 'beforeLoad').getText().includes('redirectToHome()'))
                        throw Error('Unexpected fallback');
                    if (pattern === '/services' && !['signin','return'].every(k =>
                        prop(arg,'validateSearch').getText().includes("'" + k + "'"))) throw Error('Services query changed');
                    if (pattern === '/inbox' && !prop(arg,'component').getText().includes('openBell()'))
                        throw Error('Inbox overlay changed');
                    result.routes[name] = {pattern, component:pattern === '$' ? 'HomeScreen' : component};
                } else if (callee === 'createSettingsSectionRoute') {
                    result.routes[name] = {...settings, pattern:settings.pattern.replace('{value}',arg.text)};
                } else if (callee === 'rootRoute.addChildren') {
                    result.children = arg.elements.map(child => child.getText());
                }
            }
            if (file === 'app/routeMeta.ts' && name === 'ROUTE_RULES') {
                for (const [rx, meta] of init.elements.map(r => r.elements))
                    result.rules.push([rx.text.slice(1,-1), prop(meta,'label').text, prop(meta,'screen').text]);
            }
            if (file === 'app/routeMeta.ts' && name === 'SETTINGS_PART_LABELS')
                for (const p of init.properties) result.settings[p.name.text] = p.initializer.text;
        }
        if (ts.isTypeAliasDeclaration(n) && ['SetupStep','BellTab','BellSubview','ActiveOverlay'].includes(n.name.text)) {
            result.states[n.name.text] = n.type.types.map(t => t.literal?.text ??
                t.members.find(m => m.name.text === 'kind').type.literal.text);
        }
        if (ts.isJsxOpeningElement(n) || ts.isJsxSelfClosingElement(n)) {
            const tag = n.tagName.getText();
            const attrs = Object.fromEntries(n.attributes.properties.filter(ts.isJsxAttribute).map(a =>
                [a.name.getText(), a.initializer]));
            const dataKey = Object.keys(attrs).find(k => k.startsWith('data-'));
            const label = caption(attrs.label) || caption(attrs['aria-label']) || caption(attrs.title) ||
                (ts.isJsxOpeningElement(n) && caption(n.parent)) || caption(attrs.name) || caption(attrs.placeholder) ||
                caption(attrs['aria-labelledby']) || caption(attrs.id) || caption(attrs[dataKey]) || dataKey ||
                caption(attrs.className) || words(tag);
            const role = caption(attrs.role);
            if (/^(button|a|Link|input|select|textarea|summary|form|GoRow)$/.test(tag) ||
                /^(button|link|tab|option|switch|checkbox|menuitem|radio)$/.test(role) ||
                Object.keys(attrs).some(k => /^on(Click|Submit|Change|KeyDown|PointerDown|ContextMenu|TouchStart)$/.test(k)))
                add('controls', tag, label);
            if (/(Dialog|Sheet|Modal)$/.test(tag) || ['dialog','LibraryContextMenu','SeriesMatchPanel'].includes(tag) ||
                ['dialog','alertdialog'].includes(role))
                add('dialogs', tag, tag === 'Sheet' && !caption(attrs.title) ? words(owner) : label);
            if (['a','Link','GoRow'].includes(tag) && !attrs.target) link(tag, attrs.to || attrs.href);
        }
        if (ts.isPropertyAssignment(n) && ['to','href'].includes(n.name.getText()) &&
            !ts.isCallExpression(n.parent.parent) && n.initializer.getText().includes('/'))
            link('destination', n.initializer);
        if (ts.isBinaryExpression(n) && n.operatorToken.kind === ts.SyntaxKind.EqualsToken) {
            if (n.left.getText().endsWith('location.hash')) link('hash', n.right);
            if (['targetHash','targetPath'].includes(n.left.getText())) link('destination', n.right);
        }
        if (ts.isCallExpression(n)) {
            const call = n.expression.getText().split('.').at(-1);
            if (['confirm','alert','prompt'].includes(call)) {
                const title = caption(prop(n.arguments[0], 'title'));
                add('dialogs', call, title.length > 1 ? title : 'Confirm selection');
            }
            if (call === 'navigate' || call === 'redirect') link(call, prop(n.arguments[0], 'to') || n.arguments[0]);
            if (call === 'navigateTo') link(call, n.arguments[0]);
            if (call === 'replaceState' || call === 'pushState') link(call, n.arguments[2]);
            if (['setBellTab','setBellSubview'].includes(call)) link(call, n.arguments[0]);
            if (['back','goBackTo','forward','openBell','openGlobalSearch','openCommandPalette',
                 'closeBell','closeGlobalSearch','closeCommandPalette'].includes(call))
                add('transitions', call, words(call), call === 'goBackTo' ? 'back' : call);
        }
        ts.forEachChild(n, child => visit(child, owner));
    }
    visit(tree, file.split('/').at(-1).split('.')[0]);
}
process.stdout.write(JSON.stringify(result));
"""


def _frontend() -> Entry:
    return json.loads(subprocess.check_output(["node", "-e", _SCAN], cwd=SRC.parent))


def _words(name: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).replace("-", " ").replace("_", " ")


def _entry_points(entries: list[Entry], routes: list[Entry]) -> dict[str, list[Entry]]:
    groups: dict[str, list[Entry]] = {"dialogs": [], "controls": [], "transitions": []}
    by_path = {re.sub(r"\$\w+", "{value}", r["pattern"]): r for r in routes if r["kind"] == "destination"}
    by_path["/services?signin={value}&return={value}"] = next(r for r in routes if r["kind"] == "variant")
    seen: Counter[str] = Counter()
    for entry in entries:
        group, label = entry.pop("group"), " ".join(entry.pop("label").split())
        source = entry.pop("source")
        owner = entry["owner"]
        if group == "transitions":
            target = re.sub(r"\$\w+", "{value}", entry["target"])
            if target.startswith("/"):
                route = by_path[target]
                entry["route"] = route["id"]
                label = f"{_words(owner)} to {route['label']}"
                goal = route["completion"]
            else:
                label = f"{_words(owner)} · {_words(target)}"
                goal = "Verify the selected destination, current content, scroll position and input focus."
        elif group == "dialogs":
            if label != _words(owner):
                label = f"{_words(owner)} · {label}"
            goal = "The expected dialog is open, populated and focused with usable actions and dismissal."
        else:
            label = f"{_words(owner)} · {label}"
            goal = "The control is operable and its requested change is visible in the current view."
        action = re.sub(r"[^a-z0-9]+", "-", entry.get("target", label.split(" · ", 1)[-1]).lower()).strip("-")
        prefix = f"{group[:-1]}:{source.removeprefix('frontend/src/')}:{owner}:{entry['tag']}:{action}"
        seen[prefix] += 1
        groups[group].append(_case(f"{prefix}:{seen[prefix]}", source, label, goal, **entry))
    return groups


def _screens(frontend: Entry, routes: list[Entry]) -> list[Entry]:
    screens = []
    for component, source in frontend["screens"].items():
        destinations = [row["id"] for row in routes if row["component"] == component]
        label = _words(component)
        screens.append(
            _case(
                f"screen:{component}",
                source,
                label,
                f"{label} displays expected fixture content and accepts the intended input.",
                component=component,
                routes=destinations,
            )
        )
    return screens


def _overlays(states: Entry) -> list[Entry]:
    goals = {
        "command-palette": ("CommandPalette", "Search is focused with the appropriate commands for this context."),
        "global-search": ("GlobalSearchModal", "Search is focused and the expected library results are selectable."),
        "bell": ("NotificationBell", "The correct category, counts and notification rows are usable."),
        "progress": ("FloatingProgress", "The current job and progress match the latest fixture event."),
    }
    cases = []
    for name in [*states["ActiveOverlay"], "progress"]:
        if name != "none":
            component, goal = goals[name]
            cases.append(
                _case(
                    f"overlay:{name}", f"frontend/src/app/{component}.tsx", _words(component), goal, component=component
                )
            )
    return cases


def _workflows(states: Entry) -> list[Entry]:
    cases: list[Entry] = []

    def add(source: str, name: str, goal: str) -> None:
        cases.append(
            _case("workflow:" + name, "frontend/src/" + source, _words(name).capitalize(), goal, kind="scenario")
        )

    for step in states["SetupStep"]:
        add(
            "features/auth/SetupWizardScreen.tsx",
            "setup-" + step,
            f"Setup reaches {step} with the expected draft, validation state and available next action.",
        )
    add(
        "app/SessionGate.tsx",
        "signin",
        "The sign-in form accepts input and valid sign-in restores the requested destination.",
    )
    add(
        "app/SessionGate.tsx",
        "expired",
        "Private content disappears and the expired-session notice and sign-in form are visible.",
    )
    add("app/SessionGate.tsx", "unreachable", "The connection failure and operable Retry action replace loading.")
    add(
        "app/NavigationContext.tsx",
        "stale-chunk",
        "Activity offers an update after a stale chunk while preserving the draft.",
    )
    add(
        "app/FloatingProgress.tsx",
        "progress",
        "A new event advances the correct job without replacing unrelated content.",
    )
    add(
        "app/FloatingProgress.tsx",
        "reconnect",
        "Retry reconnects and the latest progress is visible without duplicates.",
    )
    add(
        "app/CommandPalette.tsx",
        "command-palette",
        "The chosen keyboard command reaches its named destination and moves focus.",
    )
    add(
        "app/GlobalSearchModal.tsx",
        "global-search",
        "Matching movies and series are selectable and Back restores query and focus.",
    )
    for tab in states["BellTab"]:
        add("app/NotificationBell.tsx", "inbox-" + tab, f"The bell shows the current {tab} contents and actions.")
    for view in states["BellSubview"]:
        add(
            "app/NotificationBell.tsx",
            "inbox-" + view,
            f"The expected activity {view} panel displays current sync data.",
        )
    add(
        "features/downloads/RunLogView.tsx",
        "run-log",
        "The selected run shows current lines without losing scroll or selection.",
    )
    add(
        "features/downloads/DownloadsScreen.tsx",
        "mobile-log",
        "The narrow log opens for the selected run and Back restores history.",
    )
    add(
        "features/downloader/DownloaderScreen.tsx",
        "downloader-log",
        "The downloader log panel shows the expected latest lines.",
    )
    add(
        "app/AppShell.tsx",
        "mobile-navigation",
        "The selected phone tab opens the right screen and marks the active destination.",
    )
    add("app/AppShell.tsx", "sidebar", "The selected sidebar link stays visible and marks the active destination.")
    add("app/AppShell.tsx", "back-focus", "Back restores the previous scroll offset and focus to the invoking item.")
    add("ui/drag.ts", "sheet-drag", "A cancelled drag returns the sheet to rest and preserves input.")
    add("ui/drag.ts", "sheet-dismiss", "A dismissing flick closes the sheet and restores focus to its opener.")
    for library, screen in (("series", "SeriesScreen"), ("movies", "MoviesScreen")):
        source = f"features/{library}/{screen}.tsx"
        for action, goal in (
            ("filter", "The expected local matches, filter chips and count are current."),
            ("sort", "The first and last visible results follow the selected ordering."),
            ("grid", "The expected titles are displayed in the poster grid."),
            ("list", "The expected titles are displayed in list rows."),
            ("deep-scroll", "The targeted deep row and its decoded artwork are visible and selectable."),
            ("back", "Returning from detail restores the selected title, filters, scroll and focus."),
        ):
            add(source, f"{library}-{action}", goal)
    add("ui/EmptyState.tsx", "empty", "The intentional empty state appears with no old rows.")
    add("app/SessionGate.tsx", "denied", "The denied action is unavailable and protected content is hidden.")
    add("features/devices/DevicesScreen.tsx", "partial", "Device rows remain available after a route lookup fails.")
    add("ui/FailedScreen.tsx", "error", "The injected failure produces the expected error and usable recovery action.")

    # A test is an executable source of steps and assertions, not a successful timed sample.
    for path in sorted(BETA.glob("test_*.py")):
        if path.name.startswith("test_benchmark_"):
            continue
        source = str(path.relative_to(ROOT))
        for fn in ast.parse(path.read_text(encoding="utf8")).body:
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test_"):
                label = _words(fn.name.removeprefix("test_")).capitalize()
                cases.append(
                    _case(
                        f"beta:{path.stem}:{fn.name}",
                        source,
                        label,
                        f"Verify the assertions in {fn.name} against its isolated fixture.",
                        kind="test",
                        line=fn.lineno,
                        test=f"{source}::{fn.name}",
                    )
                )
    return cases


def inventory() -> Entry:
    """Collect source coverage without opening a socket, starting a server or assigning timings."""
    frontend, backend = _frontend(), _backend()
    routes = _routes(frontend, backend)
    apis, assets = _endpoints(backend["endpoints"])
    sections = {
        "routes": routes,
        "apis": apis,
        "assets": assets,
        "screens": _screens(frontend, routes),
        "overlays": _overlays(frontend["states"]),
        **_entry_points(frontend["entries"], routes),
        "workflows": _workflows(frontend["states"]),
    }
    gaps = [row["id"] for rows in sections.values() for row in rows]
    if len(gaps) != len(set(gaps)):
        raise ValueError("Duplicate inventory IDs")
    return {
        "version": 1,
        "ui_completion": (
            "First presented frame with verified current content, counts and expected sections, decoded visible artwork "
            "and operable controls. Reject placeholders, busy states, wrong destinations and unexpected errors or empty "
            "results. Record DOM readiness and end of motion separately."
        ),
        **sections,
        "gaps": gaps,
    }


if __name__ == "__main__":
    print(json.dumps(inventory(), indent=2, ensure_ascii=False))
