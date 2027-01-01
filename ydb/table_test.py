import copy
import datetime
import typing
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, Inexact, Rounded, localcontext
from types import SimpleNamespace
from typing import Annotated, ClassVar
from unittest import mock

import pytest

import ydb

from . import _apis, _session_impl, _utilities, convert, global_settings, issues, models, scheme, table, types
from .aio import _utilities as _aio_utilities
from .aio.table import TableClient as AioTableClient
from .driver import Driver, DriverConfig
from .retries import (
    BackoffSettings,
    RetrySettings,
    YdbRetryOperationFinalResult,
    YdbRetryOperationSleepOpt,
    retry_operation_async,
    retry_operation_impl,
    retry_operation_sync,
)
from .table import ScanQueryResult, SystemViewSchemeEntry, TableClient, TableClientSettings, TableSchemeEntry


def _build_int_result_set(n_rows, n_cols):
    result_set = _apis.ydb_value.ResultSet()
    for col_idx in range(n_cols):
        column = result_set.columns.add()
        column.name = f"column_{col_idx}"
        column.type.type_id = types.PrimitiveType.Int64._idn_
    for row_idx in range(n_rows):
        row = result_set.rows.add()
        for col_idx in range(n_cols):
            row.items.add().int64_value = row_idx * 1000 + col_idx
    return result_set


def test_result_set_row_access():
    message = _build_int_result_set(n_rows=1, n_cols=3)
    row = convert.ResultSet.from_message(message).rows[0]

    assert row["column_1"] == 1
    assert row.column_1 == 1
    assert row[1] == 1
    assert row[0:2] == (0, 1)
    assert dict(row) == {"column_0": 0, "column_1": 1, "column_2": 2}


def test_result_set_row_keeps_data_out_of_instance_dict():
    # Column values live in the dict base and `_columns` in a slot, never in a
    # per-instance __dict__ that would be multiplied across every row. The
    # __dict__ is lazy and stays empty until a caller attaches its own attribute.
    message = _build_int_result_set(n_rows=1, n_cols=3)
    row = convert.ResultSet.from_message(message).rows[0]
    assert row.__dict__ == {}


def test_result_set_row_allows_attribute_assignment():
    # Rows expose a __dict__ so callers can attach computed fields onto them
    # (ORM-style row.dt_created = ...); the memory optimization must keep that
    # working while leaving read-only rows unburdened.
    message = _build_int_result_set(n_rows=1, n_cols=3)
    row = convert.ResultSet.from_message(message).rows[0]

    row.dt_created = 123
    assert row.dt_created == 123
    assert row["column_0"] == 0


def test_result_set_row_attribute_shadows_column():
    # With a lazy __dict__, assigning an attribute that matches a column name
    # shadows the column for attribute access (normal lookup finds __dict__
    # before __getattr__ runs), while item access still reads the column value.
    message = _build_int_result_set(n_rows=1, n_cols=3)
    row = convert.ResultSet.from_message(message).rows[0]

    row.column_0 = "override"
    assert row.column_0 == "override"
    assert row["column_0"] == 0

    del row.column_0
    assert row.column_0 == 0


def test_lazy_result_set_row_allows_attribute_assignment():
    # _LazyRow inherits the lazy __dict__ from _DotDict too.
    message = _build_int_result_set(n_rows=1, n_cols=2)
    row = convert.ResultSet.lazy_from_message(message).rows.fetchone()

    row.dt_created = 123
    assert row.dt_created == 123
    assert row["column_0"] == 0


def test_struct_value_allows_attribute_assignment():
    # _Struct shares the lazy __dict__ from _DotDict.
    struct = convert._Struct()
    struct["a"] = 1

    struct.computed = 2
    assert struct.a == 1
    assert struct.computed == 2


def test_result_set_row_missing_attribute_raises_attribute_error():
    message = _build_int_result_set(n_rows=1, n_cols=1)
    row = convert.ResultSet.from_message(message).rows[0]

    assert not hasattr(row, "definitely_missing")
    with pytest.raises(AttributeError):
        _ = row.definitely_missing


def test_result_set_row_missing_attribute_is_also_key_error():
    # Before 3.29.5 dotted access to a missing field leaked KeyError; it now
    # raises AttributeError. The combined error stays catchable as either, so
    # callers written against the old behaviour keep working.
    message = _build_int_result_set(n_rows=1, n_cols=1)
    row = convert.ResultSet.from_message(message).rows[0]

    with pytest.raises(KeyError):
        _ = row.definitely_missing

    try:
        _ = row.definitely_missing
    except Exception as e:
        assert isinstance(e, AttributeError)
        assert isinstance(e, KeyError)


def test_result_set_row_is_copyable():
    message = _build_int_result_set(n_rows=1, n_cols=3)
    row = convert.ResultSet.from_message(message).rows[0]

    assert dict(copy.copy(row)) == dict(row)
    assert dict(copy.deepcopy(row)) == dict(row)
    # _columns must survive the copy so integer/slice indexing keeps working.
    assert copy.copy(row)[1] == 1
    assert copy.deepcopy(row)[0:2] == (0, 1)


def test_result_set_detached_from_source_message():
    # The converted result set must not hold a reference into the source
    # protobuf: otherwise the whole arena (raw rows included) stays alive for
    # the lifetime of the result, doubling memory usage on large reads.
    message = _build_int_result_set(n_rows=2, n_cols=2)
    result = convert.ResultSet.from_message(message)

    message.Clear()  # emulate the source proto being dropped/reused by the stream

    assert [column.name for column in result.columns] == ["column_0", "column_1"]
    # The DB-API cursor reads column.type on detached columns, so it must survive too.
    assert result.columns[0].type.type_id == types.PrimitiveType.Int64._idn_
    assert result.rows[0]["column_1"] == 1
    assert result.rows[1][0] == 1000
    assert result.rows[1][0:2] == (1000, 1001)


@dataclass
class _ResultOrder:
    order_id: Annotated[
        int,
        models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64),
    ]
    customer: str
    created_at: datetime.datetime
    label: str = "default"


def _build_model_result_set():
    result_set = _apis.ydb_value.ResultSet()
    for name, primitive_type in (
        ("id", types.PrimitiveType.Uint64),
        ("customer", types.PrimitiveType.Utf8),
        ("created_at", types.PrimitiveType.Timestamp),
    ):
        column = result_set.columns.add()
        column.name = name
        column.type.MergeFrom(primitive_type.proto)
    row = result_set.rows.add()
    row.items.add().uint64_value = 42
    row.items.add().text_value = "alice"
    row.items.add().uint64_value = 1_500_000
    return result_set


def test_result_set_rows_as_dataclass():
    result_set = convert.ResultSet.from_message(_build_model_result_set())

    assert result_set.rows_as(_ResultOrder) == [
        _ResultOrder(
            order_id=42,
            customer="alice",
            created_at=datetime.datetime(1970, 1, 1, 0, 0, 1, 500000),
        )
    ]


def test_result_set_rows_as_uses_actual_datetime_column_type():
    @dataclass
    class Event:
        created_at: datetime.datetime

    message = _apis.ydb_value.ResultSet()
    column = message.columns.add()
    column.name = "created_at"
    column.type.MergeFrom(types.PrimitiveType.Datetime.proto)
    expected = datetime.datetime(2025, 6, 15, 1, 2, 3)
    row = message.rows.add()
    row.items.add().uint32_value = int((expected - datetime.datetime(1970, 1, 1)).total_seconds())

    result_set = convert.ResultSet.from_message(message)

    assert result_set.rows_as(Event) == [Event(expected)]


@pytest.mark.parametrize("factory", [convert.ResultSet.from_message, convert.ResultSet.lazy_from_message])
@pytest.mark.parametrize("empty", [False, True])
def test_strict_columns_rejects_extra_columns_even_without_rows(factory, empty):
    @dataclass
    class OnlyId:
        order_id: Annotated[int, models.ModelField(column_name="id")]

    message = _build_model_result_set()
    if empty:
        message.ClearField("rows")
    result = factory(message)
    assert result.rows_as(OnlyId) == ([] if empty else [OnlyId(42)])
    with pytest.raises(models.ModelConversionError, match="Unexpected columns for OnlyId: created_at, customer"):
        result.rows_as(OnlyId, strict_columns=True)
    iterator = result.iter_rows_as(OnlyId, strict_columns=True)
    with pytest.raises(models.ModelConversionError, match="Unexpected columns"):
        next(iterator)


def test_strict_columns_checks_schema_once_per_conversion(monkeypatch):
    message = _build_model_result_set()
    message.rows.add().CopyFrom(message.rows[0])
    result = convert.ResultSet.from_message(message)
    adapter = models.get_model_adapter(_ResultOrder)
    validate = mock.Mock(wraps=adapter.validate_columns)
    monkeypatch.setattr(models._ModelAdapter, "validate_columns", validate)

    expected = result.rows_as(_ResultOrder)
    validate.assert_not_called()
    assert list(result.iter_rows_as(_ResultOrder, strict_columns=True)) == expected
    validate.assert_called_once()


def test_strict_columns_without_metadata_checks_each_row():
    result = convert.ResultSet([], [{"city": "Moscow"}, {"city": "Paris", "unexpected": 1}], False)
    iterator = result.iter_rows_as(_Address, strict_columns=True)
    assert next(iterator) == _Address("Moscow")
    with pytest.raises(models.ModelConversionError, match="Unexpected columns for _Address: unexpected"):
        next(iterator)


def test_model_type_mapping_priority_and_cache():
    type_mapping = {
        int: types.PrimitiveType.Int32,
        datetime.datetime: types.PrimitiveType.Datetime64,
    }

    adapter = models.get_model_adapter(_ResultOrder, type_mapping)
    members = {member.name: member.type for member in adapter.struct_type.proto.struct_type.members}

    assert members["id"].type_id == types.PrimitiveType.Uint64._idn_
    assert members["created_at"].type_id == types.PrimitiveType.Datetime64._idn_
    assert models.get_model_adapter(_ResultOrder, type_mapping) is adapter


@dataclass
class _Address:
    city: str


@dataclass
class _NestedOrder:
    order_id: int
    address: _Address


def test_nested_dataclass_conversion():
    adapter = models.get_model_adapter(_NestedOrder)

    assert adapter.from_row(
        {"order_id": 7, "address": {"city": "Moscow"}},
        strict_columns=True,
    ) == _NestedOrder(7, _Address("Moscow"))
    assert adapter.struct_type.proto.struct_type.members[1].type.HasField("struct_type")


@dataclass
class _ContainerModel:
    maybe_count: typing.Optional[int]
    moments: list[datetime.datetime]
    durations: dict[str, datetime.timedelta]
    birthday: datetime.date
    request_id: uuid.UUID


def test_model_container_and_primitive_conversion():
    adapter = models.get_model_adapter(
        _ContainerModel,
        {datetime.datetime: types.PrimitiveType.Datetime64},
    )
    request_id = uuid.uuid4()

    result = adapter.from_row(
        {
            "maybe_count": None,
            "moments": [60],
            "durations": {"timeout": 250},
            "birthday": 1,
            "request_id": str(request_id),
        },
        strict_columns=True,
    )

    assert result == _ContainerModel(
        maybe_count=None,
        moments=[datetime.datetime(1970, 1, 1, 0, 1)],
        durations={"timeout": datetime.timedelta(microseconds=250)},
        birthday=datetime.date(1970, 1, 2),
        request_id=request_id,
    )
    assert adapter.fields[0].value_adapter.from_db(7, "maybe_count") == 7


def test_model_conversion_errors_are_contextual():
    adapter = models.get_model_adapter(_ResultOrder)
    order = _ResultOrder(1, "alice", datetime.datetime(2025, 1, 1))

    with pytest.raises(models.ModelConversionError, match="Expected _ResultOrder"):
        adapter.get_field_value(object(), "id")
    with pytest.raises(models.ModelConversionError, match="Column 'unknown'"):
        adapter.get_field_value(order, "unknown")
    with pytest.raises(models.ModelConversionError, match="Expected a mapping"):
        adapter.from_row([], strict_columns=False)
    with pytest.raises(models.ModelConversionError, match=r"Required column 'order\.id'"):
        adapter.from_row({}, strict_columns=False, path="order")
    with pytest.raises(models.ModelConversionError, match="is NULL"):
        adapter.from_row(
            {
                "id": 1,
                "customer": None,
                "created_at": datetime.datetime(2025, 1, 1),
            },
            strict_columns=False,
        )

    @dataclass
    class UuidModel:
        identifier: uuid.UUID

    with pytest.raises(models.ModelConversionError, match="Failed to convert 'identifier'"):
        models.get_model_adapter(UuidModel).from_row(
            {"identifier": "not-a-uuid"},
            strict_columns=True,
        )

    @dataclass
    class RejectingModel:
        value: int

        def __post_init__(self):
            raise RuntimeError("rejected")

    with pytest.raises(models.ModelConversionError, match="Failed to construct RejectingModel"):
        models.get_model_adapter(RejectingModel).from_row(
            {"value": 1},
            strict_columns=True,
        )


def test_model_definition_validation():
    models.validate_type_mapping(None)
    with pytest.raises(TypeError, match="must be a mapping"):
        models.validate_type_mapping([])
    with pytest.raises(TypeError, match="keys must be Python types"):
        models.validate_type_mapping({"int": types.PrimitiveType.Int64})
    with pytest.raises(models.ModelDefinitionError, match="must contain a YDB type"):
        models.validate_type_mapping({int: "Int64"})
    with pytest.raises(models.ModelDefinitionError, match="only one ModelField"):
        models.get_value_adapter(Annotated[int, models.ModelField(), models.ModelField()])
    with pytest.raises(models.ModelDefinitionError, match="neither a dataclass nor a Pydantic model"):
        models.get_model_adapter(int)
    with pytest.raises(models.ModelDefinitionError, match="Could not map Python annotation"):
        models.get_value_adapter(complex)
    with pytest.raises(models.ModelDefinitionError, match="Could not map Python annotation"):
        models.get_value_adapter(int | str)
    with pytest.raises(models.ModelDefinitionError, match="exactly one item type"):
        models.get_value_adapter(typing.List)
    with pytest.raises(models.ModelDefinitionError, match="key and value types"):
        models.get_value_adapter(typing.Dict)
    with pytest.raises(models.ModelDefinitionError, match=r"ModelField\.ydb_type"):
        models.get_value_adapter(Annotated[int, models.ModelField(ydb_type="Int64")])

    @dataclass
    class DuplicateColumns:
        first: Annotated[int, models.ModelField(column_name="value")]
        second: Annotated[int, models.ModelField(column_name="value")]

    with pytest.raises(models.ModelDefinitionError, match="Duplicate YDB column"):
        models.get_model_adapter(DuplicateColumns)

    @dataclass
    class RecursiveModel:
        child: "RecursiveModel"

    RecursiveModel.__annotations__["child"] = RecursiveModel
    with pytest.raises(models.ModelDefinitionError, match="Recursive model"):
        models.get_model_adapter(RecursiveModel)

    optional_type = types.OptionalType(types.PrimitiveType.Uint64)
    optional_adapter = models.get_value_adapter(
        Annotated[typing.Optional[int], models.ModelField(ydb_type=optional_type)]
    )
    assert optional_adapter.ydb_type == optional_type
    assert models.try_get_model_adapter(int) is None


def test_explicit_types_are_propagated_into_optional_and_container_adapters():
    optional_adapter = models.get_value_adapter(
        Annotated[typing.Optional[int], models.ModelField(ydb_type=types.PrimitiveType.Uint64)]
    )
    decimal_type = types.DecimalType(22, 2)
    list_adapter = models.get_value_adapter(
        Annotated[list[Decimal], models.ModelField(ydb_type=types.ListType(decimal_type))]
    )
    dict_adapter = models.get_value_adapter(
        Annotated[
            dict[str, Decimal],
            models.ModelField(ydb_type=types.DictType(types.PrimitiveType.Utf8, decimal_type)),
        ]
    )

    assert isinstance(optional_adapter.ydb_type, types.OptionalType)
    assert optional_adapter.ydb_type.item == types.PrimitiveType.Uint64
    assert list_adapter.item.ydb_type is decimal_type
    assert dict_adapter.payload.ydb_type is decimal_type


def test_dataclass_provider_skips_non_init_fields_and_falls_back_to_raw_hints():
    @dataclass
    class WithComputedField:
        value: int
        computed: int = field(init=False, default=42)

    adapter = models.get_model_adapter(WithComputedField)
    assert [item.attribute_name for item in adapter.fields] == ["value"]

    class UnresolvedHints:
        __annotations__ = {"value": "MissingType"}

    assert models._type_hints(UnresolvedHints) == UnresolvedHints.__annotations__


def test_pydantic_providers_without_optional_dependency():
    class V2Field:
        annotation = int

        @staticmethod
        def is_required():
            return True

    class V2Model:
        __annotations__ = {"value": int}
        model_fields: ClassVar = {"value": V2Field()}

        @classmethod
        def model_validate(cls, values, by_name, by_alias):
            return values["value"], by_name, by_alias

    provider_v2 = models._PydanticV2Provider(V2Model)
    assert provider_v2.fields() == [models._ProviderField("value", int, True)]
    assert provider_v2.construct({"value": 3}) == (3, True, False)

    class LegacyV2Model(V2Model):
        model_fields: ClassVar = {"value": SimpleNamespace(validation_alias="identifier")}

        @classmethod
        def model_validate(cls, values):
            return values["identifier"]

    assert models._PydanticV2Provider(LegacyV2Model).construct({"value": 4}) == 4

    class V1Field:
        outer_type_ = int
        required = True
        alias = "identifier"
        allow_none = False

    class V1Model:
        __annotations__ = {"value": int}
        __fields__: ClassVar = {"value": V1Field()}

        @classmethod
        def parse_obj(cls, values):
            return values

    provider_v1 = models._PydanticV1Provider(V1Model)
    assert provider_v1.fields() == [models._ProviderField("value", int, True)]
    assert provider_v1.construct({"value": 5}) == {"identifier": 5}
    assert provider_v1.construct({}) == {}


def test_pydantic_v1_provider_respects_allow_none(monkeypatch):
    class V1Field:
        outer_type_ = int
        required = False
        alias = "id"
        allow_none = True

    class V1Model:
        __annotations__ = {"id": int}
        __fields__: ClassVar = {"id": V1Field()}

        @classmethod
        def parse_obj(cls, values):
            return values

    provider = models._PydanticV1Provider(V1Model)
    original_model_provider = models._model_provider
    monkeypatch.setattr(
        models,
        "_model_provider",
        lambda model_type: provider if model_type is V1Model else original_model_provider(model_type),
    )

    adapter = models._compile_model_adapter(V1Model, {}, set())

    assert adapter.fields[0].value_adapter.nullable
    assert adapter.from_row({"id": None}, strict_columns=True) == {"id": None}


def test_pydantic_provider_detection(monkeypatch):
    class CurrentBase:
        pass

    class CurrentV2Model(CurrentBase):
        model_fields: ClassVar = {}

        @staticmethod
        def model_validate(values):
            return values

    class CurrentV1Model(CurrentBase):
        pass

    current_module = SimpleNamespace(BaseModel=CurrentBase)
    monkeypatch.setattr(models.importlib, "import_module", lambda name: current_module)
    assert isinstance(models._pydantic_provider(CurrentV2Model), models._PydanticV2Provider)
    assert isinstance(models._pydantic_provider(CurrentV1Model), models._PydanticV1Provider)

    class CompatibilityBase:
        pass

    class CompatibilityModel(CompatibilityBase):
        pass

    compatibility_module = SimpleNamespace(BaseModel=CompatibilityBase)

    def import_compatibility_module(name):
        if name == "pydantic":
            return SimpleNamespace(BaseModel=CurrentBase)
        return compatibility_module

    monkeypatch.setattr(models.importlib, "import_module", import_compatibility_module)
    assert isinstance(models._pydantic_provider(CompatibilityModel), models._PydanticV1Provider)

    def raise_import_error(name):
        raise ImportError(name)

    monkeypatch.setattr(models.importlib, "import_module", raise_import_error)
    assert models._pydantic_provider(CurrentV2Model) is None


def test_bulk_upsert_accepts_explicit_model_for_empty_rows():
    class _FakeDriver:
        _driver_config = SimpleNamespace(type_mapping={datetime.datetime: types.PrimitiveType.Datetime64})

        def __call__(self, request, *args):
            self.request = request
            return request

    driver = _FakeDriver()
    TableClient(driver).bulk_upsert("/local/orders", [], model=_ResultOrder)
    members = driver.request.rows.type.list_type.item.struct_type.members

    assert [member.name for member in members] == ["id", "customer", "created_at", "label"]
    assert members[2].type.type_id == types.PrimitiveType.Datetime64._idn_


def test_bulk_upsert_rejects_model_with_explicit_column_types():
    client = TableClient(mock.Mock())

    with pytest.raises(ValueError, match="cannot be used together"):
        client.bulk_upsert(
            "/local/orders",
            [],
            types.StructType().add_member("id", types.PrimitiveType.Uint64),
            model=_ResultOrder,
        )


def test_bulk_upsert_requires_non_empty_rows_or_explicit_model():
    client = TableClient(mock.Mock())

    with pytest.raises(ValueError, match="pass model=YourModel"):
        client.bulk_upsert("/local/orders", [])


def test_table_model_inference_uses_first_row_type():
    class _FakeDriver:
        _driver_config = SimpleNamespace(type_mapping={})

        def __call__(self, request, *args):
            self.request = request
            return request

    driver = _FakeDriver()
    TableClient(driver).bulk_upsert(
        "/local/orders",
        [_ResultOrder(1, "alice", datetime.datetime(2025, 1, 1))],
    )

    assert driver.request.rows.type.list_type.item.struct_type.members[0].name == "id"


def test_explicit_struct_serialization_does_not_compile_unlisted_fields(monkeypatch):
    @dataclass
    class Row:
        id: int
        context: object

    column_type = types.StructType().add_member("id", types.PrimitiveType.Int64)
    typed_value = convert.to_typed_value_from_native(column_type.proto, Row(7, object()))

    assert typed_value.value.items[0].int64_value == 7

    class NamedRow(typing.NamedTuple):
        id: int

    monkeypatch.setattr(
        models,
        "_pydantic_provider",
        lambda model_type: pytest.fail("Pydantic detection must not run for explicit structs"),
    )
    named_value = convert.to_typed_value_from_native(column_type.proto, NamedRow(8))

    assert named_value.value.items[0].int64_value == 8


def test_explicit_struct_resolves_aliases_once_per_class(monkeypatch):
    @dataclass
    class Row:
        order_id: Annotated[int, models.ModelField(column_name="id")]

    hints = mock.Mock(wraps=typing.get_type_hints)
    monkeypatch.setattr(typing, "get_type_hints", hints)
    columns = types.BulkUpsertColumns().add_column("id", types.PrimitiveType.Int64)
    request = _session_impl.bulk_upsert_request_factory("/orders", [Row(1), Row(2)], columns)
    assert [row.items[0].int64_value for row in request.rows.value.items] == [1, 2]
    hints.assert_called_once_with(Row, include_extras=True)


def test_explicit_struct_skips_unrelated_invalid_hints_and_unhashable_types():
    @dataclass
    class Row:
        id: int
        context: "datetime.MissingType" = None

    class UnhashableMeta(type):
        __hash__ = None

    class PlainRow(metaclass=UnhashableMeta):
        id = 42

    schema = types.StructType().add_member("id", types.PrimitiveType.Int64)
    for row in (Row(42), PlainRow()):
        value = convert.query_parameters_to_pb({"$row": types.TypedValue(row, schema)})["$row"]
        assert convert.to_native_value(value) == {"id": 42}


def test_optional_annotated_alias_round_trip():
    @dataclass
    class Order:
        order_id: Annotated[int, models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64)] | None = None

    _check_optional_alias(Order)


def _check_optional_alias(model):
    for number in (42, None):
        row = model(order_id=number)
        value = convert.query_parameters_to_pb({"$row": row})["$row"]
        member = value.type.struct_type.members[0]
        assert member.name == "id"
        assert member.type == types.OptionalType(types.PrimitiveType.Uint64).proto
        assert convert.to_native_value(value) == {"id": number}
        result = convert.ResultSet([], [{"id": number}], False)
        assert result.rows_as(model, strict_columns=True) == [row]


def test_reused_scalar_and_nested_models_keep_inferred_schema():
    @dataclass(frozen=True)
    class Key:
        id: int

    @dataclass(frozen=True)
    class Order:
        id: int
        customer: str

    key = Key(1)
    order = Order(2, "alice")

    @dataclass
    class Batch:
        items: list[Key]

    def serialize(value):
        return convert.to_native_value(convert.query_parameters_to_pb({"$p": value})["$p"])

    for original, incompatible in (
        (key, order),
        ([[key]], [[key], [order]]),
        ({"one": key}, {"one": key, "two": order}),
        ([{"one": key}], [{"one": key}, {"two": order}]),
        ({"one": [key]}, {"one": [key], "two": [order]}),
        ({key: "x"}, {key: "x", order: "y"}),
        (Batch([key]), Batch([key, order])),
    ):
        param = types.TypedValue(original)
        convert.query_parameters_to_pb({"$p": param})
        param.value = incompatible
        with pytest.raises(models.ModelConversionError, match="Order"):
            serialize(param)
        if incompatible is not order:
            with pytest.raises(models.ModelConversionError, match="Order"):
                serialize(incompatible)

    assert serialize([[key], iter([key])]) == [[{"id": 1}], [{"id": 1}]]
    with pytest.raises(models.ModelConversionError, match=r"rows\[0\].items\[1\].*Order"):
        TableClient(mock.Mock(_driver_config=None)).bulk_upsert("/orders", [Batch([key, order])])

    schema = types.StructType().add_member("id", types.PrimitiveType.Int64)
    assert serialize(types.TypedValue(order, schema)) == {"id": 2}
    assert serialize(types.TypedValue({"order": order}, types.DictType(types.PrimitiveType.Utf8, schema))) == {
        "order": {"id": 2}
    }


def test_inferred_batches_reject_incompatible_models_before_sending():
    @dataclass
    class Key:
        id: int

    @dataclass
    class Order:
        id: int
        customer: str

    @dataclass
    class OtherKey:
        order_id: Annotated[int, models.ModelField(column_name="id")]

    driver = mock.Mock(_driver_config=SimpleNamespace(type_mapping={}))
    client = TableClient(driver)
    rows = [Key(1), Order(2, "alice")]
    with pytest.raises(models.ModelConversionError, match=r"rows\[1\].*Order.*Key"):
        client.bulk_upsert("/orders", rows)
    driver.assert_not_called()
    with pytest.raises(models.ModelConversionError, match=r"\$rows\[1\].*Order.*Key"):
        convert.query_parameters_to_pb({"$rows": rows})

    compatible = convert.query_parameters_to_pb({"$rows": [Key(1), OtherKey(2)]})["$rows"]
    assert convert.to_native_value(compatible) == [{"id": 1}, {"id": 2}]
    explicit = types.StructType().add_member("id", types.PrimitiveType.Int64)
    client.bulk_upsert("/orders", rows, explicit)
    assert convert.to_native_value(driver.call_args.args[0].rows) == [{"id": 1}, {"id": 2}]


def test_query_model_serialization_error_includes_parameter_index_and_column_alias():
    orders = [_ResultOrder(i, "alice", datetime.datetime(2025, 1, 1)) for i in range(16)]
    orders[15].order_id = -1
    with pytest.raises(models.ModelConversionError) as exc:
        convert.query_parameters_to_pb({"$limit": 1, "$orders": orders})

    assert str(exc.value) == f"Failed to serialize $orders[15].id as Uint64: {exc.value.__cause__}"
    assert isinstance(exc.value.__cause__, ValueError)


def test_query_model_serialization_error_in_nested_containers():
    @dataclass
    class Batch:
        orders: dict[str, list[_ResultOrder]]

    order = _ResultOrder(-1, "alice", datetime.datetime(2025, 1, 1))
    batch = Batch({"a": [], "b": [order]})
    with pytest.raises(models.ModelConversionError, match=r"\$batch.orders\[1\].value\[0\].id as Uint64"):
        convert.query_parameters_to_pb({"$batch": batch})

    @dataclass
    class Counts:
        counts: dict[Annotated[int, models.ModelField(ydb_type=types.PrimitiveType.Uint64)], int]

    with pytest.raises(models.ModelConversionError, match=r"\$data.counts\[0\].key as Uint64"):
        convert.query_parameters_to_pb({"$data": Counts({-1: 5})})


def test_model_value_serialization_error():
    unsigned = Annotated[int, models.ModelField(ydb_type=types.PrimitiveType.Uint64)]
    with pytest.raises(models.ModelConversionError, match=r"\$ids\[1\] as Uint64"):
        convert.query_parameters_to_pb({"$ids": models.ModelValue([0, -1], list[unsigned])})
    with pytest.raises(models.ModelConversionError, match=r"\$id as Uint64"):
        convert.query_parameters_to_pb({"$id": models.ModelValue(-1, unsigned)})


def test_bulk_upsert_model_serialization_error():
    driver = mock.Mock(_driver_config=SimpleNamespace(type_mapping={}))
    client = TableClient(driver)
    orders = [_ResultOrder(i, "alice", datetime.datetime(2025, 1, 1)) for i in (0, -1)]
    with pytest.raises(models.ModelConversionError, match=r"rows\[1\].id as Uint64"):
        client.bulk_upsert("/orders", orders)
    with pytest.raises(models.ModelConversionError, match=r"rows\[1\].id as Uint64"):
        client.async_bulk_upsert("/orders", orders).result()
    with pytest.raises(models.ModelConversionError, match=r"rows\[0\].id as Uint64"):
        client.bulk_upsert("/orders", [{"id": -1}], model=_ResultOrder)
    driver.assert_not_called()
    driver.future.assert_not_called()


@pytest.mark.asyncio
async def test_aio_bulk_upsert_model_serialization_error():
    client = AioTableClient(mock.Mock(_driver_config=SimpleNamespace(type_mapping={})))
    order = _ResultOrder(-1, "alice", datetime.datetime(2025, 1, 1))
    with pytest.raises(models.ModelConversionError, match=r"rows\[0\].id as Uint64"):
        await client.bulk_upsert("/orders", [order])


def test_plain_parameters_and_dictionary_rows_keep_original_errors(monkeypatch):
    def unexpected_model_lookup(*args):
        pytest.fail("Plain values must not require model metadata")

    monkeypatch.setattr(models, "get_model_field_names", unexpected_model_lookup)
    monkeypatch.setattr(models, "try_get_model_adapter", unexpected_model_lookup)
    uint = types.PrimitiveType.Uint64
    columns = types.StructType().add_member("id", uint)
    for value, value_type in (
        (-1, uint),
        ([-1], types.ListType(uint)),
        ({"a": -1}, types.DictType(types.PrimitiveType.Utf8, uint)),
        ({"id": -1}, columns),
    ):
        with pytest.raises(ValueError) as exc:
            convert.query_parameters_to_pb({"$p": (value, value_type)})
        assert type(exc.value) is ValueError
    with pytest.raises(KeyError) as missing:
        _session_impl.bulk_upsert_request_factory("/orders", [{}], columns)
    assert missing.value.args == ("id",)
    with pytest.raises(ValueError) as invalid:
        _session_impl.bulk_upsert_request_factory("/orders", [{"id": -1}], columns)
    assert type(invalid.value) is ValueError


def test_typed_value_does_not_expose_cached_struct_type():
    @dataclass
    class Row:
        id: int

    scalar = types.TypedValue(Row(1))
    batch = types.TypedValue([Row(2)])
    convert.query_parameters_to_pb({"$row": scalar, "$rows": batch})
    scalar.value_type.add_member("extra", types.PrimitiveType.Utf8)
    batch.value_type.item.add_member("another", types.PrimitiveType.Int64)
    value = convert.query_parameters_to_pb({"$row": Row(3)})["$row"]
    assert convert.to_native_value(value) == {"id": 3}


def test_typed_value_keeps_inferred_type_when_reused():
    value = types.TypedValue([1])

    first = convert.query_parameters_to_pb({"$value": value})["$value"]
    value.value.clear()
    second = convert.query_parameters_to_pb({"$value": value})["$value"]

    assert value.value_type.proto == types.ListType(types.PrimitiveType.Int64).proto
    assert first.type == second.type
    assert not second.value.items


def test_reused_typed_value_checks_models_against_the_original_schema():
    @dataclass
    class Key:
        id: int

    @dataclass
    class Order:
        id: int
        customer: str

    @dataclass
    class OtherKey:
        order_id: Annotated[int, models.ModelField(column_name="id")]

    batch = types.TypedValue([Key(1)])

    def serialize():
        return convert.query_parameters_to_pb({"$rows": batch})["$rows"]

    first = serialize()
    batch.value.append(Order(2, "alice"))
    with pytest.raises(models.ModelConversionError, match=r"\$rows\[1\].*Order"):
        serialize()

    batch.value = [Order(3, "bob")]
    with pytest.raises(models.ModelConversionError, match=r"\$rows\[0\].*Order"):
        serialize()

    batch.value.clear()
    assert serialize().type == first.type
    batch.value = [OtherKey(4), Key(5)]
    assert convert.to_native_value(serialize()) == [{"id": 4}, {"id": 5}]

    batch.value = iter([Key(6)])
    assert convert.to_native_value(serialize()) == [{"id": 6}]

    # ListType snapshots the item proto when it is constructed.
    batch.value_type.item.add_member("customer", types.PrimitiveType.Utf8)
    batch.value = [Order(6, "alice")]
    with pytest.raises(models.ModelConversionError, match=r"\$rows\[0\].*Order"):
        serialize()

    batch.value_type = types.ListType(types.StructType().add_member("id", types.PrimitiveType.Int64))
    assert convert.to_native_value(serialize()) == [{"id": 6}]


def test_plain_parameters_and_dataclasses_do_not_import_pydantic(monkeypatch):
    @dataclass
    class Order:
        id: int
        customer: str

    def unexpected_pydantic_lookup(*args):
        pytest.fail("Pydantic must be optional for ordinary values and dataclasses")

    monkeypatch.setattr(models, "_pydantic_provider", unexpected_pydantic_lookup)
    order = Order(1, "alice")
    values = convert.query_parameters_to_pb({"$id": 1, "$counts": {"a": 2}, "$orders": [order]})
    assert convert.to_native_value(values["$id"]) == 1
    assert convert.to_native_value(values["$counts"]) == {"a": 2}
    assert convert.to_native_value(values["$orders"]) == [{"id": 1, "customer": "alice"}]
    assert convert.ResultSet([], [{"id": 1, "customer": "alice"}], False).rows_as(Order) == [order]


def test_decimal_read_preserves_one_cent_difference():
    decimal_type = types.DecimalType(29, 2)
    amounts = [Decimal("100000000000000000000000000.00"), Decimal("100000000000000000000000000.01")]
    values = [convert.to_typed_value_from_native(decimal_type.proto, amount) for amount in amounts]

    with localcontext() as ctx:
        ctx.prec = 28
        decoded = [convert.to_native_value(value) for value in values]

    assert decoded == amounts
    assert decoded[0] != decoded[1]


@pytest.mark.parametrize("scale", [0, 2, 35])
@pytest.mark.parametrize("sign", ["", "-"])
def test_decimal_read_ignores_context_precision_and_traps(scale, sign):
    amount = Decimal(f"{sign}{'9' * 35}e-{scale}")
    value = convert.to_typed_value_from_native(types.DecimalType(35, scale).proto, amount)

    with localcontext() as ctx:
        ctx.prec = 3
        ctx.traps[Inexact] = ctx.traps[Rounded] = True
        ctx.clear_flags()
        assert convert.to_native_value(value) == amount
        assert ctx.prec == 3
        assert not any(ctx.flags.values())


@pytest.mark.parametrize(
    "amount, expected",
    [("10.50", "10.5"), ("100.00", "100"), ("0.00", "0"), ("NaN", "NaN"), ("Inf", "Infinity"), ("-Inf", "-Infinity")],
)
def test_decimal_read_representation(amount, expected):
    value = convert.to_typed_value_from_native(types.DecimalType(22, 2).proto, Decimal(amount))
    assert str(convert.to_native_value(value)) == expected


def test_decode_empty_list_without_item_type():
    value = _apis.ydb_value.TypedValue()
    value.type.empty_list_type = 0
    assert convert.to_native_value(value) == []


def test_decode_nested_lists_with_optional_items():
    schema = types.ListType(types.ListType(types.OptionalType(types.PrimitiveType.Int64)))
    values = [[0, None, -1], [], [None, 42]]
    encoded = convert.to_typed_value_from_native(schema.proto, values)
    assert convert.to_native_value(encoded) == values


@pytest.mark.parametrize("factory", [convert.ResultSet.from_message, convert.ResultSet.lazy_from_message])
def test_list_items_use_result_set_json_settings(factory):
    message = _apis.ydb_value.ResultSet()
    column = message.columns.add(name="docs")
    column.type.CopyFrom(types.ListType(types.PrimitiveType.Json).proto)
    docs = message.rows.add().items.add()
    docs.items.add(text_value='{"id": 1}')
    docs.items.add(text_value="false")

    settings = TableClientSettings().with_native_json_in_result_sets(True)
    assert next(iter(factory(message, settings).rows)).docs == [{"id": 1}, False]
    assert next(iter(factory(message).rows)).docs == ['{"id": 1}', "false"]


def test_dict_serialization_preserves_falsy_payloads_and_set_values():
    optional_int = types.OptionalType(types.PrimitiveType.Int64)
    dict_type = types.DictType(types.PrimitiveType.Utf8, optional_int)
    dict_value = convert.to_typed_value_from_native(dict_type.proto, {"zero": 0, "none": None})
    set_type = types.SetType(types.PrimitiveType.Utf8)
    set_value = convert.to_typed_value_from_native(set_type.proto, {"item": None})

    assert dict_value.value.pairs[0].payload.nested_value.int64_value == 0
    assert dict_value.value.pairs[1].payload.null_flag_value == 0
    assert not set_value.value.pairs[0].HasField("payload")


def test_driver_config_validates_and_replaces_type_mapping():
    original_mapping = {datetime.datetime: types.PrimitiveType.Timestamp}
    config = DriverConfig(
        endpoint="grpc://localhost:2136",
        database="/local",
        type_mapping=original_mapping,
    )

    replacement = {datetime.datetime: types.PrimitiveType.Datetime64}
    config._update_attrs_by_kwargs(type_mapping=replacement)
    replacement.clear()

    assert config.type_mapping[datetime.datetime] == types.PrimitiveType.Datetime64
    with pytest.raises(TypeError, match="must be a mapping"):
        config._update_attrs_by_kwargs(type_mapping=[])


def test_type_mapping_is_deepcopy_safe():
    config = DriverConfig(
        endpoint="grpc://localhost:2136",
        database="/local",
        type_mapping={datetime.datetime: types.PrimitiveType.Datetime64},
    )
    copied_config = copy.deepcopy(config)
    result_set = convert.ResultSet.from_message(
        _build_model_result_set(),
        type_mapping=config.type_mapping,
    )

    assert copied_config.type_mapping == config.type_mapping
    assert copy.deepcopy(result_set).rows_as(_ResultOrder) == result_set.rows_as(_ResultOrder)


def test_sync_driver_only_forwards_explicit_config_options(monkeypatch):
    config = DriverConfig(endpoint="grpc://localhost:2136", database="/local")
    get_config = mock.Mock(return_value=config)
    monkeypatch.setattr("ydb.driver.get_config", get_config)
    monkeypatch.setattr("ydb.pool.ConnectionPool.__init__", lambda self, driver_config: None)
    monkeypatch.setattr("ydb.scheme.SchemeClient", mock.Mock())
    monkeypatch.setattr("ydb.table.TableClient", mock.Mock())
    monkeypatch.setattr("ydb.topic.TopicClient", mock.Mock())
    monkeypatch.setattr("ydb.coordination.CoordinationClient", mock.Mock())
    type_mapping = {datetime.datetime: types.PrimitiveType.Datetime64}

    Driver(
        endpoint="grpc://localhost:2136",
        database="/local",
        type_mapping=type_mapping,
        disable_discovery=True,
        unknown_option=True,
    )

    assert get_config.call_args.kwargs == {
        "grpc_channel_shutdown_timeout": None,
        "type_mapping": type_mapping,
    }


def test_scan_query_result_uses_driver_type_mapping():
    @dataclass
    class Amount:
        value: Decimal

    result = SimpleNamespace(
        query_stats=None,
        result_set=_apis.ydb_value.ResultSet(),
    )
    scan_result = ScanQueryResult(
        result,
        None,
        {Decimal: types.DecimalType(22, 2)},
    )

    assert scan_result.result_set.rows_as(Amount) == []


def test_read_table_keeps_regular_rows_raw_but_models_use_column_types(monkeypatch):
    @dataclass
    class Event:
        created_at: datetime.datetime

    message = _apis.ydb_value.ResultSet()
    column = message.columns.add()
    column.name = "created_at"
    column.type.MergeFrom(types.PrimitiveType.Timestamp.proto)
    row = message.rows.add()
    row.items.add().uint64_value = 1_500_000
    response = SimpleNamespace(
        result=SimpleNamespace(result_set=message),
        HasField=lambda name: False,
    )
    monkeypatch.setattr(issues, "_process_response", lambda value: None)

    result_set = _session_impl.wrap_read_table_response(
        response,
        {datetime.datetime: types.PrimitiveType.Datetime64},
    )

    assert result_set.rows[0].created_at == 1_500_000
    assert result_set.rows_as(Event) == [Event(datetime.datetime(1970, 1, 1, 0, 0, 1, 500000))]


def test_arrow_result_set_cannot_be_converted_to_models():
    result_set = convert.ResultSet([], [], False, data=b"arrow")

    with pytest.raises(models.ModelConversionError, match="Arrow result sets"):
        result_set.rows_as(_ResultOrder)

    from .query import QueryResultSetFormat

    empty_arrow = _apis.ydb_value.ResultSet(format=QueryResultSetFormat.ARROW)
    for factory in (convert.ResultSet.from_message, convert.ResultSet.lazy_from_message):
        with pytest.raises(models.ModelConversionError, match="Arrow result sets"):
            factory(empty_arrow).rows_as(_ResultOrder)


def test_pydantic_v2_result_conversion():
    pydantic = pytest.importorskip("pydantic")
    if not hasattr(pydantic.BaseModel, "model_validate"):
        pytest.skip("Pydantic v2 is not installed")

    class OrderModel(pydantic.BaseModel):
        order_id: Annotated[
            int,
            models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64),
        ]
        customer: str
        created_at: datetime.datetime

    result_set = convert.ResultSet.from_message(_build_model_result_set())
    order = result_set.rows_as(OrderModel)[0]

    assert order.order_id == 42
    assert order.customer == "alice"
    assert order.created_at == datetime.datetime(1970, 1, 1, 0, 0, 1, 500000)

    class Aliased(pydantic.BaseModel):
        left: int = pydantic.Field(alias="right")
        right: int = pydantic.Field(alias="left")

    result = convert.ResultSet([], [{"left": 1, "right": 2}], False).rows_as(Aliased)[0]
    assert (result.left, result.right) == (1, 2)

    class OptionalOrder(pydantic.BaseModel):
        order_id: Annotated[int, models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64)] | None = None

    _check_optional_alias(OptionalOrder)


def test_pydantic_v1_result_conversion():
    pytest.importorskip("pydantic")
    pydantic_v1 = pytest.importorskip("pydantic.v1")

    class OrderModel(pydantic_v1.BaseModel):
        order_id: Annotated[
            int,
            models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64),
        ]
        customer: str
        created_at: datetime.datetime

    result_set = convert.ResultSet.from_message(_build_model_result_set())
    order = result_set.rows_as(OrderModel)[0]

    assert order.order_id == 42
    assert order.customer == "alice"

    class NullableOrder(pydantic_v1.BaseModel):
        order_id: Annotated[int | None, models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64)] = None

    assert result_set.rows_as(NullableOrder)[0].order_id == 42
    value = convert.query_parameters_to_pb({"$order": NullableOrder()})["$order"]
    member = value.type.struct_type.members[0]
    assert member.name == "id"
    assert member.type == types.OptionalType(types.PrimitiveType.Uint64).proto
    assert convert.to_native_value(value) == {"id": None}

    class OptionalOrder(pydantic_v1.BaseModel):
        order_id: Annotated[int, models.ModelField(column_name="id", ydb_type=types.PrimitiveType.Uint64)] | None = None

    _check_optional_alias(OptionalOrder)


def test_retry_operation_impl(monkeypatch):  # noqa: C901
    monkeypatch.setattr("random.random", lambda: 0.5)
    monkeypatch.setattr(
        issues.Error,
        "__eq__",
        lambda self, other: type(self) is type(other) and self.message == other.message,
    )

    retry_once_settings = RetrySettings(
        max_retries=1,
        on_ydb_error_callback=mock.Mock(),
    )
    retry_once_settings.unknown_error_handler = mock.Mock()

    def get_results(callee):
        res_generator = retry_operation_impl(callee, retry_settings=retry_once_settings)
        results = []
        exc = None
        try:
            for res in res_generator:
                results.append(res)
                if isinstance(res, YdbRetryOperationFinalResult):
                    break
        except Exception as e:
            exc = e

        return results, exc

    class TestException(Exception):
        def __init__(self, message):
            super().__init__(message)
            self.message = message

        def __eq__(self, other):
            return type(self) is type(other) and self.message == other.message

    def check_unretriable_error(err_type, call_ydb_handler):
        retry_once_settings.on_ydb_error_callback.reset_mock()
        retry_once_settings.unknown_error_handler.reset_mock()

        results = get_results(mock.Mock(side_effect=[err_type("test1"), err_type("test2")]))
        yields = results[0]
        exc = results[1]

        assert yields == []
        assert exc == err_type("test1")

        if call_ydb_handler:
            assert retry_once_settings.on_ydb_error_callback.call_count == 1
            retry_once_settings.on_ydb_error_callback.assert_called_with(err_type("test1"))

            assert retry_once_settings.unknown_error_handler.call_count == 0
        else:
            assert retry_once_settings.on_ydb_error_callback.call_count == 0

            assert retry_once_settings.unknown_error_handler.call_count == 1
            retry_once_settings.unknown_error_handler.assert_called_with(err_type("test1"))

    def check_retriable_error(err_type, backoff):
        retry_once_settings.on_ydb_error_callback.reset_mock()

        results = get_results(mock.Mock(side_effect=[err_type("test1"), err_type("test2")]))
        yields = results[0]
        exc = results[1]

        if backoff:
            assert [YdbRetryOperationSleepOpt(backoff.calc_timeout(0))] == yields
        else:
            # Skip-yield error types (Aborted/BadSession/NotFound/InternalError): impl emits
            # a SleepOpt(0.0) marker between attempts so consumers can rotate per-attempt
            # bookkeeping (e.g. ``ydb.Try`` spans get backoff_ms=0).
            assert [YdbRetryOperationSleepOpt(0.0)] == yields

        assert exc == err_type("test2")

        assert retry_once_settings.on_ydb_error_callback.call_count == 2
        retry_once_settings.on_ydb_error_callback.assert_any_call(err_type("test1"))
        retry_once_settings.on_ydb_error_callback.assert_called_with(err_type("test2"))

        assert retry_once_settings.unknown_error_handler.call_count == 0

    # check ok
    assert get_results(lambda: True) == ([YdbRetryOperationFinalResult(True)], None)

    # check retry error and return result
    assert get_results(mock.Mock(side_effect=[issues.Overloaded("test"), True])) == (
        [
            YdbRetryOperationSleepOpt(retry_once_settings.slow_backoff.calc_timeout(0)),
            YdbRetryOperationFinalResult(True),
        ],
        None,
    )

    # check errors
    check_retriable_error(issues.Aborted, None)
    check_retriable_error(issues.BadSession, None)

    check_retriable_error(issues.NotFound, None)
    with mock.patch.object(retry_once_settings, "retry_not_found", False):
        check_unretriable_error(issues.NotFound, True)

    check_retriable_error(issues.InternalError, None)
    with mock.patch.object(retry_once_settings, "retry_internal_error", False):
        check_unretriable_error(issues.InternalError, True)

    check_retriable_error(issues.Overloaded, retry_once_settings.slow_backoff)
    check_retriable_error(issues.SessionPoolEmpty, retry_once_settings.slow_backoff)
    check_retriable_error(issues.ConnectionError, retry_once_settings.slow_backoff)

    check_retriable_error(issues.Unavailable, retry_once_settings.fast_backoff)

    check_unretriable_error(issues.Undetermined, True)
    with mock.patch.object(retry_once_settings, "idempotent", True):
        check_retriable_error(issues.Unavailable, retry_once_settings.fast_backoff)

    check_unretriable_error(issues.Error, True)
    with mock.patch.object(retry_once_settings, "idempotent", True):
        check_unretriable_error(issues.Error, True)

    check_unretriable_error(TestException, False)
    with mock.patch.object(retry_once_settings, "idempotent", True):
        check_unretriable_error(TestException, False)


def test_retry_operation_impl_emits_no_sleep_when_no_retry_will_run():
    retry_settings = RetrySettings(
        max_retries=0,
        fast_backoff_settings=BackoffSettings(ceiling=0, slot_duration=3, uncertain_ratio=0),
    )
    generator = retry_operation_impl(mock.Mock(side_effect=issues.Unavailable("one failure")), retry_settings)

    with pytest.raises(issues.Unavailable):
        next(generator)


@pytest.mark.parametrize("max_retries, expected_sleeps", [(0, []), (1, [3.0])])
def test_retry_operation_sync_sleeps_only_between_attempts(monkeypatch, max_retries, expected_sleeps):
    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    attempts = 0

    def fail():
        nonlocal attempts
        attempts += 1
        raise issues.Unavailable("one failure")

    retry_settings = RetrySettings(
        max_retries=max_retries,
        fast_backoff_settings=BackoffSettings(ceiling=0, slot_duration=3, uncertain_ratio=0),
    )

    with pytest.raises(issues.Unavailable):
        retry_operation_sync(fail, retry_settings)

    assert attempts == max_retries + 1
    assert sleeps == expected_sleeps


@pytest.mark.asyncio
@pytest.mark.parametrize("max_retries, expected_sleeps", [(0, []), (1, [3.0])])
async def test_retry_operation_async_sleeps_only_between_attempts(monkeypatch, max_retries, expected_sleeps):
    sleeps = []

    async def record_sleep(timeout):
        sleeps.append(timeout)

    monkeypatch.setattr("asyncio.sleep", record_sleep)
    attempts = 0

    async def fail():
        nonlocal attempts
        attempts += 1
        raise issues.Unavailable("one failure")

    retry_settings = RetrySettings(
        max_retries=max_retries,
        fast_backoff_settings=BackoffSettings(ceiling=0, slot_duration=3, uncertain_ratio=0),
    )

    with pytest.raises(issues.Unavailable):
        await retry_operation_async(fail, retry_settings)

    assert attempts == max_retries + 1
    assert sleeps == expected_sleeps


def _describe_table_result(result):
    response = _apis.ydb_table.DescribeTableResponse()
    response.operation.status = _apis.StatusIds.SUCCESS
    response.operation.result.Pack(result)
    rpc_state = SimpleNamespace(trailing_metadata=dict)
    return _session_impl.wrap_describe_table_response(rpc_state, response, None, TableSchemeEntry)


@pytest.mark.parametrize(
    "entry_type, store_type",
    [
        (scheme.SchemeEntryType.COLUMN_TABLE, _apis.ydb_table.STORE_TYPE_COLUMN),
        (scheme.SchemeEntryType.TABLE, _apis.ydb_table.STORE_TYPE_ROW),
        (scheme.SchemeEntryType.TABLE, None),
    ],
)
def test_wrap_describe_table_response_preserves_store_type(entry_type, store_type):
    result = _apis.ydb_table.DescribeTableResult()
    result.self.type = entry_type
    if store_type is not None:
        result.store_type = store_type
    entry = _describe_table_result(result)

    assert entry.type == entry_type
    assert entry.store_type == result.store_type
    assert entry.changefeeds == []
    assert entry.changefeeds is not _describe_table_result(result).changefeeds


def test_table_scheme_entry_without_changefeeds_argument():
    entry = TableSchemeEntry(
        "events",
        "owner",
        scheme.SchemeEntryType.TABLE,
        [],
        [],
        0,
        [],
        [],
        [],
        [],
        None,
        None,
        {},
        None,
        [],
        0,
        None,
        None,
        store_type=_apis.ydb_table.STORE_TYPE_ROW,
    )
    assert entry.changefeeds == []
    assert entry.store_type == _apis.ydb_table.STORE_TYPE_ROW


@pytest.mark.parametrize(
    "enum_type, protocol_enum, prefix",
    [
        (ydb.ChangefeedMode, _apis.ydb_table.ChangefeedMode.Mode, "MODE_"),
        (ydb.ChangefeedFormat, _apis.ydb_table.ChangefeedFormat.Format, "FORMAT_"),
        (ydb.ChangefeedState, _apis.ydb_table.ChangefeedDescription.State, "STATE_"),
    ],
)
def test_changefeed_enum_values(enum_type, protocol_enum, prefix):
    for member in enum_type:
        assert protocol_enum.Name(member.value) == prefix + member.name


def test_describe_table_changefeeds():
    pb = _apis.ydb_table
    result = pb.DescribeTableResult(store_type=pb.STORE_TYPE_ROW)
    result.self.type = scheme.SchemeEntryType.TABLE
    result.columns.add(name="created").type.type_id = types.PrimitiveType.Timestamp._idn_
    result.indexes.add(name="by_time", index_columns=["created"])
    result.ttl_settings.date_type_column.column_name = "created"
    result.ttl_settings.date_type_column.expire_after_seconds = 3600
    feed = result.changefeeds.add(
        name="updates",
        mode=pb.ChangefeedMode.MODE_NEW_AND_OLD_IMAGES,
        format=pb.ChangefeedFormat.FORMAT_DYNAMODB_STREAMS_JSON,
        state=pb.ChangefeedDescription.STATE_INITIAL_SCAN,
        virtual_timestamps=True,
        attributes={"source": "events"},
        aws_region="us-east-1",
        schema_changes=True,
    )
    feed.resolved_timestamps_interval.seconds = 2
    feed.resolved_timestamps_interval.nanos = 123456789
    feed.initial_scan_progress.parts_total = 10
    feed.initial_scan_progress.parts_completed = 4
    result.changefeeds.add(name="audit")

    entry = _describe_table_result(result)
    assert entry.store_type == pb.STORE_TYPE_ROW
    assert entry.columns[0].name == "created"
    assert entry.indexes[0].index_columns == ["created"]
    assert entry.ttl_settings.date_type_column.expire_after_seconds == 3600

    updates, audit = entry.changefeeds
    assert isinstance(updates, ydb.ChangefeedDescription)
    assert updates.name == "updates"
    assert updates.mode is ydb.ChangefeedMode.NEW_AND_OLD_IMAGES
    assert updates.format is ydb.ChangefeedFormat.DYNAMODB_STREAMS_JSON
    assert updates.state is ydb.ChangefeedState.INITIAL_SCAN
    assert updates.virtual_timestamps is True
    assert updates.attributes == {"source": "events"}
    assert isinstance(updates.attributes, dict)
    assert updates.aws_region == "us-east-1"
    assert updates.resolved_timestamps_interval == datetime.timedelta(seconds=2, microseconds=123456)
    assert updates.initial_scan_progress == ydb.ChangefeedInitialScanProgress(parts_total=10, parts_completed=4)
    assert updates.schema_changes is True

    updates.attributes["source"] = "changed"
    assert audit.name == "audit"
    assert audit.attributes == {}
    assert audit.mode is ydb.ChangefeedMode.UNSPECIFIED
    assert audit.format is ydb.ChangefeedFormat.UNSPECIFIED
    assert audit.state is ydb.ChangefeedState.UNSPECIFIED
    assert audit.virtual_timestamps is False
    assert audit.schema_changes is False
    assert audit.aws_region == ""
    assert audit.resolved_timestamps_interval is None
    assert audit.initial_scan_progress is None


def test_describe_table_changefeed_unknown_codes_and_explicit_zeros():
    result = _apis.ydb_table.DescribeTableResult()
    result.self.type = scheme.SchemeEntryType.TABLE
    feed = result.changefeeds.add(mode=101, format=102, state=103)
    feed.resolved_timestamps_interval.SetInParent()
    feed.initial_scan_progress.SetInParent()

    (description,) = _describe_table_result(result).changefeeds
    assert description.name == ""
    assert (description.mode, description.format, description.state) == (101, 102, 103)
    assert description.resolved_timestamps_interval == datetime.timedelta(0)
    assert description.initial_scan_progress == ydb.ChangefeedInitialScanProgress(0, 0)


def test_changefeed_interval_and_progress_are_independent():
    result = _apis.ydb_table.DescribeTableResult()
    result.self.type = scheme.SchemeEntryType.TABLE
    result.changefeeds.add().resolved_timestamps_interval.seconds = 5
    result.changefeeds.add().initial_scan_progress.parts_total = 3

    interval_only, progress_only = _describe_table_result(result).changefeeds
    assert interval_only.resolved_timestamps_interval == datetime.timedelta(seconds=5)
    assert interval_only.initial_scan_progress is None
    assert progress_only.resolved_timestamps_interval is None
    assert progress_only.initial_scan_progress == ydb.ChangefeedInitialScanProgress(3, 0)


def _build_describe_system_view_response():
    result = _apis.ydb_table.DescribeSystemViewResult()
    result.self.name = "partition_stats"
    result.self.type = scheme.SchemeEntryType.SYS_VIEW
    result.sys_view_id = 42
    result.sys_view_name = "partition_stats"
    column = result.columns.add()
    column.name = "OwnerId"
    column.type.type_id = types.PrimitiveType.Uint64._idn_
    result.primary_key.append("OwnerId")
    result.attributes["origin"] = "test"

    response = _apis.ydb_table.DescribeSystemViewResponse()
    response.operation.status = _apis.StatusIds.SUCCESS
    response.operation.result.Pack(result)
    return response


def test_describe_system_view_request_factory():
    request = _session_impl.describe_system_view_request_factory("/local/.sys/partition_stats")
    assert request.path == "/local/.sys/partition_stats"
    # DescribeSystemView is stateless: the request carries no session id.
    assert not hasattr(request, "session_id")


def test_wrap_describe_system_view_response():
    entry = _session_impl.wrap_describe_system_view_response(
        None, _build_describe_system_view_response(), SystemViewSchemeEntry
    )

    assert isinstance(entry, SystemViewSchemeEntry)
    assert entry.name == "partition_stats"
    assert entry.is_sysview()
    assert entry.sys_view_id == 42
    assert entry.sys_view_name == "partition_stats"
    assert entry.primary_key == ["OwnerId"]
    assert [column.name for column in entry.columns] == ["OwnerId"]
    assert dict(entry.attributes) == {"origin": "test"}


def test_wrap_describe_system_view_response_raises_on_error():
    response = _apis.ydb_table.DescribeSystemViewResponse()
    response.operation.status = _apis.StatusIds.SCHEME_ERROR
    with pytest.raises(issues.SchemeError):
        _session_impl.wrap_describe_system_view_response(None, response, SystemViewSchemeEntry)


def test_async_describe_system_view():
    class _FakeSyncDriver:
        def future(self, request, stub, method, wrap_fn, settings, wrap_args, *rest):
            self.request = request
            self.method = method
            return wrap_fn(None, _build_describe_system_view_response(), *wrap_args)

    driver = _FakeSyncDriver()
    entry = TableClient(driver).async_describe_system_view("/local/.sys/partition_stats")

    assert driver.method == _apis.TableService.DescribeSystemView
    assert driver.request.path == "/local/.sys/partition_stats"
    assert isinstance(entry, SystemViewSchemeEntry)
    assert entry.sys_view_name == "partition_stats"


class _FakeScanQueryDriver:
    def __call__(self, request, stub, method, settings=None):
        self.request = request
        self.method = method
        return iter(())


class _FakeAsyncScanQueryDriver:
    async def __call__(self, request, stub, method, settings=None):
        self.request = request
        self.method = method
        return _EmptyAsyncStream()


class _EmptyAsyncStream:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


def test_scan_query_warns_and_still_returns_iterator():
    driver = _FakeScanQueryDriver()

    with pytest.warns(DeprecationWarning, match="scan_query is deprecated") as record:
        stream = TableClient(driver).scan_query("SELECT 1")

    assert str(record[0].message) == (
        "scan_query is deprecated and will be removed in a future release, "
        "use QueryService (ydb.QuerySessionPool) instead"
    )
    assert driver.method == _apis.TableService.StreamExecuteScanQuery
    assert isinstance(stream, _utilities.SyncResponseIterator)


def test_async_scan_query_warns_and_still_returns_iterator():
    driver = _FakeScanQueryDriver()

    with pytest.warns(DeprecationWarning, match="scan_query is deprecated") as record:
        stream = TableClient(driver).async_scan_query("SELECT 1")

    assert str(record[0].message) == (
        "async_scan_query is deprecated and will be removed in a future release, "
        "use QueryService (ydb.QuerySessionPool) instead"
    )
    assert driver.method == _apis.TableService.StreamExecuteScanQuery
    assert isinstance(stream, _utilities.AsyncResponseIterator)


@pytest.mark.asyncio
async def test_aio_scan_query_warns_and_points_to_async_pool():
    driver = _FakeAsyncScanQueryDriver()

    with pytest.warns(DeprecationWarning, match="scan_query is deprecated") as record:
        stream = await AioTableClient(driver).scan_query("SELECT 1")

    # The async client must not send users to the sync session pool.
    assert str(record[0].message) == (
        "scan_query is deprecated and will be removed in a future release, "
        "use QueryService (ydb.aio.QuerySessionPool) instead"
    )
    assert driver.method == _apis.TableService.StreamExecuteScanQuery
    assert isinstance(stream, _aio_utilities.AsyncResponseIterator)


def _read_rows_key_types():
    return types.BulkUpsertColumns().add_column("id", types.PrimitiveType.Uint64)


def _build_read_rows_response():
    response = _apis.ydb_table.ReadRowsResponse()
    response.status = _apis.StatusIds.SUCCESS
    id_column = response.result_set.columns.add()
    id_column.name = "id"
    id_column.type.type_id = types.PrimitiveType.Uint64._idn_
    value_column = response.result_set.columns.add()
    value_column.name = "value"
    value_column.type.type_id = types.PrimitiveType.Utf8._idn_
    row = response.result_set.rows.add()
    row.items.add().uint64_value = 1
    row.items.add().text_value = "alice"
    return response


def test_read_rows_request_factory():
    keys = [{"id": 1}, {"id": 2}]
    request = _session_impl.read_rows_request_factory(
        "/local/users", keys, _read_rows_key_types(), columns=("id", "value")
    )

    assert request.path == "/local/users"
    # ReadRows is stateless: the request carries no session id.
    assert request.session_id == ""
    assert list(request.columns) == ["id", "value"]
    assert request.keys.type.list_type.item.struct_type.members[0].name == "id"
    assert [item.items[0].uint64_value for item in request.keys.value.items] == [1, 2]


def test_read_rows_request_factory_without_columns():
    request = _session_impl.read_rows_request_factory("/local/users", [{"id": 1}], _read_rows_key_types())
    assert list(request.columns) == []


def test_wrap_read_rows_response():
    result_set = _session_impl.wrap_read_rows_response(None, _build_read_rows_response())

    assert [column.name for column in result_set.columns] == ["id", "value"]
    assert len(result_set.rows) == 1
    assert result_set.rows[0].id == 1
    assert result_set.rows[0].value == "alice"


def test_wrap_read_rows_response_raises_on_error():
    response = _apis.ydb_table.ReadRowsResponse()
    response.status = _apis.StatusIds.SCHEME_ERROR
    with pytest.raises(issues.SchemeError):
        _session_impl.wrap_read_rows_response(None, response)


def test_async_read_rows():
    class _FakeSyncDriver:
        def future(self, request, stub, method, wrap_fn, settings, wrap_args, *rest):
            self.request = request
            self.method = method
            return wrap_fn(None, _build_read_rows_response(), *wrap_args)

    driver = _FakeSyncDriver()
    result_set = TableClient(driver).async_read_rows(
        "/local/users", [{"id": 1}], _read_rows_key_types(), columns=("id", "value")
    )

    assert driver.method == _apis.TableService.ReadRows
    assert driver.request.path == "/local/users"
    assert list(driver.request.columns) == ["id", "value"]
    assert result_set.rows[0].id == 1
    assert result_set.rows[0].value == "alice"


def test_read_rows():
    class _FakeSyncDriver:
        def __call__(self, request, stub, method, wrap_fn, settings, wrap_args, *rest):
            self.request = request
            self.method = method
            return wrap_fn(None, _build_read_rows_response(), *wrap_args)

    driver = _FakeSyncDriver()
    result_set = TableClient(driver).read_rows(
        "/local/users", [{"id": 1}], _read_rows_key_types(), columns=("id", "value")
    )

    assert driver.method == _apis.TableService.ReadRows
    assert driver.request.path == "/local/users"
    assert list(driver.request.columns) == ["id", "value"]
    assert result_set.rows[0].id == 1
    assert result_set.rows[0].value == "alice"


def test_read_rows_requires_key_types_and_uses_mapping_for_result():
    @dataclass
    class Order:
        id: int
        value: Decimal

    decimal_type = types.DecimalType(22, 2)
    driver = mock.Mock(_driver_config=SimpleNamespace(type_mapping={Decimal: decimal_type}))
    client = TableClient(driver)
    keys = [{"id": 1}]
    with pytest.raises(TypeError, match="key_types"):
        client.read_rows("/local/orders", keys)
    driver.assert_not_called()

    client.read_rows("/local/orders", keys, _read_rows_key_types())
    request, _, _, wrap, _, args = driver.call_args.args
    assert request.keys.type.list_type.item == _read_rows_key_types().proto
    response = _build_read_rows_response()
    response.result_set.columns[1].type.CopyFrom(decimal_type.proto)
    response.result_set.rows[0].items[1].CopyFrom(convert.from_native_value(decimal_type.proto, Decimal("1.25")))
    result = wrap(None, response, *args)
    assert result.rows_as(Order) == [Order(1, Decimal("1.25"))]


def _read_table_session_state():
    state = _session_impl.SessionState(TableClientSettings())
    state.set_id("test-session-id")
    return state


def test_read_table_request_not_null_as_optional_enabled():
    request = _session_impl.read_table_request_factory(
        _read_table_session_state(), "/local/table", return_not_null_data_as_optional=True
    )
    assert request.return_not_null_data_as_optional == _apis.FeatureFlag.ENABLED


def test_read_table_request_not_null_as_optional_disabled():
    request = _session_impl.read_table_request_factory(
        _read_table_session_state(), "/local/table", return_not_null_data_as_optional=False
    )
    assert request.return_not_null_data_as_optional == _apis.FeatureFlag.DISABLED


def test_read_table_request_not_null_as_optional_unset_by_default():
    request = _session_impl.read_table_request_factory(_read_table_session_state(), "/local/table")
    assert request.return_not_null_data_as_optional == _apis.FeatureFlag.STATUS_UNSPECIFIED


def test_read_table_request_not_null_as_optional_raw_status():
    # A raw FeatureFlag.Status (not a bool) is passed through unchanged.
    request = _session_impl.read_table_request_factory(
        _read_table_session_state(),
        "/local/table",
        return_not_null_data_as_optional=_apis.FeatureFlag.DISABLED,
    )
    assert request.return_not_null_data_as_optional == _apis.FeatureFlag.DISABLED


def test_lazy_result_set_preserves_slice_and_column_order():
    rows = convert.ResultSet.lazy_from_message(_build_int_result_set(n_rows=2, n_cols=3)).rows
    assert [row[::-1] for row in rows.fetchall()] == [(2, 1, 0), (1002, 1001, 1000)]
    assert list(rows.fetchone()) == ["column_0", "column_1", "column_2"]


def test_parameters_accept_primitive_builder_and_proto():
    primitive = types.PrimitiveType.Int64
    parameters = convert.parameters_to_pb(
        {"$int": primitive, "$optional": types.OptionalType(primitive), "$proto": primitive.proto},
        {"$int": 11, "$optional": 22, "$proto": 33},
    )
    assert {name: convert.to_native_value(value) for name, value in parameters.items()} == {
        "$int": 11,
        "$optional": 22,
        "$proto": 33,
    }


@pytest.mark.parametrize(
    "module, setting, setter",
    [
        (convert, "_default_allow_truncated_result", global_settings.global_allow_truncated_result),
        (table, "_default_allow_split_transaction", global_settings.global_allow_split_transactions),
    ],
)
def test_legacy_global_switch_warns_only_when_enabled(monkeypatch, module, setting, setter):
    monkeypatch.setattr(module, setting, False)
    import warnings

    with pytest.warns(UserWarning, match="deprecated behaviour"):
        setter(True)
    assert getattr(module, setting)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        setter(True)
        setter(False)
    assert not getattr(module, setting)


def test_key_bound_rejects_non_iterable_values():
    with pytest.raises(AssertionError, match="value must be iterable"):
        table.KeyBound(1)


def test_session_pool_initializes_session_before_checkout():
    from concurrent.futures import Future

    session = mock.Mock()
    session.initialized.return_value = True
    session.pending_query.return_value = False
    session.closing.return_value = False
    created = Future()
    created.set_result(session)
    session.async_create.return_value = created
    driver = SimpleNamespace(table_client=mock.Mock())
    driver.table_client.session.return_value = session
    initialize = mock.Mock()

    with table.SessionPool(driver, size=1, initializer=initialize) as pool:
        with pool.checkout(timeout=5) as acquired:
            assert acquired is session
            initialize.assert_called_once_with(session)
        with pool.checkout(blocking=False) as reused:
            assert reused is session
            initialize.assert_called_once_with(session)

    session.async_delete.assert_called_once()


def test_stopped_session_pool_discards_session_after_initializer_failure():
    from concurrent.futures import Future
    from threading import Event

    created = Future()
    deleted = Event()
    session = mock.Mock()
    session.async_create.return_value = created
    session.initialized.return_value = True
    session.async_delete.side_effect = lambda settings: deleted.set()
    driver = SimpleNamespace(table_client=mock.Mock())
    driver.table_client.session.return_value = session
    initialize = mock.Mock(side_effect=RuntimeError("initialization failed"))

    pool = table.SessionPool(driver, size=1, min_pool_size=1, initializer=initialize)
    pool.stop()
    created.set_result(session)

    assert deleted.wait(timeout=5)
    session.async_delete.assert_called_once()
    session.async_create.assert_called_once()
    assert pool.active_size == 0


def test_session_pool_retries_creation_after_driver_wait_failure():
    from concurrent.futures import Future

    failed = Future()
    failed.set_exception(issues.Unavailable("session creation failed"))
    ready = Future()
    session = mock.Mock()
    ready.set_result(session)
    session.async_create.side_effect = [failed, ready]
    session.initialized.return_value = True
    session.pending_query.return_value = False
    session.closing.return_value = False
    driver = SimpleNamespace(table_client=mock.Mock(), wait=mock.Mock(side_effect=TimeoutError))
    driver.table_client.session.return_value = session

    with table.SessionPool(driver, size=1) as pool, pool.checkout(timeout=5) as acquired:
        assert acquired is session
        driver.wait.assert_called_once()
        assert session.async_create.call_count == 2

    session.async_delete.assert_called_once()


async def test_async_pool_returns_renewed_session_to_queue():
    import asyncio

    from .aio.table import SessionPool

    renewed = asyncio.Event()
    session = mock.Mock()
    session.initialized.return_value = True
    session.closing.return_value = False
    session.pending_query.return_value = False
    session.create = mock.AsyncMock(return_value=session)
    session.keep_alive = mock.AsyncMock(side_effect=lambda settings: renewed.set())
    session.delete = mock.AsyncMock()
    driver = SimpleNamespace(table_client=mock.Mock(), wait=mock.AsyncMock())
    driver.table_client.session.return_value = session

    async with SessionPool(driver, size=1) as pool:
        # Use the shortest nonzero polling interval and a session already due for renewal.
        pool._keep_alive_threshold = 4
        acquired = await pool.acquire(timeout=5)
        pool._active_queue.put_nowait((0, acquired))
        await asyncio.wait_for(renewed.wait(), timeout=5)
        async with pool.checkout(timeout=5) as reused:
            assert reused is session
            session.keep_alive.assert_awaited_once()
            session.create.assert_awaited_once()

    session.delete.assert_awaited_once()


def test_async_table_client_cleanup_after_event_loop_shutdown():
    client = AioTableClient(mock.Mock())
    pool = mock.Mock(_terminating=False)
    client._pool = pool
    client.__del__()
    pool.stop.assert_not_called()


def test_table_client_reuses_pool_for_copy_and_rename(monkeypatch):
    session = mock.Mock()
    pool = mock.Mock()
    pool.retry_operation_sync.side_effect = lambda callee: callee(session)
    factory = mock.Mock(return_value=pool)
    monkeypatch.setattr(table, "SessionPool", factory)
    client = TableClient(mock.Mock())
    pairs = [("src", "dst")]
    settings = mock.sentinel.settings

    assert client.copy_tables(pairs, settings) is session.copy_tables.return_value
    assert client.rename_tables(pairs) is session.rename_tables.return_value
    factory.assert_called_once()
    session.copy_tables.assert_called_once_with(source_destination_pairs=pairs, settings=settings)
    session.rename_tables.assert_called_once_with(rename_items=pairs, settings=None)


async def test_async_table_client_reuses_pool_for_copy_and_rename(monkeypatch):
    session = mock.AsyncMock()
    pool = mock.Mock()
    pool.retry_operation.side_effect = lambda callee: callee(session)
    factory = mock.Mock(return_value=pool)
    monkeypatch.setattr("ydb.aio.table.SessionPool", factory)
    client = AioTableClient(mock.Mock())
    pairs = [("src", "dst")]
    settings = mock.sentinel.settings

    assert await client.copy_tables(pairs, settings) is session.copy_tables.return_value
    assert await client.rename_tables(pairs) is session.rename_tables.return_value
    factory.assert_called_once()
    session.copy_tables.assert_awaited_once_with(source_destination_pairs=pairs, settings=settings)
    session.rename_tables.assert_awaited_once_with(rename_items=pairs, settings=None)


def test_create_table_attaches_session_to_existing_request():
    state = _session_impl.SessionState(TableClientSettings())
    state.set_id("session-1")
    request = _apis.ydb_table.CreateTableRequest(path="original")
    attached = _session_impl.create_table_request_factory(state, "ignored", request)
    assert attached is request
    assert attached.session_id == "session-1"
    assert attached.path == "original"


def test_key_range_displays_both_bound_types():
    bounds = table.KeyRange(table.KeyBound((1,), inclusive=True), table.KeyBound((2,)))
    assert repr(bounds) == "KeyRange(InclusiveKeyBound(Tuple(1,)), ExclusiveKeyBound(Tuple(2,)))"


def test_default_retry_callbacks_accept_keyword_errors():
    settings = RetrySettings()
    assert settings.on_ydb_error_callback(e=issues.Unavailable("busy")) is None
    assert settings.unknown_error_handler(e=ValueError("unexpected")) is None


def test_retry_diagnostics_include_timeout_and_failure():
    assert repr(YdbRetryOperationSleepOpt(0.25)) == "YdbRetryOperationSleepOpt(0.25)"
    result = YdbRetryOperationFinalResult(None)
    result.set_exception(ValueError("failed"))
    assert repr(result) == "YdbRetryOperationFinalResult(None, exc=failed)"
