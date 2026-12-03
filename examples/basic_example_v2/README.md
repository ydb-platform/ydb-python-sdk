# YDB Python SDK Example: basic_example_v2

Example code demonstrating the basic YDB Python SDK operations.
Example is awailable in two modes:
1. `sync` - synchronous implementation;
1. `async` - asynchronous implementation using asyncio.

To specify mode, use argument `-m async` or `--mode async`.

See the top-level [README.md](../README.md) file for instructions on running this example.

To receive topology changes as soon as the server reports them, pass
`discovery_long_polling=True` to `ydb.Driver` or `ydb.aio.Driver`:

```python
with ydb.Driver(endpoint=endpoint, database=database, discovery_long_polling=True) as driver:
    driver.wait(timeout=10)
```

The driver uses periodic discovery while the server does not offer long polling.
