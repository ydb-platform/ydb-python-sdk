from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from concurrent import futures
from contextlib import ExitStack
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Union,
)

from ydb import convert, issues
from ydb._grpc.grpcwrapper import ydb_query_public_types as _ydb_query_public
from ydb.observability.metrics import create_query_session_pool_metrics
from ydb.retries import (
    RetrySettings,
    retry_operation_sync,
)
from ydb.settings import BaseRequestSettings

from .base import BaseQueryTxMode, QueryClientSettings, QueryExplainResultFormat
from .session import (
    QuerySession,
)

if TYPE_CHECKING:
    from ydb.driver import Driver as SyncDriver

logger = logging.getLogger(__name__)


@dataclass
class _CheckoutDeadline:
    pool: object | None
    expires: float
    attempt_expires: float | None = None
    exhausted: bool = False


_checkout_deadline: ContextVar[_CheckoutDeadline | None] = ContextVar("checkout_deadline", default=None)


class _SessionAcquireBudget:
    """Measure only the time entering checkouts, including failed attempts."""

    def __init__(self, pool: object, timeout: float | None):
        self._pool = pool
        self._remaining = timeout

    @staticmethod
    def limits(pool: object, timeout: float | None) -> tuple[float | None, float | None]:
        # A public override may have spent part of the timeout before delegating.
        current = _checkout_deadline.get()
        if current is None or current.pool is not pool:
            return timeout, None
        now = time.monotonic()
        remaining = max(0, current.expires - now)
        if timeout is None or timeout >= remaining:
            current.attempt_expires = current.expires
            return remaining, current.expires

        # A shorter timeout applies to this acquisition only, including creation.
        deadline = now + timeout
        current.attempt_expires = deadline if timeout > 0 else None
        return timeout, deadline

    @staticmethod
    def timeout_error(pool: object) -> issues.SessionPoolEmpty:
        # A pool timer may fire just before the monotonic deadline. Only a
        # timer set for the entire remaining budget is terminal.
        current = _checkout_deadline.get()
        if current is not None and current.pool is pool and current.attempt_expires == current.expires:
            current.exhausted = True
        return issues.SessionPoolEmpty("Timeout on acquire session")

    def __enter__(self) -> float | None:
        if self._remaining is not None:
            self._deadline = _CheckoutDeadline(self._pool, time.monotonic() + self._remaining)
            self._token = _checkout_deadline.set(self._deadline)
        return self._remaining

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._remaining is None:
            return

        _checkout_deadline.reset(self._token)
        # Child tasks can retain a copy of the checkout context after it ends.
        self._deadline.pool = None
        timeout = self._remaining
        now = self._deadline.expires if self._deadline.exhausted else time.monotonic()
        self._remaining = self._deadline.expires - now
        if isinstance(exc_val, (issues.SessionPoolEmpty, issues.SessionPoolClosed)):
            return

        # A late success must release the session without starting the operation.
        # Keep the original RPC error when only the shorter attempt expired.
        attempt = self._deadline.attempt_expires
        limit = self._deadline.expires if attempt is None else attempt
        if now >= limit and (
            (exc_type is None and timeout > 0) or isinstance(exc_val, (futures.TimeoutError, asyncio.TimeoutError))
        ):
            raise issues.SessionPoolEmpty("Timeout on acquire session")
        if self._remaining <= 0 and isinstance(exc_val, issues.Error):
            raise issues.SessionPoolEmpty("Timeout on acquire session")

    def retry_settings(self, settings: RetrySettings) -> RetrySettings:
        if self._remaining is None:
            return settings

        def on_error(error: issues.Error) -> None:
            settings.on_ydb_error_callback(error)
            if self._remaining is not None and self._remaining <= 0:
                raise error

        # Stop before backoff without changing the caller's settings or other retry loops.
        local = copy(settings)
        local.on_ydb_error_callback = on_error
        return local


class QuerySessionPool:
    """QuerySessionPool is an object to simplify operations with sessions of Query Service."""

    _driver: "SyncDriver"

    def __init__(
        self,
        driver: "SyncDriver",
        size: int = 100,
        *,
        query_client_settings: Optional[QueryClientSettings] = None,
        workers_threads_count: int = 4,
        name: Optional[str] = None,
    ):
        """
        :param driver: A driver instance.
        :param size: Max size of Session Pool.
        :param query_client_settings: ydb.QueryClientSettings object to configure QueryService behavior
        :param workers_threads_count: A number of threads in executor used for ``*_async`` methods
        :param name: Optional session pool name for observability metrics.
        """

        self._driver = driver
        self._tp = futures.ThreadPoolExecutor(workers_threads_count)
        self._queue: queue.Queue[QuerySession] = queue.Queue()
        self._current_size = 0
        self._size = size
        self._should_stop = threading.Event()
        self._lock = threading.RLock()
        self._query_client_settings = query_client_settings
        self._metrics = create_query_session_pool_metrics(name, driver, self._size)

    def _create_new_session(self, timeout: float | None, deadline: float | None = None):
        session = QuerySession(self._driver, settings=self._query_client_settings)
        self._metrics.attach(session)
        with self._metrics.measure_create():
            settings = BaseRequestSettings().with_timeout(timeout)
            if deadline is None:
                session.create(settings=settings)
            else:
                session._create(settings, deadline)
        logger.debug("New session was created for pool. Session id: %s", session.session_id)
        return session

    def acquire(self, timeout: Optional[float] = None) -> QuerySession:
        """Acquire a session from Session Pool.

        :param timeout: Seconds to wait when pool is exhausted. Overrides the pool-level acquire_timeout.
            None falls back to the pool-level default (which is also None — wait indefinitely).

        :return A QuerySession object.
        """

        timeout, deadline = _SessionAcquireBudget.limits(self, timeout)
        start = time.monotonic()

        lock_acquire_timeout = timeout if timeout is not None else -1
        acquired = self._lock.acquire(timeout=lock_acquire_timeout)
        if not acquired and deadline is not None:
            self._metrics.on_timeout()
            raise _SessionAcquireBudget.timeout_error(self)
        try:
            if self._should_stop.is_set():
                logger.error("An attempt to take session from closed session pool.")
                raise issues.SessionPoolClosed

            session = None
            try:
                session = self._queue.get_nowait()
            except queue.Empty:
                pass

            finish = time.monotonic()
            timeout = max(0, timeout - (finish - start)) if timeout is not None else None

            start = time.monotonic()
            if session is None and self._current_size == self._size:
                with self._metrics.track_pending():
                    try:
                        session = self._queue.get(block=True, timeout=timeout)
                    except queue.Empty:
                        self._metrics.on_timeout()
                        raise _SessionAcquireBudget.timeout_error(self)

            session = self._take_active_session(session, immediate=deadline is not None and timeout == 0)
            if session is not None:
                return session

            logger.debug(
                "Session pool is not large enough: %s < %s, will create new one.", self._current_size, self._size
            )
            finish = time.monotonic()
            if deadline is None:
                time_left = max(0, timeout - (finish - start)) if timeout is not None else None
            else:
                time_left = deadline - finish
                if time_left <= 0:
                    self._metrics.on_timeout()
                    raise _SessionAcquireBudget.timeout_error(self)
            session = self._create_new_session(time_left, deadline)

            self._current_size += 1
            return session
        finally:
            if acquired:
                self._lock.release()

    def _take_active_session(self, session: QuerySession | None, *, immediate: bool) -> QuerySession | None:
        while session is not None:
            if session.is_active:
                self._metrics.on_acquired(session)
                logger.debug("Acquired active session from queue: %s", session.session_id)
                return session
            self._current_size -= 1
            logger.debug("Acquired dead session from queue: %s", session.session_id)
            if not immediate:
                break
            try:
                session = self._queue.get_nowait()
            except queue.Empty:
                break
        return None

    def release(self, session: QuerySession) -> None:
        """Release a session back to Session Pool."""
        self._metrics.on_released(session)
        self._queue.put_nowait(session)
        logger.debug("Session returned to queue: %s", session.session_id)

    def checkout(self, timeout: Optional[float] = None) -> "SimpleQuerySessionCheckout":
        """Return a Session context manager, that acquires session on enter and releases session on exit.

        :param timeout: A timeout to wait in seconds.
        """

        return SimpleQuerySessionCheckout(self, timeout)

    def retry_operation_sync(self, callee: Callable, retry_settings: Optional[RetrySettings] = None, *args, **kwargs):
        """Special interface to execute a bunch of commands with session in a safe, retriable way.

        :param callee: A function, that works with session.
        :param retry_settings: RetrySettings object.

        :return: Result sets or exception in case of execution errors.
        """

        if self._should_stop.is_set():
            raise issues.SessionPoolClosed

        retry_settings = RetrySettings() if retry_settings is None else retry_settings
        budget = _SessionAcquireBudget(self, retry_settings.max_session_acquire_timeout)

        def wrapped_callee():
            with ExitStack() as stack:
                with budget as timeout:
                    session = stack.enter_context(self.checkout(timeout=timeout))
                return callee(session, *args, **kwargs)

        return retry_operation_sync(wrapped_callee, budget.retry_settings(retry_settings))

    def retry_tx_async(
        self,
        callee: Callable,
        tx_mode: Optional[BaseQueryTxMode] = None,
        retry_settings: Optional[RetrySettings] = None,
        *args,
        **kwargs,
    ) -> futures.Future:
        """Asynchronously execute a transaction in a retriable way."""

        if self._should_stop.is_set():
            raise issues.SessionPoolClosed

        return self._tp.submit(
            self.retry_tx_sync,
            callee,
            tx_mode,
            retry_settings,
            *args,
            **kwargs,
        )

    def retry_operation_async(
        self, callee: Callable, retry_settings: Optional[RetrySettings] = None, *args, **kwargs
    ) -> futures.Future:
        """Asynchronously execute a retryable operation."""

        if self._should_stop.is_set():
            raise issues.SessionPoolClosed

        return self._tp.submit(self.retry_operation_sync, callee, retry_settings, *args, **kwargs)

    def retry_tx_sync(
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

        tx_mode = tx_mode or _ydb_query_public.QuerySerializableReadWrite()

        def wrapped_callee(session: QuerySession):
            tx = session.transaction(tx_mode=tx_mode)
            with tx:
                if tx_mode.name in ["serializable_read_write", "snapshot_read_only"]:
                    tx.begin()
                result = callee(tx, *args, **kwargs)
                tx.commit()
            return result

        return self.retry_operation_sync(wrapped_callee, retry_settings)

    def execute_with_retries(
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
        :param pool_id: Optional resource pool ID for routing the query to a specific compute pool.

        :return: Result sets or exception in case of execution errors.
        """

        def wrapped_callee(session: QuerySession):
            it = session.execute(query, parameters, *args, pool_id=pool_id, **kwargs)
            return convert.aggregate_result_sets_by_index(it)

        return self.retry_operation_sync(wrapped_callee, retry_settings)

    def execute_with_retries_async(
        self,
        query: str,
        parameters: Optional[dict] = None,
        retry_settings: Optional[RetrySettings] = None,
        *args,
        pool_id: Optional[str] = None,
        **kwargs,
    ) -> futures.Future:
        """Asynchronously execute a query with retries."""

        if self._should_stop.is_set():
            raise issues.SessionPoolClosed

        return self._tp.submit(
            self.execute_with_retries,
            query,
            parameters,
            retry_settings,
            *args,
            pool_id=pool_id,
            **kwargs,
        )

    def explain_with_retries(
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

        def callee(session: QuerySession):
            return session.explain(query, parameters, result_format=result_format)

        return self.retry_operation_sync(callee, retry_settings)

    def stop(self, timeout=None):
        acquire_timeout = timeout if timeout is not None else -1
        acquired = self._lock.acquire(timeout=acquire_timeout)
        try:
            self._should_stop.set()
            self._tp.shutdown(wait=True)
            while True:
                try:
                    session = self._queue.get_nowait()
                    session._session_metrics.count_closed("pool_graceful_shutdown")
                    session.delete()
                except queue.Empty:
                    break

            logger.debug("All session were deleted.")
            self._metrics.close()
        finally:
            if acquired:
                self._lock.release()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


class SimpleQuerySessionCheckout:
    _session: Optional[QuerySession]

    def __init__(self, pool: QuerySessionPool, timeout: Optional[float]):
        self._pool = pool
        self._timeout = timeout
        self._session = None

    def __enter__(self) -> QuerySession:
        self._session = self._pool.acquire(self._timeout)
        return self._session

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._session is not None:
            self._pool.release(self._session)
