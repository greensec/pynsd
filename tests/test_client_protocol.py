"""Unit tests for client protocol handling: validation, bulk input, error mapping."""
import socket
import ssl
import unittest
from unittest import mock

from pynsd.client import Client
from pynsd.exception import NSDConnectionError, NSDTimeoutError


def _make_client(bufsize=None) -> Client:
    with mock.patch.object(Client, "_validate_cert_files", return_value=None):
        return Client(client_cert="cert.pem", client_key="key.pem", bufsize=bufsize)


def _connected_client(bufsize=None) -> tuple:
    client = _make_client(bufsize=bufsize)
    sock = mock.Mock(spec=ssl.SSLSocket)
    client.sock = sock
    return client, sock


class TestControlCharValidation(unittest.TestCase):
    def test_newline_in_arg_rejected(self):
        client, sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("addzone", ("example.com\nstop",))

    def test_newline_in_command_rejected(self):
        client, sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("status\nstop")

    def test_carriage_return_rejected(self):
        client, sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("addzone", ("example.com\r",))

    def test_null_byte_rejected(self):
        client, sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("addzone", ("example.com\x00",))

    def test_eot_char_rejected(self):
        client, sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("addzones", ("example.com pattern\x04",))

    def test_nothing_written_on_rejection(self):
        client, sock = _connected_client()
        try:
            client.request("addzone", ("example.com\nstop",))
        except ValueError:
            pass
        sock.sendall.assert_not_called()


class TestBulkInputCommands(unittest.TestCase):
    def _capture_written(self, sock):
        written = []
        sock.sendall.side_effect = lambda data: written.append(data)
        sock.recv.side_effect = [b"added 0 zones\n", b""]
        return written

    def test_addzones_sends_lines_and_eot(self):
        client, sock = _connected_client()
        written = self._capture_written(sock)

        # server answers bulk input with per-line results and a summary
        sock.recv.side_effect = [b"added: example.com pat\nadded 1 zones\n", b""]
        client.request("addzones", ("example.com pat",))

        payload = b"".join(written)
        self.assertIn(b"NSDCT1 addzones\n", payload)
        self.assertIn(b"example.com pat\n", payload)
        self.assertTrue(payload.endswith(b"\x04\n"))

    def test_addzones_without_args_still_terminates(self):
        client, sock = _connected_client()
        written = self._capture_written(sock)

        client.request("addzones")

        payload = b"".join(written)
        # command line must not contain arguments, and EOT is always sent
        self.assertEqual(payload, b"NSDCT1 addzones\n\x04\n")

    def test_regular_command_args_stay_on_command_line(self):
        client, sock = _connected_client()
        written = self._capture_written(sock)
        sock.recv.side_effect = [b"ok\n", b""]

        client.request("addzone", ("example.com", "pattern"))

        payload = b"".join(written)
        self.assertEqual(payload, b"NSDCT1 addzone example.com pattern\n")

    def test_delzones_sends_lines_and_eot(self):
        client, sock = _connected_client()
        written = []
        sock.sendall.side_effect = lambda data: written.append(data)
        sock.recv.side_effect = [b"removed: example.com\ndeleted 1 zones\n", b""]

        client.request("delzones", ("example.com",))

        payload = b"".join(written)
        self.assertTrue(payload.endswith(b"\x04\n"))
        self.assertIn(b"example.com\n", payload)


class TestWriteErrorMapping(unittest.TestCase):
    def test_write_timeout_raises_nsd_timeout(self):
        client, sock = _connected_client()
        sock.sendall.side_effect = socket.timeout("timed out")

        with self.assertRaises(NSDTimeoutError):
            client.request("status")

    def test_write_oserror_raises_connection_error(self):
        client, sock = _connected_client()
        sock.sendall.side_effect = BrokenPipeError("broken pipe")

        with self.assertRaises(NSDConnectionError):
            client.request("status")

    def test_write_sslerror_raises_connection_error(self):
        client, sock = _connected_client()
        sock.sendall.side_effect = ssl.SSLError("ssl failure")

        with self.assertRaises(NSDConnectionError):
            client.request("status")

    def test_write_error_closes_socket(self):
        client, sock = _connected_client()
        sock.sendall.side_effect = BrokenPipeError("broken pipe")

        with self.assertRaises(NSDConnectionError):
            client.request("status")
        self.assertIsNone(client.sock)

    def test_not_connected_raises_connection_error(self):
        client = _make_client()
        client.sock = None
        with mock.patch.object(client, "connect", side_effect=lambda: None):
            # connect() that does not set sock -> write must fail cleanly
            with self.assertRaises((NSDConnectionError, NSDTimeoutError)):
                client._write("test")


class TestConnectSocketLeak(unittest.TestCase):
    def test_raw_socket_closed_when_wrap_fails(self):
        client = _make_client()
        raw_sock = mock.Mock(spec=socket.socket)

        with mock.patch("socket.create_connection", return_value=raw_sock), mock.patch(
            "ssl.create_default_context"
        ) as ctx_factory:
            ctx_factory.return_value.wrap_socket.side_effect = ssl.SSLError("handshake failed")
            ctx_factory.return_value.load_cert_chain = mock.Mock()
            with self.assertRaises(ssl.SSLError):
                client.connect()

        raw_sock.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class TestFetchErrorMapping(unittest.TestCase):
    def test_recv_sslerror_raises_connection_error(self):
        client, sock = _connected_client()
        sock.recv.side_effect = ssl.SSLError("tls broken")

        with self.assertRaises(NSDConnectionError):
            client.request("status")

    def test_recv_generic_oserror_raises_connection_error(self):
        client, sock = _connected_client()
        sock.recv.side_effect = OSError("network unreachable")

        with self.assertRaises(NSDConnectionError):
            client.request("status")

    def test_recv_reset_closes_socket_fd(self):
        client, sock = _connected_client()
        sock.recv.side_effect = ConnectionResetError("reset by peer")

        with self.assertRaises(NSDConnectionError):
            client.request("status")
        # the broken socket must be closed, not just dereferenced
        sock.close.assert_called()


class TestInputValidation(unittest.TestCase):
    def test_non_ascii_argument_rejected_with_value_error(self):
        client, _sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("zonestatus", ("münchen.example",))

    def test_non_ascii_command_rejected_with_value_error(self):
        client, _sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("stätus")


class TestMultiChunkResponses(unittest.TestCase):
    def test_response_reassembled_across_recv_chunks(self):
        client, sock = _connected_client()
        payload = b"version: 4.6.1\nverbosity: 0\nratelimit: 200\n"
        # split into awkward chunks, then EOF
        chunks = [payload[:5], payload[5:20], payload[20:], b""]
        sock.recv.side_effect = chunks

        result = client.request("status")
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(result.data["version"], "4.6.1")
        self.assertEqual(result.data["ratelimit"], "200")

    def test_recv_called_with_configured_bufsize(self):
        client, sock = _connected_client(bufsize=4096)
        sock.recv.side_effect = [b"ok\n", b""]
        client.request("reload")
        for call in sock.recv.call_args_list:
            self.assertEqual(call.args[0], 4096)


class TestCommandTokenValidation(unittest.TestCase):
    def test_whitespace_inside_command_rejected(self):
        client, _sock = _connected_client()
        for bad in ("status example.com", "status ", " status", "stat us"):
            with self.assertRaises(ValueError, msg=bad):
                client.request(bad)

    def test_tab_inside_command_rejected(self):
        client, _sock = _connected_client()
        with self.assertRaises(ValueError):
            client.request("status\texample.com")


class TestArgsTypeValidation(unittest.TestCase):
    def test_string_args_rejected(self):
        # a bare string would be iterated character by character,
        # producing a garbage command line instead of one argument
        client, _sock = _connected_client()
        with self.assertRaises(TypeError):
            client.request("zonestatus", "example.com")

    def test_list_args_accepted(self):
        client, sock = _connected_client()
        sock.recv.side_effect = [b"ok\n", b""]
        result = client.request("notify", ["example.com"])
        self.assertTrue(result.is_success())


class TestConstructorDefaults(unittest.TestCase):
    def test_default_host_port_timeout_bufsize(self):
        client = _make_client()
        self.assertEqual(client.host, "127.0.0.1")
        self.assertEqual(client.port, 8952)
        self.assertEqual(client.timeout, 30.0)
        self.assertEqual(client._bufsize, 8192)
        self.assertTrue(client.ssl_verify)

    def test_small_positive_timeout_and_bufsize_accepted(self):
        with mock.patch.object(Client, "_validate_cert_files", return_value=None):
            client = Client(client_cert="c", client_key="k", timeout=1, bufsize=1)
        self.assertEqual(client.timeout, 1)
        self.assertEqual(client._bufsize, 1)

    def test_explicit_values_stored(self):
        with mock.patch.object(Client, "_validate_cert_files", return_value=None):
            client = Client(client_cert="c", client_key="k", timeout=7.5, bufsize=4096, ssl_verify=False)
        self.assertEqual(client.timeout, 7.5)
        self.assertEqual(client._bufsize, 4096)
        self.assertFalse(client.ssl_verify)


class TestCommandErrorResponse(unittest.TestCase):
    def test_command_error_carries_response(self):
        from pynsd.exception import NSDCommandError

        client, sock = _connected_client()
        sock.recv.side_effect = [b"error zone x not configured\n", b""]
        with self.assertRaises(NSDCommandError) as ctx:
            client.request("zonestatus", ("x",))
        self.assertIsNotNone(ctx.exception.response)
        assert ctx.exception.response is not None
        self.assertFalse(ctx.exception.response.is_success())
