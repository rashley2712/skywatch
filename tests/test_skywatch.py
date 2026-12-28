import datetime
import json
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import PIL.Image

CLIENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if CLIENT_DIR not in sys.path:
    sys.path.insert(0, CLIENT_DIR)

import camera
import config as config_mod
import ephemeris
import fans
import fileCleanup
import imagedata
import loggers
import meteosensors
import netclient
import postprocess
import sendDiagnostics
import service


class FakePin:
    def __init__(self):
        self.writes = []
        self.closed = False

    def write(self, high):
        self.writes.append(bool(high))

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, responses):
        self.headers = {}
        self.calls = []
        self._responses = list(responses)
        self.closed = False

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs, dict(self.headers)))
        if not self._responses:
            raise RuntimeError("No mock response queued")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def make_mock_response(status_code=200, json_body=None, text_body=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text_body if text_body else (json.dumps(json_body) if json_body is not None else "")
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("No JSON")
    return resp


class TestSkywatchClient(unittest.TestCase):
    def test_all_cfg_files_are_valid_json(self):
        for fname in os.listdir(CLIENT_DIR):
            if fname.endswith(".cfg"):
                with open(os.path.join(CLIENT_DIR, fname), "rt", encoding="utf-8") as fh:
                    data = json.load(fh)
                self.assertIsInstance(data, dict, f"{fname} must decode to dict")

    def test_ephemeris_uses_exact_degrees_and_utc(self):
        cfg = {
            "location": "madrid",
            "locationFile": os.path.join(CLIENT_DIR, "locations.json"),
        }
        ephem_calc = ephemeris.ephemeris(cfg)
        noon_utc = datetime.datetime(2026, 6, 21, 12, 15, 0, tzinfo=datetime.timezone.utc)
        res = ephem_calc.getSunMoon(now=noon_utc)
        self.assertFalse(res["night"])
        self.assertGreater(res["sunElevation"], 70.0)

        with self.assertRaises(ValueError):
            ephemeris.ephemeris({"location": "does_not_exist", "locationFile": cfg["locationFile"]})

    def test_mlx90614_word_decoding_pec_and_error_bit(self):
        # 25.0 C -> (25.0 + 273.15) / 0.02 = 14907.5 -> 14908 = 0x3A3C
        raw = 0x3A3C
        low = raw & 0xFF
        high = (raw >> 8) & 0xFF
        pec = meteosensors.compute_crc8_pec([0x5A << 1, 0x07, (0x5A << 1) | 1, low, high])

        temp = meteosensors.decode_mlx90614_word(low, high, pec, address=0x5A, register=0x07)
        self.assertAlmostEqual(temp, 25.0, places=1)

        # Bad PEC rejected
        with self.assertRaises(ValueError):
            meteosensors.decode_mlx90614_word(low, high, pec ^ 0xFF, address=0x5A, register=0x07)

        # Error flag bit 15 rejected
        with self.assertRaises(ValueError):
            meteosensors.decode_mlx90614_word(low, high | 0x80, None, address=0x5A, register=0x07)

    def test_fan_hysteresis_and_sentinel_guard(self):
        pin = FakePin()
        f = fans.fan({"name": "case", "GPIO": 20, "tempstart": 70, "tempstop": 65}, pin_driver=pin)
        f.checkFan(-999)  # invalid sensor reading must NOT trigger GPIO write
        self.assertEqual(pin.writes, [])
        self.assertIsNone(f.fanOn)

        f.checkFan(72.0)
        self.assertEqual(pin.writes, [True])
        self.assertTrue(f.fanOn)

        f.checkFan(67.0)  # inside hysteresis band -> stays on
        self.assertEqual(pin.writes, [True])

        f.checkFan(64.0)
        self.assertEqual(pin.writes, [True, False])
        self.assertFalse(f.fanOn)

        f.flip()
        self.assertEqual(pin.writes, [True, False, True])
        f.cleanup()
        self.assertTrue(pin.closed)

    def test_fan_sustained_humidity_trigger_hysteresis_and_dual_demand(self):
        pin = FakePin()
        f = fans.fan(
            {
                "name": "case",
                "GPIO": 20,
                "tempstart": 70,
                "tempstop": 65,
                "humiditystart": 98,
                "humiditystop": 95,
                "humidityduration": 300,
            },
            pin_driver=pin,
        )

        # Invalid/sentinel humidity readings must be ignored
        f.checkHumidity(-999, now=0)
        f.checkHumidity(150.0, now=10)
        self.assertEqual(pin.writes, [])
        self.assertIsNone(f.fanOn)

        # Normal cool CPU temperature turns fan off initially
        f.checkFan(45.0)
        self.assertEqual(pin.writes, [False])
        self.assertFalse(f.fanOn)

        # Brief spike > 98% for 4 minutes then dip to 97.5% resets sustain timer (fan stays off)
        f.checkHumidity(98.5, now=100)
        f.checkHumidity(99.0, now=340)  # 240s elapsed (< 300s)
        self.assertFalse(f.fanOn)
        f.checkHumidity(97.5, now=380)  # dip resets timer
        self.assertFalse(f.fanOn)

        # Sustained > 98% for >= 300s turns fan ON
        f.checkHumidity(98.5, now=400)
        f.checkHumidity(99.2, now=699)  # 299s -> not yet
        self.assertFalse(f.fanOn)
        f.checkHumidity(99.1, now=700)  # 300s -> trigger!
        self.assertTrue(f.fanOn)
        self.assertEqual(pin.writes, [False, True])

        # Cool CPU poll must NOT override active humidity demand
        f.checkFan(42.0)
        self.assertTrue(f.fanOn)
        self.assertEqual(pin.writes, [False, True])

        # Humidity in hysteresis band [95, 98] keeps fan ON
        f.checkHumidity(96.0, now=760)
        self.assertTrue(f.fanOn)

        # Humidity < 95% turns fan OFF when CPU is cool
        f.checkHumidity(94.5, now=820)
        self.assertFalse(f.fanOn)
        self.assertEqual(pin.writes, [False, True, False])

        # Dual demand: both temp and humidity active -> clearing humidity keeps fan ON until temp drops
        f.checkFan(72.0)
        self.assertTrue(f.fanOn)
        f.checkHumidity(99.0, now=1000)
        f.checkHumidity(99.0, now=1310)
        f.checkHumidity(90.0, now=1370)  # humidity clears, temp still hot
        self.assertTrue(f.fanOn)
        f.checkFan(64.0)  # temp clears -> now fan turns OFF
        self.assertFalse(f.fanOn)

        # Cleanup is idempotent (safe when attached to both temp and humidity sensors)
        f.cleanup()
        f.cleanup()
        self.assertTrue(pin.closed)

    def test_offline_queue_migration_batching_and_netclient_auth(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "queue.db")
            legacy_path = os.path.join(tmpdir, "queue.log")
            with open(legacy_path, "wt", encoding="utf-8") as fh:
                fh.write(json.dumps({"timestamp": "2026-12-08 10:00:00", "hostname": "rehash", "json": {"cpu": {"temperature": 45}}}) + "\n")
                fh.write("{corrupted json line from power loss\n")
                fh.write(json.dumps({"timestamp": "2026-12-08 10:03:00", "hostname": "rehash", "json": {"cpu": {"temperature": 46}}}) + "\n")

            queue = netclient.OfflineQueue(db_path)
            migrated = queue.migrate_legacy_ndjson(legacy_path)
            self.assertEqual(migrated, 2)
            self.assertFalse(os.path.exists(legacy_path))
            self.assertEqual(queue.meteo_count(), 2)

            fake_sess = FakeSession([make_mock_response(200, {"status": "OK"})])
            client = netclient.NetClient(token="my-secret-token", session=fake_sess)
            self.assertEqual(fake_sess.headers.get("Authorization"), "Bearer my-secret-token")

            batch = queue.peek_meteo_batch(limit=50)
            ok = client.post_json("https://skywatch.astrofarm.eu/postmeteo", [p for _, p in batch])
            self.assertTrue(ok)
            # Verify explicit timeout tuple was passed
            _, kwargs, _ = fake_sess.calls[0]
            self.assertIsInstance(kwargs["timeout"], tuple)
            queue.delete_meteo_ids([i for i, _ in batch])
            self.assertEqual(queue.meteo_count(), 0)

    def test_in_process_postprocessor_and_exposure_bounds(self):
        # Test lower/upper bounds on night exposure
        low_exp, low_retake = postprocess.compute_night_exposure(0.001, 250)
        self.assertEqual(low_exp, postprocess.MIN_EXPOSURE_SECONDS)
        self.assertFalse(low_retake)

        high_exp, high_retake = postprocess.compute_night_exposure(80.0, 20)
        self.assertEqual(high_exp, postprocess.MAX_EXPOSURE_SECONDS)
        self.assertFalse(high_retake)

        # Full in-process image processing on synthetic JPEG (verifying .cfg is NOT rewritten!)
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_dir = os.path.join(tmpdir, "raw")
            json_dir = os.path.join(tmpdir, "json")
            web_dir = os.path.join(tmpdir, "web")
            os.makedirs(raw_dir)
            os.makedirs(json_dir)
            os.makedirs(web_dir)

            cfg_path = os.path.join(tmpdir, "rehash.cfg")
            state_path = os.path.join(tmpdir, "exposure_state.json")
            cfg_dict = {
                "installPath": CLIENT_DIR,
                "camera": {
                    "name": "camera",
                    "cadence": 360,
                    "outputpath": raw_dir,
                    "JSONpath": json_dir,
                    "width": 160,
                    "height": 120,
                    "suggestedTexp": 1.0,
                    "local": "false",
                },
                "processor": {
                    "cameraUploadURL": "https://skywatch.astrofarm.eu/pictureupload",
                    "webPath": web_dir,
                    "web": {"rotate": 180, "resize": 0.5},
                },
            }
            with open(cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(cfg_dict, fh)
            cfg_mtime_before = os.path.getmtime(cfg_path)

            raw_img = os.path.join(raw_dir, "rehash_20261208_220000.jpg")
            arr = np.full((120, 160, 3), 110, dtype=np.uint8)  # mid-grey (no retake)
            PIL.Image.fromarray(arr, mode="RGB").save(raw_img, format="JPEG")

            img_meta = imagedata.imagedata()
            img_meta.setFilename(os.path.join(json_dir, "rehash_20261208_220000.json"))
            img_meta.setProperty("timestamp", "20261208_220000")
            img_meta.setProperty("filename", "rehash_20261208_220000.jpg")
            img_meta.setProperty("ephemeris", {"sunElevation": -25.0, "moonElevation": 10.0, "moonIllumination": 40.0})
            img_meta.setProperty("exposure", 1.0)
            img_meta.setProperty("mode", "night")
            img_meta.save()

            cfg_obj = config_mod.config(cfg_path)
            cfg_obj.load()

            fake_sess = FakeSession([
                make_mock_response(200, {"status": "OK"}),  # /pictureupload
                make_mock_response(200, {"status": "OK"}),  # /imagedata
            ])
            client = netclient.NetClient(token="tok-123", session=fake_sess)
            queue = netclient.OfflineQueue(os.path.join(tmpdir, "queue.db"))

            proc = postprocess.ImageProcessor(cfg_obj, net_client=client, offline_queue=queue, state_path=state_path, hostname="rehash")
            result = proc.process(raw_img, test_mode=False)

            self.assertFalse(result["retake"])
            self.assertTrue(result["uploaded"])
            self.assertTrue(os.path.isfile(result["webFilename"]))
            self.assertTrue(os.path.isfile(state_path))
            # Confirm .cfg file on SD card was NOT rewritten
            self.assertEqual(os.path.getmtime(cfg_path), cfg_mtime_before)
            # Confirm RGB histogram has full 256 bins per channel
            with PIL.Image.open(raw_img) as opened:
                r, g, b = postprocess.get_histo_rgb(opened)
                self.assertEqual((len(r), len(g), len(b)), (256, 256, 256))

    def test_file_cleanup_skips_directories_and_deletes_old_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            sub = os.path.join(tmpdir, "subdir")
            os.makedirs(sub)
            old_file = os.path.join(tmpdir, "old.jpg")
            new_file = os.path.join(tmpdir, "new.jpg")
            for p in (old_file, new_file):
                with open(p, "wb") as fh:
                    fh.write(b"data")
            ten_days_ago = time.time() - 10 * 86400
            os.utime(old_file, (ten_days_ago, ten_days_ago))

            deleted = fileCleanup.cleanup_directory(tmpdir, max_age_days=5.0)
            self.assertEqual(deleted, 1)
            self.assertFalse(os.path.exists(old_file))
            self.assertTrue(os.path.exists(new_file))
            self.assertTrue(os.path.isdir(sub))

    def test_camera_capture_failure_does_not_invoke_postprocessor(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "test.cfg")
            cfg_dict = {
                "installPath": CLIENT_DIR,
                "camera": {
                    "name": "camera",
                    "cadence": 60,
                    "outputpath": tmpdir,
                    "JSONpath": tmpdir,
                    "width": 640,
                    "height": 480,
                    "suggestedTexp": 1.0,
                },
                "processor": {"cameraUploadURL": "https://skywatch.astrofarm.eu/pictureupload", "webPath": tmpdir},
            }
            with open(cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(cfg_dict, fh)
            cfg_obj = config_mod.config(cfg_path)
            cfg_obj.load()

            mock_proc = MagicMock()
            mock_proc.get_suggested_texp.return_value = 1.0
            cam = camera.camera(cfg_obj, CLIENT_DIR, cfg_path, processor=mock_proc)

            failed_proc = MagicMock(returncode=1, stderr="No cameras available!", stdout="")
            with patch("camera.subprocess.run", return_value=failed_proc):
                cam.run_cycle()
            mock_proc.process.assert_not_called()

    def test_camera_allows_up_to_four_retakes_per_cycle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "test.cfg")
            cfg_dict = {
                "installPath": CLIENT_DIR,
                "camera": {
                    "name": "camera",
                    "cadence": 60,
                    "outputpath": tmpdir,
                    "JSONpath": tmpdir,
                    "width": 160,
                    "height": 120,
                    "suggestedTexp": 1.0,
                },
                "processor": {"cameraUploadURL": "https://skywatch.astrofarm.eu/pictureupload", "webPath": tmpdir},
            }
            with open(cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(cfg_dict, fh)
            cfg_obj = config_mod.config(cfg_path)
            cfg_obj.load()

            mock_proc = MagicMock()
            mock_proc.get_suggested_texp.return_value = 1.0
            mock_proc.process.return_value = {"retake": True, "suggestedTexp": 2.5}
            cam = camera.camera(cfg_obj, CLIENT_DIR, cfg_path, processor=mock_proc)
            self.assertEqual(cam.max_retakes, 4)

            def fake_take_image(sun_moon, filename="default"):
                path = os.path.join(tmpdir, f"shot_{mock_proc.process.call_count}.jpg")
                with open(path, "wb") as fh:
                    fh.write(b"\xff\xd8\xff\xd9")
                cam.savedFilename = path
                cam.logData["timestamp"] = "20261213_220000"
                cam.logData["exposure"] = 1.0
                cam.logData["mostrecent"] = path
                return True

            with patch.object(cam, "takeImage", side_effect=fake_take_image) as take_mock, \
                 patch.object(cam._stop_event, "wait", return_value=False):
                cam.run_cycle()

            # 1 initial capture + 4 retakes = 5 total attempts
            self.assertEqual(take_mock.call_count, 5)
            self.assertEqual(mock_proc.process.call_count, 5)

    def test_camera_omits_autofocus_flags_on_manual_focus_imx477(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            imx477_cfg_path = os.path.join(tmpdir, "imx477.cfg")
            with open(imx477_cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(
                    {
                        "installPath": CLIENT_DIR,
                        "camera": {
                            "name": "camera",
                            "type": "imx477",
                            "cadence": 360,
                            "outputpath": tmpdir,
                            "width": 2028,
                            "height": 1520,
                            "nightparameters": {"awbgains": "1.8,1.5", "gain": 6},
                        },
                    },
                    fh,
                )
            cfg_477 = config_mod.config(imx477_cfg_path)
            cfg_477.load()
            mock_proc = MagicMock()
            mock_proc.get_suggested_texp.return_value = 2.0
            cam_477 = camera.camera(cfg_477, CLIENT_DIR, imx477_cfg_path, processor=mock_proc)
            cmd_477, _ = cam_477._build_camera_command({"night": True}, "/tmp/out.jpg")
            self.assertNotIn("--autofocus-mode", cmd_477)
            self.assertNotIn("--lens-position", cmd_477)

            # Motorized IMX708 continues receiving manual lens position default
            imx708_cfg_path = os.path.join(tmpdir, "imx708.cfg")
            with open(imx708_cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(
                    {
                        "installPath": CLIENT_DIR,
                        "camera": {
                            "name": "camera",
                            "type": "imx708_wide_noir",
                            "cadence": 360,
                            "outputpath": tmpdir,
                            "width": 2304,
                            "height": 1296,
                        },
                    },
                    fh,
                )
            cfg_708 = config_mod.config(imx708_cfg_path)
            cfg_708.load()
            cam_708 = camera.camera(cfg_708, CLIENT_DIR, imx708_cfg_path, processor=mock_proc)
            cmd_708, _ = cam_708._build_camera_command({"night": True}, "/tmp/out.jpg")
            self.assertIn("--autofocus-mode", cmd_708)
            self.assertIn("--lens-position", cmd_708)

    def test_service_clean_shutdown_stops_all_workers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "svc.cfg")
            log_file = os.path.join(tmpdir, "meteo.log")
            led_file = os.path.join(tmpdir, "status.led")
            cfg_dict = {
                "installPath": CLIENT_DIR,
                "queueDbPath": os.path.join(tmpdir, "queue.db"),
                "fans": [],
                "sensors": [{"type": "CPU", "name": "cpu", "cadence": 60}],
                "meteoLogger": {"cadence": 60, "logFile": log_file},
                "ledFile": led_file,
            }
            with open(cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(cfg_dict, fh)
            cfg_obj = config_mod.config(cfg_path)
            cfg_obj.load()

            log = service.configure_logging(as_service=False, debug=False)
            svc = service.SkywatchService(cfg_obj, cfg_path, log)
            svc.setup()
            svc.start()
            self.assertTrue(svc.check_health())
            self.assertTrue(os.path.isfile(led_file))
            svc.stop()
            with open(led_file, "rt", encoding="utf-8") as fh:
                self.assertEqual(fh.read().strip(), "off")

    def test_systemd_journal_handler_supports_debian13_journalhandler(self):
        import logging
        import types
        import ledStatus

        class DummyJournalHandler(logging.Handler):
            def emit(self, record):
                pass

        fake_journal = types.SimpleNamespace(JournalHandler=DummyJournalHandler)
        fake_systemd = types.SimpleNamespace(journal=fake_journal)
        with patch.dict(sys.modules, {"systemd": fake_systemd, "systemd.journal": fake_journal}):
            svc_log = service.configure_logging(as_service=True, debug=False)
            self.assertTrue(any(isinstance(h, DummyJournalHandler) for h in svc_log.handlers))
            led_log = ledStatus.setup_logger(as_service=True)
            self.assertTrue(any(isinstance(h, DummyJournalHandler) for h in led_log.handlers))

    def test_night_deflat_pipeline_blends_twilight_and_uploads_optimized_web_image(self):
        import nightdeflat

        self.assertEqual(nightdeflat.compute_twilight_blend(-5.0), 0.0)
        self.assertEqual(nightdeflat.compute_twilight_blend(-10.0), 0.0)
        self.assertAlmostEqual(nightdeflat.compute_twilight_blend(-12.0), 0.5, places=3)
        self.assertEqual(nightdeflat.compute_twilight_blend(-14.0), 1.0)
        self.assertEqual(nightdeflat.compute_twilight_blend(-35.0), 1.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            h, w = 180, 320
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
            sky_r = 45.0 + 18.0 * (xx / w)
            sky_g = 140.0 + 25.0 * (yy / h)
            sky_b = 180.0 + 20.0 * (xx / w)
            master_u8 = np.clip(np.stack([sky_r, sky_g, sky_b], axis=-1), 0, 255).astype(np.uint8)
            master_lin = nightdeflat.srgb_to_linear_lut(master_u8)

            frame_u8 = master_u8.copy()
            # Place compact stars inside the interior (15%..85% = y:27..153, x:48..272)
            for sy, sx in [
                (40, 60), (55, 90), (70, 110), (85, 140), (100, 170),
                (115, 200), (60, 220), (125, 130), (95, 240), (50, 160),
            ]:
                frame_u8[sy - 1 : sy + 2, sx - 1 : sx + 2] = 250

            master_path = os.path.join(tmpdir, "master_sky_night.npz")
            nightdeflat.save_compact_master_sky(master_lin, master_path, target_size=(160, 90))

            raw_dir = os.path.join(tmpdir, "raw")
            json_dir = os.path.join(tmpdir, "json")
            web_dir = os.path.join(tmpdir, "web")
            os.makedirs(raw_dir, exist_ok=True)
            os.makedirs(json_dir, exist_ok=True)

            raw_path = os.path.join(raw_dir, "rehash_20261213_203000.jpg")
            PIL.Image.fromarray(frame_u8, mode="RGB").save(raw_path, quality=98)
            with open(os.path.join(json_dir, "rehash_20261213_203000.json"), "wt", encoding="utf-8") as fh:
                json.dump(
                    {
                        "timestamp": "20261213_203000",
                        "filename": "rehash_20261213_203000.jpg",
                        "ephemeris": {
                            "night": True,
                            "sunElevation": -35.0,
                            "moonElevation": -10.0,
                            "moonIllumination": 5.0,
                        },
                        "exposure": 40.0,
                        "mode": "night",
                    },
                    fh,
                )

            uploaded_files = []
            posted_meta = []

            class StubNetClient:
                def upload_image(self, file_path, url):
                    uploaded_files.append((file_path, url))
                    return True

                def post_json(self, url, payload):
                    posted_meta.append((url, payload))
                    return True

            class DummyCfg:
                identity = "rehash"
                bandwidthlimited = 0
                camera = {"JSONpath": json_dir, "suggestedTexp": 40.0}
                processor = {
                    "webPath": web_dir,
                    "cameraUploadURL": "https://skywatch.astrofarm.eu/pictureupload",
                    "web": {"rotate": 180, "resize": 0.5, "label": "sun moon"},
                    "nightDeflat": {
                        "enabled": True,
                        "masterFile": master_path,
                        "maxSunElevation": -12.0,
                        "blendStartSunAlt": -10.0,
                        "blendFullSunAlt": -14.0,
                        "minDarkFraction": 0.56,
                        "maxMedianLuma": 15.0,
                        "minSharpStars": 200,
                    },
                }

            proc = postprocess.ImageProcessor(
                DummyCfg(),
                net_client=StubNetClient(),
                state_path=os.path.join(tmpdir, "state.json"),
                hostname="rehash",
            )
            res = proc.process(raw_path, test_mode=False)
            self.assertFalse(res["retake"])
            self.assertTrue(res["uploaded"])
            self.assertTrue(res["optimisedUploaded"])
            self.assertIsNotNone(res["optimisedFilename"])
            # Both normal web image and _opt image uploaded
            self.assertEqual(len(uploaded_files), 2)
            self.assertEqual(uploaded_files[0][0], res["webFilename"])
            self.assertEqual(uploaded_files[1][0], res["optimisedFilename"])
            self.assertTrue(res["optimisedFilename"].endswith("_opt.jpg"))
            # Metadata references optimisedFilename while primary filename remains normal web image
            self.assertEqual(posted_meta[0][1]["filename"], "rehash_20261213_203000.jpg")
            self.assertEqual(posted_meta[0][1]["json"]["optimisedFilename"], "rehash_20261213_203000_opt.jpg")

            # Normal web image remains un-deflatted bright sky (used for default view & overnight movie)
            web_arr = np.asarray(PIL.Image.open(res["webFilename"]).convert("RGB"))
            self.assertEqual(web_arr.shape, (90, 160, 3))
            self.assertGreater(float(np.median(web_arr)), 100.0)

            # Optimised _opt image is dark starry sky with stars preserved
            opt_arr = np.asarray(PIL.Image.open(res["optimisedFilename"]).convert("RGB"))
            self.assertEqual(opt_arr.shape, (90, 160, 3))
            self.assertLess(float(np.median(opt_arr)), 30.0)
            self.assertGreater(int(opt_arr[20:, :].max()), 150)

            # Dew/foggy night (moderate brightness no-retake frame, patchy haze, zero sharp stars) skips _opt upload
            dew_u8 = master_u8.copy()
            dew_u8[25:155, 40:280] = np.clip(dew_u8[25:155, 40:280].astype(np.int32) + 25, 0, 255).astype(np.uint8)
            dew_raw = os.path.join(raw_dir, "rehash_20261213_220000.jpg")
            PIL.Image.fromarray(dew_u8, mode="RGB").save(dew_raw, quality=98)
            with open(os.path.join(json_dir, "rehash_20261213_220000.json"), "wt", encoding="utf-8") as fh:
                json.dump(
                    {
                        "timestamp": "20261213_220000",
                        "filename": "rehash_20261213_220000.jpg",
                        "ephemeris": {
                            "night": True,
                            "sunElevation": -45.0,
                            "moonElevation": -20.0,
                            "moonIllumination": 5.0,
                        },
                        "exposure": 40.0,
                        "mode": "night",
                    },
                    fh,
                )
            uploaded_files.clear()
            posted_meta.clear()
            dew_res = proc.process(dew_raw, test_mode=False)
            self.assertTrue(dew_res["uploaded"])
            self.assertFalse(dew_res["optimisedUploaded"])
            self.assertIsNone(dew_res["optimisedFilename"])
            self.assertEqual(len(uploaded_files), 1)
            self.assertNotIn("optimisedFilename", posted_meta[0][1]["json"])

            # Raw file must remain untouched bright sky
            raw_arr = np.asarray(PIL.Image.open(raw_path).convert("RGB"))
            self.assertGreater(float(np.median(raw_arr)), 100.0)

            # Daytime frame must skip nightDeflat cleanly
            day_raw = os.path.join(raw_dir, "rehash_20261213_160000.jpg")
            PIL.Image.fromarray(frame_u8, mode="RGB").save(day_raw, quality=98)
            with open(os.path.join(json_dir, "rehash_20261213_160000.json"), "wt", encoding="utf-8") as fh:
                json.dump(
                    {
                        "timestamp": "20261213_160000",
                        "filename": "rehash_20261213_160000.jpg",
                        "ephemeris": {
                            "night": False,
                            "sunElevation": 10.0,
                            "moonElevation": 5.0,
                            "moonIllumination": 5.0,
                        },
                        "exposure": -1,
                        "mode": "day",
                    },
                    fh,
                )
            day_res = proc.process(day_raw, test_mode=True)
            day_web = np.asarray(PIL.Image.open(day_res["webFilename"]).convert("RGB"))
            self.assertGreater(float(np.median(day_web)), 100.0)
            self.assertFalse(os.path.exists(f"{day_res['webFilename']}.tmp"))

            # Verify 2D polynomial background removes strong time-varying stray-light glare + saturated Moon corner
            glare = np.clip(60.0 * (1.0 - xx / w) ** 2, 0, 80)
            glare_frame = np.clip(frame_u8.astype(np.float32) + glare[..., None], 0, 255).astype(np.uint8)
            glare_frame[130:165, 20:55] = 255  # saturated lunar disk in corner
            # Inject a green-clipped bright planet/star core to verify SCNR prevents emerald-green artifacts
            glare_frame[79:82, 199:202] = np.array([115, 255, 195], dtype=np.uint8)
            out_poly = nightdeflat.night_deflat_array(
                glare_frame,
                master_lin,
                cfg={"bgPolyDegree": 3, "bgPolyReg": 0.12},
            )
            self.assertLess(float(np.median(out_poly)), 20.0)
            # Stars inside glare zone remain bright
            self.assertGreater(int(out_poly[35:75, 55:115].max()), 150)
            # Clipped star core must not render emerald green
            planet_patch = out_poly[78:83, 198:203].astype(np.float32)
            py, px = np.unravel_index(np.argmax(planet_patch[..., 1]), planet_patch.shape[:2])
            pr, pg, pb = planet_patch[py, px]
            self.assertLessEqual(pg, 0.56 * (pr + pb) + 2.0)

            # Verify 1-pixel salt-and-pepper noise speckles do NOT fool multi-pixel PSF star detector
            speckle_img = np.full((180, 320, 3), 10, dtype=np.uint8)
            speckle_img[30:150:6, 50:270:6] = 180  # ratusan isolated 1px spikes without PSF wings
            q_speckle = nightdeflat.assess_night_deflat_quality(speckle_img, cfg={"minSharpStars": 110})
            self.assertEqual(q_speckle["sharpStars"], 0)
            self.assertFalse(q_speckle["ok"])

            # Verify fast dawn ramp-down avoids whiteout frames
            dawn_exp, dawn_retake = postprocess.compute_night_exposure(20.0, 210.0)
            self.assertEqual(dawn_exp, 10.0)
            self.assertTrue(dawn_retake)
            sat_exp, sat_retake = postprocess.compute_night_exposure(20.0, 245.0)
            self.assertEqual(sat_exp, 5.0)
            self.assertTrue(sat_retake)

    def test_moon_short_exposure_and_hdr_composite(self):
        import nightdeflat

        # 1. Short Moon exposure calculator respects sun/moon elevation, illumination, and airmass extinction
        self.assertIsNone(
            nightdeflat.compute_moon_short_exposure(
                {"night": False, "sunElevation": 5.0, "moonElevation": 50.0, "moonIllumination": 85.0}
            )
        )
        self.assertIsNone(
            nightdeflat.compute_moon_short_exposure(
                {"night": True, "sunElevation": -8.0, "moonElevation": 50.0, "moonIllumination": 85.0}
            )
        )
        self.assertIsNone(
            nightdeflat.compute_moon_short_exposure(
                {"night": True, "sunElevation": -45.0, "moonElevation": 1.0, "moonIllumination": 85.0}
            )
        )
        self.assertIsNone(
            nightdeflat.compute_moon_short_exposure(
                {"night": True, "sunElevation": -45.0, "moonElevation": 50.0, "moonIllumination": 85.0},
                cfg={"doubleExposure": False},
            )
        )
        texp_high = nightdeflat.compute_moon_short_exposure(
            {"night": True, "sunElevation": -45.0, "moonElevation": 65.0, "moonIllumination": 86.0}
        )
        texp_low = nightdeflat.compute_moon_short_exposure(
            {"night": True, "sunElevation": -45.0, "moonElevation": 8.0, "moonIllumination": 86.0}
        )
        self.assertIsNotNone(texp_high)
        self.assertIsNotNone(texp_low)
        self.assertTrue(0.0005 <= texp_high <= 0.005)
        self.assertGreater(texp_low, texp_high)

        # 2. Moon-aware 4-quadrant sky exposure metering ignores single-quadrant Moon glare
        sky_u8 = np.full((200, 320, 3), 72, dtype=np.uint8)
        sky_u8[55:95, 90:150] = 250  # bright Moon in top-left interior quadrant
        moon_img = PIL.Image.fromarray(sky_u8, mode="RGB")
        med_moon, _, _, _ = postprocess.compute_sky_exposure_median(moon_img, moon_elevation=65.0)
        self.assertAlmostEqual(med_moon, 72.0, delta=2.0)

        overcast_img = PIL.Image.fromarray(np.full((200, 320, 3), 215, dtype=np.uint8), mode="RGB")
        med_cloud, _, _, _ = postprocess.compute_sky_exposure_median(overcast_img, moon_elevation=65.0)
        self.assertAlmostEqual(med_cloud, 215.0, delta=2.0)

        # 3. End-to-end camera short-exposure clip-guard + HDR Moon merge in postprocess
        with tempfile.TemporaryDirectory() as tmpdir:
            raw_dir = os.path.join(tmpdir, "raw")
            json_dir = os.path.join(tmpdir, "json")
            web_dir = os.path.join(tmpdir, "web")
            os.makedirs(raw_dir)
            os.makedirs(json_dir)
            os.makedirs(web_dir)

            h, w = 216, 384
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
            vig = np.clip(1.0 - 0.30 * (((xx - w / 2) / (w / 2)) ** 2 + ((yy - h / 2) / (h / 2)) ** 2), 0.35, 1.0)
            master_u8 = np.stack(
                [
                    np.clip(55.0 * vig, 10, 250),
                    np.clip(115.0 * vig, 15, 250),
                    np.clip(150.0 * vig, 20, 250),
                ],
                axis=-1,
            ).astype(np.uint8)
            # Warm terracotta wall strip along right edge (R >> G > B)
            master_u8[:, w - 24 :] = np.array([210, 125, 55], dtype=np.uint8)
            master_lin = nightdeflat.srgb_to_linear_lut(master_u8)
            master_path = os.path.join(tmpdir, "master.npz")
            nightdeflat.save_compact_master_sky(master_lin, master_path)

            rng = np.random.default_rng(7)
            long_u8 = np.clip(master_u8.astype(np.int32) + rng.integers(-2, 3, size=master_u8.shape), 0, 255).astype(
                np.uint8
            )
            # Inject 45 Gaussian-like multi-pixel stars across interior
            for idx in range(45):
                sy = 42 + (idx // 9) * 28
                sx = 65 + (idx % 9) * 28
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        boost = 135 if (dy == 0 and dx == 0) else 65
                        long_u8[sy + dy, sx + dx] = np.clip(long_u8[sy + dy, sx + dx].astype(np.int32) + boost, 0, 255)
            # Inject saturated Moon bloom disk + wide scatter halo at (cy=64, cx=112)
            rr = np.sqrt((yy - 64.0) ** 2 + (xx - 112.0) ** 2)
            halo_add = (150.0 * np.exp(-0.5 * (rr / 26.0) ** 2)).astype(np.int32)
            long_u8 = np.clip(long_u8.astype(np.int32) + halo_add[..., None], 0, 255).astype(np.uint8)
            long_u8[rr <= 11.0] = 255

            long_path = os.path.join(raw_dir, "rehash_20261220_223000.jpg")
            PIL.Image.fromarray(long_u8, mode="RGB").save(long_path, quality=96)

            class DummyCfg:
                identity = "rehash"
                installPath = tmpdir
                bandwidthlimited = 0
                camera = {
                    "name": "camera",
                    "cadence": 360,
                    "outputpath": raw_dir,
                    "JSONpath": json_dir,
                    "width": w,
                    "height": h,
                    "type": "imx477",
                    "suggestedTexp": 30.0,
                    "nightparameters": {"awbgains": "1,2", "gain": 7},
                }
                processor = {
                    "webPath": web_dir,
                    "cameraUploadURL": "https://skywatch.astrofarm.eu/pictureupload",
                    "web": {"rotate": 180, "resize": 1.0, "label": "sun moon"},
                    "nightDeflat": {
                        "enabled": True,
                        "doubleExposure": True,
                        "masterFile": master_path,
                        "minSharpStars": 25,
                    },
                }

            cam = camera.camera(DummyCfg(), tmpdir, "dummy.cfg")
            cam.mode = "night"
            cam.savedFilename = long_path
            cam.logData = {
                "timestamp": "20261220_223000",
                "mostrecent": long_path,
                "exposure": 30.0,
                "ephemeris": {
                    "night": True,
                    "sunElevation": -62.0,
                    "moonElevation": 63.0,
                    "moonIllumination": 86.0,
                },
            }

            short_calls = []

            def fake_run(cmd, **kwargs):
                out_file = cmd[cmd.index("-o") + 1]
                short_calls.append(list(cmd))
                short_img = np.zeros((h, w, 3), dtype=np.uint8)
                if len(short_calls) == 1:
                    # First attempt clipped (>=6 saturated pixels) -> triggers clip-guard micro-retake
                    short_img[60:69, 108:117] = 255
                else:
                    # Second attempt unsaturated compact ~5px lunar disk
                    disk = np.clip(210.0 * np.exp(-0.5 * (rr / 2.2) ** 2), 0, 215).astype(np.uint8)
                    short_img[..., 0] = (disk * 0.6).astype(np.uint8)
                    short_img[..., 1] = (disk * 0.85).astype(np.uint8)
                    short_img[..., 2] = disk
                PIL.Image.fromarray(short_img, mode="RGB").save(out_file, quality=96)
                res = MagicMock()
                res.returncode = 0
                return res

            with patch("camera.subprocess.run", side_effect=fake_run):
                short_file = cam.takeShortMoonImage(cam.logData["ephemeris"], long_path)

            self.assertIsNotNone(short_file)
            self.assertTrue(short_file.endswith("_short.jpg"))
            self.assertEqual(len(short_calls), 2)
            json_file = cam.writeMetadata()
            with open(json_file, "rt", encoding="utf-8") as fh:
                saved_meta = json.load(fh)
            self.assertEqual(saved_meta["shortFilename"], "rehash_20261220_223000_short.jpg")

            # find_latest_image must skip *_short.jpg even if *_short.jpg has newer mtime
            os.utime(short_file, (time.time() + 10.0, time.time() + 10.0))
            self.assertEqual(postprocess.find_latest_image(raw_dir), long_path)

            proc = postprocess.ImageProcessor(DummyCfg(), state_path=os.path.join(tmpdir, "state.json"))
            res = proc.process(long_path, test_mode=True)
            self.assertIsNotNone(res["optimisedFilename"])
            with open(json_file, "rt", encoding="utf-8") as fh:
                post_meta = json.load(fh)
            self.assertTrue(post_meta["nightDeflatQuality"]["moonShortMerged"])

            # Verify warm right-hand wall was masked dark and saturated 11px bloom disk was replaced by compact HDR Moon
            opt_unrot = np.asarray(PIL.Image.open(res["optimisedFilename"]).rotate(180).convert("RGB"))
            self.assertLess(float(np.mean(opt_unrot[40:180, w - 12 :])), 12.0)
            bloom_ring = opt_unrot[(rr >= 7.0) & (rr <= 11.0)]
            self.assertLess(float(np.mean(bloom_ring)), 90.0)

    def test_night_deflat_quality_moon_aware_star_threshold(self):
        import nightdeflat

        dark_img = np.full((648, 1152, 3), 9, dtype=np.uint8)
        cfg = {"minSharpStars": 75, "minSharpStarsMoonlit": 30}

        # No ephemeris, moon below horizon, and thin crescent keep full threshold
        self.assertEqual(nightdeflat.assess_night_deflat_quality(dark_img, cfg=cfg)["requiredStars"], 75)
        self.assertEqual(
            nightdeflat.assess_night_deflat_quality(
                dark_img, cfg=cfg, ephemeris={"moonElevation": -10.0, "moonIllumination": 92.0}
            )["requiredStars"],
            75,
        )
        self.assertEqual(
            nightdeflat.assess_night_deflat_quality(
                dark_img, cfg=cfg, ephemeris={"moonElevation": 40.0, "moonIllumination": 20.0}
            )["requiredStars"],
            75,
        )

        # Half Moon at 20 deg: alt_w=0.5, illum_w=0.5 -> moon_factor=0.25 -> 75 + (30-75)*0.25 = 63.75 -> 64
        self.assertEqual(
            nightdeflat.assess_night_deflat_quality(
                dark_img, cfg=cfg, ephemeris={"moonElevation": 20.0, "moonIllumination": 55.0}
            )["requiredStars"],
            64,
        )

        # Bright high Moon ramps down to minSharpStarsMoonlit
        self.assertEqual(
            nightdeflat.assess_night_deflat_quality(
                dark_img, cfg=cfg, ephemeris={"moonElevation": 60.0, "moonIllumination": 92.0}
            )["requiredStars"],
            30,
        )

    def test_night_deflat_large_high_moon_bloom_no_ring(self):
        import nightdeflat

        h, w = 324, 576
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        sky_mask = np.ones((h, w), dtype=np.float32)
        cy, cx = 76.0, 248.0
        r_bloom = 0.135 * w  # ~78 px (~13% of sky, mirrors high near-full Moon on wide-field NoIR)
        rr = np.sqrt((yy - cy) ** 2 + (xx - cx) ** 2)

        master_u8 = np.full((h, w, 3), [50, 105, 165], dtype=np.uint8)
        master_lin = nightdeflat.srgb_to_linear_lut(master_u8)

        # 1. detect_lunar_core accepts large compact bloom and rejects sprawling overcast slab
        rng = np.random.default_rng(11)
        long_u8 = np.clip(
            master_u8.astype(np.int32) + rng.integers(-2, 3, size=master_u8.shape), 0, 255
        ).astype(np.uint8)
        halo_add = (150.0 * np.exp(-0.5 * (rr / (1.35 * r_bloom)) ** 2)).astype(np.int32)
        long_u8 = np.clip(long_u8.astype(np.int32) + halo_add[..., None], 0, 255).astype(np.uint8)
        long_u8[rr <= r_bloom] = 255

        detected = nightdeflat.detect_lunar_core(long_u8, sky_mask)
        self.assertIsNotNone(detected)
        self.assertAlmostEqual(detected[0], cy, delta=6.0)
        self.assertAlmostEqual(detected[1], cx, delta=6.0)
        self.assertGreater(detected[2], 0.10 * w)

        overcast_u8 = np.full((h, w, 3), 240, dtype=np.uint8)
        self.assertIsNone(nightdeflat.detect_lunar_core(overcast_u8, sky_mask))

        # 2. HDR Moon replacement cleanly removes the large bloom with no bright ring
        short_u8 = np.zeros((h, w, 3), dtype=np.uint8)
        disk = np.clip(210.0 * np.exp(-0.5 * (rr / 2.2) ** 2), 0, 215).astype(np.uint8)
        short_u8[..., 0] = (disk * 0.6).astype(np.uint8)
        short_u8[..., 1] = (disk * 0.85).astype(np.uint8)
        short_u8[..., 2] = disk

        out_u8 = nightdeflat.night_deflat_array(long_u8, master_lin, short_arr_u8=short_u8)
        ring_mask = (rr >= 0.95 * r_bloom) & (rr <= 1.35 * r_bloom)
        self.assertLess(float(np.mean(out_u8[ring_mask])), 40.0)
        # Compact Moon center remains bright
        core_mask = rr <= 3.0
        self.assertGreater(float(np.max(out_u8[core_mask])), 180.0)

    def test_fan_pause_resume_defers_sensor_demand_and_restores_state(self):
        pin = FakePin()
        f = fans.fan(
            {
                "name": "case",
                "GPIO": 20,
                "tempstart": 70,
                "tempstop": 65,
                "humiditystart": 98,
                "humiditystop": 95,
                "humidityduration": 300,
            },
            pin_driver=pin,
        )

        # Active fan (temp demand) paused -> pin off, sensor demand deferred, resumes on demand
        f.checkFan(75.0)
        self.assertTrue(f.fanOn)
        self.assertEqual(pin.writes, [True])

        self.assertTrue(f.pause(reason="10s exposure"))
        self.assertTrue(f.is_paused)
        self.assertFalse(f.fanOn)
        self.assertEqual(f.logData.get("status"), "paused")
        self.assertEqual(pin.writes, [True, False])

        # Sensor polls while paused must NOT turn pin on
        f.checkFan(80.0)
        f.checkHumidity(99.0, now=100)
        f.checkHumidity(99.0, now=410)
        self.assertFalse(f.fanOn)
        self.assertEqual(pin.writes, [True, False])

        # Resume restores active fan
        self.assertTrue(f.resume())
        self.assertFalse(f.is_paused)
        self.assertTrue(f.fanOn)
        self.assertEqual(f.logData.get("status"), "on")
        self.assertEqual(pin.writes, [True, False, True])

        # If all demand clears during pause, resume keeps fan OFF
        self.assertTrue(f.pause())
        f.checkFan(60.0)
        f.checkHumidity(50.0, now=500)
        self.assertFalse(f.resume())
        self.assertFalse(f.fanOn)
        self.assertEqual(f.logData.get("status"), "off")
        self.assertEqual(pin.writes, [True, False, True, False])

        # Fan OFF before pause + demand triggers during pause -> stays OFF until resume
        self.assertFalse(f.pause())
        f.checkFan(75.0)
        self.assertFalse(f.fanOn)
        self.assertEqual(pin.writes, [True, False, True, False])
        self.assertTrue(f.resume())
        self.assertTrue(f.fanOn)
        self.assertEqual(pin.writes, [True, False, True, False, True])

        # Clear demand, then verify manual on() + nested pause()/resume()
        f.checkFan(60.0)
        self.assertFalse(f.fanOn)
        f.on()
        self.assertTrue(f.fanOn)
        self.assertTrue(f.pause())
        self.assertFalse(f.fanOn)
        self.assertFalse(f.pause())
        self.assertFalse(f.resume())
        self.assertTrue(f.is_paused)
        self.assertFalse(f.fanOn)
        self.assertTrue(f.resume())
        self.assertFalse(f.is_paused)
        self.assertTrue(f.fanOn)

        f.cleanup()
        self.assertTrue(pin.closed)

    def test_camera_pauses_fans_during_long_exposure_and_skips_short_or_day(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "test.cfg")
            cfg_dict = {
                "installPath": CLIENT_DIR,
                "camera": {
                    "name": "camera",
                    "type": "imx477",
                    "cadence": 300,
                    "outputpath": tmpdir,
                    "JSONpath": tmpdir,
                    "width": 640,
                    "height": 480,
                    "suggestedTexp": 10.0,
                },
                "processor": {"cameraUploadURL": "https://skywatch.astrofarm.eu/pictureupload", "webPath": tmpdir},
            }
            with open(cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(cfg_dict, fh)
            cfg_obj = config_mod.config(cfg_path)
            cfg_obj.load()

            mock_proc = MagicMock()
            mock_proc.get_suggested_texp.return_value = 10.0
            pin = FakePin()
            f = fans.fan({"name": "case", "GPIO": 20, "tempstart": 70, "tempstop": 65}, pin_driver=pin)
            cam = camera.camera(cfg_obj, CLIENT_DIR, cfg_path, processor=mock_proc, fans=[f])

            # 1. Active fan + night long exposure: pauses BEFORE capture, waits settle_sec, resumes AFTER
            f.checkFan(75.0)
            self.assertTrue(f.fanOn)
            states_during_run = []

            def fake_run_ok(cmd, **kwargs):
                states_during_run.append((f.fanOn, f.is_paused))
                out_path = cmd[cmd.index("-o") + 1]
                with open(out_path, "wb") as fh:
                    fh.write(b"\xff\xd8\xff\xd9")
                return MagicMock(returncode=0, stderr="", stdout="")

            with patch("camera.subprocess.run", side_effect=fake_run_ok), \
                 patch.object(cam._stop_event, "wait", return_value=False) as wait_mock:
                ok = cam.takeImage({"night": True})
            self.assertTrue(ok)
            self.assertEqual(states_during_run, [(False, True)])
            wait_mock.assert_called_once_with(cam.fan_pause_settle_sec)
            self.assertTrue(f.fanOn)
            self.assertFalse(f.is_paused)

            # 2. Already-OFF fan + night long exposure: no settle wait, blocks mid-exposure activation, turns ON after
            f.checkFan(60.0)
            self.assertFalse(f.fanOn)
            mid_exposure_state = []

            def fake_run_with_spike(cmd, **kwargs):
                f.checkFan(78.0)  # must be deferred while paused!
                mid_exposure_state.append((f.fanOn, f.is_paused))
                out_path = cmd[cmd.index("-o") + 1]
                with open(out_path, "wb") as fh:
                    fh.write(b"\xff\xd8\xff\xd9")
                return MagicMock(returncode=0, stderr="", stdout="")

            with patch("camera.subprocess.run", side_effect=fake_run_with_spike), \
                 patch.object(cam._stop_event, "wait", return_value=False) as wait_mock:
                ok = cam.takeImage({"night": True})
            self.assertTrue(ok)
            self.assertEqual(mid_exposure_state, [(False, True)])
            wait_mock.assert_not_called()
            self.assertTrue(f.fanOn)
            self.assertFalse(f.is_paused)

            # 3. Exception (TimeoutExpired) and failure (rc=1) still resume fan cleanly
            with patch("camera.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="rpicam-still", timeout=70)), \
                 patch.object(cam._stop_event, "wait", return_value=False):
                self.assertFalse(cam.takeImage({"night": True}))
            self.assertTrue(f.fanOn)
            self.assertFalse(f.is_paused)

            with patch("camera.subprocess.run", return_value=MagicMock(returncode=1, stderr="err", stdout="")), \
                 patch.object(cam._stop_event, "wait", return_value=False):
                self.assertFalse(cam.takeImage({"night": True}))
            self.assertTrue(f.fanOn)
            self.assertFalse(f.is_paused)

            # 4. Daytime capture and ultra-short twilight exposure (< 0.5s) do NOT pause fan
            day_states = []

            def fake_run_check_unpaused(cmd, **kwargs):
                day_states.append((f.fanOn, f.is_paused))
                out_path = cmd[cmd.index("-o") + 1]
                with open(out_path, "wb") as fh:
                    fh.write(b"\xff\xd8\xff\xd9")
                return MagicMock(returncode=0, stderr="", stdout="")

            with patch("camera.subprocess.run", side_effect=fake_run_check_unpaused):
                self.assertTrue(cam.takeImage({"night": False}))
            mock_proc.get_suggested_texp.return_value = 0.05
            with patch("camera.subprocess.run", side_effect=fake_run_check_unpaused):
                self.assertTrue(cam.takeImage({"night": True}))
            self.assertEqual(day_states, [(True, False), (True, False)])

            f.cleanup()

    def test_service_wires_fans_to_camera(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "svc_fan.cfg")
            cfg_dict = {
                "installPath": CLIENT_DIR,
                "queueDbPath": os.path.join(tmpdir, "queue.db"),
                "fans": [{"name": "case", "sensor": "cpu", "tempstart": 70, "tempstop": 65, "GPIO": 20}],
                "sensors": [{"type": "CPU", "name": "cpu", "cadence": 60}],
                "camera": {
                    "name": "camera",
                    "type": "imx477",
                    "cadence": 300,
                    "outputpath": tmpdir,
                    "JSONpath": tmpdir,
                    "width": 640,
                    "height": 480,
                },
            }
            with open(cfg_path, "wt", encoding="utf-8") as fh:
                json.dump(cfg_dict, fh)
            cfg_obj = config_mod.config(cfg_path)
            cfg_obj.load()

            fake_pin = FakePin()
            log = service.configure_logging(as_service=False, debug=False)
            svc = service.SkywatchService(cfg_obj, cfg_path, log)
            with patch("fans.OutputPin", return_value=fake_pin):
                svc.setup()

            self.assertEqual(len(svc.fans), 1)
            cam_monitors = [m for m in svc.monitors if isinstance(m, camera.camera)]
            self.assertEqual(len(cam_monitors), 1)
            self.assertEqual(cam_monitors[0].fans, svc.fans)
            svc.stop()
            self.assertTrue(fake_pin.closed)


if __name__ == "__main__":
    unittest.main()
