"""Configurable business timezone & universal instant/day-key helpers.

Wire timestamps and persistence use Unix epochs or explicit-offset ISO-8601.
Legacy naive business wall-clock strings fall back to ``LEGACY_NAIVE_TZ``
(fixed +08:00) solely at read time so upgraded ledger/SQLite history never
drifts. Known UTC fields must explicitly pass ``naive_tz=timezone.utc``.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo
from astra_backend.env_loader import env_value
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import logging
_logger = logging.getLogger(__name__)

BJ_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
LEGACY_NAIVE_TZ = BJ_TZ
DEFAULT_BUSINESS_TIMEZONE = "UTC"

_TIMEZONE_ALIASES: dict[str, str] = {
    "utc": "UTC",
    "gmt": "UTC",
    "z": "UTC",
    "etc/utc": "UTC",
    "etc/gmt": "UTC",
    "bjt": "Asia/Shanghai",
    "beijing": "Asia/Shanghai",
    "shanghai": "Asia/Shanghai",
    "asia/beijing": "Asia/Shanghai",
    "cst": "Asia/Shanghai",
    "gmt+8": "Asia/Shanghai",
    "utc+8": "Asia/Shanghai",
    "+08:00": "Asia/Shanghai",
    "est": "America/New_York",
    "edt": "America/New_York",
    "et": "America/New_York",
    "new_york": "America/New_York",
    "ny": "America/New_York",
    "pst": "America/Los_Angeles",
    "pdt": "America/Los_Angeles",
    "pt": "America/Los_Angeles",
    "cet": "Europe/Berlin",
    "cest": "Europe/Berlin",
    "jst": "Asia/Tokyo",
    "kst": "Asia/Seoul",
    "sgt": "Asia/Singapore",
    "hkt": "Asia/Hong_Kong",
}

# Fixed-offset IANA fallbacks used only when OS tzdata is absent (e.g. slim Windows hosts).
_FIXED_OFFSET_ZONES: dict[str, int] = {
    "UTC": 0,
    "GMT": 0,
    "Etc/UTC": 0,
    "Etc/GMT": 0,
    "Asia/Shanghai": 480,
    "Asia/Chongqing": 480,
    "Asia/Harbin": 480,
    "Asia/Hong_Kong": 480,
    "Asia/Taipei": 480,
    "Asia/Singapore": 480,
    "Asia/Macau": 480,
    "Asia/Kuala_Lumpur": 480,
    "Asia/Manila": 480,
    "Asia/Tokyo": 540,
    "Asia/Seoul": 540,
    "Asia/Bangkok": 420,
    "Asia/Jakarta": 420,
    "Asia/Ho_Chi_Minh": 420,
    "Asia/Kolkata": 330,
    "Asia/Dubai": 240,
    "Asia/Riyadh": 180,
    "America/Phoenix": -420,
}

_CANONICAL_NAMES: dict[str, str] = {
    k.lower(): k
    for k in (
        list(_FIXED_OFFSET_ZONES)
        + [
            "America/New_York",
            "America/Toronto",
            "America/Chicago",
            "America/Denver",
            "America/Los_Angeles",
            "Europe/London",
            "Europe/Dublin",
            "Europe/Berlin",
            "Europe/Paris",
            "Europe/Zurich",
            "Europe/Amsterdam",
            "Australia/Sydney",
            "Australia/Melbourne",
        ]
    )
}


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> date:
    """Return the nth (1-based) or last (nth < 0) weekday (Mon=0..Sun=6)."""
    if nth > 0:
        first = date(year, month, 1)
        delta = (weekday - first.weekday()) % 7
        return first + timedelta(days=delta + (nth - 1) * 7)
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = next_month - timedelta(days=1)
    delta = (last.weekday() - weekday) % 7
    return last - timedelta(days=delta)


class _RuleBasedDstTz(tzinfo):
    """Minimal pure-stdlib DST tzinfo fallback when OS tzdata is unavailable."""

    def __init__(self, key: str, std_minutes: int, std_abbr: str, dst_abbr: str, rule: str):
        self.key = key
        self._std = timedelta(minutes=std_minutes)
        self._dst = timedelta(hours=1)
        self._std_abbr = std_abbr
        self._dst_abbr = dst_abbr
        self._rule = rule

    def _dst_bounds_utc(self, year: int) -> tuple[datetime, datetime]:
        if self._rule == "us":
            start_local = datetime.combine(_nth_weekday_of_month(year, 3, 6, 2), datetime.min.time()) + timedelta(hours=2)
            end_local = datetime.combine(_nth_weekday_of_month(year, 11, 6, 1), datetime.min.time()) + timedelta(hours=2)
            return start_local - self._std, end_local - (self._std + self._dst)
        if self._rule == "eu":
            start_utc = datetime.combine(_nth_weekday_of_month(year, 3, 6, -1), datetime.min.time()) + timedelta(hours=1)
            end_utc = datetime.combine(_nth_weekday_of_month(year, 10, 6, -1), datetime.min.time()) + timedelta(hours=1)
            return start_utc, end_utc
        # AU NSW/VIC: starts 1st Sun Oct 02:00 std, ends 1st Sun Apr 03:00 DST
        oct_local = datetime.combine(_nth_weekday_of_month(year, 10, 6, 1), datetime.min.time()) + timedelta(hours=2)
        apr_local = datetime.combine(_nth_weekday_of_month(year, 4, 6, 1), datetime.min.time()) + timedelta(hours=3)
        return oct_local - self._std, apr_local - (self._std + self._dst)

    def _is_dst_utc(self, utc_naive: datetime) -> bool:
        start_utc, end_utc = self._dst_bounds_utc(utc_naive.year)
        if self._rule == "au_nsw":
            return utc_naive >= start_utc or utc_naive < end_utc
        return start_utc <= utc_naive < end_utc

    def fromutc(self, dt: datetime) -> datetime:
        if dt.tzinfo is not self:
            raise ValueError("fromutc: dt.tzinfo is not self")
        utc_naive = dt.replace(tzinfo=None)
        in_dst = self._is_dst_utc(utc_naive)
        offset = self._std + (self._dst if in_dst else timedelta(0))
        local_naive = utc_naive + offset
        # Second pass of an ambiguous fall-back hour: std applies, while local - (std+dst) is still in DST.
        fold = 1 if (not in_dst and self._is_dst_utc(local_naive - (self._std + self._dst))) else 0
        return local_naive.replace(tzinfo=self, fold=fold)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return self._std
        return self._std + self.dst(dt)

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        local_naive = dt.replace(tzinfo=None)
        in_if_dst = self._is_dst_utc(local_naive - (self._std + self._dst))
        in_if_std = self._is_dst_utc(local_naive - self._std)
        if in_if_dst and in_if_std:
            return self._dst
        if not in_if_dst and not in_if_std:
            return timedelta(0)
        if in_if_dst and not in_if_std:
            return timedelta(0) if getattr(dt, "fold", 0) == 1 else self._dst
        return self._dst if getattr(dt, "fold", 0) == 0 else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        if dt is not None and self.dst(dt):
            return self._dst_abbr
        return self._std_abbr

    def __repr__(self) -> str:
        return f"_RuleBasedDstTz({self.key!r})"


_DST_FALLBACK_SPECS: dict[str, tuple[int, str, str, str]] = {
    "America/New_York": (-300, "EST", "EDT", "us"),
    "America/Toronto": (-300, "EST", "EDT", "us"),
    "America/Chicago": (-360, "CST", "CDT", "us"),
    "America/Denver": (-420, "MST", "MDT", "us"),
    "America/Los_Angeles": (-480, "PST", "PDT", "us"),
    "Europe/London": (0, "GMT", "BST", "eu"),
    "Europe/Dublin": (0, "GMT", "IST", "eu"),
    "Europe/Berlin": (60, "CET", "CEST", "eu"),
    "Europe/Paris": (60, "CET", "CEST", "eu"),
    "Europe/Zurich": (60, "CET", "CEST", "eu"),
    "Europe/Amsterdam": (60, "CET", "CEST", "eu"),
    "Australia/Sydney": (600, "AEST", "AEDT", "au_nsw"),
    "Australia/Melbourne": (600, "AEST", "AEDT", "au_nsw"),
}

_FIXED_STR_RE = re.compile(r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


def _canonicalize_tz_token(value: str) -> str:
    stripped = value.strip()
    lower = stripped.lower()
    if lower in _TIMEZONE_ALIASES:
        return _TIMEZONE_ALIASES[lower]
    if lower in _CANONICAL_NAMES:
        return _CANONICAL_NAMES[lower]
    return stripped


def _resolve_tz_pair(tz_name: str | tzinfo | None) -> tuple[str, tzinfo]:
    if isinstance(tz_name, tzinfo):
        key = getattr(tz_name, "key", None) or tz_name.tzname(None) or "UTC"
        return str(key), tz_name
    raw = str(tz_name or "").strip()
    if not raw:
        raw = DEFAULT_BUSINESS_TIMEZONE
    canonical = _canonicalize_tz_token(raw)
    try:
        return canonical, ZoneInfo(canonical)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
    if canonical in _FIXED_OFFSET_ZONES:
        mins = _FIXED_OFFSET_ZONES[canonical]
        if mins == 0 and canonical in {"UTC", "GMT", "Etc/UTC", "Etc/GMT"}:
            return "UTC" if canonical in {"UTC", "Etc/UTC"} else canonical, timezone.utc
        return canonical, timezone(timedelta(minutes=mins), name=canonical)
    if canonical in _DST_FALLBACK_SPECS:
        std_m, std_a, dst_a, rule = _DST_FALLBACK_SPECS[canonical]
        return canonical, _RuleBasedDstTz(canonical, std_m, std_a, dst_a, rule)
    m = _FIXED_STR_RE.match(canonical)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        mins = int(m.group(3) or 0)
        if hours <= 23 and mins < 60:
            delta = timedelta(minutes=sign * (hours * 60 + mins))
            label = f"UTC{m.group(1)}{hours:02d}:{mins:02d}"
            return label, timezone.utc if delta == timedelta(0) else timezone(delta, name=label)
    raise ValueError(f"Unknown or unsupported timezone: {tz_name!r}")


def validate_timezone_name(value: object) -> str:
    """Validate an explicit IANA/offset timezone string and return its canonical form."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Timezone must be a non-empty IANA timezone name (e.g. 'UTC', 'America/New_York', 'Asia/Shanghai').")
    canonical, _ = _resolve_tz_pair(value)
    return canonical


def resolve_timezone(tz_name: str | tzinfo | None = None) -> tzinfo:
    """Resolve an explicit timezone, or the active configured business timezone."""
    if tz_name is None or (isinstance(tz_name, str) and not tz_name.strip()):
        tz_name = get_business_timezone_name()
    _, tz = _resolve_tz_pair(tz_name)
    return tz


def get_business_timezone_name() -> str:
    """Return the configured business timezone name from ``ASTRA_TIMEZONE`` (default ``UTC``)."""
    raw = env_value("ASTRA_TIMEZONE", "").strip()
    if not raw:
        return DEFAULT_BUSINESS_TIMEZONE
    try:
        canonical, _ = _resolve_tz_pair(raw)
        return canonical
    except ValueError:
        return DEFAULT_BUSINESS_TIMEZONE


def get_business_timezone() -> tzinfo:
    """Return the active business ``tzinfo`` instance (``ZoneInfo`` or fallback)."""
    return resolve_timezone(get_business_timezone_name())


def timezone_offset_label(dt: datetime | None = None, tz_name: str | tzinfo | None = None) -> str:
    """Return ISO offset string (e.g. '+00:00', '+08:00', '-04:00') for dt in target tz."""
    tz = resolve_timezone(tz_name)
    base = parse_instant(dt) if dt is not None else datetime.now(timezone.utc)
    if base is None:
        base = datetime.now(timezone.utc)
    ref = base.astimezone(tz)
    offset = ref.utcoffset() or timedelta(0)
    total_mins = int(offset.total_seconds() // 60)
    sign = "+" if total_mins >= 0 else "-"
    abs_mins = abs(total_mins)
    return f"{sign}{abs_mins // 60:02d}:{abs_mins % 60:02d}"


# 秒/毫秒分界：本仓**唯一**一处。
#:
#: ⚠️ 必须是 `1e11` 而不是 `1e9`：epoch **秒**本身已经 ~1.79e9，用 1e9 当分界会把"秒"
#: 误判成"毫秒"再除以 1000 —— 结果"还剩 7 天"被算成"已过期"（本仓真实踩过）。
#: 同一判据此前在本仓有**多处**写法（本文件、已下架的外所面板聚合件、
#: `trader/venue_protection.py` 的函数版与内联版）⇒ 统一到这里，其余各处委派。
EPOCH_MS_THRESHOLD = 1e11


def to_seconds(value):
    """时间戳归一成**秒**：毫秒输入（>= 1e11）除以 1000，秒输入原样。`None`/bool 返回 `None`。"""
    if value is None or isinstance(value, bool):
        return None
    return value / 1000.0 if abs(value) >= EPOCH_MS_THRESHOLD else value


def to_millis(value):
    """时间戳归一成**毫秒**：秒输入（< 1e11）乘 1000，毫秒输入原样。`None`/bool 返回 `None`。"""
    if value is None or isinstance(value, bool):
        return None
    return value * 1000 if 0 < abs(value) < EPOCH_MS_THRESHOLD else value


def parse_instant(value, *, naive_tz=LEGACY_NAIVE_TZ) -> datetime | None:
    """Parse an epoch, ISO-8601, or legacy wall-clock timestamp into a UTC-aware datetime."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, (int, float)) or re.fullmatch(r"-?\d+(?:\.\d+)?", str(value).strip()):
            epoch = to_seconds(float(value))     # 委派给唯一分界
            dt = datetime.fromtimestamp(epoch, timezone.utc)
        else:
            text = str(value).strip()
            text = re.sub(r"\s+(?:UTC|GMT)$", "+00:00", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*(?:\(北京时间\)|北京时间|\(BJT\)|BJT)$", "+08:00", text, flags=re.IGNORECASE)
            text = re.sub(r"\s+([+-]\d{2}:?\d{2}|Z)$", r"\1", text, flags=re.IGNORECASE)
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=naive_tz)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def parse_business(value, *, naive_tz=LEGACY_NAIVE_TZ, tz_name: str | tzinfo | None = None) -> datetime | None:
    """Return an aware datetime in the configured business timezone (or explicit ``tz_name``)."""
    instant = parse_instant(value, naive_tz=naive_tz)
    return instant.astimezone(resolve_timezone(tz_name)) if instant is not None else None


def business_day(value, *, naive_tz=LEGACY_NAIVE_TZ, tz_name: str | tzinfo | None = None) -> str:
    """Return YYYY-MM-DD in the business timezone, or '' for missing/invalid input.

    A bare calendar date (``date`` object or ``YYYY-MM-DD`` text) is a business
    date literal, not an instant: shifting it through a UTC conversion would
    move 00:00 +08:00 back to the previous UTC day.
    """
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        date_only = re.fullmatch(r"\s*(\d{4}-\d{2}-\d{2})\s*", value)
        if date_only:
            try:
                return date.fromisoformat(date_only.group(1)).isoformat()
            except ValueError:
                return ""
    dt = parse_business(value, naive_tz=naive_tz, tz_name=tz_name)
    return dt.date().isoformat() if dt else ""


def business_text(value, *, naive_tz=LEGACY_NAIVE_TZ, tz_name: str | tzinfo | None = None) -> str:
    """Return 'YYYY-MM-DD HH:MM:SS' in the business timezone, or '' for missing/invalid input."""
    dt = parse_business(value, naive_tz=naive_tz, tz_name=tz_name)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""


def business_iso(value, *, naive_tz=LEGACY_NAIVE_TZ, tz_name: str | tzinfo | None = None) -> str:
    """Return explicit-offset ISO-8601 string in the business timezone, or ''."""
    dt = parse_business(value, naive_tz=naive_tz, tz_name=tz_name)
    return dt.isoformat(timespec="seconds") if dt else ""


def now_business(tz_name: str | tzinfo | None = None) -> datetime:
    """Return current aware datetime in the active business timezone."""
    return datetime.now(timezone.utc).astimezone(resolve_timezone(tz_name))


def now_business_day(tz_name: str | tzinfo | None = None) -> str:
    return now_business(tz_name).date().isoformat()


def now_business_text(tz_name: str | tzinfo | None = None) -> str:
    return now_business(tz_name).strftime("%Y-%m-%d %H:%M:%S")


def now_business_iso(tz_name: str | tzinfo | None = None) -> str:
    return now_business(tz_name).isoformat(timespec="seconds")


def parse_beijing(value, *, naive_tz=BJ_TZ):
    """Return an aware Beijing datetime, or None for missing/invalid input."""
    instant = parse_instant(value, naive_tz=naive_tz)
    return instant.astimezone(BJ_TZ) if instant is not None else None


def beijing_day(value, *, naive_tz=BJ_TZ):
    dt = parse_beijing(value, naive_tz=naive_tz)
    return dt.date().isoformat() if dt else ""


def beijing_text(value, *, naive_tz=BJ_TZ):
    dt = parse_beijing(value, naive_tz=naive_tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""
