import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

I18N = Path(__file__).resolve().parents[1] / "unshacklarr" / "static" / "i18n"
HOLE = re.compile(r"\{\d+\}")
CORE = Path(__file__).resolve().parents[1] / "unshacklarr" / "static" / "js" / "core.js"
NEEDED_CATEGORIES = {
    "ru": {"one", "few", "many", "other"},
    "fr": {"one", "other"},
    "pt-BR": {"one", "other"},
}  # beyond "1 x" and "{0} xs"
ABBREVIATED = {
    "ru": {"{0} days", "{0} hours"}
}  # "{0} дн.", "{0} ч": right for every number, whatever the sentence
CHANGED_ERROR_TEXTS = {
    "Find it on {0}",
    "Could not start unshackle serve with {0}: {1}",
    "Season {0} will be downloaded from {1}. Select Save, then check again.",
    "This page is out of date. Reload it, then make your change again.",
    "DownStream cannot read this file: check its permissions, or replace it",
    "Add cookies for {0}",
    "Enter a profile name.",
    "This profile already has a cookie file. Pick another name, or use Replace on that file.",
    "Replace {0}",
    "(ref {0})",
    "1 cookie",
    "1 day",
    "1 needs sign-in",
    "1 series",
    "1 service confirmed",
    "1 service needs attention",
    "Add an option",
    "Check {0} in Settings › Services & Devices › Services",
    "Checking the services…",
    "Checking the sign-ins…",
    "Clear cache and sign-ins",
    "Credentials",
    "Delete partial downloads",
    "Delete {0}",
    "Delete {0} from Unshackle's cookies folder?",
    "Dismiss",
    "Downloads will fail unless you add a cookie file, or set its username and password in unshackle.yaml.",
    "Downloads will fail unless you add a cookie file.",
    "Failing: {0}",
    "Fix sign-in",
    "HTTP {0}:",
    "Its downloads will fail: replace them in Settings › Services & Devices › Services.",
    "Loading the downloads…",
    "Loading the week…",
    "Main",
    "Month",
    "Next week",
    "Managed on that server",
    "Needed to clear one service's cache in Settings › Downloading › Download options › Per service. Empty: DownStream asks Unshackle, which works when both run on this computer.",
    "Needed to manage them in Settings › Services & Devices › Services. Empty: DownStream asks Unshackle, which works when both run on this computer.",
    "No series",
    "No service is known yet. Unshackle lists them once it answers.",
    "No service known yet",
    "Not needed",
    "Pairing",
    "Replace them before they expire, in Settings › Services & Devices › Services.",
    "Previous week",
    "Request failed",
    "Review services",
    "Services",
    "Show series",
    "Sign-in status",
    "Signs in with",
    "Subtitles: {0}",
    "Test this series below: a URL the service no longer knows, or a sign-in to renew in Settings › Services & Devices › Services.",
    "The push service refused the message",
    "The sign-in check could not reach Unshackle.",
    "The sign-ins could not be checked.",
    "DownStream answered HTTP {0}{1}. Try again.",
    "DownStream can't be reached. Check that it is running, then try again.",
    "DownStream could not send this notification. Check its log.",
    "DownStream did not answer after {0} s. Try again.",
    "DownStream is set up",
    "Unshackle's cache is deleted, sign-ins included: every service signs in again the next time it downloads.",
    "Used by",
    "Week",
    "updated {0}",
    "{0} cookies",
    "{0} could not be reached. Check the DownStream log.",
    "{0} days",
    "{0} redirects to {1}, which is not unshackle serve's: check its address in Settings › Connections › Unshackle",
    "{0} redirects to {1}{2}: use that address for unshackle serve in Settings › Connections › Unshackle",
    "{0} need sign-in",
    "{0} not checked yet",
    "{0} refused Unshackle: its cookies may have expired. Update them in Settings › Services & Devices › Services.",
    "{0} services confirmed",
    "{0} services need attention",
    "{0} through Unshackle",
    "{0}. Check this service's sign-in/session in Unshackle.",
    "{0}: HTTP {1}: {2}",
    "1 device",
    "1 download",
    "1 earlier check",
    "1 hour",
    "1 key",
    "1 message",
    "1 missing episode",
    "1 more device",
    "1 option",
    "1 problem",
    "1 service",
    "1 upgrade",
    "3 hours before an episode comes out, its series is checked on its service: a refused sign-in, a missing CDM, or a URL with no episodes",
    "A service that signs in with a username and password (set in unshackle.yaml) needs no cookies.",
    "all downloading",
    "Changed",
    "Connected to Unshackle ({0})",
    "Delete the key? Programs using it will stop working",
    "Delete your own ladders?",
    "Delete {0}?",
    "Delete {0}? It is in use",
    "Deletes Unshackle's cache, sign-ins included: services sign in again next time",
    "Delivered",
    "Delivered: look for it, then Add.",
    "Devices (CDM)",
    "downloading",
    "Downloading {0}{1}: follow it in Activity",
    "Each download's output shows much more: Unshackle's debug log, every call to Sonarr, and the job as Unshackle reports it.",
    "Enter the Unshackle address",
    "Every other device is signed out and stops getting push notifications. This one stays signed in.",
    "Export the cookies from your browser while signed in to the service, as cookies.txt (Netscape) or JSON.",
    "from unshackle.yaml.",
    "from unshackle.yaml. Empty keeps the saved one.",
    "from unshackle.yaml. Leave empty to keep the saved key.",
    "Got a license ({0}), {1}. A service may still refuse this device.",
    "If sign-in fails, try these profiles in order.",
    "Imported",
    "Its path on the machine where Unshackle runs. Empty: the same path as above.",
    "Keeps the last {0} downloads, none older than {1}.",
    "Leave empty if the folder needs no sign-in.",
    "Managed where Unshackle runs",
    "No series is downloading yet.",
    "No sign-in required",
    "Not downloading",
    "Not out yet at the {0} {1}. Each check is in the output below.",
    "Now: a message when an episode is still missing {0} after airing.",
    "On another machine",
    "Others signed out",
    "Passwords match",
    "Reached: Sonarr {0}",
    "Reached: {0}",
    "Remove {0} from unshackle.yaml?",
    "Remove {0}?",
    "Reprovision {0}?",
    "Same title",
    "Season {0} is on {1} ({2}).",
    "Select {0}",
    "Session cookies have no expiry date: only a failed sign-in shows they are over",
    "Set for this service",
    "Show {0}, not in use",
    "Sign in first",
    "Sign in to continue.",
    "Sign in to the service in your browser.",
    "Sign out",
    "Sign out other devices",
    "Sign out other devices? They sign in again",
    "Sign-in failed on {0}: {1}",
    "Signed in on this device",
    "This file holds every secret Unshackle has (sign-ins, API keys). Enter your DownStream password to open it.",
    "DownStream reads {0}'s library: {1}",
    "Unshackle address",
    "Your settings and series stay as they are. Every device must sign in again.",
    "Your user key is shown on pushover.net once you sign in. Create an application there to get the API token.",
    "{0} came out on the service {1}{2}. Suggested release time: {3}",
    "{0} cleared from the history",
    "{0} devices",
    "{0} downloading again",
    "{0} downloads",
    "{0} earlier checks",
    "{0} has none of your {1}",
    "{0} has {1} of your {2}",
    "{0} in use not tested yet",
    "{0} kept",
    "{0} keys",
    "{0} may be better on {1}",
    "{0} messages",
    "{0} missing episodes",
    "{0} more devices",
    "{0} options",
    "{0} problems",
    "{0} tested{1}",
    "{0} that day{1}: select to change",
    "{0} to fix",
    "{0} upgrades",
    "{0} waiting for the end of the quiet hours",
    "{0}: signed in with the profile {1}",
    "{0}: {1} refused the sign-in, trying the profile {2}",
    "{0} refused the API key. Copy it again from Sonarr's Settings › General, then try again.",
    "{0} answered with an error. Check its address and Sonarr's log, then try again. ({1})",
    "{0} answers with errors",
    "Not connected",
}

# The sign-in lifecycle texts added since 1.5.0 ("DRM" and the Python "Traceback" line are not translated).
SIGN_IN_TEXTS = {
    "Approval",
    "Approvals · {0}",
    "Approve this device",
    "Authentication backend identity is unavailable",
    "Authentication backend is no longer configured",
    "Authentication cleanup is no longer available",
    "Authentication session is no longer available",
    "Authentication session is not on the configured backend",
    "Code: {0}",
    "Configure a {0} series before signing in",
    "Confirmed {0}",
    "Copy details",
    "Details copied",
    "Enter the requested response",
    "Invalid service or backend",
    "No authentication session is waiting",
    "Not checked yet",
    "Open: {0}",
    "Not signed in",
    "Renewing {0} session",
    "Repairing {0} session",
    "Service approval",
    "Sign-in cancelled",
    "Sign-in failed · {0}",
    "Sign-in needed",
    "Sign in again",
    "Signed in with {0}",
    "Signing in",
    "Submit",
    "The configured Unshackle does not support secure device approvals; update it before using this local core",
    "Unknown backend",
    "Could not cancel sign-in: {0}. Check that Unshackle is running, then try again.",
    "Could not start sign-in: {0}. Check that Unshackle is running, then try again.",
    "Unshackle did not accept the response: {0}. Check that Unshackle is running, then try again.",
    "Unshackle did not create an authentication session",
    "Waiting for {0} approval",
    "authentication rejected",
    "{0} failed · {1} · trying {2}",
    "{0} needs approval",
    "{0} rejected · trying {1}",
    "{0} services need approval",
    "{0} session available",
    "{0} session expired",
    "{0} session rejected",
    "{0} timed out",
}


def test_translations_fit_the_page():
    """Each language translates texts the page has, with no {n} the English lacks (it would show as is)."""
    english = json.loads((I18N / "en.json").read_text())
    for path in I18N.glob("*.json"):
        if path.name == "en.json":
            continue
        translated = json.loads(path.read_text())
        for key, value in translated.items():
            assert key in english, (
                f"{path.name}: {key!r} is not on the page (run tools/i18n/extract.py?)"
            )
            for text in value.values() if isinstance(value, dict) else [value]:
                assert isinstance(text, str) and text.strip(), (
                    f"{path.name}: {key!r} is empty"
                )
                assert set(HOLE.findall(text)) <= set(HOLE.findall(key)), (
                    f"{path.name}: {key!r} has a {{n}} of its own"
                )
        assert CHANGED_ERROR_TEXTS <= translated.keys(), (
            f"{path.name}: changed error text is untranslated"
        )


def test_every_language_translates_the_sign_in_texts_with_their_placeholders():
    english = json.loads((I18N / "en.json").read_text())
    assert SIGN_IN_TEXTS <= english.keys()
    for path in I18N.glob("*.json"):
        if path.name == "en.json":
            continue
        translated = json.loads(path.read_text())
        assert SIGN_IN_TEXTS <= translated.keys(), (
            f"{path.name}: {sorted(SIGN_IN_TEXTS - translated.keys())}"
        )
        for key in SIGN_IN_TEXTS:
            assert set(HOLE.findall(translated[key])) == set(HOLE.findall(key)), (
                f"{path.name}: {key!r} loses or adds a {{n}}"
            )


def test_every_language_names_the_episode_subtitle_chip():
    key = "+{0}: Show subtitles for {1}"
    for path in I18N.glob("*.json"):
        if path.name != "en.json":
            assert set(HOLE.findall(json.loads(path.read_text())[key])) == {
                "{0}",
                "{1}",
            }, path.name


def test_authentication_guidance_translates_without_changing_the_provider_reason():
    from unshacklarr import i18n

    message = "unshackle serve: HAYU (ref ef1b9f): Hayu playback failed: Invalid Token. Check this service's sign-in/session in Unshackle."
    translated = i18n.tr(message, "fr")
    assert "Vérifiez la connexion ou la session" in translated
    assert "HAYU (ref ef1b9f)" in translated and "Invalid Token" in translated
    internal = "Unshackle rejected the internal API key. Check the server API key in Settings › Connections › Unshackle."
    assert "clé API interne" in i18n.tr(internal, "fr")


def test_the_server_translates_a_notification(tmp_path, monkeypatch):
    from unshacklarr import i18n

    (tmp_path / "fr.json").write_text(
        json.dumps(
            {
                "Downloaded: {0}": "Téléchargé: {0}",
                "Imported by Sonarr.": "Importé par Sonarr.",
                "{0} failed": "{0} en échec",
                "3 parts": "3 parties",
            }
        )
    )
    monkeypatch.setattr(i18n, "FOLDER", tmp_path)
    i18n.catalog.cache_clear()
    assert (
        i18n.tr_lines("Downloaded: Silo S02E03\nImported by Sonarr.", "fr")
        == "Téléchargé: Silo S02E03\nImporté par Sonarr."
    )
    assert (
        i18n.tr("3 parts failed", "fr") == "3 parties en échec"
    )  # what fills {0} is translated too
    assert (
        i18n.tr("Something else", "fr") == "Something else"
        and i18n.tr("Downloaded: x", "en") == "Downloaded: x"
    )
    i18n.catalog.cache_clear()


def test_a_short_template_does_not_swallow_a_sentence(tmp_path, monkeypatch):
    from unshacklarr import i18n

    (tmp_path / "fr.json").write_text(
        json.dumps({"{0} ago": "il y a {0}", "{0} of {1}": "{0} sur {1}"})
    )
    monkeypatch.setattr(i18n, "FOLDER", tmp_path)
    i18n.catalog.cache_clear()
    assert (
        i18n.tr("5 min ago", "fr") == "il y a 5 min"
        and i18n.tr("3 of 6", "fr") == "3 sur 6"
    )
    long = "A download of this episode already waits in the downloads folder"
    assert i18n.tr(long, "fr") == long and i18n.tr(
        "Device certificate revoked (0x8004C065), tested 59 min ago", "fr"
    ).endswith("ago")
    i18n.catalog.cache_clear()


def test_a_hostile_line_cannot_make_translation_slow(tmp_path, monkeypatch):
    import time
    from unshacklarr import i18n

    (tmp_path / "fr.json").write_text(
        json.dumps(
            {
                "Seen {0} on {1} at {2} for {3} in {4} by {5}.": "Vu {0} sur {1} à {2} pour {3} dans {4} par {5}."
            }
        )
    )
    monkeypatch.setattr(i18n, "FOLDER", tmp_path)
    i18n.catalog.cache_clear()
    line = (
        "Seen " + " on at for in by" * 10_000 + " x" * 50_000
    )  # every piece there, many times, but not the final "."
    start = time.monotonic()
    assert i18n.tr(line, "fr") == line
    assert time.monotonic() - start < 1  # a regular expression took minutes on this
    assert (
        i18n.tr("Seen it on M6 at 9 for me in Paris by bus.", "fr")
        == "Vu it sur M6 à 9 pour me dans Paris par bus."
    )
    i18n.catalog.cache_clear()


@pytest.mark.parametrize("lang", ["de", "es", "fr", "it", "ja", "pt-BR", "ru", "zh-CN"])
def test_every_language_says_why_a_replace_kept_the_file_sonarr_imported(lang):
    """#570: a Replace that found another Sonarr file on import, its card and its notification, none of it in English."""
    from tools.i18n.extract import server_texts
    from unshacklarr import i18n

    said = server_texts((I18N.parents[1] / "sync.py").read_text())
    assert {
        "Not replaced: {0}",
        "Not replaced: {0}.",
        "Not better: {0}",
        "Not better: {0}.",
    } <= said.keys()  # whole texts
    why = "Not replaced: Sonarr imported another file for this episode while the replacement downloaded"
    for text in (why, why + "."):
        assert not re.search(
            r"Not replaced|Sonarr imported|replacement", i18n.tr(text, lang)
        ), (lang, i18n.tr(text, lang))


def test_the_extractor_does_not_backtrack_on_a_long_code_literal():
    import time
    from tools.i18n.extract import wanted

    line = "access-token " * 10_000 + "!"
    start = time.monotonic()
    assert wanted(line)
    assert time.monotonic() - start < 1


def test_translations_load_where_the_system_encoding_is_not_utf8(tmp_path, monkeypatch):
    # Windows before Python 3.15 reads a file as cp1252 unless told otherwise; the catalogues are UTF-8
    import pathlib
    from unshacklarr import i18n

    (tmp_path / "ja.json").write_text(
        json.dumps({"Downloaded: {0}": "東京でダウンロード: {0}"}, ensure_ascii=False),
        encoding="utf8",
    )
    read_text = pathlib.Path.read_text
    monkeypatch.setattr(
        pathlib.Path,
        "read_text",
        lambda self, encoding=None, *args, **kwargs: (  # newline: Python 3.13+
            read_text(self, encoding or "cp1252", *args, **kwargs)
        ),
    )
    monkeypatch.setattr(i18n, "FOLDER", tmp_path)
    i18n.catalog.cache_clear()
    assert i18n.tr("Downloaded: Silo", "ja") == "東京でダウンロード: Silo"
    i18n.catalog.cache_clear()


def counted_nouns() -> list[str]:
    """The many-form text of each counted noun of the page (COUNT in core.js): "{0} devices"."""
    block = re.search(r"const COUNT = \{(.*?)\n\};", CORE.read_text(), re.S).group(1)
    return ["{0} " + noun for noun in re.findall(r"`\$\{n\} ([^`]+)`", block)]


def test_a_language_with_more_plural_forms_has_a_text_for_each_of_them():
    nouns = counted_nouns()
    assert len(nouns) == 15
    for lang, needed in NEEDED_CATEGORIES.items():
        translated = json.loads((I18N / f"{lang}.json").read_text())
        for noun in set(nouns) - ABBREVIATED.get(lang, set()):
            forms = translated.get(noun)
            assert isinstance(forms, dict), (
                f"{lang}: {noun!r} has no text per plural category"
            )
            assert needed <= forms.keys(), (
                f"{lang}: {noun!r} lacks {sorted(needed - forms.keys())}"
            )


@pytest.mark.parametrize(
    "lang, expected",
    [
        (
            "ru",
            {
                1: "1 устройство",
                2: "2 устройства",
                5: "5 устройств",
                21: "21 устройство",
                11: "11 устройств",
                112: "112 устройств",
            },
        ),
        ("fr", {0: "0 appareil", 1: "1 appareil", 2: "2 appareils"}),
        ("pt-BR", {0: "0 dispositivo", 1: "1 dispositivo", 2: "2 dispositivos"}),
        ("de", {1: "1 Gerät", 2: "2 Geräte"}),
    ],
)
def test_the_server_picks_the_plural_form_of_the_language(lang, expected):
    from unshacklarr import i18n

    english = lambda n: "1 device" if n == 1 else f"{n} devices"
    assert {n: i18n.tr(english(n), lang) for n in expected} == expected


def page_translate(lang: str, expressions: list[str], setup: str = "") -> list[str]:
    """What the page's own tr() makes of each JavaScript expression (a string, or COUNT.device(2)), in this language."""
    return page_run(
        lang, setup + f"out = [{', '.join(expressions)}].map((text) => tr(text));"
    )


def page_run(lang: str, script: str):
    """What a script leaves in `out`, run after the page's own translation (core.js, from its catalogue to its last
    tr helper) in this language."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    source = CORE.read_text()
    code = "\n".join(
        re.search(pattern, source, re.M | re.S).group()
        for pattern in (
            r"^let T = null, TP = \[\];.*?(?=^const I18N_SKIP)",
            r"^const COUNT = \{.*?^\};",
        )
    )
    harness = f"""
const vm = require("vm"), fs = require("fs");
const box = {{ LANG: {json.dumps(lang)}, Intl, fs, path: {json.dumps(str(I18N / f"{lang}.json"))},
  S: {{ serviceNames: {{ ATVP: "Apple TV+", DSNP: "Disney+", STAN: "Stan" }}, services: ["Netflix", "Binge"] }} }};
vm.createContext(box);
vm.runInContext({json.dumps(code)} + `
if (LANG !== "en") {{ T = JSON.parse(fs.readFileSync(path, "utf8")); TP = templates(T); }}
` + {json.dumps(script)}, box);
console.log(JSON.stringify(box.out));
"""
    done = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_german_device_picker_translates_the_heading_without_matching_service_names_globally():
    src = (CORE.parent / "cookies-cdm.js").read_text()
    picker = re.search(r"^function cdmPicker\(.*?^\}", src, re.M | re.S).group()
    displayed = page_translate(
        "de",
        [
            'pick("Netflix")',
            'pick("Netflix", ["Disney+"])',
            'pick("default")',
            '"Device for Netflix"',
        ],
        picker
        + """
const cdmData = { devices: [], remote: [], map: {} };
const svcName = (service) => service;
const el = (_, props) => ({ value: "", children: [], ...props,
  replaceChildren(...nodes) { this.children = nodes; }, append(node) { this.children.push(node); },
});
let heading;
const cdmPopAt = (_, title) => { heading = tr(title.textContent); };
function pick(service, also) {
  cdmPicker({}, service, "", also);
  return heading;
}
""",
    )
    assert displayed == [
        "Gerät für Netflix",
        "Gerät für Netflix, Disney+",
        "Das Standardgerät",
        "Device for Netflix",
    ]


@pytest.mark.parametrize(
    "lang, expected",
    [
        ("ru", ["1 устройство", "2 устройства", "5 устройств", "21 устройство"]),
        ("en", ["1 device", "2 devices", "5 devices", "21 devices"]),
    ],
)
def test_the_page_picks_the_plural_form_of_the_language(lang, expected):
    assert (
        page_translate(lang, [f"COUNT.device({n})" for n in (1, 2, 5, 21)]) == expected
    )


SIGN_IN_LABELS = {
    "Sign-in failed · authentication rejected": "Échec de la connexion · authentification refusée",
    "Pairing failed · network · trying cookies": "Appairage en échec · network · essai de cookies",
    "Cookies rejected · trying pairing": "Cookies refusé · essai de pairing",
    "Waiting for pairing approval": "En attente de l'approbation (pairing)",
    "Signed in with cookies": "Connecté avec cookies",
}


def test_a_template_with_a_dot_separator_is_read_whole_before_its_pieces():
    from unshacklarr import i18n

    # "Sign-in failed" alone would match the older "{0} failed" and leave the rest of the line in English
    assert {text: i18n.tr(text, "fr") for text in SIGN_IN_LABELS} == SIGN_IN_LABELS
    assert page_translate("fr", [json.dumps(text) for text in SIGN_IN_LABELS]) == list(
        SIGN_IN_LABELS.values()
    )


def test_explicit_service_labels_translate_in_german():
    labels = [
        ("on", "Apple TV+"),
        ("Not on", "Netflix"),
        ("upgrade on", "Disney+"),
        ("No CDM for", "Stan"),
        ("Options of", "Binge"),
        ("Open", "Apple TV+"),
        ("Find it on", "Apple TV+"),
    ]
    assert page_translate(
        "de",
        [
            f"trWith({json.dumps(prefix + ' {0}')}, {json.dumps(service)})"
            for prefix, service in labels
        ],
    ) == [
        "bei Apple TV+",
        "Nicht bei Netflix",
        "Upgrade bei Disney+",
        "Kein CDM für Stan",
        "Optionen von Binge",
        "Apple TV+ öffnen",
        "Bei Apple TV+ suchen",
    ]


def test_raw_names_containing_a_service_are_not_translated_as_labels():
    titles = [
        "Open Netflix",
        "Open Apple TV+",
        "Not on Netflix",
        "Open an unrelated document",
    ]
    assert page_translate("de", list(map(json.dumps, titles))) == titles
    error = "Could not start unshackle serve with Python: Permission denied"
    assert page_translate("de", [json.dumps(error)]) == [
        "unshackle serve konnte mit Python nicht gestartet werden: Permission denied",
    ]


def test_a_superscript_number_picks_the_other_form_instead_of_failing():
    from unshacklarr import i18n

    assert i18n.pick({"one": "un", "other": "plusieurs"}, "fr", ["²"]) == "plusieurs"


def test_a_short_name_template_is_translated_whole_with_the_name_filled_in():
    """ "Test {0}" takes no name it has no text for when matched after the fact, so these labels are translated first, then filled."""
    shown = page_translate(
        "de",
        [
            'trWith("Test {0}", "Discord")',
            'trWith("Remove {0}", "ntfy")',
            'trWith("{0} value", "--quality")',
            'trWith("In schedule: {0}", "Abbott Elementary")',
            'trWith("Move {0} up", "Res.")',
            '"Test Discord"',
            'trWith("Move {0} up", tr("Subtitles"))',
            'trWith("Download {0} {1}", "Dateline NBC", "S02E01")',
        ],
    )
    assert shown == [
        "Discord testen",
        "ntfy entfernen",
        "Wert von --quality",
        "Im Kalender: Abbott Elementary",
        "Res. nach oben",
        "Test Discord",  # the same label matched after the fact stays English
        "Untertitel nach oben",
        "Dateline NBC S02E01 herunterladen",
    ]


def test_the_labels_that_name_an_item_are_translated_whole():
    js = {
        n: (CORE.parent / n).read_text()
        for n in (
            "activity.js",
            "core.js",
            "schedule.js",
            "series.js",
            "settings-options.js",
        )
    }
    for name, label in (
        ("core.js", '"{0} value"'),
        ("schedule.js", '"In schedule: {0}"'),
        ("series.js", '"Move {0} up", tr(c.label)'),
        ("series.js", '"Move {0} down", tr(c.label)'),
        ("settings-options.js", '"Test {0}"'),
        ("settings-options.js", '"Remove {0}"'),
        ("settings-options.js", '"Download backup from {0}"'),
        ("core.js", '"Language: {0}"'),
        ("activity.js", '"Download {0} {1}"'),
    ):
        assert f"trWith({label}" in js[name], (name, label)


def test_a_notification_address_is_named_by_its_app_in_the_language():
    """The row reads "Correo electrónico": its Test and Remove say the same, not "Probar E-mail"."""
    assert page_translate(
        "es",
        [
            'trWith("Test {0}", tr("E-mail"))',
            'trWith("Remove {0}", tr("E-mail") + " 2")',
        ],
    ) == ["Probar Correo electrónico", "Quitar Correo electrónico 2"]
    options = (CORE.parent / "settings-options.js").read_text()
    assert "const name = tr(appOf(t.url))" in options


def inbox_page() -> str:
    """inbox.js's rows and audio question, drawn as plain objects; shown() reads one as the page's translation leaves it,
    each text node translated once as it shows up."""
    src = (CORE.parent / "inbox.js").read_text()
    return (
        r"""
const el = (tag, props = {}, ...kids) => ({ tag, ...props, kids });
const LOCALE = LANG, ago = () => "", svcName = (service) => service;
S.series = [{ title: "Silo" }];
const shown = (n) => typeof n === "string" ? (/\p{L}/u.test(n) ? tr(n) : n) : "textContent" in n ? shown(String(n.textContent)) : n.kids.map(shown).join("");
const all = (n, test) => typeof n === "string" ? [] : [...(test(n) ? [n] : []), ...n.kids.flatMap((kid) => all(kid, test))];
const seen = (row) => ({ title: row.title === undefined ? null : tr(row.title), line: shown(all(row, (n) => n.tag === "p")[0]),
  links: all(row, (n) => n.tag === "a").map((a) => a.href) });
"""
        + src.split("const clearable")[0]
        + re.search(r"^function audioBox\(.*?^\}", src, re.M | re.S).group()
        + "\n"
    )


def inbox_rows(lang: str, items: list[dict]) -> list[dict]:
    """The Inbox's rows for these items as the page shows them in this language: hover title, second line, links."""
    return page_run(
        lang,
        inbox_page()
        + f"out = inboxGroups({json.dumps(items)}).map((g) => seen(inboxRow(g, 0)));",
    )


AT = "2026-11-30T09:00:00+00:00"
SILO = "/downloads/Silo S01E01"
DEEP = (
    "/volume1/media/downloads/"
    + "Silo.S01E03.2160p.WEB-DL.DDP5.1.Atmos.H.265/" * 7
    + "Silo.S01E03.mkv"
)
KEPT = {
    "at": AT,
    "level": "warning",
    "title": "Kept the existing file: Silo S01E01",
    "message": "Not better: the library has WEBDL-1080p (score 0), the download is WEBDL-720p (score 0).\n"
    f"The new download is in {SILO}; delete it or import it by hand.",
}
JOB = [
    {
        "at": AT,
        "level": "warning",
        "batch": "job1",
        "title": f"Still unavailable: Silo S01E0{n}",
        "message": message,
    }
    for n, message in (
        (5, "Aired 2026-11-20, still not on HULU (3 of 6 parts)."),
        (4, "Aired 2026-11-13, still not on HULU."),
    )
]
PREFIXED = [
    "Audio added: Silo S01E01",
    "Audio to add: Silo S01E01",
    "Downloaded, not imported: Silo S01E01",
    "Downloaded: Silo S01E01",
    "Episode order changed: Silo",
    "Failed: Silo S01E01",
    "Import needed: Silo S01E01",
    "Kept the existing file: Silo S01E01",
    "Kept without fr audio: Silo S01E01",
    "No fr audio yet: Silo S01E01",
    "No fr subtitles yet: Silo S01E01",
    "No programme found yet: Silo S01E01",
    "Not imported: Silo S01E01",
    "Not ready for its release: Silo S01E01",
    "Release time set: Silo",
    "Sign-in failed on HULU: Silo S01E01",
    "Still unavailable: Silo S01E01",
]


@pytest.mark.parametrize(
    "items, row",
    [
        pytest.param(
            [KEPT],
            {
                "title": "Silo öffnen",
                "links": [],
                "line": "Vorhandene Datei behalten · Nicht besser: die Bibliothek hat "
                f"WEBDL-1080p (Score 0), der Download ist WEBDL-720p (Score 0).\nDer neue Download liegt in {SILO}; "
                "lösche ihn oder importiere ihn manuell.",
            },
            id="two lines",
        ),
        pytest.param(
            [
                {
                    "at": AT,
                    "level": "success",
                    "title": "Downloaded, not imported: Silo S01E03",
                    "message": f"Download only: the file waits in {DEEP}. Import or delete it in Activity, Waiting in downloads.",
                }
            ],
            {
                "title": "Silo öffnen",
                "links": [],
                "line": f"Heruntergeladen, nicht importiert · Nur herunterladen: Die Datei wartet in "
                f"{DEEP}. Importiere oder lösche sie in Aktivität, Wartet in Downloads.",
            },
            id="a path of over 300 characters",
        ),
        pytest.param(
            [
                {
                    "at": AT,
                    "level": "error",
                    "title": "Unshackle is unreachable",
                    "message": "https://unshackle.lan:8888 redirects to https://sso.lan/login, which is not unshackle serve's: "
                    "check its address in Settings › Connections › Unshackle\nDownloads wait until it is back.",
                }
            ],
            {
                "title": None,
                "links": ["https://unshackle.lan:8888", "https://sso.lan/login"],
                "line": "https://unshackle.lan:8888 leitet auf https://sso.lan/login um. Das ist nicht die Adresse von unshackle serve. "
                "Prüfe die Adresse unter Einstellungen › Verbindungen › Unshackle.\nDownloads warten, bis es wieder da ist.",
            },
            id="links",
        ),
        pytest.param(
            JOB,
            {
                "title": "Silo öffnen",
                "links": [],
                "line": "Weiterhin nicht verfügbar · Auftrag · noch nicht bei HULU (3 von 6 Teilen).",
            },
            id="a job's episodes",
        ),
    ],
)
def test_a_german_inbox_row_says_what_happened_in_german_line_by_line(items, row):
    assert inbox_rows("de", items) == [row]


def test_a_german_audio_question_is_in_german():
    file = "Silo.S01E01.Freedom.Day.1080p.ATVP.WEB-DL.DDP5.1.Atmos.H.264-FLUX.mkv"  # its sentence over 300 characters
    text = (
        f"The fr audio is on HULU, but the file you have ({file}) doesn't say it comes from HULU. If its source is another one, "
        "the added audio may be a few seconds out of step; another team's release of the same stream is fine. "
        "Add the audio to it, or download the whole episode again?"
    )
    action = {
        "kind": "confirm-audio",
        "id": "audio:7",
        "episode": 7,
        "service": "HULU",
        "label": "Silo S01E01",
        "text": text,
    }
    assert page_run(
        "de",
        inbox_page()
        + f'out = shown(all(audioBox({json.dumps(action)}), (n) => n.className === "q")[0]);',
    ) == (
        f"Das Audio fr ist auf HULU, aber deine Datei ({file}) sagt nicht, dass sie von HULU stammt. Ist ihre Quelle eine andere, kann "
        "das hinzugefügte Audio einige Sekunden versetzt sein; ein Release eines anderen Teams desselben Streams passt. "
        "Audio hinzufügen oder die ganze Folge neu laden?"
    )


@pytest.mark.parametrize("lang", ["de", "es", "fr", "it", "ja", "pt-BR", "ru", "zh-CN"])
def test_every_language_tells_an_inbox_row_in_its_own_words(lang):
    """What happened (each title's own words, a job's too) and each line of the message: none of it left in English."""
    *kinds, kept, job = inbox_rows(
        lang,
        [
            *({"at": AT, "level": "info", "title": title} for title in PREFIXED),
            KEPT,
            *JOB,
        ],
    )
    for title, row in zip(PREFIXED, kinds):
        assert "{" not in row["line"] and row["line"] != title.split(": ")[0], (
            title,
            row,
        )
    english = [
        "Kept the existing file",
        "Not better",
        "the library has",
        "The new download",
        "delete it",
        "Still unavailable",
        "still not on",
        "parts",
        "Open",
    ]
    assert [
        word
        for word in english
        if word in kept["line"] + job["line"] + kept["title"] + job["title"]
    ] == []
    assert (
        kept["line"].count("\n") == 1
        and SILO in kept["line"]
        and "WEBDL-720p" in kept["line"]
    )
    assert "HULU" in job["line"] and "3" in job["line"] and "6" in job["line"]
    single_unavail, paused = inbox_rows(
        lang,
        [
            JOB[0],
            {
                "at": AT,
                "level": "warning",
                "title": "Job paused: the proxy failed (502)",
            },
        ],
    )
    assert (
        "parts" not in single_unavail["line"]
        and "HULU" in single_unavail["line"]
        and "3" in single_unavail["line"]
    )
    assert "Job paused" not in paused["line"] and "{" not in paused["line"]


def test_inbox_translation_keeps_cjk_link_boundaries_and_double_spaces_in_paths():
    redirect = {
        "at": AT,
        "level": "error",
        "title": "Unshackle is unreachable",
        "message": "https://unshackle.lan:8888 redirects to https://sso.lan/login, which is not unshackle serve's: "
        "check its address in Settings › Connections › Unshackle",
    }
    zh_row = inbox_rows("zh-CN", [redirect])[0]
    assert zh_row["links"] == ["https://unshackle.lan:8888", "https://sso.lan/login"]
    unicode_redirect = {
        "at": AT,
        "level": "error",
        "title": "Unshackle is unreachable",
        "message": "https://münchen.example/login redirects to https://sso.lan/anmeldung/übersicht, which is not unshackle serve's: "
        "check its address in Settings › Connections › Unshackle",
    }
    assert inbox_rows("zh-CN", [unicode_redirect])[0]["links"] == [
        "https://münchen.example/login",
        "https://sso.lan/anmeldung/übersicht",
    ]
    assert inbox_rows("de", [unicode_redirect])[0]["links"] == [
        "https://münchen.example/login",
        "https://sso.lan/anmeldung/übersicht",
    ]
    spaced = (
        "/volume1/media/downloads/"
        + "Silo.S01E03.2160p.WEB-DL.DDP5.1.Atmos.H.265/" * 7
        + "Silo  Special.mkv"
    )
    kept_spaced = {
        "at": AT,
        "level": "warning",
        "title": "Kept the existing file: Silo S01E03",
        "message": f"The new download is in {spaced}; delete it or import it by hand.",
    }
    de_row = inbox_rows("de", [kept_spaced])[0]
    assert spaced in de_row["line"] and "Der neue Download liegt in " in de_row["line"]
