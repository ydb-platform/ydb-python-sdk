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

### Run lint, formatting and type checks

Run the same checks as CI.

```sh
tox -e ruff,mypy
```

`tox -e ruff` runs [Ruff](https://docs.astral.sh/ruff/) from the repository root,
then checks formatting in `ydb`, `examples` and `tests` and shows any diff.
The SDK selects `ALL` with documented exceptions in `pyproject.toml`. Use the version
pinned in `tox.ini` and review new diagnostics when upgrading Ruff. To apply safe
fixes after running the checks, run `.tox/ruff/bin/ruff check --no-respect-gitignore --fix .`
on Unix. Bugbear fixes are disabled. Review import order and public re-exports
before committing fixes.

Use the following command to apply formatting changes locally.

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