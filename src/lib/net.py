#!/usr/bin/env python3
import time
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def read_with_retry(req: Request, timeout: int = 30) -> bytes:
    """Retry a complete response on transient transport and server failures."""
    for delay in (3, 10, None):
        try:
            with urlopen(req, timeout=timeout) as response:
                return response.read()
        except (URLError, TimeoutError, ConnectionError, IncompleteRead) as e:
            if isinstance(e, HTTPError):
                if e.code not in (408, 429, 500, 502, 503, 504) or delay is None:
                    raise
                e.close()
            if delay is None:
                raise
            print(f"urlopen {req.full_url}: {e}; retry in {delay}s")
            time.sleep(delay)
