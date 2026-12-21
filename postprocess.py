#!/usr/bin/env python3
import argparse
import glob
import json
import logging
import os
import socket
import sys
import time
from typing import Any, Dict, Optional, Tuple

import numpy as np
import PIL.ExifTags
import PIL.Image
from PIL import ImageDraw, ImageFont

import config as config_mod
import imagedata as imagedata_mod
import nightdeflat as nightdeflat_mod
from config import atomic_write_json
from netclient import NetClient, OfflineQueue, default_queue_db_path, load_api_token

logger = logging.getLogger("skywatch.postprocess")

MIN_EXPOSURE_SECONDS = 0.001
MAX_EXPOSURE_SECONDS = 100.0


def get_histo_rgb(image: PIL.Image.Image) -> Tuple[list, list, list]:
    histogram = image.histogram()
    return (histogram[0:256], histogram[256:512], histogram[512:768])


def get_histo_l(image: PIL.Image.Image) -> list:
    return image.histogram()


def extract_exif_exposure(image: PIL.Image.Image) -> Optional[float]:
    try:
        exif = image.getexif()
        if not exif:
            return None
        # Check standard IFD0 and Exif sub-IFD (0x8769)
        for tag_id, value in exif.items():
            if PIL.ExifTags.TAGS.get(tag_id) == "ExposureTime":
                return float(value)
        if hasattr(exif, "get_ifd"):
            exif_ifd = exif.get_ifd(0x8769)
            if exif_ifd:
                for tag_id, value in exif_ifd.items():
                    if PIL.ExifTags.TAGS.get(tag_id) == "ExposureTime":
                        return float(value)
    except Exception as exc:
        logger.debug("EXIF exposure extraction failed: %s", exc)
    return None


def compute_sky_exposure_median(image: PIL.Image.Image, moon_elevation: float = -90.0) -> Tuple[float, float, int, int]:
    """Measure interior sky luminance median while avoiding localized lunar glare throttling.

    Uses the central 50%x50% sky interior. When the Moon is above the horizon, evaluates the
    mean of the 2 darkest quadrants so a high-elevation Moon never throttles star exposure,
    while overcast clouds or twilight brighten all 4 quadrants and still step exposure down.
    """
    width, height = image.size
    x0, x1 = int(width * 0.25), int(width * 0.75)
    y0, y1 = int(height * 0.25), int(height * 0.75)
    if x1 <= x0 or y1 <= y0:
        x0, y0, x1, y1 = 0, 0, max(1, width), max(1, height)
    arr = np.asarray(image.crop((x0, y0, x1, y1)).convert("L"), dtype=np.uint8)
    mean_val = float(np.mean(arr))
    min_val = int(arr.min())
    max_val = int(arr.max())
    mh, mw = arr.shape[0] // 2, arr.shape[1] // 2
    if float(moon_elevation) > 0.0 and mh >= 4 and mw >= 4:
        q_meds = sorted(
            [
                float(np.median(arr[:mh, :mw])),
                float(np.median(arr[:mh, mw:])),
                float(np.median(arr[mh:, :mw])),
                float(np.median(arr[mh:, mw:])),
            ]
        )
        return 0.5 * (q_meds[0] + q_meds[1]), mean_val, min_val, max_val
    return float(np.median(arr)), mean_val, min_val, max_val


def compute_night_exposure(exp_time: float, median: float) -> Tuple[float, bool]:
    base_exp = max(MIN_EXPOSURE_SECONDS, float(exp_time)) if exp_time > 0 else 1.0
    new_exp = base_exp
    retake = False

    if median > 235:
        new_exp = base_exp * 0.25
        retake = True
    elif median > 200:
        new_exp = base_exp * 0.50
        retake = True
    elif median > 120:
        new_exp = base_exp * 0.85
    elif median < 60:
        new_exp = base_exp * 2.50
        retake = True
    elif median < 90:
        new_exp = base_exp * 1.25

    if new_exp > MAX_EXPOSURE_SECONDS:
        new_exp = MAX_EXPOSURE_SECONDS
        retake = False
    elif new_exp < MIN_EXPOSURE_SECONDS:
        new_exp = MIN_EXPOSURE_SECONDS
        retake = False

    return round(new_exp, 4), retake


def render_text(image: PIL.Image.Image, image_data: Any) -> PIL.Image.Image:
    try:
        ephem_data = getattr(image_data, "ephemeris", {}) or {}
        text = "%s | sun: %.2f | moon: %.2f (%.2f%%)" % (
            getattr(image_data, "timestamp", ""),
            float(ephem_data.get("sunElevation", 0.0)),
            float(ephem_data.get("moonElevation", 0.0)),
            float(ephem_data.get("moonIllumination", 0.0)),
        )
        draw = ImageDraw.Draw(image)
        width, _ = image.size
        font_size = 54 if width > 3000 else 26
        try:
            font = ImageFont.truetype("DejaVuSans.ttf", font_size)
        except OSError:
            font = ImageFont.load_default()
        text_width = draw.textlength(text, font=font)
        draw.text(((width - text_width) / 2, 0), text, (255, 255, 255), font=font)
    except Exception as exc:
        logger.warning("Unable to render annotation text: %s", exc)
    return image


def default_exposure_state_path(cfg: Any) -> str:
    cam_cfg = getattr(cfg, "camera", {}) or {}
    if isinstance(cam_cfg, dict) and cam_cfg.get("exposureStatePath"):
        return cam_cfg["exposureStatePath"]
    run_dir = "/run/skywatch"
    if os.path.isdir(run_dir) and os.access(run_dir, os.W_OK):
        return os.path.join(run_dir, "exposure_state.json")
    return "/tmp/skywatch_exposure_state.json"


class ImageProcessor:
    """In-process skycam image post-processor (eliminates per-frame Python subprocess overhead)."""

    def __init__(
        self,
        cfg: Any,
        net_client: Optional[NetClient] = None,
        offline_queue: Optional[OfflineQueue] = None,
        state_path: Optional[str] = None,
        hostname: Optional[str] = None,
    ):
        self.config = cfg
        self.hostname = hostname or getattr(cfg, "identity", None) or socket.gethostname()
        self.net_client = net_client
        self.offline_queue = offline_queue
        self.state_path = state_path or default_exposure_state_path(cfg)
        self._balance_cache: Optional[np.ndarray] = None
        self._night_master_cache: Optional[np.ndarray] = None
        self._night_master_key: Optional[Tuple[str, float, Tuple[int, int]]] = None
        self._suggested_texp: float = self._load_initial_texp()

    def _load_initial_texp(self) -> float:
        if os.path.isfile(self.state_path):
            try:
                with open(self.state_path, "rt", encoding="utf-8") as fh:
                    data = json.load(fh)
                val = float(data.get("suggestedTexp", 0))
                if MIN_EXPOSURE_SECONDS <= val <= MAX_EXPOSURE_SECONDS:
                    return val
            except Exception as exc:
                logger.warning("Could not read exposure state %s: %s", self.state_path, exc)
        cam_cfg = getattr(self.config, "camera", {}) or {}
        try:
            val = float(cam_cfg.get("suggestedTexp", 1.0))
            return max(MIN_EXPOSURE_SECONDS, min(MAX_EXPOSURE_SECONDS, val))
        except (TypeError, ValueError):
            return 1.0

    def get_suggested_texp(self) -> float:
        return self._suggested_texp

    def set_suggested_texp(self, value: float) -> None:
        clamped = round(max(MIN_EXPOSURE_SECONDS, min(MAX_EXPOSURE_SECONDS, float(value))), 4)
        self._suggested_texp = clamped
        if isinstance(getattr(self.config, "camera", None), dict):
            self.config.camera["suggestedTexp"] = clamped
        try:
            atomic_write_json(self.state_path, {"suggestedTexp": clamped})
        except OSError as exc:
            logger.warning("Failed to persist exposure state to %s: %s", self.state_path, exc)

    def _apply_deflat(self, image: PIL.Image.Image) -> PIL.Image.Image:
        proc_cfg = getattr(self.config, "processor", {}) or {}
        if not proc_cfg.get("enableDeflat", False):
            return image.copy()

        balance_cfg = proc_cfg.get("balance", {})
        if not all(k in balance_cfg and os.path.isfile(balance_cfg[k]) for k in ("r", "g", "b")):
            logger.warning("Deflat enabled but balance .npy files missing; skipping deflat")
            return image.copy()

        rgb_arr = np.asarray(image.convert("RGB"), dtype=np.float32)
        h, w, _ = rgb_arr.shape
        if self._balance_cache is None or self._balance_cache.shape != (h, w, 3):
            br = np.load(balance_cfg["r"]).reshape((h, w)).astype(np.float32)
            bg = np.load(balance_cfg["g"]).reshape((h, w)).astype(np.float32)
            bb = np.load(balance_cfg["b"]).reshape((h, w)).astype(np.float32)
            stacked = np.stack([br, bg, bb], axis=-1)
            stacked[stacked == 0] = 1.0
            self._balance_cache = stacked

        corrected = np.clip(np.rint(rgb_arr / self._balance_cache), 0, 255).astype(np.uint8)
        return PIL.Image.fromarray(corrected, mode="RGB")

    def _build_optimised_night_image(
        self,
        resized_image: PIL.Image.Image,
        image_data: Any,
        resized_short_image: Optional[PIL.Image.Image] = None,
    ) -> Tuple[Optional[PIL.Image.Image], Optional[Dict[str, Any]]]:
        """Generate an optional star-optimised night image if sky conditions pass quality gating."""
        proc_cfg = getattr(self.config, "processor", {}) or {}
        nd_cfg = proc_cfg.get("nightDeflat") or {}
        if not nd_cfg.get("enabled", False):
            return None, None
        if getattr(image_data, "mode", "day") != "night":
            return None, None

        ephem_data = getattr(image_data, "ephemeris", {}) or {}
        sun_alt = ephem_data.get("sunElevation")
        max_sun_alt = float(nd_cfg.get("maxSunElevation", -12.0))
        if sun_alt is not None and float(sun_alt) > max_sun_alt:
            return None, None

        start_alt = float(nd_cfg.get("blendStartSunAlt", -10.0))
        full_alt = float(nd_cfg.get("blendFullSunAlt", -14.0))
        blend = nightdeflat_mod.compute_twilight_blend(sun_alt, start_alt=start_alt, full_alt=full_alt)
        if blend <= 0.0:
            return None, None

        master_file = nd_cfg.get("masterFile")
        if not master_file or not os.path.isfile(master_file):
            logger.warning("nightDeflat enabled but masterFile missing (%s); skipping", master_file)
            return None, None

        try:
            mtime = os.path.getmtime(master_file)
            cache_key = (master_file, mtime, resized_image.size)
            if self._night_master_cache is None or self._night_master_key != cache_key:
                self._night_master_cache = nightdeflat_mod.load_master_sky(master_file, target_size=resized_image.size)
                self._night_master_key = cache_key
                logger.info(
                    "Loaded nightDeflat master flat %s (%dx%d)",
                    master_file,
                    resized_image.width,
                    resized_image.height,
                )

            t0 = time.monotonic()
            src_arr = np.asarray(resized_image.convert("RGB"), dtype=np.uint8)
            short_arr = (
                np.asarray(resized_short_image.convert("RGB"), dtype=np.uint8)
                if resized_short_image is not None
                else None
            )
            deflatted_arr = nightdeflat_mod.night_deflat_array(
                src_arr,
                self._night_master_cache,
                cfg=nd_cfg,
                short_arr_u8=short_arr,
            )
            quality = nightdeflat_mod.assess_night_deflat_quality(
                deflatted_arr,
                cfg=nd_cfg,
                ephemeris=ephem_data,
            )
            quality["moonShortMerged"] = bool(short_arr is not None)
            elapsed_ms = (time.monotonic() - t0) * 1000.0

            if not quality["ok"]:
                logger.info(
                    "Skipping optimised image (dark=%.1f%%, med=%.1f, stars=%d/%d) in %.0fms",
                    quality["darkFraction"] * 100.0,
                    quality["medianLuma"],
                    quality["sharpStars"],
                    quality["requiredStars"],
                    elapsed_ms,
                )
                return None, quality

            if blend < 1.0:
                w = np.float32(blend)
                mixed = np.clip(
                    np.rint(src_arr.astype(np.float32) * (np.float32(1.0) - w) + deflatted_arr.astype(np.float32) * w),
                    0,
                    255,
                ).astype(np.uint8)
                out_img = PIL.Image.fromarray(mixed, mode="RGB")
            else:
                out_img = PIL.Image.fromarray(deflatted_arr, mode="RGB")

            logger.info(
                "Generated optimised night image (sun=%.1f deg, blend=%.2f, dark=%.1f%%, med=%.1f, stars=%d/%d) in %.0fms",
                float(sun_alt) if sun_alt is not None else -90.0,
                blend,
                quality["darkFraction"] * 100.0,
                quality["medianLuma"],
                quality["sharpStars"],
                quality["requiredStars"],
                elapsed_ms,
            )
            return out_img, quality
        except Exception as exc:
            logger.warning("nightDeflat failed; skipping optimised image: %s", exc)
            return None, None

    def _finalize_and_save_web_image(
        self,
        resized_image: PIL.Image.Image,
        transforms: Dict[str, Any],
        image_data: Any,
        dest_filename: str,
        update_metadata: bool = False,
    ) -> None:
        out_img = resized_image
        if "rotate" in transforms:
            out_img = out_img.rotate(transforms["rotate"])

        if getattr(self.config, "bandwidthlimited", 0) == 1 and out_img.width > 1014:
            scale = 1014.0 / out_img.width
            out_img = out_img.resize(
                (1014, max(1, int(out_img.height * scale))),
                PIL.Image.Resampling.LANCZOS,
            )
            if update_metadata:
                image_data.setProperty("resized", True)
                image_data.setProperty("width", out_img.width)
                image_data.setProperty("height", out_img.height)
                image_data.save()

        out_img = render_text(out_img, image_data)
        tmp_filename = f"{dest_filename}.tmp"
        if dest_filename.lower().endswith(".png"):
            out_img.save(tmp_filename, format="PNG")
        else:
            out_img.save(tmp_filename, format="JPEG", quality=88, optimize=True)
        os.replace(tmp_filename, dest_filename)

    def _resolve_upload_urls(self) -> Tuple[str, str]:
        proc_cfg = getattr(self.config, "processor", {}) or {}
        cam_cfg = getattr(self.config, "camera", {}) or {}
        upload_url = proc_cfg.get("cameraUploadURL") or cam_cfg.get("cameraUploadURL") or "http://localhost:8080/pictureupload"
        if str(cam_cfg.get("local", "false")).lower() == "true" and cam_cfg.get("localURL"):
            upload_url = cam_cfg["localURL"]
        meta_url = upload_url[: upload_url.rfind("/")] + "/imagedata"
        return upload_url, meta_url

    def drain_queued_images(self) -> None:
        if self.offline_queue is None or self.net_client is None:
            return
        pending = self.offline_queue.peek_images(limit=5)
        for item in pending:
            row_id = item["id"]
            web_file = item["web_filename"]
            if not item["image_uploaded"]:
                if not os.path.isfile(web_file):
                    logger.warning("Dropping queued image with missing file: %s", web_file)
                    self.offline_queue.delete_image_id(row_id)
                    continue
                if not self.net_client.upload_image(web_file, item["upload_url"]):
                    break
                self.offline_queue.mark_image_uploaded(row_id)

            if self.net_client.post_json(item["meta_url"], item["meta_payload"]):
                self.offline_queue.delete_image_id(row_id)
            else:
                break

    def process(self, raw_filename: str, test_mode: bool = False) -> Dict[str, Any]:
        cam_cfg = getattr(self.config, "camera", {}) or {}
        proc_cfg = getattr(self.config, "processor", {}) or {}

        json_dir = cam_cfg.get("JSONpath", os.path.dirname(raw_filename))
        base_stem = os.path.splitext(os.path.basename(raw_filename))[0]
        json_filename = os.path.join(json_dir, f"{base_stem}.json")

        image_data = imagedata_mod.imagedata(debug=False)
        image_data.setFilename(json_filename)
        image_data.load()

        with PIL.Image.open(raw_filename) as opened:
            image = opened.copy()

        ext = os.path.splitext(getattr(image_data, "filename", raw_filename))[1].lower()
        if not hasattr(image_data, "encoding"):
            encoding = "png" if ext == ".png" else "jpg"
            image_data.setProperty("encoding", encoding)
        else:
            encoding = image_data.encoding

        try:
            exp_time = float(image_data.exposure)
        except (AttributeError, TypeError, ValueError):
            exp_time = -1.0

        if exp_time == -1.0 and encoding == "jpg":
            exif_exp = extract_exif_exposure(image)
            if exif_exp is not None:
                exp_time = exif_exp

        width, height = image.size
        image_data.setProperty("width", width)
        image_data.setProperty("height", height)
        if getattr(image_data, "mode", "day") == "night":
            image_data.setProperty("exposure", round(exp_time, 2))
        else:
            image_data.setProperty("exposure", exp_time)
        image_data.save()

        retake_now = False
        if getattr(image_data, "mode", "day") == "night":
            ephem_meta = getattr(image_data, "ephemeris", {}) or {}
            moon_el = float(ephem_meta.get("moonElevation", -90.0))
            median_val, mean_val, min_val, max_val = compute_sky_exposure_median(image, moon_elevation=moon_el)
            logger.info(
                "Night stats: median=%.1f mean=%.1f min=%d max=%d (moon=%.1f deg)",
                median_val,
                mean_val,
                min_val,
                max_val,
                moon_el,
            )
            new_exp, retake_now = compute_night_exposure(exp_time, median_val)
            self.set_suggested_texp(new_exp)
            logger.info("Updated suggestedTexp: %.4fs -> %.4fs (retake=%s)", exp_time, new_exp, retake_now)

        if retake_now:
            return {"retake": True, "suggestedTexp": self._suggested_texp}

        processed = self._apply_deflat(image)

        if proc_cfg.get("enableDeflat", False) and proc_cfg.get("processedpath"):
            os.makedirs(proc_cfg["processedpath"], exist_ok=True)
            processed_filename = os.path.join(proc_cfg["processedpath"], os.path.basename(raw_filename))
            processed.save(processed_filename)

        # Always generate the normal web image first (default web view & overnight timelapse movie).
        # Resize before optional nightDeflat so deflat runs at web resolution in raw sensor orientation.
        resized_base = processed
        transforms = proc_cfg.get("web") or cam_cfg.get("transformations") or {}
        if "resize" in transforms:
            factor = float(transforms["resize"])
            new_size = (max(1, int(resized_base.width * factor)), max(1, int(resized_base.height * factor)))
            resized_base = resized_base.resize(new_size, PIL.Image.Resampling.LANCZOS)

        web_path = proc_cfg.get("webPath", os.path.dirname(raw_filename))
        os.makedirs(web_path, exist_ok=True)
        web_filename = os.path.join(web_path, os.path.basename(raw_filename))
        self._finalize_and_save_web_image(resized_base, transforms, image_data, web_filename, update_metadata=True)

        # Load optional companion short Moon-disk exposure (<stem>_short.<ext>) if captured
        resized_short: Optional[PIL.Image.Image] = None
        raw_dir = os.path.dirname(os.path.abspath(raw_filename))
        stem, raw_ext = os.path.splitext(os.path.basename(raw_filename))
        short_name = getattr(image_data, "shortFilename", None) or f"{stem}_short{raw_ext}"
        short_path = short_name if os.path.isabs(str(short_name)) else os.path.join(raw_dir, str(short_name))
        if os.path.isfile(short_path):
            try:
                with PIL.Image.open(short_path) as opened_short:
                    resized_short = opened_short.copy()
                if resized_short.size != resized_base.size:
                    resized_short = resized_short.resize(resized_base.size, PIL.Image.Resampling.LANCZOS)
            except Exception as exc:
                logger.warning("Failed to load companion short exposure %s: %s", short_path, exc)
                resized_short = None

        # Optionally generate a separate star-optimised variant (<stem>_opt.<ext>) when sky conditions allow
        opt_image, nd_quality = self._build_optimised_night_image(
            resized_base,
            image_data,
            resized_short_image=resized_short,
        )
        if nd_quality is not None:
            image_data.setProperty("nightDeflatQuality", nd_quality)

        opt_filename: Optional[str] = None
        if opt_image is not None:
            stem, raw_ext = os.path.splitext(os.path.basename(raw_filename))
            opt_filename = os.path.join(web_path, f"{stem}_opt{raw_ext}")
            self._finalize_and_save_web_image(opt_image, transforms, image_data, opt_filename, update_metadata=False)
            if test_mode:
                image_data.setProperty("nightDeflat", True)
                image_data.setProperty("optimisedFilename", os.path.basename(opt_filename))
        elif nd_quality is not None:
            image_data.setProperty("nightDeflat", False)
        image_data.save()

        uploaded = False
        opt_uploaded = False
        if not test_mode and self.net_client is not None:
            self.drain_queued_images()
            upload_url, meta_url = self._resolve_upload_urls()

            img_ok = self.net_client.upload_image(web_filename, upload_url)
            if img_ok and opt_filename is not None:
                opt_uploaded = self.net_client.upload_image(opt_filename, upload_url)
                if opt_uploaded:
                    image_data.setProperty("nightDeflat", True)
                    image_data.setProperty("optimisedFilename", os.path.basename(opt_filename))
                    image_data.save()
                else:
                    logger.warning("Failed to upload optimised image %s; publishing normal frame only", opt_filename)

            tmstp = str(image_data._json.get("timestamp", ""))
            if len(tmstp) >= 15 and "_" in tmstp:
                reformatted_ts = f"{tmstp[0:4]}-{tmstp[4:6]}-{tmstp[6:8]} {tmstp[9:11]}:{tmstp[11:13]}:{tmstp[13:15]}"
            else:
                reformatted_ts = tmstp

            meta_payload = {
                "timestamp": reformatted_ts,
                "hostname": self.hostname,
                "filename": os.path.basename(web_filename),
                "json": image_data._json,
            }

            meta_ok = False
            if img_ok:
                meta_ok = self.net_client.post_json(meta_url, meta_payload)
            if img_ok and meta_ok:
                uploaded = True
            elif self.offline_queue is not None:
                logger.warning("Queuing failed image/metadata upload for later retry: %s", web_filename)
                self.offline_queue.enqueue_image(
                    web_filename=web_filename,
                    upload_url=upload_url,
                    meta_url=meta_url,
                    meta_payload=meta_payload,
                    image_uploaded=img_ok,
                )

        return {
            "retake": False,
            "webFilename": web_filename,
            "optimisedFilename": opt_filename,
            "uploaded": uploaded,
            "optimisedUploaded": opt_uploaded,
            "suggestedTexp": self._suggested_texp,
        }


def find_latest_image(camera_path: str) -> str:
    candidates = []
    for ext in ("jpg", "jpeg", "png"):
        for path in glob.glob(os.path.join(camera_path, f"*.{ext}")):
            stem = os.path.splitext(os.path.basename(path))[0]
            if stem.endswith("_short"):
                continue
            candidates.append((os.path.getmtime(path), path))
    if not candidates:
        raise FileNotFoundError(f"No image files found in {camera_path}")
    candidates.sort(key=lambda item: item[0])
    return candidates[-1][1]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Performs post processing of skycam images.")
    parser.add_argument("-f", "--filename", type=str, default="latest", help="Filename to process or 'latest'.")
    parser.add_argument("-c", "--config", type=str, required=True, help="Config file.")
    parser.add_argument("--debug", action="store_true", default=False, help="Enable debug logging.")
    parser.add_argument("--test", action="store_true", default=False, help="Test mode (do not upload).")
    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    cfg = config_mod.config(filename=args.config, debug=args.debug)
    cfg.load()
    target_file = find_latest_image(cfg.camera["outputpath"]) if args.filename == "latest" else args.filename

    token = load_api_token(cfg._json)
    client = NetClient(token=token)
    queue = OfflineQueue(default_queue_db_path(cfg._json))
    try:
        processor = ImageProcessor(cfg, net_client=client, offline_queue=queue)
        result = processor.process(target_file, test_mode=args.test)
        if result.get("retake"):
            print("retake requested", flush=True)
            sys.exit(1)
    finally:
        client.close()
