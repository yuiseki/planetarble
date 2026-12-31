from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given
from hypothesis import strategies as st

from planetarble.core import reuse


@given(st.binary(max_size=512), st.integers())
def test_reuse_tracks_recipe_and_artifact(data, zoom):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "artifact"
        path.write_bytes(data)
        source = reuse.content(path)
        key = reuse.digest({"source": source, "zoom": zoom})
        assert key == reuse.digest({"zoom": zoom, "source": source})
        assert not reuse.matches(path, key)
        for _ in range(2):
            reuse.record(path, key)
            assert reuse.matches(path, key)
            assert reuse.matches(path, key)
            assert not reuse.matches(
                path, reuse.digest({"source": source, "zoom": zoom + 1})
            )
        path.write_bytes(data + b"x")
        assert reuse.content(path) != source
        assert not reuse.matches(path, key)
