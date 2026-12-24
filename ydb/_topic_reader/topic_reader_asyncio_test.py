import asyncio
import concurrent.futures
import copy
import datetime
import gc
import gzip
import multiprocessing
import threading
import typing
from collections import OrderedDict
from dataclasses import dataclass
from unittest import mock

import pytest

from ydb import issues
from ydb._grpc.grpcwrapper.common_utils import ServerStatus, SupportedDriverType
from ydb._grpc.grpcwrapper.ydb_topic import (
    Codec,
    OffsetsRange,
    StreamReadMessage,
    UpdateTokenRequest,
    UpdateTokenResponse,
)
from ydb._topic_common.test_helpers import (
    StreamMock,
    WaitConditionError,
    wait_condition,
    wait_for_fast,
)
from ydb.retries import BackoffSettings

from . import datatypes, topic_reader_asyncio
from .datatypes import PublicBatch, PublicMessage
from .topic_reader import PublicReaderSettings
from .topic_reader_asyncio import (
    ReaderReconnector,
    ReaderStream,
    TopicReaderError,
    TopicReaderStreamClosedError,
)

# Workaround for good IDE and universal for runtime
if typing.TYPE_CHECKING:
    from ydb._grpc.v4.protos import ydb_status_codes_pb2
else:
    from ydb._grpc.common.protos import ydb_status_codes_pb2

from ydb._constants import DEFAULT_INITIAL_RESPONSE_TIMEOUT
from ydb.observability.metrics import TopicReaderMetrics


@pytest.fixture(autouse=True)
def handle_exceptions(event_loop):
    def handler(loop, context):
        print(context)

    event_loop.set_exception_handler(handler)


@pytest.fixture
def default_executor():
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="decoder_executor")
    yield executor
    executor.shutdown()


def stub_partition_session(id: int = 0, ended: bool = False):
    partition_session = datatypes.PartitionSession(
        id=id,
        state=datatypes.PartitionSession.State.Active,
        topic_path="asd",
        partition_id=1,
        committed_offset=0,
        reader_reconnector_id=415,
        reader_stream_id=513,
    )

    if ended:
        partition_session.end()

    return partition_session


def stub_message(id: int):
    return PublicMessage(
        seqno=id,
        created_at=datetime.datetime(2023, 3, 18, 14, 15),
        message_group_id="",
        session_metadata={},
        offset=0,
        written_at=datetime.datetime(2023, 3, 18, 14, 15),
        producer_id="",
        data=id,
        metadata_items={},
        _partition_session=stub_partition_session(),
        _commit_start_offset=0,
        _commit_end_offset=1,
    )


def test_partially_initialized_public_reader_does_not_schedule_close():
    reader = object.__new__(topic_reader_asyncio.PublicAsyncIOReader)
    reader._closed = False
    reader._log_prefix = "topic reader"
    reader._loop = mock.Mock()
    reader._loop.is_closed.return_value = False
    reader._loop.is_running.return_value = True

    reader.__del__()

    reader._loop.create_task.assert_not_called()
    reader._closed = True


@pytest.fixture
def default_reader_settings(default_executor):
    return PublicReaderSettings(
        consumer="test-consumer",
        topic="test-topic",
        decoder_executor=default_executor,
    )


class StreamMockForReader(StreamMock):
    async def receive(self) -> StreamReadMessage.FromServer:
        return await super(self).receive()

    def write(self, message: StreamReadMessage.FromClient):
        return super().write(message)


@pytest.mark.asyncio
class TestReaderStream:
    default_batch_size = 1
    partition_session_id = 2
    partition_session_committed_offset = 10
    second_partition_session_id = 12
    second_partition_session_offset = 50
    default_reader_reconnector_id = 4

    @pytest.fixture
    def stream(self):
        return StreamMock()

    @pytest.fixture
    def partition_session(
        self, default_reader_settings, stream_reader_started: ReaderStream
    ) -> datatypes.PartitionSession:
        partition_session = datatypes.PartitionSession(
            id=2,
            topic_path=default_reader_settings.topic,
            partition_id=4,
            state=datatypes.PartitionSession.State.Active,
            committed_offset=self.partition_session_committed_offset,
            reader_reconnector_id=self.default_reader_reconnector_id,
            reader_stream_id=stream_reader_started._id,
        )

        assert partition_session.id not in stream_reader_started._partition_sessions
        stream_reader_started._partition_sessions[partition_session.id] = partition_session

        return stream_reader_started._partition_sessions[partition_session.id]

    @pytest.fixture
    def second_partition_session(self, default_reader_settings, stream_reader_started: ReaderStream):
        partition_session = datatypes.PartitionSession(
            id=12,
            topic_path=default_reader_settings.topic,
            partition_id=10,
            state=datatypes.PartitionSession.State.Active,
            committed_offset=self.second_partition_session_offset,
            reader_reconnector_id=self.default_reader_reconnector_id,
            reader_stream_id=stream_reader_started._id,
        )

        assert partition_session.id not in stream_reader_started._partition_sessions
        stream_reader_started._partition_sessions[partition_session.id] = partition_session

        return stream_reader_started._partition_sessions[partition_session.id]

    async def get_started_reader(self, stream, *args, **kwargs) -> ReaderStream:
        kwargs.setdefault("reader_name", f"reader-{self.default_reader_reconnector_id}")
        reader = ReaderStream(self.default_reader_reconnector_id, *args, **kwargs)
        init_message = object()

        # noinspection PyTypeChecker
        start = asyncio.create_task(reader._start(stream, init_message))

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.InitResponse(session_id="test-session"),
            )
        )

        init_request = await wait_for_fast(stream.from_client.get())
        assert init_request.client_message == init_message

        read_request = await wait_for_fast(stream.from_client.get())
        assert isinstance(read_request.client_message, StreamReadMessage.ReadRequest)

        await start

        await asyncio.sleep(0)
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        return reader

    async def test_log_prefix_identifies_reader_stream_and_session(self, stream, default_reader_settings):
        reader = await self.get_started_reader(
            stream,
            default_reader_settings,
            reader_name="payments worker\nprimary",
        )

        assert reader._log_prefix == (
            "topic reader reader_name='payments worker\\nprimary' reader_id="
            f"{self.default_reader_reconnector_id!s} stream_id={reader._id!s} session_id=test-session"
        )

        await reader.close(False)

    @pytest.fixture
    async def stream_reader_started(self, stream, default_reader_settings) -> ReaderStream:
        return await self.get_started_reader(stream, default_reader_settings)

    @pytest.fixture
    async def stream_reader(self, stream_reader_started: ReaderStream):
        yield stream_reader_started

        assert stream_reader_started._get_first_error() is None
        await stream_reader_started.close(False)

    @pytest.fixture
    async def stream_reader_finish_with_error(self, stream_reader_started: ReaderStream):
        yield stream_reader_started

        assert stream_reader_started._get_first_error() is not None
        await stream_reader_started.close(False)

    @staticmethod
    def create_message(
        partition_session: datatypes.PartitionSession | None,
        seqno: int,
        offset_delta: int,
    ) -> PublicMessage:
        return PublicMessage(
            seqno=seqno,
            created_at=datetime.datetime(2023, 2, 3, 14, 15),
            message_group_id="test-message-group",
            session_metadata={},
            offset=partition_session._next_message_start_commit_offset + offset_delta - 1,
            written_at=datetime.datetime(2023, 2, 3, 14, 16),
            producer_id="test-producer-id",
            data=b"",
            metadata_items={},
            _partition_session=partition_session,
            _commit_start_offset=partition_session._next_message_start_commit_offset + offset_delta - 1,
            _commit_end_offset=partition_session._next_message_start_commit_offset + offset_delta,
        )

    async def send_message(self, stream_reader, message: PublicMessage, new_batch=True):
        await self.send_batch(stream_reader, [message], new_batch=new_batch)

    async def send_batch(self, stream_reader, batch: list[PublicMessage], new_batch=True):
        if len(batch) == 0:
            return

        first_message = batch[0]
        for message in batch:
            assert message._partition_session is first_message._partition_session

        partition_session_id = first_message._partition_session.id

        def batch_count():
            return len(stream_reader._message_batches)

        def batch_size():
            return len(stream_reader._message_batches[partition_session_id].messages)

        initial_batches = batch_count()
        initial_batch_size = 0 if new_batch else batch_size()

        stream = stream_reader._stream  # type: StreamMock
        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.ReadResponse(
                    partition_data=[
                        StreamReadMessage.ReadResponse.PartitionData(
                            partition_session_id=first_message._partition_session.id,
                            batches=[
                                StreamReadMessage.ReadResponse.Batch(
                                    message_data=[
                                        StreamReadMessage.ReadResponse.MessageData(
                                            offset=message.offset,
                                            seq_no=message.seqno,
                                            created_at=message.created_at,
                                            data=message.data,
                                            metadata_items={},
                                            uncompresed_size=len(message.data),
                                            message_group_id=message.message_group_id,
                                        )
                                        for message in batch
                                    ],
                                    producer_id=first_message.producer_id,
                                    write_session_meta=first_message.session_metadata,
                                    codec=Codec.CODEC_RAW,
                                    written_at=first_message.written_at,
                                )
                            ],
                        )
                    ],
                    bytes_size=self.default_batch_size,
                ),
            )
        )
        if new_batch:
            await wait_condition(lambda: batch_count() > initial_batches)
        else:
            await wait_condition(lambda: batch_size() > initial_batch_size)

    async def test_received_metrics_are_recorded_before_decoding(self, stream, default_reader_settings):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        metrics.capture_received_at.return_value = 12.5
        reader = await self.get_started_reader(
            stream,
            default_reader_settings,
            reader_name="payments-worker",
            metrics=metrics,
        )
        partition_session = datatypes.PartitionSession(
            id=self.partition_session_id,
            topic_path=default_reader_settings.topic,
            partition_id=4,
            state=datatypes.PartitionSession.State.Active,
            committed_offset=self.partition_session_committed_offset,
            reader_reconnector_id=self.default_reader_reconnector_id,
            reader_stream_id=reader._id,
        )
        reader._partition_sessions[partition_session.id] = partition_session

        def assert_bytes_recorded_on_receipt(bytes_size):
            assert reader._batches_to_decode.qsize() == 0
            assert partition_session.id not in reader._message_batches
            assert bytes_size == 1

        def assert_accepted_for_decoding(batches, *, received_at):
            assert reader._batches_to_decode.qsize() == 1
            assert partition_session.id not in reader._message_batches
            assert len(batches) == 1
            assert len(batches[0].messages) == 2
            assert batches[0]._partition_session.topic_path == default_reader_settings.topic
            assert batches[0]._received_at == 12.5
            assert received_at == 12.5

        metrics.record_received_bytes.side_effect = assert_bytes_recorded_on_receipt
        metrics.record_received_messages.side_effect = assert_accepted_for_decoding

        try:
            await self.send_batch(
                reader,
                [
                    self.create_message(partition_session, 1, 1),
                    self.create_message(partition_session, 2, 1),
                ],
            )
            metrics.record_received_messages.assert_called_once()
            metrics.record_received_bytes.assert_called_once_with(1)
            metrics.add_credit_balance_bytes.assert_called_once_with(-1)

            first = reader.receive_batch_nowait(max_messages=1)
            second = reader.receive_batch_nowait(max_messages=1)
            assert len(first.messages) == 1
            assert len(second.messages) == 1
            assert metrics.remove_local_buffer_messages.call_args_list == [
                mock.call(1, partition_session),
                mock.call(1, partition_session),
            ]
        finally:
            await reader.close(False)

        assert metrics.reset_credit_balance_bytes.call_args_list == [
            mock.call(default_reader_settings.buffer_size_bytes),
            mock.call(),
        ]
        metrics.reset_local_buffer_messages.assert_called_once_with()
        metrics.reset_partition_sessions.assert_called_once_with()

    async def test_received_bytes_are_recorded_before_response_conversion(self, default_reader_settings):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            default_reader_settings,
            reader_name="payments-worker",
            metrics=metrics,
        )
        response = StreamReadMessage.ReadResponse(bytes_size=5, partition_data=[])

        with (
            mock.patch.object(
                reader,
                "_read_response_to_batches",
                side_effect=RuntimeError("invalid response"),
            ),
            pytest.raises(RuntimeError, match="invalid response"),
        ):
            reader._on_read_response(response)

        metrics.record_received_bytes.assert_called_once_with(5)
        metrics.add_credit_balance_bytes.assert_called_once_with(-5)
        metrics.record_received_messages.assert_not_called()

    async def test_received_bytes_are_recorded_once_for_multitopic_response(self, default_reader_settings):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            default_reader_settings,
            reader_name="payments-worker",
            metrics=metrics,
        )
        topics = ("/Root/a", "/Root/b")
        for partition_session_id, topic in enumerate(topics, start=1):
            reader._partition_sessions[partition_session_id] = datatypes.PartitionSession(
                id=partition_session_id,
                topic_path=topic,
                partition_id=partition_session_id,
                state=datatypes.PartitionSession.State.Active,
                committed_offset=0,
                reader_reconnector_id=self.default_reader_reconnector_id,
                reader_stream_id=reader._id,
            )

        reader._on_read_response(
            StreamReadMessage.ReadResponse(
                bytes_size=5,
                partition_data=[
                    StreamReadMessage.ReadResponse.PartitionData(
                        partition_session_id=partition_session_id,
                        batches=[
                            StreamReadMessage.ReadResponse.Batch(
                                message_data=[
                                    StreamReadMessage.ReadResponse.MessageData(
                                        offset=0,
                                        seq_no=0,
                                        created_at=datetime.datetime(2023, 2, 3, 14, 15),
                                        data=b"",
                                        uncompresed_size=0,
                                        message_group_id="",
                                        metadata_items={},
                                    )
                                ],
                                producer_id="",
                                write_session_meta={},
                                codec=Codec.CODEC_RAW,
                                written_at=datetime.datetime(2023, 2, 3, 14, 15),
                            )
                        ],
                    )
                    for partition_session_id in reader._partition_sessions
                ],
            )
        )

        metrics.record_received_messages.assert_called_once()
        batches = metrics.record_received_messages.call_args.args[0]
        assert [(len(batch.messages), batch._partition_session.topic_path) for batch in batches] == [
            (1, "/Root/a"),
            (1, "/Root/b"),
        ]
        metrics.record_received_bytes.assert_called_once_with(5)

    async def test_stream_end_wakes_waiting_reader(self, stream, stream_reader_finish_with_error):
        stream.from_server.put_nowait(None)
        with pytest.raises(StopAsyncIteration):
            await wait_for_fast(stream_reader_finish_with_error.wait_messages())

    async def test_unknown_error(self, stream, stream_reader_finish_with_error):
        class TestError(Exception):
            pass

        test_err = TestError()
        stream.from_server.put_nowait(test_err)

        with pytest.raises(TestError):
            await wait_for_fast(stream_reader_finish_with_error.wait_messages())

        with pytest.raises(TestError):
            stream_reader_finish_with_error.receive_batch_nowait()

    @pytest.mark.parametrize(
        "commit,send_range",
        [
            (
                OffsetsRange(
                    partition_session_committed_offset,
                    partition_session_committed_offset + 1,
                ),
                True,
            ),
            (
                OffsetsRange(
                    partition_session_committed_offset,
                    partition_session_committed_offset + 3,
                ),
                True,
            ),
            (
                OffsetsRange(
                    partition_session_committed_offset - 1,
                    partition_session_committed_offset,
                ),
                False,
            ),
        ],
    )
    async def test_send_commit_messages(
        self,
        stream,
        stream_reader: ReaderStream,
        partition_session,
        commit: OffsetsRange,
        send_range: bool,
    ):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics

        @dataclass
        class Committable(datatypes.ICommittable):
            start: int
            end: int

            def _commit_get_partition_session(self) -> datatypes.PartitionSession:
                return partition_session

            def _commit_get_offsets_range(self) -> OffsetsRange:
                return OffsetsRange(self.start, self.end)

        start_ack_waiters = partition_session._ack_waiters.copy()

        waiter = stream_reader.commit(Committable(commit.start, commit.end))

        async def wait_message():
            return await wait_for_fast(stream.from_client.get(), timeout=0)

        if send_range:
            msg = await wait_message()  # type: StreamReadMessage.FromClient
            assert msg.client_message == StreamReadMessage.CommitOffsetRequest(
                commit_offsets=[
                    StreamReadMessage.CommitOffsetRequest.PartitionCommitOffset(
                        partition_session_id=partition_session.id,
                        offsets=[commit],
                    )
                ]
            )
            assert partition_session._ack_waiters[-1].end_offset == commit.end
            metrics.record_commit_queued.assert_called_once_with(
                commit.end - commit.start,
                partition_session.topic_path,
            )
            metrics.record_commit_offset_queued.assert_called_once_with(partition_session, commit.end)
        else:
            assert waiter.future.done()
            metrics.record_commit_queued.assert_not_called()
            metrics.record_commit_offset_queued.assert_not_called()

            with pytest.raises(WaitConditionError):
                msg = await wait_message()
            assert start_ack_waiters == partition_session._ack_waiters

    async def test_failed_commit_write_is_not_recorded(self, stream_reader, stream, partition_session):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        message = self.create_message(partition_session, 1, 1)

        with (
            mock.patch.object(stream, "write", side_effect=RuntimeError("write failed")),
            pytest.raises(RuntimeError, match="write failed"),
        ):
            stream_reader.commit(message)

        metrics.record_commit_queued.assert_not_called()
        metrics.record_commit_offset_queued.assert_not_called()
        waiter = partition_session._ack_waiters.pop()
        waiter.future.cancel()

    async def test_commit_ack_received(self, stream_reader, stream, partition_session, second_partition_session):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        offset1 = self.partition_session_committed_offset + 1
        waiter1 = partition_session.add_waiter(offset1)

        offset2 = self.second_partition_session_offset + 2
        waiter2 = second_partition_session.add_waiter(offset2)

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.CommitOffsetResponse(
                    partitions_committed_offsets=[
                        StreamReadMessage.CommitOffsetResponse.PartitionCommittedOffset(
                            partition_session_id=partition_session.id,
                            committed_offset=offset1,
                        ),
                        StreamReadMessage.CommitOffsetResponse.PartitionCommittedOffset(
                            partition_session_id=second_partition_session.id,
                            committed_offset=offset2,
                        ),
                    ]
                ),
            )
        )

        await wait_for_fast(waiter1.future)
        await wait_for_fast(waiter2.future)
        assert metrics.record_commit_acknowledged.call_args_list == [
            mock.call(1, partition_session.topic_path),
            mock.call(2, second_partition_session.topic_path),
        ]
        assert metrics.record_commit_offset_acknowledged.call_args_list == [
            mock.call(partition_session, offset1),
            mock.call(second_partition_session, offset2),
        ]

        stream_reader._on_commit_response(
            StreamReadMessage.CommitOffsetResponse(
                partitions_committed_offsets=[
                    StreamReadMessage.CommitOffsetResponse.PartitionCommittedOffset(
                        partition_session_id=partition_session.id,
                        committed_offset=offset1,
                    ),
                    StreamReadMessage.CommitOffsetResponse.PartitionCommittedOffset(
                        partition_session_id=999,
                        committed_offset=100,
                    ),
                ]
            )
        )
        assert metrics.record_commit_acknowledged.call_args_list == [
            mock.call(1, partition_session.topic_path),
            mock.call(2, second_partition_session.topic_path),
            mock.call(0, partition_session.topic_path),
        ]
        assert metrics.record_commit_offset_acknowledged.call_args_list == [
            mock.call(partition_session, offset1),
            mock.call(second_partition_session, offset2),
            mock.call(partition_session, offset1),
        ]

    async def test_close_ack_waiters_when_close_stream_reader(
        self, stream_reader_started: ReaderStream, partition_session
    ):
        waiter = partition_session.add_waiter(self.partition_session_committed_offset + 1)
        await wait_for_fast(stream_reader_started.close(False))

        with pytest.raises(topic_reader_asyncio.PublicTopicReaderPartitionExpiredError):
            waiter.future.result()

    @pytest.mark.parametrize(
        "close_error",
        [RuntimeError("flush failed"), asyncio.CancelledError()],
        ids=["error", "cancelled"],
    )
    async def test_close_resets_local_buffer_after_flush_failure(self, default_reader_settings, close_error):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            default_reader_settings,
            reader_name="payments-worker",
            metrics=metrics,
        )
        reader.flush = mock.AsyncMock(side_effect=close_error)

        with pytest.raises(type(close_error)):
            await reader.close(flush=True)

        assert reader._closed
        assert all(task.done() for task in reader._background_tasks)
        metrics.reset_credit_balance_bytes.assert_called_once_with()
        metrics.reset_local_buffer_messages.assert_called_once_with()
        metrics.reset_partition_sessions.assert_called_once_with()

    async def test_flush(self, stream, stream_reader_started: ReaderStream, partition_session):
        offset = self.partition_session_committed_offset + 1
        waiter = partition_session.add_waiter(offset)

        with pytest.raises(WaitConditionError):
            await wait_for_fast(stream_reader_started.flush(), timeout=0.1)

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.CommitOffsetResponse(
                    partitions_committed_offsets=[
                        StreamReadMessage.CommitOffsetResponse.PartitionCommittedOffset(
                            partition_session_id=partition_session.id,
                            committed_offset=offset,
                        ),
                    ]
                ),
            )
        )

        await stream_reader_started.flush()
        # don't raises
        assert waiter.future.result() is None

        await wait_for_fast(stream_reader_started.close(False))

    async def test_flush_stops_on_stream_error(self, stream_reader_started: ReaderStream, partition_session):
        waiter = partition_session.add_waiter(self.partition_session_committed_offset + 1)

        with pytest.raises(WaitConditionError):
            await wait_for_fast(stream_reader_started.flush(), timeout=0.1)

        stream_reader_started._set_first_error(issues.Unavailable("connection lost"))

        await wait_for_fast(stream_reader_started.flush())
        assert not waiter.future.done()

        await wait_for_fast(stream_reader_started.close(False))

        with pytest.raises(topic_reader_asyncio.PublicTopicReaderPartitionExpiredError):
            waiter.future.result()

    async def test_close_with_flush_on_broken_stream_does_not_hang(
        self, stream_reader_started: ReaderStream, partition_session
    ):
        waiter = partition_session.add_waiter(self.partition_session_committed_offset + 1)
        stream_reader_started._set_first_error(issues.Unavailable("connection lost"))

        await wait_for_fast(stream_reader_started.close(True))

        with pytest.raises(topic_reader_asyncio.PublicTopicReaderPartitionExpiredError):
            waiter.future.result()

    async def test_commit_ranges_for_received_messages(
        self, stream, stream_reader_started: ReaderStream, partition_session
    ):
        m1 = self.create_message(partition_session, 1, 1)
        m2 = self.create_message(partition_session, 2, 10)
        m2._commit_start_offset = m1.offset + 1

        await self.send_message(stream_reader_started, m1)
        await self.send_message(stream_reader_started, m2, new_batch=False)

        await stream_reader_started.wait_messages()
        received = stream_reader_started.receive_batch_nowait().messages
        assert received == [m1, m2]

        await stream_reader_started.close(False)

    # noinspection PyTypeChecker
    @pytest.mark.parametrize(
        "batch,data_out",
        [
            (
                PublicBatch(
                    messages=[
                        PublicMessage(
                            seqno=1,
                            created_at=datetime.datetime(2023, 3, 14, 15, 41),
                            message_group_id="",
                            session_metadata={},
                            offset=1,
                            written_at=datetime.datetime(2023, 3, 14, 15, 42),
                            producer_id="asd",
                            data=rb"123",
                            metadata_items={},
                            _partition_session=None,
                            _commit_start_offset=5,
                            _commit_end_offset=15,
                        )
                    ],
                    _partition_session=None,
                    _bytes_size=0,
                    _codec=Codec.CODEC_RAW,
                ),
                [rb"123"],
            ),
            (
                PublicBatch(
                    messages=[
                        PublicMessage(
                            seqno=1,
                            created_at=datetime.datetime(2023, 3, 14, 15, 41),
                            message_group_id="",
                            session_metadata={},
                            offset=1,
                            written_at=datetime.datetime(2023, 3, 14, 15, 42),
                            producer_id="asd",
                            data=gzip.compress(rb"123"),
                            metadata_items={},
                            _partition_session=None,
                            _commit_start_offset=5,
                            _commit_end_offset=15,
                        )
                    ],
                    _partition_session=None,
                    _bytes_size=0,
                    _codec=Codec.CODEC_GZIP,
                ),
                [rb"123"],
            ),
            (
                PublicBatch(
                    messages=[
                        PublicMessage(
                            seqno=1,
                            created_at=datetime.datetime(2023, 3, 14, 15, 41),
                            message_group_id="",
                            session_metadata={},
                            offset=1,
                            written_at=datetime.datetime(2023, 3, 14, 15, 42),
                            producer_id="asd",
                            metadata_items={},
                            data=rb"123",
                            _partition_session=None,
                            _commit_start_offset=5,
                            _commit_end_offset=15,
                        ),
                        PublicMessage(
                            seqno=1,
                            created_at=datetime.datetime(2023, 3, 14, 15, 41),
                            message_group_id="",
                            session_metadata={},
                            offset=1,
                            written_at=datetime.datetime(2023, 3, 14, 15, 42),
                            producer_id="asd",
                            data=rb"456",
                            metadata_items={},
                            _partition_session=None,
                            _commit_start_offset=5,
                            _commit_end_offset=15,
                        ),
                    ],
                    _partition_session=None,
                    _bytes_size=0,
                    _codec=Codec.CODEC_RAW,
                ),
                [rb"123", rb"456"],
            ),
            (
                PublicBatch(
                    messages=[
                        PublicMessage(
                            seqno=1,
                            created_at=datetime.datetime(2023, 3, 14, 15, 41),
                            message_group_id="",
                            session_metadata={},
                            offset=1,
                            written_at=datetime.datetime(2023, 3, 14, 15, 42),
                            producer_id="asd",
                            data=gzip.compress(rb"123"),
                            metadata_items={},
                            _partition_session=None,
                            _commit_start_offset=5,
                            _commit_end_offset=15,
                        ),
                        PublicMessage(
                            seqno=1,
                            created_at=datetime.datetime(2023, 3, 14, 15, 41),
                            message_group_id="",
                            session_metadata={},
                            offset=1,
                            written_at=datetime.datetime(2023, 3, 14, 15, 42),
                            producer_id="asd",
                            data=gzip.compress(rb"456"),
                            metadata_items={},
                            _partition_session=None,
                            _commit_start_offset=5,
                            _commit_end_offset=15,
                        ),
                    ],
                    _partition_session=None,
                    _bytes_size=0,
                    _codec=Codec.CODEC_GZIP,
                ),
                [rb"123", rb"456"],
            ),
        ],
    )
    async def test_decode_loop(self, stream_reader, batch: PublicBatch, data_out: list[bytes]):
        assert len(batch.messages) == len(data_out)

        expected = copy.deepcopy(batch)
        expected._codec = Codec.CODEC_RAW

        for index, data in enumerate(data_out):
            expected.messages[index].data = data

        await wait_for_fast(stream_reader._decode_batch_inplace(batch))

        assert batch == expected

    async def test_disabling_metrics_before_decode_skips_timing(self, stream_reader):
        stream_reader._metrics = mock.Mock(spec=TopicReaderMetrics, events_enabled=False)
        message = stub_message(1)
        message.data = gzip.compress(b"payload")
        batch = PublicBatch([message], message._partition_session, len(message.data), Codec.CODEC_GZIP, 10.0)
        with mock.patch.object(topic_reader_asyncio, "monotonic", side_effect=AssertionError("unexpected timer")):
            await stream_reader._decode_batch_inplace(batch)
        assert message.data == b"payload"
        stream_reader._metrics.record_compression_duration.assert_not_called()

    async def test_decode_records_compression_and_processing_duration(self, stream_reader):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        partition_session = stub_partition_session()
        partition_session.topic_path = "/Root/orders"
        message = stub_message(1)
        message._partition_session = partition_session
        message.data = gzip.compress(b"payload")
        batch = PublicBatch(
            messages=[message],
            _partition_session=partition_session,
            _bytes_size=len(message.data),
            _codec=Codec.CODEC_GZIP,
            _received_at=10.0,
        )

        with mock.patch.object(topic_reader_asyncio, "monotonic", side_effect=[11.0, 11.25, 11.5]):
            await stream_reader._decode_batch_inplace(batch)

        assert message.data == b"payload"
        assert batch._codec == Codec.CODEC_RAW
        metrics.record_compression_duration.assert_called_once_with(0.25, "gzip", "/Root/orders", None)
        metrics.record_message_processing_duration.assert_called_once_with(1.5, "gzip", "/Root/orders", None)

    async def test_decode_failure_records_both_durations_and_is_rethrown(self, stream_reader):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        partition_session = stub_partition_session()
        partition_session.topic_path = "/Root/orders"
        message = stub_message(1)
        message._partition_session = partition_session
        problem = RuntimeError("decode failed")

        def fail(_):
            raise problem

        stream_reader._decoders[Codec.CODEC_GZIP] = fail
        batch = PublicBatch(
            messages=[message],
            _partition_session=partition_session,
            _bytes_size=10,
            _codec=Codec.CODEC_GZIP,
            _received_at=20.0,
        )

        with (
            mock.patch.object(topic_reader_asyncio, "monotonic", side_effect=[21.0, 21.25, 21.5]),
            pytest.raises(RuntimeError, match="decode failed") as raised,
        ):
            await stream_reader._decode_batch_inplace(batch)

        assert raised.value is problem
        assert batch._codec == Codec.CODEC_GZIP
        metrics.record_compression_duration.assert_called_once_with(0.25, "gzip", "/Root/orders", problem)
        metrics.record_message_processing_duration.assert_called_once_with(1.5, "gzip", "/Root/orders", problem)

    async def test_unknown_codec_records_each_message_as_failed(self, stream_reader):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        partition_session = stub_partition_session()
        partition_session.topic_path = "/Root/orders"
        messages = [stub_message(1), stub_message(2)]
        for message in messages:
            message._partition_session = partition_session
        batch = PublicBatch(
            messages=messages,
            _partition_session=partition_session,
            _bytes_size=10,
            _codec=10001,
            _received_at=30.0,
        )

        with (
            mock.patch.object(topic_reader_asyncio, "monotonic", return_value=31.0),
            pytest.raises(topic_reader_asyncio.PublicTopicReaderUnexpectedCodecError) as raised,
        ):
            await stream_reader._decode_batch_inplace(batch)

        error = raised.value
        assert metrics.record_compression_duration.call_args_list == [
            mock.call(0.0, "10001", "/Root/orders", error),
            mock.call(0.0, "10001", "/Root/orders", error),
        ]
        assert metrics.record_message_processing_duration.call_args_list == [
            mock.call(1.0, "10001", "/Root/orders", error),
            mock.call(1.0, "10001", "/Root/orders", error),
        ]

    async def test_raw_decode_does_not_record_processing_histograms(self, stream_reader):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        batch = PublicBatch(
            messages=[stub_message(1)],
            _partition_session=stub_partition_session(),
            _bytes_size=1,
            _codec=Codec.CODEC_RAW,
            _received_at=10.0,
        )

        await stream_reader._decode_batch_inplace(batch)

        metrics.record_compression_duration.assert_not_called()
        metrics.record_message_processing_duration.assert_not_called()

    async def test_error_from_status_code(self, stream, stream_reader_finish_with_error):
        # noinspection PyTypeChecker
        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(
                    status=issues.StatusCode.OVERLOADED,
                    issues=[],
                ),
                server_message=None,
            )
        )

        with pytest.raises(issues.Overloaded):
            await wait_for_fast(stream_reader_finish_with_error.wait_messages())

        with pytest.raises(issues.Overloaded):
            stream_reader_finish_with_error.receive_batch_nowait()

    async def test_init_reader(self, stream, default_reader_settings):
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            default_reader_settings,
            reader_name=f"reader-{self.default_reader_reconnector_id}",
        )
        init_message = StreamReadMessage.InitRequest(
            consumer="test-consumer",
            topics_read_settings=[
                StreamReadMessage.InitRequest.TopicReadSettings(
                    path="/local/test-topic",
                    partition_ids=[],
                    max_lag=None,
                    read_from=None,
                )
            ],
            auto_partitioning_support=False,
        )
        start_task = asyncio.create_task(reader._start(stream, init_message))

        sent_message = await wait_for_fast(stream.from_client.get())
        expected_sent_init_message = StreamReadMessage.FromClient(client_message=init_message)
        assert sent_message == expected_sent_init_message

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.InitResponse(session_id="test"),
            )
        )

        await start_task

        read_request = await wait_for_fast(stream.from_client.get())
        assert read_request.client_message == StreamReadMessage.ReadRequest(
            bytes_size=default_reader_settings.buffer_size_bytes,
        )

        assert reader._session_id == "test"
        await reader.close(False)

    async def test_start_partition(
        self,
        stream_reader: ReaderStream,
        stream,
        default_reader_settings,
        partition_session,
    ):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics

        def session_count():
            return len(stream_reader._partition_sessions)

        initial_session_count = session_count()

        test_partition_id = partition_session.partition_id + 1
        test_partition_session_id = partition_session.id + 1
        test_topic_path = default_reader_settings.topic + "-asd"
        test_partition_committed_offset = 18

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.StartPartitionSessionRequest(
                    partition_session=StreamReadMessage.PartitionSession(
                        partition_session_id=test_partition_session_id,
                        path=test_topic_path,
                        partition_id=test_partition_id,
                    ),
                    committed_offset=test_partition_committed_offset,
                    partition_offsets=OffsetsRange(
                        start=0,
                        end=0,
                    ),
                ),
            ),
        )
        response = await wait_for_fast(stream.from_client.get())
        assert response == StreamReadMessage.FromClient(
            client_message=StreamReadMessage.StartPartitionSessionResponse(
                partition_session_id=test_partition_session_id,
                read_offset=None,
                commit_offset=None,
            )
        )

        assert len(stream_reader._partition_sessions) == initial_session_count + 1
        assert stream_reader._partition_sessions[test_partition_session_id] == datatypes.PartitionSession(
            id=test_partition_session_id,
            state=datatypes.PartitionSession.State.Active,
            topic_path=test_topic_path,
            partition_id=test_partition_id,
            committed_offset=test_partition_committed_offset,
            reader_reconnector_id=self.default_reader_reconnector_id,
            reader_stream_id=stream_reader._id,
        )
        metrics.add_partition_session.assert_called_once_with(
            test_topic_path,
            stream_reader._partition_sessions[test_partition_session_id],
        )

    @staticmethod
    def start_partition_message(partition_session_id=30, partition_id=7, committed_offset=18, start=18, end=40):
        return StreamReadMessage.FromServer(
            server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
            server_message=StreamReadMessage.StartPartitionSessionRequest(
                partition_session=StreamReadMessage.PartitionSession(
                    partition_session_id=partition_session_id,
                    path="test-topic",
                    partition_id=partition_id,
                ),
                committed_offset=committed_offset,
                partition_offsets=OffsetsRange(start=start, end=end),
            ),
        )

    @staticmethod
    def start_partition_response(partition_session_id=30, read_offset=None, commit_offset=None):
        return StreamReadMessage.FromClient(
            client_message=StreamReadMessage.StartPartitionSessionResponse(
                partition_session_id=partition_session_id,
                read_offset=read_offset,
                commit_offset=commit_offset,
            )
        )

    async def get_reader_with_handler(self, stream, default_reader_settings, handler) -> ReaderStream:
        settings = copy.copy(default_reader_settings)
        settings.event_handler = handler
        return await self.get_started_reader(stream, settings)

    async def test_start_partition_default_event_handler_confirms(self, stream, default_reader_settings):
        reader = await self.get_reader_with_handler(
            stream, default_reader_settings, topic_reader_asyncio.events.EventHandler()
        )

        stream.from_server.put_nowait(self.start_partition_message())

        assert await wait_for_fast(stream.from_client.get()) == self.start_partition_response()
        await reader.close(False)

    async def test_start_partition_uses_get_start_offset(self, stream, default_reader_settings):
        events = topic_reader_asyncio.events

        class Handler(events.EventHandler):
            async def on_partition_get_start_offset(self, event):
                assert (event.topic, event.partition_id) == ("test-topic", 7)
                return events.OnPartitionGetStartOffsetResponse(start_offset=25)

        reader = await self.get_reader_with_handler(stream, default_reader_settings, Handler())

        stream.from_server.put_nowait(self.start_partition_message())

        assert await wait_for_fast(stream.from_client.get()) == self.start_partition_response(read_offset=25)
        await reader.close(False)

    @pytest.mark.parametrize("commit_offset, expected_start", [(20, 20), (17, 18), (None, 18)])
    async def test_start_partition_manual_confirm(self, stream, default_reader_settings, commit_offset, expected_start):
        events = topic_reader_asyncio.events
        received: asyncio.Queue = asyncio.Queue()

        class Handler(events.EventHandler):
            def on_partition_session_start(self, event):
                received.put_nowait(event)

        reader = await self.get_reader_with_handler(stream, default_reader_settings, Handler())

        stream.from_server.put_nowait(self.start_partition_message())
        event = await wait_for_fast(received.get())

        assert (event.topic, event.partition_id) == ("test-topic", 7)
        assert (event.committed_offset, event.read_offset, event.end_offset) == (18, 18, 40)
        assert 30 in reader._partition_sessions
        await asyncio.sleep(0)
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        event.confirm(read_offset=21, commit_offset=commit_offset)

        assert await wait_for_fast(stream.from_client.get()) == self.start_partition_response(
            read_offset=21, commit_offset=commit_offset
        )
        message = self.create_message(reader._partition_sessions[30], seqno=1, offset_delta=1)
        message.offset = 21
        await self.send_message(reader, message)
        assert reader.receive_batch_nowait()._commit_get_offsets_range() == OffsetsRange(expected_start, 22)
        with pytest.raises(ValueError):
            event.confirm()
        await reader.close(False)

    async def test_start_partition_confirm_from_other_thread(self, stream, default_reader_settings):
        events = topic_reader_asyncio.events
        received: asyncio.Queue = asyncio.Queue()

        class Handler(events.EventHandler):
            def on_partition_session_start(self, event):
                received.put_nowait(event)

        reader = await self.get_reader_with_handler(stream, default_reader_settings, Handler())

        stream.from_server.put_nowait(self.start_partition_message())
        event = await wait_for_fast(received.get())

        barrier = threading.Barrier(2)

        def confirm():
            barrier.wait(timeout=5)
            event.confirm(read_offset=19)

        loop = asyncio.get_running_loop()
        results = await asyncio.gather(*(loop.run_in_executor(None, confirm) for _ in range(2)), return_exceptions=True)
        assert results.count(None) == 1
        assert sum(isinstance(result, ValueError) for result in results) == 1

        assert await wait_for_fast(stream.from_client.get()) == self.start_partition_response(read_offset=19)
        assert stream.from_client.empty()
        await reader.close(False)

    async def test_confirm_after_reader_loop_closed(self, default_reader_settings):
        events = topic_reader_asyncio.events
        received = []

        class Handler(events.EventHandler):
            def on_partition_session_start(self, event):
                received.append(event)

        async def run_reader():
            default_reader_settings.event_handler = Handler()
            reader = ReaderStream(
                self.default_reader_reconnector_id,
                default_reader_settings,
                reader_name=f"reader-{self.default_reader_reconnector_id}",
            )
            await reader._on_start_partition_session(self.start_partition_message().server_message)
            await reader.close(False)

        await asyncio.to_thread(asyncio.run, run_reader())
        received[0].confirm()

    async def test_partition_handlers_await_future(self):
        events = topic_reader_asyncio.events
        loop = asyncio.get_running_loop()
        start = loop.create_future()
        stop = loop.create_future()

        class Handler(events.EventHandler):
            def on_partition_session_start(self, event):
                return start

            def on_partition_session_stop(self, event):
                return stop

        handler = Handler()
        for event, future in (
            (events.OnPartitionSessionStart("topic", 0, 0, 0, 0, mock.Mock()), start),
            (events.OnPartitionSessionStop("topic", 0, 0, False), stop),
        ):
            dispatch = asyncio.create_task(handler._dispatch(event))
            await asyncio.sleep(0)
            assert not dispatch.done()
            future.set_result(None)
            await wait_for_fast(dispatch)

    async def test_start_partition_confirm_after_stop_is_ignored(self, stream, default_reader_settings):
        events = topic_reader_asyncio.events
        received: asyncio.Queue = asyncio.Queue()
        stopped: asyncio.Queue = asyncio.Queue()

        class Handler(events.EventHandler):
            def on_partition_session_start(self, event):
                received.put_nowait(event)

            async def on_partition_session_stop(self, event):
                stopped.put_nowait(event)

        reader = await self.get_reader_with_handler(stream, default_reader_settings, Handler())

        stream.from_server.put_nowait(self.start_partition_message())
        event = await wait_for_fast(received.get())

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.StopPartitionSessionRequest(
                    partition_session_id=30,
                    graceful=False,
                    committed_offset=18,
                ),
            )
        )
        stop_event = await wait_for_fast(stopped.get())
        assert stop_event == events.OnPartitionSessionStop(
            topic="test-topic", partition_id=7, committed_offset=18, graceful=False
        )

        event.confirm(read_offset=21)

        await asyncio.sleep(0)
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()
        await reader.close(False)

    async def test_partition_stop_force(self, stream, stream_reader, partition_session):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics

        def session_count():
            return len(stream_reader._partition_sessions)

        initial_session_count = session_count()

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.StopPartitionSessionRequest(
                    partition_session_id=partition_session.id,
                    graceful=False,
                    committed_offset=0,
                ),
            )
        )

        await asyncio.sleep(0)  # wait next loop
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        assert session_count() == initial_session_count - 1
        assert partition_session.id not in stream_reader._partition_sessions
        metrics.remove_partition_session.assert_called_once_with(partition_session.topic_path, partition_session)

    async def test_partition_stop_graceful(self, stream, stream_reader, partition_session):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics

        def session_count():
            return len(stream_reader._partition_sessions)

        initial_session_count = session_count()

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.StopPartitionSessionRequest(
                    partition_session_id=partition_session.id,
                    graceful=True,
                    committed_offset=0,
                ),
            )
        )

        resp = await wait_for_fast(stream.from_client.get())  # type: StreamReadMessage.FromClient
        assert session_count() == initial_session_count - 1
        assert partition_session.id not in stream_reader._partition_sessions
        assert resp.client_message == StreamReadMessage.StopPartitionSessionResponse(
            partition_session_id=partition_session.id
        )
        metrics.remove_partition_session.assert_called_once_with(partition_session.topic_path, partition_session)

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.StopPartitionSessionRequest(
                    partition_session_id=partition_session.id,
                    graceful=False,
                    committed_offset=0,
                ),
            )
        )

        await asyncio.sleep(0)  # wait next loop
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

    async def test_end_partition_session(self, stream, stream_reader, partition_session):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics

        def session_count():
            return len(stream_reader._partition_sessions)

        initial_session_count = session_count()

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.EndPartitionSession(
                    partition_session_id=partition_session.id,
                    adjacent_partition_ids=[],
                    child_partition_ids=[20, 30],
                ),
            )
        )

        await asyncio.sleep(0)  # wait next loop
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        assert session_count() == initial_session_count
        assert partition_session.id in stream_reader._partition_sessions
        assert partition_session.ended
        metrics.remove_partition_session.assert_not_called()

    @pytest.mark.parametrize(
        "graceful",
        [[True], [False]],
    )
    async def test_free_buffer_after_partition_stop(self, stream, stream_reader, partition_session, graceful):
        initial_buffer_size = stream_reader._buffer_size_bytes
        message_size = initial_buffer_size - 1

        t = datetime.datetime.now(datetime.timezone.utc)

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(issues.StatusCode.SUCCESS, []),
                server_message=StreamReadMessage.ReadResponse(
                    bytes_size=message_size,
                    partition_data=[
                        StreamReadMessage.ReadResponse.PartitionData(
                            partition_session_id=partition_session.id,
                            batches=[
                                StreamReadMessage.ReadResponse.Batch(
                                    message_data=[
                                        StreamReadMessage.ReadResponse.MessageData(
                                            partition_session.committed_offset + 1,
                                            seq_no=123,
                                            created_at=t,
                                            data=b"",
                                            metadata_items={},
                                            uncompresed_size=message_size,
                                            message_group_id="test-message-group",
                                        )
                                    ],
                                    producer_id="asd",
                                    write_session_meta={},
                                    codec=Codec.CODEC_RAW,
                                    written_at=t,
                                )
                            ],
                        )
                    ],
                ),
            )
        )

        def message_received():
            return len(stream_reader._message_batches) > 0

        await wait_condition(message_received)

        assert stream_reader._buffer_size_bytes == initial_buffer_size - message_size

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(issues.StatusCode.SUCCESS, []),
                server_message=StreamReadMessage.StopPartitionSessionRequest(
                    partition_session_id=partition_session.id,
                    graceful=graceful,
                    committed_offset=partition_session.committed_offset,
                ),
            )
        )

        await wait_condition(lambda: partition_session.closed)

        batch = stream_reader.receive_batch_nowait()
        assert not batch.alive
        assert stream_reader._buffer_size_bytes == initial_buffer_size

    async def test_receive_message_from_server(
        self,
        stream_reader,
        stream,
        partition_session: datatypes.PartitionSession,
        second_partition_session,
    ):
        def reader_batch_count():
            return len(stream_reader._message_batches)

        initial_buffer_size = stream_reader._buffer_size_bytes
        initial_batch_count = reader_batch_count()

        bytes_size = 10
        created_at = datetime.datetime(2020, 1, 1, 18, 12)
        written_at = datetime.datetime(2023, 2, 1, 18, 12)
        producer_id = "test-producer-id"
        data = b"123"
        session_meta = {"a": "b"}
        message_group_id = "test-message-group-id"

        expected_message_offset = partition_session.committed_offset

        (
            stream.from_server.put_nowait(
                StreamReadMessage.FromServer(
                    server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                    server_message=StreamReadMessage.ReadResponse(
                        bytes_size=bytes_size,
                        partition_data=[
                            StreamReadMessage.ReadResponse.PartitionData(
                                partition_session_id=partition_session.id,
                                batches=[
                                    StreamReadMessage.ReadResponse.Batch(
                                        message_data=[
                                            StreamReadMessage.ReadResponse.MessageData(
                                                offset=expected_message_offset,
                                                seq_no=2,
                                                created_at=created_at,
                                                data=data,
                                                uncompresed_size=len(data),
                                                metadata_items={},
                                                message_group_id=message_group_id,
                                            )
                                        ],
                                        producer_id=producer_id,
                                        write_session_meta=session_meta,
                                        codec=Codec.CODEC_RAW,
                                        written_at=written_at,
                                    )
                                ],
                            )
                        ],
                    ),
                )
            ),
        )

        await wait_condition(lambda: reader_batch_count() == initial_batch_count + 1)

        assert stream_reader._buffer_size_bytes == initial_buffer_size - bytes_size

        _, last_batch = stream_reader._message_batches.popitem()
        assert last_batch == PublicBatch(
            messages=[
                PublicMessage(
                    seqno=2,
                    created_at=created_at,
                    message_group_id=message_group_id,
                    session_metadata=session_meta,
                    offset=expected_message_offset,
                    written_at=written_at,
                    producer_id=producer_id,
                    data=data,
                    metadata_items={},
                    _partition_session=partition_session,
                    _commit_start_offset=expected_message_offset,
                    _commit_end_offset=expected_message_offset + 1,
                )
            ],
            _partition_session=partition_session,
            _bytes_size=bytes_size,
            _codec=Codec.CODEC_RAW,
        )

    async def test_read_batches(self, stream_reader, partition_session, second_partition_session):
        created_at = datetime.datetime(2020, 2, 1, 18, 12)
        created_at2 = datetime.datetime(2020, 2, 2, 18, 12)
        created_at3 = datetime.datetime(2020, 2, 3, 18, 12)
        created_at4 = datetime.datetime(2020, 2, 4, 18, 12)
        written_at = datetime.datetime(2023, 3, 1, 18, 12)
        written_at2 = datetime.datetime(2023, 3, 2, 18, 12)
        producer_id = "test-producer-id"
        producer_id2 = "test-producer-id"
        data = b"123"
        data2 = b"1235"
        session_meta = {"a": "b"}
        session_meta2 = {"b": "c"}

        message_group_id = "test-message-group-id"
        message_group_id2 = "test-message-group-id-2"

        partition1_mess1_expected_offset = partition_session.committed_offset
        partition2_mess1_expected_offset = second_partition_session.committed_offset
        partition2_mess2_expected_offset = second_partition_session.committed_offset + 1
        partition2_mess3_expected_offset = second_partition_session.committed_offset + 2

        batches = stream_reader._read_response_to_batches(
            StreamReadMessage.ReadResponse(
                bytes_size=3,
                partition_data=[
                    StreamReadMessage.ReadResponse.PartitionData(
                        partition_session_id=partition_session.id,
                        batches=[
                            StreamReadMessage.ReadResponse.Batch(
                                message_data=[
                                    StreamReadMessage.ReadResponse.MessageData(
                                        offset=partition1_mess1_expected_offset,
                                        seq_no=3,
                                        created_at=created_at,
                                        data=data,
                                        metadata_items={},
                                        uncompresed_size=len(data),
                                        message_group_id=message_group_id,
                                    )
                                ],
                                producer_id=producer_id,
                                write_session_meta=session_meta,
                                codec=Codec.CODEC_RAW,
                                written_at=written_at,
                            )
                        ],
                    ),
                    StreamReadMessage.ReadResponse.PartitionData(
                        partition_session_id=second_partition_session.id,
                        batches=[
                            StreamReadMessage.ReadResponse.Batch(
                                message_data=[
                                    StreamReadMessage.ReadResponse.MessageData(
                                        offset=partition2_mess1_expected_offset,
                                        seq_no=2,
                                        created_at=created_at2,
                                        data=data,
                                        metadata_items={},
                                        uncompresed_size=len(data),
                                        message_group_id=message_group_id,
                                    )
                                ],
                                producer_id=producer_id,
                                write_session_meta=session_meta,
                                codec=Codec.CODEC_RAW,
                                written_at=written_at2,
                            ),
                            StreamReadMessage.ReadResponse.Batch(
                                message_data=[
                                    StreamReadMessage.ReadResponse.MessageData(
                                        offset=partition2_mess2_expected_offset,
                                        seq_no=3,
                                        created_at=created_at3,
                                        data=data2,
                                        metadata_items={},
                                        uncompresed_size=len(data2),
                                        message_group_id=message_group_id,
                                    ),
                                    StreamReadMessage.ReadResponse.MessageData(
                                        offset=partition2_mess3_expected_offset,
                                        seq_no=5,
                                        created_at=created_at4,
                                        data=data,
                                        metadata_items={},
                                        uncompresed_size=len(data),
                                        message_group_id=message_group_id2,
                                    ),
                                ],
                                producer_id=producer_id2,
                                write_session_meta=session_meta2,
                                codec=Codec.CODEC_RAW,
                                written_at=written_at2,
                            ),
                        ],
                    ),
                ],
            )
        )

        last0 = batches[0]
        last1 = batches[1]
        last2 = batches[2]

        assert last0 == PublicBatch(
            messages=[
                PublicMessage(
                    seqno=3,
                    created_at=created_at,
                    message_group_id=message_group_id,
                    session_metadata=session_meta,
                    offset=partition1_mess1_expected_offset,
                    written_at=written_at,
                    producer_id=producer_id,
                    data=data,
                    metadata_items={},
                    _partition_session=partition_session,
                    _commit_start_offset=partition1_mess1_expected_offset,
                    _commit_end_offset=partition1_mess1_expected_offset + 1,
                )
            ],
            _partition_session=partition_session,
            _bytes_size=1,
            _codec=Codec.CODEC_RAW,
        )
        assert last1 == PublicBatch(
            messages=[
                PublicMessage(
                    seqno=2,
                    created_at=created_at2,
                    message_group_id=message_group_id,
                    session_metadata=session_meta,
                    offset=partition2_mess1_expected_offset,
                    written_at=written_at2,
                    producer_id=producer_id,
                    data=data,
                    metadata_items={},
                    _partition_session=second_partition_session,
                    _commit_start_offset=partition2_mess1_expected_offset,
                    _commit_end_offset=partition2_mess1_expected_offset + 1,
                )
            ],
            _partition_session=second_partition_session,
            _bytes_size=1,
            _codec=Codec.CODEC_RAW,
        )
        assert last2 == PublicBatch(
            messages=[
                PublicMessage(
                    seqno=3,
                    created_at=created_at3,
                    message_group_id=message_group_id,
                    session_metadata=session_meta2,
                    offset=partition2_mess2_expected_offset,
                    written_at=written_at2,
                    producer_id=producer_id2,
                    data=data2,
                    metadata_items={},
                    _partition_session=second_partition_session,
                    _commit_start_offset=partition2_mess2_expected_offset,
                    _commit_end_offset=partition2_mess2_expected_offset + 1,
                ),
                PublicMessage(
                    seqno=5,
                    created_at=created_at4,
                    message_group_id=message_group_id2,
                    session_metadata=session_meta2,
                    offset=partition2_mess3_expected_offset,
                    written_at=written_at2,
                    producer_id=producer_id,
                    data=data,
                    metadata_items={},
                    _partition_session=second_partition_session,
                    _commit_start_offset=partition2_mess3_expected_offset,
                    _commit_end_offset=partition2_mess3_expected_offset + 1,
                ),
            ],
            _partition_session=second_partition_session,
            _bytes_size=1,
            _codec=Codec.CODEC_RAW,
        )

    @pytest.mark.parametrize(
        "batches_before,expected_message,batches_after",
        [
            ({}, None, {}),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    )
                },
                stub_message(1),
                {},
            ),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1), stub_message(2)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(3), stub_message(4)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
                stub_message(1),
                {
                    0: PublicBatch(
                        messages=[stub_message(2)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(3), stub_message(4)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
            ),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(2), stub_message(3)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
                stub_message(1),
                {
                    1: PublicBatch(
                        messages=[stub_message(2), stub_message(3)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    )
                },
            ),
        ],
    )
    async def test_read_message(
        self,
        stream_reader,
        batches_before: list[datatypes.PublicBatch],
        expected_message: PublicMessage,
        batches_after: list[datatypes.PublicBatch],
    ):
        stream_reader._message_batches = OrderedDict(batches_before)
        mess = stream_reader.receive_message_nowait()

        assert mess == expected_message
        assert dict(stream_reader._message_batches) == batches_after

    @pytest.mark.parametrize(
        "batches,expected_order",
        [
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1)],
                        _partition_session=stub_partition_session(0, ended=True),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    )
                },
                [1],
            ),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1), stub_message(2)],
                        _partition_session=stub_partition_session(0, ended=True),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(3), stub_message(4)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
                [1, 2, 3, 4],
            ),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1), stub_message(2)],
                        _partition_session=stub_partition_session(0),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(3), stub_message(4)],
                        _partition_session=stub_partition_session(1, ended=True),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                    2: PublicBatch(
                        messages=[stub_message(5)],
                        _partition_session=stub_partition_session(2),
                        _bytes_size=0,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
                [1, 3, 4, 5, 2],
            ),
        ],
    )
    async def test_read_message_autosplit_order(
        self,
        stream_reader,
        batches: dict[int, datatypes.PublicBatch],
        expected_order: list[int],
    ):
        stream_reader._message_batches = OrderedDict(batches)

        for session_id, batch in batches.items():
            ps = batch._partition_session
            stream_reader._partition_sessions[session_id] = ps

        result = []
        for _ in range(len(expected_order)):
            mess = stream_reader.receive_message_nowait()
            result.append(mess.data)

        assert result == expected_order
        assert stream_reader.receive_message_nowait() is None

    @pytest.mark.parametrize(
        "batches_before,max_messages,actual_messages,batches_after",
        [
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    )
                },
                None,
                1,
                {},
            ),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1), stub_message(2)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(3), stub_message(4)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
                1,
                1,
                {
                    1: PublicBatch(
                        messages=[stub_message(3), stub_message(4)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    ),
                    0: PublicBatch(
                        messages=[stub_message(2)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=2,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
            ),
            (
                {
                    0: PublicBatch(
                        messages=[stub_message(1)],
                        _partition_session=stub_partition_session(),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    ),
                    1: PublicBatch(
                        messages=[stub_message(2), stub_message(3)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    ),
                },
                100,
                1,
                {
                    1: PublicBatch(
                        messages=[stub_message(2), stub_message(3)],
                        _partition_session=stub_partition_session(1),
                        _bytes_size=4,
                        _codec=Codec.CODEC_RAW,
                    )
                },
            ),
        ],
    )
    async def test_read_batch_max_messages(
        self,
        stream_reader,
        batches_before: list[datatypes.PublicBatch],
        max_messages: int | None,
        actual_messages: int,
        batches_after: list[datatypes.PublicBatch],
    ):
        stream_reader._message_batches = OrderedDict(batches_before)
        batch = stream_reader.receive_batch_nowait(max_messages=max_messages)

        assert len(batch.messages) == actual_messages
        assert stream_reader._message_batches == OrderedDict(batches_after)

    @pytest.mark.parametrize(
        "max_messages,max_bytes,actual_messages",
        [
            (None, None, 4),  # no limits -> whole batch
            (None, 100, 4),  # max_bytes above total -> whole batch
            (None, 25, 2),  # batch is 40 bytes / 4 msgs = 10 each -> ~2 fit
            (None, 10, 1),  # exactly one message
            (None, 5, 1),  # below one message -> still return at least one
            (3, 25, 2),  # both limits -> smaller (bytes) wins
            (1, 100, 1),  # both limits -> smaller (messages) wins
            (0, None, 1),  # non-positive max_messages -> still at least one
        ],
    )
    async def test_read_batch_max_bytes(
        self,
        stream_reader,
        max_messages: int | None,
        max_bytes: int | None,
        actual_messages: int,
    ):
        stream_reader._message_batches = OrderedDict(
            {
                0: PublicBatch(
                    messages=[stub_message(i) for i in range(1, 5)],
                    _partition_session=stub_partition_session(),
                    _bytes_size=40,
                    _codec=Codec.CODEC_RAW,
                )
            }
        )
        batch = stream_reader.receive_batch_nowait(max_messages=max_messages, max_bytes=max_bytes)
        assert len(batch.messages) == actual_messages

    async def test_receive_whole_batch_releases_exact_bytes(self, stream_reader, monkeypatch):
        # Taking the whole batch must release its exact byte size back to the buffer,
        # even when the size is not divisible by the message count (no rounding loss).
        released = []
        monkeypatch.setattr(stream_reader, "_buffer_release_bytes", released.append)
        stream_reader._message_batches = OrderedDict(
            {
                0: PublicBatch(
                    messages=[stub_message(1), stub_message(2), stub_message(3)],
                    _partition_session=stub_partition_session(),
                    _bytes_size=100,  # not divisible by 3
                    _codec=Codec.CODEC_RAW,
                )
            }
        )
        batch = stream_reader.receive_batch_nowait()
        assert len(batch.messages) == 3
        assert released == [100]  # full size released, not (100 // 3) * 3 == 99
        assert stream_reader._message_batches == OrderedDict()  # nothing left buffered

    async def test_receive_partial_batch_releases_only_cut_bytes(self, stream_reader, monkeypatch):
        # A partial read releases only the taken bytes; the remainder stays buffered.
        released = []
        monkeypatch.setattr(stream_reader, "_buffer_release_bytes", released.append)
        stream_reader._message_batches = OrderedDict(
            {
                0: PublicBatch(
                    messages=[stub_message(1), stub_message(2), stub_message(3)],
                    _partition_session=stub_partition_session(),
                    _bytes_size=90,  # 30 per message
                    _codec=Codec.CODEC_RAW,
                )
            }
        )
        batch = stream_reader.receive_batch_nowait(max_messages=1)
        assert len(batch.messages) == 1
        assert released == [30]  # only the cut is released
        remainder = stream_reader._message_batches[0]
        assert len(remainder.messages) == 2
        assert remainder._bytes_size == 60  # remainder stays buffered

    async def test_local_buffer_is_updated_before_credit_release_failure(self, stream_reader, monkeypatch):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics
        partition_session = stub_partition_session()
        stream_reader._message_batches = OrderedDict(
            {
                0: PublicBatch(
                    messages=[stub_message(1), stub_message(2)],
                    _partition_session=partition_session,
                    _bytes_size=20,
                    _codec=Codec.CODEC_RAW,
                )
            }
        )
        monkeypatch.setattr(
            stream_reader,
            "_buffer_release_bytes",
            mock.Mock(side_effect=RuntimeError("credit release failed")),
        )

        with pytest.raises(RuntimeError, match="credit release failed"):
            stream_reader.receive_batch_nowait(max_messages=1)

        metrics.remove_local_buffer_messages.assert_called_once_with(1, partition_session)

    async def test_receive_batch_nowait(self, stream, stream_reader, partition_session):
        assert stream_reader.receive_batch_nowait() is None

        initial_buffer_size = stream_reader._buffer_size_bytes

        mess1 = self.create_message(partition_session, 1, 1)
        await self.send_message(stream_reader, mess1)

        mess2 = self.create_message(partition_session, 2, 1)
        await self.send_message(stream_reader, mess2, new_batch=False)

        assert stream_reader._buffer_size_bytes == initial_buffer_size - 2 * self.default_batch_size

        received = stream_reader.receive_batch_nowait()
        assert received == PublicBatch(
            messages=[mess1, mess2],
            _partition_session=mess1._partition_session,
            _bytes_size=self.default_batch_size * 2,
            _codec=Codec.CODEC_RAW,
        )

        assert stream_reader._buffer_size_bytes == initial_buffer_size - 2 * self.default_batch_size

        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

    async def test_receive_message_nowait(self, stream, stream_reader, partition_session):
        assert stream_reader.receive_batch_nowait() is None
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream_reader._metrics = metrics

        initial_buffer_size = stream_reader._buffer_size_bytes

        await self.send_batch(
            stream_reader,
            [
                self.create_message(partition_session, 1, 1),
                self.create_message(partition_session, 2, 1),
            ],
        )
        await self.send_batch(
            stream_reader,
            [
                self.create_message(partition_session, 10, 1),
            ],
            new_batch=False,
        )

        assert stream_reader._buffer_size_bytes == initial_buffer_size - 2 * self.default_batch_size

        for expected_seqno in [1, 2, 10]:
            mess = stream_reader.receive_message_nowait()
            assert mess.seqno == expected_seqno

        assert metrics.remove_local_buffer_messages.call_args_list == [mock.call(1, partition_session)] * 3
        assert stream_reader._buffer_size_bytes == initial_buffer_size - 2 * self.default_batch_size

    async def test_update_token(self, stream):
        settings = PublicReaderSettings(
            consumer="test-consumer",
            topic="test-topic",
            update_token_interval=0.1,
        )
        reader = await self.get_started_reader(stream, settings, get_token_function=lambda: "foo-bar")

        assert stream.from_client.empty()

        expected = StreamReadMessage.FromClient(UpdateTokenRequest(token="foo-bar"))
        got = await wait_for_fast(stream.from_client.get())
        assert expected == got, "send update token request"

        await asyncio.sleep(0.2)
        assert stream.from_client.empty(), "no answer - no new update request"

        await stream.from_server.put(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=UpdateTokenResponse(),
            )
        )

        got = await wait_for_fast(stream.from_client.get())
        assert expected == got

        await reader.close(False)

    async def test_read_unknown_message(self, stream, stream_reader, caplog):
        class TestMessage:
            pass

        # noinspection PyTypeChecker
        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(
                    status=issues.StatusCode.SUCCESS,
                    issues=[],
                ),
                server_message=TestMessage(),
            )
        )

        def logged():
            return any(TestMessage.__name__ in rec.message for rec in caplog.records)

        await wait_condition(logged)

    async def test_init_timeout_parameter(self, stream, default_reader_settings):
        """Test that ReaderStream._start calls stream.receive with timeout=10"""
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            default_reader_settings,
            reader_name=f"reader-{self.default_reader_reconnector_id}",
        )
        init_message = default_reader_settings._init_message()

        # Mock stream.receive to check if timeout is passed
        with mock.patch.object(stream, "receive") as mock_receive:
            mock_receive.return_value = StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.InitResponse(session_id="test_session"),
            )

            await reader._start(stream, init_message)

            # Verify that receive was called with timeout
            mock_receive.assert_called_with(timeout=DEFAULT_INITIAL_RESPONSE_TIMEOUT)

        await reader.close(False)

    async def test_unexpected_reader_handshake(self, stream, default_reader_settings):
        reader = ReaderStream(self.default_reader_reconnector_id, default_reader_settings, reader_name="reader")
        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=UpdateTokenResponse(),
            )
        )
        try:
            with pytest.raises(TopicReaderError, match="Unexpected message after InitRequest"):
                await reader._start(stream, default_reader_settings._init_message())
        finally:
            await reader.close(False)

    async def test_duplicate_partition_start_keeps_original_session(
        self, stream_reader_finish_with_error, partition_session
    ):
        reader = stream_reader_finish_with_error
        request = StreamReadMessage.StartPartitionSessionRequest(
            partition_session=StreamReadMessage.PartitionSession(
                partition_session_id=partition_session.id,
                path=partition_session.topic_path,
                partition_id=partition_session.partition_id,
            ),
            committed_offset=0,
            partition_offsets=OffsetsRange(0, 0),
        )
        await reader._on_start_partition_session(request)
        error = reader._get_first_error()
        assert isinstance(error, TopicReaderError)
        assert f"Double start partition session: {partition_session.id}" in str(error)
        assert reader._partition_sessions[partition_session.id] is partition_session

    async def test_init_timeout_behavior(self, stream, default_reader_settings):
        """Test that ReaderStream._start raises TopicReaderError when receive times out"""
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            default_reader_settings,
            reader_name=f"reader-{self.default_reader_reconnector_id}",
        )
        init_message = default_reader_settings._init_message()

        # Mock stream.receive to directly raise TimeoutError when called with timeout
        async def timeout_receive(timeout=None):
            if timeout == DEFAULT_INITIAL_RESPONSE_TIMEOUT:
                raise asyncio.TimeoutError("Simulated timeout")
            return StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.InitResponse(session_id="test_session"),
            )

        with (
            mock.patch.object(stream, "receive", side_effect=timeout_receive),
            pytest.raises(TopicReaderError, match="Timeout waiting for init response"),
        ):
            await reader._start(stream, init_message)

        await reader.close(False)


@pytest.mark.asyncio
class TestReaderReconnector:
    @pytest.mark.parametrize("configured_reader_name", [None, "", "payments-worker"])
    async def test_reconnect_on_repeatable_error(self, monkeypatch, configured_reader_name):
        test_error = issues.Overloaded("test error")
        metrics = mock.Mock(spec=TopicReaderMetrics)
        create_metrics = mock.Mock(return_value=metrics)
        monkeypatch.setattr(topic_reader_asyncio, "create_topic_reader_metrics", create_metrics)
        message_waited = asyncio.Event()

        async def wait_error():
            await message_waited.wait()
            raise test_error

        reader_stream_mock_with_error = mock.Mock(ReaderStream)
        reader_stream_mock_with_error._id = 0
        reader_stream_mock_with_error.wait_error = mock.AsyncMock(side_effect=wait_error)

        async def wait_messages_with_error():
            message_waited.set()
            raise test_error

        reader_stream_mock_with_error.wait_messages = mock.AsyncMock(side_effect=wait_messages_with_error)

        async def wait_forever():
            f = asyncio.Future()
            await f

        reader_stream_with_messages = mock.Mock(ReaderStream)
        reader_stream_with_messages._id = 0
        reader_stream_with_messages.wait_error = mock.AsyncMock(side_effect=wait_forever)
        reader_stream_with_messages.wait_messages.return_value = None

        stream_index = 0

        async def stream_create(
            reader_reconnector_id: int,
            driver: SupportedDriverType,
            settings: PublicReaderSettings,
            *,
            reader_name: str,
            metrics: TopicReaderMetrics,
        ):
            nonlocal stream_index
            reader_names.append(reader_name)
            reader_metrics.append(metrics)
            stream_index += 1
            if stream_index == 1:
                return reader_stream_mock_with_error
            if stream_index == 2:
                return reader_stream_with_messages
            raise Exception("unexpected create stream")

        reader_names = []
        reader_metrics = []
        settings = PublicReaderSettings("", "", reader_name=configured_reader_name)
        retry_settings = settings._retry_settings().with_slow_backoff(BackoffSettings(slot_duration=0))
        monkeypatch.setattr(settings, "_retry_settings", lambda: retry_settings)

        with mock.patch.object(ReaderStream, "create", stream_create):
            reconnector = ReaderReconnector(mock.Mock(), settings)
            try:
                await asyncio.wait_for(reconnector.wait_message(), timeout=1.0)
            finally:
                await reconnector.close(flush=False)

        assert reader_names == [reconnector._reader_name, reconnector._reader_name]
        assert reader_metrics == [metrics, metrics]
        assert reconnector._metrics is metrics
        expected_reader_name = configured_reader_name or f"reader-{reconnector._id}"
        assert reconnector._reader_name == expected_reader_name
        create_metrics.assert_called_once_with(
            reconnector._driver,
            consumer_name="",
            reader_name=configured_reader_name,
            topics=reconnector._settings.topic,
        )
        reader_stream_mock_with_error.wait_error.assert_any_await()
        reader_stream_mock_with_error.wait_messages.assert_any_await()
        metrics.record_session_error.assert_called_once_with(test_error, True)
        metrics.close.assert_called_once_with()

    async def test_stream_cleanup_failure_preserves_terminal_error(self, default_reader_settings):
        error = issues.BadRequest("read failed")
        stream = mock.Mock(spec=ReaderStream)
        stream._id = 1
        stream.wait_error = mock.AsyncMock(side_effect=error)
        stream.close = mock.AsyncMock(side_effect=[RuntimeError("cleanup failed"), None])

        with mock.patch.object(ReaderStream, "create", return_value=stream):
            reconnector = ReaderReconnector(mock.Mock(), default_reader_settings)
            try:
                with pytest.raises(issues.BadRequest) as raised:
                    await asyncio.wait_for(reconnector.wait_message(), timeout=5)
                assert raised.value is error
                stream.close.assert_awaited_once_with(flush=False)
            finally:
                await reconnector.close(flush=False)

    async def test_non_retriable_connection_error_records_stop(self):
        test_error = issues.BadRequest("test error")
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reconnector = object.__new__(ReaderReconnector)
        reconnector._id = 1
        reconnector._driver = mock.Mock()
        reconnector._settings = PublicReaderSettings("", "", reader_name="reader")
        reconnector._reader_name = "reader"
        reconnector._metrics = metrics
        reconnector._log_prefix = "test-reader"
        reconnector._closed = False
        reconnector._stream_reader = None
        reconnector._first_error = asyncio.get_running_loop().create_future()
        reconnector._state_changed = asyncio.Event()

        with mock.patch.object(ReaderStream, "create", mock.AsyncMock(side_effect=test_error)):
            await reconnector._connection_loop()

        metrics.record_session_error.assert_called_once_with(test_error, False)
        assert reconnector._first_error.result() is test_error

    async def test_stream_end_records_session_closed(self):
        test_error = TopicReaderStreamClosedError()
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reconnector = object.__new__(ReaderReconnector)
        reconnector._id = 1
        reconnector._driver = mock.Mock()
        reconnector._settings = PublicReaderSettings("", "", reader_name="reader")
        reconnector._reader_name = "reader"
        reconnector._metrics = metrics
        reconnector._log_prefix = "test-reader"
        reconnector._closed = False
        reconnector._stream_reader = None
        reconnector._first_error = asyncio.get_running_loop().create_future()
        reconnector._state_changed = asyncio.Event()

        with mock.patch.object(ReaderStream, "create", mock.AsyncMock(side_effect=test_error)):
            await reconnector._connection_loop()

        metrics.record_session_error.assert_called_once_with(test_error, False, session_closed=True)
        assert reconnector._first_error.result() is test_error

    async def test_connection_error_during_close_is_not_recorded(self):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reconnector = object.__new__(ReaderReconnector)
        reconnector._id = 1
        reconnector._driver = mock.Mock()
        reconnector._settings = PublicReaderSettings("", "", reader_name="reader")
        reconnector._reader_name = "reader"
        reconnector._metrics = metrics
        reconnector._log_prefix = "test-reader"
        reconnector._closed = False
        reconnector._stream_reader = None

        async def close_during_create(*args, **kwargs):
            reconnector._closed = True
            raise TopicReaderStreamClosedError

        with mock.patch.object(ReaderStream, "create", close_during_create):
            await reconnector._connection_loop()

        metrics.record_session_error.assert_not_called()

    @pytest.mark.parametrize(
        "close_error",
        [RuntimeError("stream close failed"), asyncio.CancelledError()],
        ids=["error", "cancelled"],
    )
    async def test_close_unregisters_metrics_after_stream_close_failure(self, close_error):
        stream = mock.Mock(spec=ReaderStream)
        stream.close = mock.AsyncMock(side_effect=close_error)
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reconnector = object.__new__(ReaderReconnector)
        reconnector._log_prefix = "test-reader"
        reconnector._closed = False
        reconnector._stream_reader = stream
        reconnector._first_error = asyncio.get_running_loop().create_future()
        reconnector._state_changed = asyncio.Event()
        reconnector._background_tasks = set()
        reconnector._metrics = metrics

        with pytest.raises(type(close_error)):
            await reconnector.close(flush=False)

        assert reconnector._closed
        metrics.close.assert_called_once_with()

    async def test_receive_batch_records_only_returned_messages(self):
        partition_session = stub_partition_session()
        partition_session.topic_path = "/Root/orders"
        batch = PublicBatch(
            messages=[stub_message(1), stub_message(2)],
            _partition_session=partition_session,
            _bytes_size=20,
            _codec=Codec.CODEC_RAW,
        )
        stream = mock.Mock(spec=ReaderStream)
        stream.receive_batch_nowait.side_effect = [batch, None]
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reconnector = object.__new__(ReaderReconnector)
        reconnector._stream_reader = stream
        reconnector._metrics = metrics

        assert reconnector.receive_batch_nowait(max_messages=2, max_bytes=100) is batch
        assert reconnector.receive_batch_nowait() is None

        metrics.record_delivered_messages.assert_called_once_with(2, "/Root/orders")

    async def test_receive_message_records_only_returned_message(self):
        message = stub_message(1)
        message._partition_session.topic_path = "/Root/orders"
        stream = mock.Mock(spec=ReaderStream)
        stream.receive_message_nowait.side_effect = [message, None]
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reconnector = object.__new__(ReaderReconnector)
        reconnector._stream_reader = stream
        reconnector._metrics = metrics

        assert reconnector.receive_message_nowait() is message
        assert reconnector.receive_message_nowait() is None

        metrics.record_delivered_messages.assert_called_once_with(1, "/Root/orders")

    async def test_disabled_delivery_skips_metric_arguments(self):
        message = object()
        batch = object()
        stream = mock.Mock(spec=ReaderStream)
        stream.receive_message_nowait.return_value = message
        stream.receive_batch_nowait.return_value = batch
        reconnector = object.__new__(ReaderReconnector)
        reconnector._stream_reader = stream
        reconnector._metrics = mock.Mock(spec=TopicReaderMetrics, events_enabled=False)
        assert reconnector.receive_message_nowait() is message
        assert reconnector.receive_batch_nowait() is batch
        reconnector._metrics.record_delivered_messages.assert_not_called()

    async def test_receive_batch_with_tx_records_after_successful_delivery(self):
        partition_session = stub_partition_session()
        partition_session.topic_path = "/Root/orders"
        batch = PublicBatch(
            messages=[stub_message(1), stub_message(2), stub_message(3)],
            _partition_session=partition_session,
            _bytes_size=30,
            _codec=Codec.CODEC_RAW,
        )
        stream = mock.Mock(spec=ReaderStream)
        stream.receive_batch_nowait.return_value = batch
        metrics = mock.Mock(spec=TopicReaderMetrics)
        tx = mock.Mock()
        tx.tx_id = "tx-1"
        reconnector = object.__new__(ReaderReconnector)
        reconnector._stream_reader = stream
        reconnector._metrics = metrics
        reconnector._tx_to_batches_map = {}
        reconnector._loop = asyncio.get_running_loop()

        result = reconnector.receive_batch_with_tx_nowait(tx, max_messages=3)

        assert result is batch
        assert reconnector._tx_to_batches_map["tx-1"] == [batch]
        metrics.record_delivered_messages.assert_called_once_with(3, "/Root/orders")

    async def test_receive_batch_with_tx_does_not_record_failed_delivery(self):
        partition_session = stub_partition_session()
        batch = PublicBatch(
            messages=[stub_message(1)],
            _partition_session=partition_session,
            _bytes_size=10,
            _codec=Codec.CODEC_RAW,
        )
        stream = mock.Mock(spec=ReaderStream)
        stream.receive_batch_nowait.return_value = batch
        metrics = mock.Mock(spec=TopicReaderMetrics)
        tx = mock.Mock()
        tx.tx_id = "tx-1"
        tx._add_callback.side_effect = [None, None, None, RuntimeError("callback failed")]
        reconnector = object.__new__(ReaderReconnector)
        reconnector._stream_reader = stream
        reconnector._metrics = metrics
        reconnector._tx_to_batches_map = {}
        reconnector._loop = asyncio.get_running_loop()

        with pytest.raises(RuntimeError, match="callback failed"):
            reconnector.receive_batch_with_tx_nowait(tx)

        metrics.record_delivered_messages.assert_not_called()

    @pytest.mark.parametrize("rpc_error", [None, RuntimeError("rpc failed")], ids=["success", "rpc-failure"])
    async def test_transaction_commit_records_queued_ranges(self, rpc_error):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream = mock.Mock(spec=ReaderStream)
        stream._id = 513
        stream._partition_sessions = {}

        def batch(topic, partition_session_id, partition_id, start, end):
            partition_session = stub_partition_session(partition_session_id)
            partition_session.topic_path = topic
            partition_session.partition_id = partition_id
            stream._partition_sessions[partition_session_id] = partition_session
            result = mock.Mock(spec=PublicBatch)
            result._partition_session = partition_session
            result._commit_get_offsets_range.return_value = OffsetsRange(start, end)
            return result

        batches = [
            batch("/Root/orders", 1, 10, 5, 7),
            batch("/Root/orders", 2, 20, 11, 14),
            batch("/Root/refunds", 3, 30, 20, 24),
        ]
        tx = mock.Mock()
        tx.tx_id = "tx-1"

        reconnector = object.__new__(ReaderReconnector)
        reconnector._settings = PublicReaderSettings(consumer="analytics", topic="/Root/orders")
        reconnector._stream_reader = stream
        reconnector._tx_to_batches_map = {tx.tx_id: batches}
        reconnector._metrics = metrics
        reconnector._do_commit_batches_with_tx_call = mock.AsyncMock(side_effect=rpc_error)

        await reconnector._commit_batches_with_tx(tx)

        assert metrics.record_commit_queued.call_args_list == [
            mock.call(2, "/Root/orders"),
            mock.call(3, "/Root/orders"),
            mock.call(4, "/Root/refunds"),
        ]
        metrics.record_commit_offset_queued.assert_not_called()
        reconnector._do_commit_batches_with_tx_call.assert_awaited_once()
        if rpc_error is None:
            assert reconnector._tx_to_batches_map[tx.tx_id] == batches
        else:
            assert tx.tx_id not in reconnector._tx_to_batches_map

    async def test_expired_transaction_commit_is_not_recorded(self):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        stream = mock.Mock(spec=ReaderStream)
        stream._id = 514
        stream._partition_sessions = {}
        partition_session = stub_partition_session(1)
        batch = mock.Mock(spec=PublicBatch)
        batch._partition_session = partition_session
        batch._commit_get_offsets_range.return_value = OffsetsRange(5, 7)
        tx = mock.Mock()
        tx.tx_id = "tx-1"

        reconnector = object.__new__(ReaderReconnector)
        reconnector._settings = PublicReaderSettings(consumer="analytics", topic="/Root/orders")
        reconnector._stream_reader = stream
        reconnector._tx_to_batches_map = {tx.tx_id: [batch]}
        reconnector._metrics = metrics
        reconnector._do_commit_batches_with_tx_call = mock.AsyncMock()

        await reconnector._commit_batches_with_tx(tx)

        metrics.record_commit_queued.assert_not_called()
        metrics.record_commit_offset_queued.assert_not_called()
        reconnector._do_commit_batches_with_tx_call.assert_not_awaited()

    async def test_failed_rollback_releases_batches_after_transaction_id_is_reset(self):
        reader = object.__new__(ReaderReconnector)
        reader._loop = asyncio.get_running_loop()
        reader._stream_reader = None
        reader._tx_to_batches_map = {}
        tx = mock.Mock(tx_id="tx-1")
        reader._init_tx(tx)
        reader._tx_to_batches_map["tx-1"].append(mock.Mock(spec=PublicBatch))
        callbacks = {event: callback for (event, callback, _loop), _ in tx._add_callback.call_args_list}

        tx.tx_id = None
        await callbacks[topic_reader_asyncio.TxEvent.AFTER_ROLLBACK](tx, exc=RuntimeError("rollback failed"))

        assert not reader._tx_to_batches_map

    @pytest.mark.parametrize("commit_error", [None, RuntimeError("commit failed")], ids=["success", "failure"])
    async def test_transaction_commit_records_acknowledged_ranges_only_on_success(self, commit_error):
        metrics = mock.Mock(spec=TopicReaderMetrics)

        def batch(topic, start, end):
            result = mock.Mock(spec=PublicBatch)
            result._partition_session = stub_partition_session(start)
            result._partition_session.topic_path = topic
            result._commit_get_offsets_range.return_value = OffsetsRange(start, end)
            return result

        tx = mock.Mock()
        tx.tx_id = "tx-1"
        batches = [
            batch("/Root/orders", 5, 7),
            batch("/Root/orders", 11, 14),
            batch("/Root/refunds", 20, 24),
        ]
        reconnector = object.__new__(ReaderReconnector)
        reconnector._tx_to_batches_map = {}
        reconnector._loop = asyncio.get_running_loop()
        reconnector._init_tx(tx)
        reconnector._tx_to_batches_map[tx.tx_id].extend(batches)
        callbacks = {event: callback for (event, callback, _loop), _ in tx._add_callback.call_args_list}
        reconnector._metrics = metrics
        reconnector._stream_reader = mock.Mock(spec=ReaderStream)

        if commit_error:
            tx.tx_id = None
        await callbacks[topic_reader_asyncio.TxEvent.AFTER_COMMIT](tx, exc=commit_error)

        assert not reconnector._tx_to_batches_map
        if commit_error is None:
            assert metrics.record_commit_acknowledged.call_args_list == [
                mock.call(2, "/Root/orders"),
                mock.call(3, "/Root/orders"),
                mock.call(4, "/Root/refunds"),
            ]
            metrics.record_commit_offset_acknowledged.assert_not_called()
            reconnector._stream_reader._set_first_error.assert_not_called()
        else:
            metrics.record_commit_acknowledged.assert_not_called()
            metrics.record_commit_offset_acknowledged.assert_not_called()
            reconnector._stream_reader._set_first_error.assert_called_once()

    async def test_close_during_reconnect_does_not_hang(self):
        # The connection loop must stop on reader.close() even while it is closing the old
        # stream during a reconnect, instead of swallowing the cancellation and bringing up
        # a new (zombie) stream while close() hangs forever.
        finally_close_started = asyncio.Event()
        held = {"done": False}

        async def wait_error():
            raise issues.Unavailable("trigger reconnect")

        async def slow_close(flush=False):
            if not held["done"]:
                held["done"] = True
                finally_close_started.set()
                await asyncio.Event().wait()  # parked until reader.close() cancels the loop

        stream1 = mock.Mock(ReaderStream)
        stream1._id = 1
        stream1.wait_error = mock.AsyncMock(side_effect=wait_error)
        stream1.close = mock.AsyncMock(side_effect=slow_close)

        async def wait_forever():
            await asyncio.Future()

        stream2 = mock.Mock(ReaderStream)
        stream2._id = 2
        stream2.wait_error = mock.AsyncMock(side_effect=wait_forever)
        stream2.close = mock.AsyncMock()

        create_calls = 0

        async def stream_create(reader_reconnector_id, driver, settings, *, reader_name, metrics):
            nonlocal create_calls
            create_calls += 1
            return stream1 if create_calls == 1 else stream2

        with mock.patch.object(ReaderStream, "create", stream_create):
            reconnector = ReaderReconnector(mock.Mock(), PublicReaderSettings("", ""))
            await asyncio.wait_for(finally_close_started.wait(), timeout=2)
            await asyncio.wait_for(reconnector.close(flush=False), timeout=5)

        # The loop stopped on close instead of reconnecting into a second (zombie) stream.
        assert create_calls == 1

    async def test_create_closes_inflight_stream_on_cancel(self, default_reader_settings):
        # If create() is cancelled (e.g. reader.close() cancels the connection loop during a
        # reconnect) while parked on the init handshake, the in-flight gRPC stream must be
        # closed. Otherwise it leaks as a zombie read session that keeps holding the
        # consumer's partition on the server, and a fresh reader never gets it assigned.
        built = []

        class FakeStream(StreamMock):
            def __init__(self, *args, **kwargs):
                super().__init__()
                built.append(self)

            async def start(self, driver, stub, method):
                return None

        driver = mock.Mock()
        driver._credentials = None

        with mock.patch.object(topic_reader_asyncio, "GrpcWrapperAsyncIO", FakeStream):
            # Real create(); no InitResponse is sent, so it parks inside _start() on
            # `await stream.receive()` (the only reachable cancellation point in create()).
            create_task = asyncio.create_task(
                ReaderStream.create(
                    7,
                    driver,
                    default_reader_settings,
                    reader_name="reader-7",
                )
            )
            await wait_condition(lambda: bool(built) and not built[0].from_client.empty())
            assert not create_task.done()

            create_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await create_task

        assert built[0]._closed, "create() leaked the in-flight gRPC stream on cancel"

    async def test_wait_error_returns_on_cancelled_error_from_receive(self, default_reader_settings):
        receive_call = 0

        async def receive(timeout=None):
            nonlocal receive_call
            receive_call += 1
            if receive_call == 1:
                # first call: return init response (from _start)
                return StreamReadMessage.FromServer(
                    server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                    server_message=StreamReadMessage.InitResponse(session_id="test-session"),
                )
            # subsequent calls (from _read_messages_loop): simulate gRPC-level CancelledError
            raise asyncio.CancelledError

        stream = mock.MagicMock(spec=StreamMock)
        stream.receive = receive
        stream.write = mock.Mock()
        stream.close = mock.Mock()

        reader = ReaderStream(4, default_reader_settings, reader_name="reader-4")
        await reader._start(stream, default_reader_settings._init_message())

        # Bug: wait_error() hangs forever because _first_error is never set.
        # After the fix: wait_error() returns with a retriable ConnectionLost error.
        try:
            await asyncio.wait_for(reader.wait_error(), timeout=1.0)
        except asyncio.TimeoutError:
            pytest.fail(
                "wait_error() hung forever after CancelledError from receive() — "
                "bug: CancelledError bypasses 'except Exception' in _read_messages_loop"
            )
        except Exception:  # noqa: S110
            pass  # any error is fine, we just need wait_error() to not hang

        await reader.close(False)


@pytest.mark.asyncio
class TestReaderStreamBufferReleaseThreshold:
    default_reader_reconnector_id = 4

    @pytest.fixture
    def stream(self):
        return StreamMock()

    async def _get_started_reader(
        self,
        stream,
        threshold,
        buffer_size_bytes,
        default_executor,
        metrics=None,
    ) -> ReaderStream:
        settings = PublicReaderSettings(
            consumer="test-consumer",
            topic="test-topic",
            buffer_size_bytes=buffer_size_bytes,
            buffer_release_threshold=threshold,
            decoder_executor=default_executor,
        )
        reader_kwargs = {}
        if metrics is not None:
            reader_kwargs["metrics"] = metrics
        reader = ReaderStream(
            self.default_reader_reconnector_id,
            settings,
            reader_name=f"reader-{self.default_reader_reconnector_id}",
            **reader_kwargs,
        )
        init_message = object()
        start = asyncio.create_task(reader._start(stream, init_message))

        stream.from_server.put_nowait(
            StreamReadMessage.FromServer(
                server_status=ServerStatus(ydb_status_codes_pb2.StatusIds.SUCCESS, []),
                server_message=StreamReadMessage.InitResponse(session_id="test-session"),
            )
        )

        await wait_for_fast(stream.from_client.get())  # init request
        initial_read_req = await wait_for_fast(stream.from_client.get())
        assert isinstance(initial_read_req.client_message, StreamReadMessage.ReadRequest)
        assert initial_read_req.client_message.bytes_size == buffer_size_bytes

        await start
        return reader

    def _make_partition_session(self, reader: ReaderStream, session_id: int) -> datatypes.PartitionSession:
        ps = datatypes.PartitionSession(
            id=session_id,
            state=datatypes.PartitionSession.State.Active,
            topic_path="test-topic",
            partition_id=session_id,
            committed_offset=0,
            reader_reconnector_id=self.default_reader_reconnector_id,
            reader_stream_id=reader._id,
        )
        reader._partition_sessions[ps.id] = ps
        return ps

    def _make_batch(self, partition_session: datatypes.PartitionSession, bytes_size: int) -> datatypes.PublicBatch:
        return datatypes.PublicBatch(
            messages=[stub_message(1)],
            _partition_session=partition_session,
            _bytes_size=bytes_size,
            _codec=Codec.CODEC_RAW,
        )

    async def test_threshold_zero_sends_immediately(self, stream, default_executor):
        """threshold=0.0: every release sends a ReadRequest immediately."""
        reader = await self._get_started_reader(
            stream, threshold=0.0, buffer_size_bytes=1000, default_executor=default_executor
        )
        ps = self._make_partition_session(reader, session_id=1)

        reader._message_batches[ps.id] = self._make_batch(ps, 200)

        batch = reader.receive_batch_nowait()
        assert batch is not None

        msg = stream.from_client.get_nowait()
        assert isinstance(msg.client_message, StreamReadMessage.ReadRequest)
        assert msg.client_message.bytes_size == 200

        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        await reader.close(False)

    async def test_credit_balance_tracks_granted_consumed_and_released_bytes(self, stream, default_executor):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reader = await self._get_started_reader(
            stream,
            threshold=0.1,
            buffer_size_bytes=1000,
            default_executor=default_executor,
            metrics=metrics,
        )

        metrics.reset_credit_balance_bytes.assert_called_once_with(1000)

        reader._buffer_consume_bytes(200)
        reader._buffer_release_bytes(50)
        metrics.add_credit_balance_bytes.assert_called_once_with(-200)

        reader._buffer_release_bytes(50)
        assert metrics.add_credit_balance_bytes.call_args_list == [mock.call(-200), mock.call(100)]
        request = stream.from_client.get_nowait()
        assert request.client_message.bytes_size == 100

        await reader.close(False)
        assert metrics.reset_credit_balance_bytes.call_args_list == [mock.call(1000), mock.call()]

    async def test_credit_balance_is_not_replenished_when_read_request_fails(self, stream, default_executor):
        metrics = mock.Mock(spec=TopicReaderMetrics)
        reader = await self._get_started_reader(
            stream,
            threshold=0.1,
            buffer_size_bytes=1000,
            default_executor=default_executor,
            metrics=metrics,
        )
        stream.write = mock.Mock(side_effect=RuntimeError("write failed"))

        with pytest.raises(RuntimeError, match="write failed"):
            reader._buffer_release_bytes(100)

        metrics.add_credit_balance_bytes.assert_not_called()
        assert reader._buffer_size_bytes == 1000

        await reader.close(False)

    async def test_threshold_delays_release_while_messages_pending(self, stream, default_executor):
        """threshold=0.5: releases below threshold are not flushed, even when queue becomes empty."""
        reader = await self._get_started_reader(
            stream, threshold=0.5, buffer_size_bytes=1000, default_executor=default_executor
        )
        # min_bytes_to_flush = ceil(1000 * 0.5) = 500
        ps1 = self._make_partition_session(reader, session_id=1)
        ps2 = self._make_partition_session(reader, session_id=2)

        reader._message_batches[ps1.id] = self._make_batch(ps1, 200)
        reader._message_batches[ps2.id] = self._make_batch(ps2, 200)

        # Read first batch: 200 bytes freed, 200 < 500 threshold → no flush
        batch1 = reader.receive_batch_nowait()
        assert batch1 is not None
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        # Read second batch: 400 bytes freed total, 400 < 500 threshold → no flush even with empty queue
        batch2 = reader.receive_batch_nowait()
        assert batch2 is not None
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        await reader.close(False)

    async def test_threshold_flushes_when_bytes_reach_threshold(self, stream, default_executor):
        """threshold=0.3: flush when accumulated bytes reach threshold, even with items still queued."""
        reader = await self._get_started_reader(
            stream, threshold=0.3, buffer_size_bytes=1000, default_executor=default_executor
        )
        # min_bytes_to_flush = ceil(1000 * 0.3) = 300
        ps1 = self._make_partition_session(reader, session_id=1)
        ps2 = self._make_partition_session(reader, session_id=2)
        ps3 = self._make_partition_session(reader, session_id=3)

        reader._message_batches[ps1.id] = self._make_batch(ps1, 150)
        reader._message_batches[ps2.id] = self._make_batch(ps2, 150)
        reader._message_batches[ps3.id] = self._make_batch(ps3, 150)

        # Read first batch: 150 bytes, 150 < 300 threshold, queue not empty → no flush
        batch1 = reader.receive_batch_nowait()
        assert batch1 is not None
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        # Read second batch: 300 bytes total, 300 >= 300 threshold → flush with 300 bytes
        batch2 = reader.receive_batch_nowait()
        assert batch2 is not None

        msg = stream.from_client.get_nowait()
        assert isinstance(msg.client_message, StreamReadMessage.ReadRequest)
        assert msg.client_message.bytes_size == 300

        # pending is reset; read third batch: 150 bytes, 150 < 300 threshold → no flush
        batch3 = reader.receive_batch_nowait()
        assert batch3 is not None

        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        await reader.close(False)

    async def test_threshold_validation_rejects_invalid_values(self, default_executor):
        with pytest.raises(ValueError):
            PublicReaderSettings(
                consumer="test",
                topic="test-topic",
                buffer_release_threshold=1.1,
                decoder_executor=default_executor,
            )

        with pytest.raises(ValueError):
            PublicReaderSettings(
                consumer="test",
                topic="test-topic",
                buffer_release_threshold=-0.1,
                decoder_executor=default_executor,
            )

    async def test_threshold_one_flushes_when_bytes_match_buffer_size(self, stream, default_executor):
        """threshold=1.0: flush only when accumulated bytes reach the full buffer size."""
        reader = await self._get_started_reader(
            stream, threshold=1.0, buffer_size_bytes=1000, default_executor=default_executor
        )
        ps1 = self._make_partition_session(reader, session_id=1)
        ps2 = self._make_partition_session(reader, session_id=2)

        reader._message_batches[ps1.id] = self._make_batch(ps1, 500)
        reader._message_batches[ps2.id] = self._make_batch(ps2, 500)

        # Read first batch: 500 bytes freed, 500 < 1000 threshold → no flush
        reader.receive_batch_nowait()
        with pytest.raises(asyncio.QueueEmpty):
            stream.from_client.get_nowait()

        # Read second batch: 1000 bytes freed, 1000 >= 1000 threshold → flush
        reader.receive_batch_nowait()
        msg = stream.from_client.get_nowait()
        assert isinstance(msg.client_message, StreamReadMessage.ReadRequest)
        assert msg.client_message.bytes_size == 1000

        await reader.close(False)


def test_reader_settings_forward_reader_name():
    settings = PublicReaderSettings(
        consumer="analytics",
        topic="/Root/events",
        reader_name="payments-worker",
    )

    assert settings._init_message().reader_name == "payments-worker"
    assert settings._init_message(reader_name="reader-42").to_proto().reader_name == "reader-42"


def test_reader_settings_reject_non_string_reader_name():
    with pytest.raises(TypeError, match="reader_name"):
        PublicReaderSettings(
            consumer="analytics",
            topic="/Root/events",
            reader_name=42,
        )


@pytest.mark.asyncio
async def test_reader_reconnector_uses_configured_or_process_local_reader_name():
    async def wait_forever(self):
        await asyncio.Future()

    with mock.patch.object(ReaderReconnector, "_connection_loop", wait_forever):
        generated_from_none = ReaderReconnector(
            mock.Mock(),
            PublicReaderSettings("analytics", "/Root/events"),
        )
        generated_from_empty = ReaderReconnector(
            mock.Mock(),
            PublicReaderSettings("analytics", "/Root/events", reader_name=""),
        )
        configured = ReaderReconnector(
            mock.Mock(),
            PublicReaderSettings("analytics", "/Root/events", reader_name="payments-worker"),
        )

        assert generated_from_none._reader_name == f"reader-{generated_from_none._id}"
        assert generated_from_empty._reader_name == f"reader-{generated_from_empty._id}"
        assert generated_from_none._reader_name != generated_from_empty._reader_name
        assert configured._reader_name == "payments-worker"
        assert configured._log_prefix == f"topic reader reader_name='payments-worker' reader_id={configured._id!s}"

        await asyncio.gather(
            generated_from_none.close(flush=False),
            generated_from_empty.close(flush=False),
            configured.close(flush=False),
        )


def _collect_reader_name_during_registration():
    from ydb.observability.metrics import create_topic_reader_metrics

    class CollectOnHash(str):
        __slots__ = ()

        def __hash__(self):
            gc.collect()
            return super().__hash__()

    # Leave an active name owned only by an unreachable cycle.
    gc.disable()
    cycle = [create_topic_reader_metrics(None, None, "old")]
    cycle.append(cycle)
    del cycle

    current = create_topic_reader_metrics(None, None, CollectOnHash("new"))
    replacement = create_topic_reader_metrics(None, None, "old")
    replacement.close()
    current.close()


def test_reader_name_registration_allows_reentrant_finalization():
    process = multiprocessing.get_context("spawn").Process(target=_collect_reader_name_during_registration)
    process.start()
    try:
        process.join(timeout=10)
        assert process.exitcode == 0, "name registration did not finish successfully"
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


@pytest.mark.asyncio
async def test_reader_name_is_reserved_until_reconnector_closes():
    from ydb.observability import disable_metrics

    async def wait_forever(self):
        await asyncio.Future()

    disable_metrics()
    settings = PublicReaderSettings("analytics", "/Root/events", reader_name="shared-reader")
    with mock.patch.object(ReaderReconnector, "_connection_loop", wait_forever):
        first = ReaderReconnector(mock.Mock(), settings)
        try:
            with pytest.raises(ValueError, match="reader_name must be unique among active topic readers"):
                ReaderReconnector(mock.Mock(), settings)
        finally:
            await first.close(flush=False)

        replacement = ReaderReconnector(mock.Mock(), settings)
        await replacement.close(flush=False)


@pytest.mark.parametrize(
    "client_class, reader_class_name", [("TopicClient", "TopicReader"), ("TopicClientAsyncIO", "TopicReaderAsyncIO")]
)
def test_topic_clients_forward_reader_name(client_class, reader_class_name):
    from ydb import topic as topic_module

    client = object.__new__(getattr(topic_module, client_class))
    client._closed = False
    client._driver = mock.Mock()
    client._executor = mock.Mock()

    with mock.patch.object(topic_module, reader_class_name, return_value=mock.sentinel.reader) as reader_class:
        result = client.reader(
            "/Root/events",
            consumer="analytics",
            reader_name="payments-worker",
        )

    assert result is mock.sentinel.reader
    assert reader_class.call_args.args[1].reader_name == "payments-worker"
    client._closed = True


@pytest.fixture
def reader_reconnector(monkeypatch):
    reconnector = mock.create_autospec(ReaderReconnector, instance=True)
    reconnector._log_prefix = "reader"
    monkeypatch.setattr(topic_reader_asyncio, "ReaderReconnector", mock.Mock(return_value=reconnector))
    return reconnector


async def test_repeated_async_reader_close_rejects_second_call(default_reader_settings, reader_reconnector):
    reader = topic_reader_asyncio.PublicAsyncIOReader(mock.Mock(), default_reader_settings)
    await reader.close(flush=False)
    with pytest.raises(topic_reader_asyncio.TopicReaderClosedError):
        await reader.close()
    reader_reconnector.close.assert_awaited_once_with(False)


async def test_closed_sync_reader_rejects_receive_and_wait(default_reader_settings, reader_reconnector):
    from .topic_reader_sync import TopicReaderSync

    loop = asyncio.get_running_loop()
    reader = await asyncio.to_thread(TopicReaderSync, mock.Mock(), default_reader_settings, eventloop=loop)
    await asyncio.to_thread(reader.close, timeout=5)
    with pytest.raises(topic_reader_asyncio.TopicReaderClosedError):
        reader.receive_message(timeout=0)
    with pytest.raises(topic_reader_asyncio.TopicReaderClosedError):
        reader.async_wait_message()
    reader_reconnector.close.assert_awaited_once_with(True)


@pytest.mark.parametrize(
    "consumer, topic, field",
    [(42, "events", "customer"), ("reader", ["events", 42], "topic")],
)
def test_reader_rejects_invalid_subscription(consumer, topic, field):
    with pytest.raises(TypeError) as error:
        PublicReaderSettings(consumer=consumer, topic=topic)
    assert str(error.value) == f"Unsupported type for {field} field: '<class 'int'>'"
