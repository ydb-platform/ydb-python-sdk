import base64
import hashlib
import os
import re
from concurrent import futures
from urllib.parse import urlsplit

import ydb

FUNCTION_URL = os.environ["FUNCTION_URL"]
LOOKUP = "SELECT src FROM urls WHERE code = $code"
RETRIES = ydb.RetrySettings(max_retries=2, max_session_acquire_timeout=2, backoff_slot_duration=0.25)

# Reuse the driver and pool across invocations of this function instance.
driver_config = ydb.DriverConfig(
    endpoint=os.environ["YDB_ENDPOINT"],
    database=os.environ["YDB_DATABASE"],
    credentials=ydb.credentials_from_env_variables(),
    disable_discovery=True,
)
driver = ydb.Driver(driver_config)
pool = ydb.QuerySessionPool(driver)


def wait_for_result(operation):
    # Reserve 5 seconds for driver readiness and 5 for overhead in a 30-second invocation.
    try:
        return operation.result(timeout=20)
    except futures.TimeoutError:
        operation.cancel()  # Prevent queued work from starting after the response.
        raise


def parse_url(event):
    src = event.get("body")
    if not isinstance(src, str):
        return None
    try:
        if event.get("isBase64Encoded"):
            src = base64.b64decode(src, validate=True).decode("utf-8")
        # Check before parsing because urlsplit strips some control characters.
        if not src.isprintable() or " " in src or "\\" in src:
            return None
        url = urlsplit(src)
        if url.scheme not in ("http", "https") or not url.hostname:
            return None
        # urlsplit checks bracketed IPv6 literals but accepts forbidden characters in domain names.
        if not re.fullmatch(rb"[A-Za-z0-9._:-]+", url.hostname.encode("idna")):
            return None
        _ = url.port  # Accessing the port validates its syntax and range.
    except ValueError:
        return None
    return src


def shorten(event):
    src = parse_url(event)
    if not src:
        return {"statusCode": 400, "body": "Expected an absolute HTTP or HTTPS URL"}

    code = hashlib.sha256(src.encode("utf-8")).hexdigest()[:32]

    def store(session):
        # Read and insert in one serializable transaction. Never replace a different URL.
        settings = ydb.BaseRequestSettings().with_timeout(2)
        with session.transaction() as tx:
            results = list(tx.execute(LOOKUP, {"$code": code}, settings=settings))
            if results[0].rows:
                tx.commit(settings=settings)
                return results[0].rows[0].src == src
            insert = "INSERT INTO urls (code, src) VALUES ($code, $src)"
            list(tx.execute(insert, {"$code": code, "$src": src}, commit_tx=True, settings=settings))
            return True

    driver.wait(timeout=5, fail_fast=True)
    if not wait_for_result(pool.retry_operation_async(store, retry_settings=RETRIES)):
        return {"statusCode": 409, "body": "Short code already in use"}
    return {"statusCode": 200, "body": f"{FUNCTION_URL}?code={code}"}


def redirect(event):
    params = event.get("queryStringParameters")
    code = params.get("code") if isinstance(params, dict) else None
    if not isinstance(code, str) or not re.fullmatch("[0-9a-f]{32}", code):
        return {"statusCode": 400, "body": "Invalid short code"}

    driver.wait(timeout=5, fail_fast=True)
    operation = pool.execute_with_retries_async(
        LOOKUP, {"$code": code}, retry_settings=RETRIES, settings=ydb.BaseRequestSettings().with_timeout(2)
    )
    rows = wait_for_result(operation)[0].rows
    if not rows:
        return {"statusCode": 404, "body": "Short code not found"}
    return {"statusCode": 303, "headers": {"Location": rows[0].src}, "body": ""}


def handler(event, context):
    method = event.get("httpMethod")
    try:
        if method == "POST":
            return shorten(event)
        if method == "GET":
            return redirect(event)
        return {"statusCode": 405, "headers": {"Allow": "GET, POST"}, "body": "Method not allowed"}
    except (ydb.Error, futures.TimeoutError):
        return {"statusCode": 503, "body": "Database unavailable"}
