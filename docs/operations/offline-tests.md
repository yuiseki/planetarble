# Offline regression and mutation tests

Install the locked dev group before running tests. The collection-only environment
needs no system GDAL or NumPy. Tests that require them use pytest.importorskip.
The standard environment in the README also runs raster tests.

```bash
uv run --offline ruff check src tests
uv run --offline mypy src
uv run --offline pytest -v
uv run --offline pytest tests/unit/test_properties_*.py --hypothesis-show-statistics
uv run --offline mutmut run --max-children 4
uv run --offline mutmut results
```

Use a fresh checkout for an uncached mutation baseline. The selection in
pyproject.toml runs fast deterministic tests for core, configuration, manifest
serialization, XYZ downloads and CLI artifact checks. Run the full pytest suite
separately for randomized examples and local HTTP tests. Inspect a survivor
with `uv run --offline mutmut show MUTANT_NAME`. Record killed / generated per
module and list uncovered mutants separately. Recheck counts after source edits
because refactoring changes the denominator.

## Test contracts

- Mock external HTTP clients and subprocesses. The pytest fixture rejects
  non-loopback Python socket connections and hostname resolution during tests.
  Use temporary files and loopback for Range requests.
- A successful download contains bytes. Identity responses with Content-Length
  must match it. A compressed response can have a different decoded size.
  The download manager validates a sibling .pending file before replacing the
  published file. A failed aria2 resume quarantines partial state with a
  .rejected suffix. Without a checksum a nonempty file of the right size can
  still contain corrupt data.
- The local server serves the first range, clamps its end to EOF, and returns
  an empty 416 with Content-Range for unsatisfiable ranges.
- Bounding boxes require increasing longitude and latitude within world bounds.
  Zoom values are integers in 0..30. Region names must be nonempty and
  land_only must be a YAML boolean.
- Hypothesis checks tile indices, partitions of the land-filtered HLS plan,
  per-shard ordering and multiplicity, temporal scene bins and reuse markers.
  Preserve any failing example as an explicit regression before fixing it.
