import json
import urllib.request
import urllib.error

def build_request(url: str, headers: dict | None = None) -> urllib.request.Request:
    """Constructs a hermetic HTTP request object."""
    req = urllib.request.Request(url)
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    return req
