"""Download remote package URLs with progress reporting."""

from __future__ import annotations

import re
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional


class DownloadError(Exception):
    """Raised when downloading a remote package fails."""


def is_url(value: str) -> bool:
    s = value.strip()
    return s.startswith("http://") or s.startswith("https://")


def _filename_from_headers_or_url(url: str, headers) -> str:
    cd = headers.get("Content-Disposition") if headers else None
    if cd:
        match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.IGNORECASE)
        if match:
            name = Path(urllib.parse.unquote(match.group(1))).name
            if name:
                return name
    parsed = urllib.parse.urlparse(url)
    name = Path(urllib.parse.unquote(parsed.path)).name
    return name or "downloaded-package"


def download_url(
    url: str,
    *,
    progress_cb: Optional[Callable[[int, Optional[int]], None]] = None,
) -> Path:
    """Download URL into a temporary directory and return the saved file path."""
    url = url.strip()
    if not is_url(url):
        raise DownloadError(f"Geçersiz URL: {url}")

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutoInstaller/1.0 (+Linux)"},
    )
    tmp_dir = Path(tempfile.mkdtemp(prefix="autoinstaller-dl-"))
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            final_url = resp.geturl()
            filename = _filename_from_headers_or_url(final_url, resp.headers)
            dest = tmp_dir / filename
            total_header = resp.headers.get("Content-Length")
            total_bytes = int(total_header) if total_header and total_header.isdigit() else None

            downloaded = 0
            chunk_size = 64 * 1024
            with dest.open("wb") as out:
                while True:
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total_bytes)
            return dest
    except Exception as exc:
        raise DownloadError(f"İndirme başarısız oldu: {exc}") from exc
