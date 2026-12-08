import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import threading

from netclient import DEFAULT_BATCH_SIZE, NetClient, OfflineQueue, default_queue_db_path

logger = logging.getLogger("skywatch.loggers")


def _collect_sensor_snapshot(sensors):
    readings = {}
    for sensor in sensors:
        snap = sensor.get_snapshot() if hasattr(sensor, "get_snapshot") else dict(getattr(sensor, "logData", {}))
        # Omit empty or completely unavailable sensors so -999 sentinels never pollute BigQuery
        if snap:
            readings[sensor.name] = snap
    return readings


class webLogger:
    def __init__(self, hostname, config=None, net_client=None, offline_queue=None):
        cfg = config or {}
        self.name = "webLogger"
        self.hostname = hostname
        self.monitorCadence = float(cfg.get("cadence", 180))
        is_local = str(cfg.get("local", "false")).lower() == "true"
        self.postURL = cfg.get("localURL") if is_local and cfg.get("localURL") else cfg.get("URL", "http://localhost:8080/postmeteo")
        self.legacyQueueFile = cfg.get("logQueueFile", "/var/log/skywatch/queue.log")

        self.net_client = net_client if net_client is not None else NetClient()
        self.offline_queue = (
            offline_queue if offline_queue is not None else OfflineQueue(default_queue_db_path(cfg))
        )
        self.offline_queue.migrate_legacy_ndjson(self.legacyQueueFile)

        self.sensors = []
        self._stop_event = threading.Event()
        self.monitorThread = None

    def attachSensor(self, sensor):
        self.sensors.append(sensor)

    def drain_queue(self):
        while not self._stop_event.is_set():
            batch = self.offline_queue.peek_meteo_batch(limit=DEFAULT_BATCH_SIZE)
            if not batch:
                return True
            ids = [row_id for row_id, _ in batch]
            payloads = [payload for _, payload in batch]
            logger.info("Uploading %d queued meteo rows to %s", len(payloads), self.postURL)
            if self.net_client.post_json(self.postURL, payloads):
                self.offline_queue.delete_meteo_ids(ids)
            else:
                return False
        return False

    def poll_once(self):
        self.drain_queue()
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        sensor_readings = _collect_sensor_snapshot(self.sensors)
        if not sensor_readings:
            logger.debug("No valid sensor readings available yet; skipping meteo upload.")
            return

        row = {"timestamp": now_utc, "hostname": self.hostname, "json": sensor_readings}
        if not self.net_client.post_json(self.postURL, [row]):
            logger.warning("Meteo upload failed; persisting reading to SQLite offline queue.")
            self.offline_queue.enqueue_meteo(row)

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.exception("webLogger cycle error: %s", exc)
            self._stop_event.wait(self.monitorCadence)

    def startMonitor(self):
        self._stop_event.clear()
        self.monitorThread = threading.Thread(name="web-logger", target=self._run_loop, daemon=True)
        self.monitorThread.start()

    def stopMonitor(self):
        logger.info("Stopping %s monitor.", self.name)
        self._stop_event.set()
        if self.monitorThread is not None and self.monitorThread.is_alive():
            self.monitorThread.join(timeout=10)


class textLogger:
    def __init__(self, hostname, config=None):
        cfg = config or {}
        self.name = "textLogger"
        self.hostname = hostname
        self.monitorCadence = float(cfg.get("cadence", 180))
        self.logFilename = cfg.get("logFile", f"/var/log/{hostname}-meteo.log")
        self.sensors = []
        self._stop_event = threading.Event()
        self.monitorThread = None

        parent = os.path.dirname(os.path.abspath(self.logFilename))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._file_logger = logging.getLogger(f"skywatch.meteo_file.{hostname}")
        self._file_logger.setLevel(logging.INFO)
        self._file_logger.propagate = False
        self._file_logger.handlers.clear()
        handler = RotatingFileHandler(
            self.logFilename,
            maxBytes=10 * 1024 * 1024,  # 10 MB per file
            backupCount=5,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._file_logger.addHandler(handler)

    def attachSensor(self, sensor):
        self.sensors.append(sensor)

    def poll_once(self):
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        record = {"timestamp": now_utc, "hostname": self.hostname}
        record.update(_collect_sensor_snapshot(self.sensors))
        self._file_logger.info(json.dumps(record))

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.exception("textLogger cycle error: %s", exc)
            self._stop_event.wait(self.monitorCadence)

    def startMonitor(self):
        self._stop_event.clear()
        self.monitorThread = threading.Thread(name="text-logger", target=self._run_loop, daemon=True)
        self.monitorThread.start()

    def stopMonitor(self):
        logger.info("Stopping %s monitor.", self.name)
        self._stop_event.set()
        if self.monitorThread is not None and self.monitorThread.is_alive():
            self.monitorThread.join(timeout=5)
        for handler in list(self._file_logger.handlers):
            handler.close()
            self._file_logger.removeHandler(handler)
