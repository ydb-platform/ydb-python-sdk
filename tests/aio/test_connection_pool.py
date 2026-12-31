import asyncio
from contextlib import suppress
from unittest.mock import MagicMock

import pytest

import ydb
from ydb.aio.driver import Driver


@pytest.mark.asyncio
async def test_repeated_stop_during_discovery(monkeypatch):
    connecting = asyncio.Event()
    connection_ready = asyncio.get_running_loop().create_future()

    async def wait_for_connection(self, ready_timeout=10):
        connecting.set()
        await connection_ready

    monkeypatch.setattr("ydb.aio.connection.Connection.connection_ready", wait_for_connection)
    driver = Driver(endpoint="localhost:2135", database="/local")
    try:
        await asyncio.wait_for(connecting.wait(), timeout=5)
    finally:
        await asyncio.gather(driver.stop(timeout=0), driver.stop())

    assert connection_ready.cancelled()
    await driver.stop(timeout=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_discovery", [False, True])
async def test_external_stop_timeout_does_not_cancel_other_stop(monkeypatch, disable_discovery):
    connecting = asyncio.Event()
    connection_ready = asyncio.get_running_loop().create_future()

    async def wait_for_connection(self, ready_timeout=10):
        connecting.set()
        await connection_ready

    monkeypatch.setattr("ydb.aio.connection.Connection.connection_ready", wait_for_connection)
    driver = Driver(endpoint="localhost:2135", database="/local", disable_discovery=disable_discovery)
    await asyncio.wait_for(connecting.wait(), timeout=5)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(driver.stop(), timeout=0.05)

    await asyncio.wait_for(driver.stop(timeout=0), timeout=5)
    assert driver._stopped


@pytest.mark.asyncio
async def test_initial_connection_ready_after_external_stop_is_closed(monkeypatch):
    connecting = asyncio.Event()
    connection_ready = asyncio.get_running_loop().create_future()
    ready_connections = []

    async def wait_for_connection(self, ready_timeout=10):
        ready_connections.append(self)
        connecting.set()
        await connection_ready

    monkeypatch.setattr("ydb.aio.connection.Connection.connection_ready", wait_for_connection)
    driver = Driver(endpoint="localhost:2135", database="/local", disable_discovery=True)
    await asyncio.wait_for(connecting.wait(), timeout=5)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(driver.stop(), timeout=0.05)

    connection_ready.set_result(None)
    await asyncio.wait_for(driver._discovery_task, timeout=5)

    assert len(ready_connections) == 1
    assert ready_connections[0].closing
    assert driver._store.size == 0
    await asyncio.wait_for(driver.stop(timeout=0), timeout=5)
    assert driver._stopped


@pytest.mark.asyncio
async def test_discovery_cleanup_error_reaches_stop_caller(monkeypatch):
    connecting = asyncio.Event()
    connection_ready = asyncio.get_running_loop().create_future()

    async def wait_for_connection(self, ready_timeout=10):
        connecting.set()
        await connection_ready

    monkeypatch.setattr("ydb.aio.connection.Connection.connection_ready", wait_for_connection)
    driver = Driver(endpoint="localhost:2135", database="/local")
    await asyncio.wait_for(connecting.wait(), timeout=5)

    class FailingCloseConnection(ydb.aio.connection.Connection):
        async def close(self, grace=30):
            raise RuntimeError("close failed")

    failing = FailingCloseConnection("localhost:2135", driver._driver_config)
    healthy = ydb.aio.connection.Connection("localhost:2136", driver._driver_config)
    driver._store.add(failing)
    driver._store.add(healthy)
    try:
        with pytest.raises(RuntimeError, match="close failed"):
            await asyncio.wait_for(driver.stop(timeout=0), timeout=5)
        assert not driver._stopped
    finally:
        await ydb.aio.connection.Connection.close(failing)
        await healthy.close()


@pytest.mark.asyncio
async def test_async_call(endpoint, database):
    driver_config = ydb.DriverConfig(
        endpoint,
        database,
    )

    driver = Driver(driver_config=driver_config)

    await driver.scheme_client.make_directory("/local/lol")
    await driver.stop()


@pytest.mark.asyncio
async def test_gzip_compression(endpoint, database):
    driver_config = ydb.DriverConfig(
        endpoint,
        database,
        compression=ydb.RPCCompression.Gzip,
    )

    driver = Driver(driver_config=driver_config)

    await driver.scheme_client.make_directory(
        "/local/lol",
        settings=ydb.BaseRequestSettings().with_compression(ydb.RPCCompression.Deflate),
    )
    await driver.stop()


@pytest.mark.asyncio
async def test_other_credentials(endpoint, database):
    driver = Driver(endpoint=endpoint, database=database)

    await driver.scheme_client.make_directory("/local/lol")
    await driver.stop()


@pytest.mark.asyncio
async def test_session(endpoint, database):
    driver_config = ydb.DriverConfig(
        endpoint,
        database,
    )

    driver = Driver(driver_config=driver_config)

    await driver.wait(timeout=10)

    description = (
        ydb.TableDescription()
        .with_primary_keys("key1", "key2")
        .with_columns(
            ydb.Column("key1", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
            ydb.Column("key2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
            ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
        )
        .with_profile(
            ydb.TableProfile().with_partitioning_policy(
                ydb.PartitioningPolicy().with_explicit_partitions(
                    ydb.ExplicitPartitions(
                        (
                            ydb.KeyBound((100,)),
                            ydb.KeyBound((300, 100)),
                            ydb.KeyBound((400,)),
                        )
                    )
                )
            )
        )
    )

    session = await driver.table_client.session().create()
    await session.create_table(database + "/test_session", description)

    response = await session.describe_table(database + "/test_session")
    assert [c.name for c in response.columns] == ["key1", "key2", "value"]
    await driver.stop()


@pytest.mark.asyncio
async def test_raises_when_disconnect(endpoint, database, docker_project):

    driver_config = ydb.DriverConfig(
        endpoint,
        database,
    )

    driver = Driver(driver_config=driver_config)

    await driver.wait(timeout=10)

    async def restart_docker():
        docker_project.stop()

    coros = [driver.scheme_client.describe_path("/local") for i in range(100)]
    coros.append(restart_docker())

    with pytest.raises(ydb.ConnectionLost):
        await asyncio.gather(*coros, return_exceptions=False)

    docker_project.start()
    await driver.stop()


@pytest.mark.asyncio
async def test_disconnect_by_call(endpoint, database, docker_project):
    driver_config = ydb.DriverConfig(
        endpoint,
        database,
    )

    driver = Driver(driver_config=driver_config)

    await driver.wait(timeout=10)

    docker_project.stop()

    with suppress(Exception):
        await driver.scheme_client.make_directory("/local/lol")

    await asyncio.sleep(5)
    assert len(driver._store.connections) == 0
    docker_project.start()
    await driver.stop()


@pytest.mark.asyncio
async def test_good_discovery_interval(driver):
    await driver.wait(timeout=10)
    mock = MagicMock(return_value=0.1)
    driver._discovery._resolver.discovery_interval = mock
    driver._discovery.notify_disconnected()
    await asyncio.sleep(1)
    assert mock.called


@pytest.mark.asyncio
async def test_retry_stop_joins_discovery_cleanup_after_repeated_cancel(monkeypatch):
    connecting = asyncio.Event()
    connection_ready = asyncio.get_running_loop().create_future()

    async def wait_for_connection(self, ready_timeout=10):
        connecting.set()
        await connection_ready

    monkeypatch.setattr("ydb.aio.connection.Connection.connection_ready", wait_for_connection)
    driver = Driver(endpoint="localhost:2135", database="/local")
    await asyncio.wait_for(connecting.wait(), timeout=5)

    first_closing = asyncio.Event()
    release_first = asyncio.Event()
    closed = []

    class SlowCloseConnection(ydb.aio.connection.Connection):
        async def close(self, grace=30):
            first_closing.set()
            await release_first.wait()
            closed.append(self.endpoint)

    class RecordingConnection(ydb.aio.connection.Connection):
        async def close(self, grace=30):
            closed.append(self.endpoint)

    driver._store.add(SlowCloseConnection("localhost:2135", driver._driver_config))
    driver._store.add(RecordingConnection("localhost:2136", driver._driver_config))

    # The external timeout cancels discovery, and the cancelled stop caller cancels it again.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(driver.stop(timeout=0), timeout=0.05)
    await asyncio.wait_for(first_closing.wait(), timeout=5)
    assert not driver._stopped

    release_first.set()
    await asyncio.wait_for(driver.stop(timeout=0), timeout=5)

    assert sorted(closed) == ["localhost:2135", "localhost:2136"]
    assert driver._stopped
