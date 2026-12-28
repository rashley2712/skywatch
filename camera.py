#!/usr/bin/env python3
import argparse
import datetime
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

import config as config_mod
import ephemeris as ephemeris_mod
import imagedata as imagedata_mod
import nightdeflat as nightdeflat_mod
import PIL.Image
from netclient import NetClient, OfflineQueue, default_queue_db_path, load_api_token
from postprocess import ImageProcessor, compute_night_exposure, compute_sky_exposure_median

logger = logging.getLogger("skywatch.camera")

ACT_LED_PATH = "/sys/class/leds/ACT/brightness"
MAX_RETAKES_PER_CYCLE = 4
DEFAULT_FAN_PAUSE_MIN_EXPOSURE_SEC = 0.5
DEFAULT_FAN_PAUSE_SETTLE_SEC = 2.0


def switch_act_led(state):
    """Toggle the Pi ACT LED via sysfs (uses udev permissions; fails silently if unavailable)."""
    value = "255\n" if state else "0\n"
    try:
        if os.path.exists(ACT_LED_PATH):
            with open(ACT_LED_PATH, "wt", encoding="utf-8") as fh:
                fh.write(value)
    except OSError as exc:
        logger.debug("ACT LED sysfs write skipped (%s): %s", ACT_LED_PATH, exc)


def resolve_camera_binary(cfg_camera):
    """Support both rpicam-still (Debian 13) and libcamera-still (older Raspberry Pi OS)."""
    configured_prefix = cfg_camera.get("util-prefix")
    candidates = []
    if configured_prefix:
        candidates.append(f"{configured_prefix}-still")
    candidates.extend(["rpicam-still", "libcamera-still"])

    for binary in candidates:
        resolved = shutil.which(binary)
        if resolved:
            return resolved
    return f"{configured_prefix or 'rpicam'}-still"


class camera:
    def __init__(self, cfg, installPath, configFile, net_client=None, offline_queue=None, processor=None, fans=None):
        self.status = "init"
        cam_cfg = cfg.camera
        self.width = int(cam_cfg.get("width", 0))
        self.height = int(cam_cfg.get("height", 0))
        self.logData = {}
        self.monitorCadence = float(cam_cfg["cadence"])
        self.outputpath = cam_cfg["outputpath"]
        self.name = cam_cfg.get("name", "camera")
        self.installPath = installPath
        self.configFile = configFile
        self.hostname = getattr(cfg, "identity", socket.gethostname())
        self.config = cfg
        self.max_retakes = max(0, int(cam_cfg.get("maxRetakes", MAX_RETAKES_PER_CYCLE)))
        self.fans = list(fans) if fans else []
        self.fan_pause_min_exposure_sec = max(
            0.0, float(cam_cfg.get("fanPauseMinExposureSec", DEFAULT_FAN_PAUSE_MIN_EXPOSURE_SEC))
        )
        self.fan_pause_settle_sec = max(
            0.0, float(cam_cfg.get("fanPauseSettleSec", DEFAULT_FAN_PAUSE_SETTLE_SEC))
        )
        self.savedFilename = ""
        self.mode = "day"
        self.ephemeris = None
        self._stop_event = threading.Event()
        self.monitorThread = None

        self.processor = (
            processor
            if processor is not None
            else ImageProcessor(
                cfg,
                net_client=net_client,
                offline_queue=offline_queue,
                hostname=self.hostname,
            )
        )
        self.status = "idle"

    def setHostname(self, hostname):
        self.hostname = hostname
        self.processor.hostname = hostname

    def attachEphem(self, ephem):
        self.ephemeris = ephem

    def attachFan(self, fan_obj):
        if fan_obj is not None and fan_obj not in self.fans:
            self.fans.append(fan_obj)

    def _is_long_exposure(self):
        return self.mode == "night" and float(self.logData.get("exposure", -1)) >= self.fan_pause_min_exposure_sec

    def _pause_fans_for_exposure(self):
        exposure = float(self.logData.get("exposure", 0.0))
        paused_fans = []
        any_was_running = False
        for fan_obj in self.fans:
            try:
                was_running = bool(fan_obj.pause(reason=f"{exposure:.2f}s exposure"))
                paused_fans.append(fan_obj)
                if was_running:
                    any_was_running = True
            except Exception as exc:
                logger.warning("Failed to pause fan '%s': %s", getattr(fan_obj, "name", fan_obj), exc)
        if any_was_running and self.fan_pause_settle_sec > 0:
            logger.info("Waiting %.1fs for paused fan(s) to spin down before exposure", self.fan_pause_settle_sec)
            if self._stop_event.wait(self.fan_pause_settle_sec):
                return paused_fans, True
        return paused_fans, False

    def _resume_fans_after_exposure(self, paused_fans):
        for fan_obj in paused_fans:
            try:
                fan_obj.resume(reason="exposure complete")
            except Exception as exc:
                logger.warning("Failed to resume fan '%s': %s", getattr(fan_obj, "name", fan_obj), exc)

    def _build_camera_command(self, sun_moon, filename):
        cam_cfg = self.config.camera
        binary = resolve_camera_binary(cam_cfg)
        cmd = [binary, "-o", filename]

        if sun_moon.get("night"):
            self.mode = "night"
            texp = self.processor.get_suggested_texp()
            night_params = cam_cfg.get("nightparameters", {})
            gain = float(night_params.get("gain", 4.0))
            awbgains = str(night_params.get("awbgains", "1,1"))
            cam_type = str(cam_cfg.get("type", "")).lower()
            default_lens_pos = None if "imx477" in cam_type else "6.0"
            raw_lens_pos = night_params.get("lens_position", default_lens_pos)

            cmd.extend(
                [
                    "--shutter",
                    str(int(texp * 1_000_000)),
                    "--gain",
                    f"{gain:.2f}",
                    "--awbgains",
                    awbgains,
                    "--immediate",
                ]
            )
            if raw_lens_pos is not None and str(raw_lens_pos).strip() != "":
                cmd.extend(
                    [
                        "--autofocus-mode",
                        "manual",
                        "--lens-position",
                        str(raw_lens_pos),
                    ]
                )
            self.logData["exposure"] = texp
            timeout_sec = max(60.0, texp + 60.0)
        else:
            self.mode = "day"
            self.logData["exposure"] = -1
            day_params = cam_cfg.get("dayparameters", {})
            if "awbgains" in day_params:
                cmd.extend(["--awbgains", str(day_params["awbgains"])])
            timeout_sec = 60.0

        cmd.append("--nopreview")
        if self.width > 0 and self.height > 0:
            cmd.extend(["--width", str(self.width), "--height", str(self.height)])

        return cmd, timeout_sec

    def _build_short_moon_command(self, short_texp, filename):
        cam_cfg = self.config.camera
        proc_cfg = getattr(self.config, "processor", {}) or {}
        nd_cfg = proc_cfg.get("nightDeflat") or {}
        binary = resolve_camera_binary(cam_cfg)
        night_params = cam_cfg.get("nightparameters", {})
        short_gain = float(nd_cfg.get("shortGain", 1.0))
        awbgains = str(night_params.get("awbgains", "1,1"))
        cam_type = str(cam_cfg.get("type", "")).lower()
        default_lens_pos = None if "imx477" in cam_type else "6.0"
        raw_lens_pos = night_params.get("lens_position", default_lens_pos)

        cmd = [
            binary,
            "-o",
            filename,
            "--shutter",
            str(max(100, int(round(float(short_texp) * 1_000_000)))),
            "--gain",
            f"{short_gain:.2f}",
            "--awbgains",
            awbgains,
            "--immediate",
        ]
        if raw_lens_pos is not None and str(raw_lens_pos).strip() != "":
            cmd.extend(["--autofocus-mode", "manual", "--lens-position", str(raw_lens_pos)])
        cmd.append("--nopreview")
        if self.width > 0 and self.height > 0:
            cmd.extend(["--width", str(self.width), "--height", str(self.height)])
        return cmd, 30.0

    def _will_long_frame_retake(self, raw_filename, sun_moon):
        try:
            with PIL.Image.open(raw_filename) as im:
                moon_el = float((sun_moon or {}).get("moonElevation", -90.0))
                med, _, _, _ = compute_sky_exposure_median(im, moon_elevation=moon_el)
            _, retake = compute_night_exposure(float(self.logData.get("exposure", 1.0)), med)
            return bool(retake)
        except Exception:
            return False

    def _is_short_moon_clipped(self, short_filename):
        try:
            with PIL.Image.open(short_filename) as im:
                thumb = im.convert("L")
                thumb.thumbnail((576, 324))
                w, h = thumb.size
                crop = thumb.crop((int(w * 0.1), int(h * 0.1), int(w * 0.9), int(h * 0.9)))
                hist = crop.histogram()
                clipped_px = sum(hist[248:256])
                return clipped_px >= 6
        except Exception:
            return False

    def takeShortMoonImage(self, sun_moon, long_filename):
        proc_cfg = getattr(self.config, "processor", {}) or {}
        nd_cfg = proc_cfg.get("nightDeflat") or {}
        short_texp = nightdeflat_mod.compute_moon_short_exposure(sun_moon, cfg=nd_cfg)
        if short_texp is None:
            return None
        if self._will_long_frame_retake(long_filename, sun_moon):
            return None

        stem, ext = os.path.splitext(long_filename)
        short_filename = f"{stem}_short{ext}"
        min_sec = float(nd_cfg.get("shortMinExposureSec", 0.0002))

        for attempt in range(2):
            cmd, timeout_sec = self._build_short_moon_command(short_texp, short_filename)
            switch_act_led(False)
            try:
                logger.info(
                    "Capturing short Moon frame %s (%.3fms): %s",
                    os.path.basename(short_filename),
                    short_texp * 1000.0,
                    " ".join(cmd),
                )
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
                if result.returncode != 0 or not os.path.isfile(short_filename) or os.path.getsize(short_filename) == 0:
                    logger.warning(
                        "Short Moon capture failed (rc=%d): %s",
                        result.returncode,
                        (result.stderr or result.stdout or "").strip()[:300],
                    )
                    return None
            except (subprocess.TimeoutExpired, OSError) as exc:
                logger.warning("Short Moon capture error: %s", exc)
                return None
            finally:
                switch_act_led(True)

            if attempt == 0 and short_texp > min_sec * 1.5 and self._is_short_moon_clipped(short_filename):
                short_texp = round(max(min_sec, short_texp * 0.28), 6)
                logger.info("Short Moon peak clipped; retrying once at %.3fms", short_texp * 1000.0)
                continue
            break

        self.logData["shortFilename"] = os.path.basename(short_filename)
        self.logData["shortExposure"] = round(float(short_texp), 6)
        return short_filename

    def takeImage(self, sun_moon, filename="default"):
        now = datetime.datetime.now(datetime.timezone.utc)
        time_string = now.strftime("%Y%m%d_%H%M%S")
        self.logData["timestamp"] = time_string
        self.logData.pop("shortFilename", None)
        self.logData.pop("shortExposure", None)

        os.makedirs(self.outputpath, exist_ok=True)
        if filename == "default":
            filename = os.path.join(self.outputpath, f"{self.hostname}_{time_string}.jpg")

        self.savedFilename = filename
        self.status = "exposing"
        cmd, timeout_sec = self._build_camera_command(sun_moon, filename)

        paused_fans = []
        led_switched_off = False
        try:
            if self.fans and self._is_long_exposure():
                paused_fans, interrupted = self._pause_fans_for_exposure()
                if interrupted:
                    logger.info("Camera capture aborted during fan spin-down wait")
                    return False
            switch_act_led(False)
            led_switched_off = True
            logger.info("Capturing %s (%s mode): %s", os.path.basename(filename), self.mode, " ".join(cmd))
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
            if result.returncode != 0:
                logger.error(
                    "Camera capture failed (rc=%d): %s",
                    result.returncode,
                    (result.stderr or result.stdout).strip()[:500],
                )
                return False
            if not os.path.isfile(filename) or os.path.getsize(filename) == 0:
                logger.error("Camera capture exited 0 but output file is missing/empty: %s", filename)
                return False
            self.logData["mostrecent"] = filename
            logger.info("Captured frame: %s", filename)
            return True
        except subprocess.TimeoutExpired:
            logger.error("Camera capture timed out after %.1fs", timeout_sec)
            return False
        except OSError as exc:
            logger.error("Camera capture OS error: %s", exc)
            return False
        finally:
            if led_switched_off:
                switch_act_led(True)
            if paused_fans:
                self._resume_fans_after_exposure(paused_fans)
            self.status = "idle"

    def writeMetadata(self):
        json_dir = self.config.camera.get("JSONpath", self.outputpath)
        os.makedirs(json_dir, exist_ok=True)
        base_name = os.path.splitext(os.path.basename(self.savedFilename))[0] + ".json"
        json_filename = os.path.join(json_dir, base_name)

        image_data = imagedata_mod.imagedata()
        image_data.setFilename(json_filename)
        image_data.setProperty("timestamp", self.logData["timestamp"])
        image_data.setProperty("filename", os.path.basename(self.logData["mostrecent"]))
        image_data.setProperty("ephemeris", self.logData.get("ephemeris", {}))
        image_data.setProperty("exposure", self.logData["exposure"])
        image_data.setProperty("mode", self.mode)
        if self.logData.get("shortFilename"):
            image_data.setProperty("shortFilename", self.logData["shortFilename"])
            image_data.setProperty("shortExposure", self.logData.get("shortExposure"))
        image_data.save()
        return json_filename

    def run_cycle(self):
        for attempt in range(self.max_retakes + 1):
            if self._stop_event.is_set():
                return
            sun_moon = self.ephemeris.getSunMoon() if self.ephemeris else {"night": False}
            self.logData["ephemeris"] = sun_moon

            captured = self.takeImage(sun_moon)
            if not captured:
                return

            if self.mode == "night":
                self.takeShortMoonImage(sun_moon, self.logData["mostrecent"])

            self.writeMetadata()
            result = self.processor.process(self.logData["mostrecent"])
            if result.get("retake") and attempt < self.max_retakes:
                logger.info("Retake requested (%d/%d); retrying shortly", attempt + 1, self.max_retakes)
                if self._stop_event.wait(2.0):
                    return
                continue
            return

    def _run_loop(self):
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                self.run_cycle()
            except Exception as exc:
                logger.exception("Camera cycle error: %s", exc)
            elapsed = time.monotonic() - started
            sleep_for = max(1.0, self.monitorCadence - elapsed)
            logger.info("Camera cycle took %.1fs; sleeping %.1fs", elapsed, sleep_for)
            self._stop_event.wait(sleep_for)

    def startMonitor(self):
        self._stop_event.clear()
        self.monitorThread = threading.Thread(name="camera-monitor", target=self._run_loop, daemon=True)
        self.monitorThread.start()

    def stopMonitor(self):
        logger.info("Stopping %s monitor.", self.name)
        self._stop_event.set()
        if self.monitorThread is not None and self.monitorThread.is_alive():
            self.monitorThread.join(timeout=10)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Standalone skyWATCH camera driver.")
    parser.add_argument("-c", "--config", type=str, required=True, help="Configuration file.")
    parser.add_argument("--once", action="store_true", default=False, help="Capture and process a single frame.")
    args = parser.parse_args()

    cfg = config_mod.config(args.config)
    cfg.load()
    cfg.identity = socket.gethostname()

    client = NetClient(token=load_api_token(cfg._json))
    queue = OfflineQueue(default_queue_db_path(cfg._json))
    cam = camera(cfg, cfg.installPath, args.config, net_client=client, offline_queue=queue)
    if hasattr(cfg, "ephemeris"):
        cam.attachEphem(ephemeris_mod.ephemeris(cfg.ephemeris))

    def _handle_stop(sig, frame):
        cam.stopMonitor()
        client.close()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    if args.once:
        cam.run_cycle()
        client.close()
    else:
        cam.startMonitor()
        while True:
            time.sleep(60)
