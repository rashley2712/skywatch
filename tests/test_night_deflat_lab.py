import os
import sys
import tempfile
import unittest

import numpy as np
import PIL.Image

CLIENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB_DIR = os.path.join(CLIENT_DIR, "lab")
if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)

import night_deflat_lab as lab


def make_synthetic_night_frame(
    width: int = 320,
    height: int = 240,
    star_shift_x: float = 0.0,
    lp_scale: float = 1.0,
    seed: int = 42,
) -> np.ndarray:
    """Create a realistic synthetic light-polluted starry sky frame (uint8 RGB)."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:height, 0:width].astype(np.float32)

    # Smooth orange/warm horizon light pollution dome + radial vignetting
    nx = (xx - width / 2.0) / (width / 2.0)
    ny = (yy - height / 2.0) / (height / 2.0)
    vignette = np.clip(1.0 - 0.25 * (nx**2 + ny**2), 0.5, 1.0)

    # Strong asymmetric light-pollution gradient (bright warm glow in lower-right)
    lp_dom = lp_scale * (0.28 + 0.35 * np.clip((yy / height), 0.0, 1.0) + 0.18 * np.clip(xx / width, 0.0, 1.0))
    bg_lin = np.stack(
        [
            vignette * lp_dom * 1.15,  # warm orange-red sodium/LED glow
            vignette * lp_dom * 0.85,
            vignette * lp_dom * 0.65,
        ],
        axis=-1,
    )

    # Add 25 Gaussian stars (shifting across frames to simulate sky rotation)
    stars = np.zeros_like(bg_lin)
    star_rng = np.random.default_rng(100)
    for _ in range(25):
        sx = (star_rng.uniform(35, width - 35) + star_shift_x) % (width - 20) + 10
        sy = star_rng.uniform(35, height - 35)
        flux = star_rng.uniform(0.35, 1.2)
        sigma = star_rng.uniform(1.0, 1.6)
        r2 = (xx - sx) ** 2 + (yy - sy) ** 2
        psf = flux * np.exp(-0.5 * r2 / (sigma**2))
        color = star_rng.uniform(0.8, 1.1, size=3).astype(np.float32)
        stars += psf[:, :, None] * color[None, None, :]

    # Sensor read noise + 3 isolated single-pixel hot pixels
    noise = rng.normal(0.0, 0.004, size=bg_lin.shape).astype(np.float32)
    total_lin = np.clip(bg_lin + stars + noise, 0.0, 1.0)
    total_lin[50, 50, 0] = 1.0
    total_lin[100, 150, 1] = 1.0
    total_lin[180, 220, 2] = 1.0

    return lab.linear_to_srgb(total_lin)


class TestNightDeflatLab(unittest.TestCase):
    def test_master_sky_and_deflat_pipelines_remove_light_pollution(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            frame_paths = []
            for i in range(7):
                arr = make_synthetic_night_frame(star_shift_x=i * 12.0, lp_scale=0.9 + 0.03 * i, seed=10 + i)
                path = os.path.join(tmpdir, f"rehash_20261213_220{i}00.jpg")
                PIL.Image.fromarray(arr, mode="RGB").save(path, quality=95)
                frame_paths.append(path)

            # Build linear master sky
            master_lin, meta = lab.build_master_sky(frame_paths, linearize=True, sigma_clip=2.5)
            self.assertEqual(meta["frame_count"], 7)
            self.assertTrue(meta["linear"])
            self.assertEqual(master_lin.shape, (240, 320, 3))

            with PIL.Image.open(frame_paths[-1]) as im:
                sample = np.asarray(im.convert("RGB"), dtype=np.uint8)

            raw_metrics = lab.compute_metrics(sample)
            spatial_out = lab.pipeline_spatial_bg(sample, cell_size=32, sigma_clip=2.5)
            hybrid_lin_out = lab.pipeline_hybrid(sample, master_lin, cell_size=32, sigma_clip=2.5, linearize=True)

            spatial_metrics = lab.compute_metrics(spatial_out)
            hybrid_metrics = lab.compute_metrics(hybrid_lin_out)

            # Both pipelines should dramatically darken the light-polluted sky and flatten the gradient
            self.assertGreater(raw_metrics["sky_median"], 120.0)
            self.assertLess(spatial_metrics["sky_median"], 35.0)
            self.assertLess(hybrid_metrics["sky_median"], 35.0)
            self.assertLess(spatial_metrics["bg_grad_rms"], raw_metrics["bg_grad_rms"] * 0.25)
            self.assertLess(hybrid_metrics["bg_grad_rms"], raw_metrics["bg_grad_rms"] * 0.25)

            # Stars must remain clearly detectable with strong SNR
            self.assertGreaterEqual(spatial_metrics["star_peaks"], 10)
            self.assertGreaterEqual(hybrid_metrics["star_peaks"], 10)
            self.assertGreater(hybrid_metrics["top_star_snr"], 15.0)

    def test_cli_build_master_and_experiment_render_contact_sheet(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_dir = os.path.join(tmpdir, "raw")
            out_dir = os.path.join(tmpdir, "out")
            os.makedirs(raw_dir)
            for i in range(5):
                arr = make_synthetic_night_frame(star_shift_x=i * 15.0, seed=50 + i)
                PIL.Image.fromarray(arr, mode="RGB").save(
                    os.path.join(raw_dir, f"rehash_20261213_230{i}00.jpg"), quality=92
                )

            master_npz = os.path.join(tmpdir, "master_sky.npz")
            rc1 = lab.main(["build-master", "--raw-dir", raw_dir, "--linear", "-o", master_npz])
            self.assertEqual(rc1, 0)
            self.assertTrue(os.path.isfile(master_npz))
            self.assertTrue(os.path.isfile(os.path.join(tmpdir, "master_sky_preview.png")))

            sample = os.path.join(raw_dir, "rehash_20261213_230400.jpg")
            rc2 = lab.main([
                "experiment",
                "--sample", sample,
                "--master", master_npz,
                "--out-dir", out_dir,
                "--rotate", "0",
                "--panel-width", "320",
            ])
            self.assertEqual(rc2, 0)
            self.assertTrue(os.path.isfile(os.path.join(out_dir, "rehash_20261213_230400_comparison.jpg")))


if __name__ == "__main__":
    unittest.main()
