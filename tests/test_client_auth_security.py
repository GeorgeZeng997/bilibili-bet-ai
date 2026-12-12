import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import auth
import bili_client
from auth import parse_cookie_string, write_qr_png
from bili_client import BiliClient, MAX_RESPONSE_BYTES, redact_secrets


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, headers: dict | None = None):
        self._payload = payload
        self.headers = _FakeHeaders(headers or {})

    def read(self, amt: int = -1) -> bytes:
        if amt is None or amt < 0:
            return self._payload
        return self._payload[:amt]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeHeaders:
    def __init__(self, mapping: dict):
        self._mapping = mapping

    def get_all(self, key: str):
        val = self._mapping.get(key)
        if val is None:
            return []
        return val if isinstance(val, list) else [val]


class TestClientAndAuthSecurity(unittest.TestCase):
    def test_redact_secrets_scrubs_all_credential_formats(self) -> None:
        raw = (
            "GET https://passport.bilibili.com/poll?qrcode_key=qr_secret_999&csrf=csrf_tok_888 "
            '{"SESSDATA": "sess_val_777", "bili_jct": "jct_val_666", "refresh_token": "ref_555"}\n'
            "Cookie: SESSDATA=sess_val_777; bili_jct=jct_val_666\n"
            "Set-Cookie: SESSDATA=new_sess; Path=/\n"
            "Authorization: Bearer super_secret_token"
        )
        scrubbed = redact_secrets(raw, extra_secrets=["extra_secret_xyz", "sess_val_777"])
        for leaked in (
            "qr_secret_999",
            "csrf_tok_888",
            "sess_val_777",
            "jct_val_666",
            "ref_555",
            "new_sess",
            "super_secret_token",
        ):
            self.assertNotIn(leaked, scrubbed)
        self.assertIn("[REDACTED]", scrubbed)

    def test_client_repr_and_error_never_leak_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            client.save_cookies(
                {
                    "SESSDATA": "TOP_SECRET_SESSDATA_VALUE",
                    "bili_jct": "TOP_SECRET_CSRF_TOKEN",
                    "DedeUserID": "123456",
                }
            )
            rep = repr(client)
            self.assertNotIn("TOP_SECRET_SESSDATA_VALUE", rep)
            self.assertNotIn("TOP_SECRET_CSRF_TOKEN", rep)
            self.assertIn("logged_in=True", rep)

            # Force request_json to fail with an exception embedding the secret
            def _boom(*_args, **_kwargs):
                raise urllib.error.URLError(
                    "fail SESSDATA=TOP_SECRET_SESSDATA_VALUE bili_jct=TOP_SECRET_CSRF_TOKEN"
                )

            with (
                mock.patch.object(client.opener, "open", side_effect=_boom),
                mock.patch.object(bili_client.time, "sleep"),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    client.request_json(
                        "https://api.bilibili.com/test?qrcode_key=MY_QR_SECRET_1234",
                        retries=2,
                    )
            err_msg = str(ctx.exception)
            self.assertNotIn("TOP_SECRET_SESSDATA_VALUE", err_msg)
            self.assertNotIn("TOP_SECRET_CSRF_TOKEN", err_msg)
            self.assertNotIn("MY_QR_SECRET_1234", err_msg)
            self.assertIn("[REDACTED]", err_msg)

    def test_request_json_scheme_validation_and_retry_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")

            # Block non-HTTPS schemes (SSRF / local file read protection)
            for bad_url in (
                "file:///etc/passwd",
                "http://api.bilibili.com/x/web-interface/nav",
                "ftp://example.com/resource",
            ):
                with self.assertRaises(ValueError):
                    client.request_json(bad_url)

            # Permanent 403 must NOT be retried
            err_403 = urllib.error.HTTPError(
                "https://api.bilibili.com/x/test", 403, "Forbidden", {}, io.BytesIO(b"")
            )
            with (
                mock.patch.object(client.opener, "open", side_effect=err_403) as open_mock,
                mock.patch.object(bili_client.time, "sleep") as sleep_mock,
            ):
                with self.assertRaises(RuntimeError):
                    client.request_json("https://api.bilibili.com/x/test", retries=5)
                self.assertEqual(open_mock.call_count, 1)
                self.assertEqual(sleep_mock.call_count, 0)

            # Transient 503 + malformed JSON should retry with exponential backoff and succeed on 3rd attempt
            err_503 = urllib.error.HTTPError(
                "https://api.bilibili.com/x/test", 503, "Unavailable", {}, io.BytesIO(b"")
            )
            responses = [
                err_503,
                _FakeHTTPResponse(b"{broken json"),
                _FakeHTTPResponse(b'{"code": 0, "data": {"ok": true}}'),
            ]
            with (
                mock.patch.object(client.opener, "open", side_effect=responses) as open_mock,
                mock.patch.object(bili_client.time, "sleep") as sleep_mock,
            ):
                res = client.request_json("https://api.bilibili.com/x/test", retries=4)
                self.assertEqual(res["code"], 0)
                self.assertEqual(open_mock.call_count, 3)
                # Exponential backoff: 0.4s then 0.8s
                self.assertEqual(
                    [c.args[0] for c in sleep_mock.call_args_list],
                    [0.4, 0.8],
                )

    def test_request_json_rejects_non_object_and_oversized_response(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")

            for payload in (b"null", b"[1, 2, 3]", b'"string"', b"123"):
                with mock.patch.object(client.opener, "open", return_value=_FakeHTTPResponse(payload)):
                    with self.assertRaises(RuntimeError):
                        client.request_json("https://api.bilibili.com/x/test", retries=1)

            # Oversized body (> MAX_RESPONSE_BYTES) rejected
            huge = b"a" * (MAX_RESPONSE_BYTES + 10)
            with mock.patch.object(client.opener, "open", return_value=_FakeHTTPResponse(huge)):
                with self.assertRaises(RuntimeError):
                    client.request_json("https://api.bilibili.com/x/test", retries=1)

    def test_malformed_api_payload_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")

            # data: null on tags / esports / calc / coin balance
            with mock.patch.object(client, "request_json", return_value={"code": 0, "data": None}):
                self.assertEqual(client.get_plaza_tags(), [])
                self.assertEqual(client.get_esports_questions(), [])
                self.assertEqual(client.calc_plaza_award(1, 1, 10), 0.0)
                self.assertEqual(client.get_coin_balance(), 0.0)

            # NaN / negative predicted payout -> 0.0
            for bad_pred in ("NaN", "inf", -5.0, "not-a-number"):
                with mock.patch.object(
                    client, "request_json", return_value={"code": 0, "data": {"predicted": bad_pred}}
                ):
                    self.assertEqual(client.calc_plaza_award(1, 1, 10), 0.0)

            # coins <= 0 short-circuits without network call
            with mock.patch.object(client, "request_json") as req_mock:
                self.assertEqual(client.calc_plaza_award(1, 1, 0), 0.0)
                self.assertEqual(client.calc_plaza_award(1, 1, -10), 0.0)
                req_mock.assert_not_called()

    def test_bet_methods_validation_and_rate_limit_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")

            # Must be logged in
            with self.assertRaises(RuntimeError):
                client.place_plaza_bet(1, 1, 10)
            with self.assertRaises(RuntimeError):
                client.place_esports_bet(1, 2, 3, 5)

            client.save_cookies({"SESSDATA": "sess1234", "bili_jct": "csrf1234"})

            # Input validation on both endpoints
            with self.assertRaises(ValueError):
                client.place_plaza_bet(1, 1, 0)
            with self.assertRaises(ValueError):
                client.place_plaza_bet(0, 1, 10)
            with self.assertRaises(ValueError):
                client.place_esports_bet(1, 2, 3, 11)  # Exceeds 10-coin esports cap
            with self.assertRaises(ValueError):
                client.place_esports_bet(1, 2, 3, 0)
            with self.assertRaises(ValueError):
                client.place_esports_bet(1, 2, 3, True)  # type: ignore[arg-type]

            # -702 rate-limit retries cleanly on place_plaza_bet
            with (
                mock.patch.object(
                    client,
                    "request_json",
                    side_effect=[{"code": -702, "message": "too fast"}, {"code": 0, "data": {"ok": 1}}],
                ) as req_mock,
                mock.patch.object(bili_client.time, "sleep") as sleep_mock,
            ):
                res = client.place_plaza_bet(100, 1, 10)
                self.assertEqual(res["code"], 0)
                self.assertEqual(req_mock.call_count, 2)
                self.assertEqual(sleep_mock.call_count, 1)

    def test_auth_cookie_parser_qr_png_and_qr_login_error_redaction(self) -> None:
        # Edge cases in cookie parser
        self.assertEqual(parse_cookie_string(""), {})
        self.assertEqual(parse_cookie_string(None), {})  # type: ignore[arg-type]
        parsed = parse_cookie_string("Cookie: SESSDATA=abc==\x00;\r\n bad key=1; bili_jct=xyz123")
        self.assertEqual(parsed, {"SESSDATA": "abc==", "bili_jct": "xyz123"})

        # Pure-Python PNG writer produces valid PNG signature & IEND (works with or without qrcode installed)
        class _FakeQRCode:
            def __init__(self, border: int = 4):
                self.border = border
                self.data = ""

            def add_data(self, url: str) -> None:
                self.data = url

            def make(self, fit: bool = True) -> None:
                pass

            def get_matrix(self):
                return [
                    [True, False, True],
                    [False, True, False],
                    [True, False, True],
                ]

        fake_qr_mod = type("qrcode", (), {"QRCode": _FakeQRCode})
        with tempfile.TemporaryDirectory() as tmp:
            png_file = Path(tmp) / "test_qr.png"
            with mock.patch.dict("sys.modules", {"qrcode": fake_qr_mod}):
                write_qr_png("https://passport.bilibili.com/h5-app/passport/login/scan", png_file, scale=2, border=2)
            raw = png_file.read_bytes()
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertTrue(raw.endswith(b"IEND\xaeB`\x82"))

            with self.assertRaises(ValueError):
                write_qr_png("https://example.com", png_file, scale=0)

            # QR generate failure redacts qrcode_key if present in API response
            client = BiliClient(cookie_path=Path(tmp) / "cookies.json")
            with mock.patch.object(
                client,
                "request_json",
                return_value={"code": -1, "data": {"qrcode_key": "SECRET_QR_KEY_9999"}},
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    auth.interactive_qr_login(client, max_rounds=1)
                self.assertNotIn("SECRET_QR_KEY_9999", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
