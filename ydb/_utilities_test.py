import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import ydb
from ydb._utilities import check_module_exists, get_first_message_with_timeout, x_ydb_sdk_build_info_header

from .ydb_version import VERSION


@pytest.mark.parametrize(
    "path,result",
    [("sys", True), ("ydb", True), ("ydb.some.module.unexisted.test", False)],
)
def test_check_module_exists(path, result):
    assert check_module_exists(path) == result


def test_x_ydb_sdk_build_info_header():
    assert x_ydb_sdk_build_info_header(()) == ("x-ydb-sdk-build-info", "ydb-python-sdk/" + VERSION)
    assert x_ydb_sdk_build_info_header(("lib1/0.1.0",)) == (
        "x-ydb-sdk-build-info",
        "ydb-python-sdk/" + VERSION + ";lib1/0.1.0",
    )
    assert x_ydb_sdk_build_info_header(("lib1/0.1.0", "lib2/0.2.0")) == (
        "x-ydb-sdk-build-info",
        "ydb-python-sdk/" + VERSION + ";lib1/0.1.0;lib2/0.2.0",
    )


def test_get_first_message_with_timeout_returns_first_message():
    assert get_first_message_with_timeout(iter(["first", "second"]), timeout=5) == "first"


def test_get_first_message_with_timeout_reraises_stream_error():
    error = ydb.issues.Unavailable("Socket closed")

    def stream():
        raise error
        yield

    with pytest.raises(ydb.issues.Unavailable) as exc_info:
        get_first_message_with_timeout(stream(), timeout=5)
    assert exc_info.value is error


def test_convert_floats_to_embedding_bytes_encodes_float32_values():
    assert ydb.convert_floats_to_embedding_bytes([1, -2, 0.5]) == bytes.fromhex("0000803f000000c00000003f01")


def test_convert_floats_to_embedding_bytes_converts_integers_to_float32():
    assert ydb.convert_floats_to_embedding_bytes([16777217, -2]) == bytes.fromhex("0000804b000000c001")


def test_convert_floats_to_embedding_bytes_converts_float64_to_float32():
    assert ydb.convert_floats_to_embedding_bytes([1.00000001]) == bytes.fromhex("0000803f01")


def test_convert_floats_to_embedding_bytes_rejects_empty_values():
    with pytest.raises(ValueError, match="embedding must not be empty"):
        ydb.convert_floats_to_embedding_bytes([])


def test_shutdown_cancels_pending_endpoint_probes(monkeypatch):
    executor = Mock()
    monkeypatch.setattr(ydb._utilities, "_TCP_RACE_EXECUTOR", executor)
    ydb._utilities._shutdown_executor()
    executor.shutdown.assert_called_once_with(wait=False, cancel_futures=True)


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionRefusedError])
def test_unreachable_endpoint_does_not_win_tcp_race(monkeypatch, failure):
    endpoint = SimpleNamespace(address="localhost", port=2135, ipv4_addrs=[], ipv6_addrs=[])
    connect = Mock(side_effect=failure)
    monkeypatch.setattr(ydb._utilities.socket, "create_connection", connect)
    assert ydb._utilities._check_fastest_endpoint([endpoint]) is None
    connect.assert_called_once()
    assert connect.call_args.args == (("localhost", 2135),)


def test_iam_is_available_from_ydb_package():
    assert ydb.iam.ServiceAccountCredentials is not None


def test_iam_is_loaded_lazily():
    code = (
        "import sys, ydb; "
        "print('iam' in dir(ydb)); "
        "print(hasattr(ydb, 'importlib')); "
        "print('ydb.iam' in sys.modules); "
        "ydb.iam; "
        "print('ydb.iam' in sys.modules)"
    )
    output = subprocess.check_output([sys.executable, "-c", code], text=True)

    assert output.splitlines() == ["True", "False", "False", "True"]


@pytest.fixture(scope="module")
def built_distributions(tmp_path_factory):
    dist_dir = tmp_path_factory.mktemp("dist")
    subprocess.run(
        [sys.executable, "-m", "build", "--outdir", str(dist_dir)],
        cwd=Path(__file__).resolve().parent.parent,
        check=True,
    )
    return dist_dir


def test_py_typed_is_in_wheel(built_distributions):
    wheel_path = next(built_distributions.glob("*.whl"))
    with zipfile.ZipFile(wheel_path) as wheel:
        assert "ydb/py.typed" in wheel.namelist()


def test_py_typed_is_in_sdist(built_distributions):
    sdist_path = next(built_distributions.glob("*.tar.gz"))
    with tarfile.open(sdist_path) as sdist:
        assert any(PurePosixPath(member.name).parts[-2:] == ("ydb", "py.typed") for member in sdist.getmembers())


@pytest.mark.parametrize(
    "status, exception",
    [
        (201, ydb.Error),
        (400, ydb.BadRequest),
        (403, ydb.Unauthenticated),
        (499, ydb.BadRequest),
        (500, ydb.Unavailable),
    ],
)
def test_token_exchange_status_errors(status, exception):
    from .oauth2_token_exchange.token_exchange import Oauth2TokenExchangeCredentialsBase

    credentials = Oauth2TokenExchangeCredentialsBase("https://example.org")
    credentials._process_response_status_code("ok", 200)
    with pytest.raises(exception, match="failed") as caught:
        credentials._process_response_status_code("failed", status)
    assert type(caught.value) is exception


@pytest.mark.parametrize(
    "content, error",
    [
        ("{", "Failed to parse json config"),
        ('{"subject-credentials": 1}', 'Key "subject-credentials" is expected to be a json map'),
        ('{"actor-credentials": {"type": "unknown"}}', 'unknown token source type: "unknown"'),
        ('{"scope": [""]}', 'Key "scope" is expected to be a single string or list of nonempty strings'),
        ('{"res": 1}', 'Key "res" is expected to be a single string or list of nonempty strings'),
        ('{"subject-credentials": {}}', 'Key "type" is expected to be a nonempty string'),
        (
            '{"subject-credentials": {"type":"JWT","alg":"RS256","private-key":"key","ttl":42}}',
            'Key "ttl" is expected to be a string',
        ),
        (
            '{"subject-credentials": {"type":"JWT","alg":"RS256","private-key":"key","ttl":"-1s"}}',
            "-1: negative duration is not allowed",
        ),
        ('{"grant-type": 42}', 'Key "grant-type" is expected to be a string'),
    ],
)
def test_token_exchange_config_reports_invalid_field(content, error):
    from .oauth2_token_exchange.token_exchange import Oauth2TokenExchangeCredentialsBase

    with pytest.raises(Exception, match=error):
        Oauth2TokenExchangeCredentialsBase.from_content(content)


@pytest.mark.parametrize("ok", [True, False])
async def test_async_metadata_response_closes_session_on_success_and_error(ok):
    from unittest.mock import AsyncMock, MagicMock, patch

    from .aio import iam

    with patch("ydb.aio.credentials.AtMostOneExecution.submit"):
        credentials = iam.MetadataUrlCredentials("http://localhost/metadata")

    with patch.object(iam.aiohttp, "ClientSession") as factory:
        session = factory.return_value.__aenter__.return_value
        session.get = MagicMock()
        request = session.get.return_value
        response = request.__aenter__.return_value
        response.raise_for_status = Mock()
        response.ok = ok
        response.json = AsyncMock(return_value={"expires_in": 60})
        response.text = AsyncMock(return_value="unavailable")
        if ok:
            assert await credentials._make_token_request() == {"expires_in": 60}
            response.json.assert_awaited_once_with(content_type=None)
        else:
            response.raise_for_status.side_effect = RuntimeError("unavailable")
            with pytest.raises(RuntimeError, match="unavailable"):
                await credentials._make_token_request()
            response.json.assert_not_awaited()
        request.__aexit__.assert_awaited_once()
        factory.return_value.__aexit__.assert_awaited_once()


@pytest.mark.parametrize(
    "settings_type",
    [
        ydb.ExportToYTSettings,
        ydb.ExportToS3Settings,
        ydb.ImportFromS3Settings,
        ydb.ExplainYqlScriptSettings,
        ydb.ExecDataQuerySettings,
        ydb.ModifyPermissionsSettings,
    ],
)
def test_request_settings_initialize_independent_headers(settings_type):
    settings = settings_type().with_header("client", "one")
    assert settings.headers == [("client", "one")]
    assert settings_type().headers == []


@pytest.mark.parametrize(
    "operation_type", [ydb.ExportToYTOperation, ydb.ExportToS3Operation, ydb.ImportFromS3Operation]
)
def test_transfer_operation_preserves_server_id_and_initial_progress(operation_type):
    from ._apis import ydb_operation

    response = ydb_operation.GetOperationResponse()
    response.operation.id = "transfer-42"
    response.operation.status = ydb.StatusCode.SUCCESS
    operation = operation_type(None, response, None)
    assert operation.id == "transfer-42"
    assert operation.progress.name == "UNSPECIFIED"
    assert repr(operation) == f"{operation_type.__name__}<id: transfer-42, progress: UNSPECIFIED>"


def test_duplicate_node_labels_use_last_value():
    from .draft.dynamic_config import _wrap_node_labels

    response = SimpleNamespace(labels=[SimpleNamespace(label="zone", value=label) for label in ("one", "two")])
    assert _wrap_node_labels(response).labels == {"zone": "two"}


def test_default_credentials_returns_supplied_instance_and_traces_prepared():
    from unittest.mock import MagicMock

    from .driver import default_credentials

    credentials = ydb.AnonymousCredentials()
    tracer = MagicMock()
    assert default_credentials(credentials, tracer) is credentials
    tracer.trace.assert_called_once_with("Driver.default_credentials")
    tracer.trace.return_value.__enter__.return_value.trace.assert_called_once_with({"credentials.prepared": True})


@pytest.mark.parametrize("asynchronous", [False, True])
def test_passport_credentials_forward_channel_parameters_and_token(asynchronous):
    from unittest.mock import patch

    import grpc

    from .aio import iam as aio_iam
    from .iam import auth

    api = aio_iam if asynchronous else auth
    transport = grpc.aio if asynchronous else grpc
    credentials = api.YandexPassportOAuthIamCredentials(
        "passport-token", iam_endpoint="iam.example.org:443", iam_channel_credentials={"root_certificates": b"ca"}
    )
    with patch.object(grpc, "ssl_channel_credentials") as ssl, patch.object(transport, "secure_channel") as connect:
        assert credentials._channel_factory() is connect.return_value
    ssl.assert_called_once_with(root_certificates=b"ca")
    connect.assert_called_once_with("iam.example.org:443", ssl.return_value)
    assert credentials._get_token_request().yandex_passport_oauth_token == "passport-token"


def test_jwt_token_source_reads_key_from_file(tmp_path):
    from unittest.mock import patch

    from .oauth2_token_exchange import JwtTokenSource

    key_file = tmp_path / "key.pem"
    key_file.write_text("test key material\n", encoding="utf-8")
    source = JwtTokenSource("RS256", private_key_file=str(key_file))
    with patch("jwt.encode", return_value="encoded") as encode:
        assert source.token().token == "encoded"
    assert encode.call_args.kwargs["key"] == "test key material\n"
    assert encode.call_args.kwargs["algorithm"] == "RS256"


def test_semaphore_release_after_close_does_not_repeat_rpc():
    from unittest.mock import AsyncMock

    from .coordination.semaphore import CoordinationSemaphore

    session = Mock()
    release = AsyncMock()
    session._async_session.semaphore.return_value.release = release
    semaphore = CoordinationSemaphore(session, "lock")
    semaphore.close(timeout=5)
    assert semaphore.release() is None
    with pytest.raises(ydb.Error, match="CoordinationSemaphore lock already closed"):
        semaphore.acquire()
    release.assert_awaited_once_with()


@pytest.fixture
def uncached_grpc_common(monkeypatch):
    # The dispatcher replaces both module entries with aliases on first import.
    import ydb._grpc

    monkeypatch.delattr(ydb._grpc, "common")
    monkeypatch.delitem(sys.modules, "ydb._grpc.common")
    monkeypatch.delitem(sys.modules, "ydb._grpc.common.protos")


@pytest.mark.usefixtures("uncached_grpc_common")
@pytest.mark.parametrize("version, package", [("3.20.3", "v3"), ("4.0", "v4"), ("5.0", "v5"), ("6.0", "v6")])
def test_grpc_and_protos_use_matching_protobuf_package(monkeypatch, version, package):
    from importlib import import_module

    import google.protobuf

    monkeypatch.setattr(google.protobuf, "__version__", version)
    grpc = import_module("ydb._grpc.common")
    protos = import_module("ydb._grpc.common.protos")

    assert grpc is import_module(f"ydb._grpc.{package}")
    assert protos is import_module(f"ydb._grpc.{package}.protos")
    assert grpc.protos is protos


@pytest.mark.usefixtures("uncached_grpc_common")
@pytest.mark.parametrize("package", ["contrib.ydb.public.api", "ydb.public.api"])
def test_external_grpc_package_takes_precedence_over_bundled_stubs(monkeypatch, package):
    from importlib import import_module
    from importlib.machinery import ModuleSpec
    from importlib.util import module_from_spec

    for name in (package, f"{package}.grpc", f"{package}.protos"):
        module = module_from_spec(ModuleSpec(name, loader=None, is_package=True))
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules[package].protos = sys.modules[f"{package}.protos"]

    assert import_module("ydb._grpc.common") is sys.modules[f"{package}.grpc"]
    assert import_module("ydb._grpc.common.protos") is sys.modules[f"{package}.protos"]


def test_iam_credentials_explain_missing_optional_dependency(monkeypatch):
    from importlib import import_module

    import ydb.iam

    monkeypatch.delattr(ydb.iam, "auth")
    monkeypatch.delitem(sys.modules, "ydb.iam.auth")
    monkeypatch.setitem(sys.modules, "yandex.cloud.iam.v1", None)
    auth = import_module("ydb.iam.auth")

    with pytest.raises(AssertionError, match=r"ydb\[yc\]"):
        auth.YandexPassportOAuthIamCredentials("token")


def test_failed_credential_refresh_allows_resubmission():
    from .credentials import AtMostOneExecution

    executor = AtMostOneExecution()
    failure = Mock(side_effect=RuntimeError("refresh failed"))
    retry = Mock()
    with executor._tp:
        executor.submit(failure)
        # A barrier on the single worker ensures the failed callback has finished.
        executor._tp.submit(lambda: None).result(timeout=5)
        executor.submit(retry)

    failure.assert_called_once_with()
    retry.assert_called_once_with()


async def test_failed_async_credential_refresh_allows_resubmission():
    import asyncio

    from .aio.credentials import AtMostOneExecution

    executor = AtMostOneExecution()
    started = asyncio.Event()
    retried = asyncio.Event()

    async def fail():
        started.set()
        raise RuntimeError("refresh failed")

    async def retry():
        retried.set()

    executor.submit(fail)
    await asyncio.wait_for(started.wait(), timeout=5)
    executor.submit(retry)
    await asyncio.wait_for(retried.wait(), timeout=5)


def test_semaphore_cleanup_preserves_body_error():
    from unittest.mock import AsyncMock

    from .coordination.semaphore import CoordinationSemaphore

    session = Mock()
    lock = session._async_session.semaphore.return_value
    lock.acquire = AsyncMock()
    lock.release = AsyncMock(side_effect=ydb.ConnectionLost("release failed"))
    with pytest.raises(ValueError, match="body failed"), CoordinationSemaphore(session, "lock"):
        raise ValueError("body failed")
    lock.release.assert_awaited_once_with()


async def test_async_semaphore_cleanup_preserves_body_error():
    from unittest.mock import AsyncMock

    from .aio.coordination.semaphore import CoordinationSemaphore

    session = Mock()
    session.next_req_id = AsyncMock(return_value=7)
    send = session._reconnector.send_and_wait = AsyncMock(side_effect=ydb.ConnectionLost("release failed"))
    semaphore = CoordinationSemaphore(session, "lock", 1)
    semaphore.acquire = AsyncMock()

    with pytest.raises(ValueError, match="body failed"):
        async with semaphore:
            raise ValueError("body failed")

    send.assert_awaited_once()
    request = send.await_args.args[0]
    assert request.name == "lock"
    assert request.req_id == 7


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"token_type": "Basic"}, "unsupported token type: Basic"),
        ({"expires_in": 0}, "incorrect expiration time: 0"),
        ({"scope": "write"}, 'different scope. Expected: "read", but got: "write"'),
    ],
)
def test_token_exchange_rejects_invalid_response(overrides, reason):
    from .oauth2_token_exchange.token_exchange import Oauth2TokenExchangeCredentialsBase

    credentials = Oauth2TokenExchangeCredentialsBase("https://example.org", scope="read")
    response = {"token_type": "Bearer", "expires_in": 10, "access_token": "value", **overrides}
    with pytest.raises(Exception, match="Oauth2 token exchange") as error:
        credentials._process_response_json(response)
    assert str(error.value) == f"Oauth2 token exchange: {reason}"


def test_load_root_certificate_accepts_bytes_path_and_environment(tmp_path, monkeypatch):
    from .auth_helpers import load_ydb_root_certificate

    path = tmp_path / "ca.pem"
    monkeypatch.setenv("YDB_SSL_ROOT_CERTIFICATES_FILE", str(path))
    assert load_ydb_root_certificate() is None
    path.write_bytes(b"test certificate")
    assert load_ydb_root_certificate() == b"test certificate"
    assert load_ydb_root_certificate(bytes(path)) == b"test certificate"


def test_operation_commands_forward_the_server_id():
    from ._apis import ydb_operation
    from .operation import Operation

    response = ydb_operation.GetOperationResponse()
    response.operation.id = "op-42"
    response.operation.status = ydb.StatusCode.SUCCESS
    driver = Mock()
    operation = Operation(None, response, driver)
    assert str(operation) == "<Operation op-42>"
    operation.get()
    operation.cancel()
    operation.forget()
    requests = [call.args[0] for call in driver.call_args_list]
    assert requests == [
        ydb_operation.GetOperationRequest(id="op-42"),
        ydb_operation.CancelOperationRequest(id="op-42"),
        ydb_operation.ForgetOperationRequest(id="op-42"),
    ]


def test_transfer_clients_poll_the_requested_operation():
    from ._apis import ydb_operation
    from .export import ExportClient
    from .import_client import ImportClient

    driver = Mock()
    ExportClient(driver).get_export_to_s3_operation("export")
    ImportClient(driver).get_import_from_s3_operation("import")
    assert [call.args[0] for call in driver.call_args_list] == [
        ydb_operation.GetOperationRequest(id="export"),
        ydb_operation.GetOperationRequest(id="import"),
    ]


def test_dynamic_config_request_is_empty():
    from .draft.dynamic_config import DynamicConfigClient

    driver = Mock()
    DynamicConfigClient(driver).get_config()
    request = driver.call_args.args[0]
    assert request.DESCRIPTOR.name == "GetConfigRequest"
    assert not request.ListFields()


@pytest.mark.parametrize("action", ["create", "acquire", "update"])
async def test_semaphore_reports_failed_action_and_status(action):
    from unittest.mock import AsyncMock

    from .aio.coordination.semaphore import CoordinationSemaphore

    session = Mock()
    session.next_req_id = AsyncMock(return_value=7)
    statuses = [ydb.StatusCode.BAD_REQUEST]
    if action == "acquire":
        statuses.insert(0, ydb.StatusCode.ALREADY_EXISTS)
    session._reconnector.send_and_wait = AsyncMock(side_effect=[SimpleNamespace(status=s) for s in statuses])
    semaphore = CoordinationSemaphore(session, "lock", 1)
    with pytest.raises(ydb.Error, match=f"Failed to {action} lock lock: {ydb.StatusCode.BAD_REQUEST}"):
        if action == "update":
            await semaphore.update(b"data")
        else:
            await semaphore.acquire()


def test_endpoint_options_prefer_ipv6_and_share_the_address():
    from .resolver import EndpointInfo, ydb_discovery_pb2

    info = EndpointInfo(
        ydb_discovery_pb2.EndpointInfo(address="localhost", port=2135, ip_v6=["::1"], ip_v4=["127.0.0.1"])
    )
    endpoints = list(info.endpoints_with_options())
    assert [endpoint for endpoint, _ in endpoints] == ["ipv6:[::1]:2135", "ipv4:127.0.0.1:2135"]
    assert all(options.address == "localhost" for _, options in endpoints)


def test_tcp_race_probes_one_endpoint_per_location_when_over_capacity(monkeypatch):
    endpoints = [
        SimpleNamespace(address=name, location=zone, port=2135, ipv4_addrs=[], ipv6_addrs=[])
        for name, zone in [("a", "east"), ("b", "east"), ("c", "west")]
    ]
    connect = Mock(side_effect=ConnectionRefusedError)
    monkeypatch.setattr(ydb._utilities, "_TCP_RACE_MAX_WORKERS", 2)
    monkeypatch.setattr(ydb._utilities.socket, "create_connection", connect)
    assert ydb._utilities._check_fastest_endpoint(endpoints) is None
    hosts = {call.args[0][0] for call in connect.call_args_list}
    assert hosts in ({"a", "c"}, {"b", "c"})


def test_rpc_diagnostics_include_method_request_and_endpoint():
    from .connection import _RpcState

    state = _RpcState(Mock(), "GetOperation", "localhost:2135", None)
    assert str(state) == f"RpcState(GetOperation, {state.request_id}, localhost:2135)"


def test_unknown_server_status_preserves_code():
    from . import issues

    response = SimpleNamespace(status=999999, issues=[])
    with pytest.raises(issues.GenericError, match="Unknown status code: 999999"):
        issues._process_response(response)


def test_optional_credentials_report_missing_libraries(monkeypatch):
    from importlib import import_module

    import ydb.aio.iam
    import ydb.oauth2_token_exchange.token_source

    monkeypatch.setitem(sys.modules, "aiohttp", None)
    monkeypatch.setitem(sys.modules, "jwt", None)
    monkeypatch.delattr(ydb.aio, "iam")
    monkeypatch.delattr(ydb.oauth2_token_exchange, "token_source")
    monkeypatch.delitem(sys.modules, "ydb.aio.iam")
    monkeypatch.delitem(sys.modules, "ydb.oauth2_token_exchange.token_source")

    iam = import_module("ydb.aio.iam")
    sources = import_module("ydb.oauth2_token_exchange.token_source")
    with pytest.raises(AssertionError, match="Install aiohttp"):
        iam.MetadataUrlCredentials()
    with pytest.raises(AssertionError, match="Install pyjwt"):
        sources.JwtTokenSource("RS256", private_key="key")


def test_dynamic_config_accepts_alternate_proto_layout(monkeypatch):
    from importlib import import_module

    from . import draft
    from .draft import _apis

    alternate = SimpleNamespace(ydb_dynamic_config_pb2=_apis.ydb_dynamic_config)
    monkeypatch.setitem(sys.modules, "ydb._grpc.common.draft.protos", None)
    monkeypatch.setitem(sys.modules, "ydb._grpc.common.protos.draft", alternate)
    monkeypatch.delattr(draft, "_apis")
    monkeypatch.delitem(sys.modules, "ydb.draft._apis")
    api = import_module("ydb.draft._apis")
    assert api.ydb_dynamic_config is alternate.ydb_dynamic_config_pb2
    assert api.DynamicConfigService.Stub is _apis.DynamicConfigService.Stub
