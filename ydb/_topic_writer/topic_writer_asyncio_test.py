from __future__ import annotations

import asyncio
import copy
import dataclasses
import datetime
import gc
import gzip
import sys
import threading
import typing
import weakref
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from queue import Empty, Queue
from typing import Callable, Optional
from unittest import mock

import freezegun
import grpc
import pytest

from ydb import DriverConfig, StatusCode, aio, issues, retries
from ydb._constants import DEFAULT_INITIAL_RESPONSE_TIMEOUT
from ydb._grpc.grpcwrapper.common_utils import AsyncQueueToSyncIteratorAsyncIO, GrpcWrapperAsyncIO, ServerStatus
from ydb._grpc.grpcwrapper.ydb_topic import (
    Codec,
    StreamWriteMessage,
    TransactionIdentity,
    UpdateTokenRequest,
    UpdateTokenResponse,
)
from ydb._grpc.grpcwrapper.ydb_topic_public_types import PublicCodec, PublicDescribeTopicResult
from ydb._topic_common.test_helpers import StreamMock, wait_condition, wait_for_fast
from ydb.credentials import AnonymousCredentials

from . import topic_writer_multi_asyncio
from .topic_writer import (
    InternalMessage,
    PublicMessage,
    PublicWriteResult,
    PublicWriterInitInfo,
    PublicWriterSettings,
    TopicWriterBufferFullError,
    TopicWriterClosedError,
    TopicWriterError,
    TopicWriterPartitionSplitError,
    TopicWriterStopped,
    WriterSettings,
    internal_message_size_bytes,
)
from .topic_writer_asyncio import (
    WriterAsyncIO,
    WriterAsyncIOReconnector,
    WriterAsyncIOStream,
    WriterBuffer,
    _TimedEncoderError,
    _TopicWriterInitTimeout,
    _TopicWriterStreamClosedError,
)
from .topic_writer_multi_asyncio import MultiWriterSettings, TopicWriterMultiAsyncIO
from .topic_writer_partition_chooser import (
    PARTITION_KEY_METADATA_KEY,
    PublicPartitionByKeyBound,
    PublicPartitionByKeyKafka,
    PublicPartitionChooser,
)

FAKE_TRANSACTION_IDENTITY = TransactionIdentity(
    tx_id="transaction_id",
    session_id="session_id",
)


def _raise_process_pool_encoding_error(data: bytes) -> bytes:
    raise ValueError("process pool encoding failed")


@pytest.fixture
def default_driver() -> aio.Driver:
    driver = mock.Mock(spec=aio.Driver)
    driver._credentials = AnonymousCredentials()
    return driver


@pytest.mark.asyncio
class TestWriterAsyncIOStream:
    @dataclasses.dataclass
    class WriterWithMockedStream:
        writer: WriterAsyncIOStream
        stream: StreamMock

    @pytest.fixture
    def stream(self):
        stream = StreamMock()
        yield stream
        stream.close()

    @staticmethod
    async def get_started_writer(stream, *args, **kwargs) -> WriterAsyncIOStream:
        stream.from_server.put_nowait(
            StreamWriteMessage.InitResponse(
                last_seq_no=4,
                session_id="123",
                partition_id=3,
                supported_codecs=[Codec.CODEC_RAW, Codec.CODEC_GZIP],
                status=ServerStatus(StatusCode.SUCCESS, []),
            )
        )

        writer = WriterAsyncIOStream(*args, **kwargs)
        await writer._start(
            stream,
            init_message=StreamWriteMessage.InitRequest(
                path="/local/test",
                producer_id="producer-id",
                write_session_meta={"a": "b"},
                partitioning=StreamWriteMessage.PartitioningMessageGroupID(message_group_id="message-group-id"),
                get_last_seq_no=False,
            ),
        )
        await stream.from_client.get()
        return writer

    @pytest.fixture
    async def writer_and_stream(self, stream) -> WriterWithMockedStream:
        writer = await self.get_started_writer(stream)

        yield TestWriterAsyncIOStream.WriterWithMockedStream(
            stream=stream,
            writer=writer,
        )

        await writer.close()

    async def test_unexpected_writer_response(self, writer_and_stream):
        writer_and_stream.stream.from_server.put_nowait("unexpected")
        with pytest.raises(Exception, match="Unknown message while read writer answers: unexpected"):
            await writer_and_stream.writer.receive()

    @pytest.mark.parametrize(
        "status, reason",
        [
            (StatusCode.SUCCESS, "Unexpected answer for init request"),
            (StatusCode.BAD_REQUEST, "status error from server in writer"),
        ],
    )
    async def test_invalid_writer_handshake(self, stream, status, reason):
        stream.from_server.put_nowait(UpdateTokenResponse(status=ServerStatus(status, [])))
        writer = WriterAsyncIOStream()
        settings = WriterSettings(PublicWriterSettings(topic="events"))
        try:
            with pytest.raises(TopicWriterError, match=reason):
                await writer._start(stream, settings.create_init_request())
        finally:
            await writer.close()

    async def test_init_writer(self, stream):
        init_seqno = 4
        init_message = StreamWriteMessage.InitRequest(
            path="/local/test",
            producer_id="producer-id",
            write_session_meta={"a": "b"},
            partitioning=StreamWriteMessage.PartitioningMessageGroupID(message_group_id="message-group-id"),
            get_last_seq_no=False,
        )
        stream.from_server.put_nowait(
            StreamWriteMessage.InitResponse(
                last_seq_no=init_seqno,
                session_id="123",
                partition_id=0,
                supported_codecs=[],
                status=ServerStatus(StatusCode.SUCCESS, []),
            )
        )

        writer = WriterAsyncIOStream()
        await writer._start(stream, init_message)

        sent_message = await stream.from_client.get()
        expected_message = StreamWriteMessage.FromClient(init_message)

        assert expected_message == sent_message
        assert writer.last_seqno == init_seqno

        await writer.close()

    async def test_write_a_message(self, writer_and_stream: WriterWithMockedStream):
        data = b"123"
        now = datetime.datetime.now(datetime.timezone.utc)
        writer_and_stream.writer.write(
            [
                InternalMessage(
                    PublicMessage(
                        seqno=1,
                        created_at=now,
                        data=data,
                    )
                )
            ]
        )

        expected_message = StreamWriteMessage.FromClient(
            StreamWriteMessage.WriteRequest(
                codec=Codec.CODEC_RAW,
                tx_identity=None,
                messages=[
                    StreamWriteMessage.WriteRequest.MessageData(
                        seq_no=1,
                        created_at=now,
                        data=data,
                        metadata_items={},
                        uncompressed_size=len(data),
                        partitioning=None,
                    )
                ],
            )
        )

        sent_message = await writer_and_stream.stream.from_client.get()
        assert expected_message.to_proto() == sent_message

    async def test_write_a_message_with_tx(self, writer_and_stream: WriterWithMockedStream):
        writer_and_stream.writer._tx_identity = FAKE_TRANSACTION_IDENTITY

        data = b"123"
        now = datetime.datetime.now(datetime.timezone.utc)
        writer_and_stream.writer.write(
            [
                InternalMessage(
                    PublicMessage(
                        seqno=1,
                        created_at=now,
                        data=data,
                    )
                )
            ]
        )

        expected_message = StreamWriteMessage.FromClient(
            StreamWriteMessage.WriteRequest(
                codec=Codec.CODEC_RAW,
                tx_identity=FAKE_TRANSACTION_IDENTITY,
                messages=[
                    StreamWriteMessage.WriteRequest.MessageData(
                        seq_no=1,
                        created_at=now,
                        data=data,
                        metadata_items={},
                        uncompressed_size=len(data),
                        partitioning=None,
                    )
                ],
            )
        )

        sent_message = await writer_and_stream.stream.from_client.get()
        assert expected_message.to_proto() == sent_message

    async def test_update_token(self, stream: StreamMock):
        writer = await self.get_started_writer(stream, update_token_interval=0.1, get_token_function=lambda: "foo-bar")
        assert stream.from_client.empty()

        expected = StreamWriteMessage.FromClient(UpdateTokenRequest(token="foo-bar"))
        got = await wait_for_fast(stream.from_client.get())
        assert expected == got, "send update token request"

        await asyncio.sleep(0.2)
        assert stream.from_client.empty(), "no answer - no new update request"

        await stream.from_server.put(UpdateTokenResponse())
        receive_task = asyncio.create_task(writer.receive())

        got = await wait_for_fast(stream.from_client.get())
        assert expected == got

        receive_task.cancel()
        await asyncio.wait([receive_task])

        await writer.close()

    @pytest.mark.parametrize(
        "options, expected_sizes",
        [
            (None, [17_314]),
            ([("grpc.max_receive_message_length", 16_384)], [17_314]),
            ([("grpc.max_send_message_length", 16_384)], [8_659, 8_659]),
            ([("grpc.max_send_message_length", 17_313)], [8_659, 8_659]),
            ([("grpc.max_send_message_length", 17_314)], [17_314]),
            ([("grpc.max_send_message_length", -1)], [17_314]),
            ([("grpc.max_send_message_length", "16384")], [17_314]),
            ([("grpc.max_send_message_length", 0)], [8_659, 8_659]),
            ([("grpc.max_send_message_length", 16_384), ("grpc.max_send_message_length", 20_000)], [8_659, 8_659]),
        ],
    )
    async def test_write_respects_channel_send_limit(self, default_driver, options, expected_sizes):
        default_driver._driver_config = DriverConfig("localhost:2136", "/local", channel_options=options)
        init = WriterSettings(PublicWriterSettings("test-topic")).create_init_request()
        messages = [
            InternalMessage(
                PublicMessage(
                    data=value * 7_600,
                    metadata_items={"tag": value * 1_024},
                    seqno=seqno,
                    created_at=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
                )
            )
            for seqno, value in enumerate((b"a", b"b"), start=1)
        ]
        with mock.patch("ydb._topic_writer.topic_writer_asyncio.GrpcWrapperAsyncIO", autospec=True) as wrapper:
            stream = wrapper.return_value
            stream.receive.return_value = StreamWriteMessage.InitResponse(
                last_seq_no=0,
                session_id="session",
                partition_id=0,
                supported_codecs=[Codec.CODEC_RAW],
                status=ServerStatus(StatusCode.SUCCESS, []),
            )
            writer = await WriterAsyncIOStream.create(default_driver, init)
            try:
                stream.write.reset_mock()
                writer.write(messages)
                requests = [call.args[0] for call in stream.write.call_args_list]
                assert [request.ByteSize() for request in requests] == expected_sizes
                assert [msg.seq_no for request in requests for msg in request.write_request.messages] == [1, 2]
            finally:
                await writer.close()

    async def test_messages_are_converted_once_before_grpc(self):
        stream = GrpcWrapperAsyncIO(lambda message: message)
        writer = WriterAsyncIOStream()
        writer._stream = stream
        messages = [
            InternalMessage(
                PublicMessage(
                    data=b"payload",
                    metadata_items={"key": b"value"},
                    seqno=seqno,
                    created_at=datetime.datetime(2026, 1, 1),
                )
            )
            for seqno in (1, 2)
        ]

        message_type = StreamWriteMessage.WriteRequest.MessageData
        try:
            with mock.patch.object(
                message_type, "to_proto", autospec=True, side_effect=message_type.to_proto
            ) as convert:
                writer.write(messages)
                assert convert.call_count == len(messages)

            request = stream.from_client_grpc.get_nowait()
            assert [message.seq_no for message in request.write_request.messages] == [1, 2]
            assert request.write_request.messages[0].metadata_items[0].value == b"value"
            assert stream.from_client_grpc.empty()
        finally:
            await writer.close()

    async def test_init_timeout_parameter(self, stream):
        """Test that WriterAsyncIOStream._start calls stream.receive with timeout=10"""
        writer_id = 1
        settings = WriterSettings(PublicWriterSettings("test-topic", "test-producer"))

        # Mock stream.receive to check if timeout is passed
        with mock.patch.object(stream, "receive") as mock_receive:
            mock_receive.return_value = StreamWriteMessage.InitResponse(
                last_seq_no=0,
                session_id="test_session",
                partition_id=1,
                supported_codecs=[Codec.CODEC_RAW],
                status=ServerStatus(StatusCode.SUCCESS, []),
            )

            writer = WriterAsyncIOStream(writer_id, settings)
            await writer._start(stream, settings.create_init_request())

            # Verify that receive was called with timeout
            mock_receive.assert_called_with(timeout=DEFAULT_INITIAL_RESPONSE_TIMEOUT)

        await writer.close()

    async def test_init_timeout_behavior(self, stream):
        """Test that WriterAsyncIOStream._start raises TopicWriterError when receive times out"""
        writer_id = 1
        settings = WriterSettings(PublicWriterSettings("test-topic", "test-producer"))

        # Mock stream.receive to directly raise TimeoutError when called with timeout
        async def timeout_receive(timeout=None):
            if timeout == DEFAULT_INITIAL_RESPONSE_TIMEOUT:
                raise asyncio.TimeoutError("Simulated timeout")
            return StreamWriteMessage.InitResponse(
                last_seq_no=0,
                session_id="test_session",
                partition_id=1,
                supported_codecs=[Codec.CODEC_RAW],
                status=ServerStatus(StatusCode.SUCCESS, []),
            )

        with mock.patch.object(stream, "receive", side_effect=timeout_receive):
            writer = WriterAsyncIOStream(writer_id, settings)

            # Should raise TopicWriterError with timeout message
            with pytest.raises(TopicWriterError, match="Timeout waiting for init response"):
                await writer._start(stream, settings.create_init_request())

        # Don't close writer since _start failed and _stream was never set


@pytest.mark.asyncio
class TestWriterAsyncIOReconnector:
    init_last_seqno = 0
    time_for_mocks = 1678046714.639387

    class StreamWriterMock:
        last_seqno: int
        supported_codecs: list[PublicCodec]

        from_client: asyncio.Queue
        from_server: asyncio.Queue

        _closed: bool

        def __init__(
            self,
            update_token_interval: Optional[int, float] = None,
            get_token_function: Callable[[], str] | None = None,
        ):
            self._id = 0
            self.last_seqno = 0
            self.from_server = asyncio.Queue()
            self.from_client = asyncio.Queue()
            self._closed = False
            self.supported_codecs = []

        def write(self, messages: list[InternalMessage]):
            if self._closed:
                raise Exception("write to closed StreamWriterMock")

            self.from_client.put_nowait(messages)

        async def receive(self) -> StreamWriteMessage.WriteResponse:
            if self._closed:
                raise Exception("read from closed StreamWriterMock")

            item = await self.from_server.get()
            if isinstance(item, Exception):
                raise item
            return item

        async def close(self):
            if self._closed:
                return
            self._closed = True

    @pytest.fixture(autouse=True)
    async def stream_writer_double_queue(self, monkeypatch):
        class DoubleQueueWriters:
            _first: Queue
            _second: Queue

            def __init__(self):
                self._first = Queue()
                self._second = Queue()

            def get_first(self):
                try:
                    return self._first.get_nowait()
                except Empty:
                    self._create()
                    return self.get_first()

            def get_second(self):
                try:
                    return self._second.get_nowait()
                except Empty:
                    self._create()
                    return self.get_second()

            def _create(self):
                writer = TestWriterAsyncIOReconnector.StreamWriterMock()
                writer.last_seqno = TestWriterAsyncIOReconnector.init_last_seqno
                self._first.put_nowait(writer)
                self._second.put_nowait(writer)

        res = DoubleQueueWriters()

        async def async_create(driver, init_message, token_getter, tx_identity):
            return res.get_first()

        monkeypatch.setattr(WriterAsyncIOStream, "create", async_create)
        return res

    @pytest.fixture
    def get_stream_writer(
        self, stream_writer_double_queue
    ) -> typing.Callable[[], TestWriterAsyncIOReconnector.StreamWriterMock]:
        return stream_writer_double_queue.get_second

    @pytest.fixture
    def default_settings(self) -> WriterSettings:
        return WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.RAW,
                update_token_interval=3600,
            )
        )

    @pytest.fixture
    def default_write_statistic(
        self,
    ) -> StreamWriteMessage.WriteResponse.WriteStatistics:
        return StreamWriteMessage.WriteResponse.WriteStatistics(
            persisting_time=datetime.timedelta(milliseconds=1),
            min_queue_wait_time=datetime.timedelta(milliseconds=2),
            max_queue_wait_time=datetime.timedelta(milliseconds=3),
            partition_quota_wait_time=datetime.timedelta(milliseconds=4),
            topic_quota_wait_time=datetime.timedelta(milliseconds=5),
        )

    def make_default_ack_message(self, seq_no=1) -> StreamWriteMessage.WriteResponse:
        return StreamWriteMessage.WriteResponse(
            partition_id=1,
            acks=[
                StreamWriteMessage.WriteResponse.WriteAck(
                    seq_no=seq_no,
                    message_write_status=StreamWriteMessage.WriteResponse.WriteAck.StatusWritten(offset=1),
                )
            ],
            write_statistics=self.default_write_statistic,
        )

    @pytest.fixture
    async def reconnector(self, default_driver, default_settings) -> WriterAsyncIOReconnector:
        return WriterAsyncIOReconnector(default_driver, default_settings)

    async def test_reconnect_and_resent_non_acked_messages_on_retriable_error(
        self,
        reconnector: WriterAsyncIOReconnector,
        get_stream_writer,
        default_write_statistic,
    ):
        now = datetime.datetime.now(datetime.timezone.utc)
        data = b"123"

        message1 = PublicMessage(
            data=data,
            seqno=1,
            created_at=now,
        )
        message2 = PublicMessage(
            data=data,
            seqno=2,
            created_at=now,
        )
        await reconnector.write_with_ack_future([message1, message2])

        # sent to first stream
        stream_writer = get_stream_writer()

        messages = await stream_writer.from_client.get()
        assert [InternalMessage(message1), InternalMessage(message2)] == messages

        # ack first message
        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))

        stream_writer.from_server.put_nowait(issues.Overloaded("test"))

        second_writer = get_stream_writer()
        second_sent_msg = await second_writer.from_client.get()

        expected_messages = [InternalMessage(message2)]
        assert second_sent_msg == expected_messages

        second_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
        await reconnector.close(flush=True)

    @pytest.mark.parametrize(
        "outcomes, expected_attempts, expected_delays_ms",
        [
            pytest.param(
                [issues.Unavailable] * 12,
                list(range(12)),
                [3.75, 7.5, 15, 30, 60, 120, 240, 480, 960, 1920, 3840, 3840],
                id="consecutive-open-failures",
            ),
            pytest.param(
                [issues.Unavailable, issues.Unavailable, None, issues.Unavailable, None, issues.Unavailable],
                [0, 1, 0, 1, 0, 1],
                [3.75, 7.5] * 3,
                id="reset-after-each-recovery",
            ),
            pytest.param(
                [None, _TopicWriterInitTimeout, _TopicWriterInitTimeout, None, _TopicWriterInitTimeout],
                [0, 1, 2, 0, 1],
                [3.75, 1500, 3000, 3.75, 1500],
                id="shared-counter-for-init-timeouts",
            ),
        ],
    )
    async def test_reconnect_backoff(
        self, default_driver, default_settings, monkeypatch, outcomes, expected_attempts, expected_delays_ms
    ):
        def create_result(error):
            if error is not None:
                return error("failed to open stream")
            stream = self.StreamWriterMock()
            stream.from_server.put_nowait(issues.Unavailable("disconnected"))
            return stream

        attempts = []
        calc_timeout = retries.BackoffSettings.calc_timeout

        def record_timeout(settings, attempt):
            attempts.append(attempt)
            return calc_timeout(settings, attempt)

        end = StopAsyncIteration()
        create = mock.AsyncMock(side_effect=[create_result(error) for error in outcomes] + [end])
        monkeypatch.setattr(WriterAsyncIOStream, "create", create)
        monkeypatch.setattr(retries.BackoffSettings, "calc_timeout", record_timeout)
        monkeypatch.setattr(retries, "random", mock.Mock(random=lambda: 0.5))
        sleep = mock.AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", sleep)

        writer = WriterAsyncIOReconnector(default_driver, default_settings)
        assert await asyncio.wait_for(writer.wait_stop(), 1) is end
        with pytest.raises(StopAsyncIteration):
            await writer.close(flush=False)

        assert attempts == expected_attempts
        assert [call.args[0] * 1000 for call in sleep.await_args_list] == pytest.approx(expected_delays_ms)

    @pytest.fixture
    async def init_timeout(self, default_settings):
        stream = StreamMock()
        stream.from_server.put_nowait(asyncio.TimeoutError())
        writer = WriterAsyncIOStream()
        with pytest.raises(TopicWriterError, match="Timeout waiting for init response") as error:
            await writer._start(stream, default_settings.create_init_request())
        await writer.close()
        return error.value

    async def test_missing_encoder_rejects_codec_before_connect(self, default_driver, default_settings):
        default_settings.codec = PublicCodec.ZSTD
        with pytest.raises(ValueError, match=r"Unknown codec for writer: .*supported codecs:"):
            WriterAsyncIOReconnector(default_driver, default_settings)

    async def test_first_init_timeout_stops_writer(self, default_driver, default_settings, init_timeout, monkeypatch):
        create = mock.AsyncMock(side_effect=[init_timeout])
        monkeypatch.setattr(WriterAsyncIOStream, "create", create)
        writer = WriterAsyncIOReconnector(default_driver, default_settings)
        with pytest.raises(TopicWriterError, match="Timeout waiting for init response"):
            await asyncio.wait_for(writer.wait_init(), timeout=2)
        with pytest.raises(TopicWriterError):
            await writer.close(flush=False)
        create.assert_awaited_once()

    @pytest.mark.parametrize("flush", [True, False])
    async def test_init_timeout_during_reconnect(
        self, default_driver, default_settings, init_timeout, monkeypatch, flush
    ):
        first, third = self.StreamWriterMock(), self.StreamWriterMock()
        third.last_seqno = 1
        create = mock.AsyncMock(side_effect=[first, init_timeout, third])
        monkeypatch.setattr(WriterAsyncIOStream, "create", create)
        # Keep the second retry pending until close(flush=False) cancels it.
        monkeypatch.setattr(retries.BackoffSettings, "calc_timeout", mock.Mock(side_effect=[0, 0.01 if flush else 60]))
        writer = WriterAsyncIOReconnector(default_driver, default_settings)
        try:
            ack1, ack2 = await writer.write_with_ack_future(
                [PublicMessage(b"a", seqno=1), PublicMessage(b"b", seqno=2)]
            )
            sent = await asyncio.wait_for(first.from_client.get(), timeout=1)
            assert [m.seq_no for m in sent] == [1, 2]
            first.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
            first.from_server.put_nowait(issues.Unavailable("disconnected"))
            assert isinstance(await asyncio.wait_for(ack1, timeout=1), PublicWriteResult.Written)

            if not flush:
                await wait_condition(lambda: create.await_count >= 2)
                assert not ack2.done()
                await asyncio.wait_for(writer.close(flush=False), timeout=1)
                with pytest.raises(TopicWriterStopped):
                    ack2.result()
                assert all(task.done() for task in writer._background_tasks)
                return

            resent = await asyncio.wait_for(third.from_client.get(), timeout=2)
            assert [call.args[1].producer_id for call in create.await_args_list] == ["test-producer"] * 3
            assert [(m.seq_no, m.data) for m in resent] == [(2, b"b")]
            assert not ack2.done()
            third.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
            await asyncio.wait_for(writer.close(flush=True), timeout=1)
            assert isinstance(ack2.result(), PublicWriteResult.Written)
        finally:
            await writer.close(flush=False)

    async def test_reconnect_on_cancelled_error_from_receive(self, default_driver, default_settings, monkeypatch):
        stream_creates = 0
        stream_2_created = asyncio.Event()

        class StreamWriterCancelOnFirstReceive(TestWriterAsyncIOReconnector.StreamWriterMock):
            def __init__(self):
                super().__init__()
                self._first_receive = True

            async def receive(self):
                if self._first_receive:
                    self._first_receive = False
                    raise asyncio.CancelledError
                await asyncio.Future()  # stream 2 stays alive

        async def create_mock(*args, **kwargs):
            nonlocal stream_creates
            stream_creates += 1
            writer = StreamWriterCancelOnFirstReceive()
            writer.last_seqno = TestWriterAsyncIOReconnector.init_last_seqno
            if stream_creates >= 2:
                stream_2_created.set()
            return writer

        with mock.patch.object(WriterAsyncIOStream, "create", create_mock):
            reconnector = WriterAsyncIOReconnector(default_driver, default_settings)
            try:
                # Bug: stream 2 is never created — _stop(CancelledError) kills the writer permanently.
                # After the fix: writer reconnects and stream 2 is created.
                await asyncio.wait_for(stream_2_created.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pytest.fail(
                    "Writer did not reconnect after CancelledError from receive() — "
                    "bug: _stop(CancelledError) permanently kills writer"
                )
            finally:
                await reconnector.close(False)

    async def test_close_with_flush_reconnects_after_transport_cancel(
        self, default_driver, default_settings, get_stream_writer, monkeypatch
    ):
        original_receive = self.StreamWriterMock.receive

        async def cancellable_receive(stream):
            response = await original_receive(stream)
            if isinstance(response, asyncio.CancelledError):
                raise response
            return response

        monkeypatch.setattr(self.StreamWriterMock, "receive", cancellable_receive)
        reconnector = WriterAsyncIOReconnector(default_driver, default_settings)
        close_task = None
        try:
            first = get_stream_writer()
            futures = await reconnector.write_with_ack_future([PublicMessage(data=b"pending", seqno=1)])
            await asyncio.wait_for(first.from_client.get(), timeout=1)
            close_task = asyncio.create_task(reconnector.close(flush=True))
            await asyncio.sleep(0)
            assert reconnector._closed
            assert not close_task.done()

            first.from_server.put_nowait(asyncio.CancelledError())
            second = get_stream_writer()
            resent = await asyncio.wait_for(second.from_client.get(), timeout=1)
            assert [message.seq_no for message in resent] == [1]
            second.from_server.put_nowait(self.make_default_ack_message(seq_no=1))

            await asyncio.wait_for(close_task, timeout=1)
            assert isinstance(futures[0].result(), PublicWriteResult.Written)
            assert all(task.done() for task in reconnector._background_tasks)
        finally:
            reconnector._stop(TopicWriterStopped())
            tasks = list(reconnector._background_tasks)
            if close_task is not None:
                tasks.append(close_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            reconnector._stop_reason.exception()

    async def test_close_with_flush_waits_for_init_needed_by_codec_selection(
        self, default_driver, default_settings, get_stream_writer, monkeypatch
    ):
        settings = copy.deepcopy(default_settings)
        settings.codec = None
        stream = get_stream_writer()
        create_started = asyncio.Event()
        allow_create = asyncio.Event()

        async def delayed_create(driver, init_message, token_getter, tx_identity):
            create_started.set()
            await allow_create.wait()
            return stream

        monkeypatch.setattr(WriterAsyncIOStream, "create", delayed_create)
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        close_task = None
        try:
            futures = await reconnector.write_with_ack_future([PublicMessage(data=b"pending", seqno=1)])
            await asyncio.wait_for(create_started.wait(), timeout=1)

            close_task = asyncio.create_task(reconnector.close(flush=True))
            await asyncio.sleep(0)
            assert reconnector._closed
            assert not close_task.done()

            with pytest.raises(TopicWriterClosedError):
                await reconnector.wait_init()

            allow_create.set()
            sent = await asyncio.wait_for(stream.from_client.get(), timeout=1)
            assert [message.seq_no for message in sent] == [1]
            stream.from_server.put_nowait(self.make_default_ack_message(seq_no=1))

            await asyncio.wait_for(close_task, timeout=1)
            assert isinstance(futures[0].result(), PublicWriteResult.Written)
        finally:
            allow_create.set()
            reconnector._stop(TopicWriterStopped())
            tasks = list(reconnector._background_tasks)
            if close_task is not None:
                tasks.append(close_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            reconnector._stop_reason.exception()

    async def test_close_stops_stream_when_creation_consumes_cancellation(
        self, default_driver, default_settings, get_stream_writer, monkeypatch
    ):
        stream = get_stream_writer()
        create_started = asyncio.Event()
        cancellation_consumed = asyncio.Event()

        async def create_consuming_cancellation(driver, init_message, token_getter, tx_identity):
            create_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancellation_consumed.set()
                return stream

        monkeypatch.setattr(WriterAsyncIOStream, "create", create_consuming_cancellation)
        reconnector = WriterAsyncIOReconnector(default_driver, default_settings)
        close_task = None
        try:
            await asyncio.wait_for(create_started.wait(), timeout=1)
            close_task = asyncio.create_task(reconnector.close(flush=True))
            await asyncio.wait_for(cancellation_consumed.wait(), timeout=1)
            await asyncio.wait_for(close_task, timeout=1)

            assert stream._closed
            assert all(task.done() for task in reconnector._background_tasks)
        finally:
            reconnector._stop(TopicWriterStopped())
            tasks = list(reconnector._background_tasks)
            if close_task is not None:
                tasks.append(close_task)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            reconnector._stop_reason.exception()

    async def test_second_close_timeout_preserves_first_flush(
        self, default_driver, default_settings, get_stream_writer
    ):
        writer = WriterAsyncIO(default_driver, default_settings)
        stream = get_stream_writer()
        ack = await writer.write_with_ack_future(PublicMessage(b"pending", seqno=1))
        await asyncio.wait_for(stream.from_client.get(), 1)
        draining = asyncio.create_task(writer.close())
        await asyncio.sleep(0)
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(writer.close(), 0.01)
            assert not ack.done()
            stream.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
            await asyncio.wait_for(draining, 1)
            assert isinstance(ack.result(), PublicWriteResult.Written)
        finally:
            await writer.close(flush=False)

    @pytest.mark.parametrize("wait", ["cancel", "timeout", "shield"])
    async def test_flush_waits_for_server_ack_after_interrupted_wait(
        self, default_driver, default_settings, get_stream_writer, wait
    ):
        writer = WriterAsyncIO(default_driver, default_settings)
        stream = get_stream_writer()
        try:
            ack = await writer.write_with_ack_future(PublicMessage(b"pending", seqno=1))
            await asyncio.wait_for(stream.from_client.get(), 1)
            if wait == "cancel":
                ack.cancel()
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(ack) if wait == "shield" else ack, 0.01)
            assert ack.cancelled() == (wait != "shield")

            flushing = asyncio.create_task(writer.flush())
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(writer.flush(), 0.01)
            assert not flushing.done()

            later = await writer.write_with_ack_future(PublicMessage(b"later", seqno=2))
            stream.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
            await asyncio.wait_for(flushing, 1)
            assert not later.done()
            assert ack.cancelled() == (wait != "shield")
            if wait == "shield":
                assert isinstance(ack.result(), PublicWriteResult.Written)
        finally:
            await writer.close(flush=False)

    async def test_flush_reports_encoding_failure_after_ack_cancel(self, default_driver, default_settings, monkeypatch):
        encoding = asyncio.Event()
        release = asyncio.Event()

        async def fail_encoding(codec, messages):
            encoding.set()
            await release.wait()
            raise ValueError("encode failure")

        default_settings.codec = PublicCodec.GZIP
        writer = WriterAsyncIO(default_driver, default_settings)
        monkeypatch.setattr(writer._reconnector, "_encode_data_inplace", fail_encoding)
        try:
            ack = await writer.write_with_ack_future(PublicMessage(b"pending", seqno=1))
            await asyncio.wait_for(encoding.wait(), 1)
            ack.cancel()
            flushing = asyncio.create_task(writer.flush())
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(flushing), 0.01)
            release.set()
            with pytest.raises(ValueError, match="encode failure"):
                await asyncio.wait_for(flushing, 1)
            with pytest.raises(ValueError, match="encode failure"):
                await asyncio.wait_for(writer.flush(), 1)
            assert ack.cancelled()
        finally:
            release.set()
            with pytest.raises(ValueError, match="encode failure"):
                await asyncio.wait_for(writer.close(), 1)

    async def test_flush_rejects_out_of_order_ack_for_cancelled_batch_tail(
        self, default_driver, default_settings, get_stream_writer
    ):
        writer = WriterAsyncIO(default_driver, default_settings)
        stream = get_stream_writer()
        try:
            first, last = await writer.write_with_ack_future(
                [PublicMessage(b"first", seqno=1), PublicMessage(b"last", seqno=2)]
            )
            await asyncio.wait_for(stream.from_client.get(), 1)
            last.cancel()
            stream.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
            with pytest.raises(TopicWriterError, match="unexpected ack"):
                await asyncio.wait_for(writer.flush(), 1)
            with pytest.raises(TopicWriterError, match="unexpected ack"):
                first.result()
            assert last.cancelled()
        finally:
            with pytest.raises(TopicWriterError, match="unexpected ack"):
                await writer.close(flush=False)

    async def test_close_drains_even_if_ack_future_was_cancelled(
        self, default_driver, default_settings, get_stream_writer
    ):
        writer = WriterAsyncIO(default_driver, default_settings)
        stream = get_stream_writer()
        ack = await writer.write_with_ack_future(PublicMessage(b"pending", seqno=1))
        await asyncio.wait_for(stream.from_client.get(), 1)
        ack.cancel()
        draining = asyncio.create_task(writer.close())
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(draining), 0.01)
            stream.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
            await asyncio.wait_for(draining, 1)
        finally:
            await writer.close(flush=False)

    async def test_close_without_flush_interrupts_pending_drain(
        self, default_driver, default_settings, get_stream_writer
    ):
        writer = WriterAsyncIO(default_driver, default_settings)
        stream = get_stream_writer()
        ack = await writer.write_with_ack_future(PublicMessage(b"pending", seqno=1))
        await asyncio.wait_for(stream.from_client.get(), 1)
        draining = asyncio.create_task(writer.close())
        await asyncio.sleep(0)
        await asyncio.wait_for(writer.close(flush=False), 1)
        with pytest.raises(TopicWriterStopped):
            await draining
        assert isinstance(ack.exception(), TopicWriterStopped)
        assert stream._closed

    async def test_close_timeout_stops_the_writer(self, default_driver, default_settings, get_stream_writer):
        writer = WriterAsyncIO(default_driver, default_settings)
        stream = get_stream_writer()
        abandoned, pending = await writer.write_with_ack_future(
            [PublicMessage(b"abandoned", seqno=1), PublicMessage(b"pending", seqno=2)]
        )
        await asyncio.wait_for(stream.from_client.get(), timeout=1)
        abandoned.cancel()

        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(writer.close(), timeout=0.01)

        assert stream._closed
        assert all(task.done() for task in writer._reconnector._background_tasks)
        assert isinstance(pending.exception(), TopicWriterStopped)

    async def test_stop_on_unexpected_exception(self, reconnector: WriterAsyncIOReconnector, get_stream_writer):
        class TestException(Exception):
            pass

        metrics = mock.Mock()
        reconnector._metrics = metrics
        test_error = TestException()
        stream_writer = get_stream_writer()
        stream_writer.from_server.put_nowait(test_error)

        message = PublicMessage(
            data="123",
            seqno=3,
        )

        with pytest.raises(TestException):

            async def wait_stop():
                while True:
                    await reconnector.write_with_ack_future([message])
                    await asyncio.sleep(0.1)

            await asyncio.wait_for(wait_stop(), 1)

        with pytest.raises(TestException):
            await reconnector.close(flush=False)
        metrics.record_session_error.assert_called_once_with(test_error, False)
        metrics.close.assert_called_once_with()

    async def test_stream_end_records_session_closed(self, reconnector: WriterAsyncIOReconnector, get_stream_writer):
        metrics = mock.Mock()
        reconnector._metrics = metrics
        stream_end = StopAsyncIteration()
        get_stream_writer().from_server.put_nowait(stream_end)

        assert await asyncio.wait_for(reconnector.wait_stop(), 1) is stream_end
        metrics.record_session_error.assert_called_once_with(stream_end, False, session_closed=True)

        with pytest.raises(StopAsyncIteration):
            await reconnector.close(flush=False)

    async def test_closed_internal_stream_records_session_closed(
        self, reconnector: WriterAsyncIOReconnector, get_stream_writer
    ):
        metrics = mock.Mock()
        reconnector._metrics = metrics
        closed_stream = object.__new__(WriterAsyncIOStream)
        closed_stream._closed = True

        with pytest.raises(_TopicWriterStreamClosedError) as raised:
            closed_stream.write([])

        stream_error = raised.value
        get_stream_writer().from_server.put_nowait(stream_error)
        assert await asyncio.wait_for(reconnector.wait_stop(), 1) is stream_error
        metrics.record_session_error.assert_called_once_with(stream_error, False, session_closed=True)

        with pytest.raises(_TopicWriterStreamClosedError):
            await reconnector.close(flush=False)

    async def test_stop_ignores_cancelled_result_future(self, reconnector: WriterAsyncIOReconnector):
        metrics = mock.Mock()
        metrics.is_instrumented = True
        reconnector._metrics = metrics
        cancelled_future = asyncio.get_running_loop().create_future()
        cancelled_future.cancel()
        reconnector._messages_future.append(cancelled_future)
        test_error = ValueError("writer failed")

        reconnector._stop(test_error)

        assert reconnector._stop_reason.exception() is test_error
        assert cancelled_future.cancelled()
        metrics.clear_pending_messages.assert_called_once_with()
        with pytest.raises(ValueError, match="writer failed"):
            await reconnector.close(flush=False)

    async def test_non_retriable_session_error_records_stop(
        self, reconnector: WriterAsyncIOReconnector, get_stream_writer
    ):
        metrics = mock.Mock()
        reconnector._metrics = metrics
        test_error = issues.BadRequest("stop")
        stream_writer = get_stream_writer()
        stream_writer.from_server.put_nowait(test_error)

        assert await asyncio.wait_for(reconnector.wait_stop(), 1) is test_error
        metrics.record_session_error.assert_called_once_with(test_error, False)

        with pytest.raises(issues.BadRequest):
            await reconnector.close(flush=False)

    async def test_retriable_session_error_records_stop_for_transaction_writer(
        self, default_driver, default_settings, get_stream_writer
    ):
        tx = mock.Mock()
        tx._tx_identity.return_value = FAKE_TRANSACTION_IDENTITY
        reconnector = WriterAsyncIOReconnector(default_driver, default_settings, tx=tx)
        metrics = mock.Mock()
        reconnector._metrics = metrics
        test_error = issues.Overloaded("transaction writer cannot retry")
        stream_writer = get_stream_writer()
        stream_writer.from_server.put_nowait(test_error)

        assert await asyncio.wait_for(reconnector.wait_stop(), 1) is test_error
        metrics.record_session_error.assert_called_once_with(test_error, False)

        with pytest.raises(issues.Overloaded):
            await reconnector.close(flush=False)

    async def test_normal_close_does_not_record_session_error(self, reconnector: WriterAsyncIOReconnector):
        metrics = mock.Mock()
        reconnector._metrics = metrics
        await reconnector.wait_init()

        await reconnector.close(flush=False)

        metrics.record_session_error.assert_not_called()

    async def test_cancelled_close_continues_and_repeated_close_waits_for_cleanup(
        self,
        reconnector: WriterAsyncIOReconnector,
        monkeypatch,
    ):
        flush_started = asyncio.Event()
        release_flush = asyncio.Event()
        metrics = mock.Mock()
        metrics.is_instrumented = False
        reconnector._metrics = metrics

        async def blocked_flush():
            flush_started.set()
            await release_flush.wait()

        monkeypatch.setattr(reconnector, "flush", blocked_flush)
        first_close = asyncio.create_task(reconnector.close(flush=True))
        await asyncio.wait_for(flush_started.wait(), 1)
        repeated_close = asyncio.create_task(reconnector.close(flush=False))
        await asyncio.sleep(0)

        first_close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_close

        assert reconnector._close_task is not None
        assert not reconnector._close_task.done()
        assert not repeated_close.done()
        metrics.close.assert_not_called()

        release_flush.set()
        await asyncio.wait_for(repeated_close, 1)
        await reconnector.close(flush=False)

        assert all(task.done() for task in reconnector._background_tasks)
        metrics.close.assert_called_once_with()

    async def test_close_rejects_write_waiting_for_buffer(
        self,
        default_driver,
        default_settings,
        get_stream_writer,
    ):
        settings = copy.deepcopy(default_settings)
        settings.max_buffer_messages = 1
        settings.buffer_wait_timeout_sec = 5.0
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        stream_writer = get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(data=b"first", seqno=1)])
        await stream_writer.from_client.get()

        blocked_write = asyncio.create_task(reconnector.write_with_ack_future([PublicMessage(data=b"second", seqno=2)]))
        await asyncio.sleep(0)
        assert not blocked_write.done()

        close_task = asyncio.create_task(reconnector.close(flush=True))
        with pytest.raises(TopicWriterClosedError):
            await asyncio.wait_for(blocked_write, 1)
        assert not close_task.done()

        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
        await asyncio.wait_for(close_task, 1)

        with pytest.raises(TopicWriterClosedError):
            await reconnector.write_with_ack_future([PublicMessage(data=b"after close", seqno=3)])

    async def test_flush_failure_still_cleans_up_and_repeated_close_replays_error(
        self,
        reconnector: WriterAsyncIOReconnector,
        monkeypatch,
    ):
        test_error = ValueError("flush failure")
        metrics = mock.Mock()
        metrics.is_instrumented = False
        reconnector._metrics = metrics

        async def failed_flush():
            raise test_error

        monkeypatch.setattr(reconnector, "flush", failed_flush)

        with pytest.raises(ValueError, match="flush failure") as first_close_error:
            await reconnector.close(flush=True)
        with pytest.raises(ValueError, match="flush failure") as repeated_close_error:
            await reconnector.close(flush=False)

        assert first_close_error.value is test_error
        assert repeated_close_error.value is test_error
        assert all(task.done() for task in reconnector._background_tasks)
        metrics.close.assert_called_once_with()

    async def test_encoding_failure_does_not_record_session_error(self, default_driver, default_settings):
        test_error = ValueError("encode failure")

        def fail_encoding(data):
            raise test_error

        settings = copy.deepcopy(default_settings)
        settings.codec = PublicCodec.GZIP
        settings.encoders = {PublicCodec.GZIP: fail_encoding}
        settings.max_buffer_messages = 1
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        metrics = mock.Mock()
        metrics.capture_compression_provider.return_value = mock.sentinel.provider
        reconnector._metrics = metrics

        future = (await reconnector.write_with_ack_future([PublicMessage(data=b"data", seqno=1)]))[0]
        with pytest.raises(ValueError, match="encode failure"):
            await future

        metrics.record_session_error.assert_not_called()
        metrics.record_message_ack_duration.assert_not_called()
        metrics.clear_pending_messages.assert_called_once_with()
        metrics.capture_compression_provider.assert_called_once_with()
        metrics.record_compression_duration_value.assert_called_once()
        provider, duration, codec_name, error = metrics.record_compression_duration_value.call_args.args
        assert provider is mock.sentinel.provider
        assert duration >= 0
        assert codec_name == "gzip"
        assert error is test_error
        assert reconnector._buffer.bytes == 0
        with pytest.raises(ValueError, match="encode failure"):
            await reconnector.close(flush=False)
        with pytest.raises(ValueError, match="encode failure"):
            await reconnector.close(flush=True)
        metrics.close.assert_called_once_with()

    async def test_retriable_error_hook_stops_the_writer(self, default_driver, default_settings, get_stream_writer):
        """The hook must be able to end the connection loop on an otherwise retriable error.

        OVERLOADED normally means "back off and retry", but for the multi-partition writer it is
        also how a split announces itself: the partition went inactive and retrying against it
        would spin forever. The hook lets the owner claim such an error and stop the writer with a
        reason it can recognise, instead of the generic retry path swallowing it.
        """
        seen = []

        def hook(err):
            seen.append(err)
            return True

        settings = copy.deepcopy(default_settings)
        settings._on_check_retriable_error = hook
        reconnector = WriterAsyncIOReconnector(default_driver, settings)

        get_stream_writer().from_server.put_nowait(issues.Overloaded("Write to inactive partition 0"))

        with pytest.raises(TopicWriterPartitionSplitError):

            async def wait_stop():
                while True:
                    await reconnector.write_with_ack_future([PublicMessage(data="123", seqno=3)])
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_stop(), 2)

        assert seen
        assert isinstance(seen[0], issues.Overloaded)

        with pytest.raises(TopicWriterPartitionSplitError):
            await reconnector.close(flush=False)

    async def test_retriable_error_hook_declining_keeps_default_retry(
        self, default_driver, default_settings, get_stream_writer
    ):
        """A hook that declines must leave the normal retry policy untouched."""
        settings = copy.deepcopy(default_settings)
        settings._on_check_retriable_error = lambda err: False
        reconnector = WriterAsyncIOReconnector(default_driver, settings)

        get_stream_writer().from_server.put_nowait(issues.Overloaded("ordinary overload"))
        await reconnector.write_with_ack_future([PublicMessage(data="123", seqno=3)])
        await asyncio.sleep(0.1)

        # Retriable error + declining hook -> the writer reconnected instead of stopping.
        assert not reconnector._stop_reason.done()
        await reconnector.close(flush=False)

    async def test_wait_init(self, default_driver, default_settings, get_stream_writer):
        init_seqno = 100
        expected_init_info = PublicWriterInitInfo(last_seqno=init_seqno, supported_codecs=[])
        with mock.patch.object(TestWriterAsyncIOReconnector, "init_last_seqno", init_seqno):
            reconnector = WriterAsyncIOReconnector(default_driver, default_settings)
            info = await reconnector.wait_init()
            assert info == expected_init_info

        reconnector._stream_connected.clear()

        # force reconnect
        with mock.patch.object(TestWriterAsyncIOReconnector, "init_last_seqno", init_seqno + 1):
            stream_writer = get_stream_writer()
            stream_writer.from_server.put_nowait(issues.Overloaded("test"))  # some retriable error
            await reconnector._stream_connected.wait()

            info = await reconnector.wait_init()
            assert info == expected_init_info

        await reconnector.close(flush=False)

    async def test_write_message(self, reconnector: WriterAsyncIOReconnector, get_stream_writer):
        stream_writer = get_stream_writer()
        message = PublicMessage(
            data="123",
            seqno=3,
        )
        await reconnector.write_with_ack_future([message])

        sent_messages = await asyncio.wait_for(stream_writer.from_client.get(), 1)
        assert sent_messages == [InternalMessage(message)]

        await reconnector.close(flush=False)

    async def test_failing_metrics_provider_preserves_ack(self, default_driver, default_settings, get_stream_writer):
        from ydb.observability import disable_metrics, enable_metrics

        provider = mock.Mock()
        provider.add.side_effect = RuntimeError("counter unavailable")
        provider.record.side_effect = RuntimeError("histogram unavailable")
        default_settings.writer_name = "producer"
        enable_metrics(provider)
        try:
            writer = WriterAsyncIO(default_driver, default_settings)
            try:
                stream = get_stream_writer()
                ack = await writer.write_with_ack_future(PublicMessage(b"pending", seqno=1))
                await asyncio.wait_for(stream.from_client.get(), 1)
                stream.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
                assert isinstance(await asyncio.wait_for(ack, 1), PublicWriteResult.Written)
                assert provider.record.called
            finally:
                await writer.close(flush=False)
        finally:
            disable_metrics()

    async def test_message_metrics_count_acceptance_and_server_acks_once(
        self,
        default_driver,
        get_stream_writer,
        default_write_statistic,
        monkeypatch,
    ):
        metrics = mock.Mock()
        metrics.capture_compression_provider.return_value = mock.sentinel.provider
        metrics.capture_message_accepted_at.return_value = 20.0
        metrics.capture_message_first_sent_at.return_value = 40.0
        metrics_factory = mock.Mock(return_value=metrics)
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.create_topic_writer_metrics",
            metrics_factory,
        )
        settings = WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.GZIP,
                max_buffer_messages=3,
                buffer_wait_timeout_sec=0,
                writer_name="payments-writer",
            )
        )
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        stream_writer = get_stream_writer()
        retry_error = issues.Overloaded("retry")
        try:
            futures = await reconnector.write_with_ack_future(
                [
                    PublicMessage(data=b"one", seqno=1, metadata_items={"ignored": b"x" * 50}),
                    PublicMessage(data="два", seqno=2),
                    PublicMessage(data=b"tx", seqno=3),
                ]
            )

            metrics_factory.assert_called_once_with(
                default_driver,
                "/local/topic",
                "payments-writer",
                buffer=reconnector._buffer,
            )
            metrics.record_sending_messages.assert_called_once_with(3)
            metrics.record_sending_bytes.assert_called_once_with(11)
            metrics.add_pending_messages.assert_called_once_with(20.0, 3)
            metrics.record_written_messages.assert_not_called()

            sent_messages = await stream_writer.from_client.get()
            buffer_sizes = [internal_message_size_bytes(message) for message in sent_messages]
            assert reconnector._buffer.bytes == sum(buffer_sizes)
            assert metrics.record_compression_duration_value.call_count == 3
            for call in metrics.record_compression_duration_value.call_args_list:
                provider, duration, codec_name, error = call.args
                assert provider is mock.sentinel.provider
                assert duration >= 0
                assert codec_name == "gzip"
                assert error is None
            metrics.capture_message_accepted_at.assert_called_once_with()
            metrics.capture_message_first_sent_at.assert_called_once_with()
            assert {message._first_sent_at for message in sent_messages} == {40.0}
            assert metrics.record_message_processing_duration.call_args_list == [mock.call(20.0, "gzip", None)] * 3
            stream_writer.from_server.put_nowait(retry_error)
            reconnected_writer = get_stream_writer()
            assert await reconnected_writer.from_client.get() == sent_messages
            metrics.record_session_error.assert_called_once_with(retry_error, True)
            metrics.record_sending_messages.assert_called_once_with(3)
            metrics.record_sending_bytes.assert_called_once_with(11)
            metrics.record_written_messages.assert_not_called()
            assert reconnector._buffer.bytes == sum(buffer_sizes)
            assert metrics.record_compression_duration_value.call_count == 3
            metrics.capture_message_accepted_at.assert_called_once_with()
            metrics.capture_message_first_sent_at.assert_called_once_with()
            assert metrics.record_message_processing_duration.call_count == 3

            with pytest.raises(TopicWriterError, match="Empty seqno"):
                await reconnector.write_with_ack_future([PublicMessage(data=b"invalid")])

            metrics.record_sending_messages.assert_called_once_with(3)
            metrics.record_sending_bytes.assert_called_once_with(11)
            metrics.capture_message_accepted_at.assert_called_once_with()

            with pytest.raises(TopicWriterBufferFullError, match="buffer full"):
                await reconnector.write_with_ack_future([PublicMessage(data=b"full", seqno=4)])

            metrics.record_sending_messages.assert_called_once_with(3)
            metrics.record_sending_bytes.assert_called_once_with(11)
            metrics.capture_message_accepted_at.assert_called_once_with()
            assert metrics.record_message_processing_duration.call_count == 3

            write_ack = StreamWriteMessage.WriteResponse.WriteAck
            reconnected_writer.from_server.put_nowait(
                StreamWriteMessage.WriteResponse(
                    partition_id=1,
                    acks=[
                        write_ack(seq_no=1, message_write_status=write_ack.StatusWritten(offset=1)),
                        write_ack(
                            seq_no=2,
                            message_write_status=write_ack.StatusSkipped(
                                reason=write_ack.StatusSkipped.Reason.ALREADY_WRITTEN
                            ),
                        ),
                        write_ack(seq_no=3, message_write_status=write_ack.StatusWrittenInTx()),
                    ],
                    write_statistics=default_write_statistic,
                )
            )
            await asyncio.gather(*futures)

            assert metrics.record_written_messages.call_args_list == [mock.call(1)] * 3
            assert metrics.record_message_ack_duration.call_args_list == [mock.call(40.0)] * 3
            assert metrics.complete_pending_message.call_args_list == [mock.call(20.0)] * 3
            assert reconnector._buffer.bytes == 0
        finally:
            await reconnector.close(flush=False)
        metrics.record_session_error.assert_called_once_with(retry_error, True)
        metrics.clear_pending_messages.assert_called_once_with()
        metrics.close.assert_called_once_with()

    async def test_ack_ignores_cancelled_result_future(
        self,
        reconnector: WriterAsyncIOReconnector,
        get_stream_writer,
    ):
        metrics = mock.Mock()
        metrics.is_instrumented = True
        metrics.capture_message_accepted_at.return_value = 10.0
        metrics.capture_message_first_sent_at.return_value = 20.0
        reconnector._metrics = metrics
        stream_writer = get_stream_writer()

        futures = await reconnector.write_with_ack_future([PublicMessage(data=b"data", seqno=1)])
        await stream_writer.from_client.get()
        futures[0].cancel()
        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))

        await wait_condition(lambda: not reconnector._messages)

        assert futures[0].cancelled()
        metrics.record_message_ack_duration.assert_called_once_with(20.0)
        metrics.complete_pending_message.assert_called_once_with(10.0)
        metrics.record_written_messages.assert_called_once_with(1)
        await reconnector.close(flush=False)

    async def test_disabled_metrics_skip_write_send_and_ack_instrumentation(
        self,
        default_driver,
        default_settings,
        get_stream_writer,
        monkeypatch,
    ):
        metrics = mock.Mock()
        metrics.is_instrumented = False
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.create_topic_writer_metrics",
            mock.Mock(return_value=metrics),
        )
        reconnector = WriterAsyncIOReconnector(default_driver, default_settings)
        stream_writer = get_stream_writer()
        try:
            futures = await reconnector.write_with_ack_future([PublicMessage(data=b"x" * 100, seqno=1)])
            sent_messages = await stream_writer.from_client.get()

            assert sent_messages[0]._accepted_at is None
            assert sent_messages[0]._first_sent_at is None
            metrics.capture_message_accepted_at.assert_not_called()
            metrics.add_pending_messages.assert_not_called()
            metrics.record_sending_messages.assert_not_called()
            metrics.record_sending_bytes.assert_not_called()
            metrics.record_message_processing_duration.assert_not_called()
            metrics.capture_message_first_sent_at.assert_not_called()

            stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
            await asyncio.gather(*futures)

            metrics.record_message_ack_duration.assert_not_called()
            metrics.complete_pending_message.assert_not_called()
            metrics.record_written_messages.assert_not_called()
        finally:
            await reconnector.close(flush=False)

    async def test_existing_writer_follows_metrics_provider_lifecycle(
        self,
        default_driver,
        default_settings,
        get_stream_writer,
    ):
        from ydb.observability import disable_metrics, enable_metrics
        from ydb.observability.metrics import (
            _NOOP_TOPIC_WRITER_METRICS,
            TOPIC_WRITER_SENDING_BYTES,
            TOPIC_WRITER_SENDING_MESSAGES,
            TOPIC_WRITER_WRITTEN_MESSAGES,
        )

        class RecordingProvider:
            def __init__(self):
                self.adds = []
                self.records = []
                self.gauges = {}

            def add(self, name, value, attributes=None):
                self.adds.append((name, value, attributes))

            def record(self, name, value, attributes=None):
                self.records.append((name, value, attributes))

            def observe_gauge(self, name, callback):
                self.gauges[name] = callback

        disable_metrics()
        provider = RecordingProvider()
        settings = copy.copy(default_settings)
        settings.writer_name = "dynamic-writer"
        settings.max_buffer_messages = 2
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        stream_writer = get_stream_writer()
        try:
            assert reconnector._metrics is not _NOOP_TOPIC_WRITER_METRICS
            assert not reconnector._metrics.is_instrumented
            disabled_before = await reconnector.write_with_ack_future([PublicMessage(data=b"off", seqno=1)])
            sent_before = await stream_writer.from_client.get()
            assert sent_before[0]._accepted_at is None
            assert sent_before[0]._first_sent_at is None
            enable_metrics(provider)
            observe_buffer = provider.gauges["ydb.topic.writer.buffer.used.bytes"]
            assert observe_buffer()[0][0] == internal_message_size_bytes(sent_before[0])
            disable_metrics()
            enable_metrics(provider)
            assert provider.gauges["ydb.topic.writer.buffer.used.bytes"]()[0][0] == internal_message_size_bytes(
                sent_before[0]
            )
            disable_metrics()
            stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
            await asyncio.gather(*disabled_before)
            assert provider.adds == []

            enable_metrics(provider)
            assert reconnector._metrics.is_instrumented
            enabled = await reconnector.write_with_ack_future([PublicMessage(data=b"on", seqno=2)])
            sent_enabled = await stream_writer.from_client.get()
            assert sent_enabled[0]._accepted_at[0] is provider
            assert sent_enabled[0]._first_sent_at[0] is provider
            stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
            await asyncio.gather(*enabled)
            assert [(name, value) for name, value, _ in provider.adds] == [
                (TOPIC_WRITER_SENDING_MESSAGES, 1),
                (TOPIC_WRITER_SENDING_BYTES, 2),
                (TOPIC_WRITER_WRITTEN_MESSAGES, 1),
            ]

            disable_metrics()
            assert not reconnector._metrics.is_instrumented
            disabled_after = await reconnector.write_with_ack_future([PublicMessage(data=b"off", seqno=3)])
            sent_after = await stream_writer.from_client.get()
            assert sent_after[0]._accepted_at is None
            assert sent_after[0]._first_sent_at is None
            stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=3))
            await asyncio.gather(*disabled_after)
            assert len(provider.adds) == 3
        finally:
            disable_metrics()
            await reconnector.close(flush=False)

    async def test_writer_name_is_reserved_until_reconnector_closes(
        self,
        default_driver,
        default_settings,
    ):
        from ydb.observability import disable_metrics

        disable_metrics()
        settings = copy.copy(default_settings)
        settings.writer_name = "shared-writer"
        first = WriterAsyncIOReconnector(default_driver, settings)
        try:
            with pytest.raises(ValueError, match="writer_name must be unique among active topic writers"):
                WriterAsyncIOReconnector(default_driver, settings)
        finally:
            await first.close(flush=False)

        replacement = WriterAsyncIOReconnector(default_driver, settings)
        await replacement.close(flush=False)

    async def test_buffer_full_timeout_raises(self, default_driver, get_stream_writer, monkeypatch):
        # Soft limit: blocking starts when buffer >= limit.
        # First message is 10 bytes data + 64 overhead = 74 bytes; set limit=74 so the
        # second write finds buffer already at the limit and must wait.
        metrics = mock.Mock()
        metrics.capture_buffer_wait_started_at.return_value = 10.0
        metrics.capture_message_accepted_at.return_value = 20.0
        metrics_factory = mock.Mock(return_value=metrics)
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.create_topic_writer_metrics",
            metrics_factory,
        )
        settings = WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.RAW,
                max_buffer_size_bytes=74,
                buffer_wait_timeout_sec=0.1,
            )
        )
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        metrics_factory.assert_called_once_with(
            default_driver,
            "/local/topic",
            None,
            buffer=reconnector._buffer,
        )
        stream_writer = get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(data=b"x" * 10, seqno=1)])
        await stream_writer.from_client.get()
        assert reconnector._buffer.bytes == 74
        metrics.capture_buffer_wait_started_at.assert_not_called()
        metrics.capture_message_accepted_at.assert_called_once_with()
        metrics.record_message_processing_duration.assert_not_called()

        # buffer == limit (74) → second write blocks and times out
        with pytest.raises(TopicWriterBufferFullError, match="buffer full"):
            await reconnector.write_with_ack_future([PublicMessage(data=b"y" * 10, seqno=2)])
        assert reconnector._buffer.bytes == 74
        metrics.capture_buffer_wait_started_at.assert_called_once_with()
        metrics.record_buffer_wait_duration.assert_not_called()
        metrics.capture_message_accepted_at.assert_called_once_with()
        metrics.record_message_processing_duration.assert_not_called()

        await reconnector.close(flush=False)
        metrics.close.assert_called_once_with()

    async def test_buffer_freed_by_ack_allows_next_write(self, default_driver, get_stream_writer, monkeypatch):
        # limit=74 matches one message (10 data + 64 overhead); second write blocks
        # until the first is acked and buffer drops to 0 < 74.
        metrics = mock.Mock()
        metrics.capture_buffer_wait_started_at.return_value = 10.0
        metrics.capture_message_accepted_at.return_value = 20.0
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.create_topic_writer_metrics",
            mock.Mock(return_value=metrics),
        )
        settings = WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.RAW,
                max_buffer_size_bytes=74,
                buffer_wait_timeout_sec=5.0,
            )
        )
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        stream_writer = get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(data=b"x" * 10, seqno=1)])
        await stream_writer.from_client.get()
        metrics.capture_buffer_wait_started_at.assert_not_called()
        metrics.capture_message_accepted_at.assert_called_once_with()
        metrics.record_message_processing_duration.assert_not_called()

        second_write = asyncio.create_task(
            reconnector.write_with_ack_future(
                [
                    PublicMessage(data=b"y" * 10, seqno=2),
                    PublicMessage(data=b"z" * 10, seqno=3),
                ]
            )
        )
        await asyncio.sleep(0)
        assert not second_write.done()
        metrics.capture_buffer_wait_started_at.assert_called_once_with()
        metrics.record_buffer_wait_duration.assert_not_called()
        metrics.capture_message_accepted_at.assert_called_once_with()

        # Ack the first message to free buffer space; the completed wait is reported once.
        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
        await asyncio.wait_for(second_write, 1)
        metrics.record_buffer_wait_duration.assert_called_once_with(10.0)
        sent_batch = await asyncio.wait_for(stream_writer.from_client.get(), 1)
        assert [message.seq_no for message in sent_batch] == [2, 3]
        assert metrics.capture_message_accepted_at.call_count == 2
        metrics.record_message_processing_duration.assert_not_called()

        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=3))
        await reconnector.close(flush=True)

    async def test_concurrent_writers_only_one_proceeds_after_ack(
        self,
        default_driver,
        get_stream_writer,
        monkeypatch,
    ):
        # Soft-limit semantics: blocking starts when buffer >= limit.
        # limit=74 (one message: 10 data + 64 overhead).
        # msg1 fills buffer to 74 >= 74 → tasks 2 and 3 both block.
        # Ack msg1 → buffer=0 < 74 → event fires, both tasks wake up.
        # First task to run adds 94 bytes (30+64) → buffer=94 >= 74.
        # Second task checks again and finds buffer still at limit → stays blocked.
        metrics = mock.Mock()
        metrics.capture_buffer_wait_started_at.side_effect = [10.0, 20.0]
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.create_topic_writer_metrics",
            mock.Mock(return_value=metrics),
        )
        settings = WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.RAW,
                max_buffer_size_bytes=74,
                buffer_wait_timeout_sec=5.0,
            )
        )
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        stream_writer = get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(data=b"x" * 10, seqno=1)])
        await stream_writer.from_client.get()

        task2 = asyncio.create_task(reconnector.write_with_ack_future([PublicMessage(data=b"y" * 30, seqno=2)]))
        task3 = asyncio.create_task(reconnector.write_with_ack_future([PublicMessage(data=b"z" * 30, seqno=3)]))

        # Let both tasks start and reach their buffer-wait await point
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not task2.done()
        assert not task3.done()
        assert metrics.capture_buffer_wait_started_at.call_count == 2
        metrics.record_buffer_wait_duration.assert_not_called()

        # Ack msg1: buffer drops 74 → 0 < 74; one task proceeds and fills buffer again
        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))

        done, pending = await asyncio.wait([task2, task3], timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
        assert len(done) == 1, "exactly one write should proceed after ack"
        assert len(pending) == 1, "other write should still be waiting for buffer space"
        assert not next(iter(pending)).done()
        assert metrics.capture_buffer_wait_started_at.call_count == 2
        assert metrics.record_buffer_wait_duration.call_count == 1
        assert metrics.record_buffer_wait_duration.call_args in (mock.call(10.0), mock.call(20.0))

        pending_task = next(iter(pending))
        pending_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending_task
        assert metrics.record_buffer_wait_duration.call_count == 1
        await reconnector.close(flush=False)

    async def test_buffer_messages_limit_raises_on_timeout(self, default_driver, get_stream_writer):
        settings = WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.RAW,
                max_buffer_messages=1,
                buffer_wait_timeout_sec=0.1,
            )
        )
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(data=b"x", seqno=1)])

        with pytest.raises(TopicWriterBufferFullError, match="buffer full"):
            await reconnector.write_with_ack_future([PublicMessage(data=b"y", seqno=2)])

        await reconnector.close(flush=False)

    async def test_buffer_messages_limit_freed_by_ack(self, default_driver, get_stream_writer):
        settings = WriterSettings(
            PublicWriterSettings(
                topic="/local/topic",
                producer_id="test-producer",
                auto_seqno=False,
                auto_created_at=False,
                codec=PublicCodec.RAW,
                max_buffer_messages=1,
                buffer_wait_timeout_sec=5.0,
            )
        )
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        stream_writer = get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(data=b"x", seqno=1)])
        await stream_writer.from_client.get()

        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))

        await reconnector.write_with_ack_future([PublicMessage(data=b"y", seqno=2)])

        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
        await reconnector.close(flush=True)

    async def test_auto_seq_no(self, default_driver, default_settings, get_stream_writer):
        last_seq_no = 100
        with mock.patch.object(TestWriterAsyncIOReconnector, "init_last_seqno", last_seq_no):
            settings = copy.deepcopy(default_settings)
            settings.auto_seqno = True

            reconnector = WriterAsyncIOReconnector(default_driver, settings)

            await reconnector.write_with_ack_future([PublicMessage(data="123")])
            await reconnector.write_with_ack_future([PublicMessage(data="456")])

            stream_writer = get_stream_writer()

            sent = await stream_writer.from_client.get()
            assert [
                InternalMessage(PublicMessage(seqno=last_seq_no + 1, data="123")),
                InternalMessage(PublicMessage(seqno=last_seq_no + 2, data="456")),
            ] == sent

        with pytest.raises(TopicWriterError):
            await reconnector.write_with_ack_future([PublicMessage(seqno=last_seq_no + 3, data="123")])

        await reconnector.close(flush=False)

    async def test_write_multiple_messages_batched_into_single_send(
        self, reconnector: WriterAsyncIOReconnector, get_stream_writer
    ):
        stream_writer = get_stream_writer()
        messages = [
            PublicMessage(data="msg1", seqno=1),
            PublicMessage(data="msg2", seqno=2),
            PublicMessage(data="msg3", seqno=3),
        ]
        await reconnector.write_with_ack_future(messages)

        sent = await asyncio.wait_for(stream_writer.from_client.get(), 1)
        assert sent == [InternalMessage(m) for m in messages]
        assert stream_writer.from_client.empty()

        await reconnector.close(flush=False)

    async def test_buffered_messages_on_reconnect_sent_as_single_batch(
        self,
        reconnector: WriterAsyncIOReconnector,
        get_stream_writer,
    ):
        stream_writer = get_stream_writer()
        messages = [
            PublicMessage(data="msg1", seqno=1),
            PublicMessage(data="msg2", seqno=2),
            PublicMessage(data="msg3", seqno=3),
        ]
        await reconnector.write_with_ack_future(messages)

        sent = await asyncio.wait_for(stream_writer.from_client.get(), 5)
        assert len(sent) == 3

        # ack first message, then trigger retriable error
        stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
        stream_writer.from_server.put_nowait(issues.Overloaded("test"))

        second_writer = get_stream_writer()
        # backoff after Overloaded can sleep up to 1s, so allow generous timeout
        resent = await asyncio.wait_for(second_writer.from_client.get(), 5)

        # msg2 and msg3 must arrive as a single batch, not two separate sends
        assert resent == [InternalMessage(messages[1]), InternalMessage(messages[2])]
        assert second_writer.from_client.empty()

        second_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=2))
        second_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=3))
        await reconnector.close(flush=True)

    async def test_deny_double_seqno(self, reconnector: WriterAsyncIOReconnector, get_stream_writer):
        writer = get_stream_writer()

        await reconnector.write_with_ack_future([PublicMessage(seqno=10, data="123")])
        writer.from_server.put_nowait(self.make_default_ack_message(seq_no=10))

        with pytest.raises(TopicWriterError):
            await reconnector.write_with_ack_future([PublicMessage(seqno=9, data="123")])

        with pytest.raises(TopicWriterError):
            await reconnector.write_with_ack_future([PublicMessage(seqno=10, data="123")])

        await reconnector.write_with_ack_future([PublicMessage(seqno=11, data="123")])
        writer.from_server.put_nowait(self.make_default_ack_message(seq_no=11))

        await reconnector.close(flush=True)

    @freezegun.freeze_time("2022-01-13 20:50:00", tz_offset=0)
    async def test_auto_created_at(self, default_driver, default_settings, get_stream_writer):
        now = datetime.datetime.now(datetime.timezone.utc)

        settings = copy.deepcopy(default_settings)
        settings.auto_created_at = True
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        await reconnector.write_with_ack_future([PublicMessage(seqno=4, data="123")])

        stream_writer = get_stream_writer()
        sent = await stream_writer.from_client.get()

        assert [InternalMessage(PublicMessage(seqno=4, data="123", created_at=now))] == sent
        await reconnector.close(flush=False)

    @pytest.mark.parametrize(
        "codec,write_datas,expected_codecs,expected_datas,expected_compression_calls",
        [
            (
                PublicCodec.RAW,
                [b"123"],
                [PublicCodec.RAW],
                [b"123"],
                0,
            ),
            (
                PublicCodec.GZIP,
                [b"123"],
                [PublicCodec.GZIP],
                [gzip.compress(b"123", mtime=time_for_mocks)],
                1,
            ),
            (
                None,
                [b"123", b"456", b"789", b"0" * 1000],
                [PublicCodec.RAW, PublicCodec.GZIP, PublicCodec.RAW, PublicCodec.RAW],
                [
                    b"123",
                    gzip.compress(b"456", mtime=time_for_mocks),
                    b"789",
                    b"0" * 1000,
                ],
                1,
            ),
            (
                None,
                [b"123", b"456", b"789" * 1000, b"0"],
                [PublicCodec.RAW, PublicCodec.GZIP, PublicCodec.GZIP, PublicCodec.GZIP],
                [
                    b"123",
                    gzip.compress(b"456", mtime=time_for_mocks),
                    gzip.compress(b"789" * 1000, mtime=time_for_mocks),
                    gzip.compress(b"0", mtime=time_for_mocks),
                ],
                3,
            ),
        ],
    )
    async def test_select_codecs(
        self,
        default_driver: aio.Driver,
        default_settings: WriterSettings,
        monkeypatch,
        write_datas: list[bytes | None],
        codec: PublicCodec | None,
        expected_codecs: list[PublicCodec],
        expected_datas: list[bytes],
        expected_compression_calls: int,
    ):
        assert len(write_datas) == len(expected_datas)
        assert len(expected_codecs) == len(expected_datas)

        settings = copy.copy(default_settings)
        settings.codec = codec
        settings.auto_seqno = True
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        metrics = mock.Mock()
        metrics.capture_compression_provider.return_value = mock.sentinel.provider
        reconnector._metrics = metrics

        added_messages = asyncio.Queue()  # type: asyncio.Queue[List[InternalMessage]]

        def add_messages(_self, messages: list[InternalMessage]):
            added_messages.put_nowait(messages)

        monkeypatch.setattr(WriterAsyncIOReconnector, "_add_messages_to_send_queue", add_messages)
        monkeypatch.setattr("time.time", lambda: TestWriterAsyncIOReconnector.time_for_mocks)

        for i in range(len(expected_datas)):
            await reconnector.write_with_ack_future([PublicMessage(data=write_datas[i])])
            mess = await asyncio.wait_for(added_messages.get(), timeout=600)
            mess = mess[0]

            assert mess.codec == expected_codecs[i]
            if expected_codecs[i] == PublicCodec.GZIP:
                # The gzip header embeds an mtime that differs across Python
                # versions (3.14 defaults it to 0 regardless of time.time), so
                # compare the decompressed payload instead of the raw bytes.
                assert gzip.decompress(mess.get_data_bytes()) == gzip.decompress(expected_datas[i])
            else:
                assert mess.get_data_bytes() == expected_datas[i]

        assert metrics.capture_compression_provider.call_count == expected_compression_calls
        assert metrics.record_compression_duration_value.call_count == expected_compression_calls
        for call in metrics.record_compression_duration_value.call_args_list:
            provider, duration, codec_name, error = call.args
            assert provider is mock.sentinel.provider
            assert duration >= 0
            assert codec_name == "gzip"
            assert error is None

        await reconnector.close(flush=False)

    @pytest.mark.parametrize(
        "codec,data",
        [
            (
                PublicCodec.RAW,
                [b"123", b"456", b"789", b"0"],
            ),
            (
                PublicCodec.GZIP,
                [b"123", b"456", b"789", b"0"],
            ),
        ],
    )
    async def test_encode_data_inplace(
        self,
        reconnector: WriterAsyncIOReconnector,
        codec: PublicCodec,
        data: list[bytes],
    ):
        f = reconnector._codec_functions[codec]
        expected_datas = [f(item) for item in data]

        messages = [InternalMessage(PublicMessage(item)) for item in data]
        await reconnector._encode_data_inplace(codec, messages)

        for index, mess in enumerate(messages):
            assert mess.codec == codec
            assert mess.get_data_bytes() == expected_datas[index]

        await reconnector.close(flush=True)

    @pytest.mark.parametrize("instrumented", [False, True])
    async def test_encode_data_inplace_with_process_pool(
        self,
        reconnector: WriterAsyncIOReconnector,
        instrumented: bool,
    ):
        metrics = mock.Mock()
        metrics.is_instrumented = instrumented
        metrics.capture_compression_provider.return_value = mock.sentinel.provider
        reconnector._metrics = metrics
        messages = [InternalMessage(PublicMessage(b"x" * 100))]

        with ProcessPoolExecutor(max_workers=1) as executor:
            reconnector._encode_executor = executor
            await asyncio.wait_for(reconnector._encode_data_inplace(PublicCodec.GZIP, messages), 30)

        assert gzip.decompress(messages[0].get_data_bytes()) == b"x" * 100
        if instrumented:
            metrics.capture_compression_provider.assert_called_once_with()
            metrics.record_compression_duration_value.assert_called_once()
            provider, duration, codec_name, error = metrics.record_compression_duration_value.call_args.args
            assert provider is mock.sentinel.provider
            assert duration >= 0
            assert codec_name == "gzip"
            assert error is None
        else:
            metrics.capture_compression_provider.assert_not_called()
            metrics.record_compression_duration_value.assert_not_called()

        await reconnector.close(flush=True)

    @pytest.mark.parametrize("instrumented", [False, True])
    async def test_encoding_failure_cancels_other_executor_waiters(
        self,
        reconnector: WriterAsyncIOReconnector,
        monkeypatch,
        instrumented,
    ):
        slow_started = threading.Event()
        release_slow = threading.Event()
        problem = ValueError("encode failed")

        def encoder(data: bytes) -> bytes:
            if data == b"slow":
                slow_started.set()
                release_slow.wait(10)
                return data
            assert slow_started.wait(5)
            raise problem

        metrics = mock.Mock()
        metrics.is_instrumented = instrumented
        metrics.capture_compression_provider.return_value = mock.sentinel.provider
        reconnector._metrics = metrics
        reconnector._codec_functions[PublicCodec.GZIP] = encoder
        messages = [
            InternalMessage(PublicMessage(b"slow")),
            InternalMessage(PublicMessage(b"fail")),
        ]
        loop = asyncio.get_running_loop()
        original_run_in_executor = loop.run_in_executor
        encode_waiters = []

        def run_in_executor(*args, **kwargs):
            waiter = original_run_in_executor(*args, **kwargs)
            encode_waiters.append(waiter)
            return waiter

        monkeypatch.setattr(loop, "run_in_executor", run_in_executor)

        with ThreadPoolExecutor(max_workers=2) as executor:
            reconnector._encode_executor = executor
            try:
                with pytest.raises(ValueError, match="encode failed") as error_info:
                    await asyncio.wait_for(
                        reconnector._encode_data_inplace(PublicCodec.GZIP, messages),
                        5,
                    )
                assert error_info.value is problem
                assert not release_slow.is_set()
                assert len(encode_waiters) == 2
                assert encode_waiters[0].cancelled()
            finally:
                release_slow.set()

        await asyncio.sleep(0)
        if instrumented:
            metrics.record_compression_duration_value.assert_called_once_with(
                mock.sentinel.provider,
                mock.ANY,
                "gzip",
                problem,
            )
        else:
            metrics.capture_compression_provider.assert_not_called()
            metrics.record_compression_duration_value.assert_not_called()
        await reconnector.close(flush=False)

    async def test_process_pool_encoding_error_preserves_remote_traceback(
        self,
        reconnector: WriterAsyncIOReconnector,
    ):
        metrics = mock.Mock()
        metrics.is_instrumented = True
        metrics.capture_compression_provider.return_value = mock.sentinel.provider
        reconnector._metrics = metrics
        reconnector._codec_functions[PublicCodec.GZIP] = _raise_process_pool_encoding_error
        messages = [InternalMessage(PublicMessage(b"data"))]

        with ProcessPoolExecutor(max_workers=1) as executor:
            reconnector._encode_executor = executor
            with pytest.raises(ValueError, match="process pool encoding failed") as error_info:
                await asyncio.wait_for(
                    reconnector._encode_data_inplace(PublicCodec.GZIP, messages),
                    30,
                )

        timed_error = error_info.value.__cause__
        assert isinstance(timed_error, _TimedEncoderError)
        assert timed_error.__cause__ is not None
        assert type(timed_error.__cause__).__name__ == "_RemoteTraceback"
        metrics.record_compression_duration_value.assert_called_once_with(
            mock.sentinel.provider,
            mock.ANY,
            "gzip",
            error_info.value,
        )
        await reconnector.close(flush=False)

    async def test_disabled_metrics_public_write_with_process_pool(
        self,
        default_driver,
        get_stream_writer,
    ):
        from ydb.observability import disable_metrics
        from ydb.observability.metrics import _NOOP_TOPIC_WRITER_METRICS

        disable_metrics()
        with ProcessPoolExecutor(max_workers=1) as executor:
            settings = WriterSettings(
                PublicWriterSettings(
                    topic="/local/topic",
                    producer_id="test-producer",
                    auto_seqno=False,
                    auto_created_at=False,
                    codec=PublicCodec.GZIP,
                    encoder_executor=executor,
                    writer_name="process-pool-writer",
                )
            )
            reconnector = WriterAsyncIOReconnector(default_driver, settings)
            stream_writer = get_stream_writer()
            try:
                assert reconnector._metrics is not _NOOP_TOPIC_WRITER_METRICS
                assert not reconnector._metrics.is_instrumented
                futures = await reconnector.write_with_ack_future([PublicMessage(data=b"x" * 100, seqno=1)])
                sent_messages = await asyncio.wait_for(stream_writer.from_client.get(), 30)
                assert gzip.decompress(sent_messages[0].get_data_bytes()) == b"x" * 100
                assert sent_messages[0]._accepted_at is None
                assert sent_messages[0]._first_sent_at is None

                stream_writer.from_server.put_nowait(self.make_default_ack_message(seq_no=1))
                await asyncio.wait_for(asyncio.gather(*futures), 1)
            finally:
                await reconnector.close(flush=False)

    async def test_auto_codec_probe_with_process_pool_is_not_instrumented(
        self,
        reconnector: WriterAsyncIOReconnector,
    ):
        metrics = mock.Mock()
        metrics.is_instrumented = True
        reconnector._metrics = metrics
        reconnector._get_available_codecs = mock.AsyncMock(return_value=[PublicCodec.RAW, PublicCodec.GZIP])
        messages = [InternalMessage(PublicMessage(b"x" * 1000))]

        with ProcessPoolExecutor(max_workers=1) as executor:
            reconnector._encode_executor = executor
            codec = await asyncio.wait_for(
                reconnector._codec_selector_by_check_compress(messages),
                30,
            )

        assert codec == PublicCodec.GZIP
        metrics.capture_compression_provider.assert_not_called()
        metrics.record_compression_duration_value.assert_not_called()
        await reconnector.close(flush=False)

    async def test_message_processing_metrics_encode_failure(self, default_driver, default_settings, monkeypatch):
        metrics = mock.Mock()
        metrics.capture_message_accepted_at.return_value = 10.0
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.create_topic_writer_metrics",
            mock.Mock(return_value=metrics),
        )
        settings = copy.copy(default_settings)
        settings.codec = PublicCodec.GZIP
        reconnector = WriterAsyncIOReconnector(default_driver, settings)
        problem = ValueError("encode failed")
        monkeypatch.setattr(reconnector, "_encode_data_inplace", mock.AsyncMock(side_effect=problem))

        futures = await reconnector.write_with_ack_future(
            [
                PublicMessage(data=b"one", seqno=1),
                PublicMessage(data=b"two", seqno=2),
            ]
        )
        assert await asyncio.wait_for(reconnector.wait_stop(), 1) is problem
        metrics.add_pending_messages.assert_called_once_with(10.0, 2)
        metrics.record_message_ack_duration.assert_not_called()
        metrics.clear_pending_messages.assert_called_once_with()
        assert metrics.record_message_processing_duration.call_args_list == [
            mock.call(10.0, "gzip", problem),
            mock.call(10.0, "gzip", problem),
        ]
        for future in futures:
            with pytest.raises(ValueError, match="encode failed"):
                await future

        with pytest.raises(ValueError, match="encode failed"):
            await reconnector.close(flush=False)
        metrics.close.assert_called_once_with()

    async def test_custom_encoder(self, default_driver, default_settings, get_stream_writer):
        codec = 10001

        settings = copy.copy(default_settings)
        settings.encoders = {codec: lambda x: bytes(reversed(x))}
        settings.codec = codec
        reconnector = WriterAsyncIOReconnector(default_driver, settings)

        now = datetime.datetime.now(datetime.timezone.utc)
        seqno = self.init_last_seqno + 1

        await reconnector.write_with_ack_future([PublicMessage(data=b"123", seqno=seqno, created_at=now)])

        stream_writer = get_stream_writer()
        sent_messages = await wait_for_fast(stream_writer.from_client.get())

        expected_mess = InternalMessage(PublicMessage(data=b"321", seqno=seqno, created_at=now))
        expected_mess.codec = codec

        assert sent_messages == [expected_mess]

        await reconnector.close(flush=False)


@pytest.mark.asyncio
class TestWriterAsyncIO:
    class ReconnectorMock:
        lock: asyncio.Lock
        messages: list[InternalMessage]
        futures: list[asyncio.Future]
        messages_writted: asyncio.Event

        def __init__(self):
            self.lock = asyncio.Lock()
            self.messages = []
            self.futures = []
            self.messages_writted = asyncio.Event()
            self.close_calls = []

        async def write_with_ack_future(self, messages: list[InternalMessage]):
            async with self.lock:
                futures = [asyncio.Future() for _ in messages]
                self.messages.extend(messages)
                self.futures.extend(futures)
                self.messages_writted.set()
                return futures

        async def close(self, flush: bool):
            self.close_calls.append(flush)

    @pytest.fixture
    def default_settings(self) -> PublicWriterSettings:
        return PublicWriterSettings(
            topic="/local/topic",
            producer_id="producer-id",
        )

    @pytest.fixture(autouse=True)
    def mock_reconnector_init(self, monkeypatch, reconnector):
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.WriterAsyncIOReconnector", mock.Mock(return_value=reconnector)
        )

    @pytest.fixture
    def reconnector(self, monkeypatch) -> TestWriterAsyncIO.ReconnectorMock:
        return TestWriterAsyncIO.ReconnectorMock()

    @pytest.fixture
    async def writer(self, default_driver, default_settings):
        return WriterAsyncIO(default_driver, default_settings)

    async def test_write(self, writer: WriterAsyncIO, reconnector):
        m = PublicMessage(seqno=1, data="123")
        res = await writer.write(m)
        assert res is None

        assert reconnector.messages == [m]

    @pytest.mark.parametrize("key", ["account-42", ""])
    async def test_single_writer_rejects_key_before_enqueuing_batch(self, writer, reconnector, key):
        with pytest.raises(TopicWriterError, match="partition key requires a multiwriter"):
            await writer.write([b"first", PublicMessage(b"second", key=key)])
        assert not reconnector.messages
        await writer.write(b"unkeyed")
        assert [message.data for message in reconnector.messages] == [b"unkeyed"]
        await writer.close(flush=False)

    async def test_repeated_close_delegates_to_reconnector(self, writer: WriterAsyncIO, reconnector):
        await writer.close(flush=True)
        await writer.close(flush=False)

        assert reconnector.close_calls == [True, False]

    async def test_cancelled_close_preserves_cancellation_when_cleanup_fails(self, writer, reconnector):
        cancelled = asyncio.CancelledError()
        reconnector.close = mock.AsyncMock(side_effect=[cancelled, RuntimeError("cleanup failed")])
        reconnector._stop = mock.Mock()

        with pytest.raises(asyncio.CancelledError) as raised:
            await writer.close()

        assert raised.value is cancelled
        assert reconnector.close.await_args_list == [mock.call(True), mock.call(flush=False)]
        reconnector._stop.assert_called_once()
        assert isinstance(reconnector._stop.call_args.args[0], TopicWriterStopped)

    async def test_operations_after_close_raise_closed_error(self, writer: WriterAsyncIO, reconnector):
        await writer.close(flush=False)

        with pytest.raises(TopicWriterClosedError):
            await writer.write(PublicMessage(seqno=1, data="123"))
        with pytest.raises(TopicWriterClosedError):
            await writer.flush()
        with pytest.raises(TopicWriterClosedError):
            await writer.wait_init()

        assert reconnector.messages == []

    async def test_write_with_futures(self, writer: WriterAsyncIO, reconnector):
        m = PublicMessage(seqno=1, data="123")
        res = await writer.write_with_ack_future(m)

        assert reconnector.messages == [m]
        assert asyncio.isfuture(res)

    async def test_write_with_ack(self, writer: WriterAsyncIO, reconnector):
        reconnector.messages_writted.clear()

        async def ack_first_message():
            await reconnector.messages_writted.wait()
            async with reconnector.lock:
                reconnector.futures[0].set_result(PublicWriteResult.Written(offset=1))

        first_ack = asyncio.create_task(ack_first_message())

        m = PublicMessage(seqno=1, data="123")
        res = await writer.write_with_ack(m)
        await first_ack

        assert res == PublicWriteResult.Written(offset=1)

        reconnector.messages_writted.clear()
        async with reconnector.lock:
            reconnector.messages.clear()
            reconnector.futures.clear()

        async def ack_next_messages():
            await reconnector.messages_writted.wait()
            async with reconnector.lock:
                reconnector.futures[0].set_result(PublicWriteResult.Written(offset=2))
                reconnector.futures[1].set_result(PublicWriteResult.Skipped())

        next_acks = asyncio.create_task(ack_next_messages())

        res = await writer.write_with_ack([PublicMessage(seqno=2, data="123"), PublicMessage(seqno=3, data="123")])
        await next_acks
        assert res == [PublicWriteResult.Written(offset=2), PublicWriteResult.Skipped()]


_STREAM_WRITE_METHOD = "/Ydb.Topic.V1.TopicService/StreamWrite"


# The exact code object the leaked gRPC consumption thread blocks in. Matching the code
# object (instead of a module filename) avoids false positives from same-named modules in
# other dependencies and survives file renames / refactors.
_CONSUMER_NEXT_CODE = AsyncQueueToSyncIteratorAsyncIO.__next__.__code__


def _count_stranded_consumer_threads() -> int:
    """Number of threads parked in AsyncQueueToSyncIteratorAsyncIO.__next__ (the leak)."""
    count = 0
    for frame in sys._current_frames().values():
        f: typing.Any | None = frame
        while f is not None:
            if f.f_code is _CONSUMER_NEXT_CODE:
                count += 1
                break
            f = f.f_back
    return count


class _AbortingStreamServer:
    """In-process gRPC server that accepts StreamWrite then immediately drops the stream."""

    def __init__(self):
        def handler(request_iterator, context):
            try:
                next(request_iterator)  # consume the client's init request
            except Exception:  # noqa: S110 - Abort the stream even if the request was cancelled.
                pass
            context.abort(grpc.StatusCode.UNAVAILABLE, "simulated node down")

        rpc = grpc.stream_stream_rpc_method_handler(
            handler,
            request_deserializer=lambda b: b,
            response_serializer=lambda b: b,
        )

        class _Generic(grpc.GenericRpcHandler):
            def service(self, details):
                return rpc if details.method == _STREAM_WRITE_METHOD else None

        self._server = grpc.server(ThreadPoolExecutor(max_workers=4))
        self.port = self._server.add_insecure_port("127.0.0.1:0")
        self._server.add_generic_rpc_handlers((_Generic(),))
        self._server.start()

    def stop(self):
        self._server.stop(grace=1).wait(timeout=10)


class _FakeSyncDriver:
    """Minimal stand-in for ydb.Driver's call interface used by _start_sync_driver."""

    _credentials = None
    _driver_config = DriverConfig("localhost:2136", "/local")

    def __init__(self, channel: grpc.Channel):
        self._channel = channel

    def __call__(self, request_iterator, stub, method, executor=None, settings=None, **kwargs):
        multicallable = self._channel.stream_stream(
            _STREAM_WRITE_METHOD,
            request_serializer=lambda m: m.SerializeToString(),
            response_deserializer=lambda b: b,
        )
        return multicallable(request_iterator)


@pytest.mark.asyncio
async def test_writer_create_failure_does_not_leak_grpc_thread():
    """Regression: a failed WriterAsyncIOStream.create() must not strand a gRPC consumer thread.

    Uses a real in-process gRPC stream so the consumption thread is actually spawned;
    mocked-create tests cannot catch this leak.
    """
    server = _AbortingStreamServer()
    channel = grpc.insecure_channel(f"127.0.0.1:{server.port}")
    driver = _FakeSyncDriver(channel)
    init = WriterSettings(PublicWriterSettings("/local/topic", "producer-id")).create_init_request()

    try:
        baseline = _count_stranded_consumer_threads()
        attempts = 10
        for _ in range(attempts):
            with pytest.raises(issues.Error):
                await WriterAsyncIOStream.create(driver, init)  # type: ignore[arg-type]

        # Give closed streams a moment to let their consumption threads exit, then assert
        # the count returned to the baseline (no net new stranded threads vs other tests).
        leaked = attempts
        for _ in range(30):
            gc.collect()
            await asyncio.sleep(0.1)
            leaked = _count_stranded_consumer_threads() - baseline
            if leaked <= 0:
                break

        assert leaked <= 0, f"{leaked} gRPC consumer threads leaked after {attempts} failed create() calls"
    finally:
        channel.close()
        server.stop()


class _PublicDescription:
    def __init__(self, partitions):
        self.partitions = partitions


class _MultiFakeDescribeDriver:
    """Fake driver that answers DescribeTopic with a sequence of descriptions."""

    _credentials = AnonymousCredentials()

    def __init__(self, descriptions):
        self._descriptions = list(descriptions)
        self.describe_calls = 0

    async def __call__(self, request, stub, method, wrapper=None, *args, **kwargs):
        idx = min(self.describe_calls, len(self._descriptions) - 1)
        self.describe_calls += 1
        description = _PublicDescription(self._descriptions[idx])

        class _Result:
            def to_public(self):
                return description

        return _Result()


_real_sleep = asyncio.sleep


async def _no_sleep(_delay):
    """Run timer-driven loops at full speed. Holds the real sleep so patching
    asyncio.sleep with this does not make it call itself."""
    await _real_sleep(0)


# Per-partition last persisted seqno seen by the fakes' wait_init(); tests mutate it.
_FAKE_LAST_SEQNO: dict = {}


class _FakeSubWriter:
    """Stand-in for a per-partition WriterAsyncIO used by the multi-writer.

    Acks every write immediately.
    """

    def __init__(self, driver, settings):
        self.settings = settings
        self.partition_id = settings.partition_id
        self.producer_id = settings.producer_id
        self.split_hook = settings._on_check_retriable_error
        self.messages: list = []
        self.closed = False
        # The server keys persisted state by producer id, not by the partition a session happens
        # to be pinned to: that is why an unpinned probe session can still report the last_seqno
        # of a partition that has already gone inactive. Keying the fake on partition_id instead
        # would make every probe read 0 and hide whether the dedup cut works at all.
        self.producer_partition_id = int(settings.producer_id.rsplit("-", 1)[-1])

    async def wait_init(self):
        last_seqno = _FAKE_LAST_SEQNO.get(self.producer_partition_id, 0)
        return PublicWriterInitInfo(last_seqno=last_seqno, supported_codecs=[])

    async def _write_routed_message(self, message):
        self.messages.append(message)
        future = asyncio.get_running_loop().create_future()
        future.set_result(PublicWriteResult.Written(offset=len(self.messages)))
        return future

    async def flush(self):
        pass

    async def close(self, flush=True):
        self.closed = True


class _ControllableSubWriter(_FakeSubWriter):
    """Sub-writer whose acks are resolved manually, to test split-resend."""

    def __init__(self, driver, settings):
        super().__init__(driver, settings)
        self.pending: list = []

    async def _write_routed_message(self, message):
        self.messages.append(message)
        future = asyncio.get_running_loop().create_future()
        self.pending.append(future)
        return future

    def resolve_all(self):
        for i, future in enumerate(self.pending):
            if not future.done():
                future.set_result(PublicWriteResult.Written(offset=i))


class _KeyMapChooser(PublicPartitionChooser):
    """Deterministic chooser: routes by message key via a caller-controlled map."""

    def __init__(self, mapping):
        self._mapping = mapping
        self.partitions = set()

    def add_partitions(self, partitions):
        for p in partitions:
            self.partitions.add(p.partition_id)

    def remove_partition(self, partition_id):
        self.partitions.discard(partition_id)

    def choose_partition(self, message):
        return self._mapping[message.key]


class _FlushControlledSubWriter(_FakeSubWriter):
    """Sub-writer that acks buffered messages only when flush() is called."""

    def __init__(self, driver, settings):
        super().__init__(driver, settings)
        self.pending: list = []

    async def _write_routed_message(self, message):
        self.messages.append(message)
        future = asyncio.get_running_loop().create_future()
        self.pending.append(future)
        return future

    async def flush(self):
        for i, future in enumerate(self.pending):
            if not future.done():
                future.set_result(PublicWriteResult.Written(offset=i))


class _RaisingSubWriter(_FakeSubWriter):
    """Sub-writer whose admission always fails."""

    async def _write_routed_message(self, message):
        raise RuntimeError("admission failed")


class _CloseRaisesSubWriter(_ControllableSubWriter):
    """Sub-writer whose close() re-raises the split stop reason (like a real hook-stopped writer)."""

    async def close(self, flush=True):
        self.closed = True
        raise TopicWriterPartitionSplitError


class _SeqnoGuardSubWriter(_ControllableSubWriter):
    """Sub-writer that enforces the real writer's explicit-seqno guard.

    With auto_seqno=False (what the multi-writer always uses) WriterAsyncIO seeds
    _last_known_seq_no from the server's last_seqno at init and then rejects any message with
    seq_no <= it -- see _prepare_internal_messages in topic_writer_asyncio.py. The plain fakes
    accept every seqno, which hides resend bugs on that boundary.
    """

    def __init__(self, driver, settings):
        super().__init__(driver, settings)
        self._last_known_seqno: int | None = None

    async def wait_init(self):
        info = await super().wait_init()
        if self._last_known_seqno is None:
            self._last_known_seqno = info.last_seqno
        return info

    async def _write_routed_message(self, message):
        if self._last_known_seqno is None:
            self._last_known_seqno = _FAKE_LAST_SEQNO.get(self.partition_id, 0)
        if message.seqno <= self._last_known_seqno:
            error_message = f"Message seqno is duplicated: {message.seqno!s}"
            raise TopicWriterError(error_message)
        self._last_known_seqno = message.seqno
        return await super()._write_routed_message(message)


# Partitions whose sub-writer never finishes init; models a writer opened against a partition
# that is already inactive (observed live: such a writer hangs in init forever).
_FAKE_HANGING_INIT_PARTITIONS: set = set()


class _HangingInitSubWriter(_ControllableSubWriter):
    async def wait_init(self):
        if self.partition_id in _FAKE_HANGING_INIT_PARTITIONS:
            await asyncio.Event().wait()
        return await super().wait_init()


class _AckOnCloseSubWriter(_ControllableSubWriter):
    """Sub-writer whose outstanding acks land while the stream is being torn down.

    Models the server persisting (and acking) a message in the same moment the split is
    detected -- the ack races the quiesce that the repartition performs before reading its
    dedup cut.
    """

    async def close(self, flush=True):
        self.resolve_all()
        self.closed = True


def _retrieve_exceptions(futures) -> None:
    """Consume results so asyncio does not warn about never-retrieved exceptions."""
    for future in futures:
        if future.done() and not future.cancelled():
            future.exception()


def _multi_partition(partition_id, parents=None, children=None, from_bound=None, to_bound=None, active=True):
    key_range = None
    if from_bound is not None or to_bound is not None:
        key_range = PublicDescribeTopicResult.PartitionKeyRange(from_bound=from_bound or b"", to_bound=to_bound or b"")
    return PublicDescribeTopicResult.PartitionInfo(
        partition_id=partition_id,
        active=active,
        child_partition_ids=children or [],
        parent_partition_ids=parents or [],
        partition_stats=None,
        key_range=key_range,
    )


# Real YDB split topology (observed live against a cloud cluster): the split parent stays in the
# DescribeTopic result as an INACTIVE partition whose child_partition_ids point at the new leaves,
# and each child is active with parent_partition_ids == [parent]. Mocks below mirror that so the
# tests exercise the orchestrator's active/child filtering on realistic input.
def _split_parent(partition_id, children, parents=None):
    return _multi_partition(partition_id, parents=parents, children=children, active=False)


@pytest.mark.asyncio
class TestTopicWriterMultiAsyncIO:
    async def test_routes_messages_by_key(self):
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1), _multi_partition(2)]])
        settings = MultiWriterSettings(
            topic="/local/topic",
            producer_id_prefix="pfx",
            partition_chooser=PublicPartitionByKeyKafka(),
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            partitions_by_key = {"a": 1, "user-42": 1, "hello": 0, "мурмур2-хэш": 1, "0": 2, "zzz": 1}
            for key in partitions_by_key:
                await writer.write(PublicMessage(b"payload", key=key))

            for key, partition_id in partitions_by_key.items():
                sub = writer._writers[partition_id]
                assert sub.producer_id == f"pfx-{partition_id}"
                assert any(m.key == key for m in sub.messages)

            assert sum(len(w.messages) for w in writer._writers.values()) == len(partitions_by_key)
            await writer.close(flush=False)

    async def test_split_reroutes_to_child_partitions(self):
        before = [_multi_partition(0), _multi_partition(1), _multi_partition(2)]
        after = [
            _split_parent(0, children=[3, 4]),  # split parent stays, inactive, with children
            _multi_partition(1),
            _multi_partition(2),
            _multi_partition(3, parents=[0]),
            _multi_partition(4, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(
            topic="/local/topic",
            producer_id_prefix="pfx",
            partition_chooser=PublicPartitionByKeyKafka(),
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            sub0 = await writer._get_or_create_writer(0)
            await writer._on_partition_overloaded(0)

            assert sub0.closed
            assert 0 not in writer._writers
            assert 0 not in writer._partitions
            assert set(writer._partitions) == {1, 2, 3, 4}
            assert set(writer._chooser._partitions) == {1, 2, 3, 4}
            await writer.close(flush=False)

    async def test_split_resends_unacked_messages_with_dedup_cut(self):
        _FAKE_LAST_SEQNO.clear()
        # Route all three keys to partition 0 initially; after the split, spread them
        # across the two children.
        mapping = {"a": 0, "b": 0, "c": 0}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after = [
            _split_parent(0, children=[2, 3]),  # split parent stays, inactive, with children
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            f_a = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))  # partition 0, seqno 1
            f_b = await writer.write_with_ack_future(PublicMessage(b"b", key="b"))  # partition 0, seqno 2
            f_c = await writer.write_with_ack_future(PublicMessage(b"c", key="c"))  # partition 0, seqno 3
            assert set(writer._inflight[0]) == {1, 2, 3}

            # Ack the first message before the split: seqno 1 is now the dedup cut (max_acked),
            # and an acked message is already out of the in-flight set (never resent).
            writer._writers[0].pending[0].set_result(PublicWriteResult.Written(offset=0))
            await asyncio.sleep(0)
            assert f_a.done()
            assert writer._max_acked.get(0) == 1
            assert set(writer._inflight[0]) == {2, 3}

            # Split: the un-acked b, c (seqno > cut) are re-routed to the children.
            mapping.update({"a": 2, "b": 3, "c": 2})
            await writer._on_partition_overloaded(0)

            assert 0 not in writer._inflight
            assert [m.key for m in writer._writers[3].messages] == ["b"]
            assert [m.key for m in writer._writers[2].messages] == ["c"]
            assert not f_b.done()
            assert not f_c.done()

            writer._writers[2].resolve_all()
            writer._writers[3].resolve_all()
            await asyncio.sleep(0)
            assert f_b.done()
            assert f_c.done()

            await writer.close(flush=False)

    async def test_adaptive_default_chooser(self):
        # A topic without key ranges -> Kafka hash chooser.
        driver_plain = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        # A topic that reports key ranges (auto-partitioning) -> bound chooser.
        driver_auto = _MultiFakeDescribeDriver(
            [[_multi_partition(0, from_bound=b"", to_bound=b"\x80"), _multi_partition(1, from_bound=b"\x80")]]
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            plain = TopicWriterMultiAsyncIO(driver_plain, MultiWriterSettings(topic="/local/topic"))
            await plain.wait_init()
            assert isinstance(plain._chooser, PublicPartitionByKeyKafka)
            await plain.close(flush=False)

            auto = TopicWriterMultiAsyncIO(driver_auto, MultiWriterSettings(topic="/local/topic"))
            await auto.wait_init()
            assert isinstance(auto._chooser, PublicPartitionByKeyBound)
            await auto.close(flush=False)

    async def test_idle_writer_eviction(self):
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        chooser = _KeyMapChooser({"a": 0, "b": 1})
        settings = MultiWriterSettings(
            topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser, writer_idle_timeout_sec=1000
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            f_a = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))  # partition 0
            f_b = await writer.write_with_ack_future(PublicMessage(b"b", key="b"))  # partition 1
            assert set(writer._writers) == {0, 1}
            sub0 = writer._writers[0]

            # ack partition 0 (it goes idle); leave partition 1 un-acked
            sub0.resolve_all()
            await asyncio.sleep(0)
            assert not writer._inflight.get(0)
            assert writer._inflight.get(1)

            # make both look old: only the idle partition 0 is evictable
            old = writer._loop.time() - 5000
            writer._last_write_at[0] = old
            writer._last_write_at[1] = old
            await writer._evict_idle_writers()

            assert 0 not in writer._writers
            assert sub0.closed  # idle -> evicted
            assert 1 in writer._writers  # pending in-flight -> kept
            assert writer._seqno == 2  # writer-wide cursor survives eviction (a -> 1, b -> 2)

            # writing to partition 0 again recreates a fresh sub-writer; numbering continues from
            # the shared cursor rather than restarting for the re-opened partition
            f_a2 = await writer.write_with_ack_future(PublicMessage(b"a2", key="a"))
            assert 0 in writer._writers
            assert writer._writers[0] is not sub0
            assert next(iter(writer._inflight[0])) == 3

            writer._writers[0].resolve_all()
            writer._writers[1].resolve_all()
            await asyncio.sleep(0)
            assert f_a.done()
            assert f_b.done()
            assert f_a2.done()
            await writer.close(flush=False)

    async def test_split_hook_detects_overloaded_only(self):
        # How the server signals a split (observed live): a split partition goes inactive, so the
        # next write to it fails on the write stream with OVERLOADED (status_code 400060),
        # message "Write to inactive partition N", surfaced by the SDK as issues.Overloaded.
        # The hook triggers on that exception TYPE (the message text is not inspected); any other
        # error is left to the writer's normal retry path.
        driver = _MultiFakeDescribeDriver([[_multi_partition(0)]])
        settings = MultiWriterSettings(topic="/local/topic", partition_chooser=PublicPartitionByKeyKafka())
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            observed: list[int] = []

            async def fake_split(partition_id):
                observed.append(partition_id)

            writer._on_partition_overloaded = fake_split
            hook = writer._make_overloaded_hook(0)

            split_signal = issues.Overloaded("status is not ok: Write to inactive partition 0")
            assert hook(split_signal) is True
            await asyncio.sleep(0)
            assert observed == [0]
            assert hook(RuntimeError("some other error")) is False

            await writer.close(flush=False)

    async def test_repartition_tolerates_subwriter_close_raising(self):
        # Regression: a hook-stopped sub-writer's close() re-raises TopicWriterPartitionSplitError.
        # Repartition must swallow it and still migrate to the child (not fall back to recovery).
        _FAKE_LAST_SEQNO.clear()
        mapping = {"a": 0}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after = [
            _split_parent(0, children=[2, 3]),  # split parent stays, inactive, with children
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _CloseRaisesSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            f_a = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))  # partition 0
            mapping["a"] = 2  # after split, route to child 2

            await writer._on_partition_overloaded(0)  # must not raise despite close() raising

            assert 0 not in writer._partitions  # retired cleanly (no recovery fallback)
            assert [m.key for m in writer._writers[2].messages] == ["a"]  # migrated to the child
            assert 0 not in writer._inflight

            writer._writers[2].resolve_all()
            await asyncio.sleep(0)
            assert f_a.done()

            await writer.close(flush=False)

    async def test_merge_migrates_both_parents_to_shared_child(self):
        _FAKE_LAST_SEQNO.clear()
        # Two parents (0, 1) merge into one child (2), which lists both as parents. The bounds are
        # real ones: a merge child owns the ranges of BOTH parents, so it covers strictly more of
        # the key space than the parent whose OVERLOADED triggered the handler -- the child-range
        # coverage check must accept that, not just an exact tiling.
        mapping = {"x": 0, "y": 1}
        chooser = _KeyMapChooser(mapping)
        before = [
            _multi_partition(0, from_bound=b"", to_bound=b"\x80"),
            _multi_partition(1, from_bound=b"\x80", to_bound=b""),
        ]
        after = [_multi_partition(2, parents=[0, 1], from_bound=b"", to_bound=b"")]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            f_x = await writer.write_with_ack_future(PublicMessage(b"x", key="x"))  # partition 0
            f_y = await writer.write_with_ack_future(PublicMessage(b"y", key="y"))  # partition 1
            # One sequence for the whole writer, so the two partitions do not reuse a number and
            # the merge can carry both into the shared child unchanged.
            assert set(writer._inflight[0]) == {1}
            assert set(writer._inflight[1]) == {2}

            # After the merge both keys route to the shared child 2.
            mapping.update({"x": 2, "y": 2})
            # Overloaded fired for partition 0 only; the handler must retire partition 1 too.
            await writer._on_partition_overloaded(0)

            assert set(writer._partitions) == {2}
            assert writer._chooser.partitions == {2}
            assert 0 not in writer._writers
            assert 1 not in writer._writers
            assert sorted(m.key for m in writer._writers[2].messages) == ["x", "y"]
            assert 0 not in writer._inflight
            assert 1 not in writer._inflight

            writer._writers[2].resolve_all()
            await asyncio.sleep(0)
            assert f_x.done()
            assert f_y.done()

            await writer.close(flush=False)

    async def test_close_flushes_buffered_messages(self):
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1), _multi_partition(2)]])
        settings = MultiWriterSettings(
            topic="/local/topic", producer_id_prefix="pfx", partition_chooser=PublicPartitionByKeyKafka()
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FlushControlledSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            futures = [
                await writer.write_with_ack_future(PublicMessage((f"m{i}").encode(), key=f"k{i}")) for i in range(5)
            ]
            assert not any(f.done() for f in futures)  # nothing acked yet

            await writer.close()  # flush=True must deliver the buffered messages

            assert all(f.done() and not f.cancelled() and f.exception() is None for f in futures)

    async def test_adaptive_chooser_single_open_range_partition(self):
        # A single auto-partitioned partition owns the fully-open range b""..b"".
        driver = _MultiFakeDescribeDriver([[_multi_partition(0, from_bound=b"", to_bound=b"")]])
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, MultiWriterSettings(topic="/local/topic"))
            await writer.wait_init()
            assert isinstance(writer._chooser, PublicPartitionByKeyBound)
            await writer.close(flush=False)

    async def test_transient_overload_recovers_partition_in_place(self):
        # DescribeTopic never shows children -> ordinary overload, not a repartition.
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        chooser = _KeyMapChooser({"a": 0})
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)
        with (
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_DELAY", 0),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_ATTEMPTS", 2),
        ):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))
            old_sub = writer._writers[0]

            await writer._on_partition_overloaded(0)

            # partition kept (not retired); a fresh sub-writer resends the message
            assert 0 in writer._partitions
            new_sub = writer._writers[0]
            assert new_sub is not old_sub
            assert old_sub.closed
            assert [m.key for m in new_sub.messages] == ["a"]
            assert not future.done()

            new_sub.resolve_all()
            await asyncio.sleep(0)
            assert future.done()

            await writer.close(flush=False)

    async def test_enqueue_failure_does_not_leak_inflight(self):
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        chooser = _KeyMapChooser({"a": 0})
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _RaisingSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            with pytest.raises(RuntimeError):
                await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            assert not writer._inflight.get(0)  # no leaked entry, no pending future
            await writer.close(flush=False)

    @pytest.mark.parametrize("seqno", [-1, 5])
    async def test_explicit_seqno_rejected_without_leak(self, seqno):
        _FAKE_LAST_SEQNO.clear()
        driver = _MultiFakeDescribeDriver([[_multi_partition(0)]])
        settings = MultiWriterSettings(topic="/local/topic", partition_chooser=_KeyMapChooser({"a": 0}))
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            futures = []
            try:
                futures.append(await writer.write_with_ack_future(PublicMessage(b"first", key="a")))
                message = PublicMessage(b"invalid", key="a", seqno=seqno)
                with pytest.raises(TopicWriterError, match="Explicit seqno"):
                    await writer.write_with_ack_future(message)
                assert message.seqno == seqno
                assert set(writer._inflight[0]) == {1}
                futures.append(await writer.write_with_ack_future(PublicMessage(b"second", key="a")))
                assert [message.seqno for message in writer._writers[0].messages] == [1, 2]
                writer._writers[0].resolve_all()
                await asyncio.gather(*futures)
            finally:
                await writer.close(flush=False)
                _retrieve_exceptions(futures)

    async def test_unusable_partition_fails_its_inflight_instead_of_stranding_it(self):
        """When neither repartition nor recovery can serve a partition, its messages must fail.

        The children never complete the parent's range, so the topology is not committed; the
        parent is already inactive, so re-opening a writer for it times out too. Nothing is left
        that could ever ack these messages, and flush()/close(flush=True) wait on user futures
        without a deadline -- so leaving them pending hangs the caller forever.
        """
        _FAKE_LAST_SEQNO.clear()
        _FAKE_HANGING_INIT_PARTITIONS.clear()
        chooser = _KeyMapChooser({"a": 0})
        before = [_multi_partition(0, from_bound=b"", to_bound=b"")]
        # Only one child of the split ever shows up -> coverage check refuses to retire parent 0.
        partial = [
            _split_parent(0, children=[1, 2]),
            _multi_partition(1, parents=[0], from_bound=b"", to_bound=b"\x80"),
        ]
        driver = _MultiFakeDescribeDriver([before, partial])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with (
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _HangingInitSubWriter),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._WRITER_INIT_TIMEOUT", 0.1),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_DELAY", 0),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_ATTEMPTS", 2),
        ):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            # Parent 0 has gone inactive: recovering it in place cannot finish init either.
            _FAKE_HANGING_INIT_PARTITIONS.add(0)
            try:
                await writer._on_partition_overloaded(0)

                assert future.done(), "in-flight message left without an owner"
                assert future.exception() is not None
                assert not writer._inflight.get(0)

                # The caller must be able to finish; both would hang on a pending future.
                with pytest.raises(TopicWriterError, match="active descendants"):
                    await asyncio.wait_for(writer.flush(), timeout=1)
                with pytest.raises(TopicWriterError, match="active descendants"):
                    await asyncio.wait_for(writer.close(flush=True), timeout=1)
            finally:
                _FAKE_HANGING_INIT_PARTITIONS.clear()
                await writer.close(flush=False)
                _retrieve_exceptions([future])

    async def test_repartition_tasks_are_coalesced_and_closed_with_the_writer(self):
        """Repartition must be owned by the writer, not fire-and-forget.

        A burst of OVERLOADED on one partition otherwise starts several concurrent recoveries of
        it, and any of them can outlive close() -- still describing the topic and opening
        sub-writers for a multi-writer the caller believes is shut down.
        """
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        settings = MultiWriterSettings(
            topic="/local/topic", producer_id_prefix="pfx", partition_chooser=PublicPartitionByKeyKafka()
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()

            started: list[int] = []

            async def slow_repartition(partition_id):
                started.append(partition_id)
                await asyncio.sleep(30)

            writer._on_partition_overloaded = slow_repartition
            hook = writer._make_overloaded_hook(0)

            for _ in range(5):  # a burst for the same partition
                assert hook(issues.Overloaded("Write to inactive partition 0")) is True
            await asyncio.sleep(0)

            assert started == [0], "repeated signals for one partition must coalesce"
            task = writer._repartition_tasks[0]

            await writer.close(flush=False)
            assert task.done(), "close() must cancel and await the repartition task"
            assert not writer._repartition_tasks

            # After close no further signal may start work.
            assert hook(issues.Overloaded("again")) is True
            await asyncio.sleep(0)
            assert started == [0]

    @pytest.mark.parametrize("auto_seqno", [False, True])
    async def test_merge_rejects_conflicting_child_history_without_renumbering(self, auto_seqno):
        _FAKE_LAST_SEQNO.clear()
        mapping = {"x": 0, "y": 1}
        driver = _MultiFakeDescribeDriver(
            [
                [_multi_partition(0), _multi_partition(1)],
                [_multi_partition(2, parents=[0, 1])],
            ]
        )
        settings = MultiWriterSettings(
            topic="/local/topic", partition_chooser=_KeyMapChooser(mapping), auto_seqno=auto_seqno
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _SeqnoGuardSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            futures = []
            try:
                for seqno, key in enumerate(["x", "y"], 1):
                    message = PublicMessage(key, key=key, seqno=None if auto_seqno else seqno)
                    futures.append(await writer.write_with_ack_future(message))
                entry = writer._inflight[0][1]
                _FAKE_LAST_SEQNO[2] = 1
                mapping.update({"x": 2, "y": 2})
                await writer._on_partition_overloaded(0)
                assert entry.message.seqno == 1
                assert [message.seqno for message in writer._writers[2].messages] == [2]
                with pytest.raises(TopicWriterError, match="already persisted"):
                    futures[0].result()
                writer._writers[2].resolve_all()
                assert isinstance(await futures[1], PublicWriteResult.Written)
                with pytest.raises(TopicWriterError, match="already persisted"):
                    await writer.flush()
            finally:
                await writer.close(flush=False)
                _retrieve_exceptions(futures)

    async def test_message_persisted_with_a_lost_ack_is_not_resent_to_the_child(self):
        """The dedup cut has to come from the server, not from the acks we happened to receive.

        A split kills the session, and a message the server already persisted can lose its ack on
        the way back. Judging only by acks we saw, such a message looks unwritten, so it gets
        resent to the child -- where the parent's producer id no longer covers it, because each
        partition writes under its own. Nothing on the server can collapse the two, so the reader
        sees the message twice. Reading the cut from the retiring producer instead closes that
        window: the message is below it, and is reported written rather than resent.
        """
        _FAKE_LAST_SEQNO.clear()
        mapping = {"a": 0}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after = [
            _split_parent(0, children=[2, 3]),
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))  # seqno 1
            assert set(writer._inflight[0]) == {1}
            assert writer._max_acked.get(0, 0) == 0  # no ack ever reached us

            # The server did persist it: partition 0's producer is at seqno 1.
            _FAKE_LAST_SEQNO[0] = 1

            mapping["a"] = 2
            await writer._on_partition_overloaded(0)

            resent = [m.seqno for m in writer._writers[2].messages] if 2 in writer._writers else []
            assert resent == [], "a message the server had already persisted was resent to the child"
            assert future.done(), "the persisted message must resolve as written"
            assert future.exception() is None, "the persisted message must resolve as written"
            assert not writer._inflight.get(0)

            await writer.close(flush=False)

    async def test_cut_ignores_ancestor_history(self):
        """The cut is the retiring partition's own high-water mark, nothing else.

        Two different things live in an ancestor's producer, and neither belongs in this number.
        A merge child has two parents whose branches numbered independently, so a sibling's
        history says nothing about messages that came down this branch. And producer ids are
        `prefix-<partition_id>`, so with a stable prefix a retired ancestor still holds whatever a
        *previous run* wrote there.

        Either one, folded into the maximum, marks unsent messages as already written and drops
        them silently. Nothing needs to be read from them: a message only reaches this partition
        by having a number above the cut that retired the previous one.
        """
        _FAKE_LAST_SEQNO.clear()
        _FAKE_LAST_SEQNO[1] = 5  # this branch numbered modestly
        _FAKE_LAST_SEQNO[2] = 100  # the sibling branch ran far ahead
        _FAKE_LAST_SEQNO[3] = 7  # the surviving partition itself

        # The topology comes from describe, as it does in production: p3 is the merge of p1 and
        # p2, so both are reachable as its parents.
        described = [
            _multi_partition(1, children=[3]),
            _multi_partition(2, children=[3]),
            _multi_partition(3, parents=[1, 2]),
        ]
        driver = _MultiFakeDescribeDriver([described])
        settings = MultiWriterSettings(
            topic="/local/topic", producer_id_prefix="pfx", partition_chooser=_KeyMapChooser({})
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            # This writer wrote to both branches before they merged.
            for partition_id in (1, 2, 3):
                await writer._get_or_create_writer(partition_id)

            assert await writer._max_seqno_cut(3) == 7, "an ancestor's history leaked into the cut"

            await writer.close(flush=False)

    async def test_a_message_survives_repeated_retirements(self):
        """A message must not be written off by a partition it already escaped.

        This is the induction the cut relies on, end to end: seqno 6 outruns the parent's cut of
        5 and moves to the child, and when the child is retired in turn it has to move again. If
        an earlier partition's number could still reach it, it would be dropped here.
        """
        _FAKE_LAST_SEQNO.clear()
        _FAKE_LAST_SEQNO[0] = 5  # parent persisted up to 5; our message will be 6
        mapping = {"a": 0}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after_first = [
            _split_parent(0, children=[2, 3]),
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        after_second = [
            _split_parent(0, children=[2, 3]),
            _split_parent(2, children=[4, 5], parents=[0]),
            _multi_partition(1),
            _multi_partition(3, parents=[0]),
            _multi_partition(4, parents=[2]),
            _multi_partition(5, parents=[2]),
        ]
        driver = _MultiFakeDescribeDriver([before, after_first, after_second])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))
            seqno = next(iter(writer._inflight[0]))
            assert seqno == 6, "the cursor starts above the parent's persisted history"

            mapping["a"] = 2
            await writer._on_partition_overloaded(0)
            assert [m.seqno for m in writer._writers[2].messages] == [6]

            # The child retires too, and the message has to keep going.
            mapping["a"] = 4
            await writer._on_partition_overloaded(2)
            assert [m.seqno for m in writer._writers[4].messages] == [6]
            assert not future.done()

            writer._writers[4].resolve_all()
            await asyncio.sleep(0)
            assert future.done()
            assert future.exception() is None
            await writer.close(flush=False)

    @pytest.mark.parametrize(
        "auto_seqno,invalid_seqno,error",
        [(True, 5, "Explicit seqno"), (False, None, "Empty seqno"), (False, 0, "Empty seqno")],
    )
    async def test_batch_with_invalid_seqno_mode_is_rejected_before_admission(self, auto_seqno, invalid_seqno, error):
        _FAKE_LAST_SEQNO.clear()
        driver = _MultiFakeDescribeDriver([[_multi_partition(0)]])
        settings = MultiWriterSettings(
            topic="/local/topic", partition_chooser=_KeyMapChooser({"a": 0}), auto_seqno=auto_seqno
        )
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            try:
                messages = [
                    PublicMessage(b"valid", key="a", seqno=None if auto_seqno else 10),
                    PublicMessage(b"invalid", key="a", seqno=invalid_seqno),
                ]
                with pytest.raises(TopicWriterError, match=error):
                    await writer.write_with_ack_future(messages)
                assert not writer._writers
                assert not writer._inflight
                assert writer._seqno == 0
                assert messages[0].seqno == (None if auto_seqno else 10)
                await writer.write_with_ack(messages[0])
                assert writer._writers[0].messages[0].seqno == (1 if auto_seqno else 10)
            finally:
                await writer.close(flush=False)

    @pytest.mark.parametrize("auto_seqno", [False, True])
    async def test_recovery_after_lost_ack_resends_the_remaining_messages(self, auto_seqno):
        """A transient overload plus one ack lost with the stream must not strand the partition.

        The server persisted seqno 1 but its ack never reached us, so the message is still
        in-flight. _recover_partition resends the whole in-flight set to a fresh sub-writer for
        the same partition -- whose init reports last_seqno=1, so the real writer rejects seqno 1
        with "Message seqno is duplicated" before the server ever sees it. The resend loop is a
        plain `for`, so that exception also skips seqnos 2 and 3, which are never retried and
        never resolve.

        The comment on _recover_partition assumes the server dedups this retry; the client-side
        guard fires first, so it never gets the chance.
        """
        _FAKE_LAST_SEQNO.clear()
        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        chooser = _KeyMapChooser({"a": 0})
        settings = MultiWriterSettings(
            topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser, auto_seqno=auto_seqno
        )
        with (
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _SeqnoGuardSubWriter),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_DELAY", 0),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_ATTEMPTS", 2),
        ):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            futures = [
                await writer.write_with_ack_future(
                    PublicMessage((f"m{i}").encode(), key="a", seqno=None if auto_seqno else i + 1)
                )
                for i in range(3)
            ]
            assert set(writer._inflight[0]) == {1, 2, 3}

            # The server persisted seqno 1 and acked it, but the ack died with the stream.
            _FAKE_LAST_SEQNO[0] = 1

            try:
                await writer._on_partition_overloaded(0)

                new_sub = writer._writers[0]
                assert [m.seqno for m in new_sub.messages] == [2, 3], "messages after the persisted one were dropped"
                assert futures[0].done(), "persisted message must resolve as written"
                assert futures[0].exception() is None, "persisted message must resolve as written"

                new_sub.resolve_all()
                await asyncio.sleep(0)
                assert all(f.done() for f in futures)
            finally:
                await writer.close(flush=False)
                _retrieve_exceptions(futures)

    async def test_split_migration_does_not_block_on_an_uninitializable_child(self):
        """Migration must not wedge the whole multi-writer when a child cannot be opened.

        Splits cascade (1->3->7 was observed live), so by the time we migrate, the child the
        chooser picked may itself have split and gone inactive. _get_or_create_writer awaits
        wait_init() on it while holding the orchestrator lock, and a writer against an inactive
        partition never finishes init -- so every write, flush and further repartition blocks
        behind it. This is the same failure the maxSeqNo probe caused before it was removed;
        the unbounded wait_init under the lock survived it.
        """
        _FAKE_LAST_SEQNO.clear()
        _FAKE_HANGING_INIT_PARTITIONS.clear()
        mapping = {"a": 0, "b": 1}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after = [
            _split_parent(0, children=[2, 3]),
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with (
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _HangingInitSubWriter),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._WRITER_INIT_TIMEOUT", 0.1),
        ):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            mapping["a"] = 2
            _FAKE_HANGING_INIT_PARTITIONS.add(2)  # child 2 split again before we got to it

            try:
                try:
                    await asyncio.wait_for(writer._on_partition_overloaded(0), timeout=1)
                except asyncio.TimeoutError:
                    pytest.fail("repartition blocked on an uninitializable child while holding the lock")

                # And the lock must be free afterwards: an unrelated partition still accepts writes.
                await asyncio.wait_for(writer.write_with_ack_future(PublicMessage(b"b", key="b")), timeout=1)
            finally:
                _FAKE_HANGING_INIT_PARTITIONS.clear()
                await writer.close(flush=False)
                _retrieve_exceptions([future])

    async def test_split_waits_for_children_to_cover_the_parent_range(self):
        """A partially visible split must not retire the parent.

        DescribeTopic can show one child before its sibling becomes active. Retiring the parent
        on that view drops its key range down to the single child, leaving the rest of the key
        space uncovered -- and since routing only compares from_bound, keys from the missing
        range then land in the left sibling. That puts one key on two branches of the partition
        graph, which is the invariant the whole design exists to protect.

        Per the C++ producer spec an incomplete graph is a retry-with-backoff state, not a
        successful split: "producer не должен выбирать случайную partition".
        """
        before = [_multi_partition(0, from_bound=b"", to_bound=b"")]
        partial = [
            _split_parent(0, children=[1, 2]),
            _multi_partition(1, parents=[0], from_bound=b"", to_bound=b"\x80"),
        ]
        complete = [*partial, _multi_partition(2, parents=[0], from_bound=b"\x80", to_bound=b"")]
        driver = _MultiFakeDescribeDriver([before, partial, complete])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")

        with (
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter),
            mock.patch("ydb._topic_writer.topic_writer_multi_asyncio._REPARTITION_DISCOVER_DELAY", 0),
        ):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            assert isinstance(writer._chooser, PublicPartitionByKeyBound)

            await writer._on_partition_overloaded(0)

            assert set(writer._partitions) == {1, 2}, "parent retired before both children were visible"
            assert sorted(p[-1] for p in writer._chooser._partitions) == [1, 2]
            await writer.close(flush=False)

    async def test_ack_racing_the_split_is_not_resent_to_the_child(self):
        """An ack that lands during the quiesce must count towards the dedup cut.

        Closing a retired sub-writer fails the acks it still holds, and those failures must not
        reach the user because the messages are about to be migrated. Suppressing them must not
        also swallow a SUCCESS landing in the same window: that ack is real, and dropping it
        leaves _max_acked -- the dedup cut -- too low, so a message the parent already persisted
        is resent to the child. That is the duplicate the cut exists to prevent.
        """
        _FAKE_LAST_SEQNO.clear()
        mapping = {"a": 0}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after = [
            _split_parent(0, children=[2, 3]),
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _AckOnCloseSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            mapping["a"] = 2
            try:
                await writer._on_partition_overloaded(0)
                await asyncio.sleep(0)

                resent = [m.key for m in writer._writers[2].messages] if 2 in writer._writers else []
                assert resent == [], "a message the parent persisted was resent to the child"
                assert future.done()
                assert future.exception() is None
            finally:
                await writer.close(flush=False)
                _retrieve_exceptions([future])

    @pytest.mark.parametrize("auto_seqno", [False, True])
    async def test_split_resend_preserves_the_original_seqno(self, auto_seqno):
        """Changing the destination must preserve the number assigned at admission."""
        _FAKE_LAST_SEQNO.clear()
        mapping = {"a": 0, "b": 0}
        chooser = _KeyMapChooser(mapping)
        before = [_multi_partition(0), _multi_partition(1)]
        after = [
            _split_parent(0, children=[2, 3]),
            _multi_partition(1),
            _multi_partition(2, parents=[0]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        settings = MultiWriterSettings(
            topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser, auto_seqno=auto_seqno
        )

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, settings)
            await writer.wait_init()
            f_a = await writer.write_with_ack_future(PublicMessage(b"a", key="a", seqno=None if auto_seqno else 1))
            f_b = await writer.write_with_ack_future(PublicMessage(b"b", key="b", seqno=None if auto_seqno else 2))
            assert set(writer._inflight[0]) == {1, 2}

            # The split sends the two keys to different children; each keeps its own number.
            mapping.update({"a": 2, "b": 3})
            try:
                await writer._on_partition_overloaded(0)

                assert [m.seqno for m in writer._writers[2].messages] == [1]
                assert [m.seqno for m in writer._writers[3].messages] == [2]
                assert set(writer._inflight[2]) == {1}
                assert set(writer._inflight[3]) == {2}
            finally:
                await writer.close(flush=False)
                _retrieve_exceptions([f_a, f_b])


@pytest.mark.asyncio
class TestTopicWriterMultiAsyncIOLifecycle:
    """Lifecycle and error-path behaviour of the orchestrator.

    Separate from the routing/split tests: these are about what happens around the happy path --
    shutdown, destructors, background tasks and the branches that only run when something fails.
    """

    def _driver(self, partitions=None):
        return _MultiFakeDescribeDriver([partitions or [_multi_partition(0), _multi_partition(1)]])

    def _settings(self, **kwargs):
        kwargs.setdefault("topic", "/local/topic")
        kwargs.setdefault("producer_id_prefix", "pfx")
        kwargs.setdefault("partition_chooser", _KeyMapChooser({"a": 0, "b": 1}))
        return MultiWriterSettings(**kwargs)

    async def test_context_manager_closes_and_keeps_body_errors(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            async with TopicWriterMultiAsyncIO(self._driver(), self._settings()) as writer:
                await writer.write(PublicMessage(b"a", key="a"))
            assert writer._closed

            class TestException(Exception):
                pass

            # A failure inside the block must survive close(): losing it would report a real
            # error as an unrelated teardown problem.
            with pytest.raises(TestException):
                async with TopicWriterMultiAsyncIO(self._driver(), self._settings()) as writer:
                    raise TestException
            assert writer._closed

    async def test_unclosed_writer_schedules_a_close_on_delete(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            writer.__del__()  # forgotten writer: the streams still have to be released
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert writer._closed

            writer.__del__()  # already closed -> nothing scheduled, still no raise

    async def test_writes_are_refused_after_close(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()
            await writer.close(flush=False)

            with pytest.raises(TopicWriterClosedError):
                await writer.write(PublicMessage(b"a", key="a"))
            with pytest.raises(TopicWriterClosedError):
                await writer.flush()

    async def test_close_cancels_an_init_that_never_finished(self):
        class NeverDescribes(_MultiFakeDescribeDriver):
            async def __call__(self, *args, **kwargs):
                await asyncio.Event().wait()

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(NeverDescribes([[]]), self._settings())
            await asyncio.wait_for(writer.close(), timeout=1)

            # An init left running would keep describing a topic nobody writes to any more.
            with pytest.raises(asyncio.CancelledError):
                await writer._init_task

    async def test_close_reports_a_failing_flush_after_cleanup(self):
        class FlushRaises(_FakeSubWriter):
            async def flush(self):
                raise RuntimeError("flush failed")

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", FlushRaises):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.write(PublicMessage(b"a", key="a"))
            subwriter = writer._writers[0]
            with pytest.raises(RuntimeError, match="flush failed"):
                await writer.close()
            assert writer._closed
            assert subwriter.closed
            assert not writer._writers

    async def test_write_with_ack_returns_results_for_one_and_many(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())

            single = await writer.write_with_ack(PublicMessage(b"a", key="a"))
            assert isinstance(single, PublicWriteResult.Written)

            many = await writer.write_with_ack([PublicMessage(b"a", key="a"), PublicMessage(b"b", key="b")])
            assert isinstance(many, list)
            assert len(many) == 2

            await writer.close(flush=False)

    async def test_a_failed_ack_reaches_the_caller(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            writer._writers[0].pending[0].set_exception(RuntimeError("write rejected"))
            await asyncio.sleep(0)

            assert isinstance(future.exception(), RuntimeError)
            assert not writer._inflight.get(0), "a settled message must not stay in flight"
            await writer.close(flush=False)

    async def test_a_cancelled_ack_leaves_the_message_in_flight(self):
        """Cancellation is not an outcome: the writer is being torn down, and the message is
        still owned by the orchestrator until a repartition or recovery decides its fate."""
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            writer._writers[0].pending[0].cancel()
            await asyncio.sleep(0)

            assert not future.done()
            assert set(writer._inflight[0]) == {1}
            await writer.close(flush=False)
            _retrieve_exceptions([future])

    async def test_ack_failures_are_suppressed_while_the_partition_is_being_retired(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            writer._retiring.add(0)
            writer._writers[0].pending[0].set_exception(RuntimeError("session closed by us"))
            await asyncio.sleep(0)

            # Expected noise from our own teardown: the message waits to be resent instead.
            assert not future.done()
            assert set(writer._inflight[0]) == {1}
            await writer.close(flush=False)
            _retrieve_exceptions([future])

    async def test_probe_result_is_cached_per_producer(self):
        _FAKE_LAST_SEQNO.clear()
        _FAKE_LAST_SEQNO[0] = 42
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            assert await writer._probe_server_seqno(0) == 42
            # A retired producer receives no further writes, so the answer is final: changing
            # what the server would say must not change the cached cut.
            _FAKE_LAST_SEQNO[0] = 99
            assert await writer._probe_server_seqno(0) == 42

            await writer.close(flush=False)

    async def test_repartition_task_deregisters_itself_when_done(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            async def noop(partition_id):
                return

            writer._on_partition_overloaded = noop
            writer._schedule_repartition(0)
            task = writer._repartition_tasks[0]
            await task
            await asyncio.sleep(0)

            # Left registered, a finished task would block every later signal for this partition.
            assert 0 not in writer._repartition_tasks
            await writer.close(flush=False)

    async def test_repartition_of_an_unknown_partition_is_a_no_op(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            driver = self._driver()
            writer = TopicWriterMultiAsyncIO(driver, self._settings())
            await writer.wait_init()
            describes = driver.describe_calls

            # Already retired by a sibling's event: nothing left to do, and re-describing would
            # only race the handler that did retire it.
            await writer._handle_repartition(99)

            assert driver.describe_calls == describes
            await writer.close(flush=False)

    async def test_failing_inflight_of_an_empty_partition_is_a_no_op(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()
            writer._fail_partition_inflight(0, RuntimeError("boom"))  # must not raise
            await writer.close(flush=False)

    async def test_idle_reaper_evicts_and_survives_a_failing_pass(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings(writer_idle_timeout_sec=3))
            await writer.write(PublicMessage(b"a", key="a"))
            assert 0 in writer._writers

            writer._last_write_at[0] = writer._loop.time() - 1000

            # One failing pass must not kill the reaper: it has to keep collecting later.
            failed = {"once": False}
            real_evict = writer._evict_idle_writers

            async def flaky():
                if not failed["once"]:
                    failed["once"] = True
                    raise RuntimeError("eviction failed")
                await real_evict()

            async def flaky_then_stop():
                await flaky()
                if failed["once"] and 0 not in writer._writers:
                    writer._closed = True  # end the reaper loop once it has done its job

            writer._evict_idle_writers = flaky_then_stop
            with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.asyncio.sleep", _no_sleep):
                await asyncio.wait_for(TopicWriterMultiAsyncIO._idle_reaper(weakref.ref(writer), 3), timeout=2)

            assert failed["once"]
            assert 0 not in writer._writers, "an idle sub-writer should have been closed"
            await writer.close(flush=False)

    async def test_idle_reaper_stops_when_the_writer_is_gone(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.asyncio.sleep", _no_sleep):
            # A dead weakref is how the reaper learns the writer was garbage collected; it must
            # end rather than keep a task alive forever.
            await asyncio.wait_for(TopicWriterMultiAsyncIO._idle_reaper(lambda: None, 3), timeout=2)

    async def test_a_busy_partition_is_never_evicted(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings(writer_idle_timeout_sec=3))
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            writer._last_write_at[0] = writer._loop.time() - 1000
            await writer._evict_idle_writers()

            # Closing it would strand the un-acked message on a dead session.
            assert 0 in writer._writers
            await writer.close(flush=False)
            _retrieve_exceptions([future])

    async def test_close_failure_on_exit_is_raised_only_on_a_clean_body(self):
        class CloseRaises(_FakeSubWriter):
            async def close(self, flush=True):
                raise RuntimeError("close failed")

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()
            writer._flush_impl = mock.AsyncMock(side_effect=RuntimeError("close failed"))
            writer.close = mock.AsyncMock(side_effect=RuntimeError("close failed"))

            with pytest.raises(RuntimeError, match="close failed"):
                await writer.__aexit__(None, None, None)

            # With an exception already travelling, the close failure must not replace it.
            await writer.__aexit__(TypeError, TypeError("original"), None)

    async def test_delete_survives_a_loop_that_cannot_schedule(self):
        """__del__ can run at interpreter shutdown, when scheduling no longer works."""
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()
            writer._loop = mock.Mock(is_closed=lambda: False, create_task=mock.Mock(side_effect=RuntimeError))

            writer.__del__()  # must not raise

            writer._closed = True

    async def test_close_survives_a_failing_flush(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()
            writer._flush_impl = mock.AsyncMock(side_effect=RuntimeError("flush failed"))

            # Refusing to close on a flush error would leak every stream the writer holds.
            with pytest.raises(RuntimeError, match="flush failed"):
                await writer.close()
            assert writer._closed

    async def test_repartition_cancellation_is_not_swallowed(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            async def cancelled(partition_id):
                raise asyncio.CancelledError

            # Cancellation means "we are shutting down", not "this partition failed": turning it
            # into a recovery attempt would restart work close() is trying to stop.
            writer._handle_repartition = cancelled
            with pytest.raises(asyncio.CancelledError):
                await writer._on_partition_overloaded(0)

            writer._handle_repartition = mock.AsyncMock(side_effect=RuntimeError("boom"))
            writer._recover_partition = cancelled
            with pytest.raises(asyncio.CancelledError):
                await writer._on_partition_overloaded(0)

            await writer.close(flush=False)

    async def test_recovery_after_a_failed_repartition_keeps_the_partition(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

            writer._handle_repartition = mock.AsyncMock(side_effect=RuntimeError("describe blew up"))
            await writer._on_partition_overloaded(0)

            # Repartition failed, but the partition is still ours, so the message is resent
            # rather than failed.
            assert 0 in writer._partitions
            assert not future.done()
            writer._writers[0].resolve_all()
            await asyncio.sleep(0)
            assert future.done()

            await writer.close(flush=False)

    async def test_migration_refuses_a_seqno_the_child_already_persisted(self):
        _FAKE_LAST_SEQNO.clear()
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()
            writer._server_init_seqno[2] = 100

            # Resending it anyway would be rejected by the child's writer as a duplicate seqno,
            # taking down the migration of everything behind it.
            conflict = writer._migration_conflict(2, 101, {101: mock.Mock()})
            assert isinstance(conflict, TopicWriterError)
            assert "seqno 101 is already in flight on partition 2" in str(conflict)

            conflict = writer._migration_conflict(2, 50, {})
            assert isinstance(conflict, TopicWriterError)
            assert "already persisted" in str(conflict)

            await writer.close(flush=False)

    async def test_idle_eviction_leaves_recently_used_writers_alone(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings(writer_idle_timeout_sec=1000))
            await writer.write(PublicMessage(b"a", key="a"))
            await asyncio.sleep(0)  # let the ack settle so the writer counts as idle
            assert not writer._inflight.get(0)

            await writer._evict_idle_writers()

            assert 0 in writer._writers, "a writer used a moment ago is not idle"
            await writer.close(flush=False)


def test_children_must_cover_the_parent_range():
    """Coverage decides whether a split may be committed to, so each way it can fail matters."""
    cover = TopicWriterMultiAsyncIO._children_cover_parent
    parent = _multi_partition(0, from_bound=b"", to_bound=b"")

    # A child with no range at all cannot be reconciled with a bounded parent.
    assert cover(parent, [_multi_partition(1, parents=[0])]) is False

    # A hole between the children: keys in it would fall back to the left sibling.
    assert (
        cover(
            parent,
            [
                _multi_partition(1, parents=[0], from_bound=b"", to_bound=b"\x40"),
                _multi_partition(2, parents=[0], from_bound=b"\x80", to_bound=b""),
            ],
        )
        is False
    )

    # A bounded parent fully tiled by its children.
    bounded = _multi_partition(0, from_bound=b"a", to_bound=b"m")
    assert (
        cover(
            bounded,
            [
                _multi_partition(1, parents=[0], from_bound=b"a", to_bound=b"f"),
                _multi_partition(2, parents=[0], from_bound=b"f", to_bound=b"m"),
            ],
        )
        is True
    )

    # The same parent left short: the tail of its range has no owner.
    assert cover(bounded, [_multi_partition(1, parents=[0], from_bound=b"a", to_bound=b"f")]) is False


class _AckOnChildInitSubWriter(_ControllableSubWriter):
    """Child sub-writer whose init settles the parent's outstanding ack.

    Models the real race: opening the child's session yields, and the parent's ack can land in
    that window -- after the migration decided to resend the message, but before it does.
    """

    parent_writer = None
    child_partition_id = None

    async def wait_init(self):
        # Only when the CHILD's own session is opened. The dedup-cut probe also opens a session
        # (unpinned, so no partition id); acking there would settle the message through the cut
        # instead of the race this is meant to reproduce.
        parent = type(self).parent_writer
        if parent is not None and self.partition_id == type(self).child_partition_id:
            type(self).parent_writer = None
            parent.resolve_all()
            await asyncio.sleep(0)
        return await super().wait_init()


@pytest.mark.asyncio
async def test_message_acked_while_opening_the_child_is_not_resent():
    """An ack that arrives mid-migration means the message is already written.

    Resending it would duplicate it, and the ack has already completed the caller's future, so
    the migration has to notice it lost ownership rather than push it again.
    """
    _FAKE_LAST_SEQNO.clear()
    mapping = {"a": 0}
    chooser = _KeyMapChooser(mapping)
    before = [_multi_partition(0), _multi_partition(1)]
    after = [
        _split_parent(0, children=[2, 3]),
        _multi_partition(1),
        _multi_partition(2, parents=[0]),
        _multi_partition(3, parents=[0]),
    ]
    driver = _MultiFakeDescribeDriver([before, after])
    settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx", partition_chooser=chooser)

    with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _AckOnChildInitSubWriter):
        writer = TopicWriterMultiAsyncIO(driver, settings)
        await writer.wait_init()
        future = await writer.write_with_ack_future(PublicMessage(b"a", key="a"))

        _AckOnChildInitSubWriter.parent_writer = writer._writers[0]
        _AckOnChildInitSubWriter.child_partition_id = 2
        mapping["a"] = 2
        await writer._on_partition_overloaded(0)

        assert future.done()
        assert future.exception() is None
        resent = [m.seqno for m in writer._writers[2].messages] if 2 in writer._writers else []
        assert resent == [], "a message acked mid-migration was resent anyway"

        await writer.close(flush=False)


@pytest.mark.asyncio
class TestTopicWriterMultiAsyncIOBranches:
    """The remaining decision points: the side of each branch that only a specific state reaches.

    Most of these are guards against resolving a caller's future twice. A future is settled once
    and raises if settled again, and that second attempt happens inside an ack callback where the
    exception would be swallowed and the message silently stuck, so the guards are load-bearing.
    """

    def _driver(self):
        return _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])

    def _settings(self, **kwargs):
        kwargs.setdefault("topic", "/local/topic")
        kwargs.setdefault("producer_id_prefix", "pfx")
        kwargs.setdefault("partition_chooser", _KeyMapChooser({"a": 0, "b": 1}))
        return MultiWriterSettings(**kwargs)

    def _settled_entry(self, writer, partition_id, seqno):
        """Put an already-resolved message into the in-flight map."""
        future = writer._loop.create_future()
        future.set_result(PublicWriteResult.Written(offset=1))
        entry = topic_writer_multi_asyncio._InflightMessage(
            message=PublicMessage(b"x", key="a"),
            user_future=future,
            seqno=seqno,
            partition_id=partition_id,
        )
        writer._inflight.setdefault(partition_id, {})[seqno] = entry
        return entry

    async def test_idle_eviction_can_be_switched_off(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings(writer_idle_timeout_sec=0))
            await writer.wait_init()

            # No reaper task at all, so nothing to cancel on close either.
            assert writer._reaper_task is None
            await writer.close(flush=False)

    async def test_describe_accepts_a_synchronous_driver(self):
        """The sync facade hands the sync driver to the same code, which returns a result
        directly instead of a coroutine."""

        class SyncDriver(_MultiFakeDescribeDriver):
            def __call__(self, request, stub, method, wrapper=None, *args, **kwargs):
                description = _PublicDescription([_multi_partition(0), _multi_partition(1)])

                class _Result:
                    def to_public(self):
                        return description

                return _Result()

        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(SyncDriver([[]]), self._settings())
            await writer.wait_init()

            assert set(writer._partitions) == {0, 1}
            await writer.close(flush=False)

    async def test_already_settled_futures_are_left_alone(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            # close(): a message whose ack arrived while close was collecting the pending set.
            self._settled_entry(writer, 0, 1)
            await writer.close(flush=False)

            writer2 = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer2.wait_init()
            entry = self._settled_entry(writer2, 0, 1)
            # An unusable partition must not try to fail a message that already succeeded.
            writer2._fail_partition_inflight(0, RuntimeError("boom"))
            assert entry.user_future.exception() is None
            await writer2.close(flush=False)

    async def test_settled_futures_survive_recovery_and_migration(self):
        _FAKE_LAST_SEQNO.clear()
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            # Below the cut on the recovery path: reported as written, but it already is.
            _FAKE_LAST_SEQNO[0] = 5
            entry = self._settled_entry(writer, 0, 3)
            await writer._recover_partition(0)
            assert entry.user_future.result().offset == 1, "the real ack must not be overwritten"

            # Same on the migration path.
            entry2 = self._settled_entry(writer, 1, 3)
            await writer._migrate_messages({1: 5})
            assert entry2.user_future.result().offset == 1

            await writer.close(flush=False)

    async def test_settled_futures_survive_a_failed_migration(self):
        _FAKE_LAST_SEQNO.clear()
        chooser = _KeyMapChooser({"a": 0})
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings(partition_chooser=chooser))
            await writer.wait_init()

            entry = self._settled_entry(writer, 0, 7)
            # Nothing owns the key any more: the tail is failed, but a settled message keeps its
            # successful result rather than being turned into an error after the fact.
            writer._chooser = _KeyMapChooser({})
            await writer._migrate_messages({0: 0})

            assert entry.user_future.exception() is None
            await writer.close(flush=False)

    async def test_conflicting_migration_leaves_a_settled_future_alone(self):
        _FAKE_LAST_SEQNO.clear()
        chooser = _KeyMapChooser({"a": 2})
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings(partition_chooser=chooser))
            await writer.wait_init()
            writer._partitions[2] = _multi_partition(2)

            entry = self._settled_entry(writer, 0, 3)
            # Set it where the fake reports it from: opening the child's writer would otherwise
            # overwrite _server_init_seqno with what its init returns.
            _FAKE_LAST_SEQNO[2] = 100  # the child already persisted past this seqno

            await writer._migrate_messages({0: 0})

            assert entry.user_future.exception() is None
            await writer.close(flush=False)

    async def test_recovery_is_skipped_for_an_already_retired_partition(self):
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            writer._handle_repartition = mock.AsyncMock(side_effect=RuntimeError("boom"))
            writer._partitions.pop(0)  # retired by a sibling's event while we were failing

            # Recreating a sub-writer for it would resurrect a partition we already gave up.
            await writer._on_partition_overloaded(0)

            assert 0 not in writer._writers
            await writer.close(flush=False)

    async def test_repartition_ignores_unknown_parents_and_known_children(self):
        before = [_multi_partition(0), _multi_partition(1)]
        # The child lists a parent we never held, and both children are already in our view.
        after = [
            _split_parent(0, children=[2, 3]),
            _multi_partition(1),
            _multi_partition(2, parents=[0, 99]),
            _multi_partition(3, parents=[0]),
        ]
        driver = _MultiFakeDescribeDriver([before, after])
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _FakeSubWriter):
            writer = TopicWriterMultiAsyncIO(driver, self._settings())
            await writer.wait_init()
            writer._partitions[2] = _multi_partition(2)
            writer._partitions[3] = _multi_partition(3)

            await writer._on_partition_overloaded(0)

            assert set(writer._partitions) == {1, 2, 3}
            await writer.close(flush=False)

    async def test_a_late_ack_does_not_resolve_a_settled_message_twice(self):
        """Both ack paths must tolerate a future that is already finished.

        A message can be completed by a dedup cut or by close() while its sub-writer ack is still
        on its way. Setting a result twice raises, and this runs inside a done-callback where the
        exception would be swallowed -- leaving a message that looks in flight forever.
        """
        with mock.patch("ydb._topic_writer.topic_writer_multi_asyncio.WriterAsyncIO", _ControllableSubWriter):
            writer = TopicWriterMultiAsyncIO(self._driver(), self._settings())
            await writer.wait_init()

            for seqno, outcome in ((1, "success"), (2, "failure")):
                entry = self._settled_entry(writer, 0, seqno)
                sub_future = writer._loop.create_future()
                entry.sub_future = sub_future
                writer._attach_ack(entry)

                if outcome == "success":
                    sub_future.set_result(PublicWriteResult.Written(offset=9))
                else:
                    sub_future.set_exception(RuntimeError("too late"))
                await asyncio.sleep(0)

                # The original outcome stands, and the message is no longer in flight.
                assert entry.user_future.result().offset == 1
                assert seqno not in writer._inflight.get(0, {})

            await writer.close(flush=False)


def test_overlapping_children_do_not_extend_the_covered_range():
    """A child contained in what is already covered adds nothing.

    Letting it move the cursor would make an incomplete set look complete and retire a parent
    whose range still has an unowned tail.
    """
    cover = TopicWriterMultiAsyncIO._children_cover_parent
    parent = _multi_partition(0, from_bound=b"", to_bound=b"")

    assert (
        cover(
            parent,
            [
                _multi_partition(1, parents=[0], from_bound=b"", to_bound=b"\x80"),
                _multi_partition(2, parents=[0], from_bound=b"\x40", to_bound=b"\x60"),
            ],
        )
        is False
    )


def test_bound_chooser_keeps_existing_message_metadata():
    chooser = PublicPartitionByKeyBound()
    chooser.add_partitions([PublicDescribeTopicResult.PartitionInfo(0, True, [], [], None, None)])
    message = PublicMessage(b"x", key="user-42", metadata_items={"trace": b"abc"})

    chooser.choose_partition(message)

    assert message.metadata_items["trace"] == b"abc", "routing must not drop the caller's metadata"
    assert PARTITION_KEY_METADATA_KEY in message.metadata_items


@pytest.mark.asyncio
class TestTopicWriterMultiAsyncIORegressions:
    @pytest.fixture(autouse=True)
    def reset_subwriters(self, monkeypatch):
        _FAKE_LAST_SEQNO.clear()
        _FAKE_HANGING_INIT_PARTITIONS.clear()
        monkeypatch.setattr(topic_writer_multi_asyncio, "_REPARTITION_DISCOVER_DELAY", 0)
        monkeypatch.setattr(topic_writer_multi_asyncio, "_WRITER_INIT_TIMEOUT", 0.01)
        yield
        _FAKE_LAST_SEQNO.clear()
        _FAKE_HANGING_INIT_PARTITIONS.clear()

    def settings(self, **kwargs):
        return MultiWriterSettings(
            topic="/local/topic",
            producer_id_prefix="pfx",
            partition_chooser=PublicPartitionByKeyBound(key_hasher=lambda key: key.encode()),
            writer_idle_timeout_sec=0,
            **kwargs,
        )

    def partitions(self):
        parent = _multi_partition(0, from_bound=b"", to_bound=b"")
        left = _multi_partition(1, parents=[0], from_bound=b"", to_bound=b"m")
        right = _multi_partition(2, parents=[0], from_bound=b"m", to_bound=b"")
        return parent, left, right

    def merge_partitions(self):
        before = [
            _multi_partition(0, from_bound=b"", to_bound=b"m"),
            _multi_partition(1, from_bound=b"m", to_bound=b""),
        ]
        return before, [_multi_partition(2, parents=[0, 1], from_bound=b"", to_bound=b"")]

    @pytest.mark.parametrize("bounded", [False, True])
    async def test_builtin_routing_requires_key_and_accepts_explicit_empty_key(self, monkeypatch, bounded):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)
        partition = self.partitions()[0] if bounded else _multi_partition(0)
        driver = _MultiFakeDescribeDriver([[partition]])
        async with TopicWriterMultiAsyncIO(driver, MultiWriterSettings(topic="/local/topic")) as writer:
            with pytest.raises(TopicWriterError, match="partition key is required"):
                await writer.write(b"missing")
            assert not writer._writers
            await writer.write_with_ack(PublicMessage(b"empty", key=""))
            assert [m.data for m in writer._writers[0].messages] == [b"empty"]

    async def test_custom_chooser_can_route_unkeyed_messages(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)

        class MetadataChooser(_KeyMapChooser):
            def choose_partition(self, message):
                return int(message.metadata_items["partition"])

        driver = _MultiFakeDescribeDriver([[_multi_partition(0), _multi_partition(1)]])
        settings = MultiWriterSettings(topic="/local/topic", partition_chooser=MetadataChooser({}))
        async with TopicWriterMultiAsyncIO(driver, settings) as writer:
            await writer.write_with_ack(PublicMessage(b"data", metadata_items={"partition": "1"}))
            assert set(writer._writers) == {1}

    @pytest.mark.parametrize("limit", [{"max_buffer_messages": 1}, {"max_buffer_size_bytes": 100}])
    async def test_global_buffer_limits_across_partitions(self, monkeypatch, limit):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _ControllableSubWriter)
        _, left, right = self.partitions()
        writer = TopicWriterMultiAsyncIO(
            _MultiFakeDescribeDriver([[left, right]]), self.settings(buffer_wait_timeout_sec=0, **limit)
        )
        try:
            # Metadata alone is enough to cross the soft byte limit.
            ack = await writer.write_with_ack_future(PublicMessage(b"a", key="a", metadata_items={"tag": "x" * 100}))
            ack.cancel()
            with pytest.raises(TopicWriterBufferFullError):
                await writer.write(PublicMessage(b"other", key="z"))
            assert set(writer._writers) == {1}
            writer._writers[1].resolve_all()
            await writer.flush()
            other = await writer.write_with_ack_future(PublicMessage(b"other", key="z"))
            writer._writers[2].resolve_all()
            await other
        finally:
            await writer.close(flush=False)

    async def test_global_buffer_wakes_competing_partitions_one_slot_at_a_time(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _ControllableSubWriter)
        _, left, right = self.partitions()
        writer = TopicWriterMultiAsyncIO(
            _MultiFakeDescribeDriver([[left, right]]), self.settings(max_buffer_messages=1)
        )
        waiting = []
        try:
            await writer.write(PublicMessage(b"first", key="a"))
            waiting = [asyncio.create_task(writer.write(PublicMessage(key, key=key))) for key in ("b", "z")]
            await asyncio.sleep(0)
            assert not any(task.done() for task in waiting)
            writer._writers[1].resolve_all()
            done, pending = await asyncio.wait(waiting, timeout=1, return_when=asyncio.FIRST_COMPLETED)
            assert len(done) == len(pending) == 1
            for subwriter in writer._writers.values():
                subwriter.resolve_all()
            await asyncio.wait_for(asyncio.gather(*waiting), 1)
            assert sum(len(subwriter.messages) for subwriter in writer._writers.values()) == 3
        finally:
            await writer.close(flush=False)
            await asyncio.gather(*waiting, return_exceptions=True)

    @pytest.fixture
    def opened_streams(self, monkeypatch):
        opened = asyncio.Queue()
        monkeypatch.setattr(topic_writer_multi_asyncio, "_WRITER_INIT_TIMEOUT", 5)

        async def create(*args, **kwargs):
            stream = TestWriterAsyncIOReconnector.StreamWriterMock()
            opened.put_nowait(stream)
            return stream

        monkeypatch.setattr(WriterAsyncIOStream, "create", create)
        return opened

    @pytest.mark.parametrize("flush", [True, False])
    async def test_close_rejects_new_and_waiting_writes(self, opened_streams, flush):
        parent, _, _ = self.partitions()
        writer = TopicWriterMultiAsyncIO(
            _MultiFakeDescribeDriver([[parent]]), self.settings(max_buffer_messages=1, codec=PublicCodec.RAW)
        )
        accepted = await writer.write_with_ack_future(PublicMessage(b"first", key="a"))
        stream = await opened_streams.get()
        waiting = asyncio.create_task(writer.write(PublicMessage(b"waiting", key="b")))
        await asyncio.sleep(0)
        assert not waiting.done()
        closing = asyncio.create_task(writer.close(flush=flush))
        try:
            await asyncio.sleep(0)
            with pytest.raises(TopicWriterClosedError):
                await asyncio.wait_for(writer.write(b"late"), 1)
            if flush:
                assert not closing.done()
                stream.from_server.put_nowait(TestWriterAsyncIOReconnector().make_default_ack_message(1))
                await asyncio.wait_for(accepted, 1)
            await asyncio.wait_for(closing, 1)
            with pytest.raises(TopicWriterClosedError):
                await asyncio.wait_for(waiting, 1)
            if not flush:
                assert isinstance(accepted.exception(), TopicWriterStopped)
            assert stream._closed
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            await writer.close(flush=False)

    async def test_batch_stops_at_full_buffer_and_delivers_accepted_prefix(self, opened_streams):
        _, left, right = self.partitions()
        settings = self.settings(max_buffer_messages=1, buffer_wait_timeout_sec=0, codec=PublicCodec.RAW)
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[left, right]]), settings)
        try:
            batch = [
                PublicMessage(b"accepted", key="a"),
                PublicMessage(b"buffer full", key="b"),
                PublicMessage(b"another partition", key="z"),
            ]
            with pytest.raises(TopicWriterBufferFullError):
                await asyncio.wait_for(writer.write(batch), 1)

            stream = await asyncio.wait_for(opened_streams.get(), 1)
            sent = await asyncio.wait_for(stream.from_client.get(), 1)
            assert [message.data for message in sent] == [b"accepted"]
            stream.from_server.put_nowait(TestWriterAsyncIOReconnector().make_default_ack_message(sent[0].seq_no))
            await asyncio.wait_for(writer.flush(), 1)
            assert stream.from_client.empty()
            assert opened_streams.empty()
        finally:
            await writer.close(flush=False)

    async def test_retry_manual_seqno_after_full_buffer(self, opened_streams):
        parent, _, _ = self.partitions()
        settings = self.settings(
            auto_seqno=False, max_buffer_messages=1, buffer_wait_timeout_sec=0, codec=PublicCodec.RAW
        )
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), settings)
        try:
            first = await writer.write_with_ack_future(PublicMessage(b"a", seqno=1, key="a"))
            stream = await opened_streams.get()
            with pytest.raises(TopicWriterError, match="must increase"):
                await writer.write(PublicMessage(b"duplicate", seqno=1, key="a"))
            second = PublicMessage(b"b", seqno=2, key="b")
            with pytest.raises(TopicWriterBufferFullError):
                await writer.write(second)
            stream.from_server.put_nowait(TestWriterAsyncIOReconnector().make_default_ack_message(1))
            await asyncio.wait_for(first, 1)
            retry = await writer.write_with_ack_future(second)
            stream.from_server.put_nowait(TestWriterAsyncIOReconnector().make_default_ack_message(2))
            await asyncio.wait_for(retry, 1)
            with pytest.raises(TopicWriterError, match="must increase"):
                await writer.write(second)
        finally:
            await writer.close(flush=False)

    async def test_split_while_waiting_for_buffer_space(self, opened_streams):
        parent, left, right = self.partitions()
        driver = _MultiFakeDescribeDriver([[parent], [left, right]])
        writer = TopicWriterMultiAsyncIO(driver, self.settings(max_buffer_messages=1, codec=PublicCodec.RAW))
        try:
            first = await writer.write_with_ack_future(PublicMessage(b"one", key="a"))
            parent_stream = await opened_streams.get()
            waiting = asyncio.create_task(writer.write_with_ack(PublicMessage(b"two", key="a")))
            await asyncio.sleep(0)
            assert not waiting.done()
            parent_stream.from_server.put_nowait(issues.Overloaded("inactive partition"))
            await asyncio.wait_for(opened_streams.get(), 1)  # retired producer's seqno probe
            child = await asyncio.wait_for(opened_streams.get(), 1)
            for seqno, data in [(1, b"one"), (2, b"two")]:
                messages = await asyncio.wait_for(child.from_client.get(), 1)
                assert [(m.seq_no, m.data) for m in messages] == [(seqno, data)]
                child.from_server.put_nowait(TestWriterAsyncIOReconnector().make_default_ack_message(seqno))
            await asyncio.wait_for(asyncio.gather(first, waiting), 1)
        finally:
            await writer.close(flush=False)

    async def test_cancelled_write_leaves_merge_running(self, monkeypatch):
        probe_started = asyncio.Event()
        release_probe = asyncio.Event()

        class MergingWriter(_FakeSubWriter):
            async def wait_init(self):
                if self.partition_id == 1:
                    raise asyncio.TimeoutError
                if self.partition_id is None:
                    probe_started.set()
                    await release_probe.wait()
                return await super().wait_init()

            async def _write_routed_message(self, message):
                if self.partition_id == 0:
                    return asyncio.get_running_loop().create_future()
                return await super()._write_routed_message(message)

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", MergingWriter)
        monkeypatch.setattr(topic_writer_multi_asyncio, "_WRITER_INIT_TIMEOUT", 5)
        before, after = self.merge_partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([before, after]), self.settings())
        try:
            accepted = await writer.write_with_ack_future(PublicMessage(b"accepted", key="a"))
            discovering = asyncio.create_task(writer.write(PublicMessage(b"cancelled", key="z")))
            await asyncio.wait_for(probe_started.wait(), 1)
            discovering.cancel()
            with pytest.raises(asyncio.CancelledError):
                await discovering
            release_probe.set()
            await asyncio.wait_for(accepted, 1)
            await asyncio.wait_for(writer.flush(), 1)
            assert [m.data for m in writer._writers[2].messages] == [b"accepted"]
        finally:
            release_probe.set()
            await writer.close(flush=False)

    @pytest.mark.parametrize("server_seqno,invalid_seqno", [(0, -1), (0, 9), (0, 10), (30, 29), (30, 30)])
    async def test_manual_seqnos_increase_across_partitions_and_known_history(
        self, monkeypatch, server_seqno, invalid_seqno
    ):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _SeqnoGuardSubWriter)
        before, _ = self.merge_partitions()
        _FAKE_LAST_SEQNO[1] = server_seqno
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([before]), self.settings(auto_seqno=False))
        futures = []
        try:
            first = PublicMessage(b"first", key="a", seqno=10)
            futures.append(await writer.write_with_ack_future(first))
            writer._writers[0].resolve_all()
            await futures[0]

            invalid = PublicMessage(b"invalid", key="z", seqno=invalid_seqno)
            with pytest.raises(TopicWriterError, match="must increase across the whole multi-writer"):
                await writer.write_with_ack_future(invalid)
            assert not writer._inflight.get(1)
            assert writer._writers[1].messages == []
            assert invalid.seqno == invalid_seqno

            next_seqno = max(10, server_seqno) + 10
            following = PublicMessage(b"next", key="z", seqno=next_seqno)
            futures.append(await writer.write_with_ack_future(following))
            assert [message.seqno for message in writer._writers[1].messages] == [next_seqno]
            assert first.seqno == 10
            assert following.seqno == next_seqno
            writer._writers[1].resolve_all()
            await asyncio.gather(*futures)
            await writer.flush()
        finally:
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    @pytest.mark.parametrize("seqno", [None, 0])
    async def test_auto_seqno_accepts_an_unset_number_like_the_single_writer(self, monkeypatch, seqno):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)
        parent, _, _ = self.partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), self.settings())
        message = PublicMessage(b"data", key="a", seqno=seqno)
        try:
            await writer.write_with_ack(message)
            assert writer._writers[0].messages[0].seqno == 1
            assert message.seqno == seqno
        finally:
            await writer.close(flush=False)

    @pytest.mark.parametrize("trigger", [0, 1])
    @pytest.mark.parametrize("auto_seqno", [False, True])
    @pytest.mark.parametrize("cuts,expected", [({}, [1, 2, 3, 4]), ({0: 2}, [1, 3, 4]), ({1: 3}, [2, 4])])
    async def test_merge_orders_all_parent_tails_after_individual_cuts(
        self, monkeypatch, trigger, auto_seqno, cuts, expected
    ):
        stopped = set()
        probed = set()

        class GuardedWriter(_SeqnoGuardSubWriter):
            async def close(self, flush=True):
                if self.partition_id in (0, 1):
                    stopped.add(self.partition_id)
                await super().close(flush)

            async def wait_init(self):
                if self.partition_id is None:
                    assert stopped == {0, 1}
                    probed.add(self.producer_partition_id)
                return await super().wait_init()

            async def _write_routed_message(self, message):
                if self.partition_id == 2:
                    assert probed == {0, 1}
                return await super()._write_routed_message(message)

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", GuardedWriter)
        before, after = self.merge_partitions()
        writer = TopicWriterMultiAsyncIO(
            _MultiFakeDescribeDriver([before, after]), self.settings(auto_seqno=auto_seqno, max_buffer_messages=4)
        )
        futures = []
        try:
            for seqno, key in enumerate(["z", "a", "z", "a"], 1):
                message = PublicMessage(key, key=key, seqno=None if auto_seqno else seqno)
                futures.append(await writer.write_with_ack_future(message))
            _FAKE_LAST_SEQNO.update(cuts)
            await writer._on_partition_overloaded(trigger)
            assert set(writer._partitions) == {2}
            assert [message.seqno for message in writer._writers[2].messages] == expected
            assert writer._buffer.messages == len(expected)
            for seqno, future in enumerate(futures, 1):
                if seqno not in expected:
                    assert future.result().offset == -1
            writer._writers[2].resolve_all()
            assert all(isinstance(result, PublicWriteResult.Written) for result in await asyncio.gather(*futures))
            assert writer._buffer.messages == 0
        finally:
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    async def test_merge_serializes_new_writes_and_sibling_recovery(self, monkeypatch):
        opening = asyncio.Event()
        release = asyncio.Event()

        class DelayedChild(_SeqnoGuardSubWriter):
            async def wait_init(self):
                if self.partition_id == 2:
                    opening.set()
                    await release.wait()
                return await super().wait_init()

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", DelayedChild)
        monkeypatch.setattr(topic_writer_multi_asyncio, "_WRITER_INIT_TIMEOUT", 1)
        before, after = self.merge_partitions()
        driver = _MultiFakeDescribeDriver([before, after])
        writer = TopicWriterMultiAsyncIO(driver, self.settings())
        futures = [await writer.write_with_ack_future(PublicMessage(key, key=key)) for key in ["z", "a"]]
        recovery = asyncio.create_task(writer._on_partition_overloaded(0))
        tasks = [recovery]
        try:
            await asyncio.wait_for(opening.wait(), 1)
            new_write = asyncio.create_task(writer.write_with_ack_future(PublicMessage(b"new", key="a")))
            sibling = asyncio.create_task(writer._on_partition_overloaded(1))
            tasks.extend([new_write, sibling])
            await asyncio.sleep(0)
            assert not new_write.done()
            release.set()
            await asyncio.wait_for(asyncio.gather(recovery, sibling), 1)
            futures.append(await new_write)
            assert driver.describe_calls == 2
            assert [message.seqno for message in writer._writers[2].messages] == [1, 2, 3]
            writer._writers[2].resolve_all()
            await asyncio.wait_for(asyncio.gather(*futures), 1)
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    @pytest.mark.parametrize("fail_at", [1, 3])
    async def test_merge_admission_failure_settles_all_remaining_parent_tails(self, monkeypatch, fail_at):
        class RejectingChild(_SeqnoGuardSubWriter):
            async def _write_routed_message(self, message):
                if self.partition_id == 2 and message.seqno == fail_at:
                    raise TopicWriterError("child admission failed")
                return await super()._write_routed_message(message)

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", RejectingChild)
        before, after = self.merge_partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([before, after]), self.settings())
        futures = [await writer.write_with_ack_future(PublicMessage(key, key=key)) for key in ["z", "a", "z", "a"]]
        try:
            await writer._on_partition_overloaded(0)
            child = writer._writers[2]
            assert [message.seqno for message in child.messages] == list(range(1, fail_at))
            assert not writer._inflight.get(0)
            assert not writer._inflight.get(1)
            child.resolve_all()
            results = await asyncio.wait_for(asyncio.gather(*futures, return_exceptions=True), 1)
            assert all(isinstance(result, PublicWriteResult.Written) for result in results[: fail_at - 1])
            assert all(isinstance(result, TopicWriterError) for result in results[fail_at - 1 :])
            with pytest.raises(TopicWriterError, match="child admission failed"):
                await writer.flush()
        finally:
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    @pytest.mark.parametrize("failed_parent", [0, 1])
    async def test_merge_probe_failure_does_not_start_partial_transfer(self, monkeypatch, failed_parent):
        class FailingProbe(_SeqnoGuardSubWriter):
            async def wait_init(self):
                if self.partition_id is None and self.producer_partition_id == failed_parent:
                    raise TopicWriterError("probe failed")
                return await super().wait_init()

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", FailingProbe)
        before, after = self.merge_partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([before, after]), self.settings())
        futures = [await writer.write_with_ack_future(PublicMessage(key, key=key)) for key in ["z", "a"]]
        try:
            await writer._on_partition_overloaded(0)
            assert not writer._writers
            results = await asyncio.wait_for(asyncio.gather(*futures, return_exceptions=True), 1)
            assert all(isinstance(result, TopicWriterError) for result in results)
            assert not writer._inflight
        finally:
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    @pytest.mark.parametrize("split_during_init", [False, True])
    async def test_merge_followed_by_split_preserves_both_parent_tails(self, monkeypatch, split_during_init):
        class SplittingChild(_SeqnoGuardSubWriter):
            async def wait_init(self):
                if self.partition_id == 2:
                    raise TopicWriterPartitionSplitError
                return await super().wait_init()

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", SplittingChild)
        before, merged = self.merge_partitions()
        after = [
            _split_parent(0, [2]),
            _split_parent(1, [2]),
            _split_parent(2, [3, 4], parents=[0, 1]),
            _multi_partition(3, parents=[2], from_bound=b"", to_bound=b"m"),
            _multi_partition(4, parents=[2], from_bound=b"m", to_bound=b""),
        ]
        descriptions = [before] + ([merged] if split_during_init else []) + [after]
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver(descriptions), self.settings())
        futures = [await writer.write_with_ack_future(PublicMessage(key, key=key)) for key in ["z", "a", "z", "a"]]
        try:
            await writer._on_partition_overloaded(0)
            assert set(writer._partitions) == {3, 4}
            assert [message.seqno for message in writer._writers[3].messages] == [2, 4]
            assert [message.seqno for message in writer._writers[4].messages] == [1, 3]
            for subwriter in writer._writers.values():
                subwriter.resolve_all()
            await asyncio.wait_for(asyncio.gather(*futures), 1)
        finally:
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    async def test_merge_discovers_all_connected_parents_and_their_other_children(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _SeqnoGuardSubWriter)
        before = [
            _multi_partition(0, from_bound=b"", to_bound=b"g"),
            _multi_partition(1, from_bound=b"g", to_bound=b"t"),
            _multi_partition(2, from_bound=b"t", to_bound=b""),
        ]
        after = [
            _split_parent(0, [6]),
            _split_parent(1, [4, 5]),
            _split_parent(2, [7]),
            _split_parent(4, [6], parents=[1]),
            _split_parent(5, [7], parents=[1]),
            _multi_partition(6, parents=[0, 4], from_bound=b"", to_bound=b"m"),
            _multi_partition(7, parents=[5, 2], from_bound=b"m", to_bound=b""),
        ]
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([before, after]), self.settings())
        futures = [await writer.write_with_ack_future(PublicMessage(key, key=key)) for key in ["z", "a", "h", "q", "i"]]
        try:
            await writer._on_partition_overloaded(0)
            assert set(writer._partitions) == {6, 7}
            assert [message.seqno for message in writer._writers[6].messages] == [2, 3, 5]
            assert [message.seqno for message in writer._writers[7].messages] == [1, 4]
            for subwriter in writer._writers.values():
                subwriter.resolve_all()
            await asyncio.wait_for(asyncio.gather(*futures), 1)
        finally:
            await writer.close(flush=False)
            _retrieve_exceptions(futures)

    @pytest.mark.parametrize("operation", ["wait_init", "write", "flush"])
    @pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
    async def test_interrupted_init_waiter_does_not_stop_writer(self, monkeypatch, operation, cancel):
        started = asyncio.Event()
        release = asyncio.Event()

        class DelayedDriver(_MultiFakeDescribeDriver):
            async def __call__(self, *args, **kwargs):
                started.set()
                await release.wait()
                return await super().__call__(*args, **kwargs)

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)
        parent, _, _ = self.partitions()
        driver = DelayedDriver([[parent]])
        writer = TopicWriterMultiAsyncIO(driver, self.settings())
        args = (PublicMessage(b"interrupted", key="a"),) if operation == "write" else ()
        waiter = asyncio.create_task(getattr(writer, operation)(*args))
        other_waiter = asyncio.create_task(writer.wait_init())
        try:
            await asyncio.wait_for(started.wait(), 1)
            if cancel:
                waiter.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await waiter
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(waiter, 0.01)

            assert not writer._init_task.done()
            assert not other_waiter.done()
            release.set()
            await asyncio.wait_for(other_waiter, 1)
            await writer.wait_init()
            result = await asyncio.wait_for(writer.write_with_ack(PublicMessage(b"accepted", key="a")), 1)
            assert isinstance(result, PublicWriteResult.Written)
            assert [message.data for message in writer._writers[0].messages] == [b"accepted"]
            assert driver.describe_calls == 1
        finally:
            release.set()
            waiter.cancel()
            other_waiter.cancel()
            await asyncio.gather(waiter, other_waiter, return_exceptions=True)
            await writer.close(flush=False)

    async def test_close_waits_for_shared_init_cancellation(self):
        started = asyncio.Event()
        cleaned_up = asyncio.Event()

        class DelayedDriver(_MultiFakeDescribeDriver):
            async def __call__(self, *args, **kwargs):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    cleaned_up.set()

        writer = TopicWriterMultiAsyncIO(DelayedDriver([[]]), self.settings())
        waiter = asyncio.create_task(writer.wait_init())
        try:
            await asyncio.wait_for(started.wait(), 1)
            await writer.close(flush=False)
            assert cleaned_up.is_set()
            assert writer._init_task.cancelled()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert not writer._partitions
        finally:
            await writer.close(flush=False)
            await asyncio.gather(writer._init_task, waiter, return_exceptions=True)

    async def test_shared_init_error_reaches_all_waiters(self):
        started = asyncio.Event()
        release = asyncio.Event()

        class FailingDriver(_MultiFakeDescribeDriver):
            async def __call__(self, *args, **kwargs):
                started.set()
                await release.wait()
                raise issues.Unavailable("describe failed")

        writer = TopicWriterMultiAsyncIO(FailingDriver([[]]), self.settings())
        waiters = [asyncio.create_task(writer.wait_init()) for _ in range(2)]
        try:
            await asyncio.wait_for(started.wait(), 1)
            release.set()
            for waiter in waiters:
                with pytest.raises(issues.Unavailable, match="describe failed"):
                    await waiter
            with pytest.raises(issues.Unavailable, match="describe failed"):
                await writer.wait_init()
        finally:
            release.set()
            await writer.close(flush=False)
            await asyncio.gather(*waiters, return_exceptions=True)

    @pytest.mark.parametrize("before_flush", [False, True])
    async def test_write_error_survives_removal_from_inflight(self, monkeypatch, before_flush):
        error = TopicWriterError("write rejected")

        class FailingWriter(_ControllableSubWriter):
            async def flush(self):
                for future in self.pending:
                    if not future.done():
                        future.set_exception(error)

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", FailingWriter)
        parent, _, _ = self.partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), self.settings())
        await writer.write(PublicMessage(b"payload", key="a"))
        subwriter = writer._writers[0]
        if before_flush:
            await subwriter.flush()
            await asyncio.sleep(0)
            assert not writer._inflight[0]

        with pytest.raises(TopicWriterError, match="write rejected"):
            await asyncio.wait_for(writer.flush(), 1)
        with pytest.raises(TopicWriterError, match="write rejected"):
            await asyncio.wait_for(writer.close(), 1)
        assert writer._closed
        assert subwriter.closed
        assert not writer._writers
        assert not writer._inflight

    async def test_context_manager_reports_write_errors_without_masking_body_errors(self, monkeypatch):
        class FailingWriter(_ControllableSubWriter):
            async def flush(self):
                for future in self.pending:
                    if not future.done():
                        future.set_exception(TopicWriterError("write rejected"))

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", FailingWriter)
        parent, _, _ = self.partitions()
        with pytest.raises(TopicWriterError, match="write rejected"):
            async with TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), self.settings()) as writer:
                await writer.write(PublicMessage(b"payload", key="a"))
        assert writer._closed

        with pytest.raises(ValueError, match="body failed"):
            async with TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), self.settings()) as writer:
                await writer.write(PublicMessage(b"payload", key="a"))
                raise ValueError("body failed")
        assert writer._closed

    @pytest.mark.parametrize("failure_index", [0, 1])
    @pytest.mark.parametrize("error_type", [TopicWriterBufferFullError, TopicWriterStopped])
    async def test_resend_admission_failure_settles_the_remaining_messages(
        self, monkeypatch, failure_index, error_type
    ):
        error = error_type() if error_type is TopicWriterStopped else error_type("buffer full")

        class FailingChild(_ControllableSubWriter):
            async def _write_routed_message(self, message):
                if self.partition_id == 1 and len(self.messages) == failure_index:
                    raise error
                return await super()._write_routed_message(message)

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", FailingChild)
        parent, left, right = self.partitions()
        writer = TopicWriterMultiAsyncIO(
            _MultiFakeDescribeDriver([[parent], [left, right]]),
            self.settings(max_buffer_messages=3, max_buffer_size_bytes=4096),
        )
        futures = [await writer.write_with_ack_future(PublicMessage(str(i), key="a")) for i in range(3)]
        await writer._on_partition_overloaded(0)
        writer._writers[1].resolve_all()
        results = await asyncio.wait_for(asyncio.gather(*futures, return_exceptions=True), 1)

        assert all(isinstance(result, PublicWriteResult.Written) for result in results[:failure_index])
        assert results[failure_index:] == [error] * (3 - failure_index)
        assert not any(writer._inflight.values())
        assert writer._buffer.messages == writer._buffer.bytes == 0
        with pytest.raises(error_type):
            await asyncio.wait_for(writer.flush(), 1)
        with pytest.raises(error_type):
            await asyncio.wait_for(writer.close(), 1)

    @pytest.mark.parametrize("split", [False, True])
    async def test_resend_uses_an_owned_snapshot(self, monkeypatch, split):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _ControllableSubWriter)
        parent, left, right = self.partitions()
        after = [left, right] if split else [parent]
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent], after]), self.settings())
        metadata = {"trace": b"original"}
        message = PublicMessage(b"original", key="a", metadata_items=metadata)
        future = await writer.write_with_ack_future(message)
        accepted = copy.deepcopy(writer._writers[0].messages[0])
        assert accepted.created_at is not None
        assert message.seqno is None
        assert message.created_at is None
        assert PARTITION_KEY_METADATA_KEY not in metadata
        message.data = b"changed"
        message.key = "z"
        message.seqno = 999
        metadata["trace"] = b"changed"

        await writer._on_partition_overloaded(0)
        subwriter = writer._writers[1 if split else 0]
        resent = subwriter.messages[0]
        assert (resent.data, resent.key, resent.seqno, resent.created_at, resent.metadata_items) == (
            accepted.data,
            accepted.key,
            accepted.seqno,
            accepted.created_at,
            accepted.metadata_items,
        )
        subwriter.resolve_all()
        await asyncio.wait_for(future, 1)
        await writer.close()

    async def test_created_at_validation_preserves_writer_settings(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)
        parent, _, _ = self.partitions()
        timestamp = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        message = PublicMessage(b"payload", key="a", created_at=timestamp)
        async with TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), self.settings()) as writer:
            with pytest.raises(TopicWriterError, match="auto_created_at"):
                await writer.write(message)
            assert not writer._writers
        async with TopicWriterMultiAsyncIO(
            _MultiFakeDescribeDriver([[parent]]), self.settings(auto_created_at=False)
        ) as writer:
            await writer.write_with_ack(message)
            assert writer._writers[0].messages[0].created_at == timestamp

    async def test_flush_reports_failure_while_another_partition_is_unavailable(self, monkeypatch):
        class FailingWriter(_ControllableSubWriter):
            async def flush(self):
                if self.partition_id == 1:
                    self.pending[0].set_exception(TopicWriterError("write rejected"))
                else:
                    await asyncio.Event().wait()

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", FailingWriter)
        _, left, right = self.partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[left, right]]), self.settings())
        await writer.write(PublicMessage(b"rejected", key="a"))
        pending = await writer.write_with_ack_future(PublicMessage(b"unavailable", key="z"))
        with pytest.raises(TopicWriterError, match="write rejected"):
            await asyncio.wait_for(writer.flush(), 1)
        assert not pending.done()
        with pytest.raises(TopicWriterError, match="write rejected"):
            await asyncio.wait_for(writer.close(), 1)
        assert isinstance(pending.exception(), TopicWriterStopped)

    @pytest.mark.parametrize("child_fails", [False, True])
    async def test_close_waits_for_child_ack_after_caller_times_out(self, monkeypatch, child_fails):
        flushing_parent = asyncio.Event()
        release_parent_flush = asyncio.Event()

        class SplitWriter(_ControllableSubWriter):
            async def flush(self):
                flushing_parent.set()
                await release_parent_flush.wait()

        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", SplitWriter)
        parent, left, right = self.partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent], [left, right]]), self.settings())
        ack = await writer.write_with_ack_future(PublicMessage(b"payload", key="a"))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ack, timeout=0)

        closing = asyncio.create_task(writer.close())
        try:
            await asyncio.wait_for(flushing_parent.wait(), timeout=1)
            await writer._on_partition_overloaded(0)
            child = writer._writers[1]
            assert [message.data for message in child.messages] == [b"payload"]
            release_parent_flush.set()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(closing), timeout=0.02)
            if child_fails:
                child.pending[0].set_exception(TopicWriterError("child write failed"))
                with pytest.raises(TopicWriterError, match="child write failed"):
                    await asyncio.wait_for(closing, timeout=1)
            else:
                child.resolve_all()
                await asyncio.wait_for(closing, timeout=1)
        finally:
            release_parent_flush.set()
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            await writer.close(flush=False)

    async def test_cancelling_flush_does_not_cancel_accepted_messages(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _ControllableSubWriter)
        parent, _, _ = self.partitions()
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver([[parent]]), self.settings())
        future = await writer.write_with_ack_future(PublicMessage(b"payload", key="a"))
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(writer.flush(), 0.01)
        assert not future.done()
        writer._writers[0].resolve_all()
        assert isinstance(await asyncio.wait_for(future, 1), PublicWriteResult.Written)
        await writer.close()

    @pytest.mark.parametrize("idle_eviction", [False, True])
    async def test_split_before_opening_a_subwriter_refreshes_routing(self, monkeypatch, idle_eviction):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _HangingInitSubWriter)
        parent, left, right = self.partitions()
        driver = _MultiFakeDescribeDriver([[parent], [left, right]])
        writer = TopicWriterMultiAsyncIO(driver, self.settings())
        await writer.wait_init()
        if idle_eviction:
            previous = await writer.write_with_ack_future(PublicMessage(b"previous", key="a"))
            writer._writers[0].resolve_all()
            await previous
            await writer._evict_idle_writers()
            assert not writer._writers
        _FAKE_HANGING_INIT_PARTITIONS.add(0)

        future = await asyncio.wait_for(writer.write_with_ack_future(PublicMessage(b"next", key="z")), 1)
        assert driver.describe_calls == 2
        assert set(writer._partitions) == {1, 2}
        writer._writers[2].resolve_all()
        await asyncio.wait_for(future, 1)
        await writer.close()

    async def test_single_auto_partition_without_bounds_waits_for_both_children(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)
        _, left, right = self.partitions()
        partial = [_split_parent(0, [1, 2]), left]
        complete = [*partial, right]
        driver = _MultiFakeDescribeDriver([[_multi_partition(0)], partial, complete])
        writer = TopicWriterMultiAsyncIO(driver, self.settings())
        await writer.wait_init()
        await writer._on_partition_overloaded(0)
        assert driver.describe_calls == 3
        assert set(writer._partitions) == {1, 2}
        await writer.write_with_ack(PublicMessage(b"right", key="z"))
        assert writer._writers[2].messages[0].data == b"right"
        await writer.close()

    async def test_init_waits_for_a_complete_partition_snapshot(self, monkeypatch):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _FakeSubWriter)
        _, left, right = self.partitions()
        driver = _MultiFakeDescribeDriver([[left], [left, right]])
        async with TopicWriterMultiAsyncIO(driver, self.settings()) as writer:
            await writer.wait_init()
            assert driver.describe_calls == 2
            await writer.write_with_ack(PublicMessage(b"right", key="z"))

    @pytest.mark.parametrize("split_during_init", [False, True])
    async def test_cascaded_splits_route_pending_messages_to_active_leaves(self, monkeypatch, split_during_init):
        monkeypatch.setattr(topic_writer_multi_asyncio, "WriterAsyncIO", _HangingInitSubWriter)
        parent, left, right = self.partitions()
        grandleft = _multi_partition(3, parents=[1], from_bound=b"", to_bound=b"g")
        grandright = _multi_partition(4, parents=[1], from_bound=b"g", to_bound=b"m")
        after = [_split_parent(0, [1, 2]), _split_parent(1, [3, 4], parents=[0]), right, grandleft, grandright]
        descriptions = [[parent]]
        if split_during_init:
            descriptions.append([left, right])
        descriptions.append(after)
        writer = TopicWriterMultiAsyncIO(_MultiFakeDescribeDriver(descriptions), self.settings())
        futures = [await writer.write_with_ack_future(PublicMessage(key, key=key)) for key in ["a", "h", "z"]]
        _FAKE_HANGING_INIT_PARTITIONS.update({0, 1})
        await asyncio.wait_for(writer._on_partition_overloaded(0), 1)
        assert set(writer._partitions) == {2, 3, 4}
        assert writer._writers[3].messages[0].key == "a"
        assert writer._writers[4].messages[0].key == "h"
        assert writer._writers[2].messages[0].key == "z"
        for subwriter in writer._writers.values():
            subwriter.resolve_all()
        await asyncio.wait_for(asyncio.gather(*futures), 1)
        await writer.close()


def test_writer_settings_reject_non_string_writer_name():
    with pytest.raises(TypeError, match="writer_name"):
        PublicWriterSettings(topic="/Root/events", writer_name=42)


@pytest.mark.parametrize(
    "client_class,writer_class_name",
    [("TopicClient", "TopicWriter"), ("TopicClientAsyncIO", "TopicWriterAsyncIO")],
)
def test_topic_clients_forward_writer_name(client_class, writer_class_name):
    from ydb import topic as topic_module

    client = object.__new__(getattr(topic_module, client_class))
    client._closed = False
    client._driver = mock.Mock()
    client._executor = mock.Mock()

    with mock.patch.object(topic_module, writer_class_name, return_value=mock.sentinel.writer) as writer_class:
        result = client.writer("/Root/events", writer_name="payments-writer")

    assert result is mock.sentinel.writer
    assert writer_class.call_args.args[1].writer_name == "payments-writer"
    client._closed = True


@pytest.mark.parametrize(
    "client_class,writer_class_name",
    [("TopicClient", "TopicTxWriter"), ("TopicClientAsyncIO", "TopicTxWriterAsyncIO")],
)
def test_topic_tx_clients_forward_writer_name(client_class, writer_class_name):
    from ydb import topic as topic_module

    client = object.__new__(getattr(topic_module, client_class))
    client._closed = False
    client._driver = mock.Mock()
    client._executor = mock.Mock()

    with mock.patch.object(topic_module, writer_class_name, return_value=mock.sentinel.writer) as writer_class:
        result = client.tx_writer(mock.sentinel.tx, "/Root/events", writer_name="payments-writer")

    assert result is mock.sentinel.writer
    settings = writer_class.call_args.kwargs.get("settings")
    if settings is None:
        settings = writer_class.call_args.args[2]
    assert settings.writer_name == "payments-writer"
    client._closed = True


def test_topic_writer_metrics_unit_lifecycle(monkeypatch):
    from ydb.observability import disable_metrics, enable_metrics, metrics as metrics_module
    from ydb.observability.metrics import (
        _NOOP_TOPIC_WRITER_METRICS,
        TOPIC_WRITER_BUFFER_LIMIT_BYTES,
        TOPIC_WRITER_BUFFER_USED_BYTES,
        TOPIC_WRITER_BUFFER_WAIT_DURATION,
        TOPIC_WRITER_COMPRESSION_DURATION,
        TOPIC_WRITER_MESSAGE_ACK_DURATION,
        TOPIC_WRITER_MESSAGE_PROCESSING_DURATION,
        TOPIC_WRITER_SENDING_BYTES,
        TOPIC_WRITER_SENDING_MESSAGES,
        TOPIC_WRITER_SENDING_OLDEST_AGE,
        TOPIC_WRITER_SESSION_ERRORS,
        TOPIC_WRITER_WRITTEN_MESSAGES,
        create_topic_writer_metrics,
    )

    class RecordingProvider:
        def __init__(self):
            self.adds = []
            self.records = []
            self.gauges = {}

        def add(self, name, value, attributes=None):
            self.adds.append((name, value, attributes))

        def record(self, name, value, attributes=None):
            self.records.append((name, value, attributes))

        def observe_gauge(self, name, callback):
            self.gauges[name] = callback

    def writer_observations(provider, name):
        return [
            (value, attributes)
            for value, attributes in provider.gauges[name]()
            if attributes.get("writer.name") == "coverage-writer"
        ]

    provider = RecordingProvider()
    monkeypatch.setattr(metrics_module.time, "monotonic", mock.Mock(return_value=20.0))
    disable_metrics()
    enable_metrics(provider)
    generation = metrics_module._writer_metrics_generation
    buffer = WriterBuffer(100, None, None)
    first = create_topic_writer_metrics(
        object(),
        topic="/Root/events",
        writer_name="coverage-writer",
        buffer=buffer,
    )
    replacement = None
    try:
        assert create_topic_writer_metrics(object(), "/Root/events", None) is _NOOP_TOPIC_WRITER_METRICS
        assert create_topic_writer_metrics(object(), "/Root/events", "") is _NOOP_TOPIC_WRITER_METRICS
        assert first.is_instrumented
        assert not _NOOP_TOPIC_WRITER_METRICS.is_instrumented

        first.record_sending_messages(2)
        first.record_sending_messages(0)
        first.record_sending_bytes(11)
        first.record_sending_bytes(0)
        first.record_written_messages(1)
        first.record_written_messages(0)
        first.record_session_error(issues.ConnectionLost("retry"), True)
        first.record_session_error(RuntimeError("no SDK status"), False)

        assert first.capture_buffer_wait_started_at() == (provider, generation, 20.0)
        assert first.capture_message_accepted_at() == (provider, generation, 20.0)
        assert first.capture_message_first_sent_at() == (provider, generation, 20.0)
        assert first.capture_compression_started_at() == (provider, generation, 20.0)
        assert first.capture_compression_provider() == (provider, generation)
        assert metrics_module.time.monotonic.call_count == 4

        first.record_buffer_wait_duration((provider, generation, 19.0))
        first.record_buffer_wait_duration(None)
        first.record_message_ack_duration((provider, generation, 18.0))
        first.record_message_ack_duration(None)
        first.record_compression_duration((provider, generation, 17.0), "gzip")
        first.record_compression_duration((provider, generation, 16.0), "gzip", ValueError("encode"))
        first.record_compression_duration(None, "gzip")
        first.record_compression_duration_value((provider, generation), 1.5, "gzip")
        first.record_compression_duration_value(None, 1.5, "gzip")
        first.record_message_processing_duration((provider, generation, 15.0), "gzip")
        first.record_message_processing_duration((provider, generation, 14.0), "gzip", ValueError("process"))
        first.record_message_processing_duration(None, "gzip")

        buffer.add(40, 1)
        assert [value for value, _ in writer_observations(provider, TOPIC_WRITER_BUFFER_USED_BYTES)] == [40]
        assert [value for value, _ in writer_observations(provider, TOPIC_WRITER_BUFFER_LIMIT_BYTES)] == [100]

        accepted_first = (provider, generation, 10.0)
        accepted_second = (provider, generation, 15.0)
        first.add_pending_messages(None, 1)
        first.add_pending_messages(accepted_first, 0)
        first.add_pending_messages(accepted_first, 1)
        first.add_pending_messages(accepted_first, 1)
        first.add_pending_messages(accepted_second, 1)
        assert [value for value, _ in writer_observations(provider, TOPIC_WRITER_SENDING_OLDEST_AGE)] == [10.0]

        first.complete_pending_message(accepted_first)
        first.complete_pending_message(accepted_first)
        assert [value for value, _ in writer_observations(provider, TOPIC_WRITER_SENDING_OLDEST_AGE)] == [5.0]
        first.complete_pending_message(accepted_first)
        first.clear_pending_messages()
        assert [value for value, _ in writer_observations(provider, TOPIC_WRITER_SENDING_OLDEST_AGE)] == [0.0]

        buffer.release(40)
        assert [value for value, _ in writer_observations(provider, TOPIC_WRITER_BUFFER_USED_BYTES)] == [0]
        first.close()
        first.close()
        first.add_pending_messages((provider, generation, 1.0), 1)
        assert writer_observations(provider, TOPIC_WRITER_BUFFER_USED_BYTES) == []

        replacement = create_topic_writer_metrics(
            object(),
            topic="/Root/events",
            writer_name="coverage-writer",
        )
        assert writer_observations(provider, TOPIC_WRITER_BUFFER_LIMIT_BYTES) == []
        replacement.close()

        assert {name for name, _, _ in provider.adds} == {
            TOPIC_WRITER_SENDING_MESSAGES,
            TOPIC_WRITER_SENDING_BYTES,
            TOPIC_WRITER_WRITTEN_MESSAGES,
            TOPIC_WRITER_SESSION_ERRORS,
        }
        assert {name for name, _, _ in provider.records} == {
            TOPIC_WRITER_BUFFER_WAIT_DURATION,
            TOPIC_WRITER_COMPRESSION_DURATION,
            TOPIC_WRITER_MESSAGE_ACK_DURATION,
            TOPIC_WRITER_MESSAGE_PROCESSING_DURATION,
        }
        error_records = [attributes for _, _, attributes in provider.records if attributes.get("outcome") == "error"]
        assert {attributes["error.type"] for attributes in error_records} == {"ValueError"}
        runtime_error_attributes = next(
            attributes
            for name, _, attributes in provider.adds
            if name == TOPIC_WRITER_SESSION_ERRORS and attributes["status_code"] == "unknown"
        )
        assert runtime_error_attributes["error.type"] == "transport_error"
        assert runtime_error_attributes["status_code"] == "unknown"
    finally:
        first.close()
        if replacement is not None:
            replacement.close()
        disable_metrics()


def test_topic_writer_metrics_noop_unit_paths():
    from ydb.observability import disable_metrics
    from ydb.observability.metrics import _NOOP_TOPIC_WRITER_METRICS, create_topic_writer_metrics

    disable_metrics()
    metrics = create_topic_writer_metrics(object(), "/Root/events", None, 100)
    assert metrics is _NOOP_TOPIC_WRITER_METRICS
    metrics.record_sending_messages(1)
    metrics.record_sending_bytes(1)
    metrics.record_written_messages(1)
    metrics.record_session_error(RuntimeError("ignored"), False)
    assert metrics.capture_buffer_wait_started_at() is None
    metrics.record_buffer_wait_duration(None)
    assert metrics.capture_message_accepted_at() is None
    metrics.add_pending_messages(None, 1)
    metrics.complete_pending_message(None)
    metrics.clear_pending_messages()
    assert metrics.capture_message_first_sent_at() is None
    metrics.record_message_ack_duration(None)
    assert metrics.capture_compression_started_at() is None
    assert metrics.capture_compression_provider() is None
    metrics.record_compression_duration(None, "gzip")
    metrics.record_compression_duration_value(None, 1.0, "gzip")
    metrics.record_message_processing_duration(None, "gzip")
    metrics.close()


def test_topic_writer_opentelemetry_instruments_unit_paths():  # noqa: C901
    from ydb.observability.metrics import (
        TOPIC_WRITER_BUFFER_LIMIT_BYTES,
        TOPIC_WRITER_BUFFER_USED_BYTES,
        TOPIC_WRITER_BUFFER_WAIT_DURATION,
        TOPIC_WRITER_COMPRESSION_DURATION,
        TOPIC_WRITER_MESSAGE_ACK_DURATION,
        TOPIC_WRITER_MESSAGE_PROCESSING_DURATION,
        TOPIC_WRITER_SENDING_BYTES,
        TOPIC_WRITER_SENDING_MESSAGES,
        TOPIC_WRITER_SENDING_OLDEST_AGE,
        TOPIC_WRITER_SESSION_ERRORS,
        TOPIC_WRITER_WRITTEN_MESSAGES,
    )
    from ydb.opentelemetry.metrics_plugin import OtelMetricsProvider

    class FakeInstrument:
        def __init__(self):
            self.calls = []

        def add(self, value, attributes=None):
            self.calls.append((value, attributes))

        def record(self, value, attributes=None):
            self.calls.append((value, attributes))

    class FakeMeter:
        def __init__(self):
            self.histograms = {}
            self.counters = {}
            self.gauges = {}

        def create_histogram(self, name, unit="", description="", **kwargs):
            instrument = FakeInstrument()
            self.histograms[name] = instrument
            return instrument

        def create_counter(self, name, unit="", description=""):
            instrument = FakeInstrument()
            self.counters[name] = instrument
            return instrument

        def create_up_down_counter(self, name, unit="", description=""):
            return FakeInstrument()

        def create_observable_up_down_counter(self, name, callbacks=None, unit="", description=""):
            self.gauges[name] = callbacks
            return FakeInstrument()

        def create_observable_gauge(self, name, callbacks=None, unit="", description=""):
            self.gauges[name] = callbacks
            return FakeInstrument()

    meter = FakeMeter()
    provider = OtelMetricsProvider(meter)
    assert {
        TOPIC_WRITER_BUFFER_WAIT_DURATION,
        TOPIC_WRITER_COMPRESSION_DURATION,
        TOPIC_WRITER_MESSAGE_ACK_DURATION,
        TOPIC_WRITER_MESSAGE_PROCESSING_DURATION,
    }.issubset(meter.histograms)
    assert {
        TOPIC_WRITER_SENDING_BYTES,
        TOPIC_WRITER_SENDING_MESSAGES,
        TOPIC_WRITER_SESSION_ERRORS,
        TOPIC_WRITER_WRITTEN_MESSAGES,
    }.issubset(meter.counters)

    provider.record(TOPIC_WRITER_MESSAGE_ACK_DURATION, 1.0, {"writer.name": "writer"})
    provider.add(TOPIC_WRITER_WRITTEN_MESSAGES, 1, {"writer.name": "writer"})
    for name in (
        TOPIC_WRITER_BUFFER_LIMIT_BYTES,
        TOPIC_WRITER_BUFFER_USED_BYTES,
        TOPIC_WRITER_SENDING_OLDEST_AGE,
    ):
        provider.observe_gauge(name, lambda: [(1, {"writer.name": "writer"})])

    assert set(meter.gauges) == {
        TOPIC_WRITER_BUFFER_LIMIT_BYTES,
        TOPIC_WRITER_BUFFER_USED_BYTES,
        TOPIC_WRITER_SENDING_OLDEST_AGE,
    }
    observations = meter.gauges[TOPIC_WRITER_BUFFER_USED_BYTES][0](None)
    assert [(observation.value, observation.attributes) for observation in observations] == [
        (1, {"writer.name": "writer"})
    ]
