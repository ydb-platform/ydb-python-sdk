from __future__ import annotations

import asyncio
import concurrent.futures
import datetime
import gc
import inspect
import queue
import threading
import time
import unittest
import weakref
from contextvars import copy_context
from unittest.mock import AsyncMock, MagicMock, patch

import grpc
import pytest

from ydb import (
    BackoffSettings,
    PrimitiveType,
    QueryStrictSerializableReadWrite,
    RetrySettings,
    VirtualTimestamp,
    _apis,
    _utilities,
    connection,
    driver,
    issues,
    pool,
    resolver,
)
from ydb._grpc.grpcwrapper import ydb_query_public_types as _ydb_query_public
from ydb.aio import pool as aio_pool
from ydb.aio.query.pool import QuerySessionPool as AsyncQuerySessionPool
from ydb.aio.query.session import QuerySession as AsyncQuerySession
from ydb.convert import _ResultSet, aggregate_result_sets_by_index, aggregate_result_sets_by_index_async
from ydb.query.base import create_execute_query_request
from ydb.query.pool import QuerySessionPool
from ydb.query.session import QuerySession
from ydb.query.transaction import QueryTxContext, QueryTxStateEnum, wrap_tx_commit_response


def _make_pool(size=1):
    driver = MagicMock()
    return QuerySessionPool(driver, size=size)


def _make_active_session():
    session = MagicMock()
    session.is_active = True
    return session


class TestAcquireTimeout(unittest.TestCase):
    def test_direct_checkout_replaces_closed_session_without_retry_deadline(self):
        def create(session, settings):
            self.assertTrue(0 < settings.timeout <= 1)
            session._session_id = "replacement"

        with (
            _make_pool() as pool,
            patch.object(QuerySession, "_create_call", create),
            patch.object(QuerySession, "_attach", autospec=True) as attach,
        ):
            pool._current_size = 1
            pool._queue.put_nowait(MagicMock(is_active=False))
            with pool.checkout(timeout=1) as session:
                self.assertEqual(session.session_id, "replacement")
                attach.assert_called_once_with(session)
            with pool.checkout(timeout=0) as reused:
                self.assertIs(reused, session)

    def test_acquire_returns_session_when_available(self):
        pool = _make_pool(size=2)
        session = _make_active_session()
        pool._queue.put_nowait(session)

        acquired = pool.acquire(timeout=1.0)

        self.assertIs(acquired, session)

    def test_acquire_raises_session_pool_empty_on_timeout(self):
        pool = _make_pool(size=1)
        pool._current_size = 1  # simulate full pool

        with self.assertRaises(issues.SessionPoolEmpty):
            pool.acquire(timeout=0.05)

    def test_no_timeout_waits_until_session_released(self):
        pool = _make_pool(size=1)
        session = _make_active_session()

        def release_after_delay():
            time.sleep(0.1)
            pool.release(session)

        pool._current_size = 1
        t = threading.Thread(target=release_after_delay)
        t.start()
        try:
            acquired = pool.acquire(timeout=None)
            self.assertIs(acquired, session)
        finally:
            t.join()


class TestSessionAttachInterrupted(unittest.TestCase):
    """An interrupted attach must retire the session instead of orphaning it server-side."""

    def _make_session(self):
        driver = MagicMock()
        driver._driver_config.query_client_settings = None
        session = QuerySession(driver)
        session._session_id = "fake-session-id"
        return session

    def test_attach_invalidates_session_when_interrupted_awaiting_first_response(self):
        session = self._make_session()
        stream = MagicMock()

        with (
            patch.object(type(session), "_attach_call", return_value=stream),
            patch.object(_utilities, "SyncResponseIterator", MagicMock()),
            patch.object(_utilities, "get_first_message_with_timeout", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            session._attach()

        self.assertFalse(session.is_active)
        self.assertTrue(session._invalidated)
        stream.cancel.assert_called_once()

    def test_attach_invalidates_session_when_interrupted_before_stream_is_open(self):
        session = self._make_session()

        with (
            patch.object(type(session), "_attach_call", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            session._attach()

        self.assertFalse(session.is_active)
        self.assertTrue(session._invalidated)

    def test_attach_raises_stream_error_from_first_response(self):
        session = self._make_session()
        stream = MagicMock()
        stream.__next__.side_effect = issues.Unavailable("Socket closed")

        with patch.object(type(session), "_attach_call", return_value=stream), self.assertRaises(issues.Unavailable):
            session._attach(first_resp_timeout=5)

        self.assertFalse(session.is_active)
        self.assertTrue(session._invalidated)
        stream.cancel.assert_called_once()

    def test_attach_first_response_timeout_cancels_stream_and_helper_exits(self):
        # #911: after the timeout cancels the stream, the helper thread must exit quietly.
        session = self._make_session()
        cancelled = threading.Event()
        stream = MagicMock()
        stream.cancel.side_effect = cancelled.set

        def blocking_next():
            cancelled.wait()
            raise issues.Cancelled("Stream cancelled")

        stream.__next__.side_effect = blocking_next

        unhandled = []
        with (
            patch.object(type(session), "_attach_call", return_value=stream),
            patch.object(threading, "excepthook", lambda args: unhandled.append(args.exc_value)),
        ):
            with self.assertRaises(concurrent.futures.TimeoutError):
                session._attach(first_resp_timeout=0.1)
            for thread in threading.enumerate():
                if thread.name == "first response attach stream thread":
                    thread.join(timeout=5)
                    self.assertFalse(thread.is_alive())

        self.assertFalse(session.is_active)
        self.assertTrue(session._invalidated)
        stream.cancel.assert_called_once()
        self.assertEqual(unhandled, [])


def _rs(index, rows, columns=None, truncated=False, data=None):
    return _ResultSet(
        columns=["id"] if columns is None else columns,
        rows=list(rows),
        truncated=truncated,
        index=index,
        data=data,
    )


class TestAggregateResultSetsByIndex(unittest.TestCase):
    def test_merges_parts_with_same_index_into_one_result_set(self):
        merged = aggregate_result_sets_by_index([_rs(0, [1, 2]), _rs(0, [3, 4]), _rs(0, [5])])

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].index, 0)
        self.assertEqual(merged[0].rows, [1, 2, 3, 4, 5])

    def test_keeps_distinct_indexes_separate_and_ordered(self):
        merged = aggregate_result_sets_by_index([_rs(0, [1]), _rs(0, [2]), _rs(1, [3]), _rs(2, [4]), _rs(2, [5])])

        self.assertEqual([rs.index for rs in merged], [0, 1, 2])
        self.assertEqual([rs.rows for rs in merged], [[1, 2], [3], [4, 5]])

    def test_schema_kept_from_first_part_when_later_parts_omit_it(self):
        merged = aggregate_result_sets_by_index([_rs(0, [1], columns=["id", "name"]), _rs(0, [2], columns=[])])

        self.assertEqual(merged[0].columns, ["id", "name"])
        self.assertEqual(merged[0].rows, [1, 2])

    def test_truncated_flag_is_propagated_from_any_part(self):
        merged = aggregate_result_sets_by_index([_rs(0, [1], truncated=False), _rs(0, [2], truncated=True)])

        self.assertTrue(merged[0].truncated)

    def test_arrow_parts_are_not_merged(self):
        merged = aggregate_result_sets_by_index([_rs(0, [], data=b"aa"), _rs(0, [], data=b"bb")])

        self.assertEqual([rs.data for rs in merged], [b"aa", b"bb"])

    def test_interleaved_parts_are_merged_by_index(self):
        merged = aggregate_result_sets_by_index([_rs(0, [1]), _rs(1, [2]), _rs(0, [3]), _rs(1, [4])])

        self.assertEqual([rs.index for rs in merged], [0, 1])
        self.assertEqual([rs.rows for rs in merged], [[1, 3], [2, 4]])

    def test_schema_filled_from_later_part_when_first_omits_it(self):
        merged = aggregate_result_sets_by_index([_rs(0, [1], columns=[]), _rs(0, [2], columns=["id", "name"])])

        self.assertEqual(merged[0].columns, ["id", "name"])
        self.assertEqual(merged[0].rows, [1, 2])

    def test_parts_without_index_are_not_merged(self):
        merged = aggregate_result_sets_by_index([_rs(None, [1]), _rs(None, [2])])

        self.assertEqual([rs.rows for rs in merged], [[1], [2]])

    def test_empty_input_returns_empty_list(self):
        self.assertEqual(aggregate_result_sets_by_index([]), [])

    def test_async_stream_is_merged_in_one_pass(self):
        async def stream():
            for part in [_rs(0, [1]), _rs(0, [2]), _rs(1, [3]), _rs(1, [4])]:
                yield part

        merged = asyncio.run(aggregate_result_sets_by_index_async(stream()))

        self.assertEqual([rs.index for rs in merged], [0, 1])
        self.assertEqual([rs.rows for rs in merged], [[1, 2], [3, 4]])


def test_acquire_budget_is_scoped_to_one_pool_and_checkout():
    other = _make_pool()
    other._create_new_session = MagicMock(return_value=_make_active_session())
    contexts = []

    class DelegatingPool(QuerySessionPool):
        def acquire(self, timeout=None):
            contexts.append(copy_context())
            with other.checkout(timeout=0) as session:
                assert session.is_active
            return super().acquire(timeout)

    pool = DelegatingPool(MagicMock(), size=1)
    pool._create_new_session = MagicMock(return_value=_make_active_session())
    settings = RetrySettings(max_session_acquire_timeout=0)
    with pytest.raises(issues.SessionPoolEmpty):
        pool.retry_operation_sync(MagicMock(), settings)
    pool._create_new_session.assert_not_called()

    # A context copied by an override must not retain an expired retry deadline.
    session = contexts[0].run(pool.acquire, 0)
    assert session.is_active
    pool.release(session)


async def _run_retry_helper(pool, asynchronous, helper, operation, settings):
    if helper == "query":
        result = pool.execute_with_retries("SELECT 1", retry_settings=settings)
    elif helper == "transaction":
        retry_tx = pool.retry_tx_async if asynchronous else pool.retry_tx_sync
        result = retry_tx(operation, retry_settings=settings)
    else:
        retry_operation = pool.retry_operation_async if asynchronous else pool.retry_operation_sync
        result = retry_operation(operation, retry_settings=settings)
    if asynchronous:
        await result


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("helper", ["query", "operation", "transaction"])
async def test_acquire_budget_respects_public_acquire_rejection(asynchronous, helper):
    timeouts = []
    now = 0

    def reject(timeout):
        nonlocal now
        timeouts.append(timeout)
        now += 0.1
        raise issues.Overloaded("pool overloaded")

    class RejectingPool(QuerySessionPool):
        def acquire(self, timeout=None):
            reject(timeout)

    class AsyncRejectingPool(AsyncQuerySessionPool):
        async def acquire(self, timeout=None):
            reject(timeout)

    pool = (AsyncRejectingPool if asynchronous else RejectingPool)(MagicMock(), size=1)
    session = _make_active_session()
    mock = AsyncMock if asynchronous else MagicMock
    session.execute = mock()
    session.transaction.return_value = MagicMock(begin=mock(), commit=mock())
    pool._queue.put_nowait(session)
    pool._current_size = 1
    operation = mock()
    settings = RetrySettings(
        max_retries=2,
        max_session_acquire_timeout=1,
        slow_backoff_settings=BackoffSettings(slot_duration=0),
    )
    with (
        patch("ydb.query.pool.time", monotonic=lambda: now),
        patch.object(pool, "checkout", wraps=pool.checkout) as checkout,
        pytest.raises(issues.Overloaded, match="pool overloaded"),
    ):
        await _run_retry_helper(pool, asynchronous, helper, operation, settings)

    assert checkout.call_count == 3
    assert timeouts == pytest.approx([1, 0.9, 0.8])
    session.execute.assert_not_called()
    session.transaction.assert_not_called()
    operation.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("helper", ["query", "operation", "transaction"])
async def test_acquire_budget_exhaustion_stops_retries(asynchronous, helper):
    pool = AsyncQuerySessionPool(MagicMock()) if asynchronous else _make_pool()
    errors = []
    backoff = MagicMock()
    backoff.calc_timeout.return_value = 0
    settings = RetrySettings(
        max_session_acquire_timeout=1, on_ydb_error_callback=errors.append, slow_backoff_settings=backoff
    )
    operation = MagicMock()
    now = 0

    def acquire(timeout=None):
        nonlocal now
        now += timeout
        raise issues.SessionPoolEmpty("pool busy")

    pool.acquire = (AsyncMock if asynchronous else MagicMock)(side_effect=acquire)
    with (
        patch("ydb.query.pool.time", monotonic=lambda: now),
        pytest.raises(issues.SessionPoolEmpty, match="pool busy") as error,
    ):
        await _run_retry_helper(pool, asynchronous, helper, operation, settings)

    assert errors == [error.value]
    pool.acquire.assert_called_once()
    operation.assert_not_called()
    backoff.calc_timeout.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("tx_mode", [None, _ydb_query_public.QueryOnlineReadOnly()])
async def test_transaction_retry_uses_remaining_acquire_timeout(asynchronous, tx_mode):
    pool = AsyncQuerySessionPool(MagicMock()) if asynchronous else _make_pool()
    mock = AsyncMock if asynchronous else MagicMock
    session = _make_active_session()
    first, second = [MagicMock(begin=mock(), commit=mock()) for _ in range(2)]
    session.transaction.side_effect = [first, second]
    timeouts = []
    now = 0

    def acquire(timeout=None):
        nonlocal now
        timeouts.append(timeout)
        now += 0.1
        return session

    settings = RetrySettings(max_session_acquire_timeout=0.3, fast_backoff_settings=BackoffSettings(slot_duration=0))
    operation = mock(side_effect=[issues.Unavailable("retry"), 42])
    pool.acquire = mock(side_effect=acquire)
    retry = pool.retry_tx_async if asynchronous else pool.retry_tx_sync
    with patch("ydb.query.pool.time", monotonic=lambda: now):
        result = retry(operation, tx_mode=tx_mode, retry_settings=settings)
        assert (await result if asynchronous else result) == 42

    assert timeouts == pytest.approx([0.3, 0.2])
    assert [call.args[0] for call in operation.call_args_list] == [first, second]
    for tx in (first, second):
        if tx_mode is not None:
            tx.begin.assert_not_called()
        elif asynchronous:
            tx.begin.assert_awaited_once_with()
        else:
            tx.begin.assert_called_once_with()
    first.commit.assert_not_called()
    if asynchronous:
        second.commit.assert_awaited_once_with()
    else:
        second.commit.assert_called_once_with()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("first_error", [True, False])
async def test_acquire_budget_counts_only_checkout_time(asynchronous, first_error):
    pool = AsyncQuerySessionPool(MagicMock()) if asynchronous else _make_pool()
    now = 0
    timeouts = []
    session = _make_active_session()

    def acquire(timeout=None):
        nonlocal now
        timeouts.append(timeout)
        now += 0.225
        if len(timeouts) == 1 and first_error:
            raise issues.Unavailable("retry")
        return session

    def operation(acquired):
        nonlocal now
        assert acquired is session
        now += 10
        if len(timeouts) == 1:
            raise issues.Unavailable("retry")
        return 42

    def observe(error):
        nonlocal now
        now += 10

    settings = RetrySettings(
        max_session_acquire_timeout=0.3,
        fast_backoff_settings=BackoffSettings(slot_duration=0),
        on_ydb_error_callback=observe,
    )
    mock = AsyncMock if asynchronous else MagicMock
    pool.acquire = mock(side_effect=acquire)
    pool.release = mock()
    callee = mock(side_effect=operation)
    retry = pool.retry_operation_async if asynchronous else pool.retry_operation_sync
    with patch("ydb.query.pool.time", monotonic=lambda: now):
        with pytest.raises(issues.SessionPoolEmpty):
            result = retry(callee, settings)
            if asynchronous:
                await result
        assert timeouts == pytest.approx([0.3, 0.075])
        assert callee.call_count == (0 if first_error else 1)
        assert pool.release.call_count == (1 if first_error else 2)

        result = retry(callee, settings)
        assert (await result if asynchronous else result) == 42
        assert timeouts[-1] == 0.3
        assert settings.on_ydb_error_callback is observe


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_zero_acquire_budget_allows_immediate_checkout_only(asynchronous):
    pool = AsyncQuerySessionPool(MagicMock(), size=1) if asynchronous else _make_pool()
    pool._current_size = 1
    errors = []
    settings = RetrySettings(
        max_retries=1,
        max_session_acquire_timeout=0,
        slow_backoff_settings=BackoffSettings(slot_duration=0),
        on_ydb_error_callback=errors.append,
    )
    session = _make_active_session()
    callee = (AsyncMock if asynchronous else MagicMock)(return_value=42)
    retry = pool.retry_operation_async if asynchronous else pool.retry_operation_sync
    with pytest.raises(issues.SessionPoolEmpty) as error:
        result = retry(callee, settings)
        if asynchronous:
            await result
    assert errors == [error.value]
    callee.assert_not_called()

    pool._queue.put_nowait(session)
    result = retry(callee, settings)
    assert (await result if asynchronous else result) == 42
    callee.assert_called_once_with(session)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_zero_acquire_budget_does_not_create_session(asynchronous):
    pool = AsyncQuerySessionPool(MagicMock(), size=1) if asynchronous else _make_pool()
    mock = AsyncMock if asynchronous else MagicMock
    pool._create_new_session = mock(return_value=_make_active_session())
    callee = mock()
    settings = RetrySettings(max_session_acquire_timeout=0)
    with pytest.raises(issues.SessionPoolEmpty):
        if asynchronous:
            await pool.retry_operation_async(callee, settings)
        else:
            pool.retry_operation_sync(callee, settings)
    pool._create_new_session.assert_not_called()
    callee.assert_not_called()
    assert pool._current_size == 0


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_acquire_budget_expires_during_failed_creation(asynchronous):
    pool = AsyncQuerySessionPool(MagicMock(), size=1) if asynchronous else _make_pool()
    errors = []
    now = 0

    def fail(*args, **kwargs):
        nonlocal now
        now += 0.035
        raise issues.Unavailable("create failed")

    settings = RetrySettings(
        max_retries=2,
        max_session_acquire_timeout=0.05,
        fast_backoff_settings=BackoffSettings(slot_duration=0),
        slow_backoff_settings=BackoffSettings(slot_duration=0),
        on_ydb_error_callback=errors.append,
    )
    pool._create_new_session = (AsyncMock if asynchronous else MagicMock)(side_effect=fail)
    with (
        patch("ydb.query.pool.time", monotonic=lambda: now),
        patch("ydb.aio.query.pool.time", monotonic=lambda: now),
        patch("asyncio.wait", wraps=asyncio.wait) as wait,
        pytest.raises(issues.SessionPoolEmpty) as error,
    ):
        if asynchronous:
            await pool.execute_with_retries("SELECT 1", retry_settings=settings)
        else:
            pool.execute_with_retries("SELECT 1", retry_settings=settings)
    assert [type(e) for e in errors] == [issues.Unavailable, issues.SessionPoolEmpty]
    assert errors[-1] is error.value
    assert pool._create_new_session.call_count == 2
    if asynchronous:
        assert [call.kwargs["timeout"] for call in wait.await_args_list] == pytest.approx([0.05, 0.015])
    assert pool._current_size == 0


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("first_wait", [0.0, 0.08])
async def test_acquire_budget_retries_early_pool_empty(asynchronous, first_wait):
    timeouts = []
    errors = []
    now = 0
    session = _make_active_session()

    class CappedPool(QuerySessionPool):
        def acquire(self, timeout=None):
            return super().acquire(timeout=cap(timeout))

    class AsyncCappedPool(AsyncQuerySessionPool):
        async def acquire(self, timeout=None):
            return await super().acquire(timeout=cap(timeout))

    def cap(timeout):
        timeouts.append(timeout)
        if first_wait == 0 and len(timeouts) == 1:
            pool._queue.put_nowait(session)
            raise issues.SessionPoolEmpty("short attempt")
        return min(timeout, 0.08)

    pool = (AsyncCappedPool if asynchronous else CappedPool)(MagicMock(), size=1)
    pool._current_size = 1

    def expire(timeout):
        nonlocal now
        assert timeout == pytest.approx(first_wait)
        now += timeout
        pool._queue.put_nowait(session)

    def get(block=True, timeout=None):
        if not block:
            return original_get(block=False)
        expire(timeout)
        raise queue.Empty

    async def wait(waiters, timeout):
        expire(timeout)
        return set(), set(waiters)

    original_get = pool._queue.get
    operation = (AsyncMock if asynchronous else MagicMock)(return_value=42)
    settings = RetrySettings(
        max_retries=1,
        max_session_acquire_timeout=0.3,
        slow_backoff_settings=BackoffSettings(slot_duration=0),
        on_ydb_error_callback=errors.append,
    )
    retry = pool.retry_operation_async if asynchronous else pool.retry_operation_sync
    timer = patch("asyncio.wait", wait) if asynchronous else patch.object(pool._queue, "get", get)
    with patch("ydb.query.pool.time", monotonic=lambda: now), timer:
        result = retry(operation, settings)
        assert (await result if asynchronous else result) == 42
    assert timeouts == pytest.approx([0.3, 0.3 - first_wait])
    assert len(errors) == 1
    assert isinstance(errors[0], issues.SessionPoolEmpty)
    operation.assert_called_once_with(session)


class _CappedPool(QuerySessionPool):
    def acquire(self, timeout=None):
        return super().acquire(timeout=min(timeout, 0.08) if timeout is not None else None)


class _AsyncCappedPool(AsyncQuerySessionPool):
    async def acquire(self, timeout=None):
        return await super().acquire(timeout=min(timeout, 0.08) if timeout is not None else None)


def test_acquire_budget_caps_create_rpc_after_lock_wait():
    pool = _CappedPool(MagicMock(), size=1)
    now = 0
    operation = MagicMock()

    def lock(timeout):
        nonlocal now
        assert timeout == pytest.approx(0.08)
        now += 0.025
        return True

    def create(settings):
        nonlocal now
        assert settings.timeout == pytest.approx(0.055)
        now += settings.timeout
        raise issues.DeadlineExceed("CreateSession timed out")

    pool._lock = MagicMock()
    pool._lock.acquire.side_effect = lock
    settings = RetrySettings(max_retries=0, max_session_acquire_timeout=0.3)
    with (
        patch("ydb.query.pool.time", monotonic=lambda: now),
        patch.object(QuerySession, "_create_call", side_effect=create),
        pytest.raises(issues.DeadlineExceed, match="CreateSession timed out"),
    ):
        pool.retry_operation_sync(operation, settings)
    pool._lock.release.assert_called_once()
    operation.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_acquire_budget_rejects_late_session_after_shorter_attempt(asynchronous):
    pool = (_AsyncCappedPool if asynchronous else _CappedPool)(MagicMock(), size=1)
    now = 0
    session = _make_active_session()

    def create(*args):
        nonlocal now
        now += 0.12
        return session

    mock = AsyncMock if asynchronous else MagicMock
    pool._create_new_session = mock(side_effect=create)
    operation = mock()
    settings = RetrySettings(
        max_retries=0, max_session_acquire_timeout=0.3, slow_backoff_settings=BackoffSettings(slot_duration=0)
    )
    with (
        patch("ydb.query.pool.time", monotonic=lambda: now),
        patch("ydb.aio.query.pool.time", monotonic=lambda: now),
        pytest.raises(issues.SessionPoolEmpty),
    ):
        if asynchronous:
            await pool.retry_operation_async(operation, settings)
        else:
            pool.retry_operation_sync(operation, settings)
    operation.assert_not_called()
    assert pool._queue.get_nowait() is session


@pytest.mark.parametrize(
    "pool_type,budget,expected_rpc_timeout,max_retries",
    [(QuerySessionPool, 0.05, 0.015, 10), (_CappedPool, 0.3, 0.08, 1)],
)
def test_acquire_budget_limits_attach_after_create_and_retry(pool_type, budget, expected_rpc_timeout, max_retries):
    pool = pool_type(MagicMock(), size=1)
    now = 0
    stream = MagicMock()
    errors = []
    settings = RetrySettings(
        max_session_acquire_timeout=budget,
        max_retries=max_retries,
        slow_backoff_settings=BackoffSettings(slot_duration=0),
        fast_backoff_settings=BackoffSettings(slot_duration=0),
        on_ydb_error_callback=errors.append,
    )

    def create(settings):
        nonlocal now
        if not now:
            now += 0.035
            raise issues.Unavailable("retry")
        assert settings.timeout == pytest.approx(expected_rpc_timeout)
        now += 0.005

    def first_message(iterator, timeout):
        nonlocal now
        assert timeout == pytest.approx(expected_rpc_timeout - 0.005)
        now += timeout
        raise concurrent.futures.TimeoutError

    with (
        patch("ydb.query.pool.time", monotonic=lambda: now),
        patch("ydb.query.session.time", monotonic=lambda: now),
        patch.object(QuerySession, "_create_call", side_effect=create),
        patch.object(QuerySession, "_attach_call", return_value=stream),
        patch.object(_utilities, "get_first_message_with_timeout", side_effect=first_message),
        pytest.raises(issues.SessionPoolEmpty),
    ):
        pool.execute_with_retries("SELECT 1", retry_settings=settings)
    assert [type(e) for e in errors] == [issues.Unavailable, issues.SessionPoolEmpty]
    stream.cancel.assert_called_once()
    assert pool._current_size == 0
    session = _make_active_session()
    with patch.object(pool, "_create_new_session", return_value=session):
        assert pool.retry_operation_sync(lambda s: s, settings) is session


@pytest.mark.parametrize("cancel", [False, True])
async def test_acquire_budget_cancels_pending_creation_and_frees_slot(cancel):
    pool = AsyncQuerySessionPool(MagicMock(), size=1)
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def stalled():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    settings = RetrySettings(max_session_acquire_timeout=10 if cancel else 0.05)
    with patch.object(pool, "_create_new_session", stalled):
        task = asyncio.create_task(pool.execute_with_retries("SELECT 1", retry_settings=settings))
        await asyncio.wait_for(entered.wait(), 1)
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else issues.SessionPoolEmpty):
            await asyncio.wait_for(task, 1)
    assert cancelled.is_set()
    session = _make_active_session()
    with patch.object(pool, "_create_new_session", AsyncMock(return_value=session)):
        assert await pool.retry_operation_async(AsyncMock(return_value=42), settings) == 42


def test_zero_acquire_budget_does_not_bypass_a_busy_pool_lock():
    with _make_pool() as pool:
        session = _make_active_session()
        pool._queue.put_nowait(session)
        settings = RetrySettings(max_session_acquire_timeout=0)
        with pool._lock:
            future = pool.retry_operation_async(lambda s: s, settings)
            with pytest.raises(issues.SessionPoolEmpty):
                future.result(timeout=1)
        assert pool.retry_operation_sync(lambda s: s, settings) is session


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("has_active", [False, True])
async def test_zero_acquire_budget_skips_closed_sessions(asynchronous, has_active):
    pool = AsyncQuerySessionPool(MagicMock(), size=3) if asynchronous else _make_pool(size=3)
    mock = AsyncMock if asynchronous else MagicMock
    pool._create_new_session = mock()
    callee = mock(return_value=42)
    retry = pool.retry_operation_async if asynchronous else pool.retry_operation_sync
    settings = RetrySettings(max_session_acquire_timeout=0)
    for _ in range(2):
        pool._queue.put_nowait(MagicMock(is_active=False))
    pool._current_size = 2
    if has_active:
        active = _make_active_session()
        pool._queue.put_nowait(active)
        pool._current_size += 1
        result = retry(callee, settings)
        assert (await result if asynchronous else result) == 42
        callee.assert_called_once_with(active)
    else:
        with pytest.raises(issues.SessionPoolEmpty):
            result = retry(callee, settings)
            if asynchronous:
                await result
        callee.assert_not_called()
    pool._create_new_session.assert_not_called()
    assert pool._current_size == int(has_active)


@pytest.mark.parametrize("repeat_cancel", [False, True])
async def test_acquire_budget_cancellation_racing_with_creation_skips_query(repeat_cancel):
    pool = AsyncQuerySessionPool(MagicMock(), size=1)
    session = _make_active_session()
    session.delete = AsyncMock()
    session.execute = AsyncMock()
    ready = asyncio.Event()
    gate = asyncio.get_running_loop().create_future()

    async def create():
        ready.set()
        await gate
        return session

    settings = RetrySettings(max_session_acquire_timeout=2, max_retries=0)
    with patch.object(pool, "_create_new_session", create):
        task = asyncio.create_task(pool.execute_with_retries("SELECT 1", retry_settings=settings))
        await asyncio.wait_for(ready.wait(), 1)
        # Complete the inner task in the same loop iteration as the outer cancellation.
        gate.set_result(None)
        assert task.cancel()
        if repeat_cancel:
            asyncio.get_running_loop().call_soon(task.cancel)
        with pytest.raises(asyncio.CancelledError):
            await task
    session.execute.assert_not_called()
    session.delete.assert_awaited_once()
    with patch.object(pool, "_create_new_session", AsyncMock(return_value=_make_active_session())):
        assert await pool.retry_operation_async(AsyncMock(return_value=42), settings) == 42


async def test_acquire_budget_early_loop_timeout_is_final():
    pool = AsyncQuerySessionPool(MagicMock(), size=1)
    errors = []
    settings = RetrySettings(
        max_session_acquire_timeout=0.0154,
        max_retries=1,
        slow_backoff_settings=BackoffSettings(slot_duration=0),
        on_ydb_error_callback=errors.append,
    )
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def create():
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    # The event loop can fire its timer before the monotonic deadline.
    with (
        patch("ydb.query.pool.time", monotonic=MagicMock(side_effect=[0, 0.015])),
        patch("ydb.aio.query.pool.time", monotonic=lambda: 0),
        patch.object(pool, "_create_new_session", create),
        pytest.raises(issues.SessionPoolEmpty) as error,
    ):
        await pool.execute_with_retries("SELECT 1", retry_settings=settings)
    assert started.is_set()
    assert cancelled.is_set()
    assert errors == [error.value]
    assert pool._current_size == 0


class TestRetryOperationSync(unittest.TestCase):
    def test_retry_reacquires_invalidated_session_before_first_use(self):
        pool = _make_pool(size=1)

        invalidated_session = QuerySession(pool._driver)
        invalidated_session._session_id = "invalidated-session"
        invalidated_session._close_session(invalidate=True)

        live_session = MagicMock()
        live_session.explain.return_value = "ok"

        sessions = iter([invalidated_session, live_session])
        pool.acquire = MagicMock(side_effect=lambda timeout=None: next(sessions))
        pool.release = MagicMock()

        result = pool.retry_operation_sync(lambda session: session.explain("SELECT 1"))

        self.assertEqual(result, "ok")
        live_session.explain.assert_called_once_with("SELECT 1")


class TestQuerySessionDelete(unittest.TestCase):
    def test_closes_before_delete_call(self):
        session = QuerySession(MagicMock())
        session._session_id = "session-id"
        session._session_metrics = MagicMock()

        def delete_call(settings=None):
            self.assertTrue(session.is_closed)
            session._close_session(invalidate=True, reason="attach_closed")

        session._delete_call = MagicMock(side_effect=delete_call)

        session.delete()

        self.assertFalse(session._invalidated)
        session._session_metrics.count_closed.assert_called_once_with(None)


class TestQuerySessionExecutePoolId(unittest.TestCase):
    """Test that pool_id flows from session.execute() → _execute_call() → driver."""

    def _make_session(self):
        driver = MagicMock()
        driver._driver_config.query_client_settings = None
        session = QuerySession(driver)
        session._session_id = "fake-session-id"
        return session

    def test_execute_passes_pool_id_to_driver(self):
        session = self._make_session()

        captured = {}

        def fake_execute_call(**kwargs):
            captured.update(kwargs)
            return iter([])

        with patch.object(type(session), "_execute_call", side_effect=fake_execute_call):
            session.execute("SELECT 1", pool_id="my-pool")

        self.assertEqual(captured.get("pool_id"), "my-pool")

    def test_execute_without_pool_id_passes_none(self):
        session = self._make_session()

        captured = {}

        def fake_execute_call(**kwargs):
            captured.update(kwargs)
            return iter([])

        with patch.object(type(session), "_execute_call", side_effect=fake_execute_call):
            session.execute("SELECT 1")

        self.assertIsNone(captured.get("pool_id"))


class TestCreateExecuteQueryRequest(unittest.TestCase):
    def test_type_mapping_is_used_for_query_parameters(self):
        req = create_execute_query_request(
            query="DECLARE $value AS Datetime64; SELECT $value",
            session_id="sess-1",
            tx_id=None,
            commit_tx=None,
            tx_mode=None,
            syntax=None,
            exec_mode=None,
            stats_mode=None,
            schema_inclusion_mode=None,
            result_set_format=None,
            arrow_format_settings=None,
            parameters={"$value": datetime.datetime(1960, 1, 1)},
            concurrent_result_sets=None,
            pool_id=None,
            type_mapping={datetime.datetime: PrimitiveType.Datetime64},
        )

        parameter = req.to_proto().parameters["$value"]
        self.assertEqual(parameter.type.type_id, PrimitiveType.Datetime64._idn_)

    def test_pool_id_is_set_in_request(self):
        req = create_execute_query_request(
            query="SELECT 1",
            session_id="sess-1",
            tx_id=None,
            commit_tx=None,
            tx_mode=None,
            syntax=None,
            exec_mode=None,
            stats_mode=None,
            schema_inclusion_mode=None,
            result_set_format=None,
            arrow_format_settings=None,
            parameters=None,
            concurrent_result_sets=None,
            pool_id="my-pool",
        )
        self.assertEqual(req.pool_id, "my-pool")
        proto = req.to_proto()
        self.assertEqual(proto.pool_id, "my-pool")

    def test_pool_id_defaults_to_none_and_is_absent_from_proto(self):
        req = create_execute_query_request(
            query="SELECT 1",
            session_id="sess-1",
            tx_id=None,
            commit_tx=None,
            tx_mode=None,
            syntax=None,
            exec_mode=None,
            stats_mode=None,
            schema_inclusion_mode=None,
            result_set_format=None,
            arrow_format_settings=None,
            parameters=None,
            concurrent_result_sets=None,
            pool_id=None,
        )
        self.assertIsNone(req.pool_id)
        proto = req.to_proto()
        self.assertEqual(proto.pool_id, "")


class TestPoolIdParameter(unittest.TestCase):
    def test_execute_with_retries_passes_pool_id_to_session(self):
        pool = _make_pool(size=1)

        session = MagicMock()
        session.is_active = True
        session.execute = MagicMock(return_value=[])

        def mock_acquire(timeout=None):
            return session

        pool.acquire = mock_acquire
        pool.release = MagicMock()

        pool.execute_with_retries("SELECT 1", pool_id="my-pool")

        session.execute.assert_called_once()
        call_kwargs = session.execute.call_args[1]
        self.assertEqual(call_kwargs.get("pool_id"), "my-pool")

    def test_execute_with_retries_without_pool_id(self):
        pool = _make_pool(size=1)

        session = MagicMock()
        session.is_active = True
        session.execute = MagicMock(return_value=[])

        def mock_acquire(timeout=None):
            return session

        pool.acquire = mock_acquire
        pool.release = MagicMock()

        pool.execute_with_retries("SELECT 1")

        session.execute.assert_called_once()
        call_kwargs = session.execute.call_args[1]
        self.assertIsNone(call_kwargs.get("pool_id"))


class TestQueryTxContextExecutePoolId(unittest.TestCase):
    """Test that pool_id flows from QueryTxContext.execute() → _execute_call()."""

    def _make_tx(self):
        driver = MagicMock()
        driver._driver_config.query_client_settings = None
        session = MagicMock()
        session.session_id = "fake-session-id"
        session.node_id = None
        session._endpoint_key = None
        tx_mode = _ydb_query_public.QuerySerializableReadWrite()
        return QueryTxContext(driver, session, tx_mode)

    def test_execute_passes_pool_id_to_execute_call(self):
        tx = self._make_tx()

        captured = {}

        def fake_execute_call(**kwargs):
            captured.update(kwargs)
            return iter([])

        with patch.object(type(tx), "_execute_call", side_effect=fake_execute_call):
            tx.execute("SELECT 1", pool_id="my-pool")

        self.assertEqual(captured.get("pool_id"), "my-pool")

    def test_execute_without_pool_id_passes_none(self):
        tx = self._make_tx()

        captured = {}

        def fake_execute_call(**kwargs):
            captured.update(kwargs)
            return iter([])

        with patch.object(type(tx), "_execute_call", side_effect=fake_execute_call):
            tx.execute("SELECT 1")

        self.assertIsNone(captured.get("pool_id"))


def _session_with_query_response(is_async):
    part = _apis.ydb_query.ExecuteQueryResponsePart(status=_apis.StatusIds.SUCCESS, result_set_index=1)
    part.result_set.SetInParent()
    part.exec_stats.total_duration_us = 42
    part.commit_timestamp.plan_step = 7

    async def responses():
        yield part

    rpc = AsyncMock(return_value=responses()) if is_async else MagicMock(return_value=iter([part]))
    rpc._driver_config = driver.DriverConfig("localhost:2135", "/local")
    session = AsyncQuerySession(rpc) if is_async else QuerySession(rpc)
    session._session_id = "session"
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("commit_tx", [False, True])
async def test_unread_query_stream_released_without_cyclic_gc(is_async, commit_tx):
    session = _session_with_query_response(is_async)
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        tx = session.transaction()
        stream = tx.execute("SELECT 1", commit_tx=commit_tx)
        if is_async:
            stream = await stream
        tx_ref, stream_ref = weakref.ref(tx), weakref.ref(stream)
        del tx, stream
        assert tx_ref() is None
        assert stream_ref() is None
    finally:
        if was_enabled:
            gc.enable()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
async def test_query_stream_outlives_transaction(is_async):
    session = _session_with_query_response(is_async)
    stream = session.transaction().execute("SELECT 1", commit_tx=True)
    results = [result async for result in await stream] if is_async else list(stream)
    assert [result.index for result in results] == [1]
    assert session.last_query_stats.total_duration_us == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
async def test_transaction_drains_unread_query_on_exit(is_async):
    session = _session_with_query_response(is_async)
    if is_async:
        async with session.transaction() as tx:
            await tx.execute("SELECT 1", commit_tx=True)
    else:
        with session.transaction() as tx:
            tx.execute("SELECT 1", commit_tx=True)
    assert tx.last_query_stats.total_duration_us == 42
    assert tx.commit_timestamp.plan_step == 7


@pytest.fixture
def grpc_stream_server():
    release = threading.Event()
    finished = threading.Event()
    started = threading.Event()

    def stream(request, context):
        context.add_callback(finished.set)
        yield context.peer().encode()
        if release.wait(5) and context.is_active():
            if request == b"unavailable":
                context.abort(grpc.StatusCode.UNAVAILABLE, "test connection loss")
            if request == b"cancelled":
                context.abort(grpc.StatusCode.CANCELLED, "test cancellation")
            yield b"last response"

    def unary(request, context):
        context.add_callback(finished.set)
        started.set()
        release.wait(5)
        if request == b"unavailable":
            context.abort(grpc.StatusCode.UNAVAILABLE, "test connection loss")
        return b"unary response"

    with concurrent.futures.ThreadPoolExecutor() as executor:
        server = grpc.server(executor)
        server.add_generic_rpc_handlers(
            (
                grpc.method_handlers_generic_handler(
                    "Test",
                    {
                        "Stream": grpc.unary_stream_rpc_method_handler(stream),
                        "BidiStream": grpc.stream_stream_rpc_method_handler(stream),
                        "Peer": grpc.unary_unary_rpc_method_handler(lambda _request, context: context.peer().encode()),
                        "Unary": grpc.unary_unary_rpc_method_handler(unary),
                    },
                ),
            )
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            yield port, release, finished, started
        finally:
            release.set()
            server.stop(0).wait(5)


class StreamStub:
    def __init__(self, channel):
        self.Stream = channel.unary_stream("/Test/Stream")
        self.BidiStream = channel.stream_stream("/Test/BidiStream")
        self.Peer = channel.unary_unary("/Test/Peer")
        self.Unary = channel.unary_unary("/Test/Unary")


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "timeout,method,finish",
    [(0, "Stream", "deadline"), (0.5, "BidiStream", "deadline"), (60, "Stream", "drain"), (60, "Stream", "shutdown")],
    ids=["immediate", "force-bidi", "drain", "shutdown"],
)
async def test_discovery_drains_live_channel(grpc_stream_server, is_async, timeout, method, finish):  # noqa: C901
    port, release, finished, _ = grpc_stream_server
    config = driver.DriverConfig(f"grpc://127.0.0.1:{port}", "/local", grpc_channel_shutdown_timeout=timeout)
    module = aio_pool if is_async else pool
    cache = module.ConnectionsCache()
    discovery = module.Discovery(cache, config)

    def publish(*node_ids):
        endpoints = _apis.ydb_discovery.ListEndpointsResult(self_location="local")
        for node_id in node_ids:
            endpoints.endpoints.add(address="127.0.0.1", port=port, node_id=node_id, location="local")
        response = _apis.ydb_discovery.ListEndpointsResponse()
        response.operation.status = _apis.StatusIds.SUCCESS
        response.operation.result.Pack(endpoints)
        result = resolver.DiscoveryResult.from_response(None, response)
        assert sorted(endpoint.node_id for endpoint in result.endpoints) == sorted(set(node_ids))
        result.endpoints.sort(key=lambda endpoint: endpoint.node_id)
        if is_async:
            discovery._resolver.resolve = AsyncMock(return_value=result)
        else:
            discovery._resolver.context_resolve = MagicMock()
            discovery._resolver.context_resolve.return_value.__enter__.return_value = result

    async def call(fn, *args):
        result = fn(*args)
        return await result if inspect.isawaitable(result) else result

    async def read(stream):
        return await anext(stream) if is_async else next(stream)

    async def wait_for_close(connection):
        while connection._channel is not None:  # noqa: ASYNC110 - Poll state without a notification API.
            await asyncio.sleep(0.01)

    try:
        publish(1)
        assert await call(discovery.execute_discovery)
        old = await call(cache.get)
        stream = await call(old, iter(()) if method == "BidiStream" else b"", StreamStub, method)
        old_peer = await read(stream)

        publish(1, 1, 2)
        assert await call(discovery.execute_discovery)
        assert await call(cache.get) is old

        publish(2)
        assert await call(discovery.execute_discovery)
        replacement = await call(cache.get, connection.EndpointKey(old.endpoint, 1))
        assert replacement is not old
        assert replacement.node_id == 2
        with pytest.raises(issues.ConnectionLost):
            await call(old, b"", StreamStub, "Peer")

        if timeout:
            assert not finished.is_set()

        # The node is still reachable, and the replacement has its own transport.
        replacement_peer = await call(replacement, b"", StreamStub, "Peer")
        assert bytes(replacement_peer) != old_peer
        if finish == "drain":
            release.set()
            assert await read(stream) == b"last response"
        else:
            if finish == "shutdown":
                await call(cache.cleanup)
            assert await asyncio.to_thread(finished.wait, 3)
            with pytest.raises(issues.ConnectionLost):
                await read(stream)

        await asyncio.wait_for(wait_for_close(old), timeout=3)
        if finish != "shutdown":
            assert await call(cache.get) is replacement
    finally:
        await call(cache.cleanup)


@pytest.mark.parametrize("timeout", [-1, float("inf"), float("nan"), threading.TIMEOUT_MAX * 2])
def test_shutdown_timeout_rejects_invalid_values(timeout):
    with pytest.raises(ValueError, match="grpc_channel_shutdown_timeout"):
        driver.DriverConfig("localhost:2135", grpc_channel_shutdown_timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("call_style", ["sync", "future", "async"])
async def test_retiring_channel_interrupts_pending_unary_rpc(grpc_stream_server, call_style):
    port, _, finished, started = grpc_stream_server
    is_async = call_style == "async"
    module = aio_pool if is_async else pool
    cache = module.ConnectionsCache()
    endpoint = f"127.0.0.1:{port}"
    conn = module.Connection(endpoint, driver.DriverConfig(endpoint, "/local"))
    cache.add(conn)
    try:
        if is_async:
            response = asyncio.create_task(conn(b"", StreamStub, "Unary"))
        elif call_style == "future":
            response = asyncio.wrap_future(conn.future(b"", StreamStub, "Unary"))
        else:
            response = asyncio.create_task(asyncio.to_thread(conn, b"", StreamStub, "Unary"))
        assert await asyncio.to_thread(started.wait, 3)

        cache.retire(conn, 0)
        with pytest.raises(issues.ConnectionLost):
            await asyncio.wait_for(response, timeout=3)
        assert await asyncio.to_thread(finished.wait, 3)
    finally:
        if is_async:
            await cache.cleanup()
        else:
            cache.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["Stream", "Unary"])
async def test_caller_cancellation_does_not_retire_channel(grpc_stream_server, method):
    port, _, _, started = grpc_stream_server
    endpoint = f"127.0.0.1:{port}"
    async with aio_pool.Connection(endpoint, driver.DriverConfig(endpoint, "/local")) as conn:
        if method == "Stream":
            stream = await conn(b"", StreamStub, method)
            peer = await anext(stream)
            stream.cancel()
            with pytest.raises(asyncio.CancelledError):
                await anext(stream)
            assert await conn(b"", StreamStub, "Peer") == peer
        else:
            response = asyncio.create_task(conn(b"", StreamStub, method))
            assert await asyncio.to_thread(started.wait, 3)
            response.cancel()
            with pytest.raises(asyncio.CancelledError):
                await response
            assert await conn(b"", StreamStub, "Peer")


def test_failed_future_start_does_not_keep_retired_channel_busy():
    endpoint = "127.0.0.1:1"
    stub = MagicMock()
    stub.Unary.future.side_effect = ValueError("invalid request")
    with connection.Connection(endpoint, driver.DriverConfig(endpoint, "/local")) as conn:
        with pytest.raises(ValueError, match="invalid request"):
            conn.future(b"", lambda _: stub, "Unary")
        assert not conn._active_calls
        assert conn.begin_retirement()
        conn.finish_retirement(time.monotonic())
        assert conn._channel is None


@pytest.mark.parametrize("use_future", [False, True])
def test_rpc_start_after_retirement_reports_connection_loss(use_future):
    endpoint = "127.0.0.1:1"
    with connection.Connection(endpoint, driver.DriverConfig(endpoint, "/local")) as conn:
        prepare_call = conn._prepare_call

        def prepare_and_retire(*args):
            call = prepare_call(*args)
            assert conn.begin_retirement()
            conn.finish_retirement(time.monotonic())
            return call

        call = conn.future if use_future else conn
        with (
            patch.object(connection.Connection, "_prepare_call", side_effect=prepare_and_retire),
            pytest.raises(issues.ConnectionLost, match="Endpoint removed by discovery") as error,
        ):
            call(b"", StreamStub, "Unary")
        assert isinstance(error.value.__cause__, ValueError)
        assert not conn._active_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
async def test_close_lets_pending_unary_rpc_finish(grpc_stream_server, is_async):
    port, release, _, started = grpc_stream_server
    endpoint = f"127.0.0.1:{port}"
    config = driver.DriverConfig(endpoint, "/local")
    if is_async:
        conn = aio_pool.Connection(endpoint, config)
        response = asyncio.create_task(conn(b"", StreamStub, "Unary"))
    else:
        conn = connection.Connection(endpoint, config)
        response = asyncio.wrap_future(conn.future(b"", StreamStub, "Unary"))

    try:
        assert await asyncio.to_thread(started.wait, 3)
        if is_async:
            closing = asyncio.create_task(conn.close())
            await asyncio.sleep(0)
            assert not closing.done()
        else:
            conn.close()
        assert conn.closing
        assert conn._channel is not None

        release.set()
        assert await asyncio.wait_for(response, timeout=3) == b"unary response"
        if is_async:
            await asyncio.wait_for(closing, timeout=3)
    finally:
        release.set()
        if is_async:
            await conn.close()
        else:
            conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("request_body,error", [(b"unavailable", issues.Unavailable), (b"cancelled", issues.Cancelled)])
async def test_stream_reports_transport_failure_before_retirement(grpc_stream_server, is_async, request_body, error):
    port, release, _, _ = grpc_stream_server
    endpoint = f"127.0.0.1:{port}"
    config = driver.DriverConfig(endpoint, "/local")
    if is_async:
        callback = AsyncMock()
        async with aio_pool.Connection(endpoint, config) as conn:
            stream = await conn(request_body, StreamStub, "Stream", on_disconnected=callback)
            assert await anext(stream)
            release.set()
            with pytest.raises(error):
                await anext(stream)
    else:
        callback = MagicMock()
        with connection.Connection(endpoint, config) as conn:
            stream = conn(request_body, StreamStub, "Stream", on_disconnected=callback)
            assert next(stream)
            release.set()
            with pytest.raises(error):
                next(stream)

    if error is issues.Unavailable:
        callback.assert_called_once()
    else:
        callback.assert_not_called()


@pytest.mark.asyncio
async def test_unary_reports_transport_failure_before_retirement(grpc_stream_server):
    port, release, _, _ = grpc_stream_server
    endpoint = f"127.0.0.1:{port}"
    callback = AsyncMock()
    async with aio_pool.Connection(endpoint, driver.DriverConfig(endpoint, "/local")) as conn:
        release.set()
        with pytest.raises(issues.ConnectionLost):
            await conn(b"unavailable", StreamStub, "Unary", on_disconnected=callback)
        callback.assert_awaited_once()


class _GeneratorInterceptor(grpc.UnaryStreamClientInterceptor):
    def intercept_unary_stream(self, continuation, client_call_details, request):
        yield from continuation(client_call_details, request)


@pytest.mark.parametrize("finish", ["exhaust", "cancel", "close", "abandon", "deadline", "lazy-deadline"])
def test_discovery_drains_intercepted_stream(grpc_stream_server, finish):
    port, release, finished, _ = grpc_stream_server
    endpoint = f"127.0.0.1:{port}"
    channel = grpc.intercept_channel(grpc.insecure_channel(endpoint), _GeneratorInterceptor())
    with patch.object(connection, "channel_factory", return_value=channel):
        conn = connection.Connection(endpoint, driver.DriverConfig(endpoint))
    cache = pool.ConnectionsCache()
    cache.add(conn)
    try:
        stream = conn(b"", StreamStub, "Stream")
        if finish != "lazy-deadline":
            assert next(stream)
        cache.retire(conn, 0.5 if finish.endswith("deadline") else 60)
        assert not finished.wait(0.05)
        if finish == "exhaust":
            release.set()
            assert list(stream) == [b"last response"]
        elif finish == "abandon":
            del stream
        elif finish.endswith("deadline"):
            with conn.lock:
                assert conn.lock.wait_for(lambda: conn._channel is None, timeout=3)
            if finish == "deadline":
                assert finished.wait(3)
            with pytest.raises(issues.ConnectionLost):
                next(stream)
        else:
            getattr(stream, finish)()
        with conn.lock:
            assert conn.lock.wait_for(lambda: conn._channel is None, timeout=3)
    finally:
        cache.cleanup()


def test_stream_finished_before_registration_does_not_delay_retirement(grpc_stream_server):
    port, release, _, _ = grpc_stream_server
    endpoint = f"127.0.0.1:{port}"
    with connection.Connection(endpoint, driver.DriverConfig(endpoint, "/local")) as conn:
        stub = StreamStub(conn._channel)
        state = connection._RpcState(stub, "Stream", endpoint, conn.endpoint_key)
        release.set()
        stream = stub.Stream(b"", timeout=5)
        assert len(list(stream)) == 2
        assert stream.code() is grpc.StatusCode.OK
        conn._active_calls.add(state)
        conn._wrap_stream(stream, state, None)
        assert not conn._active_calls


def test_discovery_fast_fail_before_and_after_failure():
    cache = pool.ConnectionsCache()
    early = cache.add_fast_fail()
    waiting = cache.subscribe()
    cache.complete_discovery(issues.ConnectionFailure("missing database"))
    late = cache.add_fast_fail()

    for subscription in (early, late):
        with pytest.raises(issues.ConnectionFailure, match="missing database"):
            subscription.result(timeout=0)
    assert not waiting.done()
    cache.add(MagicMock())
    assert waiting.result(timeout=0) is None


@pytest.mark.parametrize("success", [False, True])
def test_discovery_cancelled_fast_fail_does_not_interrupt_other_waiters(success):
    cache = pool.ConnectionsCache()
    cancelled = cache.add_fast_fail()
    waiting = cache.add_fast_fail()
    assert cancelled.cancel()

    if success:
        cache.add(MagicMock())
        assert waiting.result(timeout=0) is None
    else:
        cache.complete_discovery(issues.ConnectionFailure("login failed"))
        with pytest.raises(issues.ConnectionFailure, match="login failed"):
            waiting.result(timeout=0)
    assert cancelled.cancelled()


def test_discovery_success_notifies_fast_fail_before_regular_callbacks():
    cache = pool.ConnectionsCache()
    entered = threading.Event()
    release = threading.Event()

    def callback(_):
        entered.set()
        release.wait(5)

    cache.subscribe().add_done_callback(callback)
    early = cache.add_fast_fail()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        completion = executor.submit(cache.add, MagicMock())
        try:
            assert entered.wait(2)
            assert early.result(timeout=0) is None
            assert cache.add_fast_fail().result(timeout=0) is None
            assert not completion.done()
        finally:
            release.set()
        assert completion.result(timeout=2)


@pytest.mark.parametrize("fail_fast", [False, True])
def test_discovery_timeout_does_not_wait_for_fast_fail_callback(fail_fast):
    client = pool.ConnectionPool.__new__(pool.ConnectionPool)
    client._driver_config = driver.DriverConfig("localhost:2135", "/local")
    cache = client._store = pool.ConnectionsCache()
    entered = threading.Event()
    release = threading.Event()

    def callback(_):
        entered.set()
        release.wait(5)

    waiters = [client.async_wait(fail_fast=True), client.async_wait(fail_fast=fail_fast)]
    # Fast-fail subscriptions are unordered. Block whichever callback runs first.
    for waiter in waiters:
        waiter.add_done_callback(callback)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        completion = executor.submit(cache.complete_discovery, issues.ConnectionFailure("login failed"))
        try:
            assert entered.wait(2)
            pending = next(waiter for waiter in waiters if not waiter.done())
            with patch.object(cache, "add_fast_fail" if fail_fast else "subscribe", return_value=pending):
                timeout = executor.submit(client.wait, timeout=0, fail_fast=fail_fast).exception(timeout=2)
            assert isinstance(timeout, concurrent.futures.TimeoutError)
            assert isinstance(timeout.__cause__, issues.ConnectionFailure)
            assert str(timeout.__cause__) == "login failed"
            assert not completion.done()
        finally:
            release.set()
        completion.result(timeout=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_discovery_reports_static_credentials_login_status(asynchronous):
    import ydb
    from ydb.credentials import ydb_auth_pb2, ydb_auth_v1_pb2_grpc

    class AuthService(ydb_auth_v1_pb2_grpc.AuthServiceServicer):
        def Login(self, request, context):
            response = ydb_auth_pb2.LoginResponse()
            response.operation.status = _apis.StatusIds.UNAUTHORIZED
            response.operation.issues.add(message=f"private RPC details: {request.password}")
            return response

    with concurrent.futures.ThreadPoolExecutor() as executor:
        server = grpc.server(executor)
        ydb_auth_v1_pb2_grpc.add_AuthServiceServicer_to_server(AuthService(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        credentials = ydb.StaticCredentials.from_user_password("user", "secret-password")
        client = (ydb.aio.Driver if asynchronous else ydb.Driver)(
            endpoint=f"127.0.0.1:{port}", database="/local", credentials=credentials
        )
        try:
            with pytest.raises(issues.ConnectionFailure) as failure:
                if asynchronous:
                    await client.wait(timeout=5, fail_fast=True)
                else:
                    client.wait(timeout=5, fail_fast=True)
            with pytest.raises(asyncio.TimeoutError if asynchronous else concurrent.futures.TimeoutError) as timeout:
                if asynchronous:
                    await client.wait(timeout=0)
                else:
                    client.wait(timeout=0)
            for error in (failure.value, timeout.value.__cause__):
                assert isinstance(error, issues.ConnectionFailure)
                assert str(error) == "Endpoint discovery failed: UNAUTHORIZED (400020)"
        finally:
            if asynchronous:
                await client.stop()
            else:
                client.stop()
            server.stop(0).wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("module", [pool, aio_pool])
async def test_discovery_wait_reports_latest_failure_until_recovery(module):
    client = module.ConnectionPool.__new__(module.ConnectionPool)
    client._driver_config = driver.DriverConfig("localhost:2135", "/local")
    cache = client._store = module.ConnectionsCache()
    asynchronous = module is aio_pool

    async def wait(fail_fast=False, timeout=0):
        if asynchronous:
            await client.wait(timeout=timeout, fail_fast=fail_fast)
        else:
            client.wait(timeout=timeout, fail_fast=fail_fast)

    timeout_error = asyncio.TimeoutError if asynchronous else concurrent.futures.TimeoutError
    with pytest.raises(timeout_error) as timeout:
        await wait()
    assert not isinstance(timeout.value.__cause__, issues.ConnectionFailure)

    cache.complete_discovery(issues.ConnectionFailure("old error"))
    cache.complete_discovery(issues.ConnectionFailure("missing database"))
    with pytest.raises(timeout_error) as timeout:
        await wait()
    assert isinstance(timeout.value.__cause__, issues.ConnectionFailure)
    assert str(timeout.value.__cause__) == "missing database"
    with pytest.raises(issues.ConnectionFailure, match="missing database"):
        await wait(fail_fast=True)

    conn = MagicMock()
    cache.add(conn)
    await wait(fail_fast=True, timeout=1)
    cache.remove(conn)
    with pytest.raises(timeout_error) as timeout:
        await wait()
    assert not isinstance(timeout.value.__cause__, issues.ConnectionFailure)


@pytest.mark.asyncio
async def test_async_discovery_failure_surfaces_when_last_connection_is_lost():
    cache = aio_pool.ConnectionsCache()
    conn = MagicMock()
    cache.add(conn)
    cache.complete_discovery(issues.ConnectionFailure("discovery unavailable"))

    assert await cache.get(fast_fail=True) is conn
    cache.remove(conn)
    with pytest.raises(issues.ConnectionFailure, match="discovery unavailable"):
        await cache.get(fast_fail=True, wait_timeout=0)


def test_discovery_unreachable_endpoint_keeps_address_in_debug_details_only():
    config = driver.DriverConfig("unreachable.example:2135", "/local")
    client = resolver.DiscoveryEndpointsResolver(config)
    with patch.object(connection.Connection, "ready_factory", return_value=None):
        assert client.resolve() is None

    assert config.endpoint in client.debug_details()
    assert str(client.discovery_error()) == "Failed to connect to the YDB discovery endpoint"


@pytest.mark.asyncio
async def test_async_discovery_unreachable_endpoint_keeps_address_in_debug_details_only():
    from ydb.aio import resolver as aio_resolver

    config = driver.DriverConfig("unreachable.example:2135", "/local")
    client = aio_resolver.DiscoveryEndpointsResolver(config)
    conn = AsyncMock()
    conn.connection_ready.side_effect = TimeoutError("private connection details")
    with patch.object(aio_resolver.conn_impl, "Connection", return_value=conn):
        assert await client.resolve() is None

    conn.close.assert_awaited_once_with()
    assert config.endpoint in client.debug_details()
    assert str(client.discovery_error()) == "Failed to connect to the YDB discovery endpoint"


@pytest.mark.parametrize(
    "cause, expected",
    [
        (issues.Unauthorized("private RPC details"), "UNAUTHORIZED (400020)"),
        (ValueError("private token"), "ConnectionError"),
        (None, "ConnectionError"),
    ],
    ids=["explicit-status", "non-ydb-cause", "suppressed-context"],
)
def test_discovery_credential_error_respects_explicit_cause(cause, expected):
    client = resolver.DiscoveryEndpointsResolver(driver.DriverConfig("localhost:2135", "/local"))

    def fail_login(*args, **kwargs):
        try:
            raise issues.NotFound("unrelated failure")
        except issues.NotFound:
            raise issues.ConnectionError("private credentials") from cause

    with patch.object(connection.Connection, "ready_factory", return_value=MagicMock(side_effect=fail_login)):
        assert client.resolve() is None

    assert str(client.discovery_error()) == f"Endpoint discovery failed: {expected}"


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_discovery_failure_omits_secrets_and_previous_attempts(asynchronous):
    from ydb.aio import resolver as aio_resolver

    config = driver.DriverConfig("localhost:2135", "/local")
    failures = [issues.NotFound("old error"), issues.Unauthenticated("secret token")]
    if asynchronous:
        client = aio_resolver.DiscoveryEndpointsResolver(config)
        with patch.object(aio_resolver.conn_impl, "Connection", return_value=AsyncMock(side_effect=failures)):
            assert await client.resolve() is None
            assert await client.resolve() is None
    else:
        client = resolver.DiscoveryEndpointsResolver(config)
        with patch.object(connection.Connection, "ready_factory", return_value=MagicMock(side_effect=failures)):
            assert client.resolve() is None
            assert client.resolve() is None

    message = str(client.discovery_error())
    assert "UNAUTHENTICATED" in message
    assert "secret token" not in message
    assert "old error" not in message
    assert "NOT_FOUND" not in message


def test_discovery_can_stop_after_recovering_from_a_failed_round():
    config = driver.DriverConfig("localhost:2135", "/local")
    cache = pool.ConnectionsCache()
    discovery = pool.Discovery(cache, config)
    discovery._base_emergency_retry_interval = 0
    discovery._resolver._base_discovery_interval = 0
    conn = connection.Connection(config.endpoint, config)
    cache.add(conn)

    outcomes = iter(["exception", "empty", "recovered", "stop"])

    def execute_round():
        outcome = next(outcomes)
        if outcome == "exception":
            raise RuntimeError("discovery unavailable")
        if outcome == "stop":
            discovery.stop()
        return outcome != "empty"

    with (
        patch.object(discovery, "execute_discovery", side_effect=execute_round) as execute,
        patch.object(cache, "complete_discovery", wraps=cache.complete_discovery) as complete,
    ):
        discovery.run()

    assert execute.call_count == 4
    assert isinstance(complete.call_args_list[0].args[0], issues.ConnectionFailure)
    assert isinstance(complete.call_args_list[1].args[0], issues.ConnectionFailure)
    assert complete.call_args_list[2].args == (None,)
    assert conn._channel is None


def test_retirement_closes_channel_if_thread_cannot_start():
    config = driver.DriverConfig("localhost:2135", "/local")
    cache = pool.ConnectionsCache()
    conn = connection.Connection(config.endpoint, config)
    cache.add(conn)

    with patch.object(threading.Thread, "start", side_effect=RuntimeError("threads exhausted")):
        cache.retire(conn, config.grpc_channel_shutdown_timeout)

    assert cache.size == 0
    assert not cache._retiring
    assert conn._channel is None


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_discovery_negotiates_snapshot_hash(asynchronous):
    from ydb.aio import resolver as aio_resolver

    discovery_api = _apis.ydb_discovery
    poll_started = threading.Event()
    requests = []
    replies = iter([b"", b"first", None, b"next", b"", b"again", b"blocked", b"recovered"])

    def list_endpoints(request, context):
        requests.append(request.snapshot_hash)
        snapshot = next(replies)
        if snapshot is None:
            context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, "no topology change")
        if snapshot == b"blocked":
            cancelled = threading.Event()
            assert context.add_callback(cancelled.set)
            poll_started.set()
            assert cancelled.wait(5)
        response = discovery_api.ListEndpointsResponse()
        response.operation.status = _apis.StatusIds.SUCCESS
        response.operation.result.Pack(discovery_api.ListEndpointsResult(snapshot_hash=snapshot))
        return response

    handler = grpc.unary_unary_rpc_method_handler(
        list_endpoints,
        request_deserializer=discovery_api.ListEndpointsRequest.FromString,
        response_serializer=discovery_api.ListEndpointsResponse.SerializeToString,
    )
    with concurrent.futures.ThreadPoolExecutor() as executor:
        server = grpc.server(executor)
        server.add_generic_rpc_handlers(
            (grpc.method_handlers_generic_handler("Ydb.Discovery.V1.DiscoveryService", {"ListEndpoints": handler}),)
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        config = driver.DriverConfig(f"127.0.0.1:{port}", "/local")
        client = (aio_resolver if asynchronous else resolver).DiscoveryEndpointsResolver(config)

        async def resolve():
            if asynchronous:
                return await client.resolve()
            return await asyncio.to_thread(client.resolve)

        try:
            assert (await resolve()).snapshot_hash == b""
            assert (await resolve()).snapshot_hash == b"first"
            with pytest.raises(resolver.DiscoveryUnchanged):
                await resolve()
            assert (await resolve()).snapshot_hash == b"next"
            assert (await resolve()).snapshot_hash == b""
            assert (await resolve()).snapshot_hash == b"again"
            assert requests == [b"", b"", b"first", b"first", b"next", b""]
            pending = asyncio.create_task(resolve())
            assert await asyncio.to_thread(poll_started.wait, 5)
            client.interrupt()
            assert await asyncio.wait_for(pending, timeout=3) is None
            assert (await resolve()).snapshot_hash == b"recovered"
            assert requests[-2:] == [b"again", b""]
        finally:
            server.stop(0).wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_driver_long_polls_and_stops(asynchronous):
    import ydb

    api = _apis.ydb_discovery
    polling = [(threading.Event(), threading.Event()) for _ in range(2)]
    polls = iter(polling)
    hashes = []
    deadlines = []

    def list_endpoints(request, context):
        hashes.append(request.snapshot_hash)
        deadlines.append(context.time_remaining())
        if request.snapshot_hash:
            if len(hashes) == 2:
                context.abort(grpc.StatusCode.DEADLINE_EXCEEDED, "unchanged")
            started, cancelled = next(polls)
            context.add_callback(cancelled.set)
            started.set()
            cancelled.wait(5)
        result = api.ListEndpointsResult(snapshot_hash=b"snapshot")
        result.endpoints.add(address="127.0.0.1", port=port, node_id=1)
        response = api.ListEndpointsResponse()
        response.operation.status = _apis.StatusIds.SUCCESS
        response.operation.result.Pack(result)
        return response

    handler = grpc.unary_unary_rpc_method_handler(
        list_endpoints,
        request_deserializer=api.ListEndpointsRequest.FromString,
        response_serializer=api.ListEndpointsResponse.SerializeToString,
    )
    with concurrent.futures.ThreadPoolExecutor() as executor:
        server = grpc.server(executor)
        server.add_generic_rpc_handlers(
            (grpc.method_handlers_generic_handler("Ydb.Discovery.V1.DiscoveryService", {"ListEndpoints": handler}),)
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        client = (ydb.aio.Driver if asynchronous else ydb.Driver)(
            endpoint=f"grpc://127.0.0.1:{port}", database="/local"
        )
        try:
            assert await asyncio.to_thread(polling[0][0].wait, 5)
            assert hashes == [b"", b"snapshot", b"snapshot"]
            assert 0 < deadlines[0] <= 11
            assert all(59 <= timeout <= 121 for timeout in deadlines[1:])
            discovery = client._discovery if asynchronous else client._discovery_thread
            discovery.notify_disconnected()
            assert await asyncio.to_thread(polling[0][1].wait, 5)
            assert await asyncio.to_thread(polling[1][0].wait, 5)
            assert hashes == [b"", b"snapshot", b"snapshot", b"", b"snapshot"]
        finally:
            try:
                if asynchronous:
                    await asyncio.wait_for(client.stop(), timeout=3)
                else:
                    await asyncio.wait_for(asyncio.to_thread(client.stop), timeout=3)
                cancelled_by_driver = await asyncio.to_thread(polling[1][1].wait, 1)
            finally:
                server.stop(0).wait()
        assert cancelled_by_driver


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["connect", "request"])
@pytest.mark.parametrize("cancel", [True, False], ids=["cancel", "connection_failure"])
async def test_async_discovery_closes_connection_on_failure(stage, cancel):
    from ydb.aio import resolver as aio_resolver

    config = driver.DriverConfig("localhost:2135", "/local")
    client = aio_resolver.DiscoveryEndpointsResolver(config)
    conn = AsyncMock()
    operation = conn.connection_ready if stage == "connect" else conn
    started = asyncio.Event()

    async def fail(*args, **kwargs):
        started.set()
        if cancel:
            await asyncio.Event().wait()
        raise issues.ConnectionLost("server disconnected")

    operation.side_effect = fail
    with patch.object(aio_resolver.conn_impl, "Connection", return_value=conn):
        task = asyncio.create_task(client.resolve())
        await asyncio.wait_for(started.wait(), timeout=3)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task is None
            assert config.endpoint in client.debug_details()
    conn.close.assert_awaited_once()


def test_disconnect_during_initial_discovery_discards_in_flight_hash():
    config = driver.DriverConfig("localhost:2135", "/local")
    client = resolver.DiscoveryEndpointsResolver(config)
    snapshot = resolver.DiscoveryResult("dc", [])
    snapshot.snapshot_hash = b"stale"

    def disconnect_before_reply(*args, **kwargs):
        client.interrupt()
        return snapshot

    with patch.object(
        connection.Connection, "ready_factory", return_value=MagicMock(side_effect=disconnect_before_reply)
    ):
        assert client.resolve() is snapshot
    assert client.snapshot_hash == b""


class TestStrictSerializableReadWrite(unittest.TestCase):
    def _make_tx(self):
        driver = MagicMock()
        driver._driver_config.endpoint = "localhost:2135"
        driver._driver_config.database = "/Root/test"
        session = MagicMock()
        session._driver_config = driver._driver_config
        session.session_id = "session"
        session.node_id = None
        session._endpoint_key = None
        session._settings = None
        tx = QueryTxContext(driver, session, QueryStrictSerializableReadWrite())
        return tx, session

    def test_mode_uses_field_seven(self):
        tx, _ = self._make_tx()
        request = create_execute_query_request(
            query="UPSERT INTO t (id) VALUES (1)",
            session_id="session",
            tx_id=None,
            commit_tx=True,
            tx_mode=tx._tx_state.tx_mode,
            syntax=None,
            exec_mode=None,
            stats_mode=None,
            schema_inclusion_mode=None,
            result_set_format=None,
            arrow_format_settings=None,
            parameters=None,
            concurrent_result_sets=None,
            pool_id=None,
        ).to_proto()
        settings = request.tx_control.begin_tx
        self.assertEqual(settings.WhichOneof("tx_mode"), "strict_serializable_read_write")
        self.assertEqual(settings.DESCRIPTOR.fields_by_name["strict_serializable_read_write"].number, 7)

    def test_explicit_commit_timestamp_and_absence(self):
        for timestamp in (_apis.ydb_common_pb2.VirtualTimestamp(plan_step=2**64 - 1, tx_id=2**63), None):
            with self.subTest(timestamp=timestamp):
                tx, session = self._make_tx()
                tx._tx_state._change_state(QueryTxStateEnum.BEGINED)
                response = _apis.ydb_query.CommitTransactionResponse(status=_apis.StatusIds.SUCCESS)
                if timestamp is not None:
                    response.commit_timestamp.CopyFrom(timestamp)
                wrap_tx_commit_response(None, response, session, tx._tx_state, tx)
                if timestamp is None:
                    self.assertIsNone(tx.commit_timestamp)
                else:
                    self.assertEqual(tx.commit_timestamp.plan_step, 2**64 - 1)
                    self.assertEqual(tx.commit_timestamp.tx_id, 2**63)
                    self.assertEqual(tx.commit_timestamp.database, "/Root/test")

    def test_failed_explicit_commit_does_not_publish_timestamp(self):
        tx, session = self._make_tx()
        tx._tx_state._change_state(QueryTxStateEnum.BEGINED)
        response = _apis.ydb_query.CommitTransactionResponse(status=_apis.StatusIds.BAD_REQUEST)
        response.commit_timestamp.plan_step = 5
        with self.assertRaises(issues.Error):
            wrap_tx_commit_response(None, response, session, tx._tx_state, tx)
        self.assertIsNone(tx.commit_timestamp)

    def test_execute_timestamp_only_from_trailing_part(self):
        tx, _ = self._make_tx()
        early = _apis.ydb_query.ExecuteQueryResponsePart(status=_apis.StatusIds.SUCCESS)
        early.commit_timestamp.plan_step = 9
        trailing = _apis.ydb_query.ExecuteQueryResponsePart(status=_apis.StatusIds.SUCCESS)
        trailing.commit_timestamp.plan_step = 10
        trailing.commit_timestamp.tx_id = 11
        with patch.object(type(tx), "_execute_call", return_value=iter((early, trailing))):
            stream = tx.execute("UPSERT INTO t (id) VALUES (1)", commit_tx=True)
            self.assertIsNone(tx.commit_timestamp)
            list(stream)
        self.assertEqual((tx.commit_timestamp.plan_step, tx.commit_timestamp.tx_id), (10, 11))

        tx, _ = self._make_tx()
        with patch.object(
            type(tx), "_execute_call", return_value=iter((early, trailing.__class__(status=_apis.StatusIds.SUCCESS)))
        ):
            list(tx.execute("UPSERT INTO t (id) VALUES (1)", commit_tx=True))
        self.assertIsNone(tx.commit_timestamp)

    def test_interrupted_stream_does_not_publish_timestamp(self):
        tx, _ = self._make_tx()
        part = _apis.ydb_query.ExecuteQueryResponsePart(status=_apis.StatusIds.SUCCESS)
        part.commit_timestamp.plan_step = 4

        def responses():
            yield part
            raise RuntimeError("stream interrupted")

        with patch.object(type(tx), "_execute_call", return_value=responses()), self.assertRaises(RuntimeError):
            list(tx.execute("UPSERT INTO t (id) VALUES (1)", commit_tx=True))
        self.assertIsNone(tx.commit_timestamp)

    def test_execute_without_commit_does_not_publish_timestamp(self):
        tx, _ = self._make_tx()
        part = _apis.ydb_query.ExecuteQueryResponsePart(status=_apis.StatusIds.SUCCESS)
        part.commit_timestamp.plan_step = 4
        with patch.object(type(tx), "_execute_call", return_value=iter((part,))):
            list(tx.execute("SELECT 1"))
        self.assertIsNone(tx.commit_timestamp)

    def test_unsigned_order_and_database_scope(self):
        def ts(step, tx_id, database="/Root/test", endpoint="localhost:2135"):
            return VirtualTimestamp(step, tx_id, database, endpoint)

        self.assertLess(ts(1, 2**64 - 1), ts(2, 0))
        self.assertLess(ts(2, 1), ts(2, 2**63))
        self.assertEqual(ts(2, 1), ts(2, 1))
        self.assertNotEqual(ts(2, 1), object())
        with self.assertRaises(TypeError):
            _ = ts(2, 1) < object()
        for other in (ts(2, 1, database="/Root/other"), ts(2, 1, endpoint="other:2135"), ts(2, 1, endpoint=None)):
            with self.assertRaises(ValueError):
                _ = ts(2, 1) < other
            with self.assertRaises(ValueError):
                _ = ts(2, 1) == other
        for coordinates in ((-1, 0), (2**64, 0), (0, -1), (0, 2**64)):
            with self.assertRaises(ValueError):
                ts(*coordinates)


@pytest.mark.parametrize(
    "method",
    [
        "retry_operation_sync",
        "retry_operation_async",
        "retry_tx_sync",
        "retry_tx_async",
        "execute_with_retries",
        "execute_with_retries_async",
    ],
)
def test_stopped_pool_rejects_work_before_scheduling(method):
    session_pool = _make_pool()
    session_pool.stop()
    operation = MagicMock()
    argument = "SELECT 1" if method.startswith("execute") else operation
    with pytest.raises(issues.SessionPoolClosed):
        getattr(session_pool, method)(argument)
    operation.assert_not_called()


def test_unimplemented_rpc_does_not_disconnect():
    error = MagicMock(spec=grpc.Call)
    error.code.return_value = grpc.StatusCode.UNIMPLEMENTED
    disconnect = MagicMock()
    result = connection._rpc_error_handler("request", error, disconnect)
    assert isinstance(result, issues.Unimplemented)
    disconnect.assert_not_called()


def test_custom_channel_options_override_defaults_without_mutating_config():
    options = [("grpc.max_send_message_length", 123)]
    config = driver.DriverConfig(endpoint="localhost:2135", database="/local", channel_options=options)
    merged = connection._construct_channel_options(config)
    assert [value for key, value in merged if key == "grpc.max_send_message_length"] == [123]
    assert "grpc.max_receive_message_length" in dict(merged)
    assert options == [("grpc.max_send_message_length", 123)]


@pytest.mark.parametrize("already_done", [True, False])
def test_stream_callback_keeps_first_completion(already_done):
    from types import SimpleNamespace

    from ydb.interceptor import on_event_callback

    future = concurrent.futures.Future()
    if already_done:
        future.set_result("first")
    error = grpc.RpcError()
    state = SimpleNamespace(condition=threading.Condition(), response=None, due=set(), code=grpc.StatusCode.UNAVAILABLE)
    on_event_callback(future, error, MagicMock())(state)
    if already_done:
        assert future.result() == "first"
    else:
        assert future.exception() is error


def test_query_session_delete_remains_idempotent_after_cleanup_errors():
    session = QuerySession(MagicMock())
    session._session_id = "session-id"
    session._stream = MagicMock()
    session._stream.cancel.side_effect = issues.ConnectionLost("cancel failed")
    session._delete_call = MagicMock(side_effect=issues.ConnectionLost("delete failed"))

    session.delete()
    session.delete()

    assert session.is_closed
    session._stream.cancel.assert_called_once_with()
    session._delete_call.assert_called_once_with(settings=None)


def test_query_drain_reports_error_without_masking_body_exception():
    from ydb.query.base import SyncResponseContextIterator

    error = issues.ConnectionLost("drain failed")
    on_error = MagicMock()
    on_finish = MagicMock()
    response = SyncResponseContextIterator(iter([1]), MagicMock(side_effect=error), on_error, on_finish)

    with pytest.raises(ValueError, match="body failed"), response:
        raise ValueError("body failed")

    on_error.assert_called_once_with(error)
    on_finish.assert_called_once_with(error)


def test_committed_transaction_cannot_be_reopened():
    from .transaction import QueryTxState, QueryTxStateEnum

    state = QueryTxState(QueryStrictSerializableReadWrite())
    state._change_state(QueryTxStateEnum.COMMITTED)
    with pytest.raises(RuntimeError, match="Transaction could not be moved from COMMITTED to BEGINED"):
        state._change_state(QueryTxStateEnum.BEGINED)
    assert state._state is QueryTxStateEnum.COMMITTED
