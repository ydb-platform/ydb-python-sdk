from contextlib import suppress

import pytest

from ydb.query.pool import QuerySessionPool
from ydb.query.session import QuerySession


@pytest.fixture
def session(driver_sync):
    session = QuerySession(driver_sync)

    yield session

    with suppress(BaseException):
        session.delete()


@pytest.fixture
def tx(session):
    session.create()
    transaction = session.transaction()

    yield transaction

    with suppress(BaseException):
        transaction.rollback()


@pytest.fixture
def pool(driver_sync):
    return QuerySessionPool(driver_sync)
