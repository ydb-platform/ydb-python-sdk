import asyncio
import base64
import datetime
import runpy
import unittest.mock
from concurrent import futures
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import grpc
import pytest

import ydb
from ydb import _apis

TEST_ERROR = "Test error"
TEST_QUERY = "SELECT 1 + 2 AS sum"


@pytest.fixture
def mock_connection():
    """Mock a YDB connection to avoid actual connections."""
    with unittest.mock.patch("ydb.connection.Connection.ready_factory") as mock_factory:
        # Setup the mock to return a connection-like object
        mock_connection = unittest.mock.MagicMock()
        # Use the endpoint fixture value via the function parameter
        mock_connection.endpoint = "localhost:2136"  # Will be overridden in tests
        mock_connection.node_id = "mock_node_id"
        mock_factory.return_value = mock_connection
        yield mock_factory


@pytest.fixture
def mock_aio_connection():
    """Mock a YDB async connection to avoid actual connections."""
    with unittest.mock.patch("ydb.aio.connection.Connection.__init__") as mock_init:
        # Setup the mock to return None (as __init__ does)
        mock_init.return_value = None

        # Mock connection_ready method
        with unittest.mock.patch("ydb.aio.connection.Connection.connection_ready") as mock_ready:
            # Create event loop if there isn't one currently
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            future = asyncio.Future()
            future.set_result(None)
            mock_ready.return_value = future
            yield mock_init


def create_mock_discovery_resolver(path):
    """Create a mock discovery resolver that raises exception if called."""

    def _mock_fixture():
        with unittest.mock.patch(path) as mock_resolve:
            # Configure mock to throw an exception if called
            mock_resolve.side_effect = Exception("Discovery should not be executed when discovery is disabled")
            yield mock_resolve

    return _mock_fixture


# Mock discovery resolvers to verify no discovery requests are made
mock_discovery_resolver = pytest.fixture(
    create_mock_discovery_resolver("ydb.resolver.DiscoveryEndpointsResolver.context_resolve")
)
mock_aio_discovery_resolver = pytest.fixture(
    create_mock_discovery_resolver("ydb.aio.resolver.DiscoveryEndpointsResolver.resolve")
)


# Basic unit tests for DriverConfig
def test_driver_config_has_disable_discovery_option(endpoint, database):
    """Test that DriverConfig has the disable_discovery option."""
    config = ydb.DriverConfig(endpoint=endpoint, database=database, disable_discovery=True)
    assert hasattr(config, "disable_discovery")
    assert config.disable_discovery is True


def test_driver_config_copies_type_mapping():
    type_mapping = {datetime.datetime: ydb.PrimitiveType.Datetime64}
    config = ydb.DriverConfig(
        endpoint="grpc://localhost:2136",
        database="/local",
        type_mapping=type_mapping,
    )

    type_mapping.clear()

    assert config.type_mapping[datetime.datetime] == ydb.PrimitiveType.Datetime64
    with pytest.raises(TypeError):
        config.type_mapping[datetime.date] = ydb.PrimitiveType.Date


# Driver config fixtures
def create_driver_config(endpoint, database, disable_discovery):
    """Create a driver config with the given discovery setting."""
    return ydb.DriverConfig(
        endpoint=endpoint,
        database=database,
        disable_discovery=disable_discovery,
    )


@pytest.fixture
def driver_config_disabled_discovery(endpoint, database):
    """A driver config with discovery disabled"""
    return create_driver_config(endpoint, database, True)


@pytest.fixture
def driver_config_enabled_discovery(endpoint, database):
    """A driver config with discovery enabled (default)"""
    return create_driver_config(endpoint, database, False)


# Common test assertions
def assert_discovery_disabled(driver):
    """Assert that discovery is disabled in the driver."""
    assert "Discovery is disabled" in driver.discovery_debug_details()


def create_future_with_error():
    """Create a future with a test error."""
    future = asyncio.Future()
    future.set_exception(ydb.issues.Error(TEST_ERROR))
    return future


def create_completed_future():
    """Create a completed future."""
    future = asyncio.Future()
    future.set_result(None)
    return future


# Mock tests for synchronous driver
def test_sync_driver_discovery_disabled_mock(
    driver_config_disabled_discovery, mock_connection, mock_discovery_resolver
):
    """Test that when disable_discovery=True, the discovery thread is not started and resolver is not called (mock)."""
    with unittest.mock.patch("ydb.pool.Discovery") as mock_discovery_class:
        driver = ydb.Driver(driver_config=driver_config_disabled_discovery)

        try:
            # Check that the discovery thread was not created
            mock_discovery_class.assert_not_called()

            # Check that discovery is disabled in debug details
            assert_discovery_disabled(driver)

            # Execute a dummy call to verify no discovery requests are made
            try:
                driver(ydb.issues.Error(TEST_ERROR), _apis.OperationService.Stub, "GetOperation")
            except ydb.issues.Error:
                pass  # Expected exception, we just want to ensure no discovery occurs

            # Verify the mock wasn't called
            assert not mock_discovery_resolver.called, (
                "Discovery resolver should not be called when discovery is disabled"
            )
        finally:
            # Clean up
            driver.stop()


def test_sync_driver_discovery_disabled_stop_cleans_connection(driver_config_disabled_discovery, mock_connection):
    driver = ydb.Driver(driver_config=driver_config_disabled_discovery)
    ready_connection = mock_connection.return_value

    driver.wait(timeout=5)
    driver.stop()

    ready_connection.close.assert_called_once()


def test_sync_driver_discovery_disabled_retries_initial_connection(
    driver_config_disabled_discovery, mock_discovery_resolver
):
    ready_connection = unittest.mock.MagicMock()
    ready_connection.endpoint = "localhost:2136"
    ready_connection.node_id = "mock_node_id"

    with unittest.mock.patch(
        "ydb.connection.Connection.ready_factory",
        side_effect=[None, ready_connection],
    ) as mock_factory:
        with unittest.mock.patch("ydb.pool.Discovery") as mock_discovery_class:
            driver = ydb.Driver(driver_config=driver_config_disabled_discovery)
            try:
                driver.wait(timeout=5, fail_fast=True)

                assert mock_factory.call_count == 2
                mock_discovery_class.assert_not_called()
                assert not mock_discovery_resolver.called
            finally:
                driver.stop()

    ready_connection.close.assert_called_once()


def test_sync_driver_discovery_enabled_mock(driver_config_enabled_discovery, mock_connection):
    """Test that when disable_discovery=False, the discovery thread is started (mock)."""
    with unittest.mock.patch("ydb.pool.Discovery") as mock_discovery_class:
        mock_discovery_instance = unittest.mock.MagicMock()
        mock_discovery_class.return_value = mock_discovery_instance

        driver = ydb.Driver(driver_config=driver_config_enabled_discovery)

        try:
            # Check that the discovery thread was created and started
            mock_discovery_class.assert_called_once()
            assert mock_discovery_instance.start.called
        finally:
            # Clean up
            driver.stop()


# Helper for setting up async driver test mocks
def setup_async_driver_mocks():
    """Set up common mocks for async driver tests."""
    mocks = {}

    # Create mock for Discovery class
    discovery_patcher = unittest.mock.patch("ydb.aio.pool.Discovery")
    mocks["mock_discovery_class"] = discovery_patcher.start()

    # Mock the event loop
    loop_patcher = unittest.mock.patch("asyncio.get_event_loop")
    mock_loop = loop_patcher.start()
    mock_loop_instance = unittest.mock.MagicMock()
    mock_loop.return_value = mock_loop_instance
    mock_loop_instance.create_task.return_value = unittest.mock.MagicMock()
    mocks["mock_loop"] = mock_loop

    # Mock the connection pool stop method
    stop_patcher = unittest.mock.patch("ydb.aio.pool.ConnectionPool.stop")
    mock_stop = stop_patcher.start()
    mock_stop.return_value = create_completed_future()
    mocks["mock_stop"] = mock_stop

    # Add cleanup for all patchers
    mocks["patchers"] = [discovery_patcher, loop_patcher, stop_patcher]

    return mocks


def teardown_async_mocks(mocks):
    """Clean up all mock patchers."""
    for patcher in mocks["patchers"]:
        patcher.stop()


# Mock tests for asynchronous driver
@pytest.mark.asyncio
async def test_aio_driver_discovery_disabled_mock(
    driver_config_disabled_discovery, mock_aio_connection, mock_aio_discovery_resolver
):
    """Test that when disable_discovery=True, the discovery is not created and resolver is not called (mock)."""
    mocks = setup_async_driver_mocks()

    try:
        # Mock the pool's call method to prevent unhandled exceptions
        with unittest.mock.patch("ydb.aio.pool.ConnectionPool.__call__") as mock_call:
            mock_call.return_value = create_future_with_error()

            driver = ydb.aio.Driver(driver_config=driver_config_disabled_discovery)

            try:
                # Check that the discovery class was not instantiated
                mocks["mock_discovery_class"].assert_not_called()

                # Check that discovery is disabled in debug details
                assert_discovery_disabled(driver)

                # Execute a dummy call to verify no discovery requests are made
                try:
                    try:
                        await driver(ydb.issues.Error(TEST_ERROR), _apis.OperationService.Stub, "GetOperation")
                    except ydb.issues.Error:
                        pass  # Expected exception, we just want to ensure no discovery occurs
                except Exception as e:
                    if "discovery is disabled" in str(e).lower():
                        raise  # If the error is related to discovery being disabled, re-raise it
                    pass  # Other exceptions are expected as we're using mocks

                # Verify the mock wasn't called
                assert not mock_aio_discovery_resolver.called, (
                    "Discovery resolver should not be called when discovery is disabled"
                )
            finally:
                # The stop method is already mocked, so we don't need to await it
                pass
    finally:
        teardown_async_mocks(mocks)


@pytest.mark.asyncio
async def test_aio_driver_discovery_disabled_retries_initial_connection(driver_config_disabled_discovery):
    ready_attempts = []
    closed_connections = []

    class FakeConnection:
        def __init__(self, endpoint, driver_config, endpoint_options=None):
            self.endpoint = endpoint
            self.node_id = None
            self._cleanup_callbacks = []

        def add_cleanup_callback(self, callback):
            self._cleanup_callbacks.append(callback)

        async def connection_ready(self, ready_timeout=10):
            ready_attempts.append(self)
            if len(ready_attempts) == 1:
                raise ydb.issues.ConnectionLost("transient failure")

        async def close(self, grace=30):
            closed_connections.append(self)
            for callback in self._cleanup_callbacks:
                callback(self)

    with unittest.mock.patch("ydb.aio.pool.Connection", FakeConnection):
        driver = ydb.aio.Driver(driver_config=driver_config_disabled_discovery)
        try:
            await driver.wait(timeout=5, fail_fast=True)

            assert len(ready_attempts) == 2
            assert closed_connections == [ready_attempts[0]]
        finally:
            await driver.stop()


@pytest.mark.asyncio
async def test_aio_driver_discovery_enabled_mock(driver_config_enabled_discovery, mock_aio_connection):
    """Test that when disable_discovery=False, the discovery is created (mock)."""
    mocks = setup_async_driver_mocks()

    try:
        mock_discovery_instance = unittest.mock.MagicMock()
        mocks["mock_discovery_class"].return_value = mock_discovery_instance

        driver = ydb.aio.Driver(driver_config=driver_config_enabled_discovery)

        try:
            # Check that the discovery class was instantiated
            mocks["mock_discovery_class"].assert_called_once()
            assert driver is not None  # Use the driver variable to avoid F841
        finally:
            # The stop method is already mocked, so we don't need to await it
            pass
    finally:
        teardown_async_mocks(mocks)


# Common integration test logic
def perform_integration_test_checks(driver, is_async=False):
    """Common assertions for integration tests."""
    assert_discovery_disabled(driver)


@pytest.fixture
def transient_failure_config():
    class SchemeService(_apis.ydb_scheme_v1_pb2_grpc.SchemeServiceServicer):
        available = False

        def DescribePath(self, request, context):
            if not self.available:
                self.available = True
                context.abort(grpc.StatusCode.UNAVAILABLE, "Temporary outage")
            result = _apis.ydb_scheme.DescribePathResult()
            result.self.name = "local"
            response = _apis.ydb_scheme.DescribePathResponse()
            response.operation.status = _apis.StatusIds.SUCCESS
            response.operation.result.Pack(result)
            return response

    with ThreadPoolExecutor(max_workers=1) as executor:
        server = grpc.server(executor)
        _apis.ydb_scheme_v1_pb2_grpc.add_SchemeServiceServicer_to_server(SchemeService(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            yield create_driver_config(f"127.0.0.1:{port}", "/local", True)
        finally:
            server.stop(0).wait()


def test_recover_without_discovery(transient_failure_config):
    with ydb.Driver(driver_config=transient_failure_config) as driver:
        driver.wait(timeout=5)
        with pytest.raises(ydb.ConnectionLost):
            driver.scheme_client.describe_path("/local")
        assert driver.scheme_client.describe_path("/local").name == "local"


@pytest.mark.asyncio
async def test_aio_recover_without_discovery(transient_failure_config):
    async with ydb.aio.Driver(driver_config=transient_failure_config) as driver:
        await driver.wait(timeout=5)
        with pytest.raises(ydb.ConnectionLost):
            await driver.scheme_client.describe_path("/local")
        entry = await driver.scheme_client.describe_path("/local", settings=ydb.BaseRequestSettings().with_timeout(3))
        assert entry.name == "local"


# Integration tests with real YDB
def test_integration_disable_discovery(driver_config_disabled_discovery):
    """Integration test that tests the disable_discovery feature with a real YDB container."""
    # Create driver with discovery disabled
    driver = ydb.Driver(driver_config=driver_config_disabled_discovery)
    try:
        driver.wait(timeout=15)
        perform_integration_test_checks(driver)

        # Try to execute a simple query to ensure it works with discovery disabled
        with ydb.SessionPool(driver) as pool:

            def query_callback(session):
                result_sets = session.transaction().execute(TEST_QUERY, commit_tx=True)
                assert len(result_sets) == 1
                assert result_sets[0].rows[0].sum == 3

            pool.retry_operation_sync(query_callback)
    finally:
        driver.stop(timeout=10)


@pytest.mark.asyncio
async def test_integration_aio_disable_discovery(driver_config_disabled_discovery):
    """Integration test that tests the disable_discovery feature with a real YDB container (async)."""
    # Create driver with discovery disabled
    driver = ydb.aio.Driver(driver_config=driver_config_disabled_discovery)
    try:
        await driver.wait(timeout=15)
        perform_integration_test_checks(driver, is_async=True)

        # Try to execute a simple query to ensure it works with discovery disabled
        session_pool = ydb.aio.SessionPool(driver, size=10)

        async def query_callback(session):
            result_sets = await session.transaction().execute(TEST_QUERY, commit_tx=True)
            assert len(result_sets) == 1
            assert result_sets[0].rows[0].sum == 3

        try:
            await session_pool.retry_operation(query_callback)
        finally:
            await session_pool.stop()
    finally:
        await driver.stop(timeout=10)


@contextmanager
def url_shortener():
    path = Path(__file__).parents[1] / "examples" / "cloud-function-trivial-example" / "index.py"
    example = runpy.run_path(str(path))
    with example["driver"] as driver, example["pool"] as pool:
        assert_discovery_disabled(driver)
        yield example["handler"], pool


@pytest.fixture
def function_url(monkeypatch, endpoint, database):
    url = "https://functions.yandexcloud.net/test"
    monkeypatch.setenv("FUNCTION_URL", url)
    monkeypatch.setenv("YDB_ENDPOINT", endpoint)
    monkeypatch.setenv("YDB_DATABASE", database)
    monkeypatch.setenv("YDB_ANONYMOUS_CREDENTIALS", "1")
    return url


@pytest.fixture
def shortener(function_url):
    with url_shortener() as (handler, pool):
        pool.execute_with_retries("CREATE TABLE urls (code Utf8, src Utf8, PRIMARY KEY (code))")
        try:
            yield handler, pool
        finally:
            pool.execute_with_retries("DROP TABLE urls")


def test_url_shortener_persists_redirect(function_url, shortener):
    handler, pool = shortener
    src = "https://example.org/a?x=1&y=two#part"
    code = "3b007a584d93bf759d51f0eee487398b"
    post = {"httpMethod": "POST", "body": src}
    get = {"httpMethod": "GET", "queryStringParameters": {"code": code}}

    assert handler(get, None)["statusCode"] == 404
    created = handler(post, None)
    assert created["statusCode"] == 200
    assert created["body"] == f"{function_url}?code={code}"
    encoded = base64.b64encode(src.encode()).decode()
    assert handler(dict(post, body=encoded, isBase64Encoded=True), None) == created

    with url_shortener() as (cold_handler, _):
        redirect = cold_handler(get, None)
        assert redirect["statusCode"] == 303
        assert redirect["headers"]["Location"] == src

    other = "http://example.org/other"
    pool.execute_with_retries("UPDATE urls SET src = $src WHERE code = $code", {"$code": code, "$src": other})
    assert handler(post, None)["statusCode"] == 409
    assert handler(get, None)["headers"]["Location"] == other


def test_url_shortener_host_validation(shortener):
    handler, pool = shortener
    invalid = "https://example.org>"
    encoded = base64.b64encode(invalid.encode()).decode()
    for body, is_encoded in [(invalid, False), (encoded, True)]:
        response = handler({"httpMethod": "POST", "body": body, "isBase64Encoded": is_encoded}, None)
        assert response["statusCode"] == 400
    assert not pool.execute_with_retries("SELECT code FROM urls")[0].rows

    src = "https://[2001:db8::1]:8443/path"
    created = handler({"httpMethod": "POST", "body": src}, None)
    assert created["statusCode"] == 200
    code = created["body"].split("?code=")[1]
    redirect = handler({"httpMethod": "GET", "queryStringParameters": {"code": code}}, None)
    assert redirect["statusCode"] == 303
    assert redirect["headers"]["Location"] == src


@pytest.mark.parametrize(
    "event",
    [
        {"httpMethod": "POST", "body": "https://example.org"},
        {"httpMethod": "GET", "queryStringParameters": {"code": "0" * 32}},
    ],
)
def test_url_shortener_overload(function_url, event):
    with (
        url_shortener() as (handler, pool),
        unittest.mock.patch.object(pool, "acquire", side_effect=ydb.Overloaded(TEST_ERROR)) as acquire,
        unittest.mock.patch("ydb.retries.random.random", return_value=1),
        unittest.mock.patch("ydb.retries.time") as clock,
    ):
        response = handler(event, None)
        assert response["statusCode"] == 503
        assert TEST_ERROR not in str(response)
        backoff = sum(call.args[0] for call in clock.sleep.call_args_list)
        assert 1 < acquire.call_count <= 3
        waits = [call.args[0] for call in acquire.call_args_list]
        assert all(timeout is not None and timeout > 0 for timeout in waits)
        assert 5 + sum(waits) + backoff < 30


@pytest.mark.parametrize(
    "event, operation",
    [
        ({"httpMethod": "POST", "body": "https://example.org"}, "retry_operation_async"),
        ({"httpMethod": "GET", "queryStringParameters": {"code": "0" * 32}}, "execute_with_retries_async"),
    ],
)
def test_url_shortener_cancels_queued_request(function_url, event, operation):
    with (
        url_shortener() as (handler, pool),
        unittest.mock.patch.object(ydb.Driver, "wait") as ready,
        unittest.mock.patch.object(pool, operation) as submit,
    ):
        pending = submit.return_value
        pending.result.side_effect = futures.TimeoutError(TEST_ERROR)
        response = handler(event, None)
        assert response["statusCode"] == 503
        assert TEST_ERROR not in str(response)
        assert ready.call_args.kwargs["timeout"] + pending.result.call_args.kwargs["timeout"] < 30
        pending.cancel.assert_called_once_with()


def test_url_shortener_errors(function_url):
    with url_shortener() as (handler, pool):
        for body in (
            None,
            "",
            "ftp://example.org",
            "https:///path",
            "https://bad|host",
            "https://bad^host",
            "https://bad%3Ehost",
            "http://[",
            "http://host:bad",
            "https://example.org/\r\nX-Test: value",
            "https://example.org/\x00",
            "http://bad host",
            "https://example.org\\path",
        ):
            assert handler({"httpMethod": "POST", "body": body}, None)["statusCode"] == 400
        for encoded in ("!", "/w=="):
            assert handler({"httpMethod": "POST", "body": encoded, "isBase64Encoded": True}, None)["statusCode"] == 400
        for params in (None, "code", {}, {"code": "invalid"}, {"code": 123}):
            assert handler({"httpMethod": "GET", "queryStringParameters": params}, None)["statusCode"] == 400
        response = handler({"httpMethod": "DELETE"}, None)
        assert response["statusCode"] == 405
        assert response["headers"]["Allow"] == "GET, POST"

        with unittest.mock.patch.object(pool, "acquire", side_effect=ydb.Error(TEST_ERROR)):
            response = handler({"httpMethod": "POST", "body": "http://example.org"}, None)
            assert response["statusCode"] == 503
            assert TEST_ERROR not in str(response)

        with unittest.mock.patch.object(ydb.Driver, "wait", side_effect=futures.TimeoutError(TEST_ERROR)):
            response = handler({"httpMethod": "GET", "queryStringParameters": {"code": "0" * 32}}, None)
            assert response["statusCode"] == 503
            assert TEST_ERROR not in str(response)
