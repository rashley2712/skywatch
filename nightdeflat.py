#!/usr/bin/env python3
"""Lightweight night-sky deflat, lunar-glare HDR, and star-enhancement pipeline (pure NumPy + Pillow).

Designed for Raspberry Pi Zero 2 W (float32, <30 MB peak working set at 1152x648):
1. Hot-pixel suppression on isolated single-pixel outliers.
2. Per-channel median-normalized flat division using a linear master clear-sky flat:
   removes lens vignetting, dried dome spots, cyan AWB cast, and static warm/bright
   foreground obstructions (walls, rooflines, bezel glints).
3. Iteratively clipped 2D cubic background removal + localized 2D asymmetric lunar
   scatter apron subtraction around any detected Moon core.
4. Optional double-exposure HDR Moon disk + delicate atmospheric corona composite
   using a companion millisecond gain-1 short exposure (<stem>_short.jpg).
5. Hybrid 5x5 point-source star isolator + 16x16 lower-quantile bicubic extended
   background gate + Lupton highlight-safe asinh stretch (zero sandpaper stippling,
   zero planet boxes, zero dark-edge cloud chroma spikes, and vivid star colors).
"""

import math
from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np
import PIL.Image

# Precomputed 256-entry sRGB -> linear float32 lookup table (fast & low-memory on Pi)
_U8_NORM = np.arange(256, dtype=np.float32) / 255.0
_SRGB_TO_LINEAR_LUT = np.where(
    _U8_NORM <= 0.04045,
    _U8_NORM / 12.92,
    np.power((_U8_NORM + 0.055) / 1.055, 2.4),
).astype(np.float32)


def srgb_to_linear_lut(arr_u8: np.ndarray) -> np.ndarray:
    """Fast LUT conversion from uint8 sRGB to linear light float32 in [0, 1]."""
    return _SRGB_TO_LINEAR_LUT[arr_u8]


def _box_blur_3x3(arr: np.ndarray) -> np.ndarray:
    """Memory-frugal pure-NumPy 3x3 mean filter for 3D (H, W, C) float32 arrays."""
    h, w, c = arr.shape
    p = np.pad(arr, ((1, 1), (1, 1), (0, 0)), mode="edge")
    acc = np.zeros((h, w, c), dtype=np.float32)
    for dy in range(3):
        for dx in range(3):
            acc += p[dy : dy + h, dx : dx + w]
    acc *= np.float32(1.0 / 9.0)
    return acc


def suppress_hot_pixels(rgb: np.ndarray, threshold_sigma: float = 7.0) -> np.ndarray:
    """Replace isolated 1-pixel hot-pixel spikes without attenuating 2+ pixel stars.

    Uses streaming 8-neighbor accumulation (mean/std/max) instead of stacking an
    (8, H, W, 3) array so peak RAM stays tiny and runs fast on Pi Zero 2 W.
    """
    h, w, c = rgb.shape
    padded = np.pad(rgb, ((1, 1), (1, 1), (0, 0)), mode="edge")
    ring_sum = np.zeros((h, w, c), dtype=np.float32)
    ring_sq = np.zeros((h, w, c), dtype=np.float32)
    ring_max = np.full((h, w, c), -1e9, dtype=np.float32)
    tmp = np.empty((h, w, c), dtype=np.float32)

    for dy, dx in ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)):
        nb = padded[1 + dy : 1 + dy + h, 1 + dx : 1 + dx + w]
        ring_sum += nb
        np.multiply(nb, nb, out=tmp)
        ring_sq += tmp
        np.maximum(ring_max, nb, out=ring_max)

    del padded
    ring_mean = ring_sum
    ring_mean *= np.float32(0.125)
    ring_sq *= np.float32(0.125)
    np.multiply(ring_mean, ring_mean, out=tmp)
    ring_sq -= tmp
    np.maximum(ring_sq, np.float32(0.0), out=ring_sq)
    np.sqrt(ring_sq, out=ring_sq)
    ring_sq += np.float32(1e-4)
    ring_sq *= np.float32(threshold_sigma)

    np.subtract(rgb, ring_mean, out=tmp)
    cond1 = tmp > ring_sq
    np.subtract(rgb, ring_max, out=tmp)
    cond2 = tmp > ring_sq
    cond1 &= cond2
    del ring_sq, ring_max, tmp, cond2

    out = rgb.copy()
    out[cond1] = ring_mean[cond1]
    return out


def compute_twilight_blend(
    sun_elevation: Optional[float],
    start_alt: float = -10.0,
    full_alt: float = -14.0,
) -> float:
    """Return blend weight in [0, 1]: 0 above start_alt, 1 below full_alt."""
    if sun_elevation is None:
        return 1.0
    alt = float(sun_elevation)
    if full_alt >= start_alt:
        return 1.0 if alt <= full_alt else 0.0
    if alt >= start_alt:
        return 0.0
    if alt <= full_alt:
        return 1.0
    return float((start_alt - alt) / (start_alt - full_alt))


def compute_moon_short_exposure(
    ephem_data: Optional[Dict[str, Any]],
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[float]:
    """Compute companion short Moon-disk exposure in seconds (at gain=1.0) on moonlit nights.

    Returns None during daytime/twilight or when the Moon is below minMoonElevation or
    fainter than minMoonIllumination, or when doubleExposure is disabled.
    Calibrated on IMX477 + fisheye dome (~1.2 ms Full Moon at zenith -> ~185-215 DN peak).
    """
    opts = cfg or {}
    if not opts.get("enabled", True) or not opts.get("doubleExposure", True):
        return None
    ephem = ephem_data or {}
    if not ephem.get("night", False):
        return None

    sun_alt = ephem.get("sunElevation")
    max_sun_alt = float(opts.get("maxSunElevation", -12.0))
    if sun_alt is not None and float(sun_alt) > max_sun_alt:
        return None

    moon_alt = float(ephem.get("moonElevation", -90.0))
    min_moon_alt = float(opts.get("minMoonElevation", 2.0))
    if moon_alt <= min_moon_alt:
        return None

    moon_illum = float(ephem.get("moonIllumination", 0.0))
    min_moon_illum = float(opts.get("minMoonIllumination", 5.0))
    if moon_illum < min_moon_illum:
        return None

    base_sec = float(opts.get("shortBaseExposureSec", 0.0012))
    min_sec = float(opts.get("shortMinExposureSec", 0.0004))
    max_sec = float(opts.get("shortMaxExposureSec", 0.0080))

    # Lit-limb surface brightness factor (opposition surge + compact ~7px PSF dilution on crescents)
    phase_factor = max(0.18, (min(100.0, max(1.0, moon_illum)) / 100.0) ** 0.75)

    # Kasten-Young airmass atmospheric extinction (k_V ~ 0.11 mag/airmass -> 10^(-0.11*(X-1)))
    sin_alt = math.sin(math.radians(max(2.0, min(90.0, moon_alt))))
    airmass = min(12.0, 1.0 / (sin_alt + 0.025 * math.exp(-11.0 * sin_alt)))
    extinction_trans = 10.0 ** (-0.11 * max(0.0, airmass - 1.0))

    texp = base_sec / max(0.05, phase_factor * extinction_trans)
    return round(max(min_sec, min(max_sec, texp)), 6)


def resize_master_sky(master_lin: np.ndarray, target_size: Tuple[int, int]) -> np.ndarray:
    """Resize a (H, W, 3) float32 linear master flat to target_size=(width, height)."""
    target_w, target_h = int(target_size[0]), int(target_size[1])
    if master_lin.shape[0] == target_h and master_lin.shape[1] == target_w:
        return master_lin.astype(np.float32, copy=False)
    channels = []
    for c in range(3):
        ch_img = PIL.Image.fromarray(master_lin[..., c].astype(np.float32), mode="F")
        ch_resized = ch_img.resize((target_w, target_h), PIL.Image.Resampling.BILINEAR)
        channels.append(np.asarray(ch_resized, dtype=np.float32))
    return np.stack(channels, axis=-1)


def load_master_sky(path: str, target_size: Optional[Tuple[int, int]] = None) -> np.ndarray:
    """Load a linear master sky flat from .npz ('master' key) or .npy."""
    if path.endswith(".npz"):
        with np.load(path) as data:
            master = np.asarray(data["master"], dtype=np.float32)
    else:
        master = np.asarray(np.load(path), dtype=np.float32)
    if master.ndim != 3 or master.shape[2] != 3:
        raise ValueError(f"Master sky must have shape (H, W, 3), got {master.shape}")
    if target_size is not None:
        master = resize_master_sky(master, target_size)
    return np.clip(master, 1e-4, 1.0).astype(np.float32, copy=False)


def save_compact_master_sky(
    master_lin: np.ndarray, out_path: str, target_size: Optional[Tuple[int, int]] = None
) -> None:
    """Save a compact float16 compressed .npz master sky flat suitable for Raspberry Pi."""
    m = master_lin.astype(np.float32, copy=False)
    if target_size is not None:
        m = resize_master_sky(m, target_size)
    np.savez_compressed(out_path, master=np.clip(m, 0.0, 1.0).astype(np.float16), linear=np.array(True))


def _erode_and_feather_mask(mask: np.ndarray, ds: int = 8) -> np.ndarray:
    """Erode foreground/bezel boundaries inward ~8px and feather smoothly to eliminate edge reflection puffs."""
    h, w = mask.shape
    gh, gw = max(16, h // ds), max(16, w // ds)
    small = np.asarray(
        PIL.Image.fromarray(mask.astype(np.float32), mode="F").resize((gw, gh), PIL.Image.Resampling.BILINEAR),
        dtype=np.float32,
    )
    p = np.pad(small, ((1, 1), (1, 1)), mode="edge")
    eroded = p[1:-1, 1:-1].copy()
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy or dx:
                np.minimum(eroded, p[1 + dy : 1 + dy + gh, 1 + dx : 1 + dx + gw], out=eroded)
    p2 = np.pad(eroded, ((1, 1), (1, 1)), mode="edge")
    feathered = (
        np.float32(0.25) * p2[1:-1, 1:-1]
        + np.float32(0.125) * (p2[:-2, 1:-1] + p2[2:, 1:-1] + p2[1:-1, :-2] + p2[1:-1, 2:])
        + np.float32(0.0625) * (p2[:-2, :-2] + p2[:-2, 2:] + p2[2:, :-2] + p2[2:, 2:])
    )
    return np.asarray(
        PIL.Image.fromarray(feathered, mode="F").resize((w, h), PIL.Image.Resampling.BILINEAR),
        dtype=np.float32,
    )


def detect_lunar_core(arr_u8: np.ndarray, sky_mask: np.ndarray) -> Optional[Tuple[float, float, float]]:
    """Detect a compact saturated lunar bloom disk inside sky_mask.

    Returns (cy_px, cx_px, r_core_px) in arr_u8 coordinates, or None if no compact Moon disk
    is present (distinguishing a compact lunar bloom from sprawling overcast cloud decks).
    """
    h, w, _ = arr_u8.shape
    gh = min(h, max(16, h // 8))
    gw = min(w, max(16, w // 8))
    ys = np.linspace(0, h - 1, gh).astype(np.int32)
    xs = np.linspace(0, w - 1, gw).astype(np.int32)
    sub_u8 = arr_u8[np.ix_(ys, xs)]
    sub_sky = sky_mask[np.ix_(ys, xs)] > np.float32(0.25)
    sat = sub_sky & (np.min(sub_u8, axis=-1) >= 225)
    n_sat = int(np.count_nonzero(sat))
    sky_cnt = max(1, int(np.count_nonzero(sub_sky)))
    sat_frac = n_sat / float(sky_cnt)
    if n_sat < 5 or sat_frac > 0.24:
        return None
    yy, xx = np.nonzero(sat)
    cy = float(np.median(yy))
    cx = float(np.median(xx))
    dists = np.sqrt((yy - cy) ** 2 + (xx - cx) ** 2)
    expected_r = math.sqrt(n_sat / math.pi)
    compact_mult = 1.75 if sat_frac > 0.10 else 2.3
    if float(np.percentile(dists, 90)) > max(4.5, compact_mult * expected_r):
        return None
    scale_y = h / float(gh)
    scale_x = w / float(gw)
    r_core_px = max(8.0, float(np.percentile(dists, 85)) * 0.5 * (scale_x + scale_y))
    if r_core_px > 0.22 * float(max(w, h)):
        return None
    return (cy * scale_y, cx * scale_x, r_core_px)


def _estimate_tile_quantile_bg(arr2d: np.ndarray, tile: int = 16, q: float = 40.0) -> np.ndarray:
    """Star-immune smooth 2D extended background via coarse tile lower-quantile + bicubic upsample."""
    h, w = arr2d.shape
    eff_tile = max(4, min(tile, min(h, w) // 6)) if min(h, w) >= 24 else 4
    ny = max(4, int(round(h / eff_tile)))
    nx = max(4, int(round(w / eff_tile)))
    pad_h = (ny - (h % ny)) % ny
    pad_w = (nx - (w % nx)) % nx
    padded = np.pad(arr2d, ((0, pad_h), (0, pad_w)), mode="edge") if (pad_h or pad_w) else arr2d
    bh, bw = padded.shape[0] // ny, padded.shape[1] // nx
    blocks = padded.reshape(ny, bh, nx, bw).transpose(0, 2, 1, 3).reshape(ny, nx, bh * bw)
    coarse = np.percentile(blocks, q, axis=2).astype(np.float32)
    p = np.pad(coarse, ((1, 1), (1, 1)), mode="edge")
    coarse = (
        np.float32(0.25) * p[1:-1, 1:-1]
        + np.float32(0.125) * (p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:])
        + np.float32(0.0625) * (p[:-2, :-2] + p[:-2, 2:] + p[2:, :-2] + p[2:, 2:])
    )
    return np.asarray(
        PIL.Image.fromarray(coarse, mode="F").resize((w, h), PIL.Image.Resampling.BICUBIC),
        dtype=np.float32,
    )


def _subtract_2d_lunar_glare(
    f: np.ndarray,
    core: Tuple[float, float, float],
    suppress_inner_bloom: bool = False,
) -> np.ndarray:
    """Subtract localized asymmetric 2D dome/Mie lunar scatter apron around core=(cy, cx, r_core).

    Tapers smoothly to 0 far from the Moon so distant clouds are untouched. When suppress_inner_bloom
    is True (companion short Moon exposure available), subtracts right through the saturated long-exposure
    pancake; otherwise shrinks the saturated pancake to a compact soft lunar orb.
    Returns the subtracted luminance map for local diffuse-glare HDR threshold damping.
    """
    h, w, _ = f.shape
    cy, cx, r_core = core
    r_eff = min(r_core, 0.075 * float(max(w, h)))
    tile = max(16, min(int(round(r_eff * 0.9)), 72, max(16, min(h, w) // 5)))
    ny = max(5, int(round(h / tile)))
    nx = max(5, int(round(w / tile)))
    ys = np.linspace(0, h - 1, ny, dtype=np.float32)
    xs = np.linspace(0, w - 1, nx, dtype=np.float32)
    yy, xx = np.meshgrid(ys, xs, indexing="ij")
    rr = np.sqrt((yy - np.float32(cy)) ** 2 + (xx - np.float32(cx)) ** 2)

    outer_sigma = min(5.4 * r_core, max(2.2 * r_core, 0.30 * float(max(w, h))))
    outer_w = np.exp(-0.5 * (rr / np.float32(outer_sigma)) ** 2).astype(np.float32)
    if suppress_inner_bloom:
        w_coarse = np.float32(0.98) * outer_w
    else:
        inner_taper = np.clip(
            (rr - np.float32(0.35 * r_core)) / np.float32(max(8.0, 0.65 * r_core)),
            np.float32(0.0),
            np.float32(1.0),
        )
        w_coarse = np.float32(0.95) * outer_w * inner_taper

    pad_h = (ny - (h % ny)) % ny
    pad_w = (nx - (w % nx)) % nx
    padded = np.pad(f, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge") if (pad_h or pad_w) else f
    bh, bw = padded.shape[0] // ny, padded.shape[1] // nx

    halo_lum_coarse = np.zeros((ny, nx), dtype=np.float32)
    lum_weights = (0.2126, 0.7152, 0.0722)
    q_val = 50.0 if suppress_inner_bloom else 42.0
    for c in range(3):
        blocks = padded[..., c].reshape(ny, bh, nx, bw).transpose(0, 2, 1, 3).reshape(ny, nx, bh * bw)
        c_bg = np.maximum(0.0, np.percentile(blocks, q_val, axis=2)).astype(np.float32)
        p = np.pad(c_bg, ((1, 1), (1, 1)), mode="edge")
        c_bg = (
            np.float32(0.25) * p[1:-1, 1:-1]
            + np.float32(0.125) * (p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:])
            + np.float32(0.0625) * (p[:-2, :-2] + p[:-2, 2:] + p[2:, :-2] + p[2:, 2:])
        )
        sub_c = c_bg * w_coarse
        halo_lum_coarse += np.float32(lum_weights[c]) * sub_c
        full_sub = np.asarray(
            PIL.Image.fromarray(sub_c, mode="F").resize((w, h), PIL.Image.Resampling.BICUBIC),
            dtype=np.float32,
        )
        f[..., c] -= full_sub

    return np.asarray(
        PIL.Image.fromarray(np.maximum(halo_lum_coarse, 0.0), mode="F").resize((w, h), PIL.Image.Resampling.BILINEAR),
        dtype=np.float32,
    )


def extract_short_moon_layer(
    short_arr_u8: np.ndarray,
    long_arr_u8: np.ndarray,
    sky_mask: np.ndarray,
    wb: np.ndarray,
    fallback_core: Optional[Tuple[float, float, float]] = None,
) -> Optional[Tuple[int, int, int, int, np.ndarray, np.ndarray, Tuple[float, float, float]]]:
    """Extract unsaturated Moon disk + soft atmospheric corona from short exposure for HDR blend.

    Uses both radial smoothstep and dilated long-exposure saturation mask so even asymmetric/oval
    long-exposure bloom lobes are seamlessly replaced with zero residual crescent ring.
    """
    h, w, _ = short_arr_u8.shape
    s_lin = srgb_to_linear_lut(short_arr_u8) * wb[None, None, :]
    s_lum_u8 = (
        np.float32(0.2126) * short_arr_u8[..., 0]
        + np.float32(0.7152) * short_arr_u8[..., 1]
        + np.float32(0.0722) * short_arr_u8[..., 2]
    ) * (sky_mask > np.float32(0.25))

    if fallback_core is not None:
        cy0, cx0, rc0 = fallback_core
        y_lo = max(0, int(cy0 - 1.6 * rc0))
        y_hi = min(h, int(cy0 + 1.6 * rc0) + 1)
        x_lo = max(0, int(cx0 - 1.6 * rc0))
        x_hi = min(w, int(cx0 + 1.6 * rc0) + 1)
        roi_u8 = s_lum_u8[y_lo:y_hi, x_lo:x_hi]
        if roi_u8.size == 0 or float(np.max(roi_u8)) < 25.0:
            return None
        peak_val = float(np.max(roi_u8))
        hot = roi_u8 >= max(20.0, peak_val * 0.45)
        yy_r, xx_r = np.nonzero(hot)
        w_r = roi_u8[hot]
        cy = y_lo + float(np.sum(yy_r * w_r) / np.sum(w_r))
        cx = x_lo + float(np.sum(xx_r * w_r) / np.sum(w_r))
        r_bloom = rc0
    else:
        peak_val = float(np.max(s_lum_u8))
        if peak_val < 30.0:
            return None
        idx = int(np.argmax(s_lum_u8))
        py, px = divmod(idx, w)
        y_lo, y_hi = max(0, py - 40), min(h, py + 41)
        x_lo, x_hi = max(0, px - 40), min(w, px + 41)
        roi_u8 = s_lum_u8[y_lo:y_hi, x_lo:x_hi]
        hot = roi_u8 >= max(20.0, peak_val * 0.45)
        yy_r, xx_r = np.nonzero(hot)
        w_r = roi_u8[hot]
        cy = y_lo + float(np.sum(yy_r * w_r) / np.sum(w_r))
        cx = x_lo + float(np.sum(xx_r * w_r) / np.sum(w_r))
        search_r = int(0.24 * float(max(w, h)))
        sy0, sy1 = max(0, int(cy) - search_r), min(h, int(cy) + search_r + 1)
        sx0, sx1 = max(0, int(cx) - search_r), min(w, int(cx) + search_r + 1)
        sub_min = np.min(long_arr_u8[sy0:sy1:2, sx0:sx1:2], axis=-1)
        sub_sky = sky_mask[sy0:sy1:2, sx0:sx1:2] > np.float32(0.25)
        sat_loc = sub_sky & (sub_min >= 225)
        if int(np.count_nonzero(sat_loc)) >= 12:
            yy_s, xx_s = np.nonzero(sat_loc)
            ds = np.sqrt((sy0 + 2.0 * yy_s - cy) ** 2 + (sx0 + 2.0 * xx_s - cx) ** 2)
            r_bloom = max(16.0, min(0.22 * float(max(w, h)), float(np.percentile(ds, 88))))
        else:
            r_bloom = max(16.0, 0.042 * float(max(w, h)))

    pad_r = int(max(64.0, min(0.35 * float(max(w, h)), max(2.15 * r_bloom, r_bloom + 115.0))))
    ry0, ry1 = max(0, int(cy) - pad_r), min(h, int(cy) + pad_r + 1)
    rx0, rx1 = max(0, int(cx) - pad_r), min(w, int(cx) + pad_r + 1)

    roi_lin = s_lin[ry0:ry1, rx0:rx1].copy()
    bg_ped = np.percentile(roi_lin.reshape(-1, 3), 65.0, axis=0).astype(np.float32)
    roi_lin = np.maximum(np.float32(0.0), roi_lin - bg_ped[None, None, :])

    roi_lum = (
        np.float32(0.2126) * roi_lin[..., 0]
        + np.float32(0.7152) * roi_lin[..., 1]
        + np.float32(0.0722) * roi_lin[..., 2]
    )

    cy_l, cx_l = int(round(cy)) - ry0, int(round(cx)) - rx0
    rh, rw = roi_lum.shape
    ky0, ky1 = max(0, cy_l - 28), min(rh, cy_l + 29)
    kx0, kx1 = max(0, cx_l - 28), min(rw, cx_l + 29)
    disk_box = roi_lum[ky0:ky1, kx0:kx1]
    p_peak = float(np.percentile(disk_box, 99.8)) if disk_box.size else float(np.max(roi_lum))
    if p_peak <= 1e-5:
        return None

    # Neutralize camera AWB tint (e.g. awbgains=1,2 cyan) on the Moon disk toward warm-silver ivory
    disk_mask = np.zeros_like(roi_lum, dtype=bool)
    disk_mask[ky0:ky1, kx0:kx1] = disk_box >= np.float32(0.35 * p_peak)
    if int(np.count_nonzero(disk_mask)) >= 3:
        ch_meds = np.median(roi_lin[disk_mask], axis=0)
        lum_med = float(np.median(roi_lum[disk_mask]))
        target_tint = np.array([1.03, 1.00, 0.94], dtype=np.float32) * np.float32(lum_med)
        corr = np.clip(target_tint / np.maximum(ch_meds, np.float32(1e-4)), np.float32(0.25), np.float32(4.0))
        roi_lin *= corr[None, None, :]
        roi_lum = (
            np.float32(0.2126) * roi_lin[..., 0]
            + np.float32(0.7152) * roi_lin[..., 1]
            + np.float32(0.0722) * roi_lin[..., 2]
        )
        p_peak = max(1e-5, float(np.max(roi_lum[ky0:ky1, kx0:kx1])))

    yy = np.arange(ry0, ry1, dtype=np.float32)[:, None]
    xx = np.arange(rx0, rx1, dtype=np.float32)[None, :]
    rr = np.sqrt((yy - np.float32(cy)) ** 2 + (xx - np.float32(cx)) ** 2)

    norm_rgb = np.clip(roi_lin / np.float32(p_peak * 1.05), np.float32(0.0), np.float32(1.0))
    disk_srgb = np.power(norm_rgb, np.float32(1.0 / 2.1)) * np.float32(0.97)
    disk_srgb *= np.exp(-0.5 * (np.maximum(rr - np.float32(16.0), np.float32(0.0)) / np.float32(28.0)) ** 2)[..., None]

    sig_in = max(5.5, min(18.0, 0.20 * r_bloom))
    sig_out = max(13.0, min(42.0, 0.52 * r_bloom))
    corona = (
        np.float32(0.22) * np.exp(-0.5 * (rr / np.float32(sig_in)) ** 2)
        + np.float32(0.07) * np.exp(-0.5 * (rr / np.float32(sig_out)) ** 2)
    )
    corona_rgb = corona[..., None] * np.array([0.96, 0.98, 1.04], dtype=np.float32)
    roi_sky = sky_mask[ry0:ry1, rx0:rx1]
    moon_roi_rgb = np.clip(np.maximum(disk_srgb, corona_rgb), np.float32(0.0), np.float32(1.0)) * roi_sky[..., None]

    # Radial smoothstep + dilated actual long-exposure bloom mask eliminates any oval bloom rim
    rad_outer = min(1.70 * r_bloom, r_bloom + 55.0)
    rad_width = max(10.0, min(0.65 * r_bloom, 45.0))
    alpha_rad = np.clip((np.float32(rad_outer) - rr) / np.float32(rad_width), 0.0, 1.0)
    alpha_rad = alpha_rad * alpha_rad * (np.float32(3.0) - np.float32(2.0) * alpha_rad)

    long_roi = long_arr_u8[ry0:ry1, rx0:rx1].astype(np.float32)
    long_roi_lum = (
        np.float32(0.2126) * long_roi[..., 0]
        + np.float32(0.7152) * long_roi[..., 1]
        + np.float32(0.0722) * long_roi[..., 2]
    )
    bloom_cap = max(2.00 * r_bloom, r_bloom + 100.0)
    bloom_raw = np.clip((long_roi_lum - np.float32(155.0)) / np.float32(55.0), 0.0, 1.0) * (
        rr <= np.float32(bloom_cap)
    )
    if rh >= 12 and rw >= 12:
        sh, sw = max(6, rh // 4), max(6, rw // 4)
        bs = np.asarray(
            PIL.Image.fromarray(bloom_raw, mode="F").resize((sw, sh), PIL.Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
        for _ in range(2):
            p = np.pad(bs, ((1, 1), (1, 1)), mode="edge")
            bmax = p[1:-1, 1:-1].copy()
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    if dy or dx:
                        np.maximum(bmax, p[1 + dy : 1 + dy + sh, 1 + dx : 1 + dx + sw], out=bmax)
            bs = bmax
        bmax = _box_blur_3x3(_box_blur_3x3(_box_blur_3x3(bs[..., None])))[..., 0]
        bloom_alpha = np.asarray(
            PIL.Image.fromarray(bmax, mode="F").resize((rw, rh), PIL.Image.Resampling.BILINEAR),
            dtype=np.float32,
        )
    else:
        bloom_alpha = bloom_raw

    alpha_roi = np.clip(np.maximum(alpha_rad, bloom_alpha), np.float32(0.0), np.float32(1.0)) * roi_sky
    return (ry0, ry1, rx0, rx1, moon_roi_rgb, alpha_roi, (cy, cx, r_bloom))


def fit_poly_background(
    img: np.ndarray,
    valid_mask: np.ndarray,
    degree: int = 3,
    iters: int = 4,
    hi_sigma: float = 1.2,
    lo_sigma: float = 3.0,
    cubic_reg: float = 0.08,
    grid_w: int = 96,
    grid_h: int = 54,
) -> np.ndarray:
    """Fit an iteratively asymmetric-sigma-clipped 2D polynomial background per channel.

    Removes smooth time-varying gradients (stray porch lights, changing city skyglow,
    broad moonlight) while asymmetric clipping leaves both stars and discrete clouds above
    the fitted surface. Pure NumPy, ~20ms on desktop / ~150ms on Pi Zero 2 W.
    """
    h, w, _ = img.shape
    ys = np.linspace(0, h - 1, min(grid_h, h)).astype(np.int32)
    xs = np.linspace(0, w - 1, min(grid_w, w)).astype(np.int32)
    gh, gw = len(ys), len(xs)
    sub = img[np.ix_(ys, xs)]
    sub_mask = valid_mask[np.ix_(ys, xs)]

    yn = np.linspace(-1.0, 1.0, gh, dtype=np.float32)
    xn = np.linspace(-1.0, 1.0, gw, dtype=np.float32)
    xx, yy = np.meshgrid(xn, yn)
    xf = xx.ravel()
    yf = yy.ravel()

    cols = [np.ones_like(xf), xf, yf]
    if degree >= 2:
        cols.extend([xf * xf, xf * yf, yf * yf])
    if degree >= 3:
        cols.extend([xf * xf * xf, xf * xf * yf, xf * yf * yf, yf * yf * yf])
    a_sub = np.stack(cols, axis=1)

    n_terms = a_sub.shape[1]
    reg_diag = np.zeros(n_terms, dtype=np.float32)
    if degree >= 3 and cubic_reg > 0.0:
        reg_diag[6:] = np.float32(cubic_reg * float(gw * gh) * 0.05)

    m_flat = sub_mask.ravel()
    bg_sub = np.zeros((gh, gw, 3), dtype=np.float32)
    for c in range(3):
        z = sub[..., c].ravel().astype(np.float32)
        keep = m_flat.copy()
        coef = None
        for _ in range(iters):
            if int(np.count_nonzero(keep)) < max(20, n_terms + 4):
                break
            ak = a_sub[keep]
            zk = z[keep]
            ata = ak.T @ ak
            if degree >= 3 and cubic_reg > 0.0:
                ata = ata + np.diag(reg_diag)
            atz = ak.T @ zk
            try:
                coef = np.linalg.solve(ata, atz)
            except np.linalg.LinAlgError:
                coef, _, _, _ = np.linalg.lstsq(ak, zk, rcond=None)
            resid = z - (a_sub @ coef)
            r_valid = resid[keep]
            med = float(np.median(r_valid))
            mad = max(1e-4, float(1.4826 * np.median(np.abs(r_valid - med))))
            keep = m_flat & (resid <= med + hi_sigma * mad) & (resid >= med - lo_sigma * mad)

        if coef is not None:
            bg_sub[..., c] = (a_sub @ coef).reshape(gh, gw)
        elif np.any(m_flat):
            bg_sub[..., c] = float(np.percentile(z[m_flat], 15.0))

    return np.stack(
        [
            np.asarray(
                PIL.Image.fromarray(bg_sub[..., c], mode="F").resize((w, h), PIL.Image.Resampling.BICUBIC),
                dtype=np.float32,
            )
            for c in range(3)
        ],
        axis=-1,
    )


def night_deflat_array(
    arr_u8: np.ndarray,
    master_lin: np.ndarray,
    cfg: Optional[Dict[str, Any]] = None,
    short_arr_u8: Optional[np.ndarray] = None,
) -> np.ndarray:
    """Apply normalized linear sky-flat + 2D gradient & lunar glare removal + HDR Moon blend + Lupton stretch."""
    opts = cfg or {}
    strength = float(opts.get("strength", 12.0))
    softening = max(1e-4, float(opts.get("softening", 0.05)))
    base_highlight = max(0.05, float(opts.get("highlight", 0.45)))
    pedestal = float(opts.get("pedestal", 0.04))
    noise_k = float(opts.get("noiseK", 4.5))
    star_boost = float(opts.get("starBoost", 1.1))
    floor_pct = float(opts.get("floorPercentile", 15.0))
    poly_degree = int(opts.get("bgPolyDegree", 3))
    poly_reg = float(opts.get("bgPolyReg", 0.12))
    wb_raw: Sequence[float] = opts.get("wbGains", (1.24, 1.0, 1.08))
    wb = np.array([float(wb_raw[0]), float(wb_raw[1]), float(wb_raw[2])], dtype=np.float32)

    h, w, _ = arr_u8.shape
    m = resize_master_sky(master_lin, (w, h))
    m = np.clip(m, 1e-4, 1.0)

    raw_max_u8 = np.max(arr_u8, axis=-1).astype(np.float32)
    sat_core_w = np.clip((raw_max_u8 - np.float32(205.0)) / np.float32(45.0), np.float32(0.0), np.float32(1.0))
    raw_sat = raw_max_u8 > np.float32(225.0)
    del raw_max_u8

    f = suppress_hot_pixels(srgb_to_linear_lut(arr_u8), threshold_sigma=7.0)

    y0, y1 = int(h * 0.15), int(h * 0.85)
    x0, x1 = int(w * 0.15), int(w * 0.85)

    # Normalize master per channel by its interior sky median so clear-sky gain stays ~1.0
    m_med = np.median(m[y0:y1, x0:x1].reshape(-1, 3), axis=0).astype(np.float32)
    flat_norm = m / np.maximum(m_med[None, None, :], np.float32(1e-3))

    # Smooth fisheye bezel + saturated foreground + warm-wall (normalized R/G) masks
    m_lum = (
        np.float32(0.2126) * flat_norm[..., 0]
        + np.float32(0.7152) * flat_norm[..., 1]
        + np.float32(0.0722) * flat_norm[..., 2]
    )
    bezel_mask = np.clip((m_lum - np.float32(0.18)) / np.float32(0.22), np.float32(0.0), np.float32(1.0))
    del m_lum
    m_max = np.max(m, axis=-1)
    rg_ratio = flat_norm[..., 0] / np.maximum(flat_norm[..., 1], np.float32(0.15))
    wall_mask = np.clip((np.float32(0.95) - m_max) / np.float32(0.09), np.float32(0.0), np.float32(1.0))
    warm_fg_mask = np.clip((np.float32(2.6) - rg_ratio) / np.float32(0.8), np.float32(0.0), np.float32(1.0))
    del rg_ratio
    raw_sky_mask = bezel_mask * wall_mask * warm_fg_mask
    if min(h, w) >= 200:
        sky_mask = _erode_and_feather_mask(raw_sky_mask, ds=8)
    else:
        sky_mask = raw_sky_mask
    valid_sky = (sky_mask > np.float32(0.80)) & (~raw_sat)
    del m_max, wall_mask, warm_fg_mask, raw_sat, raw_sky_mask, bezel_mask

    lunar_core = detect_lunar_core(arr_u8, sky_mask)
    short_moon = None
    if short_arr_u8 is not None:
        s_u8 = short_arr_u8
        if s_u8.shape[:2] != (h, w):
            s_u8 = np.asarray(
                PIL.Image.fromarray(s_u8).resize((w, h), PIL.Image.Resampling.LANCZOS),
                dtype=np.uint8,
            )
        short_moon = extract_short_moon_layer(s_u8, arr_u8, sky_mask, wb, fallback_core=lunar_core)
        if short_moon is not None and lunar_core is None:
            lunar_core = short_moon[6]

    np.maximum(flat_norm, np.float32(0.25), out=flat_norm)
    f /= flat_norm  # in-place deflatted
    del flat_norm

    # Exclude wide zone around lunar core when fitting global cubic polynomial
    poly_valid = valid_sky
    if lunar_core is not None:
        cy, cx, r_core = lunar_core
        yy_idx = np.arange(h, dtype=np.float32)[:, None]
        xx_idx = np.arange(w, dtype=np.float32)[None, :]
        far_from_moon = ((yy_idx - np.float32(cy)) ** 2 + (xx_idx - np.float32(cx)) ** 2) > np.float32(
            (min(4.2 * r_core, max(1.8 * r_core, 0.25 * float(max(w, h))))) ** 2
        )
        if int(np.count_nonzero(valid_sky & far_from_moon)) >= 200:
            poly_valid = valid_sky & far_from_moon

    # Subtract smooth 2D polynomial background (pre-excluding lunar glare / bright cloud cores)
    if poly_degree >= 1 and int(np.count_nonzero(poly_valid)) >= 100:
        f_lum_tmp = (
            np.float32(0.2126) * f[..., 0]
            + np.float32(0.7152) * f[..., 1]
            + np.float32(0.0722) * f[..., 2]
        )
        vals = f_lum_tmp[poly_valid]
        p50 = float(np.median(vals))
        mad0 = max(1e-3, float(1.4826 * np.median(np.abs(vals - p50))))
        poly_mask = poly_valid & (f_lum_tmp <= np.float32(p50 + 4.0 * mad0))
        if int(np.count_nonzero(poly_mask)) >= 100:
            poly_valid = poly_mask
        del f_lum_tmp, poly_mask
        bg = fit_poly_background(
            f,
            poly_valid,
            degree=poly_degree,
            cubic_reg=poly_reg,
            hi_sigma=1.15,
            lo_sigma=2.8,
        )
        f -= bg
        del bg
    else:
        floor = np.percentile(f[y0:y1, x0:x1].reshape(-1, 3), floor_pct, axis=0).astype(np.float32)
        f -= floor[None, None, :]
    del valid_sky, poly_valid

    lunar_halo_lum = None
    if lunar_core is not None:
        lunar_halo_lum = _subtract_2d_lunar_glare(f, lunar_core, suppress_inner_bloom=(short_moon is not None))

    f *= wb[None, None, :]  # in-place excess

    # Estimate true pixel shot noise via high-pass adjacent-pixel differences (100% cloud/gradient-immune)
    ex_int = f[y0:y1, x0:x1]
    lum_int = (
        np.float32(0.2126) * ex_int[..., 0]
        + np.float32(0.7152) * ex_int[..., 1]
        + np.float32(0.0722) * ex_int[..., 2]
    )
    diff_x = lum_int[:, 1:] - lum_int[:, :-1]
    sigma = max(0.0015, float(1.4826 * np.median(np.abs(diff_x)) / np.sqrt(2.0)))
    del lum_int, diff_x

    np.maximum(f, np.float32(0.0), out=f)
    lum_raw = (
        np.float32(0.2126) * f[..., 0]
        + np.float32(0.7152) * f[..., 1]
        + np.float32(0.0722) * f[..., 2]
    )

    # 1) 5x5 local smooth strictly isolates <4px point-source stars (never triggers on cloud edges)
    smooth_5x5 = _box_blur_3x3(_box_blur_3x3(lum_raw[..., None]))[..., 0]
    detail_5x5 = lum_raw - smooth_5x5
    bg_noise_ref = smooth_5x5.copy()
    if lunar_halo_lum is not None:
        bg_noise_ref += np.float32(0.35) * lunar_halo_lum
    if lunar_core is not None:
        # Suppress 1-pixel linear sensor diffraction streaks shooting directly out of saturated Moon bloom
        cy_m, cx_m, rc_m = lunar_core
        yy_f = np.arange(h, dtype=np.float32)[:, None]
        xx_f = np.arange(w, dtype=np.float32)[None, :]
        rr_sq = (yy_f - np.float32(cy_m)) ** 2 + (xx_f - np.float32(cx_m)) ** 2
        bg_noise_ref += np.float32(0.18) * np.exp(
            -0.5 * rr_sq / np.float32(max(64.0, (min(2.1 * rc_m, max(1.15 * rc_m, 0.14 * float(max(w, h))))) ** 2))
        )
        del rr_sq
    local_sigma = np.float32(sigma) * np.sqrt(
        np.float32(1.0) + bg_noise_ref / np.float32(max(3.0 * sigma, 0.012))
    )
    del bg_noise_ref
    star_excess = np.clip(detail_5x5 - np.float32(3.1) * local_sigma, np.float32(0.0), None)
    del detail_5x5

    # 2) Silky 16x16 lower-quantile bicubic extended background eliminates 4-10px sandpaper stippling & planet boxes,
    #    while preserving 3x3 PSF support right under detected stars so faint stars keep round 2-pixel wings.
    wide_bg = _estimate_tile_quantile_bg(lum_raw, tile=16, q=40.0)
    has_star = (star_excess > np.float32(0.0)).astype(np.float32)
    star_wing_w = np.clip(_box_blur_3x3(has_star[..., None])[..., 0] * np.float32(4.5), np.float32(0.0), np.float32(1.0))
    del has_star
    bg_for_gate = wide_bg + star_wing_w * np.maximum(smooth_5x5 - wide_bg, np.float32(0.0))
    del smooth_5x5, star_wing_w

    # Adaptive highlight ceiling (excluding saturated Moon disk so Moon doesn't dim star brightness)
    if lunar_core is not None:
        cy, cx, r_core = lunar_core
        yy_i = np.arange(y0, y1, dtype=np.float32)[:, None]
        xx_i = np.arange(x0, x1, dtype=np.float32)[None, :]
        outside_m = ((yy_i - np.float32(cy)) ** 2 + (xx_i - np.float32(cx)) ** 2) > np.float32((2.5 * r_core) ** 2)
        wb_crop = wide_bg[y0:y1, x0:x1]
        p99_bg = float(np.percentile(wb_crop[outside_m], 99)) if np.any(outside_m) else float(np.percentile(wb_crop, 95))
    else:
        p99_bg = float(np.percentile(wide_bg[y0:y1, x0:x1], 99))
    del wide_bg
    highlight = max(base_highlight, p99_bg * 2.2)

    # Gate smooth extended background cleanly, with local diffuse-glare HDR threshold around Moon
    thresh = np.float32(noise_k * sigma)
    if lunar_halo_lum is not None:
        eff_thresh = thresh + np.float32(0.45) * lunar_halo_lum
        del lunar_halo_lum
    else:
        eff_thresh = thresh
    bg_above = np.clip(bg_for_gate - np.float32(0.65) * eff_thresh, np.float32(0.0), None)
    bg_clean = bg_above * (bg_above / (bg_above + np.float32(0.95) * eff_thresh + np.float32(1e-6)))
    del bg_above, eff_thresh

    star_core = star_excess * (star_excess / (star_excess + np.float32(1.2) * local_sigma + np.float32(1e-6)))
    star_clean = np.float32(0.80) * star_core + np.float32(0.20) * _box_blur_3x3(star_core[..., None])[..., 0]
    del star_core
    lum_clean = (bg_clean + np.float32(1.0 + max(0.0, star_boost)) * star_clean) * sky_mask
    del bg_clean, star_clean

    # Lupton luminance-preserving asinh stretch
    denom = np.float32(np.arcsinh(strength * (highlight / softening)))
    lum_s = np.clip(
        np.arcsinh(np.float32(strength / softening) * lum_clean) / denom,
        np.float32(0.0),
        np.float32(1.0),
    )
    del lum_clean

    # Compact stars keep vivid natural hues; extended clouds & dark sky stay neutral silver-gray.
    # Bound chroma denominator by max(lum_raw, bg_for_gate) so single-pixel dark noise dips on cloud edges never explode.
    f -= lum_raw[..., None]
    chroma_blur = _box_blur_3x3(f)
    star_mask = np.clip(
        star_excess / (np.float32(4.2) * local_sigma + np.float32(1e-6)),
        np.float32(0.0),
        np.float32(1.0),
    )[..., None]
    del star_excess, local_sigma
    f *= star_mask
    chroma_blur *= (np.float32(1.0) - star_mask) * np.float32(0.04)
    f += chroma_blur
    del chroma_blur, star_mask
    f *= (np.float32(1.0) - np.float32(0.90) * sat_core_w)[..., None]
    del sat_core_w

    safe_ref_lum = np.maximum(np.maximum(lum_raw, bg_for_gate), np.float32(1e-3))
    del lum_raw, bg_for_gate
    chroma_scale = lum_s / safe_ref_lum
    del safe_ref_lum
    f *= chroma_scale[..., None]
    del chroma_scale
    f += lum_s[..., None]
    del lum_s
    np.maximum(f, np.float32(0.0), out=f)

    # Composite short-exposure HDR Moon disk + delicate atmospheric corona over long-exposure saturated bloom zone
    if short_moon is not None:
        ry0, ry1, rx0, rx1, moon_roi_rgb, alpha_roi, _ = short_moon
        a3 = alpha_roi[..., None]
        f[ry0:ry1, rx0:rx1] = f[ry0:ry1, rx0:rx1] * (np.float32(1.0) - a3) + moon_roi_rgb * a3

    # Lupton highlight-safe saturation clamp + astronomical Average-Neutral SCNR (prevents green clipped stars)
    max_ch = np.max(f, axis=-1, keepdims=True)
    np.maximum(max_ch, np.float32(1.0), out=max_ch)
    f /= max_ch
    del max_ch
    np.minimum(f[..., 1], np.float32(0.53) * (f[..., 0] + f[..., 2]), out=f[..., 1])

    np.clip(f, np.float32(0.0), np.float32(1.0), out=f)
    ped = (
        np.array([pedestal * 0.78, pedestal * 0.90, pedestal * 1.15], dtype=np.float32)
        * sky_mask[..., None]
    )
    del sky_mask
    f *= np.float32(1.0) - ped
    f += ped
    del ped
    f *= np.float32(255.0)
    np.rint(f, out=f)
    np.clip(f, np.float32(0.0), np.float32(255.0), out=f)
    return f.astype(np.uint8)


def assess_night_deflat_quality(
    deflatted_u8: np.ndarray,
    cfg: Optional[Dict[str, Any]] = None,
    ephemeris: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Check whether a deflatted night frame has genuinely clear, star-rich sky.

    Rejects dome dew/frost bokeh droplets and overcast haze while excluding any compact
    bright lunar disk (<8% of interior) from darkFraction/medianLuma so clear moonlit
    nights pass cleanly even when the Moon transits near zenith.
    """
    opts = cfg or {}
    min_dark_frac = float(opts.get("minDarkFraction", 0.56))
    max_med_luma = float(opts.get("maxMedianLuma", 15.0))
    min_sharp_stars = float(opts.get("minSharpStars", 110))

    h, w, _ = deflatted_u8.shape
    y0, y1 = int(h * 0.15), int(h * 0.85)
    x0, x1 = int(w * 0.15), int(w * 0.85)

    interior_rgb = deflatted_u8[y0:y1, x0:x1]
    lum = (
        np.float32(0.2126) * interior_rgb[..., 0]
        + np.float32(0.7152) * interior_rgb[..., 1]
        + np.float32(0.0722) * interior_rgb[..., 2]
    )

    # Exclude compact bright lunar core (<8% of interior) from sky background darkness check
    bright = lum > np.float32(175.0)
    bright_frac = float(np.mean(bright))
    if 0.001 <= bright_frac <= 0.08:
        eval_lum = lum[~bright]
    else:
        eval_lum = lum.ravel()

    dark_frac = float(np.mean(eval_lum < np.float32(35.0)))
    med_luma = float(np.median(eval_lum))

    # Count genuine multi-pixel optical PSF stars standing above a quiet dark radius-4 outer ring.
    ih, iw = lum.shape
    padded = np.pad(lum, ((3, 3), (3, 3)), mode="edge")
    nb_up_max = np.full((ih, iw), -1.0, dtype=np.float32)
    nb_dn_max = np.full((ih, iw), -1.0, dtype=np.float32)
    nb_max = np.full((ih, iw), -1.0, dtype=np.float32)
    nb_second = np.full((ih, iw), -1.0, dtype=np.float32)
    for idx_nb, (dy, dx) in enumerate(((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1))):
        nb = padded[3 + dy : 3 + dy + ih, 3 + dx : 3 + dx + iw]
        if idx_nb < 4:
            np.maximum(nb_up_max, nb, out=nb_up_max)
        else:
            np.maximum(nb_dn_max, nb, out=nb_dn_max)
        take_max = nb > nb_max
        nb_second = np.where(take_max, nb_max, np.maximum(nb_second, nb))
        nb_max = np.where(take_max, nb, nb_max)

    ring_pts = ((-4, 0), (4, 0), (0, -4), (0, 4), (-3, -3), (-3, 3), (3, -3), (3, 3))
    padded4 = np.pad(lum, ((4, 4), (4, 4)), mode="edge")
    ring_stack = np.stack([padded4[4 + dy : 4 + dy + ih, 4 + dx : 4 + dx + iw] for dy, dx in ring_pts], axis=0)
    r_med = np.median(ring_stack, axis=0)
    del padded4, ring_stack

    is_local_max = (lum > nb_up_max) & (lum >= nb_dn_max)
    is_peak = (
        is_local_max
        & ((lum - r_med) > np.float32(22.0))
        & (r_med < np.float32(36.0))
        & ((nb_second - r_med) > np.float32(5.0))
    )
    sharp_stars = int(np.count_nonzero(is_peak))

    effective_min_stars = min_sharp_stars
    if min_sharp_stars > 0 and isinstance(ephemeris, dict):
        raw_moon_alt = ephemeris.get("moonElevation")
        raw_moon_illum = ephemeris.get("moonIllumination")
        if raw_moon_alt is not None and raw_moon_illum is not None:
            try:
                moon_alt = float(raw_moon_alt)
                moon_illum = float(raw_moon_illum)
                alt_w = max(0.0, min(1.0, (moon_alt - 5.0) / 30.0))
                illum_w = max(0.0, min(1.0, (moon_illum - 25.0) / 60.0))
                moon_factor = alt_w * illum_w
                moonlit_min = min(
                    min_sharp_stars,
                    float(opts.get("minSharpStarsMoonlit", min(min_sharp_stars, 30.0))),
                )
                effective_min_stars = min_sharp_stars + (moonlit_min - min_sharp_stars) * moon_factor
            except (TypeError, ValueError):
                pass

    area_scale = (float(h) * float(w)) / (1152.0 * 648.0)
    required_stars = max(1, int(round(effective_min_stars * area_scale))) if effective_min_stars > 0 else 0

    ok = (dark_frac >= min_dark_frac) and (med_luma <= max_med_luma) and (sharp_stars >= required_stars)
    return {
        "ok": bool(ok),
        "darkFraction": round(dark_frac, 4),
        "medianLuma": round(med_luma, 2),
        "sharpStars": sharp_stars,
        "requiredStars": required_stars,
    }


def night_deflat_image(
    image: PIL.Image.Image,
    master_lin: np.ndarray,
    cfg: Optional[Dict[str, Any]] = None,
    blend: float = 1.0,
    short_image: Optional[PIL.Image.Image] = None,
) -> PIL.Image.Image:
    """Apply night deflat to a PIL RGB image, optionally compositing a short Moon exposure and twilight blend."""
    if blend <= 0.0:
        return image
    arr = np.asarray(image.convert("RGB"), dtype=np.uint8)
    short_arr = np.asarray(short_image.convert("RGB"), dtype=np.uint8) if short_image is not None else None
    deflatted = night_deflat_array(arr, master_lin, cfg=cfg, short_arr_u8=short_arr)
    if blend < 1.0:
        w = np.float32(blend)
        mixed = np.clip(
            np.rint(arr.astype(np.float32) * (np.float32(1.0) - w) + deflatted.astype(np.float32) * w),
            0,
            255,
        ).astype(np.uint8)
        return PIL.Image.fromarray(mixed, mode="RGB")
    return PIL.Image.fromarray(deflatted, mode="RGB")
