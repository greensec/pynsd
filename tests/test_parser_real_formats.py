"""Parser tests using response formats verified against a live NSD 4.6.1 server."""
import unittest

from pynsd.parser import ResponseParser


class TestErrorResponses(unittest.TestCase):
    """NSD error lines must never be reported as success."""

    def test_zonestatus_error_is_failure(self):
        result = ResponseParser.parse("zonestatus", "error zone nosuchzone.example not configured\n")
        self.assertFalse(result.is_success())
        assert result.msg is not None
        self.assertIn("error zone nosuchzone.example not configured", result.msg)

    def test_print_tsig_error_is_failure(self):
        result = ResponseParser.parse("print_tsig", "error: no such key with name: nosuchkey\n")
        self.assertFalse(result.is_success())

    def test_transfer_error_is_failure(self):
        result = ResponseParser.parse("transfer", "error zone not slave\n")
        self.assertFalse(result.is_success())

    def test_unknown_command_error_is_failure(self):
        result = ResponseParser.parse("boguscmd", "error unknown command 'boguscmd'\n")
        self.assertFalse(result.is_success())

    def test_error_not_confused_with_zone_name(self):
        result = ResponseParser.parse("zonestatus", "error zone x not configured\n")
        self.assertTrue(result.data is None or "error zone x not configured" not in result.data)


class TestCookieSecretsRealFormat(unittest.TestCase):
    """Real server output: 'active : hex' / 'staging: hex' (colon separator, status first)."""

    REAL_DATA = "active : fadc87c6d59c301d02d18f4edcfbf651\nstaging: 0123456789abcdef0123456789abcdef\n"

    def test_parse_real_format(self):
        result = ResponseParser.parse("print_cookie_secrets", self.REAL_DATA)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(len(result.data), 2)
        self.assertEqual(result.data["active"], "fadc87c6d59c301d02d18f4edcfbf651")
        self.assertEqual(result.data["staging"], "0123456789abcdef0123456789abcdef")

    def test_source_line_is_dropped(self):
        # newer NSD persists cookie secrets and prepends a source line
        # with the file path - metadata, not a secret status
        data = 'source: "/var/lib/nsd/cookiesecrets.txt"\nactive : abcdef0123456789\n'
        result = ResponseParser.parse("print_cookie_secrets", data)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(result.data, {"active": "abcdef0123456789"})

    def test_single_active_only(self):
        result = ResponseParser.parse("print_cookie_secrets", "active : abcdef0123456789\n")
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(len(result.data), 1)
        self.assertEqual(result.data["active"], "abcdef0123456789")


class TestPrintTsigRealFormat(unittest.TestCase):
    """Real server output: one line per key: key: name: "n" secret: "s" algorithm: a"""

    REAL_DATA = 'key: name: "tsig-key.example.com" secret: "c2VjcmV0" algorithm: hmac-sha256\n'

    def test_parse_real_format(self):
        result = ResponseParser.parse("print_tsig", self.REAL_DATA)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertIn("tsig-key.example.com", result.data)
        self.assertEqual(result.data["tsig-key.example.com"]["algorithm"], "hmac-sha256")
        self.assertEqual(result.data["tsig-key.example.com"]["secret"], "c2VjcmV0")

    def test_multiple_keys(self):
        data = (
            'key: name: "key.one" secret: "aWxhY2U=" algorithm: hmac-sha256\n'
            'key: name: "key.two" secret: "bGlsYWM=" algorithm: hmac-sha1\n'
        )
        result = ResponseParser.parse("print_tsig", data)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertIn("key.one", result.data)
        self.assertIn("key.two", result.data)
        self.assertEqual(result.data["key.two"]["algorithm"], "hmac-sha1")

    def test_empty_response_is_success_with_no_keys(self):
        # a server without TSIG keys legitimately returns empty output
        result = ResponseParser.parse("print_tsig", "")
        self.assertTrue(result.is_success())
        self.assertEqual(result.data, {})


class TestTransferZonesInResult(unittest.TestCase):
    """The parsed zone count must be accessible through the public Response API."""

    def test_zones_accessible_via_public_api(self):
        result = ResponseParser.parse("transfer", "ok, 3 zones\n")
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(result.data["zones"], 3)

    def test_zones_none_for_single_zone_ok(self):
        result = ResponseParser.parse("transfer", "ok\n")
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertIsNone(result.data["zones"])


class TestVerbosityQuery(unittest.TestCase):
    """'verbosity' without arguments returns 'verbosity N' instead of 'ok'."""

    def test_verbosity_query_is_success(self):
        result = ResponseParser.parse("verbosity", "verbosity 2\n")
        self.assertTrue(result.is_success())

    def test_verbosity_query_parses_level(self):
        result = ResponseParser.parse("verbosity", "verbosity 7\n")
        assert result.data is not None
        self.assertEqual(result.data, {"verbosity": 7})

    def test_verbosity_set_still_ok(self):
        result = ResponseParser.parse("verbosity", "ok\n")
        self.assertTrue(result.is_success())


class TestBulkZoneCommands(unittest.TestCase):
    """addzones/delzones respond with per-line results and a summary, no 'ok'."""

    def test_addzones_response(self):
        data = "added: example.com dynamic-primary\nadded: example.org dynamic-primary\nadded 2 zones\n"
        result = ResponseParser.parse("addzones", data)
        self.assertTrue(result.is_success())
        assert result.msg is not None
        self.assertIn("added 2 zones", result.msg[-1])
        assert result.data is not None
        self.assertEqual(result.data["zones"], 2)

    def test_addzones_empty_input(self):
        result = ResponseParser.parse("addzones", "added 0 zones\n")
        self.assertTrue(result.is_success())

    def test_addzones_with_error_line(self):
        data = "error for input line 'bogus input'\nadded 0 zones\n"
        result = ResponseParser.parse("addzones", data)
        self.assertFalse(result.is_success())

    def test_delzones_response(self):
        data = "removed: example.com\ndeleted 1 zones\n"
        result = ResponseParser.parse("delzones", data)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(result.data["zones"], 1)

    def test_addzones_missing_summary_fails(self):
        # a truncated response without the summary line is not a success
        result = ResponseParser.parse("addzones", "added: example.com dynamic-primary\n")
        self.assertFalse(result.is_success())
        assert result.data is not None
        self.assertIsNone(result.data["zones"])


class TestZoneStatusRealFormat(unittest.TestCase):
    """Real zonestatus output uses 'zone:' prefixed names with tab-indented keys."""

    def test_garbage_lines_do_not_become_zones(self):
        # lines without the 'zone:' prefix are not zone names; unparseable
        # output must not be reported as successful zone data
        result = ResponseParser.parse("zonestatus", "some random garbage\n")
        self.assertFalse(result.is_success())
        self.assertEqual(result.data, {})

    def test_real_format_with_serials(self):
        data = (
            "zone:\texample.com\n"
            "\tstate: ok\n"
            '\tserved-serial: "2023010101 since 2026-03-27T10:00:00"\n'
            '\tcommit-serial: "2023010101 since 2026-03-27T10:00:00"\n'
        )
        result = ResponseParser.parse("zonestatus", data)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(result.data["example.com"]["state"], "ok")
        # values keep their quoted form but colons inside values must not
        # truncate them (maxsplit=1 on the first colon only)
        self.assertIn("2026-03-27T10:00:00", result.data["example.com"]["served-serial"])

    def test_multi_zone_real_format(self):
        data = "zone:\texample.com\n\tstate: master\nzone:\texample.org\n\tstate: refreshing\n"
        result = ResponseParser.parse("zonestatus", data)
        self.assertTrue(result.is_success())
        assert result.data is not None
        self.assertEqual(sorted(result.data), ["example.com", "example.org"])
        self.assertEqual(result.data["example.org"]["state"], "refreshing")


class TestParseEdgeCases(unittest.TestCase):
    def test_empty_command_fails_with_message(self):
        result = ResponseParser.parse("", "ok\n")
        self.assertFalse(result.is_success())
        assert result.msg is not None
        self.assertEqual(result.msg, ["No command provided"])

    def test_non_ascii_bytes_fall_back_to_replacement(self):
        # high-bit bytes must not crash the parser; the line-based
        # error detection still applies after lossy decoding
        result = ResponseParser.parse("status", b"version: 4.6.1\xff\n")
        self.assertTrue(result.is_success())

    def test_none_data_does_not_crash(self):
        result = ResponseParser.parse("status", None)
        self.assertFalse(result.is_success())


if __name__ == "__main__":
    unittest.main()
