import shutil
import subprocess
import time
import uuid
import os
from pathlib import Path
from typing import Dict, Iterator, List

import pytest

from pynsd.client import Client
from pynsd.exception import NSDCommandError, NSDConnectionError, NSDError


pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPO_ROOT / "docker-compose.integration.yml"
RUNTIME_DIR = REPO_ROOT / ".integration-runtime"
RUNTIME_CERTS_DIR = RUNTIME_DIR / "certs"
RUNTIME_DYNAMIC_ZONE_DIR = RUNTIME_DIR / "zones" / "dynamic"
CONTROL_PORT = int(os.environ.get("PYNSD_TEST_CONTROL_PORT", "8952"))


def _compose_cmd(*args: str) -> List[str]:
    return ["docker", "compose", "-f", str(COMPOSE_FILE), *args]


def _nsd_control(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    command = _compose_cmd("exec", "-T", "nsd", "nsd-control", "-c", "/etc/nsd/nsd.conf", *args)
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    if check and completed.returncode != 0:
        raise AssertionError(
            f"nsd-control command failed: {' '.join(args)}\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
    return completed


def _parse_kv_colon_output(raw: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def _parse_zonestatus_output(raw: str) -> Dict[str, Dict[str, str]]:
    zones: Dict[str, Dict[str, str]] = {}
    current_zone = ""

    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped == "ok":
            continue
        if stripped.startswith("zone:"):
            _, zone_name = stripped.split(":", 1)
            current_zone = zone_name.strip()
            zones[current_zone] = {}
            continue
        if ":" not in stripped and "=" not in stripped and not stripped.startswith("["):
            current_zone = stripped
            zones[current_zone] = {}
            continue

        if current_zone and ":" in stripped:
            key, value = stripped.split(":", 1)
            zones[current_zone][key.strip()] = value.strip()

    return zones


def _write_dynamic_zone_file(zone_name: str) -> Path:
    RUNTIME_DYNAMIC_ZONE_DIR.mkdir(parents=True, exist_ok=True)
    zone_path = RUNTIME_DYNAMIC_ZONE_DIR / f"{zone_name}.zone"
    zone_content = f"""$ORIGIN {zone_name}.
$TTL 3600
@ IN SOA ns1.{zone_name}. hostmaster.{zone_name}. (
  2026032701
  3600
  600
  1209600
  3600
)
@ IN NS ns1.{zone_name}.
ns1 IN A 192.0.2.100
www IN A 192.0.2.101
"""
    zone_path.write_text(zone_content, encoding="ascii")
    return zone_path


def _make_client(**overrides) -> Client:
    params: Dict[str, object] = {
        "client_cert": RUNTIME_CERTS_DIR / "nsd_control.pem",
        "client_key": RUNTIME_CERTS_DIR / "nsd_control.key",
        "server_cert": RUNTIME_CERTS_DIR / "nsd_server.pem",
        "host": "127.0.0.1",
        "port": CONTROL_PORT,
        "ssl_verify": False,
        "timeout": 10,
    }
    params.update(overrides)
    return Client(**params)  # type: ignore[arg-type]


def _client_roundtrip() -> str:
    """Attempt a real status roundtrip, returning '' on success or the error."""
    client = None
    try:
        client = _make_client()
        result = client.status()
        if result.success:
            return ""
        return f"status command not successful: {result.msg}"
    except Exception as e:  # noqa: BLE001 - readiness collects any failure reason
        return f"{type(e).__name__}: {e}"
    finally:
        if client is not None:
            client.close()


def _compose_service_present() -> bool:
    try:
        ps = subprocess.run(
            _compose_cmd("ps", "-q", "nsd"),
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise RuntimeError(
            "docker is not available - the integration tests need the NSD "
            "container stack (see docker-compose.integration.yml)"
        ) from None
    return bool(ps.stdout.strip())


def _wait_until_nsd_ready(timeout_seconds: int = 60) -> None:
    """Wait until a real pynsd client roundtrip against the container succeeds.

    Probing with the actual client (rather than nsd-control inside the
    container) covers everything the tests need: the port is up, the TLS
    material has been generated, and the host-side cert files are readable.
    """
    if not _compose_service_present():
        raise RuntimeError(
            "the NSD integration container is not running - start it with "
            "'make local-test' or: docker compose -f docker-compose.integration.yml up -d --build"
        )

    deadline = time.time() + timeout_seconds
    last_error = "no probe attempted"

    while time.time() < deadline:
        error = _client_roundtrip()
        if not error:
            return
        last_error = error
        time.sleep(0.5)

    raise TimeoutError(f"NSD did not become ready within {timeout_seconds}s (last error: {last_error})")


def _cleanup_dynamic_zone(zone_name: str) -> None:
    _nsd_control("delzone", zone_name, check=False)
    zone_path = RUNTIME_DYNAMIC_ZONE_DIR / f"{zone_name}.zone"
    if zone_path.exists():
        zone_path.unlink()


@pytest.fixture(scope="session", autouse=True)
def _integration_readiness() -> Iterator[None]:
    _wait_until_nsd_ready()
    yield


@pytest.fixture
def nsd_client() -> Iterator[Client]:
    client = _make_client()
    try:
        yield client
    finally:
        client.close()


def test_status_returns_real_server_data(nsd_client: Client) -> None:
    result = nsd_client.status()

    assert result.success is True
    assert isinstance(result.data, dict)
    assert "version" in result.data

    raw_status = _nsd_control("status").stdout
    parsed_raw = _parse_kv_colon_output(raw_status)

    assert result.data["version"] == parsed_raw.get("version")
    if "verbosity" in result.data and "verbosity" in parsed_raw:
        assert result.data["verbosity"] == parsed_raw["verbosity"]


def test_serverpid_returns_integer_and_matches_nsd(nsd_client: Client) -> None:
    result = nsd_client.serverpid()

    assert result.success is True
    assert isinstance(result.data, dict)
    assert isinstance(result.data["pid"], int)

    raw_pid_output = _nsd_control("serverpid").stdout.strip().splitlines()[0]
    assert result.data["pid"] == int(raw_pid_output)


def test_zonestatus_for_static_zone(nsd_client: Client) -> None:
    zone_name = "example.com"
    result = nsd_client.zonestatus(zone_name)

    assert result.success is True
    assert isinstance(result.data, dict)
    assert zone_name in result.data

    raw_zone = _parse_zonestatus_output(_nsd_control("zonestatus", zone_name).stdout)
    assert zone_name in raw_zone

    parsed_zone_data = result.data[zone_name]
    raw_zone_data = raw_zone[zone_name]
    shared_keys = set(parsed_zone_data).intersection(raw_zone_data)

    assert shared_keys
    for key in shared_keys:
        assert parsed_zone_data[key] == raw_zone_data[key]


def test_addzone_then_confirm_with_zonestatus(nsd_client: Client) -> None:
    zone_name = f"ci-{uuid.uuid4().hex}.example"

    try:
        _write_dynamic_zone_file(zone_name)

        add_result = nsd_client.addzone(zone_name, "dynamic-primary")
        assert add_result.success is True

        zone_result = nsd_client.zonestatus(zone_name)
        assert zone_result.success is True
        assert isinstance(zone_result.data, dict)
        assert zone_name in zone_result.data

        raw_zone = _parse_zonestatus_output(_nsd_control("zonestatus", zone_name).stdout)
        assert zone_name in raw_zone

        parsed_zone_data = zone_result.data[zone_name]
        raw_zone_data = raw_zone[zone_name]
        shared_keys = set(parsed_zone_data).intersection(raw_zone_data)

        assert shared_keys
        for key in shared_keys:
            assert parsed_zone_data[key] == raw_zone_data[key]
    finally:
        _cleanup_dynamic_zone(zone_name)


def test_delzone_removes_dynamic_zone(nsd_client: Client) -> None:
    zone_name = f"ci-{uuid.uuid4().hex}.example"

    _write_dynamic_zone_file(zone_name)
    try:
        add_result = nsd_client.addzone(zone_name, "dynamic-primary")
        assert add_result.success is True

        del_result = nsd_client.delzone(zone_name)
        assert del_result.success is True

        after_delete = _nsd_control("zonestatus", zone_name, check=False)
        assert after_delete.returncode != 0 or zone_name not in after_delete.stdout
    finally:
        _cleanup_dynamic_zone(zone_name)


def test_zonestatus_of_unknown_zone_raises_command_error(nsd_client: Client) -> None:
    # the server answers 'error zone ... not configured'; this must surface
    # as a command failure, not as parsed zone data
    with pytest.raises(NSDCommandError):
        nsd_client.zonestatus(f"absent-{uuid.uuid4().hex}.example")


def test_stats_returns_parsed_keys(nsd_client: Client) -> None:
    result = nsd_client.stats()

    assert result.success is True
    assert isinstance(result.data, dict)
    assert "time.elapsed" in result.data
    assert "num.queries" in result.data


def test_verbosity_query_and_set(nsd_client: Client) -> None:
    query = nsd_client.request("verbosity")
    assert query.success is True
    assert isinstance(query.data, dict)
    original_level = query.data["verbosity"]
    assert isinstance(original_level, int)

    try:
        assert nsd_client.request("verbosity", (original_level + 1,)).success is True
        changed = nsd_client.request("verbosity")
        assert isinstance(changed.data, dict)
        assert changed.data["verbosity"] == (original_level + 1) % 256
    finally:
        nsd_client.request("verbosity", (original_level,))


def test_print_cookie_secrets_returns_status_dict(nsd_client: Client) -> None:
    result = nsd_client.print_cookie_secrets()

    assert result.success is True
    assert isinstance(result.data, dict)
    for status, secret in result.data.items():
        assert status in ("active", "staging")
        int(secret, 16)  # hex secret


def test_addzones_delzones_bulk_roundtrip(nsd_client: Client) -> None:
    zone_names = [f"bulk-{uuid.uuid4().hex}.example" for _ in range(2)]

    try:
        for zone_name in zone_names:
            _write_dynamic_zone_file(zone_name)

        # each bulk input line is '<zone> <pattern>', like addzone's arguments
        input_lines = [f"{zone_name} dynamic-primary" for zone_name in zone_names]
        add_result = nsd_client.addzones(*input_lines)
        assert add_result.success is True
        assert isinstance(add_result.data, dict)
        assert add_result.data["zones"] == 2

        for zone_name in zone_names:
            status = _nsd_control("zonestatus", zone_name, check=False)
            assert status.returncode == 0 and zone_name in status.stdout

        del_result = nsd_client.delzones(*zone_names)
        assert del_result.success is True
        assert isinstance(del_result.data, dict)
        assert del_result.data["zones"] == 2

        for zone_name in zone_names:
            status = _nsd_control("zonestatus", zone_name, check=False)
            assert status.returncode != 0 or zone_name not in status.stdout
    finally:
        for zone_name in zone_names:
            _cleanup_dynamic_zone(zone_name)


# ---------------------------------------------------------------------------
# negative paths
# ---------------------------------------------------------------------------


def test_connection_refused_raises_connection_error(nsd_client: Client) -> None:
    client = _make_client(port=1, timeout=5)  # port 1: nothing listens there
    try:
        with pytest.raises(NSDConnectionError):
            client.status()
    finally:
        client.close()


def test_tls_verification_rejects_wrong_hostname(nsd_client: Client) -> None:
    # the integration certs are issued for CN=nsd with no localhost/IP SAN;
    # with verification enabled the handshake must fail even though the CA
    # itself is trusted - proving verification is actually enforced
    client = _make_client(ssl_verify=True)
    try:
        with pytest.raises(NSDError):
            client.status()
    finally:
        client.close()


def test_foreign_client_cert_rejected(nsd_client: Client, tmp_path: Path) -> None:
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl not available")
    key_path = tmp_path / "foreign.key"
    cert_path = tmp_path / "foreign.pem"
    subprocess.run(
        [
            openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_path), "-out", str(cert_path),
            "-days", "1", "-subj", "/CN=foreign",
        ],
        check=True,
        capture_output=True,
    )

    client = _make_client(client_cert=cert_path, client_key=key_path)
    try:
        with pytest.raises(NSDError):
            client.status()
    finally:
        client.close()


def test_delzone_absent_zone_raises(nsd_client: Client) -> None:
    # the server answers with a warning and no 'ok'; deleting something that
    # does not exist is a failed command, not a success
    with pytest.raises(NSDCommandError):
        nsd_client.delzone(f"absent-{uuid.uuid4().hex}.example")


# ---------------------------------------------------------------------------
# lifecycle and protocol behavior
# ---------------------------------------------------------------------------


def test_sequential_commands_reconnect_each_time(nsd_client: Client) -> None:
    # the control protocol is one-command-per-connection; consecutive commands
    # on the same client object must each transparently reconnect
    for _ in range(3):
        assert nsd_client.status().success is True
    assert nsd_client.serverpid().success is True
    assert nsd_client.stats_noreset().success is True


def test_zonestatus_all_zones(nsd_client: Client) -> None:
    zone_names = [f"multi-{uuid.uuid4().hex}.example" for _ in range(3)]

    try:
        for zone_name in zone_names:
            _write_dynamic_zone_file(zone_name)
            assert nsd_client.addzone(zone_name, "dynamic-primary").success is True

        result = nsd_client.zonestatus()
        assert result.success is True
        assert isinstance(result.data, dict)
        for zone_name in zone_names:
            assert zone_name in result.data, f"{zone_name} missing from zonestatus"
            # dynamically added zones report their pattern; the static config
            # zone has no pattern field in zonestatus output
            assert result.data[zone_name]["pattern"] == "dynamic-primary"
        # direct index: a missing static zone fails here with a clear KeyError
        assert "state" in result.data["example.com"]
    finally:
        for zone_name in zone_names:
            _cleanup_dynamic_zone(zone_name)


def test_addzone_existing_zone_still_success_with_note(nsd_client: Client) -> None:
    # adding a zone that already exists is not an error server-side: the
    # response contains an informational line plus 'ok'
    result = nsd_client.addzone("example.com", "dynamic-primary")
    assert result.success is True
    assert result.msg is not None
    assert any("already exists" in line for line in result.msg)


def test_changezone_roundtrip(nsd_client: Client) -> None:
    zone_name = f"change-{uuid.uuid4().hex}.example"

    try:
        _write_dynamic_zone_file(zone_name)
        assert nsd_client.addzone(zone_name, "dynamic-primary").success is True

        before = nsd_client.zonestatus(zone_name)
        assert isinstance(before.data, dict)
        assert before.data[zone_name]["pattern"] == "dynamic-primary"

        assert nsd_client.changezone(zone_name, "dynamic-secondary").success is True

        after = nsd_client.zonestatus(zone_name)
        assert isinstance(after.data, dict)
        assert after.data[zone_name]["pattern"] == "dynamic-secondary"
    finally:
        _cleanup_dynamic_zone(zone_name)


def test_tsig_lifecycle(nsd_client: Client) -> None:
    key_name = f"e2ekey-{uuid.uuid4().hex[:12]}"
    secret_v1 = "MWIxM2M0ZTVlN2E3YjljNTBhMTIzbmtlc2x5amsyNXM="
    secret_v2 = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

    try:
        assert nsd_client.request("add_tsig", (key_name, secret_v1)).success is True

        result = nsd_client.print_tsig(key_name)
        assert result.success is True
        assert isinstance(result.data, dict)
        assert result.data[key_name]["secret"] == secret_v1
        assert result.data[key_name]["algorithm"] == "hmac-sha256"

        assert nsd_client.request("update_tsig", (key_name, secret_v2)).success is True
        updated = nsd_client.print_tsig(key_name)
        assert isinstance(updated.data, dict)
        assert updated.data[key_name]["secret"] == secret_v2

        # print_tsig without arguments lists the key as well
        listing = nsd_client.print_tsig()
        assert isinstance(listing.data, dict)
        assert key_name in listing.data
    finally:
        nsd_client.request("del_tsig", (key_name,))


def test_cookie_secret_lifecycle(nsd_client: Client) -> None:
    # NSD >= 4.10 persists cookie secrets server-side and activates the first
    # secret added after a fresh start directly; older servers always stage
    # additions first. Saturating either behavior with a throwaway secret makes
    # the lifecycle below deterministic on every supported server version.
    # Secrets are unique per run because they persist across test runs.
    filler = uuid.uuid4().hex
    secret = uuid.uuid4().hex

    assert nsd_client.request("add_cookie_secret", (filler,)).success is True
    assert nsd_client.request("add_cookie_secret", (secret,)).success is True

    staging = nsd_client.print_cookie_secrets()
    assert isinstance(staging.data, dict)
    assert staging.data.get("staging") == secret

    assert nsd_client.request("activate_cookie_secret").success is True

    active = nsd_client.print_cookie_secrets()
    assert isinstance(active.data, dict)
    assert active.data.get("active") == secret

    # the previous active secret is now staging and can be dropped
    assert nsd_client.request("drop_cookie_secret").success is True
    final = nsd_client.print_cookie_secrets()
    assert isinstance(final.data, dict)
    assert final.data.get("active") == secret
    assert "staging" not in final.data


def test_harmless_commands_succeed(nsd_client: Client) -> None:
    # smoke coverage for the simple ok-commands that are safe to run live
    assert nsd_client.notify().success is True
    assert nsd_client.write().success is True
    assert nsd_client.log_reopen().success is True
    assert nsd_client.reload().success is True
