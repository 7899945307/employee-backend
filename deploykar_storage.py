"""DeployKar storage bucket, used through its Storage API.

Wire a bucket to this backend on the DeployKar canvas and keep the suggested variable names:
  DEPLOYKAR_STORAGE_URL    https://storage.deploykar.tech/v1/b/<bucket>
  DEPLOYKAR_STORAGE_TOKEN  dks_live_…  (read + write; keep it on the server)
"""

import os

import requests

TIMEOUT = 30


class StorageError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def configured():
    return bool(os.getenv("DEPLOYKAR_STORAGE_URL") and os.getenv("DEPLOYKAR_STORAGE_TOKEN"))


def bucket_name():
    url = os.getenv("DEPLOYKAR_STORAGE_URL", "").rstrip("/")
    return url.rsplit("/", 1)[-1] if configured() else None


def _call(method, path, **kwargs):
    if not configured():
        raise StorageError(503, "No storage bucket is connected. Wire a bucket to this backend in DeployKar and restart it.")
    headers = {"Authorization": f"Bearer {os.environ['DEPLOYKAR_STORAGE_TOKEN']}", **kwargs.pop("headers", {})}
    url = os.environ["DEPLOYKAR_STORAGE_URL"].rstrip("/") + path
    try:
        response = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as error:
        raise StorageError(503, f"Storage is unreachable: {type(error).__name__}") from error
    if response.status_code >= 400:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = f"Storage returned {response.status_code}."
        raise StorageError(response.status_code, message)
    return response


def _quote(path):
    return requests.utils.quote(path, safe="/")


def put_file(path, data, content_type):
    """Upload bytes to path inside the bucket. Returns {"path", "size", "etag"}."""
    return _call("PUT", f"/objects/{_quote(path)}", data=data,
                 headers={"Content-Type": content_type or "application/octet-stream"}).json()


def list_files(prefix=""):
    files, cursor = [], None
    while True:
        params = {"prefix": prefix, "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        page = _call("GET", "/objects", params=params).json()
        files += page["files"]
        cursor = page.get("cursor")
        if not cursor:
            return files


def delete_file(path):
    _call("DELETE", f"/objects/{_quote(path)}")


def share_link(path, expires_in=3600):
    """A link a browser can open without the token (works for private buckets). Returns {"url", "expires_at"}."""
    return _call("POST", "/share", json={"path": path, "expires_in": expires_in}).json()
