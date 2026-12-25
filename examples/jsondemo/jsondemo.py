import base64
import json
import os
import random

import ydb


def create_table(pool: ydb.SessionPool, db_path: str, path: str) -> str:
    columns = [
        ydb.Column("key", ydb.OptionalType(ydb.PrimitiveType.Int32)),
        ydb.Column("jsonb_value", ydb.OptionalType(ydb.PrimitiveType.JsonDocument)),
    ]
    table_path = os.path.join(path, "jsonb_table")
    ydb_path = os.path.join(db_path, table_path)

    def fun(session: ydb.Session):
        session.create_table(
            ydb_path,
            ydb.TableDescription()
            .with_primary_keys(
                "key",
            )
            .with_columns(*columns),
        )

    pool.retry_operation_sync(fun)
    return table_path


def make_json(i: int) -> str:
    data = {
        "key": (i + 1),
        "some_value": base64.b64encode(random.randbytes(12)).decode("utf-8"),
        "long_value": base64.b64encode(random.randbytes(51)).decode("utf-8"),
        "struct_value": {"a": random.randint(1, 1000), "b": "this is a text"},
    }
    return json.dumps(data)


def insert_json_rows(pool: ydb.SessionPool, table_path: str, num: int):
    input_data = []
    for i in range(num):
        input_data.append({"key": i + 1, "jsonb_value": make_json(i)})
    qtext = f"""
DECLARE $input AS List<Struct<key: Int32, jsonb_value: JsonDocument>>;
UPSERT INTO `{table_path}` SELECT * FROM AS_TABLE($input);"""

    def fun(session: ydb.Session):
        session.transaction(ydb.SerializableReadWrite()).execute(
            query=session.prepare(qtext),
            parameters={"$input": input_data},
            commit_tx=True,
        )

    pool.retry_operation_sync(fun)


def find_json_row(pool: ydb.SessionPool, table_path: str, row_id: int):
    qtext = f"""
DECLARE $key AS Int32; SELECT jsonb_value FROM `{table_path}` WHERE key=$key;
    """

    def fun(session: ydb.Session):
        rs = session.transaction().execute(
            query=session.prepare(qtext),
            parameters={"$key": row_id},
        )
        if rs is None or len(rs) == 0 or rs[0].rows is None or len(rs[0].rows) == 0:
            return None
        return rs[0].rows[0].jsonb_value

    return pool.retry_operation_sync(fun)


def run(endpoint: str, database: str, path: str):
    driver_config = ydb.DriverConfig(
        endpoint=endpoint,
        database=database,
        credentials=ydb.credentials_from_env_variables(),
        root_certificates=ydb.load_ydb_root_certificate(),
    )
    with ydb.Driver(driver_config) as driver:
        driver.wait(timeout=5, fail_fast=True)
        with ydb.SessionPool(driver) as pool:
            table_path = create_table(pool, database, path)
            insert_json_rows(pool, table_path, 100)
            for _ in range(1, 10):
                key = random.randint(1, 99)
                x = find_json_row(pool, table_path, key)
                print(f"Lookup for key {key} -> {x!s}")
