## How to build and test ydb-python-sdk

This document has detailed instructions on how to build ydb-python-sdk from source and run style and unit tests.

### Pre-requisites

- Install [Docker](https://docs.docker.com/engine/install/).
- Install [Python](https://docs.python.org/3.10/)
- Install [pip](https://pip.pypa.io/en/latest/installation/)
- Install [Tox](https://tox.wiki/en/latest/installation.html)

### Clone the repository

```sh
git clone https://github.com/ydb-platform/ydb-python-sdk
```

### Run style and type checks

Run the same checks as CI in isolated tox environments.

```sh
tox -e style
tox -e format-check
tox -e mypy
```

`style` runs [Ruff](https://docs.astral.sh/ruff/) from the repository root, including
new scripts outside the SDK. It also runs pycodestyle and the Pyflakes checks for
unused imports, variables and annotations. These catch cases Ruff allows, such as
lines over 160 characters ending in a URL and unused imports like `import json as json`.
`format-check` shows the Ruff formatting diff without modifying files.
The formatter targets 120 characters and skips generated protobuf directories.

To apply formatting locally, run the following command.

```sh
tox -e format
```

### Run unit tests

Use the command below to run unit tests.

```sh
tox -e py -- ydb
```

### Run integration tests

Use the command below to run integration tests.

```sh
tox -e py -- tests
```

### Regenerate protobuf

Use the command below for regenerate protobuf code.

```sh
make protobuf
```