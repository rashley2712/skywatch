#!/usr/bin/env python3
"""Lightweight night-sky deflat and star-enhancement pipeline (pure NumPy + Pillow).

Designed for Raspberry Pi Zero 2 W (float32, <30 MB peak working set at 1152x648):
1. Hot-pixel suppression on isolated single-pixel outliers.
2. Per-channel median-normalized flat division using a linear master clear-sky flat:
   removes lens vignetting, dome spots, cyan AWB cast, and static bright foreground
   without amplifying low-signal color channels.
3. Scalar 25th-percentile interior floor subtraction (preserves real clouds cleanly).
4. Lupton-style luminance-preserving asinh stretch with soft-knee noise gating,
   subtle local star-peak lift, dark-sky chroma denoising, and fisheye bezel masking.
"""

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
    ring_sq *= np.float32(threshold_sigma)  # thresh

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


def save_compact_master_sky(master_lin: np.ndarray, out_path: str, target_size: Optional[Tuple[int, int]] = None) -> None:
    """Save a compact float16 compressed .npz master sky flat suitable for Raspberry Pi."""
    m = master_lin.astype(np.float32, copy=False)
    if target_size is not None:
        m = resize_master_sky(m, target_size)
    np.savez_compressed(out_path, master=np.clip(m, 0.0, 1.0).astype(np.float16), linear=np.array(True))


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
    moonlight) while asymmetric clipping leaves both stars and discrete clouds above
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
) -> np.ndarray:
    """Apply normalized linear sky-flat + 2D smooth gradient removal + Lupton stretch."""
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

    # Smooth fisheye bezel + saturated foreground wall masks
    m_lum = (
        np.float32(0.2126) * flat_norm[..., 0]
        + np.float32(0.7152) * flat_norm[..., 1]
        + np.float32(0.0722) * flat_norm[..., 2]
    )
    bezel_mask = np.clip((m_lum - np.float32(0.12)) / np.float32(0.18), np.float32(0.0), np.float32(1.0))
    del m_lum
    m_max = np.max(m, axis=-1)
    wall_mask = np.clip((np.float32(0.92) - m_max) / np.float32(0.14), np.float32(0.0), np.float32(1.0))
    sky_mask = bezel_mask * wall_mask
    valid_sky = (bezel_mask > np.float32(0.85)) & (m_max < np.float32(0.78)) & (~raw_sat)
    del m_max, wall_mask, raw_sat

    np.maximum(flat_norm, np.float32(0.25), out=flat_norm)
    f /= flat_norm  # in-place deflatted
    del flat_norm

    # Subtract smooth 2D polynomial background (pre-excluding lunar glare / bright cloud cores)
    if poly_degree >= 1 and int(np.count_nonzero(valid_sky)) >= 100:
        f_lum_tmp = (
            np.float32(0.2126) * f[..., 0]
            + np.float32(0.7152) * f[..., 1]
            + np.float32(0.0722) * f[..., 2]
        )
        vals = f_lum_tmp[valid_sky]
        p50 = float(np.median(vals))
        mad0 = max(1e-3, float(1.4826 * np.median(np.abs(vals - p50))))
        poly_mask = valid_sky & (f_lum_tmp <= np.float32(p50 + 4.0 * mad0))
        if int(np.count_nonzero(poly_mask)) >= 100:
            valid_sky = poly_mask
        del f_lum_tmp, poly_mask
        bg = fit_poly_background(
            f,
            valid_sky,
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
    del valid_sky
    f *= wb[None, None, :]  # in-place excess

    # Estimate true pixel shot noise via high-pass adjacent-pixel differences
    # (100% immune to clouds, haze, and sky gradients that inflate global MAD)
    ex_int = f[y0:y1, x0:x1]
    lum_int = (
        np.float32(0.2126) * ex_int[..., 0]
        + np.float32(0.7152) * ex_int[..., 1]
        + np.float32(0.0722) * ex_int[..., 2]
    )
    diff_x = lum_int[:, 1:] - lum_int[:, :-1]
    sigma = max(0.0015, float(1.4826 * np.median(np.abs(diff_x)) / np.sqrt(2.0)))
    del lum_int, diff_x

    np.maximum(f, np.float32(0.0), out=f)  # in-place ex_pos
    lum_raw = (
        np.float32(0.2126) * f[..., 0]
        + np.float32(0.7152) * f[..., 1]
        + np.float32(0.0722) * f[..., 2]
    )

    # Separate compact stars from extended clouds/lunar halo via two-pass 3x3 (5x5 tent) smooth background
    smooth_bg = _box_blur_3x3(_box_blur_3x3(lum_raw[..., None]))[..., 0]
    detail = lum_raw - smooth_bg

    # Poisson-aware local noise threshold prevents shot noise inside bright clouds/moon halo from stippling
    local_sigma = np.float32(sigma) * np.sqrt(
        np.float32(1.0) + smooth_bg / np.float32(max(3.0 * sigma, 0.012))
    )
    star_excess = np.clip(detail - np.float32(3.2) * local_sigma, np.float32(0.0), None)
    del detail

    # Adaptive highlight ceiling keeps bright clouds natural while keeping clear nights punchy
    p99_bg = float(np.percentile(smooth_bg[y0:y1, x0:x1], 99))
    highlight = max(base_highlight, p99_bg * 2.2)

    # Gate smooth extended background cleanly without pixel-level salt-and-pepper stippling, then add stars
    thresh = np.float32(noise_k * sigma)
    bg_above = np.clip(smooth_bg - np.float32(0.65) * thresh, np.float32(0.0), None)
    del smooth_bg
    bg_clean = bg_above * (bg_above / (bg_above + np.float32(0.95) * thresh + np.float32(1e-6)))
    del bg_above

    star_clean = star_excess * (star_excess / (star_excess + np.float32(1.2) * local_sigma + np.float32(1e-6)))
    lum_clean = (bg_clean + np.float32(1.0 + max(0.0, star_boost)) * star_clean) * sky_mask
    del bg_clean, star_clean, sky_mask

    # Lupton luminance-preserving asinh stretch
    denom = np.float32(np.arcsinh(strength * (highlight / softening)))
    lum_s = np.clip(
        np.arcsinh(np.float32(strength / softening) * lum_clean) / denom,
        np.float32(0.0),
        np.float32(1.0),
    )
    del lum_clean

    # Compact stars keep vivid natural hues; extended clouds & dark sky stay neutral silver-gray
    f -= lum_raw[..., None]  # in-place chroma
    chroma_blur = _box_blur_3x3(f)
    star_mask = np.clip(
        star_excess / (np.float32(4.5) * local_sigma + np.float32(1e-6)),
        np.float32(0.0),
        np.float32(1.0),
    )[..., None]
    del star_excess, local_sigma
    f *= star_mask
    chroma_blur *= (np.float32(1.0) - star_mask) * np.float32(0.18)
    f += chroma_blur
    del chroma_blur, star_mask
    # Smoothly neutralize saturated JPEG star cores so single-channel clipping never turns bright stars green
    f *= (np.float32(1.0) - np.float32(0.90) * sat_core_w)[..., None]
    del sat_core_w

    f += lum_raw[..., None]  # in-place rgb_clean
    np.maximum(f, np.float32(0.0), out=f)
    scale = lum_s / np.maximum(lum_raw, np.float32(1e-6))
    del lum_s, lum_raw
    f *= scale[..., None]
    del scale

    # Lupton highlight-safe saturation clamp + astronomical Average-Neutral SCNR (prevents green clipped stars)
    max_ch = np.max(f, axis=-1, keepdims=True)
    np.maximum(max_ch, np.float32(1.0), out=max_ch)
    f /= max_ch
    del max_ch
    np.minimum(f[..., 1], np.float32(0.53) * (f[..., 0] + f[..., 2]), out=f[..., 1])

    np.clip(f, np.float32(0.0), np.float32(1.0), out=f)
    ped = (
        np.array([pedestal * 0.78, pedestal * 0.90, pedestal * 1.15], dtype=np.float32)
        * bezel_mask[..., None]
    )
    del bezel_mask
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
) -> Dict[str, Any]:
    """Check whether a deflatted night frame has genuinely clear, star-rich sky.

    Rejects dome dew/frost bokeh droplets and overcast haze (which produce bright
    washed-out interiors with few compact star spikes) so optimised images are only
    published when conditions truly benefit from star enhancement.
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
    dark_frac = float(np.mean(lum < np.float32(35.0)))
    med_luma = float(np.median(lum))

    # Count genuine multi-pixel optical PSF stars standing above a quiet dark radius-3 outer ring.
    # Rejects both wide blurry dew/frost bokeh disks (high r_mean / low prominence) and
    # isolated 1-pixel noise or ragged cloud/dew edge grain (high r_max - r_mean or low nb_second).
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

    # Radius ~4 outer ring (8 points at r=4..4.24 px); use median so a nearby star or bright wing doesn't veto
    ring_pts = ((-4, 0), (4, 0), (0, -4), (0, 4), (-3, -3), (-3, 3), (3, -3), (3, 3))
    padded4 = np.pad(lum, ((4, 4), (4, 4)), mode="edge")
    ring_stack = np.stack([padded4[4 + dy : 4 + dy + ih, 4 + dx : 4 + dx + iw] for dy, dx in ring_pts], axis=0)
    r_med = np.median(ring_stack, axis=0)
    del padded4, ring_stack

    # Lexicographic local-max tie-breaking (> upstream 4, >= downstream 4) counts saturated/2px-tied star peaks once
    is_local_max = (lum > nb_up_max) & (lum >= nb_dn_max)
    is_peak = (
        is_local_max
        & ((lum - r_med) > np.float32(22.0))
        & (r_med < np.float32(36.0))
        & ((nb_second - r_med) > np.float32(5.0))
    )
    sharp_stars = int(np.count_nonzero(is_peak))

    # Scale star count threshold proportionally by frame area (calibrated at 1152x648)
    area_scale = (float(h) * float(w)) / (1152.0 * 648.0)
    required_stars = max(1, int(round(min_sharp_stars * area_scale))) if min_sharp_stars > 0 else 0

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
) -> PIL.Image.Image:
    """Apply night deflat to a PIL RGB image, optionally blending with the original."""
    if blend <= 0.0:
        return image
    arr = np.asarray(image.convert("RGB"), dtype=np.uint8)
    deflatted = night_deflat_array(arr, master_lin, cfg=cfg)
    if blend < 1.0:
        w = np.float32(blend)
        mixed = np.clip(
            np.rint(arr.astype(np.float32) * (np.float32(1.0) - w) + deflatted.astype(np.float32) * w),
            0,
            255,
        ).astype(np.uint8)
        return PIL.Image.fromarray(mixed, mode="RGB")
    return PIL.Image.fromarray(deflatted, mode="RGB")
