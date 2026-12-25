from pkgutil import extend_path

__path__ = extend_path(__path__, __name__)

from .ydb_version import VERSION

__version__ = VERSION

from .credentials import *
from .driver import *
from .global_settings import *
from .table import *
from .issues import *
from .types import *
from .models import *
from .scheme import *
from .settings import *
from .resolver import *
from .export import *
from .auth_helpers import *
from .operation import *
from .scripting import *
from .import_client import *
from .tracing import *
from .topic import *
from .draft import *
from .query import *
from .retries import *

try:
    import ydb.aio as aio  # noqa: PLR0402
except Exception:  # noqa: S110 - Async dependencies are optional.
    pass


_LAZY_MODULES = {"iam"}


def __getattr__(name):
    if name in _LAZY_MODULES:
        import importlib

        module = importlib.import_module("." + name, __name__)
        globals()[name] = module
        return module
    error_message = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(error_message)


def __dir__():
    return sorted(set(globals()) | _LAZY_MODULES)
