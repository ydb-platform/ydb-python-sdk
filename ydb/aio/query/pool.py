from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from contextlib import AsyncExitStack
from typing import (
    Callable,
    Optional,
    List,
    Dict,
    Any,
    Union,
)

from .session import (
    QuerySession,
)
from ...retries import (
    RetrySettings,
    retry_operation_async,
)
from ...query.base import BaseQueryTxMode, QueryExplainResultFormat
from ...query.base import QueryClientSettings
from ...query.pool import _SessionAcquireBudget
from ... import convert
from ... import issues
from ...observability.metrics import create_query_session_pool_metrics
from ..._grpc.grpcwrapper import common_utils
from ..._grpc.grpcwrapper import ydb_query_public_types as _ydb_query_public

logger = logging.getLogger(__name__)


class QuerySessionPool:
    """QuerySessionPool is an object to simplify operations with sessions of Query Service."""

    def __init__(
        self,
        driver: common_utils.SupportedDriverType,
        size: int = 100,
        *,
        query_client_settings: Optional[QueryClientSettings] = None,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        name: Optional[str] = None,
    ):
        """
        :param driver: A driver instance
        :param size: Size of session pool
        :param query_client_settings: ydb.QueryClientSettings object to configure QueryService behavior
        :param name: Optional session pool name for observability metrics.
        """

        self._driver = driver
        self._size = size
        self._stopped = False
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._notified_waiters = 0
        self._queue: asyncio.Queue[QuerySession] = asyncio.Queue()
        self._current_size = 0
        self._loop = asyncio.get_running_loop() if loop is None else loop
        self._query_client_settings = query_client_settings
        self._metrics = create_query_session_pool_metrics(name, driver, self._size)

    async def _create_new_session(self):
        session = QuerySession(self._driver, settings=self._query_client_settings)
        self._metrics.attach(session)
        with self._metrics.measure_create():
            await session.create()
        logger.debug(f"New session was created for pool. Session id: {session.session_id}")
        return session

    async def _create_session_with_timeout(self, timeout: float) -> QuerySession:
        # wait_for can swallow external cancellation if creation finishes in
        # the same loop iteration on Python 3.10 and 3.11.
        creation = asyncio.create_task(self._create_new_session())
        try:
            done, _ = await asyncio.wait([creation], timeout=timeout)
            if not done:
                self._metrics.on_timeout()
                raise issues.SessionPoolEmpty("Timeout on acquire session")
        except BaseException:
            creation.cancel()
            # Keep the slot reserved until cleanup finishes. asyncio.wait
            # lets repeated cancellations interrupt only the caller's wait.
            cleanup = asyncio.create_task(self._discard_creation(creation))
            cancelled = None
            while not cleanup.done():
                try:
                    await asyncio.wait([cleanup])
                except asyncio.CancelledError as exc:
                    cancelled = exc
            cleanup.result()
            if cancelled is not None:
                raise cancelled
            raise
        return creation.result()

    @staticmethod
    async def _discard_creation(creation: asyncio.Task[QuerySession]) -> None:
        await asyncio.gather(creation, return_exceptions=True)
        if not creation.cancelled() and creation.exception() is None:
            await creation.result().delete()

    def _wake_next(self) -> None:
        if self._waiters:
            # Reserve one slot until the notified acquire resumes or gives it up.
            self._notified_waiters += 1
            self._waiters.popleft().set_result(None)

    async def _wait_for_capacity(self, timeout: Optional[float]) -> None:
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        waiter = loop.create_future()
        self._waiters.append(waiter)
        try:
            with self._metrics.track_pending():
                # asyncio.wait leaves the future untouched on timeout or cancellation.
                if timeout is None or timeout > 0:
                    await asyncio.wait([waiter], timeout=timeout)
                if self._stopped:
                    return
                if not waiter.done() or (deadline is not None and loop.time() >= deadline):
                    self._metrics.on_timeout()
                    raise issues.SessionPoolEmpty("Timeout on acquire session")
        except BaseException:
            # A notified waiter can still fail while reporting metrics on exit.
            if waiter.done():
                self._wake_next()
            raise
        finally:
            if waiter.done():
                self._notified_waiters -= 1
            else:
                self._waiters.remove(waiter)

    async def acquire(self, timeout: Optional[float] = None) -> QuerySession:
        """Acquire a session from Session Pool.

        :param timeout: Seconds to wait when pool is exhausted. Overrides the pool-level acquire_timeout.
            None falls back to the pool-level default (which is also None — wait indefinitely).

        :return A QuerySession object.
        """

        return await self._acquire(timeout)

    async def _acquire(self, timeout: Optional[float], deadline: Optional[float] = None) -> QuerySession:
        in_use = self._current_size - self._queue.qsize()
        if not self._stopped and in_use + self._notified_waiters >= self._size:
            await self._wait_for_capacity(timeout)

        if self._stopped:
            logger.error("An attempt to take session from closed session pool.")
            raise RuntimeError("An attempt to take session from closed session pool.")

        immediate = deadline is not None and timeout == 0
        reserved = self._notified_waiters if immediate else 0
        while self._queue.qsize() > reserved:
            session = self._queue.get_nowait()
            if session.is_active:
                self._metrics.on_acquired(session)
                logger.debug(f"Acquired active session from queue: {session.session_id}")
                return session
            self._current_size -= 1
            logger.debug(f"Acquired dead session from queue: {session.session_id}")
            if not immediate:
                break

        logger.debug(f"Session pool is not large enough: {self._current_size} < {self._size}, will create new one.")

        self._current_size += 1
        try:
            if deadline is None:
                session = await self._create_new_session()
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._metrics.on_timeout()
                    raise issues.SessionPoolEmpty("Timeout on acquire session")
                session = await self._create_session_with_timeout(remaining)
        except BaseException as exc:
            self._current_size -= 1
            self._wake_next()
            if isinstance(exc, Exception):
                logger.warning("Failed to create new session")
            raise

        return session

    async def release(self, session: QuerySession) -> None:
        """Release a session back to Session Pool."""
        self._metrics.on_released(session)
        self._queue.put_nowait(session)
        self._wake_next()
        logger.debug("Session returned to queue: %s", session.session_id)

    def checkout(self, timeout: Optional[float] = None) -> "SimpleQuerySessionCheckoutAsync":
        """Return a Session context manager, that acquires session on enter and releases session on exit.

        :param timeout: Seconds to wait when pool is exhausted. Overrides the pool-level acquire_timeout.
        """

        return SimpleQuerySessionCheckoutAsync(self, timeout)

    async def retry_operation_async(
        self, callee: Callable, retry_settings: Optional[RetrySettings] = None, *args, **kwargs
    ):
        """Special interface to execute a bunch of commands with session in a safe, retriable way.

        :param callee: A function, that works with session.
        :param retry_settings: RetrySettings object.

        :return: Result sets or exception in case of execution errors.
        """

        retry_settings = RetrySettings() if retry_settings is None else retry_settings
        budget = _SessionAcquireBudget(retry_settings.max_session_acquire_timeout)

        async def wrapped_callee():
            async with AsyncExitStack() as stack:
                with budget as timeout:
                    if timeout is None:
                        session = await stack.enter_async_context(self.checkout())
                    else:
                        session = await self._acquire(timeout, budget.deadline)
                        stack.push_async_callback(self.release, session)
                return await callee(session, *args, **kwargs)

        return await retry_operation_async(wrapped_callee, budget.retry_settings(retry_settings))

    async def retry_tx_async(
        self,
        callee: Callable,
        tx_mode: Optional[BaseQueryTxMode] = None,
        retry_settings: Optional[RetrySettings] = None,
        *args,
        **kwargs,
    ):
        """Special interface to execute a bunch of commands with transaction in a safe, retriable way.

        :param callee: A function, that works with session.
        :param tx_mode: Transaction mode, which is a one from the following choices:
          1) QuerySerializableReadWrite() which is default mode;
          2) QueryOnlineReadOnly(allow_inconsistent_reads=False);
          3) QuerySnapshotReadOnly();
          4) QuerySnapshotReadWrite();
          5) QueryStaleReadOnly().
        :param retry_settings: RetrySettings object.

        :return: Result sets or exception in case of execution errors.
        """

        tx_mode = tx_mode if tx_mode else _ydb_query_public.QuerySerializableReadWrite()

        async def wrapped_callee(session: QuerySession):
            tx = session.transaction(tx_mode=tx_mode)
            async with tx:
                if tx_mode.name in ["serializable_read_write", "snapshot_read_only"]:
                    await tx.begin()
                result = await callee(tx, *args, **kwargs)
                await tx.commit()
            return result

        return await self.retry_operation_async(wrapped_callee, retry_settings)

    async def execute_with_retries(
        self,
        query: str,
        parameters: Optional[dict] = None,
        retry_settings: Optional[RetrySettings] = None,
        *args,
        pool_id: Optional[str] = None,
        **kwargs,
    ) -> List[convert.ResultSet]:
        """Special interface to execute a one-shot queries in a safe, retriable way.
        Note: this method loads all data from stream before return, do not use this
        method with huge read queries.

        :param query: A query, yql or sql text.
        :param parameters: dict with parameters and YDB types;
        :param retry_settings: RetrySettings object.
        :param pool_id: Optional resource pool ID for routing the query to a specific resource pool.

        :return: Result sets or exception in case of execution errors.
        """

        async def wrapped_callee(session: QuerySession):
            it = await session.execute(query, parameters, *args, pool_id=pool_id, **kwargs)
            return await convert.aggregate_result_sets_by_index_async(it)

        return await self.retry_operation_async(wrapped_callee, retry_settings)

    async def explain_with_retries(
        self,
        query: str,
        parameters: Optional[dict] = None,
        *,
        result_format: QueryExplainResultFormat = QueryExplainResultFormat.STR,
        retry_settings: Optional[RetrySettings] = None,
    ) -> Union[str, Dict[str, Any]]:
        """
        Explain a query in retriable way. No real query execution will happen.

        :param query: A query, yql or sql text.
        :param parameters: dict with parameters and YDB types;
        :param result_format: Return format: string or dict.
        :param retry_settings: RetrySettings object.
        :return: Parsed query plan.
        """

        async def callee(session: QuerySession):
            return await session.explain(query, parameters, result_format=result_format)

        return await self.retry_operation_async(callee, retry_settings)

    async def stop(self):
        self._stopped = True
        while self._waiters:
            self._wake_next()

        tasks = []
        while True:
            try:
                session = self._queue.get_nowait()
                session._session_metrics.count_closed("pool_graceful_shutdown")
                tasks.append(session.delete())
            except asyncio.QueueEmpty:
                break

        await asyncio.gather(*tasks)

        logger.debug("All session were deleted.")
        self._metrics.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.stop()


class SimpleQuerySessionCheckoutAsync:
    _session: Optional[QuerySession]

    def __init__(self, pool: QuerySessionPool, timeout: Optional[float] = None):
        self._pool = pool
        self._timeout = timeout
        self._session = None

    async def __aenter__(self) -> QuerySession:
        self._session = await self._pool.acquire(timeout=self._timeout)
        return self._session

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._session is not None:
            await self._pool.release(self._session)
