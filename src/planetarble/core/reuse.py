"""Content and recipe keys for reusing completed raster builds."""

import hashlib
import json
import shutil
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4


def digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


def content(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def recipe(*parts: object) -> str:
    tools = {}
    for name in ("gdal", "gdalwarp", "gdal_translate", "gdal2mbtiles", "mb-util", "pmtiles"):
        path = shutil.which(name)
        if path:
            tools[path] = Path(path).stat().st_mtime_ns
    return digest(1, version("Pillow"), tools, parts)


def stamp(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def matches(path: Path, key: str) -> bool:
    try:
        return Path(f"{path}.recipe").read_text() == digest(key, stamp(path))
    except (OSError, UnicodeError):
        return False


def record(path: Path, key: str) -> None:
    marker = Path(f"{path}.recipe")
    temp = marker.with_name(f".{marker.name}.{uuid4().hex}")
    temp.write_text(digest(key, stamp(path)))
    temp.replace(marker)
