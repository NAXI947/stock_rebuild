"""Single bounded standard-library requests; provider credentials stay in memory."""
from contextlib import closing
import http.client
import math
import re
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit, urlunsplit
import zlib

from ..ledger import encode
from .inputs import document
from .provider_errors import ProviderFailure

MAX_BYTES = 4 * 1024 * 1024
USER_AGENT = "stock-v4-provider-client/1.0"
HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
SESSION_IDLE_SECONDS = 20


class ProviderHTTPError(ProviderFailure):
    pass


class ProviderSession:
    """Keep one idle connection for a single serialized feed owner.

    Every call still sends exactly one physical request. A failed exchange discards
    the connection and is reported without a hidden retry; a connection idle for
    longer than ``idle_seconds`` is replaced before the request is sent.
    """

    def __init__(self, idle_seconds=SESSION_IDLE_SECONDS):
        if type(idle_seconds) not in (int, float) or not math.isfinite(idle_seconds) or idle_seconds <= 0:
            raise ValueError("invalid session idle bound")
        self.idle_seconds = idle_seconds
        self.opened = 0
        self._lock = Lock()
        self._origin = None
        self._connection = None
        self._last_used = None

    def close(self):
        with self._lock:
            self._discard()

    def _discard(self):
        connection, self._connection = self._connection, None
        self._origin = self._last_used = None
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def _acquire(self, origin, factory):
        connection = self._connection
        if (connection is not None and self._origin == origin and connection.sock is not None
                and monotonic() - self._last_used <= self.idle_seconds):
            return connection, False
        self._discard()
        self._connection, self._origin = factory(), origin
        self.opened += 1
        return self._connection, True


def post_json(url, payload, *, headers=(), timeout=12, protocols="=https", session=None):
    return _request_json("POST", url, payload, headers=headers, timeout=timeout, protocols=protocols,
                         session=session)


def get_json(url, *, headers=(), timeout=8, session=None):
    return _request_json("GET", url, None, headers=headers, timeout=timeout, protocols="=https", session=session)


def _request_json(method, url, payload, *, headers, timeout, protocols, session=None):
    if (not isinstance(protocols, str) or not protocols.startswith("=")
            or not (allowed := set(protocols[1:].split(","))) <= {"http", "https"}):
        raise ValueError("invalid provider protocols")
    try:
        address = urlsplit(url)
        port = address.port
    except (TypeError, ValueError):
        raise ValueError("invalid provider URL") from None
    if (address.scheme not in allowed or not address.hostname or address.username is not None
            or address.password is not None or address.fragment):
        raise ValueError("provider URL outside allowed protocols")
    if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("invalid provider timeout")
    if session is not None and not isinstance(session, ProviderSession):
        raise ValueError("invalid provider session")
    request_headers = {"Content-Type": "application/json", "Accept": "application/json",
                       "Accept-Encoding": "gzip", "User-Agent": USER_AGENT}
    for name, value in headers:
        if (not isinstance(name, str) or not HEADER_NAME.fullmatch(name)
                or not isinstance(value, str) or any(char in value for char in "\r\n")):
            raise ValueError("invalid HTTP header")
        # Caller casing must not produce duplicate content/authentication headers.
        for existing in list(request_headers):
            if existing.lower() == name.lower():
                del request_headers[existing]
        request_headers[name] = value
    data = encode(payload).encode("utf-8") if method == "POST" else None
    target = urlunsplit(("", "", address.path or "/", address.query, ""))
    deadline = monotonic() + timeout

    def remaining():
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError()
        return left

    connection_type = http.client.HTTPSConnection if address.scheme == "https" else http.client.HTTPConnection

    def open_connection():
        return connection_type(address.hostname, port=port, timeout=min(5, timeout))

    try:
        if session is None:
            with closing(open_connection()) as connection:
                raw, encoding, _ = _exchange(connection, True, method, target, data, request_headers, remaining)
        else:
            with session._lock:
                connection, fresh = session._acquire((address.scheme, address.hostname, port), open_connection)
                try:
                    raw, encoding, reusable = _exchange(connection, fresh, method, target, data, request_headers,
                                                        remaining)
                except BaseException:
                    session._discard()
                    raise
                if reusable:
                    session._last_used = monotonic()
                else:
                    session._discard()
    except (OSError, http.client.HTTPException):
        raise ProviderHTTPError("provider connection or timeout", kind='CONNECTION_FAILED') from None
    body = _decode(raw, encoding)
    try:
        return document(body)
    except (ValueError, UnicodeError):
        raise ProviderHTTPError("provider response was not JSON", kind='INVALID_JSON') from None


def _exchange(connection, fresh, method, target, data, headers, remaining):
    if fresh:
        connection.connect()
    transport = connection.sock
    transport.settimeout(remaining())
    connection.request(method, target, body=data, headers=headers)
    transport.settimeout(remaining())
    # http.client does not redirect or retry; one call is one physical request.
    with connection.getresponse() as response:
        if response.status != 200:
            details = {'http_status': response.status}
            if response.status == 429:
                retry = response.getheader('Retry-After', '')
                if retry.isascii() and retry.isdigit() and len(retry) <= 5:
                    details['retry_after_seconds'] = min(int(retry), 86400)
            raise ProviderHTTPError(f"HTTP status {response.status}", kind='HTTP_STATUS', details=details)
        encoding = (response.getheader("Content-Encoding") or "identity").strip().lower()
        length = response.getheader("Content-Length")
        if length is not None:
            if not length.isascii() or not length.isdecimal():
                raise ProviderHTTPError("invalid provider content length", kind='FIELD_MISMATCH')
            try:
                length = int(length)
            except ValueError:
                raise ProviderHTTPError("invalid provider content length", kind='FIELD_MISMATCH') from None
            if length > MAX_BYTES:
                raise ProviderHTTPError("provider response exceeded size bound", kind='RESPONSE_TOO_LARGE')
        body = bytearray()
        while not response.isclosed():
            transport.settimeout(remaining())
            chunk = response.read1(min(65536, MAX_BYTES + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ProviderHTTPError("provider response exceeded size bound", kind='RESPONSE_TOO_LARGE')
        if length is not None and not response.chunked and len(body) != length:
            raise ProviderHTTPError("provider response was incomplete", kind='INCOMPLETE_RESPONSE')
        reusable = not response.will_close
    return bytes(body), encoding, reusable


def _decode(raw, encoding):
    """Inflate a gzip body with the same size bound as the wire body."""
    if encoding in ("", "identity"):
        return raw
    if encoding not in ("gzip", "x-gzip"):
        raise ProviderHTTPError("unsupported provider content encoding", kind='FIELD_MISMATCH')
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        body = inflater.decompress(raw, MAX_BYTES + 1)
    except zlib.error:
        raise ProviderHTTPError("provider response was not valid gzip", kind='INVALID_JSON') from None
    if len(body) > MAX_BYTES or inflater.unconsumed_tail:
        raise ProviderHTTPError("provider response exceeded size bound", kind='RESPONSE_TOO_LARGE')
    if not inflater.eof or inflater.unused_data:
        raise ProviderHTTPError("provider response was incomplete", kind='INCOMPLETE_RESPONSE')
    return body
