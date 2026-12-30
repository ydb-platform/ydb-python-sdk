import asyncio
import datetime
import threading
from unittest import mock

import pytest

from ydb import connection
from ydb._grpc.grpcwrapper.ydb_topic import StreamWriteMessage, TransactionIdentity
from ydb._grpc.grpcwrapper.ydb_topic_public_types import PublicCodec, PublicDescribeTopicResult

from .topic_writer import (
    InternalMessage,
    PublicMessage,
    PublicWriterSettings,
    TopicWriterBufferFullError,
    TopicWriterClosedError,
    default_serializer_message_content,
    messages_to_proto_requests,
)
from .topic_writer_multi_asyncio import MultiWriterSettings
from .topic_writer_multi_sync import TopicWriterMultiSync
from .topic_writer_partition_chooser import (
    PARTITION_KEY_METADATA_KEY,
    PublicPartitionByKeyBound,
    PublicPartitionByKeyKafka,
    default_bound_key_hasher,
    murmur2_32,
    murmur64a,
)
from .topic_writer_sync import WriterSync


def test_default_serializer_encodes_none_as_empty_payload():
    assert default_serializer_message_content(None) == b""


def _partition_info(partition_id: int, from_bound: bytes | None = None, to_bound: bytes | None = None):
    key_range = None
    if from_bound is not None or to_bound is not None:
        key_range = PublicDescribeTopicResult.PartitionKeyRange(from_bound=from_bound or b"", to_bound=to_bound or b"")
    return PublicDescribeTopicResult.PartitionInfo(
        partition_id=partition_id,
        active=True,
        child_partition_ids=[],
        parent_partition_ids=[],
        partition_stats=None,
        key_range=key_range,
    )


def _make_msg(data: bytes, codec: PublicCodec = PublicCodec.RAW, seqno: int = 1) -> InternalMessage:
    msg = InternalMessage(PublicMessage(data=data, seqno=seqno, created_at=datetime.datetime(2026, 1, 1)))
    msg.codec = codec
    return msg


def _request_size(messages, tx_identity=None):
    return (
        StreamWriteMessage.FromClient(
            StreamWriteMessage.WriteRequest(
                messages=[msg.to_message_data() for msg in messages],
                codec=messages[0].codec,
                tx_identity=tx_identity,
            )
        )
        .to_proto()
        .ByteSize()
    )


class TestMessagesToProtoRequests:
    def test_alternating_codecs_keep_message_order(self):
        messages = [
            _make_msg(b"a", PublicCodec.RAW, seqno=1),
            _make_msg(b"b", PublicCodec.GZIP, seqno=2),
            _make_msg(b"c", PublicCodec.RAW, seqno=3),
        ]

        requests = messages_to_proto_requests(messages, None)

        assert [request.write_request.codec for request in requests] == [
            PublicCodec.RAW,
            PublicCodec.GZIP,
            PublicCodec.RAW,
        ]
        assert [[message.seq_no for message in request.write_request.messages] for request in requests] == [
            [1],
            [2],
            [3],
        ]

    @pytest.mark.parametrize("body_size", [0, 100, 127, 128, 16383, 16384])
    @pytest.mark.parametrize("limit_delta", [-1, 0, 1])
    @pytest.mark.parametrize("with_tx", [False, True])
    def test_serialized_size_controls_splitting(self, monkeypatch, body_size, limit_delta, with_tx):
        tx_identity = TransactionIdentity(tx_id="tx" * 100, session_id="session" * 100) if with_tx else None
        messages = [_make_msg(b"x" * body_size, seqno=i) for i in range(1, 4)]
        for message in messages:
            message.metadata_items = {"key-\N{SNOWMAN}": b"m" * 200, "empty": b""}
        limit = _request_size(messages, tx_identity) + limit_delta
        monkeypatch.setattr(connection, "_DEFAULT_MAX_GRPC_MESSAGE_SIZE", limit)

        requests = messages_to_proto_requests(messages, tx_identity)

        assert [len(request.write_request.messages) for request in requests] == ([2, 1] if limit_delta < 0 else [3])
        assert all(request.ByteSize() <= limit for request in requests)
        assert [message.seq_no for request in requests for message in request.write_request.messages] == [1, 2, 3]
        if tx_identity is not None:
            assert all(request.write_request.tx == tx_identity.to_proto() for request in requests)
        else:
            assert all(not request.write_request.HasField("tx") for request in requests)

    @pytest.mark.parametrize("with_metadata", [False, True])
    def test_oversized_message_is_sent_on_its_own(self, monkeypatch, with_metadata):
        message = _make_msg(b"x" * 200, seqno=2)
        if with_metadata:
            message.metadata_items = {"key": b"m" * 300}
        monkeypatch.setattr(connection, "_DEFAULT_MAX_GRPC_MESSAGE_SIZE", _request_size([message]) - 1)

        requests = messages_to_proto_requests([_make_msg(b"before"), message, _make_msg(b"after", seqno=3)], None)

        assert [[msg.seq_no for msg in request.write_request.messages] for request in requests] == [[1], [2], [3]]
        assert requests[1].ByteSize() > connection._DEFAULT_MAX_GRPC_MESSAGE_SIZE

    def test_empty(self):
        assert messages_to_proto_requests([], tx_identity=None) == []

    def test_single_message_produces_one_request(self):
        msg = _make_msg(b"hello", PublicCodec.RAW, seqno=1)
        requests = messages_to_proto_requests([msg], tx_identity=None)
        assert len(requests) == 1

    def test_request_codec_matches_messages(self):
        raw = _make_msg(b"a", PublicCodec.RAW, seqno=1)
        requests = messages_to_proto_requests([raw], tx_identity=None)
        assert requests[0].write_request.codec == PublicCodec.RAW

        gzip = _make_msg(b"b", PublicCodec.GZIP, seqno=1)
        requests = messages_to_proto_requests([gzip], tx_identity=None)
        assert requests[0].write_request.codec == PublicCodec.GZIP

    def test_same_codec_produces_single_request(self):
        msgs = [_make_msg(b"x", PublicCodec.RAW, seqno=i) for i in range(1, 4)]
        requests = messages_to_proto_requests(msgs, tx_identity=None)
        assert len(requests) == 1
        assert len(requests[0].write_request.messages) == 3

    def test_different_codecs_produce_separate_requests(self):
        raw = _make_msg(b"a", PublicCodec.RAW, seqno=1)
        gzip = _make_msg(b"b", PublicCodec.GZIP, seqno=2)
        requests = messages_to_proto_requests([raw, gzip], tx_identity=None)
        assert len(requests) == 2
        assert requests[0].write_request.codec == PublicCodec.RAW
        assert requests[1].write_request.codec == PublicCodec.GZIP

    @pytest.mark.parametrize("send_limit", [None, -1, 100_000_000])
    def test_size_exceeded_produces_multiple_requests(self, monkeypatch, send_limit):
        m1 = _make_msg(b"hello", PublicCodec.RAW, seqno=1)
        m2 = _make_msg(b"x", PublicCodec.RAW, seqno=2)
        monkeypatch.setattr(connection, "_DEFAULT_MAX_GRPC_MESSAGE_SIZE", _request_size([m1]))
        requests = messages_to_proto_requests([m1, m2], tx_identity=None, max_send_message_length=send_limit)
        assert len(requests) == 2
        assert requests[0].write_request.messages[0].seq_no == 1
        assert requests[1].write_request.messages[0].seq_no == 2

    def test_messages_order_preserved_within_request(self):
        msgs = [_make_msg(f"msg{i}".encode(), PublicCodec.RAW, seqno=i) for i in range(1, 5)]
        requests = messages_to_proto_requests(msgs, tx_identity=None)
        assert len(requests) == 1
        seq_nos = [m.seq_no for m in requests[0].write_request.messages]
        assert seq_nos == [1, 2, 3, 4]


@pytest.fixture
def background_loop():
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    assert ready.wait(timeout=5), "background event loop thread did not start in time"
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    t.join(timeout=5)
    assert not t.is_alive(), "background event loop thread did not stop in time"
    loop.close()


@pytest.fixture
def mock_reconnector(monkeypatch):
    def factory(reconnector_instance):
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_asyncio.WriterAsyncIOReconnector",
            mock.Mock(return_value=reconnector_instance),
        )
        return reconnector_instance

    return factory


class TestWriterSyncBuffer:
    def _make_writer(self, background_loop, reconnector, mock_reconnector):
        mock_reconnector(reconnector)
        settings = PublicWriterSettings(topic="/local/topic", producer_id="test-producer")
        return WriterSync(mock.Mock(), settings, eventloop=background_loop)

    def test_buffer_full_error_propagates(self, background_loop, mock_reconnector):
        class ImmediateFullReconnector:
            async def write_with_ack_future(self, messages):
                raise TopicWriterBufferFullError("buffer full")

            async def close(self, flush):
                pass

        writer = self._make_writer(background_loop, ImmediateFullReconnector(), mock_reconnector)
        with pytest.raises(TopicWriterBufferFullError):
            writer.write(PublicMessage(data=b"hello", seqno=1))
        writer.close(flush=False)

    def test_write_blocks_until_buffer_freed(self, background_loop, mock_reconnector):
        write_started = threading.Event()

        class BlockingReconnector:
            _release_event = None

            async def write_with_ack_future(self, messages):
                self._release_event = asyncio.Event()
                write_started.set()
                await self._release_event.wait()
                loop = asyncio.get_running_loop()
                futures = [loop.create_future() for _ in messages]
                for f in futures:
                    f.set_result(None)
                return futures

            async def release(self):
                if self._release_event:
                    self._release_event.set()

            async def close(self, flush):
                pass

        reconnector = BlockingReconnector()
        writer = self._make_writer(background_loop, reconnector, mock_reconnector)

        write_errors = []

        def do_write():
            try:
                writer.write(PublicMessage(data=b"hello", seqno=1))
            except Exception as e:
                write_errors.append(e)

        write_thread = threading.Thread(target=do_write, daemon=True)
        write_thread.start()

        assert write_started.wait(timeout=1.0), "write did not start"

        # Write thread is now blocked; release the mock to simulate buffer freed
        asyncio.run_coroutine_threadsafe(reconnector.release(), background_loop).result(timeout=1.0)

        write_thread.join(timeout=1.0)
        assert not write_thread.is_alive(), "write should have completed after buffer was freed"
        assert not write_errors, f"unexpected error: {write_errors}"

        writer.close(flush=False)


# Golden vectors generated from the YDB Go SDK pkg/xhash reference implementation
# (Murmur2Hash32 / Murmur2Hash64A, seed=0). A mismatch means keys would route to
# the wrong partition, so these are byte-exact assertions.
_MURMUR_GOLDEN = [
    ("", 0, 0),
    ("a", 2456313694, 510903276987443985),
    ("hello", 3848350155, 2191231550387646743),
    ("hello world, murmur2 hash", 1305234166, 15193844207144850389),
    ("мурмур2-хэш", 1364064206, 2094682108092698226),
    ("user-42", 3766944517, 17854748655353381905),
    ("0", 1111412596, 5533571732986600803),
    ("key-with-длинный-unicode-🚀", 901185517, 8765931500921732560),
]


@pytest.mark.parametrize("text,h32,h64", _MURMUR_GOLDEN)
def test_murmur_hashes_match_go_golden_vectors(text, h32, h64):
    data = text.encode("utf-8")
    assert murmur2_32(data, 0) == h32
    assert murmur64a(data, 0) == h64


def test_default_bound_key_hasher_is_big_endian_murmur64a():
    for text, _h32, h64 in _MURMUR_GOLDEN:
        assert default_bound_key_hasher(text) == h64.to_bytes(8, "big")


# Generated with Apache Kafka 4.2 Utils.murmur2 and Utils.toPositive in Java.
# Each row contains the unsigned hash and partition indices for N=3, 7, 16.
_KAFKA_GOLDEN = [
    ("", 0x106E08D9, (0, 2, 9)),
    ("a", 0xA2D0B27C, (1, 5, 12)),
    ("b", 0x918C0FF4, (2, 6, 4)),
    ("abc", 0x1C94221B, (0, 4, 11)),
    ("abcd", 0xB11AB5F4, (2, 5, 4)),
    ("abcde", 0x1B897EDD, (1, 4, 13)),
    ("abcdef", 0x6F7FDAFC, (0, 5, 12)),
    ("abcdefg", 0xEB595499, (1, 4, 9)),
    ("abcdefgh", 0xC70D55DD, (0, 0, 13)),
    ("hello", 0x7F1DDBBD, (0, 4, 13)),
    ("user-42", 0x5700682C, (1, 1, 12)),
    ("мурмур2-хэш", 0x071E5697, (1, 2, 7)),
    ("0", 0x39E0B3C4, (2, 3, 4)),
    ("zzz", 0x4712C76A, (1, 1, 10)),
    ("a\x00b", 0xFED14E49, (0, 5, 9)),
    ("🚀", 0x2D67D1C1, (1, 6, 1)),
    ("\u00e9", 0x0B24F487, (0, 4, 7)),
    ("e\u0301", 0x9D9EB11B, (1, 2, 11)),
    ("key-with-длинный-unicode-🚀", 0xEA98B0BC, (1, 0, 12)),
]


@pytest.mark.parametrize("key,hash32,indices", _KAFKA_GOLDEN)
def test_kafka_chooser_matches_apache_kafka_partition(key, hash32, indices):
    assert murmur2_32(key.encode("utf-8"), 0x9747B28C) == hash32
    for count, expected in zip((3, 7, 16), indices, strict=False):
        chooser = PublicPartitionByKeyKafka()
        chooser.add_partitions([_partition_info(i) for i in reversed(range(count))])
        assert chooser.choose_partition(PublicMessage(b"x", key=key)) == expected


def test_kafka_chooser_maps_index_to_sorted_partition_ids():
    chooser = PublicPartitionByKeyKafka()
    chooser.add_partitions([_partition_info(9), _partition_info(2)])
    chooser.add_partitions([_partition_info(5)])
    assert chooser.choose_partition(PublicMessage(b"x", key="a")) == 5


def test_kafka_chooser_rejects_key_ranges():
    chooser = PublicPartitionByKeyKafka()
    with pytest.raises(ValueError):
        chooser.add_partitions([_partition_info(0, from_bound=b"\x10")])


def test_kafka_chooser_raises_without_partitions():
    with pytest.raises(ValueError):
        PublicPartitionByKeyKafka().choose_partition(PublicMessage(b"x", key="k"))


def test_bound_chooser_routes_into_owning_key_range():
    lo = b"\x55" * 8
    hi = b"\xaa" * 8
    chooser = PublicPartitionByKeyBound()
    chooser.add_partitions([_partition_info(0), _partition_info(1, from_bound=lo), _partition_info(2, from_bound=hi)])

    for key in ["a", "b", "user-42", "hello", "zzz", "мурмур2-хэш", "0"]:
        hashed = default_bound_key_hasher(key)
        if hashed < lo:
            expected = 0
        elif hashed < hi:
            expected = 1
        else:
            expected = 2
        assert chooser.choose_partition(PublicMessage(b"x", key=key)) == expected


def test_bound_chooser_stamps_partition_key_metadata():
    chooser = PublicPartitionByKeyBound()
    chooser.add_partitions([_partition_info(0)])
    message = PublicMessage(b"x", key="user-42")
    chooser.choose_partition(message)
    assert message.metadata_items[PARTITION_KEY_METADATA_KEY] == default_bound_key_hasher("user-42")


def test_bound_chooser_requires_from_bound_on_non_first_partition():
    chooser = PublicPartitionByKeyBound()
    with pytest.raises(ValueError):
        chooser.add_partitions([_partition_info(0), _partition_info(1)])


def test_bound_chooser_accepts_partitions_in_any_order():
    """A valid range set must not be rejected just because it arrived out of order.

    DescribeTopic does not promise an ordering, so validation has to run on the sorted set:
    the partition with the open lower bound is the leftmost one, not necessarily the first
    argument.
    """
    lo = b"\x55" * 8
    reversed_order = [_partition_info(1, from_bound=lo), _partition_info(0)]

    chooser = PublicPartitionByKeyBound()
    chooser.add_partitions(reversed_order)

    assert sorted(p[-1] for p in chooser._partitions) == [0, 1]


def test_bound_chooser_rejects_key_above_the_last_to_bound():
    """A key outside every known range must fail routing instead of landing on a neighbour.

    The chooser only indexes `from_bound` and takes the greatest one <= the hashed key, so a
    key above the last partition's `to_bound` silently lands in that partition. That happens
    whenever the known partition set has a hole -- e.g. a split whose second child is not
    visible in DescribeTopic yet -- and sends the key into a *sibling* branch of the partition
    graph, breaking "one key -> one lineage".

    Per the C++ producer spec the lookup is two steps, not one:
        partition = greatest from_bound <= key
        check key < partition.to_bound
    and a key that maps to no ready leaf must be retried against a refreshed graph.

    The exact exception type is a fix-time decision; the contract asserted here is only that
    routing refuses to guess.
    """
    chooser = PublicPartitionByKeyBound(key_hasher=lambda key: key.encode("utf-8"))
    chooser.add_partitions([_partition_info(0, from_bound=b"", to_bound=b"m")])

    assert chooser.choose_partition(PublicMessage(b"x", key="apple")) == 0
    with pytest.raises((ValueError, RuntimeError)):
        chooser.choose_partition(PublicMessage(b"x", key="zebra"))


def test_bound_chooser_raises_without_partitions():
    with pytest.raises(ValueError):
        PublicPartitionByKeyBound().choose_partition(PublicMessage(b"x", key="k"))


def test_bound_chooser_rejects_key_below_every_from_bound():
    """A key under the leftmost bound means the partition set lost its first partition.

    Nothing owns that key, and picking the nearest partition anyway would put it in a range the
    server does not associate with it, so routing has to refuse instead of guessing.
    """
    chooser = PublicPartitionByKeyBound(key_hasher=lambda key: key.encode("utf-8"))
    chooser.add_partitions([_partition_info(1, from_bound=b"m", to_bound=b"")])

    with pytest.raises(RuntimeError):
        chooser.choose_partition(PublicMessage(b"x", key="apple"))


def test_kafka_chooser_rejects_a_fully_open_key_range():
    """An open range still means the topic is auto-partitioned.

    A single auto-partitioned partition reports ["", "") before its first split. Accepting it
    here would work right up until that split, and then break: the children come back bounded
    and modulo routing cannot place a key by bounds.
    """
    chooser = PublicPartitionByKeyKafka()
    with pytest.raises(ValueError):
        chooser.add_partitions([_partition_info(0, from_bound=b"", to_bound=b"")])


class _FakeMultiAsyncWriter:
    """Stand-in for the async multi-writer that the sync facade drives."""

    def __init__(self, driver=None, settings=None, _parent=None):
        self.calls = []
        self.closed_with = None

    async def wait_init(self):
        self.calls.append("wait_init")

    async def write(self, messages):
        self.calls.append(("write", messages))

    async def write_with_ack(self, messages):
        self.calls.append(("write_with_ack", messages))
        return "ack"

    async def flush(self):
        self.calls.append("flush")

    async def close(self, *, flush=True):
        self.closed_with = flush
        self.calls.append(("close", flush))


class TestTopicWriterMultiSync:
    """The sync facade owns no logic of its own: it must hand every call to the async writer
    on the shared loop and report closure honestly. These check that nothing is dropped or
    silently reordered on the way across the thread boundary."""

    @pytest.mark.parametrize("close_during_describe", [False, True])
    def test_describe_does_not_block_loop_or_inherit_waiter_timeout(self, background_loop, close_during_describe):
        started = threading.Event()
        release = threading.Event()
        request_settings = []

        class DelayedDriver:
            def __call__(self, request, stub, method, wrapper, settings=None):
                request_settings.append(settings)
                started.set()
                if not release.wait(timeout=2):
                    raise RuntimeError("DescribeTopic blocked the event loop")
                return mock.Mock(
                    to_public=mock.Mock(
                        return_value=mock.Mock(
                            partitions=[_partition_info(0)],
                            auto_partitioning_settings=None,
                        )
                    )
                )

        settings = MultiWriterSettings(topic="/local/topic", writer_idle_timeout_sec=0)
        writer = TopicWriterMultiSync(DelayedDriver(), settings, eventloop=background_loop)
        try:
            assert started.wait(timeout=1)
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0), background_loop).result(timeout=1)
            with pytest.raises(TimeoutError):
                writer.wait_init(timeout=0.01)

            if close_during_describe:
                writer.close(flush=False, timeout=1)
            release.set()
            asyncio.run_coroutine_threadsafe(background_loop.shutdown_default_executor(), background_loop).result(1)
            if close_during_describe:
                assert writer._async_writer._init_task.cancelled()
                assert not writer._async_writer._partitions
            else:
                writer.wait_init(timeout=1)
                writer.flush(timeout=1)
            assert len(request_settings) == 1
            assert request_settings[0].timeout == 30
        finally:
            release.set()
            writer.close(flush=False, timeout=1)

    @pytest.fixture
    def writer(self, background_loop, monkeypatch):
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_multi_sync.TopicWriterMultiAsyncIO",
            _FakeMultiAsyncWriter,
        )
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")
        writer = TopicWriterMultiSync(mock.Mock(), settings, eventloop=background_loop)
        yield writer
        if not writer._closed:
            writer.close(flush=False)

    def test_calls_are_forwarded_to_the_async_writer(self, writer):
        message = PublicMessage(data=b"hello", key="k")

        writer.wait_init()
        writer.write(message)
        assert writer.write_with_ack(message) == "ack"
        writer.flush()

        kinds = [c if isinstance(c, str) else c[0] for c in writer._async_writer.calls]
        assert kinds == ["wait_init", "write", "write_with_ack", "flush"]

    def test_async_variants_return_futures(self, writer):
        assert writer.async_wait_init().result(timeout=5) is None
        assert writer.async_write_with_ack(PublicMessage(data=b"x", key="k")).result(timeout=5) == "ack"
        assert writer.async_flush().result(timeout=5) is None

    def test_write_accepts_a_batch(self, writer):
        messages = [PublicMessage(data=b"a", key="k"), PublicMessage(data=b"b", key="k")]
        writer.write(messages)
        assert writer._async_writer.calls[-1][0] == "write"

    def test_close_is_idempotent_and_flushes_by_default(self, writer):
        writer.close()
        assert writer._async_writer.closed_with is True

        # A second close must not reach the async writer again.
        calls_before = len(writer._async_writer.calls)
        writer.close()
        assert len(writer._async_writer.calls) == calls_before

    def test_every_entry_point_refuses_to_work_after_close(self, writer):
        writer.close(flush=False)

        message = PublicMessage(data=b"x", key="k")
        for call in (
            lambda: writer.write(message),
            lambda: writer.write_with_ack(message),
            writer.flush,
            writer.wait_init,
            writer.async_flush,
            writer.async_wait_init,
            lambda: writer.async_write_with_ack(message),
        ):
            with pytest.raises(TopicWriterClosedError):
                call()

    def test_context_manager_closes_on_exit(self, background_loop, monkeypatch):
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_multi_sync.TopicWriterMultiAsyncIO",
            _FakeMultiAsyncWriter,
        )
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")
        with TopicWriterMultiSync(mock.Mock(), settings, eventloop=background_loop) as writer:
            writer.write(PublicMessage(data=b"x", key="k"))
        assert writer._closed
        assert writer._async_writer.closed_with is True

    def test_unclosed_writer_is_closed_on_delete(self, background_loop, monkeypatch):
        """__del__ is the last chance to release the streams a forgotten writer still holds."""
        monkeypatch.setattr(
            "ydb._topic_writer.topic_writer_multi_sync.TopicWriterMultiAsyncIO",
            _FakeMultiAsyncWriter,
        )
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")
        writer = TopicWriterMultiSync(mock.Mock(), settings, eventloop=background_loop)
        inner = writer._async_writer

        writer.__del__()

        assert writer._closed
        assert inner.closed_with is False  # never flush from a destructor

    def test_close_failure_surfaces_unless_the_body_already_failed(self, background_loop, monkeypatch):
        """A failing close must not mask the caller's own exception.

        Losing the body's exception to a teardown error is how a real failure gets reported as
        something unrelated, so close errors are only raised when the block exited cleanly.
        """

        class FailingClose(_FakeMultiAsyncWriter):
            async def close(self, *, flush=True):
                raise RuntimeError("close failed")

        monkeypatch.setattr("ydb._topic_writer.topic_writer_multi_sync.TopicWriterMultiAsyncIO", FailingClose)
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")

        with (
            pytest.raises(RuntimeError, match="close failed"),
            TopicWriterMultiSync(mock.Mock(), settings, eventloop=background_loop),
        ):
            pass

        class TestException(Exception):
            pass

        with pytest.raises(TestException), TopicWriterMultiSync(mock.Mock(), settings, eventloop=background_loop):
            raise TestException

    def test_delete_swallows_close_failure(self, background_loop, monkeypatch):
        """__del__ runs during garbage collection: raising there only produces noise."""

        class FailingClose(_FakeMultiAsyncWriter):
            async def close(self, *, flush=True):
                raise RuntimeError("close failed")

        monkeypatch.setattr("ydb._topic_writer.topic_writer_multi_sync.TopicWriterMultiAsyncIO", FailingClose)
        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")
        writer = TopicWriterMultiSync(mock.Mock(), settings, eventloop=background_loop)

        writer.__del__()  # must not raise

    def test_falls_back_to_the_shared_event_loop(self, monkeypatch):
        """Without an explicit loop the writer joins the client's shared one."""
        monkeypatch.setattr("ydb._topic_writer.topic_writer_multi_sync.TopicWriterMultiAsyncIO", _FakeMultiAsyncWriter)
        loop = mock.Mock()
        shared = mock.Mock(return_value=loop)
        monkeypatch.setattr("ydb._topic_writer.topic_writer_multi_sync._get_shared_event_loop", shared)
        caller = mock.Mock()
        monkeypatch.setattr("ydb._topic_writer.topic_writer_multi_sync.CallFromSyncToAsync", caller)

        settings = MultiWriterSettings(topic="/local/topic", producer_id_prefix="pfx")
        TopicWriterMultiSync(mock.Mock(), settings)

        shared.assert_called_once()
        caller.assert_called_once_with(loop)


class TestWriterSyncClose:
    def _make_writer(self, background_loop, reconnector, mock_reconnector):
        mock_reconnector(reconnector)
        settings = PublicWriterSettings(topic="/local/topic", producer_id="test-producer")
        return WriterSync(mock.Mock(), settings, eventloop=background_loop)

    def test_repeated_close_reuses_completed_close_future(self, background_loop, mock_reconnector):
        class RecordingReconnector:
            def __init__(self):
                self.close_calls = []

            async def close(self, flush):
                self.close_calls.append(flush)

        reconnector = RecordingReconnector()
        writer = self._make_writer(background_loop, reconnector, mock_reconnector)

        writer.close(flush=True)
        writer.close(flush=False)

        assert reconnector.close_calls == [True]
        with pytest.raises(TopicWriterClosedError):
            writer.write(b"after-close")
        with pytest.raises(TopicWriterClosedError):
            writer.async_flush()

    def test_close_without_flush_after_timeout_interrupts_pending_drain(self, background_loop, mock_reconnector):
        close_started = threading.Event()

        class BlockingCloseReconnector:
            def __init__(self):
                self.close_task = None
                self.release_event = None
                self.close_calls = []

            async def close(self, flush):
                self.close_calls.append(flush)
                if self.close_task is None:
                    self.release_event = asyncio.Event()

                    async def finish_close():
                        close_started.set()
                        await self.release_event.wait()

                    self.close_task = asyncio.create_task(finish_close())

                if not flush:
                    self.release_event.set()
                await asyncio.shield(self.close_task)

        reconnector = BlockingCloseReconnector()
        writer = self._make_writer(background_loop, reconnector, mock_reconnector)

        with pytest.raises(TimeoutError):
            writer.close(flush=True, timeout=0.01)
        assert close_started.wait(timeout=1.0)
        assert reconnector.close_task is not None
        assert not reconnector.close_task.done()

        writer.close(flush=False, timeout=1.0)

        assert reconnector.close_task.done()
        assert reconnector.close_calls == [True, False]

    def test_repeated_close_succeeds_after_event_loop_is_stopped(self, mock_reconnector):
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run_loop():
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        loop_thread = threading.Thread(target=run_loop, daemon=True)
        loop_thread.start()
        assert ready.wait(timeout=1.0)

        class RecordingReconnector:
            def __init__(self):
                self.close_calls = []

            async def close(self, flush):
                self.close_calls.append(flush)

        reconnector = RecordingReconnector()
        writer = self._make_writer(loop, reconnector, mock_reconnector)
        try:
            writer.close(flush=True)
            loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=1.0)
            assert not loop_thread.is_alive()
            loop.close()

            writer.close(flush=False)
            assert reconnector.close_calls == [True]
        finally:
            if loop.is_running():
                loop.call_soon_threadsafe(loop.stop)
            loop_thread.join(timeout=1.0)
            if not loop.is_closed():
                loop.close()

    def test_close_scheduling_failure_is_replayed(self, mock_reconnector):
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run_loop():
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        loop_thread = threading.Thread(target=run_loop, daemon=True)
        loop_thread.start()
        assert ready.wait(timeout=1.0)

        class RecordingReconnector:
            def __init__(self):
                self.close_calls = []

            async def close(self, flush):
                self.close_calls.append(flush)

        reconnector = RecordingReconnector()
        writer = self._make_writer(loop, reconnector, mock_reconnector)
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=1.0)
        assert not loop_thread.is_alive()
        loop.close()
        writer._caller.unsafe_call_with_future = mock.Mock(wraps=writer._caller.unsafe_call_with_future)

        with pytest.raises(RuntimeError, match="Event loop is closed") as first_error:
            writer.close(flush=True)
        with pytest.raises(RuntimeError, match="Event loop is closed") as repeated_error:
            writer.close(flush=False)

        assert repeated_error.value is first_error.value
        assert writer._caller.unsafe_call_with_future.call_count == 1
        assert reconnector.close_calls == []


@pytest.mark.parametrize(
    "setting, value, reason",
    [
        ("max_buffer_size_bytes", 0, "a positive integer"),
        ("max_buffer_messages", -1, "a positive integer"),
        ("buffer_wait_timeout_sec", -0.5, "a non-negative number"),
        ("buffer_wait_timeout_sec", float("nan"), "a non-negative number"),
    ],
)
def test_writer_rejects_invalid_buffer_limit(setting, value, reason):
    with pytest.raises(ValueError) as error:
        PublicWriterSettings(topic="events", **{setting: value})
    assert str(error.value) == f"{setting} must be {reason}, got {value}"


def test_default_serializer_rejects_non_binary_objects():
    with pytest.raises(ValueError, match="can't serialize type <class 'int'> to bytes"):
        default_serializer_message_content(42)
