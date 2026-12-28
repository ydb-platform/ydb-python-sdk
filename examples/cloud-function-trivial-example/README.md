# URL shortener with YDB and Yandex Cloud Functions

Send an absolute HTTP or HTTPS URL in a POST request. The function stores the URL in YDB and returns a link to the same function with a `?code=` parameter. A GET request to that link returns a `303 See Other` redirect.

Keep this example private. Anyone who can invoke it can create redirects to arbitrary sites. Before making a service public, restrict who can create links, limit request rates and validate destinations against an allowlist. Avoid storing secrets in URLs. The codes are deterministic and provide no access control.

## Set up YDB

Create a YDB Serverless database and run this query once in its SQL editor.

```sql
CREATE TABLE urls (
    code Utf8,
    src Utf8,
    PRIMARY KEY (code)
);
```

Create a service account for the function with permission to read and write this table. For a dedicated demo database, the [`ydb.editor` role](https://yandex.cloud/en/docs/ydb/security/) on the database is sufficient. It also grants schema management permissions.

## Deploy the function

1. In the Yandex Cloud console, create a private function in Cloud Functions. Copy its HTTPS invocation URL.
2. From this directory, run `zip function.zip index.py requirements.txt`. Both files must be at the archive root.
3. [Create a function version](https://yandex.cloud/en/docs/functions/operations/function/version-manage) with the Python 3.12 runtime, the ZIP archive, entry point `index.handler` and the service account from the previous step. Allow at least 30 seconds for execution.
4. Set the following environment variables before saving the version. The SDK uses the service account through the metadata service and reuses a driver and query session pool across invocations.

| Variable | Value |
| --- | --- |
| `YDB_ENDPOINT` | Database endpoint including `grpcs://` and port, without the database path |
| `YDB_DATABASE` | Full database path starting with `/` |
| `YDB_METADATA_CREDENTIALS` | `1` |
| `FUNCTION_URL` | `https://functions.yandexcloud.net/<function_id>` without query parameters or a fragment |

## Try it

Grant the caller [`functions.functionInvoker`](https://yandex.cloud/en/docs/functions/security/) on this function. Set `FUNCTION_URL` in your shell to the same URL as above and obtain an [IAM token](https://yandex.cloud/en/docs/functions/operations/function/auth) using the configured Yandex Cloud CLI.

```sh
IAM_TOKEN=$(yc iam create-token)
SHORT_URL=$(curl -fsS -H "Authorization: Bearer $IAM_TOKEN" \
    -H 'Content-Type: text/plain' \
    --data-binary 'https://example.org/a?x=1&y=two#part' "$FUNCTION_URL")
echo "$SHORT_URL"

curl -i -H "Authorization: Bearer $IAM_TOKEN" "$SHORT_URL"
```

The first request returns `200` with a link ending in `?code=3b007a584d93bf759d51f0eee487398b`. The second prints the redirect headers, including `Location: https://example.org/a?x=1&y=two#part`. Both calls require authentication because the function is private.

The code is the first 16 bytes of the SHA-256 digest of the UTF-8 URL, in hexadecimal. Repeating the same POST returns the same link. If the code already belongs to a different URL, the function returns `409` and keeps the original mapping.

Malformed URLs or codes return `400`. To check the `404` response on a fresh table, replace the code with 32 zeros. Other methods return `405`, and database errors return `503`.

The handler waits up to 5 seconds for the driver and up to 20 seconds for the database operation, including at most two retries. Session acquisition and individual queries each have a 2-second timeout. A timed-out POST may still commit if work has already started. You can safely retry it with the same URL.
