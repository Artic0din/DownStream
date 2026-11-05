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

1. Confirm the provider issue, source licence, and provenance.
2. Write the smallest synthetic test that proves the next service behaviour.
3. Implement against the pinned Unshackle service contract.
4. Run focused tests and static import checks without real account material.
5. Perform authorised live checks separately and report their exact boundary.

There is no repository-wide test command yet.
The first provider implementation should add only the test tooling it requires; later providers should reuse that established harness.

Install the pinned Unshackle 6 test environment and run the focused suite:

```shell
uv sync --python 3.13 --group test
uv run --group test pytest
```
