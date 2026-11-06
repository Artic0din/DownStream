# Developing provider services

This repository is loaded by Unshackle 6 as a service directory; it is not a standalone application.

## Local reference

The ignored official documentation mirror is in `reference/unshackle-docs/pages/`.
Read the service guide, architecture page, and relevant API references before changing provider code.

## Local configuration

Add this repository's absolute path to the private Unshackle configuration while developing:

```yaml
directories:
  services:
    - /absolute/path/to/unshackle-services
```

Do not commit the private configuration.
The first configured service directory that defines a tag wins.

Provider work may inspect credentials, cookies, API keys, signed URLs, content keys, and device material from ignored local runtime files.
Do not block or redact local inspection solely because a value is secret-shaped.
If a tool filters output, inspect the same source through a narrower local path.
Keep the values out of commits, pull requests, issues, chat responses, and shared logs.

## Service layout

```text
<TAG>/
├── __init__.py
├── config.yaml
└── tests/
```

`__init__.py` is required.
`config.yaml` and `tests/` are added only when the service needs them.
The service folder and class names must match exactly.

## Development sequence

1. Confirm the provider issue and current provider contract.
2. Write the smallest synthetic test that proves the next service behaviour.
3. Implement against the pinned Unshackle service contract.
4. Run focused tests and static import checks; use authorised local account material when live verification requires it.
5. Perform authorised live checks separately and report their exact boundary.

Install the pinned Unshackle 6 test environment and run the repository-wide suite:

```shell
uv sync --python 3.13 --group test
uv run --group test pytest
```

For a focused provider run, pass its test directory, such as `uv run --group test pytest NF/tests`.
