# YDB Python SDK Example: basic_example_v2

Example code demonstrating the basic YDB Python SDK operations.
Example is awailable in two modes:
1. `sync` - synchronous implementation;
1. `async` - asynchronous implementation using asyncio.

To specify mode, use argument `-m async` or `--mode async`.

See the top-level [README.md](../README.md) file for instructions on running this example.

Both drivers automatically use long polling when the discovery server returns a snapshot hash.
