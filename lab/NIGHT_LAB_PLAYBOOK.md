# Night-Time Deflat & Light-Pollution Removal Lab Playbook

**Target device:** `rehash` (`skywatch@rehash.local`, Pi Zero 2 W, IMX708 Wide NoIR)  
**Goal:** Emphasize stars and dark sky while removing additive light pollution (moonless night first; lunar gradient handling in 1–2 weeks).  
**Constraint:** Production pipeline runs in-process inside `postprocess.py` on Pi Zero 2 W (512 MB RAM, pure NumPy + Pillow).

---

## 1. Pre-Dark Checklist (Deploy Today's Changes to `rehash`)

1. Accept/update `rehash.local` SSH host key (IP shifted from `.60` to `.61`):
   ```bash
   ssh-keygen -R rehash.local -R 192.168.87.61 2>/dev/null || true
   ssh skywatch@rehash.local "hostname && git -C ~/skywatch status -s"
   ```
2. Commit & push today's client changes (`MAX_RETAKES_PER_CYCLE = 4` + `skywatch.astrofarm.eu`), then pull & restart on `rehash`:
   ```bash
   ssh skywatch@rehash.local "cd ~/skywatch && git pull origin main && sudo systemctl restart skywatch.service"
   ssh skywatch@rehash.local "journalctl -u skywatch.service -n 30 --no-pager"
   ```
3. Verify uploads succeed directly to `https://skywatch.astrofarm.eu/pictureupload` and `/imagedata`.
4. Confirm raw frames are landing in `/home/skywatch/camera/raw/` and sidecars in `/home/skywatch/camera/json/`.

---

## 2. Why Pure Flat Division Doesn't Remove Light Pollution

An all-sky night frame obeys:

$$I(x, y) \approx V(x, y) \cdot \big[S_{\text{stars}}(x, y) + B_{\text{LP}}(x, y)\big] + D(x, y)$$

- **Vignetting** $V(x, y)$ is *multiplicative* (lens illumination falloff toward edges).
- **Light pollution** $B_{\text{LP}}(x, y)$ is *additive* (horizon city domes + atmospheric scattering).
- Dividing by a flat (`I / balance`) flattens the sky to a **uniform bright gray**, not a dark sky.
- Removing light pollution requires **estimating and subtracting the smooth sky background** (in **linear light space**, since photons add linearly before JPEG sRGB gamma compression), then applying a **non-linear `asinh` stretch** with a neutral dark pedestal (~10 DN) so faint stars pop out without blowing out bright stars or crushing sky texture to pure black.

---

## 3. Tonight's Interactive Lab Workflow

Once astronomical darkness sets in and `rehash` has captured 10–25 clear night frames (at 6-min cadence, ~1–2.5 hours gives plenty of star rotation so median stacking completely erases stars):

### Step A — Pull raw night frames & metadata to your laptop
```bash
cd /home/rashley/code/skywatch-stack/skywatch
uv run --with numpy --with pillow python3 lab/night_deflat_lab.py sync
```

### Step B — Inspect exposures, sky medians, gradients, and star counts
```bash
uv run --with numpy --with pillow python3 lab/night_deflat_lab.py inspect \
  --raw-dir lab_data/rehash/raw --night-only --write-list lab_data/night_clear.list
```
Things we'll check together from real frames tonight:
- Are night exposures converging cleanly with the new 4-retake limit (target median ~90–120)?
- Are stars sharp, or should we test `nightparameters.lens_position` (currently defaulting to `6.0`)?
- Does `rpicam-still` ISP chroma/luma denoise eat faint stars (worth testing `--denoise cdn_off` later)?
- Are hot pixels appearing in long exposures (our lab includes an isolated-pixel hot-pixel filter)?

### Step C — Build a normalized sigma-clipped master night sky
```bash
# Linear-light master (recommended for physically additive light pollution)
uv run --with numpy --with pillow python3 lab/night_deflat_lab.py build-master \
  --list lab_data/night_clear.list --linear -o lab_data/master_sky_lin.npz
```

### Step D — Compare all 6 pipelines side-by-side
```bash
SAMPLE=$(tail -n 1 lab_data/night_clear.list)
uv run --with numpy --with pillow python3 lab/night_deflat_lab.py experiment \
  --sample "$SAMPLE" \
  --master lab_data/master_sky_lin.npz \
  --out-dir lab_data/out \
  --save-individual
```
This renders `lab_data/out/<frame>_comparison.jpg` (a 6-panel contact sheet with timing & quantitative metrics):
1. **Raw Original**
2. **Divide Flat** (current `postprocess.py` baseline)
3. **Master Sky Subtract + `asinh`** (removes fixed horizon light domes + static dome reflections)
4. **Spatial 2D Background + `asinh`** (single-frame SExtractor-style tile mesh; adapts to clouds/haze and later a moving Moon!)
5. **Hybrid sRGB** (Master + Spatial residual)
6. **Hybrid Linearized** (Master + Spatial residual in linear light space → `asinh` → sRGB)

### Step E — Parameter Sweeps (Interactive Tuning)
We can tune live on real frames:
- `--cell-size 48|64|96|128` (smaller tracks sharper horizon light domes; larger preserves Milky Way / extended clouds)
- `--sigma-clip 2.0|2.5|3.0` (controls how strictly bright stars are excluded from each background tile)
- `--strength 0.90|0.95|1.0` (how aggressively to remove sky glow vs preserve natural horizon silhouette)
- `--softening 0.05|0.10|0.20` (`asinh` stretch aggressiveness for faint stars vs background noise)
- `--pedestal 0.03|0.05|0.08` (target dark sky brightness: `0.04` ≈ 10 DN)

### Step F — Future-Proofing for Clouds & Moonlight (1–2 Weeks Out)
- **Cloud safety:** Watch what happens on a cloudy night frame — aggressive `asinh` stretch on uniform overcast skies can amplify noise unless we gate stretch strength by sky variance or star count (or reduce stretch when `bg_grad_rms` / cloud IR sky temp indicates overcast!).
- **Moonlight:** Method 4 (`spatial_bg`) and Method 6 (`hybrid_linear`) already adapt spatially per frame, which gives us a huge head start when the Moon returns — we'll just tune `cell_size` and luminance masking around the lunar glare halo.
