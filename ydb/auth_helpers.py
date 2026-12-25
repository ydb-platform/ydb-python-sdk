import os
from typing import Optional


def read_bytes(f):
    with open(f, "rb") as fr:  # noqa: PTH123 - Accept file descriptors and bytes paths.
        return fr.read()


def load_ydb_root_certificate(path: Optional[str] = None):
    path = path if path is not None else os.getenv("YDB_SSL_ROOT_CERTIFICATES_FILE")
    if path is not None and os.path.exists(path):  # noqa: PTH110 - Match read_bytes input types.
        return read_bytes(path)
    return None
