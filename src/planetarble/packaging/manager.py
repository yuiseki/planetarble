"""PMTiles packaging utilities."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Optional, Tuple

from planetarble.core.models import TileMetadata, utc_now
from planetarble.logging import get_logger, log_step

from .base import PackagingManager as PackagingProtocol

LOGGER = get_logger(__name__)


class PackagingError(RuntimeError):
    """Raised when PMTiles packaging commands fail."""


@contextmanager
def stage_release(destination: Path, dry_run: bool = False) -> Iterator[Path]:
    """Publish sibling files after success, restoring replaced files on error."""
    if dry_run:
        yield destination
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".release-") as folder:
        root = Path(folder)
        staged = root / destination.name
        yield staged
        if not staged.is_file() or not staged.stat().st_size:
            raise PackagingError(f"Missing or empty archive: {staged}")
        files = [f for f in root.iterdir() if f.is_file() and f != staged]
        backup = root / "previous"
        backup.mkdir()
        published: list[Path] = []
        try:
            for item in [*files, staged]:
                target = destination.parent / item.name
                if target.exists():
                    (backup / item.name).hardlink_to(target)
                item.replace(target)
                published.append(target)
        except BaseException:
            for target in reversed(published):
                previous = backup / target.name
                if previous.exists():
                    previous.replace(target)
                else:
                    target.unlink()
            raise


class PackagingManager(PackagingProtocol):
    """Convert MBTiles outputs into distribution-ready artifacts."""

    def __init__(self, *, dry_run: bool = False) -> None:
        self._dry_run = dry_run
        self._pmtiles_cli = shutil.which("pmtiles")
        if self._pmtiles_cli is None:
            LOGGER.warning("pmtiles CLI not found; packaging command will fail unless installed")

    def convert_to_pmtiles(self, mbtiles_path: Path, destination: Optional[Path] = None) -> Path:
        pmtiles_path = destination or mbtiles_path.with_suffix(".pmtiles")
        command = [
            self._pmtiles_cli or "pmtiles",
            "convert",
            str(mbtiles_path),
            str(pmtiles_path),
        ]
        log_step(LOGGER, phase="package", step="convert MBTiles to PMTiles", command=command)
        if not self._dry_run:
            try:
                subprocess.run(command, check=True)
            except subprocess.CalledProcessError as exc:  # pragma: no cover - depends on pmtiles CLI
                raise PackagingError(f"Command failed: {' '.join(command)}") from exc
        return pmtiles_path

    def set_header_center(self, pmtiles_path: Path, center: Tuple[float, float, int]) -> None:
        """Rewrite the header center in place, keeping the rest of the header.

        ``pmtiles convert`` (go-pmtiles 1.30.3) averages the bounds as E7
        int32 values; east of about 107.4 degrees the sum overflows and the
        header center lands on the other side of the globe.
        """
        cli = self._pmtiles_cli or "pmtiles"
        show = [cli, "show", str(pmtiles_path), "--header-json"]
        log_step(LOGGER, phase="package", step="set PMTiles header center", command=show,
                 extra={"center": list(center)})
        if self._dry_run:
            return
        try:
            header = json.loads(subprocess.run(show, check=True, capture_output=True, text=True).stdout)
            header["center"] = [float(center[0]), float(center[1]), int(center[2])]
            with tempfile.TemporaryDirectory() as scratch:
                header_path = Path(scratch) / "header.json"
                header_path.write_text(json.dumps(header), encoding="utf-8")
                subprocess.run([cli, "edit", str(pmtiles_path), "--header-json", str(header_path)],
                               check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as exc:
            raise PackagingError(f"Command failed: {' '.join(exc.cmd)}\n{exc.stderr or ''}") from exc

    def set_metadata(self, path: Path, name: str, attribution: str) -> None:
        if self._dry_run:
            return
        cli = self._pmtiles_cli or "pmtiles"
        data = json.loads(subprocess.check_output([cli, "show", str(path), "--metadata"]))
        data.update(name=name, attribution=attribution)
        with tempfile.TemporaryDirectory() as folder:
            meta = Path(folder) / "metadata.json"
            meta.write_text(json.dumps(data), encoding="utf-8")
            subprocess.run([cli, "edit", str(path), "--metadata", str(meta)], check=True)

    def restore_center(self, source: Path, path: Path) -> None:
        """Recover center after conversion, including longitudes east of 107 degrees."""
        if self._dry_run:
            return
        from planetarble.tiling.mbtiles import center_at, default_center

        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
            meta = dict(db.execute("SELECT name, value FROM metadata"))
        if "bounds" not in meta:
            return
        west, south, east, north = map(float, meta["bounds"].split(","))
        bounds = (west, south, east, north)
        lo, hi = int(meta.get("minzoom", 0)), int(meta.get("maxzoom", 30))
        center = default_center(bounds, lo, hi)
        if meta.get("center"):
            lon, lat, zoom = map(float, meta["center"].split(","))
            center = center_at((lon, lat), bounds, min(hi, max(lo, int(zoom))))
        self.set_header_center(path, center)

    def check_samples(self, archive: Path, source: Path) -> None:
        """Decode one addressed raster tile from each end of the pyramid."""
        if self._dry_run:
            return
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            samples = set()
            for order in ("ASC", "DESC"):
                row = db.execute(
                    "SELECT zoom_level,tile_column,tile_row FROM tiles "
                    f"ORDER BY zoom_level {order} LIMIT 1"
                ).fetchone()
                if not row:
                    raise PackagingError("No source tiles to check")
                z, x, tms_y = row
                samples.add((z, x, (1 << z) - 1 - tms_y))
        for z, x, y in sorted(samples):
            self.decode_tile(archive, z, x, y)

    def decode_tile(self, archive: Path, z: int, x: int, y: int) -> None:
        from PIL import Image

        try:
            data = subprocess.check_output(
                [self._pmtiles_cli or "pmtiles", "tile", str(archive), str(z), str(x), str(y)]
            )
            with Image.open(io.BytesIO(data)) as tile:
                tile.load()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise PackagingError(f"Cannot decode tile {z}/{x}/{y} in {archive}") from exc

    def verify(self, archive: Path) -> None:
        if not self._dry_run:
            subprocess.run([self._pmtiles_cli or "pmtiles", "verify", str(archive)], check=True)

    def generate_tilejson(self, pmtiles_path: Path, metadata: TileMetadata, destination: Optional[Path] = None) -> Path:
        tilejson_path = destination or pmtiles_path.with_suffix(".tilejson.json")
        if not self._dry_run:
            tilejson_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "tilejson": "3.0.0",
            "name": metadata.name,
            "description": metadata.description,
            "version": metadata.version,
            "attribution": metadata.attribution,
            "bounds": metadata.bounds,
            "center": metadata.center,
            "minzoom": metadata.minzoom,
            "maxzoom": metadata.maxzoom,
            "format": metadata.format.lower(),
            "scheme": metadata.scheme,
            "tiles": [f"pmtiles://{pmtiles_path.name}"],
            "created_at": utc_now().isoformat() + "Z",
        }
        log_step(LOGGER, phase="package", step="write TileJSON metadata", extra={"path": str(tilejson_path)})
        if not self._dry_run:
            tilejson_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return tilejson_path

    def create_distribution_package(
        self,
        pmtiles_path: Path,
        *,
        tilejson_path: Path,
        manifest_path: Path,
        license_text: str,
        destination: Optional[Path] = None,
    ) -> Path:
        package_dir = destination or pmtiles_path.parent / "distribution"


        log_step(
            LOGGER,
            phase="package",
            step="assemble distribution package",
            extra={"directory": str(package_dir)},
        )
        if not self._dry_run:
            with stage_release(package_dir / pmtiles_path.name) as staged:
                shutil.copy2(pmtiles_path, staged)
                shutil.copy2(tilejson_path, staged.parent / tilejson_path.name)
                if manifest_path.exists():
                    shutil.copy2(manifest_path, staged.parent / manifest_path.name)
                staged.with_suffix(".LICENSE_AND_CREDITS.txt").write_text(license_text, encoding="utf-8")
        return package_dir
