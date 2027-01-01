import contextlib
import datetime
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest

BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "musenter.py")
spec = importlib.util.spec_from_file_location("musenter", BIN)
musenter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(musenter)


class FakeResponse(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FakeOpener:
    def __init__(self):
        self.calls = []

    def open(self, req, timeout=None):
        self.calls.append(req)
        return FakeResponse(json.dumps({"ok": True}).encode())


class ConnectorTest(unittest.TestCase):
    def test_reply_payload_requires_reply_to_and_valid_kind(self):
        with self.assertRaises(ValueError):
            musenter.build_reply_payload("hi", "final", None)
        with self.assertRaises(ValueError):
            musenter.build_reply_payload("hi", "final", 0)
        with self.assertRaises(ValueError):
            musenter.build_reply_payload("   ", "final", 1)
        with self.assertRaises(ValueError):
            musenter.build_reply_payload("hi", "bogus", 1)

    def test_thread_url_bootstrap_ack(self):
        payload = musenter.build_reply_payload(
            "diterima", "ack", 7,
            thread_url="https://muse.ai/thread/abc-123_X",
        )
        self.assertEqual(
            payload["thread_url"],
            "https://muse.ai/thread/abc-123_X",
        )
        self.assertNotIn(
            "thread_url",
            musenter.build_reply_payload("hi", "ack", 7),
        )
        for bad in (
            "https://evil.example/thread/abc",
            "https://muse.ai/thread/",
            "https://muse.ai/thread/a/b",
            "muse.ai/thread/abc",
        ):
            with self.assertRaises(ValueError):
                musenter.build_reply_payload(
                    "hi", "ack", 7, thread_url=bad
                )

    def test_idempotency_key_deterministic_for_once_per_wake_kinds(self):
        for kind in ("ack", "final", "fail"):
            a = musenter.build_reply_payload("hi", kind, 222)["idempotency_key"]
            b = musenter.build_reply_payload("hi", kind, 222)["idempotency_key"]
            self.assertEqual(a, b)
            self.assertEqual(a, f"wake-222-{kind}")
        p1 = musenter.build_reply_payload("hi", "progress", 222)["idempotency_key"]
        p2 = musenter.build_reply_payload("hi", "progress", 222)["idempotency_key"]
        self.assertNotEqual(p1, p2)

    def test_bell_payload_is_signal_only_without_body(self):
        for kind in ("approval", "secure"):
            payload = musenter.build_bell_payload(kind, 222)
            self.assertEqual(payload["kind"], kind)
            self.assertEqual(payload["reply_to"], 222)
            self.assertNotIn("body", payload)
            self.assertTrue(
                payload["idempotency_key"].startswith(f"wake-222-{kind}-")
            )
        # A wake can raise several cards: fresh key per bell.
        a = musenter.build_bell_payload("approval", 222)["idempotency_key"]
        b = musenter.build_bell_payload("approval", 222)["idempotency_key"]
        self.assertNotEqual(a, b)
        # Pinned key passes through.
        payload = musenter.build_bell_payload(
            "secure", 7, idempotency_key="pinned-1"
        )
        self.assertEqual(payload["idempotency_key"], "pinned-1")
        for bad_kind, bad_reply_to in (
            ("final", 222), ("waiting", 222), ("bogus", 222),
            ("approval", None), ("secure", 0),
        ):
            with self.assertRaises(ValueError):
                musenter.build_bell_payload(bad_kind, bad_reply_to)
        # Bell kinds are not reply kinds: reply still requires a body kind.
        with self.assertRaises(ValueError):
            musenter.build_reply_payload("hi", "approval", 222)

    def test_bell_client_posts_without_body_or_quota(self):
        opener = FakeOpener()
        quota_calls = []
        client = musenter.MusenterClient(
            "https://server.example.workers.dev",
            token="mst_test",
            opener=opener,
            quota_fetcher=lambda: quota_calls.append(1),
        )
        status, body = client.bell("secure", 222)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(quota_calls, [])
        req = opener.calls[0]
        self.assertTrue(req.full_url.endswith("/v1/bridge/reply"))
        sent = json.loads(req.data.decode())
        self.assertEqual(sent["kind"], "secure")
        self.assertEqual(sent["reply_to"], 222)
        self.assertNotIn("body", sent)
        self.assertNotIn("quota_info", sent)

    def test_cli_bell_needs_no_body(self):
        calls = []

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def bell(self, kind, reply_to, idempotency_key=None):
                calls.append((kind, reply_to, idempotency_key))
                return 202, {"bell": kind, "wake_id": 9}

        original_client = musenter.MusenterClient
        original_token = musenter.read_token_file
        musenter.MusenterClient = FakeClient
        musenter.read_token_file = lambda path: "mst_test"
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = musenter.main([
                    "--base-url", "https://server.example.workers.dev",
                    "--token-file", "unused",
                    "bell", "approval", "--reply-to", "222",
                ])
        finally:
            musenter.MusenterClient = original_client
            musenter.read_token_file = original_token
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("approval", 222, None)])
        printed = json.loads(out.getvalue())
        self.assertEqual(
            printed, {"status": 202, "bell": "approval", "wake_id": 9}
        )

    def test_reply_sends_bearer_user_agent_and_returns_status(self):
        opener = FakeOpener()
        client = musenter.MusenterClient(
            "https://server.example.workers.dev",
            token="mst_test",
            opener=opener,
            quota_fetcher=lambda: None,
        )
        status, body = client.reply("final", 222, "done")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        req = opener.calls[0]
        self.assertEqual(req.get_header("Authorization"), "Bearer mst_test")
        self.assertTrue(
            req.get_header("User-agent").startswith("musenter-connector/")
        )
        sent = json.loads(req.data.decode())
        self.assertEqual(sent["idempotency_key"], "wake-222-final")

    def test_base_url_must_be_https_origin_without_path(self):
        for bad in (
            "http://server.example.workers.dev",
            "https://server.example.workers.dev/v1",
            "https://server.example.workers.dev?x=1",
            "not-a-url",
        ):
            with self.assertRaises(ValueError):
                musenter.validate_base_url(bad)
        base, host = musenter.validate_base_url(
            "https://server.example.workers.dev/"
        )
        self.assertEqual(host, "server.example.workers.dev")

    def test_room_id_is_quoted_and_after_validated(self):
        opener = FakeOpener()
        client = musenter.MusenterClient(
            "https://server.example.workers.dev",
            token="mst_test",
            opener=opener,
        )
        client.messages("room/with slash", after=5)
        self.assertIn("room%2Fwith%20slash", opener.calls[0].full_url)
        with self.assertRaises(ValueError):
            client.messages("room_x", after=-1)
        with self.assertRaises(ValueError):
            client.delivery("room_x", after=-1)

    def test_exactly_one_auth_mode_is_required(self):
        with self.assertRaises(ValueError):
            musenter.MusenterClient(
                "https://server.example.workers.dev",
                token="mst_test",
                muse_connection="custom.musenter",
            )
        with self.assertRaises(ValueError):
            musenter.MusenterClient("https://server.example.workers.dev")

    def test_token_file_must_be_0600(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write("mst_test\n")
            path = f.name
        try:
            os.chmod(path, 0o644)
            with self.assertRaises(PermissionError):
                musenter.read_token_file(path)
            os.chmod(path, 0o600)
            self.assertEqual(musenter.read_token_file(path), "mst_test")
        finally:
            os.unlink(path)


def epoch(year, month, day, hour, minute, offset_hours=0):
    tz = datetime.timezone(datetime.timedelta(hours=offset_hours))
    return int(datetime.datetime(
        year, month, day, hour, minute, tzinfo=tz
    ).timestamp())


# Fixed "now" for quota tests: 2026-12-30 05:00 UTC, so January
# resets must roll into 2027.
QUOTA_NOW = epoch(2026, 12, 30, 5, 0)


class QuotaParseTest(unittest.TestCase):
    def parse(self, text, timezone_iana=""):
        return musenter.parse_quota_snapshot(
            text, now=QUOTA_NOW, timezone_iana=timezone_iana
        )

    def test_probe_sample_tokyo_english_additional_line(self):
        snap = self.parse(
            "The user does not have a subscription.\n"
            "Usage: 1% of free weekly limit.\n"
            "Weekly limit resets Jan 4 at 1:07 AM JST\n"
            "Additional tokens: 0% used (14B tokens left)\n"
        )
        self.assertEqual(snap, {
            "weekly_remaining_pct": 99,
            "weekly_reset_at": epoch(2027, 1, 4, 1, 7, 9),
            "session_remaining_pct": 100,
            "session_reset_at": None,
            "additional_remaining_tokens": 14_000_000_000,
            "additional_remaining_raw": None,
        })

    def test_probe_sample_singapore_numeric_offset(self):
        snap = self.parse(
            "Usage: 9% of free weekly limit.\n"
            "Weekly limit resets Jan 1 at 8:49 PM +08\n"
            "Additional tokens: 0% used (7B tokens left)\n"
        )
        self.assertEqual(snap["weekly_remaining_pct"], 91)
        self.assertEqual(
            snap["weekly_reset_at"], epoch(2027, 1, 1, 20, 49, 8)
        )
        self.assertEqual(snap["session_remaining_pct"], 100)
        self.assertIsNone(snap["session_reset_at"])
        self.assertEqual(snap["additional_remaining_tokens"], 7_000_000_000)
        self.assertIsNone(snap["additional_remaining_raw"])

    def test_decimal_comma_and_wib(self):
        snap = self.parse(
            "Usage: 42,5% of free weekly limit.\n"
            "Weekly limit resets Jan 5 at 7:49 PM WIB\n"
            "Token tambahan: 10% terpakai (sisa 7,5 miliar token)\n"
        )
        self.assertEqual(snap["weekly_remaining_pct"], 57.5)
        self.assertEqual(
            snap["weekly_reset_at"], epoch(2027, 1, 5, 19, 49, 7)
        )
        self.assertEqual(snap["session_remaining_pct"], 90)
        self.assertEqual(snap["additional_remaining_tokens"], 7_500_000_000)
        self.assertIsNone(snap["additional_remaining_raw"])

    def test_second_reset_fills_session_reset(self):
        snap = self.parse(
            "Usage: 63% of free weekly limit.\n"
            "Weekly limit resets Dec 30 at 11:05 AM UTC\n"
            "Session: 25% used\n"
            "Session resets Dec 30 at 6:00 PM UTC\n"
        )
        self.assertEqual(snap, {
            "weekly_remaining_pct": 37,
            "weekly_reset_at": epoch(2026, 12, 30, 11, 5),
            "session_remaining_pct": 75,
            "session_reset_at": epoch(2026, 12, 30, 18, 0),
            # A second reset line is not an additional amount:
            # its date/time numbers must not become a raw fragment.
            "additional_remaining_tokens": None,
            "additional_remaining_raw": None,
        })

    def test_24_hour_reset_without_ampm(self):
        snap = self.parse(
            "Usage: 10%\nWeekly limit resets Jan 2 at 13:07 JST\n"
        )
        self.assertEqual(
            snap["weekly_reset_at"], epoch(2027, 1, 2, 13, 7, 9)
        )

    def test_unknown_timezone_keeps_percent_drops_reset(self):
        snap = self.parse(
            "Usage: 20%\n"
            "Weekly limit resets Jan 4 at 8:00 AM XYZ\n"
            "Additional: 5% used\n"
        )
        self.assertEqual(snap["weekly_remaining_pct"], 80)
        self.assertIsNone(snap["weekly_reset_at"])
        self.assertEqual(snap["session_remaining_pct"], 95)

    def test_ambiguous_cst_needs_matching_iana_zone(self):
        text = (
            "Usage: 15%\n"
            "Weekly limit resets Jan 3 at 9:00 AM CST\n"
            "Additional: 3% used\n"
        )
        self.assertIsNone(self.parse(text)["weekly_reset_at"])
        self.assertIsNone(
            self.parse(text, "Asia/Tokyo")["weekly_reset_at"]
        )
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo("Asia/Shanghai")
            ZoneInfo("America/Chicago")
        except Exception:
            self.skipTest("no tzdata for ZoneInfo")
        self.assertEqual(
            self.parse(text, "Asia/Shanghai")["weekly_reset_at"],
            epoch(2027, 1, 3, 9, 0, 8),
        )
        self.assertEqual(
            self.parse(text, "America/Chicago")["weekly_reset_at"],
            epoch(2027, 1, 3, 9, 0, -6),
        )

    def test_garbage_and_out_of_range_percent(self):
        self.assertIsNone(self.parse("no numbers here"))
        self.assertIsNone(self.parse(""))
        self.assertIsNone(self.parse(None))
        snap = self.parse(
            "Usage: 150%\n"
            "Weekly limit resets Jan 4 at 1:07 AM JST\n"
            "Additional: 10% used\n"
        )
        self.assertIsNone(snap["weekly_remaining_pct"])
        self.assertEqual(snap["session_remaining_pct"], 90)
        self.assertEqual(
            snap["weekly_reset_at"], epoch(2027, 1, 4, 1, 7, 9)
        )


class AdditionalRemainingTest(unittest.TestCase):
    """additional_remaining_tokens/raw from the probe unit maps."""

    def parse(self, text, timezone_iana=""):
        return musenter.parse_quota_snapshot(
            text, now=QUOTA_NOW, timezone_iana=timezone_iana
        )

    def amount(self, text, timezone_iana=""):
        snap = self.parse(text, timezone_iana)
        return (snap["additional_remaining_tokens"],
                snap["additional_remaining_raw"])

    def test_version_is_0_4_0(self):
        self.assertEqual(musenter.VERSION, "0.4.0")

    def test_probe_samples_convert_to_int(self):
        cases = [
            # English word unit, UTC category.
            ("Usage: 63%\n"
             "Weekly limit resets Dec 30 at 11:05 AM UTC\n"
             "Additional tokens: 25% used (1.2 billion tokens left)\n",
             "", 1_200_000_000),
            # Japanese full grouped number, no unit.
            ("Usage: 5%\n"
             "Weekly limit resets Jan 3 at 9:00 AM JST\n"
             "追加のトークン: 3%使用済み(残り6,500,000,000トークン)\n",
             "", 6_500_000_000),
            # Korean 억 (10^8), KST category.
            ("Usage: 12%\n"
             "Weekly limit resets Jan 3 at 10:00 AM KST\n"
             "추가 토큰: 3% 사용됨(남은 토큰 70억)\n",
             "", 7_000_000_000),
            # Chinese 亿 (10^8), CST category via IANA zone.
            ("Usage: 15%\n"
             "Weekly limit resets Jan 3 at 9:00 AM CST\n"
             "额外代币：3%已使用（剩余70亿）\n",
             "Asia/Shanghai", 7_000_000_000),
            # US CST stays English.
            ("Usage: 15%\n"
             "Weekly limit resets Jan 3 at 9:00 AM CST\n"
             "Additional tokens: 3% used (1.2 billion tokens left)\n",
             "America/Chicago", 1_200_000_000),
            # Unregistered timezone: union fallback still converts.
            ("Usage: 20%\n"
             "Weekly limit resets Jan 4 at 8:00 AM XYZ\n"
             "Token tambahan: 5% terpakai (sisa 2 miliar token)\n",
             "", 2_000_000_000),
            # Malay bilion, MYT/IANA category.
            ("Usage: 20%\n"
             "Weekly limit resets Jan 4 at 8:00 AM MYT\n"
             "Token tambahan: 5% digunakan (baki 2 bilion token)\n",
             "Asia/Kuala_Lumpur", 2_000_000_000),
            # Japanese 万 / Korean 만 (10^4).
            ("Usage: 5%\n"
             "Weekly limit resets Jan 3 at 9:00 AM JST\n"
             "追加: 3%使用済み(残り70万トークン)\n",
             "", 700_000),
            ("Usage: 5%\n"
             "Weekly limit resets Jan 3 at 9:00 AM KST\n"
             "추가: 3% 사용됨(남은 토큰 70만)\n",
             "", 700_000),
            # Indonesian juta/ribu and English abbreviations.
            ("Usage: 10%\n"
             "Weekly limit resets Jan 5 at 7:49 PM WIB\n"
             "Token tambahan: 10% terpakai (sisa 3,5 juta token)\n",
             "", 3_500_000),
            ("Usage: 10%\n"
             "Weekly limit resets Jan 5 at 7:49 PM WIB\n"
             "Token tambahan: 10% terpakai (sisa 250 ribu token)\n",
             "", 250_000),
            ("Usage: 10%\n"
             "Weekly limit resets Jan 5 at 7:49 PM UTC\n"
             "Additional tokens: 10% used (3.5M tokens left)\n",
             "", 3_500_000),
            # Plain integer against the token word, and zero.
            ("Usage: 5%\n"
             "Weekly limit resets Jan 3 at 9:00 AM JST\n"
             "Additional tokens: 3% used (5000 tokens left)\n",
             "", 5000),
            ("Usage: 5%\n"
             "Weekly limit resets Jan 3 at 9:00 AM JST\n"
             "Additional tokens: 100% used (0 tokens left)\n",
             "", 0),
        ]
        for text, timezone_iana, expected in cases:
            with self.subTest(expected=expected, tz=timezone_iana):
                self.assertEqual(
                    self.amount(text, timezone_iana), (expected, None)
                )

    def test_english_units_merge_into_non_english_category(self):
        # Proven probe case: Tokyo timezone, English amount line.
        self.assertEqual(
            self.amount(
                "Usage: 1%\n"
                "Weekly limit resets Jan 4 at 1:07 AM JST\n"
                "Additional tokens: 0% used (14B tokens left)\n",
                "Asia/Tokyo",
            ),
            (14_000_000_000, None),
        )

    def test_unrecognized_unit_keeps_short_raw_fragment(self):
        cases = [
            ("Usage: 1%\n"
             "Weekly limit resets Jan 4 at 1:07 AM JST\n"
             "Additional tokens: 0% used (14Q tokens left)\n",
             "", "14Q"),
            ("Usage: 42,5%\n"
             "Weekly limit resets Jan 5 at 7:49 PM WIB\n"
             "Token tambahan: 10% terpakai (sisa 7,5 kuadriliun token)\n",
             "", "7,5 kuadriliun"),
            ("Usage: 5%\n"
             "Weekly limit resets Jan 3 at 9:00 AM JST\n"
             "追加のトークン: 3%使用済み(残り70兆トークン)\n",
             "", "70兆"),
            ("Usage: 12%\n"
             "Weekly limit resets Jan 3 at 10:00 AM KST\n"
             "추가 토큰: 3% 사용됨(남은 토큰 70조)\n",
             "", "70조"),
            # Compound units are not misconverted from part one.
            ("Usage: 15%\n"
             "Weekly limit resets Jan 3 at 9:00 AM CST\n"
             "额外代币：3%已使用（剩余70万亿）\n",
             "Asia/Shanghai", "70万亿"),
            ("Usage: 10%\n"
             "Weekly limit resets Jan 5 at 7:49 PM WIB\n"
             "Token tambahan: 10% terpakai (sisa 2 ribu juta token)\n",
             "", "2 ribu juta"),
            # Amount present without any percentage line.
            ("Additional tokens: 14Q tokens left\n", "", "14Q"),
        ]
        for text, timezone_iana, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(
                    self.amount(text, timezone_iana), (None, expected)
                )

    def test_no_additional_amount_is_both_null(self):
        cases = [
            # No additional bucket at all.
            "Usage: 91%\nWeekly limit resets Jan 2 at 12:00 PM JST\n",
            # Additional percentage but no amount.
            "Usage: 20%\n"
            "Weekly limit resets Jan 4 at 8:00 AM XYZ\n"
            "Additional: 5% used\n",
            # Duration after the second percentage is not an amount.
            "Usage: 20%\n"
            "Weekly limit resets Jan 4 at 8:00 AM UTC\n"
            "Additional: 5% used, resets in 3 days\n",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertEqual(self.amount(text), (None, None))

    def test_normalize_sanitizes_tokens_and_raw(self):
        def quota(**extra):
            payload = musenter.build_reply_payload(
                "done", "final", 222,
                quota={"weekly_remaining_pct": 99, **extra},
            )
            return payload["quota_info"]

        # Converted integer wins; raw is dropped beside it.
        snap = quota(additional_remaining_tokens=14_000_000_000,
                     additional_remaining_raw="14Q")
        self.assertEqual(snap["additional_remaining_tokens"], 14_000_000_000)
        self.assertIsNone(snap["additional_remaining_raw"])
        # Short raw fragment survives alone.
        snap = quota(additional_remaining_tokens=None,
                     additional_remaining_raw="  14Q ")
        self.assertIsNone(snap["additional_remaining_tokens"])
        self.assertEqual(snap["additional_remaining_raw"], "14Q")
        # Negative/bool/huge tokens and sentence-like raw drop out.
        for extra in (
            {"additional_remaining_tokens": -5},
            {"additional_remaining_tokens": True},
            {"additional_remaining_tokens": 10**18},
            {"additional_remaining_raw": "the whole raw output here"},
            {"additional_remaining_raw": "14Q tokens left over"},
            {"additional_remaining_raw": "x" * 40},
            {"additional_remaining_raw": 14},
        ):
            snap = quota(**extra)
            self.assertIsNone(snap["additional_remaining_tokens"])
            self.assertIsNone(snap["additional_remaining_raw"])


class FakeQuotaResult:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


class QuotaFetchTest(unittest.TestCase):
    SAMPLE = (
        "Usage: 1% of free weekly limit.\n"
        "Weekly limit resets Jan 4 at 1:07 AM JST\n"
        "Additional tokens: 0% used (14B tokens left)\n"
    )

    def test_fetch_success_uses_short_timeout_once(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return FakeQuotaResult(0, self.SAMPLE)

        snap = musenter.fetch_quota_snapshot(
            runner=runner, now=QUOTA_NOW, environ={}
        )
        self.assertEqual(snap["weekly_remaining_pct"], 99)
        self.assertEqual(snap["additional_remaining_tokens"], 14_000_000_000)
        self.assertIsNone(snap["additional_remaining_raw"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["subscription-status", "status"])
        self.assertEqual(
            calls[0][1]["timeout"], musenter.QUOTA_TIMEOUT_SECONDS
        )
        self.assertLessEqual(calls[0][1]["timeout"], 3)

    def test_fetch_failures_return_none_without_retry(self):
        def timeout_runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        def missing_runner(argv, **kwargs):
            raise FileNotFoundError(argv[0])

        for runner in (timeout_runner, missing_runner):
            self.assertIsNone(musenter.fetch_quota_snapshot(
                runner=runner, now=QUOTA_NOW, environ={}
            ))
        self.assertIsNone(musenter.fetch_quota_snapshot(
            runner=lambda argv, **kw: FakeQuotaResult(1, self.SAMPLE),
            now=QUOTA_NOW, environ={},
        ))
        self.assertIsNone(musenter.fetch_quota_snapshot(
            runner=lambda argv, **kw: FakeQuotaResult(0, "garbage"),
            now=QUOTA_NOW, environ={},
        ))

    def test_fetch_opt_out_never_runs_command(self):
        def runner(argv, **kwargs):
            raise AssertionError("must not run")

        for value in ("0", "off", "OFF", "no", "false"):
            self.assertIsNone(musenter.fetch_quota_snapshot(
                runner=runner, now=QUOTA_NOW,
                environ={"MUSENTER_QUOTA": value},
            ))


class QuotaPiggybackTest(unittest.TestCase):
    SNAPSHOT = {
        "weekly_remaining_pct": 99,
        "weekly_reset_at": epoch(2027, 1, 4, 1, 7, 9),
        "session_remaining_pct": 100,
        "session_reset_at": None,
        "additional_remaining_tokens": 14_000_000_000,
        "additional_remaining_raw": None,
    }

    def client(self, opener, quota_fetcher):
        return musenter.MusenterClient(
            "https://server.example.workers.dev",
            token="mst_test",
            opener=opener,
            quota_fetcher=quota_fetcher,
        )

    def sent(self, opener):
        return json.loads(opener.calls[-1].data.decode())

    def test_final_attaches_quota(self):
        opener = FakeOpener()
        client = self.client(opener, lambda: dict(self.SNAPSHOT))
        status, _ = client.reply("final", 222, "done")
        self.assertEqual(status, 200)
        self.assertEqual(self.sent(opener)["quota_info"], self.SNAPSHOT)
        self.assertNotIn("quota", self.sent(opener))

    def test_only_final_fetches_quota(self):
        calls = []

        def fetcher():
            calls.append(1)
            return dict(self.SNAPSHOT)

        opener = FakeOpener()
        client = self.client(opener, fetcher)
        for kind in ("ack", "progress", "fail", "waiting"):
            client.reply(kind, 222, "x")
            self.assertNotIn("quota_info", self.sent(opener))
        self.assertEqual(calls, [])

    def test_quota_failure_never_blocks_final(self):
        def raising():
            raise RuntimeError("boom")

        for fetcher in (raising, lambda: None, lambda: "junk",
                        lambda: {"weekly_remaining_pct": "high"}):
            opener = FakeOpener()
            client = self.client(opener, fetcher)
            status, _ = client.reply("final", 222, "done")
            self.assertEqual(status, 200)
            self.assertNotIn("quota_info", self.sent(opener))

    def test_payload_normalizes_quota_and_drops_extra_keys(self):
        payload = musenter.build_reply_payload(
            "done", "final", 222,
            quota={
                "weekly_remaining_pct": 57.5,
                "weekly_reset_at": 1798992420,
                "session_remaining_pct": 101,
                "session_reset_at": -5,
                "raw": "must not be sent",
            },
        )
        self.assertEqual(payload["quota_info"], {
            "weekly_remaining_pct": 57.5,
            "weekly_reset_at": 1798992420,
            "session_remaining_pct": None,
            "session_reset_at": None,
            "additional_remaining_tokens": None,
            "additional_remaining_raw": None,
        })

    def test_cli_strips_quota_from_server_body(self):
        snapshot = dict(self.SNAPSHOT)

        class FakeClient:
            def __init__(self, *args, **kwargs):
                pass

            def reply(self, *args):
                return 200, {"ok": True, "quota_info": snapshot}

        original_client = musenter.MusenterClient
        original_token = musenter.read_token_file
        musenter.MusenterClient = FakeClient
        musenter.read_token_file = lambda path: "mst_test"
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = musenter.main([
                    "--base-url", "https://server.example.workers.dev",
                    "--token-file", "unused",
                    "reply", "final", "--reply-to", "222",
                    "--body", "done",
                ])
        finally:
            musenter.MusenterClient = original_client
            musenter.read_token_file = original_token
        self.assertEqual(code, 0)
        printed = json.loads(out.getvalue())
        self.assertEqual(printed, {"status": 200, "ok": True})


if __name__ == "__main__":
    unittest.main()
