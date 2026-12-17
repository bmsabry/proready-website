"""Shared sliding-window rate limiting and trusted-proxy client IP extraction."""
from __future__ import annotations

import ipaddress
import threading
import time
from collections import OrderedDict, deque
from typing import Optional

from fastapi import HTTPException, Request, status

from .config import get_settings


class _Window:
    """At most `limit` hits per `seconds` for one key, bounded by `max_keys`."""

    def __init__(
        self,
        limit: int,
        seconds: int,
        *,
        max_keys: int = 10_000,
        sweep_interval_s: float = 30.0,
    ):
        self.limit = limit
        self.seconds = seconds
        self.max_keys = max(1, int(max_keys))
        self.sweep_interval_s = float(sweep_interval_s)
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._last_sweep: float = 0.0
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.seconds
        with self._lock:
            if (
                len(self._hits) >= self.max_keys
                or (now - self._last_sweep) >= self.sweep_interval_s
            ):
                for k in [
                    k for k, q in self._hits.items() if not q or q[-1] <= cutoff
                ]:
                    del self._hits[k]
                self._last_sweep = now

            q = self._hits.get(key)
            if q is not None:
                self._hits.move_to_end(key)
            else:
                while len(self._hits) >= self.max_keys:
                    self._hits.popitem(last=False)
                q = deque()
                self._hits[key] = q

            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._last_sweep = 0.0


def _address(text: str) -> str:
    raw = (text or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return ""
        rest = raw[end + 1 :]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return ""
        raw = raw[1:end]
    elif raw.count(":") == 1 and "." in raw:
        host, port = raw.rsplit(":", 1)
        if port.isdigit():
            raw = host
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return ""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return str(addr)


_DEFAULT_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_internal_proxy(ip_str: str) -> bool:
    if not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _DEFAULT_TRUSTED_PROXY_NETS)


def _matches_trusted_proxy_cidrs(ip_str: str, settings: object) -> bool:
    if not ip_str or _is_internal_proxy(ip_str):
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    raw_cidrs = str(getattr(settings, "TRUSTED_PROXY_CIDRS", "") or "")
    for entry in raw_cidrs.split(","):
        cidr = entry.strip()
        if not cidr:
            continue
        try:
            if addr in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _is_trusted_proxy(ip_str: str, settings: object) -> bool:
    return _is_internal_proxy(ip_str) or _matches_trusted_proxy_cidrs(ip_str, settings)


def client_ip(request: Request) -> str:
    settings = get_settings()
    peer_raw = (request.client.host if request.client else "") or ""
    peer_ip = _address(peer_raw)
    if not _is_trusted_proxy(peer_ip, settings):
        return peer_ip or peer_raw.strip() or "unknown"

    if hasattr(request.headers, "getlist"):
        xff_headers = request.headers.getlist("x-forwarded-for")
    else:
        raw_xff = request.headers.get("x-forwarded-for")
        xff_headers = [raw_xff] if raw_xff else []
    xff = ",".join(xff_headers) if xff_headers else ""
    if getattr(settings, "TRUST_CF_CONNECTING_IP", False):
        edge_hop = ""
        if xff:
            for raw_hop in reversed(xff.split(",")):
                hop = _address(raw_hop)
                if hop and not _is_internal_proxy(hop):
                    edge_hop = hop
                    break
        if not edge_hop:
            edge_hop = peer_ip
        if _matches_trusted_proxy_cidrs(edge_hop, settings):
            cf_ip = _address(request.headers.get("cf-connecting-ip") or "")
            if cf_ip:
                return cf_ip

    if xff:
        for raw_hop in reversed(xff.split(",")):
            hop = _address(raw_hop)
            if hop and not _is_trusted_proxy(hop, settings):
                return hop
    return peer_ip


LOGIN_IP_LIMITER = _Window(20, 900)
LOGIN_EMAIL_LIMITER = _Window(8, 900)
_signup_limiter = _Window(15, 3600)
SUPPORT_CONTACT_IP_LIMITER = _Window(15, 3600)
REGISTER_IP_LIMITER = _Window(10, 3600)
ACADEMY_LINK_IP_LIMITER = _Window(15, 900)
ACADEMY_VERIFY_IP_LIMITER = _Window(30, 900)
SUPPORT_INBOUND_WEBHOOK_IP_LIMITER = _Window(120, 60)


def enforce_window(window: _Window, key: str, detail: str) -> None:
    """Enforce a sliding-window rate limit and return 429 with Retry-After."""
    if not window.allow(key):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers={"Retry-After": str(window.seconds)},
        )


def check_signup_rate(request: Optional[Request]) -> None:
    """Enforce per-IP signup rate limits before password hashing or DB writes."""
    if request is not None:
        if not _signup_limiter.allow(client_ip(request)):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many signup attempts in a short time. Please wait a few minutes and try again.",
                headers={"Retry-After": str(_signup_limiter.seconds)},
            )


def enforce_login_rate_limit(request: Optional[Request], email: str) -> None:
    """Enforce per-IP and per-email login rate limits before password verification."""
    if request is not None:
        if not LOGIN_IP_LIMITER.allow(client_ip(request)):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many login attempts in a short time. Please wait a few minutes and try again.",
                headers={"Retry-After": str(LOGIN_IP_LIMITER.seconds)},
            )
    clean_email = (email or "").strip().lower()
    if clean_email and not LOGIN_EMAIL_LIMITER.allow(clean_email):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts for this account. Please wait a few minutes and try again.",
            headers={"Retry-After": str(LOGIN_EMAIL_LIMITER.seconds)},
        )


def reset_all() -> None:
    """Clear all in-memory rate-limit windows (used by tests)."""
    LOGIN_IP_LIMITER.reset()
    LOGIN_EMAIL_LIMITER.reset()
    _signup_limiter.reset()
    SUPPORT_CONTACT_IP_LIMITER.reset()
    REGISTER_IP_LIMITER.reset()
    ACADEMY_LINK_IP_LIMITER.reset()
    ACADEMY_VERIFY_IP_LIMITER.reset()
    SUPPORT_INBOUND_WEBHOOK_IP_LIMITER.reset()


def reset_login_rate_limits() -> None:
    """Clear all in-memory login rate-limit windows (used by tests)."""
    reset_all()
