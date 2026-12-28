#!/usr/bin/env python3

import argparse
import logging
import os
import signal
import socket
import sys
import threading
import time

import camera as camera_mod
import config as config_mod
import ephemeris as ephemeris_mod
import fans as fans_mod
import loggers as loggers_mod
import meteosensors as sensors_mod
from netclient import NetClient, OfflineQueue, default_queue_db_path, load_api_token


def sd_notify(message: str) -> bool:
    """Send systemd sd_notify status/watchdog message with zero external dependencies."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode("utf-8"), addr)
        return True
    except OSError:
        return False


def write_led_status(led_file: str, status: str) -> None:
    if not led_file:
        return
    try:
        parent = os.path.dirname(os.path.abspath(led_file))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{led_file}.tmp"
        with open(tmp_path, "wt", encoding="utf-8") as fh:
            fh.write(f"{status}\n")
        os.replace(tmp_path, led_file)
    except OSError:
        pass


def configure_logging(as_service: bool, debug: bool) -> logging.Logger:
    root = logging.getLogger("skywatch")
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    root.handlers.clear()

    if as_service:
        try:
            from systemd import journal  # type: ignore

            handler_cls = getattr(journal, "JournalHandler", None) or getattr(journal, "JournaldLogHandler", None)
            if handler_cls is not None:
                root.addHandler(handler_cls())
                return root
        except (ImportError, AttributeError):
            pass

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root.addHandler(handler)
    return root


class SkywatchService:
    def __init__(self, cfg, config_path: str, log: logging.Logger):
        self.config = cfg
        self.config_path = config_path
        self.log = log
        self.stop_event = threading.Event()
        self.meteo_sensors = []
        self.fans = []
        self.monitors = []
        self.net_client = NetClient(token=load_api_token(cfg._json))
        self.offline_queue = OfflineQueue(default_queue_db_path(cfg._json))
        self.led_file = getattr(cfg, "ledFile", None)

    def setup(self) -> None:
        self.config.identity = socket.gethostname()
        self.log.info("Initializing skyWATCH daemon on host '%s'", self.config.identity)

        sensor_factory = {
            "bme280": sensors_mod.sensor_bme280,
            "bmp280": sensors_mod.sensor_bmp280,
            "bme680": sensors_mod.sensor_bme680,
            "MLX90614": sensors_mod.sensor_MLX90614,
        }

        for sensor_cfg in getattr(self.config, "sensors", []):
            stype = sensor_cfg.get("type")
            try:
                if stype == "meteo":
                    cls = sensor_factory.get(sensor_cfg.get("sensor"))
                    if cls is None:
                        self.log.warning("Unknown sensor type: %s", sensor_cfg.get("sensor"))
                        continue
                    if sensor_cfg.get("sensor") == "MLX90614":
                        sensor_cfg["installPath"] = getattr(self.config, "installPath", "")
                    obj = cls(config=sensor_cfg)
                    self.meteo_sensors.append(obj)
                    self.log.info("Registered sensor '%s' (%s)", sensor_cfg["name"], sensor_cfg["sensor"])
                elif stype == "CPU":
                    obj = sensors_mod.cpuSensor(config=sensor_cfg)
                    self.meteo_sensors.append(obj)
                    self.log.info("Registered CPU sensor '%s'", obj.name)
            except Exception as exc:
                self.log.error("Failed to register sensor '%s': %s", sensor_cfg.get("name"), exc)

        for fan_cfg in getattr(self.config, "fans", []):
            try:
                fan_obj = fans_mod.fan(fan_cfg)
                self.fans.append(fan_obj)
                temp_sensor_name = fan_cfg.get("sensor")
                hum_sensor_name = fan_cfg.get("humiditySensor")
                for sensor in self.meteo_sensors:
                    if temp_sensor_name and sensor.name == temp_sensor_name:
                        sensor.attachFan(fan_obj)
                    if hum_sensor_name and sensor.name == hum_sensor_name:
                        sensor.attachHumidityFan(fan_obj)
            except Exception as exc:
                self.log.error("Failed to attach fan '%s': %s", fan_cfg.get("name"), exc)

        ephem = None
        if hasattr(self.config, "ephemeris"):
            ephem = ephemeris_mod.ephemeris(self.config.ephemeris)

        if hasattr(self.config, "camera"):
            camera_controller = camera_mod.camera(
                self.config,
                getattr(self.config, "installPath", ""),
                self.config_path,
                net_client=self.net_client,
                offline_queue=self.offline_queue,
                fans=self.fans,
            )
            if ephem is not None:
                camera_controller.attachEphem(ephem)
            camera_controller.setHostname(self.config.identity)
            self.monitors.append(camera_controller)

        if hasattr(self.config, "meteoUploader"):
            uploader = loggers_mod.webLogger(
                self.config.identity,
                config=self.config.meteoUploader,
                net_client=self.net_client,
                offline_queue=self.offline_queue,
            )
            for sensor in self.meteo_sensors:
                uploader.attachSensor(sensor)
            self.monitors.append(uploader)

        if hasattr(self.config, "meteoLogger"):
            text_logger = loggers_mod.textLogger(self.config.identity, config=self.config.meteoLogger)
            for sensor in self.meteo_sensors:
                text_logger.attachSensor(sensor)
            self.monitors.append(text_logger)

    def start(self) -> None:
        for sensor in self.meteo_sensors:
            sensor.startMonitor()
            if self.stop_event.wait(0.5):
                return

        if self.stop_event.wait(2.0):
            return

        for monitor in self.monitors:
            monitor.startMonitor()

        write_led_status(self.led_file, "heartbeat")
        sd_notify("READY=1")
        self.log.info("All skyWATCH workers started.")

    def check_health(self) -> bool:
        for worker in self.meteo_sensors + self.monitors:
            thread = getattr(worker, "monitorThread", None)
            if thread is not None and not thread.is_alive():
                self.log.error("Worker thread '%s' died unexpectedly!", getattr(worker, "name", worker))
                return False
        return True

    def run_forever(self, watchdog_interval: float = 30.0) -> None:
        while not self.stop_event.wait(watchdog_interval):
            if self.check_health():
                write_led_status(self.led_file, "heartbeat")
                sd_notify("WATCHDOG=1")
            else:
                write_led_status(self.led_file, "error")

    def stop(self) -> None:
        if self.stop_event.is_set():
            return
        self.log.info("Shutting down skyWATCH services...")
        sd_notify("STOPPING=1")
        self.stop_event.set()
        for monitor in self.monitors:
            try:
                monitor.stopMonitor()
            except Exception as exc:
                self.log.warning("Error stopping monitor %s: %s", getattr(monitor, "name", monitor), exc)
        for sensor in self.meteo_sensors:
            try:
                sensor.stopMonitor()
            except Exception as exc:
                self.log.warning("Error stopping sensor %s: %s", getattr(sensor, "name", sensor), exc)
        for fan_obj in self.fans:
            try:
                fan_obj.cleanup()
            except Exception as exc:
                self.log.warning("Error cleaning up fan %s: %s", getattr(fan_obj, "name", fan_obj), exc)
        self.net_client.close()
        write_led_status(self.led_file, "off")
        self.log.info("skyWATCH shutdown complete.")


def main():
    parser = argparse.ArgumentParser(description="The operating service of the skyWATCH camera.")
    parser.add_argument("-c", "--config", type=str, required=True, help="Configuration file.")
    parser.add_argument("--debug", action="store_true", default=False, help="Enable debug logging.")
    parser.add_argument("-s", "--service", action="store_true", default=False, help="Run as systemd service.")
    args = parser.parse_args()

    log = configure_logging(args.service, args.debug)
    cfg = config_mod.config(args.config, debug=args.debug)
    cfg.load()

    svc = SkywatchService(cfg, args.config, log)

    def _signal_handler(sig, frame):
        log.info("Received signal %s", sig)
        svc.stop()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    try:
        svc.setup()
        svc.start()
        svc.run_forever()
    finally:
        svc.stop()


if __name__ == "__main__":
    main()
