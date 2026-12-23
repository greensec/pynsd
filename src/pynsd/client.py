import logging
import socket
import ssl
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple, Type, Union


from .exception import NSDCommandError, NSDConfigurationError, NSDConnectionError, NSDError, NSDTimeoutError

from .parser import Response, ResponseParser

# Set up logging
logger = logging.getLogger(__name__)

# NSD control protocol version
NSD_CONTROL_VERSION = 1

# Default buffer size for socket operations
BUFSIZE = 8192

# Default timeout for socket operations (seconds)
DEFAULT_TIMEOUT = 30.0

# Commands that read additional input lines from the control channel
# (nsd-control forwards stdin for these, terminated by a \x04 line)
BULK_INPUT_COMMANDS = ("addzones", "delzones")

# End-of-transmission marker line for bulk input commands
BULK_INPUT_EOT = "\x04\n"

# Control characters that must never appear in commands or arguments.
# Newlines would allow injecting additional commands into the protocol
# stream, \x04 would terminate bulk input early.
FORBIDDEN_CHARS = ("\n", "\r", "\x00", "\x04")


class Client:
    """Client for interacting with the NSD (Name Server Daemon) control interface.

    This class provides a high-level interface to communicate with NSD's control port
    using SSL/TLS for secure communication. It supports both synchronous operations
    and can be used as a context manager.

    Example:
        ```python
        with Client('client.crt', 'client.key', host='nsd.example.com') as client:
            status = client.status()
            print(status)
        ```

    Args:
        client_cert: Path to the client certificate file (PEM format)
        client_key: Path to the client private key file (PEM format)
        server_cert: Optional path to the server certificate file (PEM format)
        host: NSD server hostname or IP address. Defaults to '127.0.0.1'
        port: NSD control port. Defaults to 8952
        bufsize: Buffer size for socket operations. Defaults to 8192
        timeout: Connection and operation timeout in seconds. Defaults to 30.0

    Raises:
        NSDConfigurationError: If certificate or key files are invalid or inaccessible
    """

    def __init__(
        self,
        client_cert: Union[str, Path],
        client_key: Union[str, Path],
        server_cert: Optional[Union[str, Path]] = None,
        host: Optional[str] = "127.0.0.1",
        port: int = 8952,
        unix_socket: Optional[Union[str, Path]] = None,
        bufsize: Optional[int] = None,
        timeout: Optional[float] = None,
        ssl_verify: bool = True,
    ) -> None:
        """Initialize the NSD control client.

        Args:
            client_cert: Path to the client certificate file (PEM format)
            client_key: Path to the client private key file (PEM format)
            server_cert: Optional path to the server certificate file (PEM format)
            host: NSD server hostname or IP address. Defaults to '127.0.0.1'
            port: NSD control port. Defaults to 8952
            bufsize: Buffer size for socket operations. Defaults to 8192
            timeout: Connection and operation timeout in seconds. Defaults to 30.0
            ssl_verify: Whether to verify the server's SSL certificate. Set to False to disable
                      certificate verification (useful for self-signed certificates). Defaults to True.
        """

        self.client_cert = Path(client_cert)
        self.client_key = Path(client_key)
        self.server_cert = Path(server_cert) if server_cert else None

        if unix_socket:
            self.host = None
            self.port = 0
            self.unix_socket = Path(unix_socket)
        else:
            self.host = host
            self.port = port
            self.unix_socket = None

        if bufsize is not None and bufsize <= 0:
            raise ValueError(f"bufsize must be positive, got {bufsize}")
        if timeout is not None and timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout}")

        self._bufsize = bufsize if bufsize is not None else BUFSIZE
        self.timeout = timeout if timeout is not None else DEFAULT_TIMEOUT
        self.ssl_verify = ssl_verify
        self.sock: Optional[Union[ssl.SSLSocket, socket.socket]] = None

        # Validate certificate and key files
        self._validate_cert_files()
        remote = self.unix_socket if self.unix_socket else f"{self.host}:{self.port}"
        logger.debug("Initialized NSD client: %s (cert: %s, key: %s, ca: %s)", remote, self.client_cert, self.client_key, self.server_cert)

    def _validate_cert_files(self) -> None:
        """Validate that certificate and key files exist and are accessible.

        Raises:
            NSDConfigurationError: If certificate or key files are invalid
        """
        try:
            if not self.client_cert.exists():
                raise NSDConfigurationError(f"Certificate file not found: {self.client_cert}")
            if not self.client_key.exists():
                raise NSDConfigurationError(f"Key file not found: {self.client_key}")
            # Try to read the files to verify permissions
            self.client_cert.read_bytes()
            self.client_key.read_bytes()

            if self.server_cert:
                if not self.server_cert.exists():
                    raise NSDConfigurationError(f"Server certificate file not found: {self.server_cert}")
                # Try to read the files to verify permissions
                self.server_cert.read_bytes()
        except (IOError, OSError) as e:
            raise NSDConfigurationError(f"Failed to read certificate or key file: {e}") from e

    def __enter__(self) -> "Client":
        """Enter the runtime context related to this object.

        Returns:
            The Client instance itself

        Example:
            ```python
            with pynsd.Client('client.crt', 'client.key') as client:
                result = client.status()
            ```
        """
        self.connect()
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],  # noqa: F841
        exc_val: Optional[BaseException],  # noqa: F841
        exc_tb: Any,  # noqa: F841
    ) -> None:
        """Exit the runtime context and close the connection.

        Args:
            exc_type: The exception type if an exception was raised
            exc_val: The exception value if an exception was raised
            exc_tb: The traceback if an exception was raised
        """
        self.close()

    def __del__(self) -> None:
        """Ensure the connection is closed when the object is garbage collected."""
        try:
            self.close()
        except Exception:  # nosec B110
            # Prevent exceptions during garbage collection
            pass

    def close(self) -> None:
        """Close the connection if it's still open.

        This method is idempotent and can be called multiple times safely.
        It will attempt to gracefully shutdown the socket before closing it.
        """
        if self.sock is None:
            return

        sock = self.sock
        self.sock = None  # Clear reference first to prevent race conditions

        if self.host:
            logger.debug("Closing connection to %s:%d", self.host, self.port)

        try:
            sock.shutdown(socket.SHUT_RDWR)
        except (OSError, socket.error) as e:
            # Ignore errors during shutdown (connection might already be closed)
            logger.debug("Error during socket shutdown: %s", e)
        finally:
            try:
                sock.close()
            except OSError as e:
                logger.debug("Error closing socket: %s", e)

    def connect(self, host: Optional[str] = None, port: Optional[int] = None, unix_socket: Optional[Union[str, Path]] = None) -> None:
        """Connect to the NSD control port.

        If host or port are not provided, the values from initialization are used.

        Args:
            host: Optional hostname or IP address of the NSD server
            port: Optional port number of the NSD control interface
            unix_socket: Optional path to the Unix domain socket

        Raises:
            NSDConnectionError: If connection to the server fails
            NSDTimeoutError: If connection times out
            ssl.SSLError: If SSL handshake fails
            NSDError: For other connection-related errors

        Example:
            ```python
            client = pynsd.Client('client.crt', 'client.key')
            client.connect('nsd.example.com', 8952)
            ```
        """
        if host is not None:
            self.host = host
        if port is not None:
            self.port = port

        if unix_socket:
            self.unix_socket = Path(unix_socket)

        if self.unix_socket:
            remote_host = self.unix_socket
        else:
            remote_host = f"{self.host}:{self.port}"

        if self.sock is not None:
            logger.debug("Closing existing connection to %s", remote_host)
            self.close()

        logger.info("Connecting to NSD control at %s", remote_host)

        try:
            # Create SSL context
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2

            # Load client certificate and key if available
            if self.client_cert and self.client_key:
                context.load_cert_chain(certfile=str(self.client_cert), keyfile=str(self.client_key))

            # Configure server certificate verification
            if self.server_cert:
                context.load_verify_locations(cafile=str(self.server_cert))

            # Configure SSL verification
            if not self.ssl_verify:
                logger.info("SSL certificate verification is disabled. This is not recommended for production use.")
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE

            if self.unix_socket:
                # Create Unix socket and wrap with SSL
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(self.timeout)
                sock.connect(str(self.unix_socket))
                # Wrap with SSL - use empty string as server_hostname for Unix socket
                try:
                    self.sock = context.wrap_socket(sock, server_hostname="localhost")
                except Exception:
                    sock.close()
                    raise
            else:
                # For TCP, create connection and wrap with SSL
                sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
                try:
                    self.sock = context.wrap_socket(sock, server_hostname=self.host)
                except Exception:
                    sock.close()
                    raise
                self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            self.sock.settimeout(self.timeout)

            logger.debug("Successfully connected to %s", remote_host)

        except socket.timeout as e:
            error_msg = f"Connection to {remote_host} timed out after {self.timeout}s"
            logger.error(error_msg)
            raise NSDTimeoutError(error_msg) from e

        except (socket.gaierror, socket.herror) as e:
            error_msg = f"Failed to resolve hostname {self.host}: {e}"
            logger.error(error_msg)
            raise NSDConnectionError(error_msg) from e

        except ConnectionRefusedError as e:
            error_msg = f"Connection refused by {remote_host} - is NSD running?"
            logger.error(error_msg)
            raise NSDConnectionError(error_msg) from e

        except ssl.SSLError as e:
            error_msg = f"SSL handshake failed: {e}"
            logger.error(error_msg)
            raise

        except OSError as e:
            error_msg = f"Failed to connect to {remote_host}: {e}"
            logger.error(error_msg)
            raise NSDConnectionError(error_msg) from e

    def __getattr__(self, name: str) -> Callable[..., Any]:
        """Make NSD control commands callable as methods.

        This allows calling control commands as methods on the Client instance,
        e.g., client.zonestatus('example.com')

        Args:
            name: Name of the NSD control command

        Returns:
            A function that will call the named NSD control command

        Raises:
            AttributeError: If the attribute name is a special method name
        """
        if name.startswith("__") and name.endswith("__"):
            # Prevent infinite recursion for special methods
            raise AttributeError(name)

        def command_method(*args: Any, **kwargs: Any) -> Any:
            if kwargs:
                raise TypeError("Client command methods do not accept keyword arguments")
            return self.request(name, args)

        return command_method

    def _send_receive(self, command: str, args: Tuple[Any, ...] = ()) -> str:
        """Send a command to the NSD control port and return the response.

        Args:
            command: Command to send (e.g., 'status', 'reload')
            args: Optional command arguments

        Returns:
            The response from the server

        Raises:
            NSDCommandError: If the command fails on the server side
            NSDConnectionError: If connection is lost
            NSDTimeoutError: If the operation times out
            NSDError: For other errors
            ValueError: If command or arguments contain control characters
        """
        bulk_input = command in BULK_INPUT_COMMANDS

        command_parts = [f"NSDCT{NSD_CONTROL_VERSION}", command]
        if not bulk_input:
            command_parts += [str(arg) for arg in args]
        logger.debug("Sending command: %s %s", command, command_parts)
        self._write(" ".join(command_parts) + "\n")

        if bulk_input:
            # addzones/delzones read zone list lines from the control channel
            # after the command line, terminated by a \x04 (EOT) line - the
            # same protocol nsd-control uses when forwarding stdin.
            for arg in args:
                self._write(str(arg) + "\n")
            self._write(BULK_INPUT_EOT)

        # Get response
        response = self._fetch()

        return response

    def _write(self, data: Union[str, bytes]) -> None:
        """Send data to the NSD control socket.

        Args:
            data: Data to send (will be encoded to bytes if it's a string)

        Raises:
            NSDConnectionError: If not connected or the connection is lost
            NSDTimeoutError: If the send operation times out
        """
        if not self.sock:
            raise NSDConnectionError("Not connected to NSD control port")

        try:
            if isinstance(data, str):
                data = data.encode("ascii")
            self.sock.sendall(data)
        except socket.timeout as e:
            self.close()
            raise NSDTimeoutError(f"Write operation timed out after {self.timeout}s") from e
        except OSError as e:
            # Broken sockets surface as OSError (ssl.SSLError is a subclass);
            # the connection is unusable afterwards either way
            self.close()
            raise NSDConnectionError(f"Connection lost while sending data: {e}") from e

    def _fetch(self) -> str:
        """Fetch the response from the NSD control socket.

        Returns:
            The response from the server as a string

        Raises:
            NSDConnectionError: If not connected or connection is lost
            NSDTimeoutError: If the operation times out
            NSDError: For other receive-related errors
        """
        if not self.sock:
            raise NSDConnectionError("Not connected to NSD control port")

        buffer: List[bytes] = []
        try:
            while True:
                try:
                    data = self.sock.recv(self._bufsize)
                    if not data:  # Connection closed by server
                        break
                    buffer.append(data)
                except socket.timeout as e:
                    error_msg = f"Read operation timed out after {self.timeout}s"
                    logger.error(error_msg)
                    raise NSDTimeoutError(error_msg) from e
                except (ConnectionResetError, BrokenPipeError) as e:
                    self.close()  # Close the broken connection's fd
                    error_msg = f"Connection lost while receiving data: {e}"
                    logger.error(error_msg)
                    raise NSDConnectionError(error_msg) from e
                except OSError as e:
                    # Includes ssl.SSLError (a subclass): any receive failure
                    # on the control channel means the connection is dead
                    self.close()
                    error_msg = f"Connection lost while receiving data: {e}"
                    logger.error(error_msg)
                    raise NSDConnectionError(error_msg) from e

            # Combine all received data
            response = b"".join(buffer)
            remote = self.unix_socket if self.unix_socket else f"{self.host}:{self.port}"
            logger.debug("Received %d bytes from %s", len(response), remote)

            # Decode to string with error handling
            try:
                return response.decode("ascii")
            except UnicodeDecodeError as e:
                error_msg = f"Failed to decode response: {e}"
                logger.error(error_msg)
                # Return a best-effort decoded string with replacement characters
                return response.decode("ascii", errors="replace")

        except Exception as e:
            if not isinstance(e, NSDError):
                logger.exception("Unexpected error in __fetch")
                raise NSDError(f"Failed to fetch data: {e}") from e
            raise

    def request(self, command: str, args: Tuple[Any, ...] = (), timeout: Optional[float] = None) -> Response:
        """Send a command to the NSD control port and return the response.

        Args:
            command: Command to send (e.g., 'status', 'reload')
            args: Optional command arguments. For the bulk input commands
                'addzones' and 'delzones' each argument is sent as one input
                line instead of a command line argument.
            timeout: Optional timeout in seconds (overrides instance timeout)

        Returns:
            Parsed response

        Raises:
            NSDCommandError: If the command fails on the server side
            NSDConnectionError: If connection is lost
            NSDTimeoutError: If the operation times out
            NSDError: For other errors
        """
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Command must be a non-empty string")
        if not isinstance(args, (tuple, list)):
            # a bare string would be iterated character by character below,
            # producing a garbage command line instead of one argument
            raise TypeError(f"args must be a tuple or list, got {type(args).__name__}")
        if command != command.strip() or any(c.isspace() for c in command):
            # the command must be a single token: embedded whitespace would
            # become part of the protocol command line, after which the
            # response no longer matches this command's parser
            raise ValueError(f"Command must be a single word without whitespace: {command!r}")

        for token in (command, *args):
            token = str(token)
            for char in FORBIDDEN_CHARS:
                if char in token:
                    raise ValueError(f"Command or argument contains forbidden control character {char!r}: {token!r}")
            try:
                token.encode("ascii")
            except UnicodeEncodeError:
                raise ValueError(f"Command or argument must be ASCII-encodable: {token!r}") from None

        try:
            # Ensure we're connected
            if self.sock is None:
                self.connect()

            # Set temporary timeout if specified
            if timeout is not None and self.sock is not None:
                self.sock.settimeout(timeout)

            # Build and send command and get response
            response = self._send_receive(command, args)

            result = ResponseParser.parse(command, response)
            if not result.is_success():
                error_msg = f"Command '{command}' failed"
                if result.msg:
                    error_msg += f": {result.msg}"
                raise NSDCommandError(error_msg, result)
            return result

        except Exception as e:
            if not isinstance(e, NSDError):
                logger.exception("Unexpected error in call('%s')", command)
                raise NSDError(f"Failed to execute command '{command}': {e}") from e
            raise

        finally:
            # close after command as connection is only suitable for one command
            self.close()
