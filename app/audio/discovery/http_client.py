"""SSRF-hardened HTTPS client for bounded external audio discovery (Phase 3H.2).

Security guarantees:
- Strict HTTPS-only scheme, exact allowlisted hostnames, port 443 only, zero userinfo.
- `trust_env=False` prevents untrusted HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/.netrc redirection.
- `follow_redirects=False` with manual <= 3 redirect hop re-validation on every Location.
- `_PinnedPublicNetworkBackend` resolves DNS ONCE inside `httpcore.SyncBackend.connect_tcp`,
  validates EVERY returned IP against global public IP rules (blocking loopback, private,
  link-local, CGNAT 100.64.0.0/10, multicast, reserved, unspecified, and IPv4-mapped non-public
  IPv6 addresses), and connects directly to the validated numeric IP literal — eliminating
  DNS-rebinding / TOCTOU races while preserving full TLS SNI and hostname certificate validation.
- Enforces connect/read timeouts, shared job deadlines, cross-process pacing/cooldowns,
  `Retry-After` handling bounded by remaining deadline, streaming byte caps, and cancellation checks.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import ssl
import threading
import time
from contextvars import ContextVar
from queue import Empty, Queue
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from app.audio.discovery.types import DiscoveryBudget, DiscoverySessionTracker, SharedProviderRateState

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_MAX_REDIRECT_HOPS = 3
_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar("discovery_request_deadline", default=None)
_DNS_SLOTS = threading.BoundedSemaphore(8)


class DiscoveryHttpError(Exception):
    """Base error for bounded discovery HTTP failures (never fails video generation)."""


class UnsafeDiscoveryUrlError(DiscoveryHttpError):
    """Raised when a URL, redirect target, port, or resolved IP violates SSRF policy."""


class DiscoveryRateLimitError(DiscoveryHttpError):
    """Raised on HTTP 429 or active provider cooldown."""

    def __init__(self, message: str, retry_after_seconds: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class DiscoveryTimeoutOrOutageError(DiscoveryHttpError):
    """Raised on provider network outage, timeout, or 5xx error."""


class DiscoveryBudgetExceededError(DiscoveryHttpError):
    """Raised when remaining job wall-clock deadline or payload size cap is exceeded."""


def _bounded_timeout(timeout: float | None, deadline: float | None = None) -> float | None:
    if deadline is None:
        deadline = _REQUEST_DEADLINE.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DiscoveryBudgetExceededError("Job discovery deadline exceeded during provider I/O.")
    return remaining if timeout is None else min(timeout, remaining)


def _resolve_with_timeout(host: str, port: int, timeout: float) -> list:
    # The OS resolver cannot be cancelled portably. Bound outstanding lookups
    # and discard late results so they can never initiate a connection.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise DiscoveryTimeoutOrOutageError("Discovery DNS lookup capacity exhausted.")
    result: Queue = Queue(maxsize=1)

    def resolve() -> None:
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception as exc:
            result.put(exc)
        finally:
            _DNS_SLOTS.release()

    worker = threading.Thread(target=resolve, daemon=True)
    try:
        worker.start()
    except Exception:
        _DNS_SLOTS.release()
        raise
    try:
        addresses = result.get(timeout=_bounded_timeout(timeout))
    except Empty as exc:
        _bounded_timeout(None)  # Distinguish job deadline from DNS connect timeout.
        raise DiscoveryTimeoutOrOutageError(f"DNS resolution timed out for '{host}'.") from exc
    if isinstance(addresses, Exception):
        raise addresses
    return addresses


class _DeadlineStream(httpcore.NetworkStream):
    """Recompute the job deadline on every socket operation, including header reads."""

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, _bounded_timeout(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, _bounded_timeout(timeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        return _DeadlineStream(
            self._stream.start_tls(ssl_context, server_hostname, _bounded_timeout(timeout))
        )

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


def is_public_ip(ip_str: str) -> bool:
    """Return True strictly when `ip_str` is a globally routable public IP address."""
    try:
        ip = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False

    # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1, ::ffff:169.254.169.254)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped

    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False

    return bool(ip.is_global)


def validate_https_url(url: str, allowed_hosts: frozenset[str]) -> str:
    """Strictly validate an external HTTPS URL against scheme, userinfo, host, and port rules."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeDiscoveryUrlError("Discovery URL is empty.")
    cleaned = url.strip()
    if any(ord(ch) < 32 or ch in ("\r", "\n", "\t") for ch in cleaned):
        raise UnsafeDiscoveryUrlError("Discovery URL contains illegal control characters.")

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise UnsafeDiscoveryUrlError(f"Non-HTTPS scheme rejected: '{parsed.scheme}'.")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeDiscoveryUrlError("URL userinfo credentials are prohibited.")
    if "@" in (parsed.netloc or ""):
        raise UnsafeDiscoveryUrlError("URL '@' userinfo syntax is prohibited.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UnsafeDiscoveryUrlError(f"Malformed URL port: {exc}") from exc
    if port is not None and port != 443:
        raise UnsafeDiscoveryUrlError(f"Non-443 port rejected: {port}.")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UnsafeDiscoveryUrlError("Discovery URL missing hostname.")
    if host not in allowed_hosts:
        raise UnsafeDiscoveryUrlError(f"Host '{host}' is not in approved discovery allowlist.")

    # Reject bare IP literals even if somehow passed
    try:
        ipaddress.ip_address(host)
        raise UnsafeDiscoveryUrlError(f"Raw IP literal host rejected: '{host}'.")
    except ValueError:
        pass

    return cleaned


def parse_retry_after_seconds(header_value: str | None) -> float | None:
    """Parse HTTP Retry-After header (integer delta-seconds or HTTP-date)."""
    if not header_value or not header_value.strip():
        return None
    raw = header_value.strip()
    try:
        val = float(raw)
        return max(0.0, val)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None


class _PinnedPublicNetworkBackend(httpcore.SyncBackend):
    """DNS-rebinding-proof httpcore SyncBackend that pins TCP connections to validated public IPs.

    `httpcore`'s TLS layer subsequently performs `stream.start_tls(ssl_context=..., server_hostname=host)`
    using the original allowlisted hostname, preserving full TLS SNI and certificate verification.
    """

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__()
        self.allowed_hosts = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        norm_host = (host or "").strip().lower().rstrip(".")
        if norm_host not in self.allowed_hosts:
            raise UnsafeDiscoveryUrlError(f"TCP connection to unapproved host '{norm_host}' blocked.")
        if int(port) != 443:
            raise UnsafeDiscoveryUrlError(f"TCP connection to non-443 port {port} blocked.")

        connect_deadline = time.monotonic() + (timeout if timeout is not None else 5.0)
        try:
            addrinfos = _resolve_with_timeout(
                norm_host, port, _bounded_timeout(None, connect_deadline),
            )
        except OSError as exc:
            raise DiscoveryTimeoutOrOutageError(f"DNS resolution failed for '{norm_host}': {exc}") from exc

        if not addrinfos:
            raise UnsafeDiscoveryUrlError(f"DNS returned no addresses for '{norm_host}'.")

        validated_ips: list[str] = []
        for _family, _socktype, _proto, _canonname, sockaddr in addrinfos:
            ip_str = str(sockaddr[0])
            if not is_public_ip(ip_str):
                raise UnsafeDiscoveryUrlError(
                    f"DNS for '{norm_host}' resolved to non-public IP '{ip_str}'; connection blocked."
                )
            if ip_str not in validated_ips:
                validated_ips.append(ip_str)

        last_exc: Exception | None = None
        for ip_str in validated_ips:
            remaining = _bounded_timeout(_bounded_timeout(None, connect_deadline))
            try:
                # Pass numeric IP literal directly so super().connect_tcp performs ZERO second DNS lookup!
                stream = super().connect_tcp(
                    host=ip_str,
                    port=port,
                    timeout=remaining,
                    local_address=local_address,
                    socket_options=socket_options,
                )
                return _DeadlineStream(stream)
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last_exc = exc
        raise DiscoveryTimeoutOrOutageError(
            f"TCP connection failed to validated IP(s) for '{norm_host}': {last_exc}"
        )


def _build_pinned_transport(allowed_hosts: frozenset[str]) -> httpx.HTTPTransport:
    """Create an httpx.HTTPTransport wired with `_PinnedPublicNetworkBackend` and `trust_env=False`."""
    transport = httpx.HTTPTransport(
        verify=True,
        trust_env=False,
        http1=True,
        http2=False,
        retries=0,
    )
    ssl_ctx = ssl.create_default_context()
    transport._pool = httpcore.ConnectionPool(
        ssl_context=ssl_ctx,
        max_connections=2,
        max_keepalive_connections=1,
        keepalive_expiry=5.0,
        http1=True,
        http2=False,
        retries=0,
        network_backend=_PinnedPublicNetworkBackend(allowed_hosts=allowed_hosts),
    )
    return transport


class SafeDiscoveryHttpClient:
    """Bounded, SSRF-protected, rate-paced HTTP client for external audio discovery."""

    def __init__(
        self,
        *,
        provider_name: str,
        allowed_hosts: frozenset[str],
        user_agent: str,
        budget: DiscoveryBudget,
        rate_state: SharedProviderRateState | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.provider_name = provider_name
        self.allowed_hosts = frozenset(h.strip().lower().rstrip(".") for h in allowed_hosts)
        self.user_agent = user_agent
        self.budget = budget
        self.rate_state = rate_state
        self._sleep = sleep_fn
        self._transport = transport if transport is not None else _build_pinned_transport(self.allowed_hosts)
        self._client = httpx.Client(
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
            headers={
                "User-Agent": self.user_agent,
                "Accept-Encoding": "gzip",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "SafeDiscoveryHttpClient":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def _pace_and_check_cooldown(
        self,
        session: DiscoverySessionTracker,
        cancellation_check: Callable[[], None] | None,
    ) -> None:
        if cancellation_check is not None:
            cancellation_check()
        if session.deadline_exceeded():
            raise DiscoveryBudgetExceededError("Job discovery deadline exceeded before provider request.")

        if self.rate_state is not None:
            in_cd, rem_cd, cd_reason = self.rate_state.check_cooldown(self.provider_name)
            if in_cd:
                raise DiscoveryRateLimitError(
                    f"Provider '{self.provider_name}' in cooldown ({rem_cd:.1f}s remaining): {cd_reason}",
                    retry_after_seconds=rem_cd,
                )

            max_wait = min(session.remaining_seconds(), self.budget.connect_timeout_seconds)
            allowed, wait_sec = self.rate_state.reserve_request_slot(
                self.provider_name,
                min_interval_seconds=self.budget.min_request_interval_seconds,
                max_wait_seconds=max_wait,
            )
            if not allowed:
                raise DiscoveryBudgetExceededError(
                    f"Pacing wait ({wait_sec:.2f}s) exceeds remaining job discovery deadline."
                )
            if wait_sec > 0.0:
                self._sleep(wait_sec)
                if cancellation_check is not None:
                    cancellation_check()
                if session.deadline_exceeded():
                    raise DiscoveryBudgetExceededError("Job discovery deadline exceeded during request pacing.")

    def _effective_timeout(self, session: DiscoverySessionTracker) -> httpx.Timeout:
        rem = session.remaining_seconds()
        if rem <= 0.05:
            raise DiscoveryBudgetExceededError("Job discovery deadline exhausted.")
        conn_t = min(self.budget.connect_timeout_seconds, rem)
        read_t = min(self.budget.read_timeout_seconds, rem)
        return httpx.Timeout(connect=conn_t, read=read_t, write=conn_t, pool=conn_t)

    def _request_with_safe_redirects(
        self,
        url: str,
        *,
        params: dict[str, Any] | None,
        accept: str,
        session: DiscoverySessionTracker,
        cancellation_check: Callable[[], None] | None,
        max_bytes: int,
        dest_file: Path | None = None,
    ) -> tuple[bytes | None, dict[str, str]]:
        current_url = validate_https_url(url, self.allowed_hosts)
        current_params = params
        retried_429 = False

        for hop in range(_MAX_REDIRECT_HOPS + 1):
            self._pace_and_check_cooldown(session, cancellation_check)
            timeout = self._effective_timeout(session)
            deadline_token = _REQUEST_DEADLINE.set(session.deadline_monotonic)

            try:
                with self._client.stream(
                    "GET",
                    current_url,
                    params=current_params,
                    headers={"Accept": accept},
                    timeout=timeout,
                ) as resp:
                    _bounded_timeout(None)
                    status = resp.status_code

                    # Handle redirects manually so EVERY hop is re-validated against SSRF rules
                    if status in (301, 302, 303, 307, 308):
                        if hop >= _MAX_REDIRECT_HOPS:
                            raise UnsafeDiscoveryUrlError(
                                f"Redirect limit ({_MAX_REDIRECT_HOPS} hops) exceeded."
                            )
                        location = resp.headers.get("location")
                        if not location:
                            raise UnsafeDiscoveryUrlError("Redirect response missing Location header.")
                        next_url = urljoin(current_url, location)
                        current_url = validate_https_url(next_url, self.allowed_hosts)
                        current_params = None
                        continue

                    if status == 429:
                        retry_after = parse_retry_after_seconds(resp.headers.get("retry-after"))
                        rem = session.remaining_seconds()
                        # Respect short Retry-After ONCE if it safely fits within remaining job deadline
                        if (
                            not retried_429
                            and retry_after is not None
                            and 0.0 < retry_after <= min(5.0, max(0.0, rem - 2.0))
                        ):
                            retried_429 = True
                            self._sleep(retry_after)
                            if cancellation_check is not None:
                                cancellation_check()
                            continue
                        cd_sec = max(
                            float(self.budget.cooldown_seconds),
                            min(float(retry_after or 0.0), 3600.0),
                        )
                        if self.rate_state is not None:
                            self.rate_state.record_failure(
                                self.provider_name,
                                reason=f"HTTP 429 Too Many Requests (Retry-After={retry_after})",
                                cooldown_seconds=cd_sec,
                                force_cooldown=True,
                            )
                        raise DiscoveryRateLimitError(
                            f"Provider '{self.provider_name}' rate-limited request (HTTP 429).",
                            retry_after_seconds=retry_after,
                        )

                    if status >= 500:
                        if self.rate_state is not None:
                            self.rate_state.record_failure(
                                self.provider_name,
                                reason=f"HTTP {status} server error",
                                cooldown_seconds=self.budget.cooldown_seconds,
                            )
                        raise DiscoveryTimeoutOrOutageError(
                            f"Provider '{self.provider_name}' returned HTTP {status}."
                        )

                    if status != 200:
                        raise DiscoveryHttpError(
                            f"Provider '{self.provider_name}' returned unexpected HTTP {status}."
                        )

                    # Check declared Content-Length before streaming bytes
                    cl_header = resp.headers.get("content-length")
                    if cl_header is not None:
                        try:
                            declared = int(cl_header.strip())
                            if declared > max_bytes:
                                raise DiscoveryBudgetExceededError(
                                    f"Declared response size ({declared} bytes) exceeds limit ({max_bytes} bytes)."
                                )
                        except ValueError:
                            pass

                    headers_lower = {k.lower(): v for k, v in resp.headers.items()}
                    total = 0

                    if dest_file is not None:
                        with open(dest_file, "wb") as out_f:
                            for chunk in resp.iter_bytes():
                                if cancellation_check is not None:
                                    cancellation_check()
                                if session.deadline_exceeded():
                                    raise DiscoveryBudgetExceededError(
                                        "Job discovery deadline exceeded while streaming audio download."
                                    )
                                total += len(chunk)
                                if total > max_bytes:
                                    raise DiscoveryBudgetExceededError(
                                        f"Streamed download exceeded limit ({max_bytes} bytes)."
                                    )
                                out_f.write(chunk)
                            _bounded_timeout(None)
                            out_f.flush()
                            os.fsync(out_f.fileno())
                        if self.rate_state is not None:
                            self.rate_state.record_success(self.provider_name)
                        return None, headers_lower

                    chunks: list[bytes] = []
                    for chunk in resp.iter_bytes():
                        if cancellation_check is not None:
                            cancellation_check()
                        if session.deadline_exceeded():
                            raise DiscoveryBudgetExceededError(
                                "Job discovery deadline exceeded while reading API response."
                            )
                        total += len(chunk)
                        if total > max_bytes:
                            raise DiscoveryBudgetExceededError(
                                f"API response exceeded limit ({max_bytes} bytes)."
                            )
                        chunks.append(chunk)
                    _bounded_timeout(None)
                    if self.rate_state is not None:
                        self.rate_state.record_success(self.provider_name)
                    return b"".join(chunks), headers_lower

            except DiscoveryHttpError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                _bounded_timeout(None)
                if self.rate_state is not None:
                    self.rate_state.record_failure(
                        self.provider_name,
                        reason=f"Network/timeout error: {type(exc).__name__}",
                        cooldown_seconds=self.budget.cooldown_seconds,
                    )
                raise DiscoveryTimeoutOrOutageError(
                    f"Provider '{self.provider_name}' network/timeout error: {exc}"
                ) from exc
            except httpx.HTTPError as exc:
                raise DiscoveryHttpError(f"HTTP client error: {exc}") from exc
            finally:
                _REQUEST_DEADLINE.reset(deadline_token)

        raise UnsafeDiscoveryUrlError("Redirect loop exhausted.")

    def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        session: DiscoverySessionTracker,
        cancellation_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        raw_bytes, _headers = self._request_with_safe_redirects(
            url,
            params=params,
            accept="application/json",
            session=session,
            cancellation_check=cancellation_check,
            max_bytes=self.budget.max_api_response_bytes,
            dest_file=None,
        )
        try:
            parsed = json.loads((raw_bytes or b"").decode("utf-8"))
        except Exception as exc:
            raise DiscoveryHttpError(f"Malformed JSON response from '{self.provider_name}': {exc}") from exc
        if not isinstance(parsed, dict):
            raise DiscoveryHttpError(f"Unexpected non-object JSON payload from '{self.provider_name}'.")
        return parsed

    def download_to_file(
        self,
        url: str,
        *,
        dest_file: Path,
        session: DiscoverySessionTracker,
        cancellation_check: Callable[[], None] | None = None,
    ) -> dict[str, str]:
        _body, headers = self._request_with_safe_redirects(
            url,
            params=None,
            accept="audio/*,application/ogg,application/octet-stream",
            session=session,
            cancellation_check=cancellation_check,
            max_bytes=self.budget.max_file_size_bytes,
            dest_file=dest_file,
        )
        return headers
