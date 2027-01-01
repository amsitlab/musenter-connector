#!/usr/bin/env python3
"""Musenter connector v0.4.0.

Supports only what the current Musenter server handles:
  GET  /v1/rooms
  GET  /v1/rooms/:id/members
  GET  /v1/rooms/:id/messages?after=<id>
  GET  /v1/rooms/:id/delivery?after=<messageId>
  POST /v1/bridge/reply {body, kind, reply_to, idempotency_key,
                           thread_url?, quota_info?}
  POST /v1/bridge/reply {kind: approval|secure, reply_to,
                           idempotency_key}   (bell, no body)

Approval/secure bells: before waiting on an owner card, the agent
rings `bell approval` (allow/deny card) or `bell secure` (Secure
Store card) against the wake message. A bell is a signal like ack,
not a message: it carries no body, so card text and secrets never
travel this path, and it does not close the wake.

Quota piggyback: a `final` reply best-effort runs the local
`subscription-status status` command, parses only numbers out of
its output (percentages and reset times, in order, without relying
on labels in any language, plus the additional-token amount left
converted to an integer token count), and attaches them as a
`quota_info` snapshot. The raw output is never printed, logged,
or sent; the agent does not read it. The one exception is a short
amount fragment (for example "14Q") sent as
`additional_remaining_raw` when an additional-token amount is
present but its unit is not recognized, so the owner UI can still
show something honest instead of a guessed number. Any quota
failure, timeout, or parse error simply sends the final without a
snapshot: quota must never fail or materially delay the reply,
and is never retried. Set MUSENTER_QUOTA=0 in the environment to
opt out entirely.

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
import datetime
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "0.4.0"
KINDS = ("ack", "progress", "final", "fail", "waiting")
# Bell kinds share the bridge endpoint but are not replies: no body,
# no bubble, wake stays open. Rung before waiting on an owner card.
BELL_KINDS = ("approval", "secure")
# Once-per-wake kinds get a deterministic idempotency key so a retry
# after a crash cannot duplicate the reply. Progress/waiting and
# bells may legitimately repeat (a wake can raise several cards),
# so they get a fresh key unless pinned.
DETERMINISTIC_KINDS = ("ack", "final", "fail")

# --- Quota snapshot -------------------------------------------------
# Contract with the server: on `final`, attach
#   quota_info: {weekly_remaining_pct, weekly_reset_at,
#           session_remaining_pct, session_reset_at,
#           additional_remaining_tokens, additional_remaining_raw}
# Percentages are remaining (0-100), resets are epoch seconds UTC.
# additional_remaining_tokens is the additional-token amount left
# as an integer token count, converted from its written unit
# (14B -> 14000000000), so the owner UI can derive the bucket
# total from it and session_remaining_pct. When an amount is
# present but its unit is not recognized, tokens stays null and
# additional_remaining_raw carries only the short amount fragment
# as written (for example "14Q" or "70兆"); when no additional
# amount is present both are null, and raw is null whenever the
# integer conversion succeeded. Any field may be null when the
# local output does not carry it (for example the
# additional-token bucket has no reset line); the whole
# `quota_info` field is omitted when nothing parsed.
#
# Parsing is language-neutral, following the quota probe: labels
# are never matched. Percentages in order are weekly, then the
# second bucket (additional tokens in current output, carried in
# the contract's session_* fields); reset datetimes in order are
# weekly, then the second bucket. Percentages in the output are
# "used", so remaining = 100 - used.
QUOTA_TIMEOUT_SECONDS = 2.0
QUOTA_PCT_FIELDS = ("weekly_remaining_pct", "session_remaining_pct")
QUOTA_RESET_FIELDS = ("weekly_reset_at", "session_reset_at")
_QUOTA_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "mei": 5,
    "jun": 6, "jul": 7, "aug": 8, "agu": 8, "sep": 9, "oct": 10,
    "okt": 10, "nov": 11, "dec": 12, "des": 12,
}
_QUOTA_PERCENT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")
_QUOTA_RESET_RE = re.compile(
    r"([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?\s+at\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?\s*"
    # Timezone token: abbreviation (JST) or numeric offset (+08).
    r"([A-Za-z]{2,5}|[+-]\d{2}(?::?\d{2})?)",
    re.IGNORECASE,
)
# Fixed UTC offsets in minutes for unambiguous abbreviations.
# Ambiguous ones (CST = China/US Central, IST, BST, AST) are
# deliberately absent: they resolve only when the IANA zone in
# the TZ environment actually reports that abbreviation, and
# otherwise the reset stays null instead of guessing an epoch.
_QUOTA_TZ_OFFSET_MINUTES = {
    "UTC": 0, "GMT": 0,
    "WIB": 420, "ICT": 420,
    "WITA": 480, "MYT": 480, "SGT": 480, "HKT": 480, "PHT": 480,
    "AWST": 480, "CHST": 600,
    "WIT": 540, "JST": 540, "KST": 540,
    "ACST": 570, "AEST": 600, "ACDT": 630, "AEDT": 660,
    "NZST": 720, "NZDT": 780,
    "CET": 60, "CEST": 120, "EET": 120, "EEST": 180,
    "MSK": 180, "TRT": 180, "GST": 240, "PKT": 300,
    "EST": -300, "EDT": -240, "CDT": -300,
    "MST": -420, "MDT": -360, "PST": -480, "PDT": -420,
    "AKST": -540, "AKDT": -480, "HST": -600, "SST": -660,
}
# Additional-token amount units, grouped by timezone category
# exactly as in the quota probe, because the language of the
# additional-token line follows the account timezone. The
# category is chosen from the IANA name in the TZ environment
# when known, else from the timezone token on the reset line,
# else the union of every unit as fallback. English units are
# always merged into the chosen category: the backend can write
# that line in English even for a non-English timezone (proven
# with TZ=Asia/Tokyo and "14B tokens left"). Adding a timezone
# only means adding an entry to the maps below.
_QUOTA_UNITS_ID = {"miliar": 10**9, "milyar": 10**9, "juta": 10**6,
                   "ribu": 10**3}
_QUOTA_UNITS_EN = {
    "billion": 10**9, "million": 10**6, "thousand": 10**3,
    "b": 10**9, "m": 10**6, "k": 10**3,
}
_QUOTA_UNITS_JA = {"億": 10**8, "万": 10**4}
_QUOTA_UNITS_KO = {"억": 10**8, "만": 10**4}
_QUOTA_UNITS_ZH = {"亿": 10**8, "億": 10**8, "万": 10**4}
_QUOTA_UNITS_MY = {"bilion": 10**9, "juta": 10**6, "ribu": 10**3}
_QUOTA_UNIT_BY_TIMEZONE = {
    "JST": _QUOTA_UNITS_JA,                      # Japan
    "KST": _QUOTA_UNITS_KO,                      # Korea
    # CST collides: China (Mandarin) and US Central (English).
    # Their unit vocabularies do not overlap, so merge them.
    "CST": {**_QUOTA_UNITS_EN, **_QUOTA_UNITS_ZH},
    "WIB": _QUOTA_UNITS_ID,                      # Indonesia west
    "WITA": _QUOTA_UNITS_ID,                     # Indonesia central
    "WIT": _QUOTA_UNITS_ID,                      # Indonesia east
    "MYT": _QUOTA_UNITS_MY,                      # Malaysia
    "SGT": _QUOTA_UNITS_EN,                      # Singapore
    "UTC": _QUOTA_UNITS_EN,
    # Offset keys for reset lines that write +08 and similar.
    # One offset covers many countries, so these are unions.
    "+09": {**_QUOTA_UNITS_JA, **_QUOTA_UNITS_KO, **_QUOTA_UNITS_ID},
    "+08": {**_QUOTA_UNITS_EN, **_QUOTA_UNITS_MY, **_QUOTA_UNITS_ZH},
    "+07": {**_QUOTA_UNITS_ID, **_QUOTA_UNITS_EN},
}
_QUOTA_UNIT_BY_IANA = {
    "Asia/Tokyo": _QUOTA_UNITS_JA,
    "Asia/Seoul": _QUOTA_UNITS_KO,
    "Asia/Shanghai": _QUOTA_UNITS_ZH,
    "Asia/Taipei": _QUOTA_UNITS_ZH,
    "Asia/Jakarta": _QUOTA_UNITS_ID,
    "Asia/Makassar": _QUOTA_UNITS_ID,
    "Asia/Jayapura": _QUOTA_UNITS_ID,
    "Asia/Kuala_Lumpur": _QUOTA_UNITS_MY,
    "Asia/Singapore": _QUOTA_UNITS_EN,
    "UTC": _QUOTA_UNITS_EN,
    "Etc/UTC": _QUOTA_UNITS_EN,
}
# Fallback for an unregistered timezone: every known unit. The
# vocabularies agree where they overlap (万/億 mean the same in
# Japanese and Chinese, juta/ribu in Indonesian and Malay), so
# the union cannot misconvert a known unit.
_QUOTA_UNITS_FALLBACK = {}
for _units in _QUOTA_UNIT_BY_TIMEZONE.values():
    _QUOTA_UNITS_FALLBACK.update(_units)
# A CJK unit immediately followed by another CJK magnitude
# character is a compound the probe units do not cover
# (70万亿, 70兆): not a conversion, raw fragment instead.
_QUOTA_CJK_MAGNITUDE_CHARS = "億亿万兆京垓억만조경해"
_QUOTA_TOKEN_WORDS = ("tokens", "token", "トークン", "토큰", "代币", "令牌")
_QUOTA_REMAINING_FULL_RE = re.compile(
    r"(?<![\d.,-])(\d{1,3}(?:[.,]\d{3})+)\s*(?:"
    + "|".join(_QUOTA_TOKEN_WORDS) + r")",
    re.IGNORECASE,
)
_QUOTA_REMAINING_PLAIN_RE = re.compile(
    r"(?<![\d.,-])(\d{1,18})\s*(?:"
    + "|".join(_QUOTA_TOKEN_WORDS) + r")(?![A-Za-z])",
    re.IGNORECASE,
)
# Raw fragment candidate: a number plus one following word.
# Stopwords are the words that can follow a number in this
# output without being an amount unit (labels, durations,
# reset phrasing); a candidate whose word is one of these is
# not an additional-token amount.
_QUOTA_RAW_CANDIDATE_RE = re.compile(
    r"(?<![\d.,-])(\d+(?:[.,]\d+)?)\s*([^\W\d_]+)",
    re.UNICODE,
)
_QUOTA_RAW_STOPWORDS = frozenset(
    list(_QUOTA_TOKEN_WORDS) + [
        "left", "remaining", "used", "usage", "reset", "resets",
        "at", "am", "pm", "of", "per", "in", "on",
        "sisa", "terpakai", "tambahan", "dalam", "yang", "dan",
        "day", "days", "hour", "hours", "minute", "minutes",
        "second", "seconds", "week", "weeks", "month", "months",
        "year", "years",
        "hari", "jam", "menit", "detik", "minggu", "bulan", "tahun",
        "jan", "feb", "mar", "apr", "may", "mei", "jun", "jul",
        "aug", "agu", "sep", "oct", "okt", "nov", "dec", "des",
        "日", "時間", "分", "秒", "週間",
        "일", "시간", "초",
        "天", "小时", "分钟", "周", "年", "月",
    ]
)
# A raw fragment is only ever a short amount as written, never a
# sentence: number, optional unit word, optional second unit
# word (compound units). Enforced again in _normalize_quota so
# no caller can smuggle output text through this field.
_QUOTA_RAW_MAX_CHARS = 32
_QUOTA_RAW_RE = re.compile(
    r"^\d+(?:[.,]\d+)*(?:\s?[^\W\d_]{1,20}(?:\s[^\W\d_]{1,20})?)?$",
    re.UNICODE,
)
_QUOTA_TOKENS_MAX = 10**18


def _quota_number(text):
    return float(text.replace(",", "."))


def _remaining_pct(used):
    if used is None or not 0 <= used <= 100:
        return None
    remaining = round(100 - used, 2)
    return int(remaining) if remaining == int(remaining) else remaining


def _normalize_quota(quota):
    """Keep only contract fields with sane values, else None.

    Invalid fields become null rather than failing the reply;
    a snapshot with every field null is dropped entirely.
    """
    if not isinstance(quota, dict):
        return None
    out = {}
    for field in QUOTA_PCT_FIELDS:
        value = quota.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 100
        ):
            out[field] = None
        else:
            value = round(float(value), 2)
            out[field] = int(value) if value == int(value) else value
    for field in QUOTA_RESET_FIELDS:
        value = quota.get(field)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or value != int(value)
            or not 0 < value < 4102444800  # before 2100-01-01 UTC
        ):
            out[field] = None
        else:
            out[field] = int(value)
    tokens = quota.get("additional_remaining_tokens")
    if (
        isinstance(tokens, bool)
        or not isinstance(tokens, (int, float))
        or tokens != int(tokens)
        or not 0 <= tokens < _QUOTA_TOKENS_MAX
    ):
        tokens = None
    else:
        tokens = int(tokens)
    raw = quota.get("additional_remaining_raw")
    if isinstance(raw, str):
        raw = " ".join(raw.split())
    if (
        tokens is not None  # raw only when conversion failed
        or not isinstance(raw, str)
        or not raw
        or len(raw) > _QUOTA_RAW_MAX_CHARS
        or not _QUOTA_RAW_RE.match(raw)
    ):
        raw = None
    # Contract field order: weekly pct/reset, session pct/reset,
    # additional amount tokens/raw.
    ordered = {
        "weekly_remaining_pct": out["weekly_remaining_pct"],
        "weekly_reset_at": out["weekly_reset_at"],
        "session_remaining_pct": out["session_remaining_pct"],
        "session_reset_at": out["session_reset_at"],
        "additional_remaining_tokens": tokens,
        "additional_remaining_raw": raw,
    }
    if all(value is None for value in ordered.values()):
        return None
    return ordered


def _reset_epoch(month, day, hour, minute, second, tz_token, now,
                 timezone_iana):
    """Epoch seconds for a year-less reset wall time, or None.

    The year is inferred as the first candidate not more than
    36 hours in the past, so a reset early in January seen in
    late December lands in the next year, and one that just
    passed is reported honestly instead of a year ahead.
    """
    token = tz_token.upper()
    offset = None
    if token[0] in "+-":
        digits = token[1:].replace(":", "")
        off_hour, off_minute = int(digits[:2]), int(digits[2:] or 0)
        if off_hour > 14 or off_minute >= 60:
            return None
        offset = datetime.timedelta(hours=off_hour, minutes=off_minute)
        if token[0] == "-":
            offset = -offset
    elif token in _QUOTA_TZ_OFFSET_MINUTES:
        offset = datetime.timedelta(
            minutes=_QUOTA_TZ_OFFSET_MINUTES[token]
        )

    zone = None
    if offset is None and timezone_iana:
        try:
            from zoneinfo import ZoneInfo

            zone = ZoneInfo(timezone_iana)
        except Exception:
            zone = None
    if offset is None and zone is None:
        return None

    now_year = datetime.datetime.fromtimestamp(
        now, datetime.timezone.utc
    ).year
    candidates = []
    for year in (now_year - 1, now_year, now_year + 1):
        try:
            if offset is not None:
                moment = datetime.datetime(
                    year, month, day, hour, minute, second,
                    tzinfo=datetime.timezone(offset),
                )
            else:
                moment = datetime.datetime(
                    year, month, day, hour, minute, second,
                    tzinfo=zone,
                )
                # Only trust the environment zone when it really
                # reports this abbreviation (resolves CST/IST/BST
                # and DST variants; rejects mismatched zones).
                if (moment.tzname() or "").upper() != token:
                    continue
        except ValueError:
            continue
        candidates.append(int(moment.timestamp()))
    upcoming = [c for c in candidates if c >= now - 36 * 3600]
    return min(upcoming) if upcoming else None


def _parse_reset_match(match, now, timezone_iana):
    month = _QUOTA_MONTHS.get(match.group(1)[:3].lower())
    day = int(match.group(2))
    hour = int(match.group(3))
    minute = int(match.group(4))
    second = int(match.group(5) or 0)
    ampm = match.group(6)
    if month is None or minute >= 60 or second >= 60:
        return None
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm.upper() == "PM" else 0)
    elif hour > 23:
        return None
    return _reset_epoch(
        month, day, hour, minute, second, match.group(7),
        now, timezone_iana,
    )


def _remaining_unit_re(units):
    # Longest unit first so "miliar" wins over the abbreviation
    # "m"; a unit glued to more letters ("14bn") is not that unit.
    alternation = "|".join(
        re.escape(unit) for unit in sorted(units, key=len, reverse=True)
    )
    return re.compile(
        r"(?<![\d.,-])(\d+(?:[.,]\d+)?)\s*(" + alternation + r")"
        r"(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _find_unit_amount(text, units):
    """Integer token count from a number+unit amount, or None.

    Compound amounts the probe units do not cover (70万亿,
    2 ribu juta) are skipped, not misconverted from their first
    unit; the raw-fragment path reports them as written.
    """
    for match in _remaining_unit_re(units).finditer(text):
        unit = match.group(2).lower()
        rest = text[match.end():]
        if (
            len(unit) == 1 and not unit.isascii()
            and rest[:1] in _QUOTA_CJK_MAGNITUDE_CHARS
        ):
            continue
        following = re.match(r"\s+([A-Za-z]+)(?![A-Za-z])", rest)
        if following and following.group(1).lower() in (
            _QUOTA_UNITS_FALLBACK
        ):
            continue
        tokens = int(round(_quota_number(match.group(1)) * units[unit]))
        return tokens if tokens < _QUOTA_TOKENS_MAX else None
    return None


def _additional_remaining(text, percent_matches, reset_matches,
                          timezone_iana):
    """(additional_remaining_tokens, additional_remaining_raw).

    Exactly one is set when an additional-token amount is
    present: the integer count when its unit is recognized
    (probe units by timezone category, English always merged,
    union fallback), else the short amount fragment as written.
    Both are None when no additional amount is present.
    """
    units = _QUOTA_UNIT_BY_IANA.get(timezone_iana)
    if units is None and reset_matches:
        token = reset_matches[0].group(7).upper()
        if token[:1] in "+-":
            token = token[:3]  # +08:00 / +0800 -> +08 category
        units = _QUOTA_UNIT_BY_TIMEZONE.get(token)
    if units is None:
        units = _QUOTA_UNITS_FALLBACK
    for candidate_units in ({**units, **_QUOTA_UNITS_EN},
                            _QUOTA_UNITS_FALLBACK):
        tokens = _find_unit_amount(text, candidate_units)
        if tokens is not None:
            return tokens, None
    match = _QUOTA_REMAINING_FULL_RE.search(text)
    if match:
        tokens = int(re.sub(r"[.,]", "", match.group(1)))
        if tokens < _QUOTA_TOKENS_MAX:
            return tokens, None
    match = _QUOTA_REMAINING_PLAIN_RE.search(text)
    if match:
        return int(match.group(1)), None

    # Unrecognized unit: look for the amount as written. The
    # additional bucket follows the second percentage, so search
    # only that tail; without a second percentage, only lines
    # that mention tokens at all. Reset and percentage numbers
    # are blanked first so dates/times cannot pose as amounts.
    if len(percent_matches) >= 2:
        scope = text[percent_matches[1].end():]
    else:
        scope = "\n".join(
            line for line in text.splitlines()
            if any(word in line.lower() for word in _QUOTA_TOKEN_WORDS)
        )
        if not scope:
            return None, None
    scope = _QUOTA_RESET_RE.sub(" ", scope)
    scope = _QUOTA_PERCENT_RE.sub(" ", scope)
    for match in _QUOTA_RAW_CANDIDATE_RE.finditer(scope):
        number, word = match.group(1), match.group(2)
        lowered = word.lower()
        if lowered in _QUOTA_TOKEN_WORDS:
            # A decimal amount directly against the token word
            # ("1.5 tokens") has no unit to convert by; a plain
            # integer there already returned above.
            if "," in number or "." in number:
                return None, number
            continue
        if lowered in _QUOTA_RAW_STOPWORDS or len(word) > 20:
            continue
        # A token word glued to the unit (70兆トークン) is not
        # part of the amount fragment.
        for token_word in _QUOTA_TOKEN_WORDS:
            if lowered.endswith(token_word) and len(word) > len(token_word):
                word = word[:-len(token_word)]
                break
        glued = not match.group(0)[len(number):len(number) + 1].isspace()
        fragment = f"{number}{word}" if glued else f"{number} {word}"
        # Compound unit: keep a following known unit word too
        # (2 ribu juta), still a short fragment.
        following = re.match(
            r"\s+([A-Za-z]+)(?![A-Za-z])", scope[match.end():]
        )
        if following and following.group(1).lower() in (
            _QUOTA_UNITS_FALLBACK
        ):
            fragment = f"{fragment} {following.group(1)}"
        if len(fragment) <= _QUOTA_RAW_MAX_CHARS and (
            _QUOTA_RAW_RE.match(fragment)
        ):
            return None, fragment
    if len(percent_matches) >= 2:
        match = re.search(r"\(\s*(\d+(?:[.,]\d+)*)\s*\)", scope)
        if match and len(match.group(1)) <= _QUOTA_RAW_MAX_CHARS:
            return None, match.group(1)
    return None, None


def parse_quota_snapshot(text, now=None, timezone_iana=None):
    """Parse subscription-status output into a quota snapshot.

    Returns the normalized snapshot dict, or None when nothing
    usable parsed. Never raises on malformed text.
    """
    if not text or not isinstance(text, str):
        return None
    if now is None:
        now = time.time()
    if timezone_iana is None:
        timezone_iana = os.environ.get("TZ")
    percent_matches = list(_QUOTA_PERCENT_RE.finditer(text))
    percents = [_quota_number(m.group(1)) for m in percent_matches]
    # Keep a placeholder per reset-shaped match so an unparseable
    # first reset cannot shift the second into the weekly slot.
    reset_matches = list(_QUOTA_RESET_RE.finditer(text))
    resets = [
        _parse_reset_match(m, now, timezone_iana) for m in reset_matches
    ]
    try:
        additional_tokens, additional_raw = _additional_remaining(
            text, percent_matches, reset_matches, timezone_iana
        )
    except Exception:
        # The amount is advisory like the rest of the snapshot:
        # a parser surprise drops it, never the reply.
        additional_tokens, additional_raw = None, None
    return _normalize_quota({
        "weekly_remaining_pct": _remaining_pct(
            percents[0] if percents else None
        ),
        "weekly_reset_at": resets[0] if resets else None,
        "session_remaining_pct": _remaining_pct(
            percents[1] if len(percents) > 1 else None
        ),
        "session_reset_at": resets[1] if len(resets) > 1 else None,
        "additional_remaining_tokens": additional_tokens,
        "additional_remaining_raw": additional_raw,
    })


def fetch_quota_snapshot(runner=None, now=None, environ=None,
                         timeout=QUOTA_TIMEOUT_SECONDS):
    """Best-effort quota snapshot; None on any failure.

    One attempt with a short timeout, no retry: the final reply
    this rides on must not wait on quota. The command output is
    parsed in-process and never printed or returned raw.
    """
    environ = os.environ if environ is None else environ
    if str(environ.get("MUSENTER_QUOTA", "")).strip().lower() in (
        "0", "off", "no", "false",
    ):
        return None
    try:
        result = (runner or subprocess.run)(
            ["subscription-status", "status"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            return None
        return parse_quota_snapshot(
            result.stdout,
            now=now,
            timezone_iana=environ.get("TZ"),
        )
    except Exception:
        return None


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


THREAD_URL_RE = re.compile(
    r"^https://muse\.ai/thread/[A-Za-z0-9_-]{1,80}$"
)


def build_reply_payload(
    body, kind, reply_to, idempotency_key=None, thread_url=None,
    quota=None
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
    # Quota is advisory: a malformed snapshot is dropped field by
    # field, never a reason to reject the reply itself.
    snapshot = _normalize_quota(quota)
    if snapshot is not None:
        payload["quota_info"] = snapshot
    return payload


def build_bell_payload(kind, reply_to, idempotency_key=None):
    """Payload for an approval/secure bell: signal only, never a body.

    Card text and secrets must not travel this path, so there is no
    body parameter at all; the server also discards any body sent.
    """
    if kind not in BELL_KINDS:
        raise ValueError(f"bell kind must be one of {BELL_KINDS}")
    if reply_to is None or int(reply_to) <= 0:
        raise ValueError("reply_to required: a bell must name its wake message")
    return {
        "kind": kind,
        "reply_to": int(reply_to),
        "idempotency_key": idempotency_key
        or default_idempotency_key(kind, reply_to),
    }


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

    def __init__(
        self, base_url, token=None, muse_connection=None, opener=None,
        quota_fetcher=fetch_quota_snapshot
    ):
        if bool(token) == bool(muse_connection):
            raise ValueError("choose exactly one: token file or Muse connection")
        self.base_url, self.host = validate_base_url(base_url)
        self.token = token
        self.muse_connection = muse_connection
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        # Called only for `final`; pass None to disable piggyback.
        self.quota_fetcher = quota_fetcher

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
        quota = None
        if kind == "final" and self.quota_fetcher is not None:
            try:
                quota = self.quota_fetcher()
            except Exception:
                quota = None
        return self.request(
            "POST",
            "/v1/bridge/reply",
            build_reply_payload(
                body, kind, reply_to, idempotency_key, thread_url,
                quota=quota,
            ),
        )

    def bell(self, kind, reply_to, idempotency_key=None):
        return self.request(
            "POST",
            "/v1/bridge/reply",
            build_bell_payload(kind, reply_to, idempotency_key),
        )


def pathlib_read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Musenter connector v0.4.0"
    )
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
    p = sub.add_parser(
        "bell",
        help="ring an approval/secure bell before waiting on an owner "
        "card; signal only, no body, does not close the wake",
    )
    p.add_argument("kind", choices=BELL_KINDS)
    p.add_argument("--reply-to", type=int, required=True)
    p.add_argument("--idempotency-key")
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
    elif args.cmd == "bell":
        status, body = client.bell(
            args.kind, args.reply_to, args.idempotency_key
        )
    else:
        status, body = client.reply(
            args.kind, args.reply_to, args.body,
            args.idempotency_key, args.thread_url
        )
    # Never echo a quota snapshot back into the agent's context,
    # even if the server returns one: quota is for the owner UI.
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k not in ("quota_info", "quota")}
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
