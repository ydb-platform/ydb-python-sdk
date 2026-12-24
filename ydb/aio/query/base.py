from .. import _utilities
from ... import issues
from ...query.base import _handle_drain_error


class AsyncResponseContextIterator(_utilities.AsyncResponseIterator):
    """Async ExecuteQuery result stream."""

    def __init__(self, it, wrapper, on_error=None, on_finish=None, on_complete=None):
        super().__init__(it, wrapper)
        self._on_error = on_error
        self._on_finish = on_finish
        self._on_complete = on_complete

    async def __aenter__(self) -> "AsyncResponseContextIterator":
        return self

    def cancel(self):
        error = issues.Cancelled("Query stream was cancelled by client")
        if self._on_error:
            self._on_error(error)
        self._call_on_finish(error)
        return super().cancel()

    async def _next(self):
        try:
            return await super()._next()
        except StopAsyncIteration:
            # Normal stream termination is not an error and must not invalidate
            # the session.
            if self._on_complete is not None:
                self._on_complete()
                self._on_complete = None
            self._call_on_finish()
            raise
        except BaseException as e:
            # BaseException (not Exception) because asyncio.CancelledError
            # inherits from BaseException in Python 3.8+. A stream interrupted
            # by a cancel must also be reported to _on_error so the session can
            # be invalidated; otherwise the next caller that picks this session
            # out of the pool races the undrained stream and the server can
            # reply with SessionBusy.
            if self._on_error:
                self._on_error(e)
            self._call_on_finish(e)
            raise

    def _call_on_finish(self, exception=None):
        if self._on_finish is not None:
            self._on_finish(exception)
            self._on_finish = None
        self._on_error = None
        self._on_complete = None

    def __del__(self):
        self._call_on_finish()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        try:
            async for _ in self:
                pass
        except BaseException as error:
            _handle_drain_error(error, exc_val)
        self._call_on_finish()
