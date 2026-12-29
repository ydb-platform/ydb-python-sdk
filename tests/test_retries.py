import asyncio
import gc
import weakref
from contextlib import suppress

import grpc
import pytest

import ydb
from ydb import connection
from ydb.aio import connection as aio_connection


class Payload:
    def __init__(self):
        self.data = b"x" * 1024 * 1024


class BadRequestError(Exception):
    pass


class CError(Exception):
    # Simulate an exception that might not participate well in GC
    pass


@pytest.mark.asyncio
async def test_retry_operation_memory_leak():
    weak_refs = []

    async def my_coro():
        payload = Payload()
        weak_refs.append(weakref.ref(payload))

        # We simulate a reference cycle without relying on Pydantic's Rust-based errors.
        # By chaining exceptions, we build a traceback that points back to this frame.
        try:
            raise CError("inner")
        except CError as e:
            raise BadRequestError("bad request") from e

    with suppress(BadRequestError):
        await ydb.aio.retry_operation(my_coro)

    # Run the event loop briefly and trigger garbage collection
    for _ in range(3):
        await asyncio.sleep(0)
        gc.collect()

    # The payload should be garbage collected because the reference cycle
    # involving the generator yielded result, the traceback, and the local frame
    # was explicitly broken by setting result.exc = None in the retry implementation.
    assert not any(w() is not None for w in weak_refs)


def _lost_reply():
    return grpc.aio.AioRpcError(grpc.StatusCode.UNAVAILABLE, (), (), "lost reply")


def _drain_then_fail(stream, hide_parts):
    for part in stream:
        assert part.status == ydb.StatusCode.SUCCESS
        if not hide_parts:
            yield part
    raise _lost_reply()


async def _drain_then_fail_async(stream, hide_parts):
    async for part in stream:
        assert part.status == ydb.StatusCode.SUCCESS
        if not hide_parts:
            yield part
    raise _lost_reply()


def _lose_first_reply(monkeypatch, method, calls, hide_parts):
    """Let YDB finish the RPC, then replace its first successful reply with status 14."""
    sync_call = connection._RpcState.__call__
    async_response = aio_connection._RpcState.response

    def intercept(state, response, drain_stream):
        if state.rpc_name == method:
            calls.append(method)
            if len(calls) == 1:
                if method == "ExecuteQuery":
                    return drain_stream(response, hide_parts)
                assert response.status == ydb.StatusCode.SUCCESS
                raise _lost_reply()
        return response

    def call(state, *args, **kwargs):
        return intercept(state, sync_call(state, *args, **kwargs), _drain_then_fail)

    async def response(state, rpc):
        return intercept(state, await async_response(state, rpc), _drain_then_fail_async)

    monkeypatch.setattr(connection._RpcState, "__call__", call)
    monkeypatch.setattr(aio_connection._RpcState, "response", response)


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "operation,hide_parts",
    [
        ("commit", False),
        ("execute_with_retries", False),
        pytest.param("commit_tx", True, id="commit_tx-no-parts"),
        pytest.param("commit_tx", False, id="commit_tx-end-of-stream"),
    ],
)
@pytest.mark.parametrize("limit,idempotent", [(None, False), (0, False), (1, False), (10, True)])
async def test_query_lost_reply(
    driver, driver_sync, table_name, monkeypatch, is_async, operation, hide_parts, limit, idempotent
):
    with ydb.QuerySessionPool(driver_sync) as setup:
        setup.execute_with_retries(f"UPSERT INTO {table_name} (id, i64Val) VALUES (1, 0)")

    method = "CommitTransaction" if operation == "commit" else "ExecuteQuery"
    calls = []
    errors = []
    settings = None
    if limit is not None:
        settings = ydb.RetrySettings(max_retries=limit, idempotent=idempotent, on_ydb_error_callback=errors.append)
    value = "1" if idempotent else "i64Val + 1"
    update = f"UPDATE {table_name} SET i64Val = {value} WHERE id = 1"
    callbacks = []

    def increment(tx):
        callbacks.append(tx)
        with tx.execute(update, commit_tx=operation == "commit_tx"):
            pass

    async def increment_async(tx):
        callbacks.append(tx)
        async with await tx.execute(update, commit_tx=operation == "commit_tx"):
            pass

    error = None
    with monkeypatch.context() as patch:
        _lose_first_reply(patch, method, calls, hide_parts)
        try:
            if is_async:
                async with ydb.aio.QuerySessionPool(driver) as pool:
                    if operation != "execute_with_retries":
                        await pool.retry_tx_async(increment_async, retry_settings=settings)
                    else:
                        await pool.execute_with_retries(update, retry_settings=settings)
            else:
                with ydb.QuerySessionPool(driver_sync) as pool:
                    if operation != "execute_with_retries":
                        pool.retry_tx_sync(increment, retry_settings=settings)
                    else:
                        pool.execute_with_retries(update, retry_settings=settings)
        except ydb.Error as exc:
            error = exc

    with ydb.QuerySessionPool(driver_sync) as reader:
        result = reader.execute_with_retries(f"SELECT i64Val FROM {table_name} WHERE id = 1")
        assert result[0].rows[0]["i64Val"] == 1
    assert len(calls) == (2 if idempotent else 1)
    if operation != "execute_with_retries":
        assert len(callbacks) == len(calls)
    _assert_retry_outcome(method, idempotent, errors if settings else None, error)


def _assert_retry_outcome(method, idempotent, errors, error):
    expected = ydb.ConnectionLost if method == "CommitTransaction" else ydb.Unavailable
    if errors is not None:
        assert isinstance(errors[0], expected)
        if not idempotent:
            assert errors == [error]
    if idempotent:
        assert error is None
    else:
        assert isinstance(error, expected)


@pytest.mark.parametrize("operation", ["execute_with_retries_async", "retry_operation_async", "retry_tx_async"])
def test_query_worker_lost_reply(driver_sync, table_name, monkeypatch, operation):
    update = f"UPDATE {table_name} SET i64Val = i64Val + 1 WHERE id = 1"
    method = "CommitTransaction" if operation == "retry_tx_async" else "ExecuteQuery"
    calls = []
    errors = []
    attempts = []

    with ydb.QuerySessionPool(driver_sync, workers_threads_count=1) as pool:
        pool.execute_with_retries(f"UPSERT INTO {table_name} (id, i64Val) VALUES (1, 0)")

        @ydb.ydb_retry(max_retries=1, backoff_slot_duration=0, on_ydb_error_callback=errors.append)
        def increment():
            attempts.append(operation)
            if operation == "execute_with_retries_async":
                return pool.execute_with_retries_async(update).result(timeout=10)
            submit = getattr(pool, operation)
            return submit(lambda session_or_tx: list(session_or_tx.execute(update))).result(timeout=10)

        error = None
        with monkeypatch.context() as patch:
            _lose_first_reply(patch, method, calls, hide_parts=False)
            try:
                increment()
            except ydb.Error as exc:
                error = exc

    with ydb.QuerySessionPool(driver_sync) as reader:
        result = reader.execute_with_retries(f"SELECT i64Val FROM {table_name} WHERE id = 1")
        assert result[0].rows[0]["i64Val"] == 1
    assert attempts == [operation]
    assert calls == [method]
    assert isinstance(error, ydb.ConnectionLost if method == "CommitTransaction" else ydb.Unavailable)
    assert errors == [error]
