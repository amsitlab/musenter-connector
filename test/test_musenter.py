import importlib.util
import io
import json
import os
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


if __name__ == "__main__":
    unittest.main()
