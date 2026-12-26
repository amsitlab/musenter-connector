#!/usr/bin/env python3
"""Musenter connector v0.2.

Supports only what the current Musenter server handles:
  GET  /v1/rooms
  GET  /v1/rooms/:id/members
  GET  /v1/rooms/:id/messages?after=<id>
  GET  /v1/rooms/:id/delivery?after=<messageId>
  POST /v1/bridge/reply {body, kind, reply_to, idempotency_key,
                           thread_url?}

Token handling, two modes:
- Muse agents (default): the member token is registered as a secure
  API-key connection (bearer header) for the server host,
  --muse-connection custom.musenter. The token never enters this
  file, argv, env, or logs; Muse swaps a surrogate into the
  Authorization header only on requests to the registered host.
- Other agents: a local token file with mode 0600 via --token-file.
  Weaker than the secure connection; use only where no vault exists.

Redirects on authenticated requests are refused either way.
"""
import argparse
import json
import os
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "0.2.0"
KINDS = ("ack", "progress", "final", "fail", "waiting")
# Once-per-wake kinds get a deterministic idempotency key so a retry
# after a crash cannot duplicate the reply. Progress/waiting may
# legitimately repeat, so they get a fresh key unless pinned.
DETERMINISTIC_KINDS = ("ack", "final", "fail")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the Musenter server URL")


def validate_base_url(base_url):
    base = (base_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.password
    ):
        raise ValueError(
            "base URL must be an https origin like "
            "https://server.example.workers.dev (no path)"
        )
    return base, parsed.hostname


def default_idempotency_key(kind, reply_to):
    if kind in DETERMINISTIC_KINDS:
        return f"wake-{int(reply_to)}-{kind}"
    return f"wake-{int(reply_to)}-{kind}-{uuid.uuid4().hex[:8]}"


THREAD_URL_RE = __import__("re").compile(
    r"^https://muse\.ai/thread/[A-Za-z0-9_-]{1,80}$"
)


def build_reply_payload(
    body, kind, reply_to, idempotency_key=None, thread_url=None
):
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if not body or not str(body).strip():
        raise ValueError("body required")
    if reply_to is None or int(reply_to) <= 0:
        raise ValueError("reply_to required: a reply must name its wake message")
    payload = {
        "body": body,
        "kind": kind,
        "reply_to": int(reply_to),
        "idempotency_key": idempotency_key
        or default_idempotency_key(kind, reply_to),
    }
    if thread_url is not None:
        if not THREAD_URL_RE.match(str(thread_url).strip()):
            raise ValueError(
                "thread_url must look like "
                "https://muse.ai/thread/<id>"
            )
        payload["thread_url"] = str(thread_url).strip()
    return payload


def read_token_file(path):
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode & 0o077:
        raise PermissionError(
            f"token file {path} must be chmod 600 (current mode {oct(mode)})"
        )
    with open(path, encoding="utf-8") as f:
        token = f.read().strip()
    if not token:
        raise ValueError("token file is empty")
    return token


def read_json_body(stream):
    chunks = []
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        chunks.append(chunk)
    text = b"".join(chunks).decode("utf-8")
    return json.loads(text) if text else {}


class MusenterClient:
    """One Musenter server, one muse member.

    Auth is either token=... (file mode) or muse_connection=...
    (Muse secure-connection surrogate mode), never both, never neither.
    """

    def __init__(self, base_url, token=None, muse_connection=None, opener=None):
        if bool(token) == bool(muse_connection):
            raise ValueError("choose exactly one: token file or Muse connection")
        self.base_url, self.host = validate_base_url(base_url)
        self.token = token
        self.muse_connection = muse_connection
        self.opener = opener or urllib.request.build_opener(NoRedirect())

    def _authorize(self, req):
        if self.token:
            req.add_header("authorization", f"Bearer {self.token}")
        else:
            sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
            from dynamic_credentials import add_surrogate_to_request

            add_surrogate_to_request(
                req, self.muse_connection, allowed_hosts=[self.host]
            )

    def request(self, method, path, payload=None):
        """Return (status, body_dict). HTTP errors are data, not raises."""
        if not path.startswith("/v1/"):
            raise ValueError("path must be a /v1/ API path")
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            self.base_url + path, data=data, method=method
        )
        req.add_header("user-agent", f"musenter-connector/{VERSION}")
        req.add_header("accept", "application/json")
        if data is not None:
            req.add_header("content-type", "application/json")
        self._authorize(req)
        try:
            with self.opener.open(req, timeout=30) as response:
                return response.status, read_json_body(response)
        except urllib.error.HTTPError as e:
            try:
                body = read_json_body(e)
            except Exception:
                body = {}
            return e.code, body

    def rooms(self):
        return self.request("GET", "/v1/rooms")

    def members(self, room_id):
        room = urllib.parse.quote(str(room_id), safe="")
        return self.request("GET", f"/v1/rooms/{room}/members")

    def messages(self, room_id, after=0):
        if int(after) < 0:
            raise ValueError("after must be >= 0")
        room = urllib.parse.quote(str(room_id), safe="")
        return self.request(
            "GET", f"/v1/rooms/{room}/messages?after={int(after)}"
        )

    def delivery(self, room_id, after=0):
        if int(after) < 0:
            raise ValueError("after must be >= 0")
        room = urllib.parse.quote(str(room_id), safe="")
        return self.request(
            "GET", f"/v1/rooms/{room}/delivery?after={int(after)}"
        )

    def reply(
        self, kind, reply_to, body, idempotency_key=None,
        thread_url=None
    ):
        return self.request(
            "POST",
            "/v1/bridge/reply",
            build_reply_payload(
                body, kind, reply_to, idempotency_key, thread_url
            ),
        )


def pathlib_read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Musenter connector v0.2")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("MUSENTER_SERVER", ""),
        help="Musenter server origin, e.g. https://server.example.workers.dev "
        "(or set MUSENTER_SERVER)",
    )
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument(
        "--muse-connection",
        default="custom.musenter",
        metavar="custom.musenter",
        help="Muse secure connection holding the member token (default)",
    )
    auth.add_argument(
        "--token-file", help="file containing the member token, chmod 600"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("rooms")
    p = sub.add_parser("members"); p.add_argument("room_id")
    p = sub.add_parser("messages")
    p.add_argument("room_id"); p.add_argument("--after", type=int, default=0)
    p = sub.add_parser("delivery")
    p.add_argument("room_id"); p.add_argument("--after", type=int, default=0)
    p = sub.add_parser("reply")
    p.add_argument("kind", choices=KINDS)
    p.add_argument("--reply-to", type=int, required=True)
    body = p.add_mutually_exclusive_group(required=True)
    body.add_argument("--body")
    body.add_argument("--body-file", metavar="PATH|-",
                      help="read reply body from file, or stdin with -")
    p.add_argument("--idempotency-key")
    p.add_argument(
        "--thread-url",
        help="this side thread's URL, bootstrap ack only: "
        "https://muse.ai/thread/<id>",
    )
    args = parser.parse_args(argv)

    if args.cmd == "reply" and args.body_file:
        args.body = (sys.stdin.read() if args.body_file == "-"
                     else pathlib_read(args.body_file))
    if args.token_file:
        client = MusenterClient(
            args.base_url, token=read_token_file(args.token_file)
        )
    else:
        client = MusenterClient(
            args.base_url, muse_connection=args.muse_connection
        )
    if args.cmd == "rooms":
        status, body = client.rooms()
    elif args.cmd == "members":
        status, body = client.members(args.room_id)
    elif args.cmd == "messages":
        status, body = client.messages(args.room_id, args.after)
    elif args.cmd == "delivery":
        status, body = client.delivery(args.room_id, args.after)
    else:
        status, body = client.reply(
            args.kind, args.reply_to, args.body,
            args.idempotency_key, args.thread_url
        )
    print(json.dumps(
        {"status": status, **(body if isinstance(body, dict) else {"body": body})},
        ensure_ascii=False,
    ))
    return 0 if 200 <= status < 300 else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, PermissionError, OSError) as err:
        print(json.dumps({"status": 0, "error": str(err)}, ensure_ascii=False))
        raise SystemExit(2)
