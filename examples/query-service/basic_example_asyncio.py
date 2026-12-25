import asyncio

import ydb


async def main():  # noqa: C901, PLR0915
    driver_config = ydb.DriverConfig(
        endpoint="grpc://localhost:2136",
        database="/local",
        # For authenticated connections, pass credentials from ydb.credentials_from_env_variables().
        # For TLS, pass root certificates from ydb.load_ydb_root_certificate().
    )
    try:
        driver = ydb.aio.Driver(driver_config)
        await driver.wait(timeout=5)
    except TimeoutError as exc:
        raise RuntimeError("Connect failed to YDB") from exc

    pool = ydb.aio.QuerySessionPool(driver)

    print("=" * 50)
    print("DELETE TABLE IF EXISTS")
    await pool.execute_with_retries("DROP TABLE IF EXISTS example")

    print("=" * 50)
    print("CREATE TABLE")
    await pool.execute_with_retries("CREATE TABLE example(key UInt64, value String, PRIMARY KEY (key))")

    await pool.execute_with_retries("INSERT INTO example (key, value) VALUES (1, 'onepieceisreal')")

    async def callee(session):
        print("=" * 50)
        async with await session.execute("DELETE FROM example"):
            pass

        print("BEFORE ACTION")
        async with await session.execute("SELECT COUNT(*) AS rows_count FROM example") as results:
            async for result_set in results:
                print(f"rows: {result_set.rows!s}")

        print("=" * 50)
        print("INSERT WITH COMMIT TX")

        async with session.transaction() as tx:
            await tx.begin()

            async with await tx.execute("INSERT INTO example (key, value) VALUES (1, 'onepieceisreal')"):
                pass

            async with await tx.execute("SELECT COUNT(*) AS rows_count FROM example") as results:
                async for result_set in results:
                    print(f"rows: {result_set.rows!s}")

            await tx.commit()

        async with session.transaction(ydb.QueryStrictSerializableReadWrite()) as tx:
            async with await tx.execute("UPSERT INTO example (key, value) VALUES (3, 'strict')", commit_tx=True):
                pass
            print(f"StrictSerializableRW commit timestamp: {tx.commit_timestamp}")

        print("=" * 50)
        print("AFTER COMMIT TX")

        async with await session.execute("SELECT COUNT(*) AS rows_count FROM example") as results:
            async for result_set in results:
                print(f"rows: {result_set.rows!s}")

        print("=" * 50)
        print("INSERT WITH ROLLBACK TX")

        async with session.transaction() as tx:
            await tx.begin()

            async with await tx.execute("INSERT INTO example (key, value) VALUES (2, 'onepieceisreal')"):
                pass

            async with await tx.execute("SELECT COUNT(*) AS rows_count FROM example") as results:
                async for result_set in results:
                    print(f"rows: {result_set.rows!s}")

            await tx.rollback()

        print("=" * 50)
        print("AFTER ROLLBACK TX")

        async with await session.execute("SELECT COUNT(*) AS rows_count FROM example") as results:
            async for result_set in results:
                print(f"rows: {result_set.rows!s}")

    await pool.retry_operation_async(callee)

    async def callee(session: ydb.aio.QuerySession):
        query_print = """select $a"""

        print("=" * 50)
        print("Check implicit typed parameters")

        values = [
            1,
            1.0,
            True,
            "text",
            {"4": 8, "15": 16, "23": 42},
            [{"name": "Michael"}, {"surname": "Scott"}],
        ]

        for value in values:
            print(f"value: {value}")
            async with await session.transaction().execute(
                query=query_print,
                parameters={"$a": value},
                commit_tx=True,
            ) as results:
                async for result_set in results:
                    print(f"rows: {result_set.rows!s}")

        print("=" * 50)
        print("Check typed parameters as tuple pair")

        typed_value = ([1, 2, 3], ydb.ListType(ydb.PrimitiveType.Int64))
        print(f"value: {typed_value}")

        async with await session.transaction().execute(
            query=query_print,
            parameters={"$a": typed_value},
            commit_tx=True,
        ) as results:
            async for result_set in results:
                print(f"rows: {result_set.rows!s}")

        print("=" * 50)
        print("Check typed parameters as ydb.TypedValue")

        typed_value = ydb.TypedValue(111, ydb.PrimitiveType.Int64)
        print(f"value: {typed_value}")

        async with await session.transaction().execute(
            query=query_print,
            parameters={"$a": typed_value},
            commit_tx=True,
        ) as results:
            async for result_set in results:
                print(f"rows: {result_set.rows!s}")

    await pool.retry_operation_async(callee)


if __name__ == "__main__":
    asyncio.run(main())
