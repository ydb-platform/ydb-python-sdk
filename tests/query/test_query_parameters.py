import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

import pytest

import ydb

query_template = "DECLARE $a as %s; SELECT $a AS value"


@dataclass
class _QueryOrder:
    order_id: Annotated[
        int,
        ydb.ModelField(column_name="id", ydb_type=ydb.PrimitiveType.Uint64),
    ]
    customer: str
    created_at: datetime


def test_select_implicit_int(pool: ydb.QuerySessionPool):
    query = query_template % "Int64"
    expected_value = 111
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_float(pool: ydb.QuerySessionPool):
    query = query_template % "Double"
    expected_value = 11.1
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == pytest.approx(actual_value)


def test_select_implicit_bool(pool: ydb.QuerySessionPool):
    query = query_template % "Bool"
    expected_value = False
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_str(pool: ydb.QuerySessionPool):
    query = query_template % "Utf8"
    expected_value = "text"
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_bytes(pool: ydb.QuerySessionPool):
    query = query_template % "String"
    expected_value = b"text"
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


@pytest.mark.parametrize(
    "yql_type, value_type, values",
    [
        ("Int64", ydb.PrimitiveType.Int64, [-2, 16777217]),
        ("Double", ydb.PrimitiveType.Double, [-2.5, 1.00000001]),
    ],
)
def test_convert_floats_to_embedding_bytes_matches_knn(pool: ydb.QuerySessionPool, yql_type, value_type, values):
    query = f"""
DECLARE $values AS List<{yql_type}>;
DECLARE $embedded AS Bytes;
SELECT $embedded = Untag(
    Knn::ToBinaryStringFloat(ListMap($values, ($value) -> (CAST($value AS Float)))),
    "FloatVector"
) AS is_equal;
"""
    res = pool.execute_with_retries(
        query,
        parameters={
            "$values": ydb.TypedValue(values, ydb.ListType(value_type)),
            "$embedded": ydb.convert_floats_to_embedding_bytes(values),
        },
    )
    assert res[0].rows[0]["is_equal"] is True


def test_select_implicit_list(pool: ydb.QuerySessionPool):
    query = query_template % "List<Int64>"
    expected_value = [1, 2, 3]
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_dict(pool: ydb.QuerySessionPool):
    query = query_template % "Dict<Utf8, Int64>"
    expected_value = {"a": 1, "b": 2}
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_list_nested(pool: ydb.QuerySessionPool):
    query = query_template % "List<Dict<Utf8, Int64>>"
    expected_value = [{"a": 1}, {"b": 2}]
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_dict_nested(pool: ydb.QuerySessionPool):
    query = query_template % "Dict<Utf8, List<Int64>>"
    expected_value = {"a": [1, 2, 3], "b": [4, 5]}
    res = pool.execute_with_retries(query, parameters={"$a": expected_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_implicit_dataclass_list_and_convert_result(pool: ydb.QuerySessionPool):
    expected = [
        _QueryOrder(2, "bob", datetime(2025, 1, 2, 10, 30)),
        _QueryOrder(1, "alice", datetime(2025, 1, 1, 9, 15)),
    ]
    query = """
DECLARE $orders AS List<Struct<id: Uint64, customer: Utf8, created_at: Timestamp>>;

SELECT id, customer, created_at
FROM AS_TABLE($orders)
ORDER BY id;
"""

    result = pool.execute_with_retries(query, parameters={"$orders": expected})

    assert result[0].rows_as(_QueryOrder) == sorted(expected, key=lambda order: order.order_id)


def test_select_empty_dataclass_list_with_model_value(pool: ydb.QuerySessionPool):
    query = """
DECLARE $orders AS List<Struct<id: Uint64, customer: Utf8, created_at: Timestamp>>;

SELECT COUNT(*) AS count
FROM AS_TABLE($orders);
"""

    result = pool.execute_with_retries(
        query,
        parameters={"$orders": ydb.ModelValue([], list[_QueryOrder])},
    )

    assert result[0].rows[0].count == 0


def test_select_implicit_custom_type_raises(pool: ydb.QuerySessionPool):
    query = query_template % "Struct"

    class CustomClass:
        pass

    expected_value = CustomClass()
    with pytest.raises(ValueError):
        pool.execute_with_retries(query, parameters={"$a": expected_value})


def test_select_implicit_empty_list_raises(pool: ydb.QuerySessionPool):
    query = query_template % "List<Int64>"
    expected_value = []
    with pytest.raises(ValueError):
        pool.execute_with_retries(query, parameters={"$a": expected_value})


def test_select_implicit_empty_dict_raises(pool: ydb.QuerySessionPool):
    query = query_template % "Dict<Int64, Int64>"
    expected_value = {}
    with pytest.raises(ValueError):
        pool.execute_with_retries(query, parameters={"$a": expected_value})


def test_select_explicit_primitive(pool: ydb.QuerySessionPool):
    query = query_template % "Int64"
    expected_value = 111
    res = pool.execute_with_retries(query, parameters={"$a": (expected_value, ydb.PrimitiveType.Int64)})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_explicit_list(pool: ydb.QuerySessionPool):
    query = query_template % "List<Int64>"
    expected_value = [1, 2, 3]
    type_ = ydb.ListType(ydb.PrimitiveType.Int64)
    res = pool.execute_with_retries(query, parameters={"$a": (expected_value, type_)})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_explicit_dict(pool: ydb.QuerySessionPool):
    query = query_template % "Dict<Utf8, Utf8>"
    expected_value = {"key": "value"}
    type_ = ydb.DictType(ydb.PrimitiveType.Utf8, ydb.PrimitiveType.Utf8)
    res = pool.execute_with_retries(query, parameters={"$a": (expected_value, type_)})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_explicit_empty_list_not_raises(pool: ydb.QuerySessionPool):
    query = query_template % "List<Int64>"
    expected_value = []
    type_ = ydb.ListType(ydb.PrimitiveType.Int64)
    res = pool.execute_with_retries(query, parameters={"$a": (expected_value, type_)})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_explicit_empty_dict_not_raises(pool: ydb.QuerySessionPool):
    query = query_template % "Dict<Utf8, Utf8>"
    expected_value = {}
    type_ = ydb.DictType(ydb.PrimitiveType.Utf8, ydb.PrimitiveType.Utf8)
    res = pool.execute_with_retries(query, parameters={"$a": (expected_value, type_)})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_typedvalue_full_primitive(pool: ydb.QuerySessionPool):
    query = query_template % "Int64"
    expected_value = 111
    typed_value = ydb.TypedValue(expected_value, ydb.PrimitiveType.Int64)
    res = pool.execute_with_retries(query, parameters={"$a": typed_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_typedvalue_implicit_primitive(pool: ydb.QuerySessionPool):
    query = query_template % "Int64"
    expected_value = 111
    typed_value = ydb.TypedValue(expected_value)
    res = pool.execute_with_retries(query, parameters={"$a": typed_value})
    actual_value = res[0].rows[0]["value"]
    assert expected_value == actual_value


def test_select_typevalue_custom_type_raises(pool: ydb.QuerySessionPool):
    query = query_template % "Struct"

    class CustomClass:
        pass

    expected_value = CustomClass()
    typed_value = ydb.TypedValue(expected_value)
    with pytest.raises(ValueError):
        pool.execute_with_retries(query, parameters={"$a": typed_value})


def test_uuid_send(pool: ydb.QuerySessionPool):
    val = uuid.UUID("6E73B41C-4EDE-4D08-9CFB-B7462D9E498B")
    query = """
DECLARE $val AS UUID;

SELECT CAST($val AS Utf8) AS value
"""
    res = pool.execute_with_retries(query, parameters={"$val": ydb.TypedValue(val, ydb.PrimitiveType.UUID)})
    actual_value = res[0].rows[0]["value"]
    assert actual_value.upper() == str(val).upper()


def test_uuid_read(pool: ydb.QuerySessionPool):
    val = uuid.UUID("6E73B41C-4EDE-4D08-9CFB-B7462D9E498B")
    query = """
DECLARE $val AS Utf8;

SELECT CAST($val AS UUID) AS value
"""
    res = pool.execute_with_retries(query, parameters={"$val": ydb.TypedValue(str(val), ydb.PrimitiveType.Utf8)})
    actual_value = res[0].rows[0]["value"]
    assert actual_value.hex.upper() == val.hex.upper()
