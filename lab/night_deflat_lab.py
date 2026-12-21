#!/usr/bin/env python3
"""Interactive night-sky deflat & light-pollution removal lab for skyWATCH.

Built strictly with NumPy + Pillow so any winning pipeline from tonight's lab
can be dropped directly into postprocess.py on a Pi Zero 2 W (512 MB RAM).

Subcommands:
  sync          Pull raw night frames + JSON metadata from a Pi (default: skywatch@rehash.local)
  inspect       Summarize night frames (exposure, sky brightness, gradient, star SNR)
  build-master  Build a normalized sigma-clipped master night-sky model (.npz + preview PNG)
  experiment    Run & compare deflat / background-removal pipelines and render a contact sheet
"""

import argparse
import glob
import json
import math
import os
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import PIL.Image
from PIL import ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# Color-space helpers (sRGB <-> Linear light)
# ---------------------------------------------------------------------------


def srgb_to_linear(arr_u8: np.ndarray) -> np.ndarray:
    """Convert uint8 [0..255] sRGB image to float32 linear light [0..1]."""
    x = arr_u8.astype(np.float32) * (1.0 / 255.0)
    return np.where(x <= 0.04045, x / 12.92, np.power((x + 0.055) / 1.055, 2.4)).astype(np.float32)


def linear_to_srgb(arr_lin: np.ndarray) -> np.ndarray:
    """Convert float32 linear light [0..1] to uint8 [0..255] sRGB."""
    x = np.clip(arr_lin, 0.0, 1.0)
    srgb = np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1.0 / 2.4) - 0.055)
    return np.clip(np.rint(srgb * 255.0), 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# Core building blocks (Pi Zero 2 W friendly: float32, vectorized NumPy+PIL)
# ---------------------------------------------------------------------------


def suppress_hot_pixels(rgb: np.ndarray, threshold_sigma: float = 6.0) -> np.ndarray:
    """Replace isolated 1-pixel spikes (sensor hot pixels) using 4-neighbor median.

    Real stars span multiple pixels (PSF FWHM >= 2px), whereas hot pixels are
    isolated single-pixel impulses much brighter than all 4 orthogonal neighbors.
    """
    if rgb.shape[0] < 3 or rgb.shape[1] < 3:
        return rgb
    out = rgb.copy()
    center = rgb[1:-1, 1:-1]
    n_up = rgb[:-2, 1:-1]
    n_dn = rgb[2:, 1:-1]
    n_lt = rgb[1:-1, :-2]
    n_rt = rgb[1:-1, 2:]

    # Stack 4 neighbors -> compute median and max
    neigh = np.stack([n_up, n_dn, n_lt, n_rt], axis=0)
    neigh_med = np.median(neigh, axis=0)
    neigh_max = np.max(neigh, axis=0)
    diff = center - neigh_med

    # Robust scale via MAD of diff
    mad = float(np.median(np.abs(diff - np.median(diff)))) + 1e-6
    sigma = 1.4826 * mad
    # Only replace pixels that exceed BOTH robust threshold AND max neighbor by a clear margin
    is_hot = (diff > threshold_sigma * sigma) & (center > neigh_max + 3.0 * sigma)
    out[1:-1, 1:-1] = np.where(is_hot, neigh_med, center)
    return out


def estimate_spatial_background(
    rgb: np.ndarray,
    cell_size: int = 64,
    sigma_clip: float = 2.5,
    smooth: bool = False,
) -> np.ndarray:
    """Estimate smooth 2D sky background (light pollution + vignetting) from one frame.

    Splits the frame into a coarse mesh of (cell_size x cell_size) tiles and computes
    a sigma-clipped mean per tile (unbiased on smooth gradients while rejecting
    point-source stars), then smoothly upsamples back to full resolution via Pillow
    bicubic interpolation.
    """
    h, w, c = rgb.shape
    ny = max(4, int(round(h / cell_size)))
    nx = max(4, int(round(w / cell_size)))

    # Pad cleanly to multiples of (ny, nx) using edge values
    pad_h = (ny - (h % ny)) % ny
    pad_w = (nx - (w % nx)) % nx
    if pad_h or pad_w:
        padded = np.pad(rgb, ((0, pad_h), (0, pad_w), (0, 0)), mode="edge")
    else:
        padded = rgb

    ph, pw, _ = padded.shape
    bh = ph // ny
    bw = pw // nx

    # Reshape into (ny, nx, bh*bw, c) for fast vectorized sigma-clipped background per tile
    blocks = padded.reshape(ny, bh, nx, bw, c).transpose(0, 2, 1, 3, 4).reshape(ny, nx, bh * bw, c)
    med = np.median(blocks, axis=2, keepdims=True)
    mad = np.median(np.abs(blocks - med), axis=2, keepdims=True)
    sigma = 1.4826 * mad + 1e-6

    # Reject stars (upper outliers > sigma_clip*sigma) and dark glitches (< -3*sigma)
    mask = (blocks <= med + sigma_clip * sigma) & (blocks >= med - 3.0 * sigma)
    count = np.sum(mask, axis=2)
    clipped_sum = np.sum(np.where(mask, blocks, 0.0), axis=2)
    coarse = np.where(count > 0, clipped_sum / np.maximum(count, 1), med[:, :, 0, :]).astype(np.float32)

    if smooth and ny >= 3 and nx >= 3:
        p = np.pad(coarse, ((1, 1), (1, 1), (0, 0)), mode="edge")
        blurred = (
            4.0 * coarse
            + 2.0 * (p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:])
            + (p[:-2, :-2] + p[:-2, 2:] + p[2:, :-2] + p[2:, 2:])
        ) / 16.0
        coarse[1:-1, 1:-1] = blurred[1:-1, 1:-1]

    # Upsample each channel smoothly to full resolution using PIL bicubic
    bg = np.empty((h, w, c), dtype=np.float32)
    for ch in range(c):
        pil_coarse = PIL.Image.fromarray(coarse[:, :, ch], mode="F")
        pil_full = pil_coarse.resize((w, h), PIL.Image.Resampling.BICUBIC)
        bg[:, :, ch] = np.asarray(pil_full, dtype=np.float32)

    return bg


def asinh_stretch(
    rgb: np.ndarray,
    softening: float = 0.08,
    black_sigma: float = 0.75,
    white_pct: float = 99.95,
    pedestal: float = 0.04,
) -> np.ndarray:
    """Astronomical asinh tone-mapping stretch into [0..1] display space.

    Anchors each channel's black point at (sky_median + black_sigma * MAD_sigma) so
    residual 1-DN ripples aren't aggressively amplified into blotchy background noise,
    uses a shared luminance white point (preserving star colors), and lifts faint
    stars cleanly via arcsinh above a neutral dark sky pedestal.
    """
    # Per-channel robust sky black level (neutralizes color cast + suppresses background ripple)
    med = np.median(rgb, axis=(0, 1)).astype(np.float32)
    mad = np.median(np.abs(rgb - med[None, None, :]), axis=(0, 1)).astype(np.float32)
    black = med + float(black_sigma) * (1.4826 * mad)
    shifted = np.maximum(rgb - black[None, None, :], 0.0)

    # Shared white point from luminance so star colors aren't distorted
    lum = 0.2126 * shifted[:, :, 0] + 0.7152 * shifted[:, :, 1] + 0.0722 * shifted[:, :, 2]
    white = float(np.percentile(lum, white_pct))
    if white <= 1e-6:
        return np.full_like(rgb, pedestal, dtype=np.float32)

    norm = shifted / white
    beta = max(1e-4, float(softening))
    stretched = np.arcsinh(norm / beta) / np.arcsinh(1.0 / beta)
    out = pedestal + (1.0 - pedestal) * np.clip(stretched, 0.0, 1.0)
    return np.clip(out, 0.0, 1.0).astype(np.float32)


def build_master_sky(
    image_paths: Sequence[str],
    linearize: bool = False,
    sigma_clip: float = 2.5,
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Build a normalized median (optionally sigma-clipped) master night-sky frame.

    Each input frame is normalized by its own median luminance before stacking so
    frames taken at slightly different exposures or sky transparencies combine cleanly.
    Moving stars are rejected by the per-pixel median / sigma-clip.
    """
    if not image_paths:
        raise ValueError("No input images provided for master sky build")

    stack: List[np.ndarray] = []
    ref_scales: List[float] = []
    expected_shape: Optional[Tuple[int, int, int]] = None

    for path in image_paths:
        with PIL.Image.open(path) as im:
            arr_u8 = np.asarray(im.convert("RGB"), dtype=np.uint8)
        if expected_shape is None:
            expected_shape = arr_u8.shape
        elif arr_u8.shape != expected_shape:
            raise ValueError(f"Shape mismatch: {path} has {arr_u8.shape}, expected {expected_shape}")

        arr = srgb_to_linear(arr_u8) if linearize else (arr_u8.astype(np.float32) / 255.0)
        lum = 0.2126 * arr[:, :, 0] + 0.7152 * arr[:, :, 1] + 0.0722 * arr[:, :, 2]
        med_lum = float(np.median(lum))
        scale = med_lum if med_lum > 1e-4 else 1.0
        ref_scales.append(scale)
        stack.append(arr / scale)

    stacked = np.stack(stack, axis=0)  # (N, H, W, 3)
    med = np.median(stacked, axis=0).astype(np.float32)

    if sigma_clip > 0 and len(stack) >= 5:
        abs_dev = np.abs(stacked - med[None, :, :, :])
        mad = np.median(abs_dev, axis=0)
        sigma = 1.4826 * mad + 1e-6
        mask = abs_dev <= (sigma_clip * sigma[None, :, :, :])
        # Masked mean of inliers (fallback to median where all masked)
        count = np.sum(mask, axis=0)
        clipped_sum = np.sum(np.where(mask, stacked, 0.0), axis=0)
        master = np.where(count > 0, clipped_sum / np.maximum(count, 1), med).astype(np.float32)
    else:
        master = med

    # Rescale master to typical median luminance of the input set
    typical_scale = float(np.median(ref_scales))
    master_scaled = (master * typical_scale).astype(np.float32)

    meta = {
        "frame_count": len(image_paths),
        "files": [os.path.basename(p) for p in image_paths],
        "linear": bool(linearize),
        "sigma_clip": float(sigma_clip),
        "typical_scale": typical_scale,
        "shape": list(master_scaled.shape),
    }
    return master_scaled, meta


# ---------------------------------------------------------------------------
# Candidate deflat / light-pollution removal pipelines
# ---------------------------------------------------------------------------


def pipeline_divide_flat(
    arr_u8: np.ndarray,
    master: Optional[np.ndarray],
) -> np.ndarray:
    """Baseline: multiplicative flat division (current postprocess.py style)."""
    rgb = arr_u8.astype(np.float32)
    if master is None:
        return arr_u8.copy()
    ch_means = np.maximum(np.mean(master, axis=(0, 1)), 1e-6)
    balance = master / ch_means[None, None, :]
    balance = np.where(balance < 0.05, 1.0, balance)
    out = rgb / balance
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def pipeline_master_subtract(
    arr_u8: np.ndarray,
    master: Optional[np.ndarray],
    strength: float = 1.0,
    softening: float = 0.12,
    pedestal: float = 0.04,
    hot_pixels: bool = True,
) -> np.ndarray:
    """Scaled master-sky subtraction + asinh stretch (sRGB domain)."""
    rgb = arr_u8.astype(np.float32) / 255.0
    if hot_pixels:
        rgb = suppress_hot_pixels(rgb)
    if master is not None:
        # Robust per-channel scale factor matching master to current sky brightness
        valid = master > 0.02
        k = np.ones(3, dtype=np.float32)
        for ch in range(3):
            m_ch = master[:, :, ch]
            v = valid[:, :, ch]
            if np.any(v):
                k[ch] = float(np.median(rgb[:, :, ch][v] / m_ch[v]))
        residual = rgb - strength * (master * k[None, None, :])
    else:
        residual = rgb
    stretched = asinh_stretch(residual, softening=softening, black_sigma=0.75, white_pct=99.95, pedestal=pedestal)
    return np.clip(np.rint(stretched * 255.0), 0, 255).astype(np.uint8)


def pipeline_spatial_bg(
    arr_u8: np.ndarray,
    cell_size: int = 64,
    sigma_clip: float = 2.5,
    strength: float = 1.0,
    softening: float = 0.12,
    pedestal: float = 0.04,
    hot_pixels: bool = True,
) -> np.ndarray:
    """Single-frame 2D spatial background subtraction + asinh stretch (sRGB domain)."""
    rgb = arr_u8.astype(np.float32) / 255.0
    if hot_pixels:
        rgb = suppress_hot_pixels(rgb)
    bg = estimate_spatial_background(rgb, cell_size=cell_size, sigma_clip=sigma_clip, smooth=False)
    residual = rgb - strength * bg
    stretched = asinh_stretch(residual, softening=softening, black_sigma=0.75, white_pct=99.95, pedestal=pedestal)
    return np.clip(np.rint(stretched * 255.0), 0, 255).astype(np.uint8)


def pipeline_hybrid(
    arr_u8: np.ndarray,
    master: Optional[np.ndarray],
    cell_size: int = 64,
    sigma_clip: float = 2.5,
    strength: float = 1.0,
    softening: float = 0.10,
    pedestal: float = 0.04,
    linearize: bool = False,
    hot_pixels: bool = True,
) -> np.ndarray:
    """Hybrid pipeline: optional scaled master-sky subtraction + 2D residual removal + asinh stretch.

    When linearize=True, subtraction happens in physical linear light space (where light
    pollution is strictly additive), and asinh_stretch maps directly into display [0..1]
    space (avoiding double-gamma lifting of the dark sky floor).
    """
    rgb = srgb_to_linear(arr_u8) if linearize else (arr_u8.astype(np.float32) / 255.0)
    if hot_pixels:
        rgb = suppress_hot_pixels(rgb)

    work = rgb
    if master is not None:
        m = master.astype(np.float32)
        valid = m > 0.01
        k = np.ones(3, dtype=np.float32)
        for ch in range(3):
            v = valid[:, :, ch]
            if np.any(v):
                k[ch] = float(np.median(work[:, :, ch][v] / m[:, :, ch][v]))
        work = work - (0.9 * strength) * (m * k[None, None, :])

    # Remove remaining slow spatial gradients (haze, clouds, changing glow, future moonlight)
    bg_resid = estimate_spatial_background(work, cell_size=cell_size, sigma_clip=sigma_clip, smooth=False)
    clean = work - strength * bg_resid

    # asinh_stretch serves as the final nonlinear display transfer curve
    stretched = asinh_stretch(clean, softening=softening, black_sigma=0.75, white_pct=99.95, pedestal=pedestal)
    return np.clip(np.rint(stretched * 255.0), 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# Quantitative image-quality metrics
# ---------------------------------------------------------------------------


def compute_metrics(arr_u8: np.ndarray) -> Dict[str, float]:
    """Compute sky darkness, background flatness, noise, and simple star SNR metrics."""
    rgb = arr_u8.astype(np.float32)
    lum = 0.2126 * rgb[:, :, 0] + 0.7152 * rgb[:, :, 1] + 0.0722 * rgb[:, :, 2]

    # Exclude 10% border for central-sky metrics
    h, w = lum.shape
    cy0, cy1 = h // 10, h - h // 10
    cx0, cx1 = w // 10, w - w // 10
    core = lum[cy0:cy1, cx0:cx1]

    sky_med = float(np.median(core))
    mad = float(np.median(np.abs(core - sky_med)))
    sky_noise = 1.4826 * mad

    # Spatial flatness: std of coarse 8x8 tile medians (lower = flatter light-pollution-free sky)
    ny, nx = 8, 8
    th, tw = core.shape[0] // ny, core.shape[1] // nx
    if th >= 4 and tw >= 4:
        tiles = core[: ny * th, : nx * tw].reshape(ny, th, nx, tw)
        tile_meds = np.median(tiles, axis=(1, 3))
        bg_gradient_rms = float(np.std(tile_meds))
    else:
        bg_gradient_rms = 0.0

    # Local high-pass star detection (pixels > local 3x3-neighborhood background + 5*sigma)
    # Approximate local background with 16x16 downsampled upsample
    small = PIL.Image.fromarray(core.astype(np.float32), mode="F").resize(
        (max(4, core.shape[1] // 16), max(4, core.shape[0] // 16)),
        PIL.Image.Resampling.BILINEAR,
    )
    local_bg = np.asarray(small.resize((core.shape[1], core.shape[0]), PIL.Image.Resampling.BILINEAR), dtype=np.float32)
    resid = core - local_bg
    r_med = float(np.median(resid))
    r_sigma = 1.4826 * float(np.median(np.abs(resid - r_med))) + 1e-4

    # Local 3x3 peaks above 6*sigma
    if resid.shape[0] >= 3 and resid.shape[1] >= 3:
        c = resid[1:-1, 1:-1]
        is_peak = (
            (c > r_med + 6.0 * r_sigma)
            & (c >= resid[:-2, 1:-1])
            & (c >= resid[2:, 1:-1])
            & (c >= resid[1:-1, :-2])
            & (c >= resid[1:-1, 2:])
        )
        star_peaks = int(np.sum(is_peak))
        top_snr = float((np.percentile(c[is_peak], 90) - r_med) / r_sigma) if star_peaks > 0 else 0.0
    else:
        star_peaks = 0
        top_snr = 0.0

    sat_pct = float(100.0 * np.mean(lum >= 252.0))
    return {
        "sky_median": round(sky_med, 1),
        "sky_noise": round(sky_noise, 2),
        "bg_grad_rms": round(bg_gradient_rms, 2),
        "star_peaks": star_peaks,
        "top_star_snr": round(top_snr, 1),
        "sat_pct": round(sat_pct, 3),
    }


# ---------------------------------------------------------------------------
# Contact sheet renderer
# ---------------------------------------------------------------------------


def make_contact_sheet(
    panels: Sequence[Tuple[str, np.ndarray, str]],
    panel_width: int = 960,
    cols: int = 2,
) -> PIL.Image.Image:
    """Arrange labeled image panels into a comparison grid for rapid visual inspection."""
    if not panels:
        raise ValueError("No panels to render")
    rows = math.ceil(len(panels) / cols)
    sample_h, sample_w = panels[0][1].shape[:2]
    panel_height = max(1, int(round(panel_width * sample_h / sample_w)))
    header_h = 46

    canvas = PIL.Image.new("RGB", (cols * panel_width, rows * (panel_height + header_h)), (15, 15, 18))
    draw = ImageDraw.Draw(canvas)
    try:
        font_title = ImageFont.truetype("DejaVuSans-Bold.ttf", 18)
        font_sub = ImageFont.truetype("DejaVuSans.ttf", 14)
    except OSError:
        font_title = ImageFont.load_default()
        font_sub = ImageFont.load_default()

    for idx, (title, arr_u8, subtitle) in enumerate(panels):
        r, c = divmod(idx, cols)
        x0 = c * panel_width
        y0 = r * (panel_height + header_h)
        im = PIL.Image.fromarray(arr_u8, mode="RGB").resize(
            (panel_width, panel_height), PIL.Image.Resampling.LANCZOS
        )
        canvas.paste(im, (x0, y0 + header_h))
        draw.rectangle([x0, y0, x0 + panel_width - 1, y0 + header_h - 1], fill=(24, 26, 32))
        draw.text((x0 + 10, y0 + 4), title, fill=(255, 255, 255), font=font_title)
        draw.text((x0 + 10, y0 + 25), subtitle, fill=(180, 210, 255), font=font_sub)

    return canvas


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------


def _load_sidecar(raw_path: str, json_dir: Optional[str]) -> Dict[str, Any]:
    stem = os.path.splitext(os.path.basename(raw_path))[0]
    candidates = []
    if json_dir:
        candidates.append(os.path.join(json_dir, f"{stem}.json"))
    parent = os.path.dirname(os.path.abspath(raw_path))
    candidates.append(os.path.join(parent, f"{stem}.json"))
    candidates.append(os.path.join(os.path.dirname(parent), "json", f"{stem}.json"))
    for p in candidates:
        if os.path.isfile(p):
            try:
                with open(p, "rt", encoding="utf-8") as fh:
                    return json.load(fh)
            except Exception:
                return {}
    return {}


def cmd_sync(args: argparse.Namespace) -> int:
    dest_raw = os.path.join(args.dest, "raw")
    dest_json = os.path.join(args.dest, "json")
    os.makedirs(dest_raw, exist_ok=True)
    os.makedirs(dest_json, exist_ok=True)

    for sub, local_dir in (("raw", dest_raw), ("json", dest_json)):
        remote = f"{args.host}:{args.remote_root.rstrip('/')}/{sub}/"
        cmd = ["rsync", "-av", "--progress", remote, local_dir + "/"]
        print("Running:", " ".join(cmd))
        res = subprocess.run(cmd, check=False)
        if res.returncode != 0:
            print(f"rsync failed for {sub} (rc={res.returncode})", file=sys.stderr)
            return res.returncode
    print(f"Synced into {args.dest}")
    return 0


def _is_short_frame(path: str) -> bool:
    return os.path.splitext(os.path.basename(path))[0].endswith("_short")


def cmd_inspect(args: argparse.Namespace) -> int:
    paths = [
        p
        for p in sorted(glob.glob(os.path.join(args.raw_dir, "*.jpg")) + glob.glob(os.path.join(args.raw_dir, "*.png")))
        if not _is_short_frame(p)
    ]
    if args.limit > 0:
        paths = paths[-args.limit :]
    if not paths:
        print(f"No images found in {args.raw_dir}")
        return 1

    header = f"{'Filename':<30} {'Mode':<5} {'Sun':>6} {'Moon':>6} {'Texp':>7} {'Med':>5} {'Noise':>5} {'Grad':>5} {'Stars':>5} {'SNR':>5}"
    print(header)
    print("-" * len(header))

    night_candidates: List[str] = []
    for path in paths:
        meta = _load_sidecar(path, args.json_dir)
        mode = str(meta.get("mode", "?"))
        if args.night_only and mode != "night":
            continue
        ephem = meta.get("ephemeris", {}) or {}
        sun = float(ephem.get("sunElevation", 0.0))
        moon = float(ephem.get("moonElevation", 0.0))
        texp = float(meta.get("exposure", -1.0))

        with PIL.Image.open(path) as im:
            arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
        m = compute_metrics(arr)
        print(
            f"{os.path.basename(path):<30} {mode:<5} {sun:>6.1f} {moon:>6.1f} {texp:>7.3f} "
            f"{m['sky_median']:>5.1f} {m['sky_noise']:>5.1f} {m['bg_grad_rms']:>5.1f} "
            f"{m['star_peaks']:>5d} {m['top_star_snr']:>5.1f}"
        )
        if mode == "night" and 25.0 <= m["sky_median"] <= 220.0 and m["sat_pct"] < 5.0:
            night_candidates.append(path)

    print(f"\nGood night-stack candidates ({len(night_candidates)} frames): sky_median in [25, 220], sat < 5%")
    if args.write_list and night_candidates:
        with open(args.write_list, "wt", encoding="utf-8") as fh:
            for p in night_candidates:
                fh.write(p + "\n")
        print(f"Wrote candidate list to {args.write_list}")
    return 0


def cmd_build_master(args: argparse.Namespace) -> int:
    paths: List[str] = []
    if args.list:
        with open(args.list, "rt", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    paths.append(line)
    elif args.raw_dir:
        all_imgs = [
            p
            for p in sorted(
                glob.glob(os.path.join(args.raw_dir, "*.jpg")) + glob.glob(os.path.join(args.raw_dir, "*.png"))
            )
            if not _is_short_frame(p)
        ]
        for p in all_imgs:
            meta = _load_sidecar(p, args.json_dir)
            if args.night_only and meta.get("mode") != "night":
                continue
            paths.append(p)
        if args.max_frames > 0:
            paths = paths[-args.max_frames :]
    else:
        print("Provide --list or --raw-dir", file=sys.stderr)
        return 2

    if len(paths) < 3:
        print(f"Need at least 3 frames to build a star-free master sky (got {len(paths)})", file=sys.stderr)
        return 1

    t0 = time.perf_counter()
    master, meta = build_master_sky(paths, linearize=args.linear, sigma_clip=args.sigma_clip)
    dt = time.perf_counter() - t0

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    np.savez_compressed(args.output, master=master, meta_json=json.dumps(meta))

    preview = linear_to_srgb(master) if args.linear else np.clip(np.rint(master * 255.0), 0, 255).astype(np.uint8)
    preview_path = os.path.splitext(args.output)[0] + "_preview.png"
    PIL.Image.fromarray(preview, mode="RGB").save(preview_path)
    print(f"Built master sky from {len(paths)} frames in {dt:.2f}s -> {args.output}")
    print(f"Saved preview -> {preview_path}")
    return 0


def cmd_experiment(args: argparse.Namespace) -> int:
    os.makedirs(args.out_dir, exist_ok=True)
    with PIL.Image.open(args.sample) as im:
        raw_u8 = np.asarray(im.convert("RGB"), dtype=np.uint8)
    if args.rotate:
        raw_u8 = np.asarray(PIL.Image.fromarray(raw_u8).rotate(args.rotate), dtype=np.uint8)

    master_srgb: Optional[np.ndarray] = None
    master_lin: Optional[np.ndarray] = None
    if args.master:
        data = np.load(args.master)
        arr = data["master"].astype(np.float32)
        meta = json.loads(str(data["meta_json"])) if "meta_json" in data else {}
        if args.rotate:
            rot_chs = [
                np.asarray(PIL.Image.fromarray(arr[:, :, ch], mode="F").rotate(args.rotate), dtype=np.float32)
                for ch in range(3)
            ]
            arr = np.stack(rot_chs, axis=-1)
        if meta.get("linear"):
            master_lin = arr
            master_srgb = linear_to_srgb(arr).astype(np.float32) / 255.0
        else:
            master_srgb = arr
            master_lin = srgb_to_linear(np.clip(np.rint(arr * 255.0), 0, 255).astype(np.uint8))

    runs = [
        ("1. Raw Original", lambda: raw_u8.copy()),
        ("2. Divide Flat (baseline)", lambda: pipeline_divide_flat(raw_u8, master_srgb)),
        (
            "3. Master Sky Subtract + asinh",
            lambda: pipeline_master_subtract(
                raw_u8, master_srgb, strength=args.strength, softening=args.softening, pedestal=args.pedestal
            ),
        ),
        (
            f"4. Spatial 2D BG (cell={args.cell_size}) + asinh",
            lambda: pipeline_spatial_bg(
                raw_u8,
                cell_size=args.cell_size,
                sigma_clip=args.sigma_clip,
                strength=args.strength,
                softening=args.softening,
                pedestal=args.pedestal,
            ),
        ),
        (
            "5. Hybrid (Master + Spatial) sRGB",
            lambda: pipeline_hybrid(
                raw_u8,
                master_srgb,
                cell_size=args.cell_size,
                sigma_clip=args.sigma_clip,
                strength=args.strength,
                softening=args.softening,
                pedestal=args.pedestal,
                linearize=False,
            ),
        ),
        (
            "6. Hybrid Linearized (physically additive)",
            lambda: pipeline_hybrid(
                raw_u8,
                master_lin,
                cell_size=args.cell_size,
                sigma_clip=args.sigma_clip,
                strength=args.strength,
                softening=args.softening,
                pedestal=args.pedestal,
                linearize=True,
            ),
        ),
    ]

    stem = os.path.splitext(os.path.basename(args.sample))[0]
    panels: List[Tuple[str, np.ndarray, str]] = []
    print(f"\nExperimenting on {args.sample} ({raw_u8.shape[1]}x{raw_u8.shape[0]}):")
    for idx, (label, fn) in enumerate(runs, start=1):
        t0 = time.perf_counter()
        out = fn()
        ms = (time.perf_counter() - t0) * 1000.0
        m = compute_metrics(out)
        subtitle = (
            f"{ms:.0f}ms | med={m['sky_median']} noise={m['sky_noise']} "
            f"grad={m['bg_grad_rms']} stars={m['star_peaks']} SNR={m['top_star_snr']}"
        )
        print(f"  {label:<44} -> {subtitle}")
        panels.append((label, out, subtitle))
        if args.save_individual:
            out_file = os.path.join(args.out_dir, f"{stem}_m{idx}.jpg")
            PIL.Image.fromarray(out, mode="RGB").save(out_file, quality=92)

    sheet = make_contact_sheet(panels, panel_width=args.panel_width, cols=2)
    sheet_path = os.path.join(args.out_dir, f"{stem}_comparison.jpg")
    sheet.save(sheet_path, quality=92)
    print(f"\nSaved comparison contact sheet -> {sheet_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Interactive night-sky deflat & light-pollution removal lab.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Rsync raw images & JSON metadata from a Raspberry Pi.")
    p_sync.add_argument("--host", default="skywatch@rehash.local", help="SSH host (default: skywatch@rehash.local)")
    p_sync.add_argument("--remote-root", default="/home/skywatch/camera", help="Remote camera directory")
    p_sync.add_argument("--dest", default="lab_data/rehash", help="Local destination directory")
    p_sync.set_defaults(func=cmd_sync)

    p_insp = sub.add_parser("inspect", help="Inspect night frames and metrics.")
    p_insp.add_argument("--raw-dir", default="lab_data/rehash/raw", help="Directory with raw JPG/PNG frames")
    p_insp.add_argument("--json-dir", default=None, help="Directory with JSON metadata sidecars")
    p_insp.add_argument("--night-only", action="store_true", help="Only list frames captured in night mode")
    p_insp.add_argument("--limit", type=int, default=40, help="Inspect most recent N frames (0=all)")
    p_insp.add_argument("--write-list", default=None, help="Write good night candidate paths to a file")
    p_insp.set_defaults(func=cmd_inspect)

    p_mas = sub.add_parser("build-master", help="Build sigma-clipped master night sky model.")
    p_mas.add_argument("--raw-dir", default=None, help="Directory with raw night frames")
    p_mas.add_argument("--json-dir", default=None, help="Optional JSON metadata directory")
    p_mas.add_argument("--list", default=None, help="Text file with one image path per line")
    p_mas.add_argument("--night-only", action="store_true", help="Filter to mode=='night' frames")
    p_mas.add_argument("--max-frames", type=int, default=25, help="Max recent frames to stack (0=all)")
    p_mas.add_argument("--linear", action="store_true", help="Stack in linear light space (sRGB EOTF)")
    p_mas.add_argument("--sigma-clip", type=float, default=2.5, help="Sigma-clip threshold (0 to disable)")
    p_mas.add_argument("-o", "--output", default="lab_data/master_sky.npz", help="Output .npz path")
    p_mas.set_defaults(func=cmd_build_master)

    p_exp = sub.add_parser("experiment", help="Compare deflat pipelines on a sample night image.")
    p_exp.add_argument("--sample", required=True, help="Path to raw night JPG/PNG frame")
    p_exp.add_argument("--master", default=None, help="Optional master_sky.npz built with build-master")
    p_exp.add_argument("--out-dir", default="lab_data/out", help="Directory for comparison outputs")
    p_exp.add_argument("--rotate", type=int, default=180, help="Rotate degrees for display (default: 180 like rehash)")
    p_exp.add_argument("--cell-size", type=int, default=64, help="Coarse tile size in px for 2D background model")
    p_exp.add_argument("--sigma-clip", type=float, default=2.5, help="Per-tile sigma-clip threshold for star rejection")
    p_exp.add_argument("--strength", type=float, default=1.0, help="Background subtraction strength (0..1)")
    p_exp.add_argument("--softening", type=float, default=0.10, help="asinh stretch softening (lower = stronger boost)")
    p_exp.add_argument("--pedestal", type=float, default=0.04, help="Dark sky floor in [0..1] (0.04 ~= 10 DN)")
    p_exp.add_argument("--panel-width", type=int, default=960, help="Width per panel in contact sheet")
    p_exp.add_argument("--save-individual", action="store_true", help="Also save each method's full-res JPEG")
    p_exp.set_defaults(func=cmd_experiment)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
