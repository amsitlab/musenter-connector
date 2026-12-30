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
