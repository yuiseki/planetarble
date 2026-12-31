"""Download helpers with retry and checksum support."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, Optional

from planetarble.logging import get_logger, log_progress, log_skip

from .catalog import AssetCatalog, AssetRecord
from .transfer import complete

LOGGER = get_logger(__name__)


@dataclass
class DownloadResult:
    """Outcome of fetching an asset."""

    asset: AssetRecord
    path: Path
    url: str
    sha256: str
    size_bytes: int


class DownloadError(RuntimeError):
    """Raised when an asset cannot be downloaded after retries."""


def calculate_sha256(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Return the SHA256 of a file using buffered reads."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _reject_partial(pending: Path, control: Path) -> None:
    for path in (pending, control):
        if path.exists():
            path.replace(path.with_name(path.name + ".rejected"))


class DownloadManager:
    """Coordinate dataset downloads according to the asset catalog."""

    def __init__(
        self,
        data_directory: Path,
        catalog: AssetCatalog,
        *,
        retries: int = 3,
        backoff_seconds: float = 2.0,
        timeout: int = 120,
        use_aria2: bool = True,
    ) -> None:
        self._data_directory = data_directory
        self._catalog = catalog
        self._retries = retries
        self._backoff = backoff_seconds
        self._timeout = timeout
        self._aria2_available = shutil.which("aria2c") is not None
        self._use_aria2 = use_aria2 and self._aria2_available
        if use_aria2 and not self._aria2_available:
            LOGGER.warning("aria2c requested but not found in PATH; falling back to urllib")
        self._results: Dict[str, DownloadResult] = {}

    @property
    def results(self) -> Dict[str, DownloadResult]:
        return dict(self._results)

    def download(self, asset_id: str, *, force: bool = False) -> DownloadResult:
        asset = self._catalog.get(asset_id)
        target = asset.target_path(self._data_directory)
        target.parent.mkdir(parents=True, exist_ok=True)

        legacy_control = target.with_name(target.name + ".aria2")
        if not force and target.exists() and target.stat().st_size and not legacy_control.exists():
            sha256 = calculate_sha256(target)
            size_bytes = target.stat().st_size
            log_skip(
                LOGGER,
                phase="acquire",
                reason="asset cached",
                path=str(target),
                extra={"asset_id": asset_id},
            )
            cached_url = asset.urls[0] if asset.urls else "cached"
            result = DownloadResult(
                asset=asset,
                path=target,
                url=cached_url,
                sha256=sha256,
                size_bytes=size_bytes,
            )
            self._validate_expected_checksum(asset, result)
            self._results[asset_id] = result
            return result

        last_error: Optional[Exception] = None
        for url in asset.urls:
            for attempt in range(1, self._retries + 1):
                try:
                    LOGGER.info(
                        "downloading asset %s from %s (attempt %d/%d) using %s",
                        asset_id,
                        url,
                        attempt,
                        self._retries,
                        "aria2c" if self._use_aria2 else "urllib",
                    )
                    pending = target.with_name(target.name + ".pending")
                    control = pending.with_name(pending.name + ".aria2")
                    resuming = self._use_aria2 and control.exists()
                    try:
                        sha256, size_bytes = self._fetch(url, pending)
                    except DownloadError:
                        # Retry a failed resume without reusing the same partial state.
                        if resuming:
                            _reject_partial(pending, control)
                        raise
                    if not size_bytes or (asset.expected_sha256 and asset.expected_sha256 != sha256):
                        _reject_partial(pending, control)
                        if not size_bytes:
                            raise DownloadError("Empty download")
                    result = DownloadResult(
                        asset=asset,
                        path=target,
                        url=url,
                        sha256=sha256,
                        size_bytes=size_bytes,
                    )
                    self._validate_expected_checksum(asset, result)
                    pending.replace(target)
                    legacy_control.unlink(missing_ok=True)
                    self._results[asset_id] = result
                    return result
                except Exception as exc:  # pragma: no cover - network failure path
                    last_error = exc
                    LOGGER.warning(
                        "download failed for %s from %s on attempt %d/%d: %s",
                        asset_id,
                        url,
                        attempt,
                        self._retries,
                        exc,
                    )
                    if attempt < self._retries:
                        time.sleep(self._backoff * attempt)
            LOGGER.info("asset %s: moving to next URL", asset_id)
        LOGGER.error("exhausted all URLs for asset %s", asset_id)
        raise DownloadError(f"Unable to download asset {asset_id}") from last_error

    def download_many(self, asset_ids: Iterable[str], *, force: bool = False) -> Dict[str, DownloadResult]:
        ids = list(asset_ids)
        total = len(ids)
        results: Dict[str, DownloadResult] = {}
        start_time = time.monotonic()
        for index, asset_id in enumerate(ids, start=1):
            result = self.download(asset_id, force=force)
            results[asset_id] = result
            elapsed = time.monotonic() - start_time
            if total:
                percent = round((index / total) * 100, 1)
                log_progress(
                    LOGGER,
                    phase="acquire",
                    step="download assets",
                    current=index,
                    total=total,
                    percent=percent,
                    elapsed=f"{elapsed:.1f}s",
                )
        return results

    def _fetch(self, url: str, destination: Path) -> tuple[str, int]:
        if self._use_aria2:
            return self._fetch_with_aria2(url, destination)
        request = urllib.request.Request(url, headers={"User-Agent": "Planetarble/0.1"})
        temp_path = destination.with_suffix(destination.suffix + ".part")
        with urllib.request.urlopen(request, timeout=self._timeout) as response:  # nosec B310
            sha256 = hashlib.sha256()
            size_bytes = 0
            with temp_path.open("wb") as handle:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    sha256.update(chunk)
                    size_bytes += len(chunk)
            if not complete(size_bytes, getattr(response, "headers", {})):
                raise DownloadError("Empty or incomplete download")
        temp_path.replace(destination)
        computed = sha256.hexdigest()
        return computed, size_bytes

    def _fetch_with_aria2(self, url: str, destination: Path) -> tuple[str, int]:
        destination.parent.mkdir(parents=True, exist_ok=True)
        command = [
            "aria2c",
            "--continue=true",
            f"--max-tries={self._retries}",
            f"--retry-wait={int(self._backoff)}",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--file-allocation=none",
            "--summary-interval=0",
            "--console-log-level=warn",
            "--dir",
            str(destination.parent),
            "--out",
            destination.name,
            url,
        ]
        LOGGER.debug("aria2c command: %s", " ".join(command))
        try:
            subprocess.run(command, check=True)  # pragma: no cover - requires aria2c
        except subprocess.CalledProcessError as exc:
            raise DownloadError(f"aria2c failed for {url}") from exc
        sha256 = calculate_sha256(destination)
        size_bytes = destination.stat().st_size
        return sha256, size_bytes

    def _validate_expected_checksum(self, asset: AssetRecord, result: DownloadResult) -> None:
        if asset.expected_sha256 and asset.expected_sha256 != result.sha256:
            raise DownloadError(
                f"Checksum mismatch for {asset.asset_id}: expected {asset.expected_sha256}, got {result.sha256}"
            )
