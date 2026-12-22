"""Shared mapping from httpx responses and failures onto the ReliaDL exceptions."""

from __future__ import annotations

from typing import Optional

import httpx

from reliadl.exceptions import (
    ClientError,
    ConnectionError,
    HTTPError,
    NetworkError,
    PreconditionFailedError,
    ServerError,
    TimeoutError,
)


def parse_int(value: Optional[str]) -> Optional[int]:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _retry_after_seconds(response: httpx.Response) -> Optional[float]:
    value = response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def http_error(response: httpx.Response, url: str) -> HTTPError:
    """Map a non-success response onto the ReliaDL HTTP error hierarchy."""
    status = response.status_code
    message = f"HTTP {status} {response.reason_phrase} from {url}"
    headers = dict(response.headers)
    if status == 412:
        return PreconditionFailedError(message, etag=response.headers.get("etag"), url=url)
    if 400 <= status < 500:
        return ClientError(
            message,
            retry_after=_retry_after_seconds(response),
            status_code=status,
            response_headers=headers,
            url=url,
        )
    if status >= 500:
        return ServerError(message, status_code=status, response_headers=headers, url=url)
    return HTTPError(message, status_code=status, response_headers=headers, url=url, is_retryable=False)


def encoding_refusal(response: httpx.Response, url: str) -> Optional[HTTPError]:
    """
    The error for a reply that is encoded although ``identity`` was requested.

    Neither saving nor decoding it is safe to do silently: the header is also
    sent, wrongly, for files that are themselves archives.
    """
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        return None
    return HTTPError(
        f"{url} was sent with Content-Encoding {encoding!r} although an unencoded file "
        "was requested; it was not saved because its bytes would not be those of the file",
        status_code=response.status_code,
        url=url,
        is_retryable=False,
    )


def transport_error(err: httpx.HTTPError, url: str) -> NetworkError:
    """Map an httpx transport failure onto the ReliaDL network error hierarchy."""
    if isinstance(err, httpx.TimeoutException):
        return TimeoutError(f"Timed out talking to {url}: {err!r}", url=url, cause=err)
    if isinstance(err, httpx.ConnectError):
        return ConnectionError(f"Could not connect to {url}: {err}", host=httpx.URL(url).host, url=url, cause=err)
    # A redirect loop is how the server is set up; asking again walks it again.
    retryable = not isinstance(err, httpx.TooManyRedirects)
    return NetworkError(f"Transfer from {url} failed: {err!r}", url=url, cause=err, is_retryable=retryable)
