import json
import math
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session


def get_client_ip(request: Request) -> str:
    fly_ip = request.headers.get("fly-client-ip")
    if fly_ip:
        return fly_ip.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimiter:
    """Simple sliding-window per-IP rate limiter."""

    def __init__(self, max_events: int, window_seconds: int) -> None:
        self.max_events = max_events
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits.get(key)
        if q is None:
            return deque()
        cutoff = now - self.window_seconds
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._hits.pop(key, None)
            return deque()
        return q

    def is_limited(self, key: str) -> bool:
        return len(self._prune(key, time.monotonic())) >= self.max_events

    def retry_after(self, key: str) -> int:
        now = time.monotonic()
        q = self._prune(key, now)
        if len(q) < self.max_events:
            return 0
        oldest = q[0]
        return max(1, math.ceil(self.window_seconds - (now - oldest)))

    def record(self, key: str) -> None:
        now = time.monotonic()
        q = self._prune(key, now)
        q.append(now)
        self._hits[key] = q

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


login_limiter = RateLimiter(max_events=5, window_seconds=15 * 60)
comment_cooldown_limiter = RateLimiter(max_events=1, window_seconds=30)
comment_limiter = RateLimiter(max_events=3, window_seconds=5 * 60)
comment_hourly_limiter = RateLimiter(max_events=10, window_seconds=60 * 60)
comment_global_limiter = RateLimiter(max_events=30, window_seconds=10 * 60)
drop_passcode_limiter = RateLimiter(max_events=5, window_seconds=15 * 60)


def check_comment_rate_limit(ip: str, db: Session | None = None) -> tuple[bool, int]:
    """Return (is_limited, retry_after_seconds) using memory + DB-backed limits."""
    wait = max(
        comment_cooldown_limiter.retry_after(ip),
        comment_limiter.retry_after(ip),
        comment_hourly_limiter.retry_after(ip),
        comment_global_limiter.retry_after("__global__"),
    )
    if wait > 0:
        return True, wait

    if db is not None:
        from .models import Comment

        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        checks = (
            (ip, 30, 1),
            (ip, 5 * 60, 3),
            (ip, 60 * 60, 10),
            (None, 10 * 60, 30),
        )
        for target_ip, window_sec, max_count in checks:
            cutoff = now_naive - timedelta(seconds=window_sec)
            stmt = select(Comment.created_at).where(Comment.created_at >= cutoff)
            if target_ip is not None:
                stmt = stmt.where(Comment.ip_address == target_ip)
            rows = db.scalars(stmt.order_by(Comment.created_at.asc())).all()
            if len(rows) >= max_count:
                oldest = rows[0]
                if oldest.tzinfo is not None:
                    oldest = oldest.astimezone(timezone.utc).replace(tzinfo=None)
                elapsed = (now_naive - oldest).total_seconds()
                wait = max(wait, max(1, math.ceil(window_sec - elapsed)))

    return (wait > 0), wait


def record_comment_submission(ip: str) -> None:
    comment_cooldown_limiter.record(ip)
    comment_limiter.record(ip)
    comment_hourly_limiter.record(ip)
    comment_global_limiter.record("__global__")


def format_retry_wait(seconds: int) -> str:
    if seconds < 60:
        unit = "second" if seconds == 1 else "seconds"
        return f"{seconds} {unit}"
    minutes = max(1, math.ceil(seconds / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return f"{minutes} {unit}"


_CAPTCHA_PROVIDERS = {
    "turnstile": {
        "script_url": "https://challenges.cloudflare.com/turnstile/v0/api.js",
        "verify_url": "https://challenges.cloudflare.com/turnstile/v0/siteverify",
        "widget_class": "cf-turnstile",
        "token_field": "cf-turnstile-response",
    },
    "hcaptcha": {
        "script_url": "https://js.hcaptcha.com/1/api.js",
        "verify_url": "https://api.hcaptcha.com/siteverify",
        "widget_class": "h-captcha",
        "token_field": "h-captcha-response",
    },
    "recaptcha": {
        "script_url": "https://www.google.com/recaptcha/api.js",
        "verify_url": "https://www.google.com/recaptcha/api/siteverify",
        "widget_class": "g-recaptcha",
        "token_field": "g-recaptcha-response",
    },
}


def get_captcha_config() -> dict[str, str] | None:
    """Return active CAPTCHA provider settings, or None if not configured."""
    explicit = os.getenv("CAPTCHA_PROVIDER", "").strip().lower()
    site_key = os.getenv("CAPTCHA_SITE_KEY", "").strip()
    secret_key = os.getenv("CAPTCHA_SECRET_KEY", "").strip()

    provider = explicit if explicit in _CAPTCHA_PROVIDERS else ""
    if not site_key or not secret_key:
        for name, prefix in (
            ("turnstile", "TURNSTILE"),
            ("hcaptcha", "HCAPTCHA"),
            ("recaptcha", "RECAPTCHA"),
        ):
            sk = os.getenv(f"{prefix}_SITE_KEY", "").strip()
            sec = os.getenv(f"{prefix}_SECRET_KEY", "").strip()
            if sk and sec:
                provider = provider or name
                site_key = site_key or sk
                secret_key = secret_key or sec
                break

    if not site_key or not secret_key:
        return None

    provider = provider or "turnstile"
    spec = _CAPTCHA_PROVIDERS[provider]
    return {
        "provider": provider,
        "site_key": site_key,
        "secret_key": secret_key,
        **spec,
    }


def verify_captcha(token: str, remote_ip: str = "") -> bool:
    """Verify a CAPTCHA response token with the configured provider."""
    cfg = get_captcha_config()
    if not cfg:
        return True
    clean_token = (token or "").strip()
    if not clean_token:
        return False

    payload = {
        "secret": cfg["secret_key"],
        "response": clean_token,
    }
    if remote_ip and remote_ip != "unknown":
        payload["remoteip"] = remote_ip

    try:
        req = URLRequest(
            cfg["verify_url"],
            data=urlencode(payload).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urlopen(req, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return bool(data.get("success"))
    except Exception:
        return False
