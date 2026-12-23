"""Unit tests for client protocol handling: validation, bulk input, error mapping."""
import socket
import ssl
import unittest
from unittest import mock

from pynsd.client import Client
from pynsd.exception import NSDConnectionError, NSDTimeoutError


def _make_client() -> Client:
    with mock.patch.object(Client, "_validate_cert_files", return_value=None):
        return Client(client_cert="cert.pem", client_key="key.pem")


def _connected_client() -> tuple:
    client = _make_client()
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
