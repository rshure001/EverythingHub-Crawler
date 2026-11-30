import socket
import time
import unittest
from unittest import mock

from safe_http import UnsafeTargetError, resolve_public_target


class BoundedDNSResolutionTests(unittest.TestCase):
    def test_resolves_and_pins_public_ipv4_address(self):
        record = (
            socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            ("8.8.8.8", 443),
        )
        with mock.patch("safe_http.socket.getaddrinfo", return_value=[record]):
            pinned = resolve_public_target("https://example.com/")
        self.assertEqual(pinned, (record[0], record[1], record[2], record[4]))

    def test_rejects_dns_resolution_that_exceeds_timeout(self):
        def stalled_lookup(*_args, **_kwargs):
            time.sleep(0.08)
            return []

        with (
            mock.patch("safe_http.DNS_TIMEOUT_SECONDS", 0.01),
            mock.patch("safe_http.socket.getaddrinfo", side_effect=stalled_lookup),
        ):
            with self.assertRaisesRegex(UnsafeTargetError, "DNS resolution timed out"):
                resolve_public_target("https://example.com/")

    def test_wraps_dns_lookup_errors_as_unsafe_target(self):
        with mock.patch(
            "safe_http.socket.getaddrinfo",
            side_effect=socket.gaierror("temporary resolver failure"),
        ):
            with self.assertRaisesRegex(UnsafeTargetError, "DNS resolution failed"):
                resolve_public_target("https://example.com/")


if __name__ == "__main__":
    unittest.main()
