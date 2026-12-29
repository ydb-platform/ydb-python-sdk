from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

import pytest
import ydb


@dataclass
class _Order:
    order_id: Annotated[
        int,
        ydb.ModelField(column_name="id", ydb_type=ydb.PrimitiveType.Uint64),
    ]
    customer: str
    created_at: datetime


class TestTableClient:
    def test_create_table(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client
        table_name = "/local/testtableclient"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        with pytest.raises(ydb.SchemeError):
            client.describe_table(table_name)

        description = (
            ydb.TableDescription()
            .with_primary_keys("key1", "key2")
            .with_columns(
                ydb.Column("key1", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("key2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
            )
        )

        client.create_table(table_name, description)

        actual_description = client.describe_table(table_name)

        assert actual_description.columns == description.columns

    def test_describe_table_changefeeds(self, driver_sync: ydb.Driver, table_path):
        client = driver_sync.table_client
        session = client.session().create()
        try:
            before = client.describe_table(table_path)
            assert before.changefeeds == []
            session.execute_scheme(
                f'ALTER TABLE `{table_path}` ADD CHANGEFEED updates WITH (MODE = "UPDATES", FORMAT = "JSON")'
            )

            entry = client.describe_table(table_path)
            assert [(c.name, c.type) for c in entry.columns] == [(c.name, c.type) for c in before.columns]
            (feed,) = entry.changefeeds
            assert feed.name == "updates"
            assert feed.mode is ydb.ChangefeedMode.UPDATES
            assert feed.format is ydb.ChangefeedFormat.JSON
            assert (session.describe_table(table_path)).changefeeds == [feed]
            assert session.async_describe_table(table_path).result().changefeeds == [feed]

            session.execute_scheme(f"ALTER TABLE `{table_path}` DROP CHANGEFEED updates")
            assert (client.describe_table(table_path)).changefeeds == []
        finally:
            session.delete()

    def test_alter_table(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client

        table_name = "/local/testtableclient"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        description = (
            ydb.TableDescription()
            .with_primary_keys("key1", "key2")
            .with_columns(
                ydb.Column("key1", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("key2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
            )
        )

        client.create_table(table_name, description)

        client.alter_table(
            table_name,
            add_columns=[
                ydb.Column("value2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
            ],
        )

        description = client.describe_table(table_name)
        assert len(description.columns) == 4

    def test_copy_table(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client
        table_name = "/local/testtableclient"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        description = (
            ydb.TableDescription()
            .with_primary_keys("key1", "key2")
            .with_columns(
                ydb.Column("key1", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("key2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
            )
        )

        client.create_table(table_name, description)

        client.copy_table(table_name, table_name + "_copy")

        copied_description = client.describe_table(table_name + "_copy")

        assert description.columns == copied_description.columns

    def test_describe_table_creation_time(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client

        table_name = "/local/testtableclient"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        description = (
            ydb.TableDescription()
            .with_primary_keys("key1", "key2")
            .with_columns(
                ydb.Column("key1", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("key2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
            )
        )

        client.create_table(table_name, description)

        desc_before = client.describe_table(
            table_name,
            ydb.DescribeTableSettings().with_include_table_stats(True),
        )

        assert desc_before.table_stats is not None

        client.alter_table(
            table_name,
            add_columns=[
                ydb.Column("value2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
            ],
        )

        desc_after = client.describe_table(
            table_name,
            ydb.DescribeTableSettings().with_include_table_stats(True),
        )

        assert desc_after.table_stats is not None

        assert desc_before.table_stats.creation_time == desc_after.table_stats.creation_time

    def test_rename_index(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client
        table_name = "/local/testtableclient"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        description = (
            ydb.TableDescription()
            .with_primary_keys("key1", "key2")
            .with_columns(
                ydb.Column("key1", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("key2", ydb.OptionalType(ydb.PrimitiveType.Uint64)),
                ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
            )
            .with_index(ydb.TableIndex("index1").with_index_columns("key1"))
            .with_index(ydb.TableIndex("index2").with_index_columns("key1"))
        )

        client.create_table(table_name, description)

        client.alter_table(table_name, rename_indexes=[ydb.RenameIndexItem("index1", "index1_1")])

        description = client.describe_table(table_name)
        names = [index.name for index in description.indexes]
        assert len(names) == 2
        for name in ["index1_1", "index2"]:
            assert name in names

        client.alter_table(
            table_name, rename_indexes=[ydb.RenameIndexItem("index1_1", "index2", replace_destination=True)]
        )

        description = client.describe_table(table_name)
        assert len(description.indexes) == 1
        assert description.indexes[0].name == "index2"

    def test_describe_system_view(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client

        with pytest.raises(ydb.SchemeError):
            client.describe_system_view("/local/.sys/does_not_exist")

        entry = client.describe_system_view("/local/.sys/nodes")

        assert isinstance(entry, ydb.SystemViewSchemeEntry)
        assert entry.is_sysview()
        assert entry.sys_view_name == "nodes"
        assert entry.sys_view_id > 0
        assert entry.primary_key == ["NodeId"]
        assert "NodeId" in [column.name for column in entry.columns]

    def test_read_rows(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client
        table_name = "/local/testtableclient_read_rows"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        description = (
            ydb.TableDescription()
            .with_primary_keys("key1", "key2")
            .with_columns(
                ydb.Column("key1", ydb.PrimitiveType.Uint64),
                ydb.Column("key2", ydb.PrimitiveType.Uint64),
                ydb.Column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8)),
            )
        )

        client.create_table(table_name, description)

        row_types = (
            ydb.BulkUpsertColumns()
            .add_column("key1", ydb.PrimitiveType.Uint64)
            .add_column("key2", ydb.PrimitiveType.Uint64)
            .add_column("value", ydb.OptionalType(ydb.PrimitiveType.Utf8))
        )
        client.bulk_upsert(
            table_name,
            [
                {"key1": 1, "key2": 10, "value": "alice"},
                {"key1": 2, "key2": 20, "value": "bob"},
                {"key1": 3, "key2": 30, "value": "carol"},
            ],
            row_types,
        )

        key_types = (
            ydb.BulkUpsertColumns()
            .add_column("key1", ydb.PrimitiveType.Uint64)
            .add_column("key2", ydb.PrimitiveType.Uint64)
        )
        result_set = client.read_rows(
            table_name,
            [
                {"key1": 1, "key2": 10},
                {"key1": 3, "key2": 30},
                {"key1": 9, "key2": 90},
            ],
            key_types,
        )

        rows = {(row.key1, row.key2, row.value) for row in result_set.rows}
        assert rows == {(1, 10, "alice"), (3, 30, "carol")}

        columns_only = client.read_rows(
            table_name,
            [{"key1": 2, "key2": 20}],
            key_types,
            columns=("value",),
        )
        assert [column.name for column in columns_only.columns] == ["value"]
        assert [row.value for row in columns_only.rows] == ["bob"]

        with pytest.raises(ydb.SchemeError):
            client.read_rows("/local/does_not_exist", [{"key1": 1, "key2": 10}], key_types)

    def test_bulk_upsert_and_read_rows_with_dataclasses(self, driver_sync: ydb.Driver):
        client = driver_sync.table_client
        table_name = "/local/testtableclient_typed_models"
        try:
            client.drop_table(table_name)
        except ydb.SchemeError:
            pass

        description = (
            ydb.TableDescription()
            .with_primary_keys("id")
            .with_columns(
                ydb.Column("id", ydb.PrimitiveType.Uint64),
                ydb.Column("customer", ydb.PrimitiveType.Utf8),
                ydb.Column("created_at", ydb.PrimitiveType.Timestamp),
            )
        )
        client.create_table(table_name, description)

        expected = [
            _Order(1, "alice", datetime(2025, 1, 1, 9, 15)),
            _Order(2, "bob", datetime(2025, 1, 2, 10, 30)),
        ]
        client.bulk_upsert(table_name, expected)

        key_types = ydb.StructType().add_member("id", ydb.PrimitiveType.Uint64)
        result_set = client.read_rows(table_name, [{"id": 2}], key_types)

        assert result_set.rows_as(_Order) == [expected[1]]
