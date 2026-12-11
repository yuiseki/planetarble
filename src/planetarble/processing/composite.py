"""Pure temporal-compositing helpers for cloud-free mosaicking.

The per-pixel median over a stack of co-registered observations is the standard
robust way to remove residual clouds, cloud shadows and haze that a per-scene
QA mask (Fmask) misses: a thin cloud or haze pixel is an outlier in time, and
the median rejects it as long as the majority of observations are clear. It also
fills small gaps left by masking, as long as at least one scene saw the ground.

This module is deliberately free of GDAL so the statistics can be unit tested
directly; the GDAL wiring that warps scenes onto a common grid and streams
blocks through here lives in ``planetarble.processing.hls_mosaic``.
"""

from __future__ import annotations

import warnings

import numpy as np


def dilate_boolean(mask: np.ndarray, iterations: int) -> np.ndarray:
    """Grow a boolean mask by ``iterations`` pixels (4-connected dilation).

    Used to buffer the Fmask cloud mask so the semi-transparent cloud fringe
    Fmask labels "clear" is also dropped. Pure numpy (no scipy dependency).
    """
    steps = max(0, int(iterations))
    if steps == 0:
        return np.asarray(mask, dtype=bool)
    out = np.array(mask, dtype=bool, copy=True)
    buf = np.empty_like(out)
    for _ in range(steps):
        np.copyto(buf, out)
        buf[:-1, :] |= out[1:, :]
        buf[1:, :] |= out[:-1, :]
        buf[:, :-1] |= out[:, 1:]
        buf[:, 1:] |= out[:, :-1]
        out, buf = buf, out
    return out


def median_composite(stack: np.ndarray, nodata: int = 0) -> np.ndarray:
    """Per-pixel median over a (N, H, W) stack, ignoring ``nodata``.

    Pixels equal to ``nodata`` in a scene are excluded from that pixel's median.
    Where every scene is ``nodata`` (no clear observation), the result stays
    ``nodata``. The output keeps the input dtype (values are rounded to nearest).
    """
    arr = np.asarray(stack)
    if arr.ndim != 3:
        raise ValueError("stack must have shape (N, H, W)")

    if (
        nodata == 0
        and np.issubdtype(arr.dtype, np.unsignedinteger)
        and arr.dtype.itemsize <= 4
    ):
        return _median_composite_unsigned_zero(arr)

    work = arr.astype(np.float32)
    work[arr == nodata] = np.nan

    with warnings.catch_warnings():
        # all-nodata columns produce an expected "All-NaN slice" warning
        warnings.simplefilter("ignore", category=RuntimeWarning)
        median = np.nanmedian(work, axis=0)

    filled = np.where(np.isnan(median), float(nodata), np.rint(median))
    return filled.astype(arr.dtype)


def _median_composite_unsigned_zero(arr: np.ndarray) -> np.ndarray:
    """Fast integer median for unsigned arrays where ``nodata == 0``.

    Skips all-nodata pixels, transposes only active pixels into a C-contiguous
    ``(M, N)`` buffer for cache-friendly in-place last-axis sorting in the
    native integer dtype, and computes exact round-half-to-even medians
    matching ``np.rint((a + b) / 2)``.
    """
    n, h, w = arr.shape
    out = np.zeros((h, w), dtype=arr.dtype)
    if n == 0:
        return out
    valid = np.count_nonzero(arr, axis=0)
    active = valid > 0
    if not np.any(active):
        return out

    sub = np.ascontiguousarray(arr[:, active].T)
    sub.sort(axis=1)

    v_act = valid[active]
    z_act = n - v_act
    lo = z_act + ((v_act - 1) >> 1)
    hi = z_act + (v_act >> 1)
    rows = np.arange(sub.shape[0])
    sum_dtype = np.uint32 if arr.dtype.itemsize <= 2 else np.uint64
    sum_ab = sub[rows, lo].astype(sum_dtype) + sub[rows, hi].astype(sum_dtype)
    half = sum_ab >> 1
    out[active] = (half + (sum_ab & half & 1)).astype(arr.dtype)
    return out
