import re
from typing import Any, Dict, List, Optional, Pattern, Tuple, Union


class Response:
    """Generic result class for NSD control command responses."""

    success: Optional[bool] = None
    msg: Optional[List[str]] = None
    data: Optional[Dict[str, Any]] = None

    def __init__(self, data: Dict[str, Any]) -> None:
        """Initialize with response data.

        Args:
            data: Dictionary containing response data with keys:
                - success: Boolean indicating success
                - msg: Optional message
                - result: Optional result data
        """

        if "success" in data:
            self.success = data["success"]
        if "msg" in data:
            self.msg = data["msg"]
        if "result" in data:
            self.data = data["result"]

    def is_success(self) -> bool:
        """Check if the command was successful.

        Returns:
            bool: True if the command was successful, False otherwise
        """
        return bool(self.success)

    def get_message(self) -> Optional[List[str]]:
        """Get the message from the command response.

        Returns:
            Optional list of message lines, or None if no message
        """
        return self.msg

    def get_data(self) -> Optional[Dict[str, Any]]:
        """Get the data from the command response.

        Returns:
            Optional dictionary containing the result data, or None if no data
        """
        return self.data

    def to_dict(self) -> Dict[str, Any]:
        """Convert the result to a dictionary.

        Returns:
            Dictionary containing the result data
        """
        return {"msg": self.msg, "success": self.success, "data": self.data}

    def __repr__(self) -> str:
        return f"ControlResult({self.to_dict()!r})"

    def __str__(self) -> str:
        return str(self.to_dict())


class ResponseParser:
    """Parser for NSD control protocol responses."""

    # Regular expressions for parsing key-value pairs
    KEY_VALUE_RE: Pattern = re.compile(r"^([^:]+):\s*(.+)$", re.MULTILINE)
    KEY_VALUE_V2_RE: Pattern = re.compile(r"^([^=]+)=\s*(.+)$", re.MULTILINE)

    # Commands that typically just return "ok"
    OK_COMMANDS: Tuple[str, ...] = (
        "addzone",
        "delzone",
        "changezone",
        "reconfig",
        "log_reopen",
        "notify",
        "reload",
        "stop",
        "repattern",
        "write",
        "update_tsig",
        "add_tsig",
        "del_tsig",
        "assoc_tsig",
        "add_cookie_secret",
        "drop_cookie_secret",
        "activate_cookie_secret",
    )

    @classmethod
    def parse(cls, cmd: str, data: Optional[Union[bytes, str]]) -> Response:
        """Parse the response from an NSD control command.

        Args:
            cmd: The command that was executed
            data: The response data (as bytes or string)

        Returns:
            Response: Parsed result object
        """
        return Response(cls._parse(cmd, data))

    @classmethod
    def _parse(cls, cmd: str, data: Optional[Union[bytes, str]]) -> Dict[str, Any]:
        """Internal method to parse command response data.

        Args:
            cmd: The command that was executed
            data: The response data (as bytes or string)

        Returns:
            Dictionary containing the parsed response
        """
        if not cmd:
            return {"success": False, "msg": ["No command provided"]}

        if data is None:
            data = ""

        # Convert bytes to string if needed
        if isinstance(data, bytes):
            try:
                data = data.decode("ascii")
            except UnicodeDecodeError:
                data = data.decode("ascii", errors="replace")

        # Strip any whitespace
        data = data.strip()

        # NSD reports failures as lines starting with 'error'. Check this
        # before routing so error text is never mistaken for result data.
        # (nsd-control uses the same first-line check for its exit code.)
        first_line = data.split("\n", 1)[0] if data else ""
        if first_line.startswith("error"):
            return {"success": False, "msg": data.split("\n") if data else []}

        # Route to appropriate parser based on command
        if cmd == "status":
            return cls._parse_status(data)
        elif cmd in ("stats", "stats_noreset"):
            return cls._parse_stats(data)
        elif cmd in ("transfer", "force_transfer"):
            return cls._parse_transfer(data)
        elif cmd == "zonestatus":
            return cls._parse_zonestatus(data)
        elif cmd == "serverpid":
            return cls._parse_serverpid(data)
        elif cmd == "print_tsig":
            return cls._parse_tsig_info(data)
        elif cmd == "print_cookie_secrets":
            return cls._parse_cookie_secrets(data)
        elif cmd == "verbosity":
            return cls._parse_verbosity(data)
        elif cmd in ("addzones", "delzones"):
            return cls._parse_zones_bulk(cmd, data)
        elif cmd in cls.OK_COMMANDS:
            return cls._parse_ok(data)

        # Default case for unknown commands
        return {"msg": data.split("\n") if data else [], "success": None}

    @classmethod
    def _parse_status(cls, data: str) -> Dict[str, Any]:
        """Parse the response from the 'status' command.

        Args:
            data: The response data as a string

        Returns:
            Dictionary containing the parsed status
        """
        result: Dict[str, Any] = {"success": False, "result": {}}

        for key, value in cls.KEY_VALUE_RE.findall(data):
            result["result"][key] = value

        if "version" in result["result"]:
            result["success"] = True

        return result

    @classmethod
    def _parse_stats(cls, data: str) -> Dict[str, Any]:
        """Parse the response from the 'stats' or 'stats_noreset' command.

        Args:
            data: The response data as a string

        Returns:
            Dictionary containing the parsed statistics
        """
        result: Dict[str, Any] = {"success": False, "result": {}}

        for key, value in cls.KEY_VALUE_V2_RE.findall(data):
            result["result"][key] = value

        if "time.elapsed" in result["result"]:
            result["success"] = True

        return result

    @staticmethod
    def _parse_ok(data: str) -> Dict[str, Any]:
        """Parse a simple 'ok' response.

        Args:
            data: The response data as a string

        Returns:
            Dictionary with success status and message
        """
        lines = [line.strip() for line in data.strip().split("\n") if line.strip()]
        is_ok = any(line == "ok" or line.startswith("ok,") for line in lines)

        return {"msg": lines, "success": is_ok}

    @staticmethod
    def _parse_serverpid(data: str) -> Dict[str, Any]:
        """Parse the response from the 'serverpid' command."""
        try:
            pid = int(data.strip())
            return {"success": True, "result": {"pid": pid}}
        except ValueError:
            return {"success": False, "msg": [data]}

    @staticmethod
    def _parse_verbosity(data: str) -> Dict[str, Any]:
        """Parse the response from the 'verbosity' command.

        Setting verbosity returns 'ok', querying it (no argument)
        returns 'verbosity N' instead.
        """
        match = re.match(r"^verbosity\s+(\d+)\s*$", data)
        if match:
            return {"success": True, "result": {"verbosity": int(match.group(1))}}
        return ResponseParser._parse_ok(data)

    @staticmethod
    def _parse_zones_bulk(cmd: str, data: str) -> Dict[str, Any]:
        """Parse the response from the 'addzones' or 'delzones' command.

        These commands answer with one result line per input line
        (e.g. 'added: example.com pattern') and finish with a summary
        line ('added 2 zones'). There is no 'ok' line. Any line starting
        with 'error' means at least one input line failed.
        """
        lines = [line.strip() for line in data.split("\n") if line.strip()]
        verb = "added" if cmd == "addzones" else "deleted"
        count: Optional[int] = None
        summary_found = False

        for line in lines:
            match = re.match(rf"^{verb}\s+(\d+)\s+zones?\s*$", line)
            if match:
                summary_found = True
                count = int(match.group(1))

        has_error = any(line.startswith("error") for line in lines)
        return {
            "msg": lines,
            "success": summary_found and not has_error,
            "result": {"zones": count},
        }

    @classmethod
    def _parse_transfer(cls, data: str) -> Dict[str, Any]:
        """Parse the response from the 'transfer' or 'force_transfer' command.

        Args:
            data: The response data as a string

        Returns:
            Dictionary containing the transfer result
        """
        parsed = cls._parse_ok(data)
        zones = None

        if parsed["success"]:
            match = re.search(r"(\d+)\s+zones?\b", data, re.IGNORECASE)
            if match:
                try:
                    zones = int(match.group(1))
                except (ValueError, IndexError):
                    pass

        return {"msg": parsed["msg"], "success": parsed["success"], "result": {"zones": zones}}

    @classmethod
    def _parse_zonestatus(cls, data: str) -> Dict[str, Any]:
        """Parse the response from the 'zonestatus' command.

        Args:
            data: The response data as a string

        Returns:
            Dictionary containing the zone status information
        """
        result: Dict[str, Any] = {"success": False, "result": {}}
        current_zone = None

        for line in data.split("\n"):
            line = line.strip()
            if not line or line == "ok":
                continue

            if line.startswith("zone:"):
                _, zone_name = line.split(":", 1)
                current_zone = zone_name.strip()
                result["result"][current_zone] = {}
            elif current_zone and ":" in line:
                key, value = line.split(":", 1)
                result["result"][current_zone][key.strip()] = value.strip()

        result["success"] = bool(result["result"])
        return result

    # Matches one print_tsig output line, e.g.:
    # key: name: "key.example" secret: "c2VjcmV0" algorithm: hmac-sha256
    TSIG_LINE_RE: Pattern = re.compile(r'^key:\s*name:\s*"([^"]+)"\s*secret:\s*"([^"]+)"\s*algorithm:\s*(\S+)\s*$')

    @classmethod
    def _parse_tsig_info(cls, data: str) -> Dict[str, Any]:
        """Parse the response from the 'print_tsig' command.

        The server prints one line per key in the format:
        key: name: "<name>" secret: "<secret>" algorithm: <algorithm>
        A server without keys legitimately returns an empty response.

        Args:
            data: The response data as a string

        Returns:
            Dictionary containing TSIG key information
        """
        result: Dict[str, Any] = {"success": True, "result": {}}

        for line in data.split("\n"):
            match = cls.TSIG_LINE_RE.match(line.strip())
            if match:
                name, secret, algorithm = match.groups()
                result["result"][name] = {"secret": secret, "algorithm": algorithm}

        return result

    @classmethod
    def _parse_cookie_secrets(cls, data: str) -> Dict[str, Any]:
        """Parse the response from the 'print_cookie_secrets' command.

        The server prints one line per secret in the format:
        <status>: <hex secret>  e.g. 'active : fadc87...' or 'staging: 0123...'
        (the status is padded to align the colons).

        Args:
            data: The response data as a string

        Returns:
            Dictionary containing cookie secret information,
            mapping each status ('active', 'staging') to its hex secret
        """
        result: Dict[str, Any] = {"success": True, "result": {}}

        for line in data.split("\n"):
            line = line.strip()
            if not line or ":" not in line:
                continue

            status, secret = line.split(":", 1)
            status = status.strip()
            secret = secret.strip()
            # newer NSD versions prepend a 'source:' line naming the file the
            # secrets are persisted in - server metadata, not a secret status
            if not status or not secret or status == "source":
                continue
            result["result"][status] = secret

        return result
