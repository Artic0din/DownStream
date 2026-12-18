# Error messages

Rules for any text a failure shows: on the page, in a notification, in the run history or in an API answer.

## Say what to do next

A message says what failed, why if DownStream knows, and what to do about it. Name the party that failed: DownStream, Sonarr, Radarr or the streaming service.

| Instead of | Write |
| --- | --- |
| `401 Unauthorized` | Sonarr refused the API key. Copy it again from Sonarr's Settings › General, then try again. |
| `Failed to fetch` | DownStream stopped answering. Check that it is running, then try again. |

- Name a place as the page shows it, with `›` between steps.
- For a rejected value, name the setting and the form it accepts. Don't repeat the value if it could be a secret.
- Write in English only. Messages aren't translated.

## Mask secrets

An exception or another server's answer can carry a password, a key, a cookie or a signed link.
Mask it before it reaches a person or a file. The helpers are in `downstream/downloader/core/utils/redact.py`:

| Helper | Use it for | Keeps |
| --- | --- | --- |
| `no_credentials()` | Anything a person sees | The message, without URL queries or local paths |
| `redact_text()` | Logs | Queries that aren't secret, and paths |

The downloadable diagnostic report uses `scrubbed()` in `downstream/web/web.py`, which also hides host names and e-mail addresses.

## Send it

| From | How | What the reader gets |
| --- | --- | --- |
| The web app and `/api/v1` | Raise the matching `aiohttp` error with `text=` | That text. The page shows any other answer as its HTTP status. |
| The downloader's REST API | Raise `APIError` with an error code | JSON with a code, a message and a `ref` to find it in the log. [Error responses](downloader/dev/rest-api/errors.md) lists the codes. |

`frontend/src/api/http.ts` turns every failed request into a message. Show that message as it is, beside the control that failed.

## Test it

- Assert the text a person reads, not only the status.
- When you mask a new kind of secret, add it to `SECRET_SHAPES` in `tests/web/test_web.py` or to `tests/downloader/core/test_redact_unified.py`.

[The audit for #151](web/error-message-audit.md) records how each message was reviewed. Its Browser table names scripts from before the React rewrite.
