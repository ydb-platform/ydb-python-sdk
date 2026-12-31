import concurrent.futures
import datetime
import enum
from dataclasses import dataclass
from typing import (
    Callable,
    List,
    Mapping,
    Optional,
    Union,
)

from ydb._grpc.grpcwrapper.ydb_topic import OffsetsRange, StreamReadMessage
from ydb.retries import RetrySettings

from .events import EventHandler


@dataclass
class PublicTopicSelector:
    path: str
    partitions: Optional[Union[int, List[int]]] = None
    read_from: Optional[datetime.datetime] = None
    max_lag: Optional[datetime.timedelta] = None
    read_offset: Optional[int] = None

    def _to_topic_read_settings(self) -> StreamReadMessage.InitRequest.TopicReadSettings:
        partitions = self.partitions
        if partitions is None:
            partitions = []

        elif not isinstance(partitions, list):
            partitions = [partitions]

        return StreamReadMessage.InitRequest.TopicReadSettings(
            path=self.path,
            partition_ids=partitions,
            max_lag=self.max_lag,
            read_from=self.read_from,
        )


TopicSelectorTypes = Union[str, PublicTopicSelector, List[Union[str, PublicTopicSelector]]]


@dataclass
class PublicReaderSettings:
    consumer: Optional[str]
    topic: TopicSelectorTypes
    buffer_size_bytes: int = 50 * 1024 * 1024
    auto_partitioning_support: bool = True

    decoders: Union[Mapping[int, Callable[[bytes], bytes]], None] = None
    """decoders: map[codec_code] func(encoded_bytes)->decoded_bytes"""

    # decoder_executor, must be set for handle non raw messages
    decoder_executor: Optional[concurrent.futures.Executor] = None
    update_token_interval: Union[int, float] = 3600
    event_handler: Optional[EventHandler] = None

    buffer_release_threshold: float = 0.5
    """Min fraction of buffer_size_bytes to accumulate before sending a new ReadRequest (0.0 = immediately after every batch)."""

    reader_name: Optional[str] = None
    """Optional diagnostic name, unique among active readers when non-empty."""

    def __post_init__(self):
        if self.reader_name is not None and not isinstance(self.reader_name, str):
            error_message = f"Unsupported type for reader_name field: '{type(self.reader_name)!s}'"
            raise TypeError(error_message)
        if not (0.0 <= self.buffer_release_threshold <= 1.0):
            error_message = f"buffer_release_threshold must be in [0.0, 1.0], got {self.buffer_release_threshold!s}"
            raise ValueError(error_message)
        # check possible create init message
        _ = self._init_message()

    def _init_message(self, *, reader_name: str | None = None) -> StreamReadMessage.InitRequest:
        if self.consumer is not None and not isinstance(self.consumer, str):
            error_message = f"Unsupported type for customer field: '{type(self.consumer)!s}'"
            raise TypeError(error_message)

        selectors = self.topic if isinstance(self.topic, list) else [self.topic]

        for index, selector in enumerate(selectors):
            if isinstance(selector, str):
                selectors[index] = PublicTopicSelector(path=selector)
            elif isinstance(selector, PublicTopicSelector):
                pass
            else:
                error_message = f"Unsupported type for topic field: '{type(selector)!s}'"
                raise TypeError(error_message)

        return StreamReadMessage.InitRequest(
            topics_read_settings=list(map(PublicTopicSelector._to_topic_read_settings, selectors)),  # type: ignore[arg-type]
            consumer=self.consumer,
            auto_partitioning_support=self.auto_partitioning_support,
            reader_name=self.reader_name if reader_name is None else reader_name,
        )

    def _retry_settings(self) -> RetrySettings:
        return RetrySettings(idempotent=True, retry_cancelled=True)


class RetryPolicy:
    connection_timeout_sec: float
    overload_timeout_sec: float
    retry_access_denied: bool = False


class CommitResult:
    topic: str
    partition: int
    offset: int
    state: "CommitResult.State"
    details: str  # for humans only, content messages may be change in any time

    class State(enum.Enum):
        UNSENT = 1  # commit didn't send to the server
        SENT = 2  # commit was sent to server, but ack hasn't received
        ACKED = 3  # ack from server is received


class SessionStat:
    path: str
    partition_id: str
    partition_offsets: OffsetsRange
    committed_offset: int
    write_time_high_watermark: datetime.datetime
    write_time_high_watermark_timestamp_nano: int


class StubEvent:
    pass
