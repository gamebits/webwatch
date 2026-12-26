#!/usr/bin/env python3
"""CLI tool to monitor visible web page text and HTTP header modifications."""

import argparse
import csv
import difflib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Tuple, Union
from urllib.parse import urljoin, urlsplit, urlunsplit

# Third-party dependencies; point users at the virtual environment setup when they are missing.
try:
    import requests
    from bs4 import BeautifulSoup
except ModuleNotFoundError as exc:
    # Re-run under the project's .venv interpreter so `./webwatch.py` works without activation.
    _venv_python = os.path.join(os.path.dirname(os.path.realpath(__file__)), ".venv", "bin", "python")
    if os.path.exists(_venv_python) and os.path.realpath(sys.prefix) != os.path.realpath(
        os.path.dirname(os.path.dirname(_venv_python))
    ):
        os.execv(_venv_python, [_venv_python, os.path.realpath(__file__), *sys.argv[1:]])
    sys.exit(
        f"Missing dependency: {exc.name}. Create the project's virtual environment and "
        "install requirements.txt into it (see Installation in README.md)."
    )

DB_NAME = "snapshots.db"
DEFAULT_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 15.0
MAX_REDIRECTS = 5
USER_AGENT = "webwatch/1.0 (+https://github.com/project-maintainers/webwatch)"
TRACKED_HEADERS = ("last-modified", "etag", "content-length", "content-type")
# Cache validators are stored for conditional requests but never signal a change on their own:
# load-balanced and CDN-backed sites return different values per server or per request.
VALIDATOR_HEADERS = ("last-modified", "etag")
HIDDEN_STYLE_RE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)(?:\s*;|$)",
    re.IGNORECASE,
)
SUPPORTED_MEDIA_TYPES = {
    "application/json",
    "application/xhtml+xml",
    "application/xml",
    "text/html",
    "text/plain",
    "text/xml",
}
DNS_RESOLUTION_LOCK = threading.RLock()


class URLValidationError(ValueError):
    """Raised when a target URL is invalid or resolves to a non-public address."""


class ResponseTooLargeError(ValueError):
    """Raised when a response exceeds the configured safety limit."""


class UnsupportedContentTypeError(ValueError):
    """Raised when a response is not a text format that can be monitored."""


class InvalidSnapshotError(ValueError):
    """Raised when a saved snapshot cannot be decoded safely."""


@dataclass
class FetchResult:
    """Result of a bounded HTTP fetch, including redirect and cache metadata."""

    success: bool
    url: str
    status_code: Optional[int]
    headers: Dict[str, str]
    visible_text: str
    error: Optional[str]
    not_modified: bool = False


def normalize_url(url: str) -> str:
    """Validate and canonically format an HTTP(S) URL before storage or fetching."""
    value = url.strip()
    if not value:
        raise URLValidationError("URL is empty")

    # Treat host:port input as a host rather than mistaking the host for a scheme.
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        value = "https://" + value

    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise URLValidationError("URL has invalid syntax") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise URLValidationError("only http and https URLs are supported")
    if not hostname:
        raise URLValidationError("URL has no hostname")
    if parsed.username is not None or parsed.password is not None:
        raise URLValidationError("URLs containing user credentials are not supported")

    try:
        hostname = hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise URLValidationError("URL hostname is invalid") from exc
    if not hostname:
        raise URLValidationError("URL has no hostname")

    default_port = 443 if scheme == "https" else 80
    port_suffix = "" if port in (None, default_port) else f":{port}"
    host_for_url = f"[{hostname}]" if ":" in hostname else hostname
    netloc = host_for_url + port_suffix

    # Fragments are client-side only and must not create duplicate snapshots.
    return urlunsplit((scheme, netloc, parsed.path or "/", parsed.query, ""))


def resolve_public_url(url: str) -> Tuple[str, str, List[tuple]]:
    """Validate a URL and return its normalized form, hostname, and public addresses."""
    normalized_url = normalize_url(url)
    parsed = urlsplit(normalized_url)
    hostname = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if hostname is None:
        raise URLValidationError("URL has no hostname")

    try:
        addresses = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise URLValidationError("hostname could not be resolved") from exc
    if not addresses:
        raise URLValidationError("hostname has no usable address")

    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise URLValidationError("private, local, or reserved network targets are not allowed")
    return normalized_url, hostname, addresses


def validate_public_url(url: str) -> str:
    """Reject URLs whose DNS results are loopback, private, or otherwise non-public."""
    return resolve_public_url(url)[0]


@contextmanager
def pin_dns_resolution(hostname: str, addresses: List[tuple]):
    """Pin requests to already-validated addresses during connection establishment."""
    original_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host: str, port: int, *args, **kwargs):
        if host and host.rstrip(".").lower() == hostname.rstrip(".").lower():
            pinned = []
            for family, socktype, proto, canonname, sockaddr in addresses:
                if family == socket.AF_INET:
                    pinned_sockaddr = (sockaddr[0], port)
                else:
                    pinned_sockaddr = (sockaddr[0], port, sockaddr[2], sockaddr[3])
                pinned.append((family, socktype, proto, canonname, pinned_sockaddr))
            return pinned
        return original_getaddrinfo(host, port, *args, **kwargs)

    # The CLI is single-threaded; serialize this short process-wide DNS hook to
    # avoid affecting another request while urllib3 establishes its connection.
    with DNS_RESOLUTION_LOCK:
        socket.getaddrinfo = getaddrinfo
        try:
            yield
        finally:
            socket.getaddrinfo = original_getaddrinfo


def redact_url(url: str) -> str:
    """Remove credentials from a URL before it is written to terminal output."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "<invalid URL>"
    if parsed.username is None and parsed.password is None:
        return url

    host_port = parsed.netloc.rsplit("@", 1)[-1]
    safe_netloc = "***@" + host_port
    return urlunsplit((parsed.scheme, safe_netloc, parsed.path, parsed.query, parsed.fragment))


def safe_error_message(error: object, *urls: str) -> str:
    """Prevent request exception messages from disclosing complete target URLs."""
    message = str(error)
    for url in urls:
        if url:
            message = message.replace(url, redact_url(url))
    return message


def init_db(db_path: str = DB_NAME) -> sqlite3.Connection:
    """Create the snapshot and redirect-alias tables and return a configured connection."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA busy_timeout = 5000")
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                url TEXT PRIMARY KEY,
                last_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                headers_json TEXT,
                visible_text TEXT
            )
            """
        )
        # Keep a requested URL associated with its final URL without duplicating content.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS url_aliases (
                requested_url TEXT PRIMARY KEY,
                snapshot_url TEXT NOT NULL
            )
            """
        )
    return conn


def extract_visible_text(html: Union[str, bytes]) -> str:
    """Extract normalized text while ignoring common non-visible HTML elements."""
    soup = BeautifulSoup(html, "html.parser")

    # Remove content that is never rendered as page text.
    for element in soup(["script", "style", "head", "title", "meta", "noscript", "svg", "template"]):
        element.decompose()
    for element in soup.find_all(attrs={"hidden": True}):
        element.decompose()
    for element in soup.find_all(attrs={"aria-hidden": re.compile(r"^true$", re.IGNORECASE)}):
        element.decompose()
    for element in soup.find_all(style=HIDDEN_STYLE_RE):
        element.decompose()

    # Keep text nodes on separate lines so unified diffs remain easy to review.
    return "\n".join(soup.stripped_strings)


def extract_tracked_headers(headers: Mapping[str, str]) -> Dict[str, str]:
    """Filter headers relevant to content modification and cache validation."""
    return {key: str(headers[key]).strip() for key in TRACKED_HEADERS if key in headers}


def headers_for_detection(
    headers: Mapping[str, str], ignore_content_length: bool
) -> Dict[str, str]:
    """Select headers that should affect modification detection for this run."""
    excluded = set(VALIDATOR_HEADERS)
    if ignore_content_length:
        excluded.add("content-length")
    return {key: value for key, value in headers.items() if key not in excluded}


def read_response_body(response: requests.Response, max_response_bytes: int, deadline: float) -> bytes:
    """Read a response incrementally so compressed or chunked bodies cannot exceed the limit."""
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            declared_length = int(content_length)
        except ValueError:
            # Invalid Content-Length is handled safely by the incremental byte limit below.
            pass
        else:
            if declared_length > max_response_bytes:
                raise ResponseTooLargeError(
                    f"response exceeds the {max_response_bytes} byte limit"
                )

    chunks = []
    total_bytes = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if time.monotonic() > deadline:
            raise TimeoutError("response exceeded the overall timeout")
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > max_response_bytes:
            raise ResponseTooLargeError(f"response exceeds the {max_response_bytes} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def fetch_url(
    session: requests.Session,
    url: str,
    old_headers: Optional[Mapping[str, str]] = None,
    old_text: Optional[str] = None,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> FetchResult:
    """Fetch a public text response with bounded redirects, caching, and resource use."""
    display_url = redact_url(url)
    try:
        current_url = normalize_url(url)
        deadline = time.monotonic() + timeout_seconds
        request_headers = {"User-Agent": USER_AGENT}
        if old_headers:
            if old_headers.get("etag"):
                request_headers["If-None-Match"] = old_headers["etag"]
            if old_headers.get("last-modified"):
                request_headers["If-Modified-Since"] = old_headers["last-modified"]

        for redirect_count in range(MAX_REDIRECTS + 1):
            current_url, hostname, addresses = resolve_public_url(current_url)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("request exceeded the overall timeout")

            # Validators belong to the original resource, not a different redirect target.
            headers = request_headers if redirect_count == 0 else {"User-Agent": USER_AGENT}
            with pin_dns_resolution(hostname, addresses):
                response = session.get(
                    current_url,
                    headers=headers,
                    timeout=(
                        min(CONNECT_TIMEOUT_SECONDS, remaining),
                        min(READ_TIMEOUT_SECONDS, remaining),
                    ),
                    allow_redirects=False,
                    stream=True,
                )
            try:
                if response.status_code == 304:
                    if old_text is None:
                        raise requests.RequestException("server returned 304 without a saved snapshot")
                    merged_headers = dict(old_headers or {})
                    merged_headers.update(extract_tracked_headers(response.headers))
                    return FetchResult(
                        True,
                        current_url,
                        response.status_code,
                        merged_headers,
                        old_text,
                        None,
                        not_modified=True,
                    )

                if 300 <= response.status_code < 400:
                    location = response.headers.get("Location")
                    if not location:
                        raise requests.RequestException("redirect response has no Location header")
                    if redirect_count >= MAX_REDIRECTS:
                        raise requests.RequestException("redirect limit exceeded")
                    current_url = urljoin(current_url, location)
                    continue

                response.raise_for_status()
                media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if media_type and not (
                    media_type.startswith("text/") or media_type in SUPPORTED_MEDIA_TYPES
                ):
                    raise UnsupportedContentTypeError(f"unsupported content type: {media_type}")
                body = read_response_body(response, max_response_bytes, deadline)
                headers = extract_tracked_headers(response.headers)
                visible_text = extract_visible_text(body)
                return FetchResult(
                    True,
                    current_url,
                    response.status_code,
                    headers,
                    visible_text,
                    None,
                )
            finally:
                response.close()
    except (
        OSError,
        ResponseTooLargeError,
        URLValidationError,
        UnsupportedContentTypeError,
        UnicodeError,
        ValueError,
        requests.RequestException,
    ) as exc:
        return FetchResult(
            False,
            display_url,
            None,
            {},
            "",
            safe_error_message(exc, url, display_url),
        )

    return FetchResult(False, display_url, None, {}, "", "request failed")


def load_snapshot(conn: sqlite3.Connection, url: str):
    """Load one snapshot row using a parameterized query."""
    return conn.execute(
        "SELECT headers_json, visible_text FROM snapshots WHERE url = ?", (url,)
    ).fetchone()


def load_alias(conn: sqlite3.Connection, requested_url: str) -> Optional[str]:
    """Return the previously observed final URL for a requested URL."""
    row = conn.execute(
        "SELECT snapshot_url FROM url_aliases WHERE requested_url = ?", (requested_url,)
    ).fetchone()
    return row[0] if row else None


def decode_snapshot_headers(headers_json: Optional[str]) -> Dict[str, str]:
    """Decode saved headers and reject malformed snapshot data without overwriting it."""
    if not headers_json:
        return {}
    try:
        headers = json.loads(headers_json)
    except json.JSONDecodeError as exc:
        raise InvalidSnapshotError("saved headers are not valid JSON") from exc
    if not isinstance(headers, dict):
        raise InvalidSnapshotError("saved headers are not a JSON object")
    return {str(key): str(value) for key, value in headers.items()}


def process_url(
    conn: sqlite3.Connection,
    session: requests.Session,
    url: str,
    show_diff: bool = False,
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ignore_content_length: bool = False,
) -> bool:
    """Fetch, compare, and persist one URL; return False when processing fails."""
    display_url = redact_url(url)
    try:
        requested_url = normalize_url(url)
        aliased_url = load_alias(conn, requested_url)
        fetch_target = aliased_url or requested_url
        row = load_snapshot(conn, fetch_target)
        old_headers = decode_snapshot_headers(row[0]) if row else {}
        old_text = row[1] if row and row[1] is not None else ("" if row else None)

        result = fetch_url(
            session,
            fetch_target,
            old_headers=old_headers,
            old_text=old_text,
            max_response_bytes=max_response_bytes,
            timeout_seconds=timeout_seconds,
        )
        if not result.success:
            print(f"[{'ERROR':<10}] {display_url} -> {result.error}")
            return False

        normalized_url = result.url
        # A redirect can lead to an existing snapshot created through another URL.
        if normalized_url != fetch_target:
            final_row = load_snapshot(conn, normalized_url)
            if final_row:
                row = final_row
                old_headers = decode_snapshot_headers(row[0])
                old_text = row[1] if row[1] is not None else ""
            else:
                row = None
                old_headers = {}
                old_text = None

        # Persist every tracked header so validators stay current; compare only detection headers.
        stored_headers_str = json.dumps(result.headers, sort_keys=True, indent=2)
        headers = headers_for_detection(result.headers, ignore_content_length)
        text = old_text if result.not_modified else result.visible_text
        headers_str = json.dumps(headers, sort_keys=True, indent=2)

        if row is None:
            with conn:
                conn.execute(
                    """
                    INSERT INTO snapshots (url, last_checked, headers_json, visible_text)
                    VALUES (?, CURRENT_TIMESTAMP, ?, ?)
                    """,
                    (normalized_url, stored_headers_str, text),
                )
                if requested_url != normalized_url:
                    conn.execute(
                        "INSERT OR REPLACE INTO url_aliases (requested_url, snapshot_url) VALUES (?, ?)",
                        (requested_url, normalized_url),
                    )
            print(f"[{'NEW':<10}] {normalized_url} (Snapshot created)")
            return True

        old_headers = headers_for_detection(old_headers, ignore_content_length)
        old_headers_str = json.dumps(old_headers, sort_keys=True, indent=2)
        headers_changed = headers != old_headers
        text_changed = text != old_text

        if not headers_changed and not text_changed:
            print(f"[{'UNCHANGED':<10}] {normalized_url}")
            with conn:
                # Refresh stored validators even when unchanged so the next conditional request uses them.
                conn.execute(
                    "UPDATE snapshots SET last_checked = CURRENT_TIMESTAMP, headers_json = ? WHERE url = ?",
                    (stored_headers_str, normalized_url),
                )
                if requested_url != normalized_url:
                    conn.execute(
                        "INSERT OR REPLACE INTO url_aliases (requested_url, snapshot_url) VALUES (?, ?)",
                        (requested_url, normalized_url),
                    )
            return True

        # Page has modified.
        print(f"[{'MODIFIED':<10}] {normalized_url}")
        if show_diff:
            if headers_changed:
                print("\n  --- Header Differences ---")
                header_diff = difflib.unified_diff(
                    old_headers_str.splitlines(keepends=True),
                    headers_str.splitlines(keepends=True),
                    fromfile="previous_headers",
                    tofile="current_headers",
                )
                print("  " + "".join(header_diff).replace("\n", "\n  "))

            if text_changed:
                print("\n  --- Visible Content Differences ---")
                text_diff = difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    text.splitlines(keepends=True),
                    fromfile="previous_content",
                    tofile="current_content",
                    n=2,
                )
                print("  " + "".join(text_diff).replace("\n", "\n  "))
            print("-" * 60)

        # Update only after a complete, bounded, successfully parsed response.
        with conn:
            conn.execute(
                """
                UPDATE snapshots
                SET last_checked = CURRENT_TIMESTAMP, headers_json = ?, visible_text = ?
                WHERE url = ?
                """,
                (stored_headers_str, text, normalized_url),
            )
            if requested_url != normalized_url:
                conn.execute(
                    "INSERT OR REPLACE INTO url_aliases (requested_url, snapshot_url) VALUES (?, ?)",
                    (requested_url, normalized_url),
                )
        return True
    except (InvalidSnapshotError, URLValidationError, sqlite3.Error, ValueError) as exc:
        print(f"[{'ERROR':<10}] {display_url} -> {safe_error_message(exc, url)}")
        return False


def positive_integer(value: str) -> int:
    """Parse a positive integer for an argparse option."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def positive_float(value: str) -> float:
    """Parse a positive floating-point value for an argparse option."""
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def main() -> int:
    """Parse CLI arguments, process targets, and return a useful automation exit code."""
    parser = argparse.ArgumentParser(
        description="Track visible web page modifications and header changes."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("-u", "--url", help="Single URL to monitor")
    group.add_argument("-c", "--csv", help="Path to CSV file containing a single column of URLs")
    parser.add_argument("--diff", action="store_true", help="Display unified diff of changes if modified")
    parser.add_argument(
        "--ignore-content-length",
        action="store_true",
        help="Do not treat Content-Length changes as modifications",
    )
    parser.add_argument("--db", default=DB_NAME, help=f"SQLite path (default: {DB_NAME})")
    parser.add_argument(
        "--max-response-bytes",
        type=positive_integer,
        default=DEFAULT_MAX_RESPONSE_BYTES,
        help=f"Maximum decompressed response size (default: {DEFAULT_MAX_RESPONSE_BYTES})",
    )
    parser.add_argument(
        "--timeout",
        type=positive_float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Overall timeout per URL in seconds (default: {DEFAULT_TIMEOUT_SECONDS:g})",
    )

    args = parser.parse_args()
    if args.csv and not os.path.isfile(args.csv):
        print(f"Error: CSV file '{args.csv}' not found.", file=sys.stderr)
        return 1

    try:
        conn = init_db(args.db)
    except (OSError, sqlite3.Error) as exc:
        print(f"Error: could not open database: {exc}", file=sys.stderr)
        return 1

    failures = 0
    try:
        with requests.Session() as session:
            if args.url is not None:
                if not process_url(
                    conn,
                    session,
                    args.url,
                    show_diff=args.diff,
                    max_response_bytes=args.max_response_bytes,
                    timeout_seconds=args.timeout,
                    ignore_content_length=args.ignore_content_length,
                ):
                    failures += 1
            else:
                try:
                    with open(args.csv, mode="r", encoding="utf-8-sig", newline="") as file:
                        reader = csv.reader(file)
                        for row in reader:
                            if not row or not row[0].strip():
                                continue
                            target_url = row[0].strip()
                            if target_url.casefold() in ("url", "urls", "link", "links"):
                                continue  # Skip common single-column headers.
                            if not process_url(
                                conn,
                                session,
                                target_url,
                                show_diff=args.diff,
                                max_response_bytes=args.max_response_bytes,
                                timeout_seconds=args.timeout,
                                ignore_content_length=args.ignore_content_length,
                            ):
                                failures += 1
                except (OSError, UnicodeError, csv.Error) as exc:
                    print(f"Error: could not read CSV file: {exc}", file=sys.stderr)
                    failures += 1
    except sqlite3.Error as exc:
        print(f"Error: database operation failed: {exc}", file=sys.stderr)
        failures += 1
    finally:
        conn.close()

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())