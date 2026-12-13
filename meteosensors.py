import logging
import os
import subprocess
import threading

logger = logging.getLogger("skywatch.sensors")

I2C_LOCK = threading.Lock()
_SHARED_I2C = None


def get_shared_i2c():
    global _SHARED_I2C
    if _SHARED_I2C is None:
        import board  # type: ignore

        _SHARED_I2C = board.I2C()
    return _SHARED_I2C


def compute_crc8_pec(data_bytes):
    """SMBus CRC-8 PEC (polynomial x^8 + x^2 + x + 1 -> 0x07)."""
    crc = 0
    for byte in data_bytes:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


def decode_mlx90614_word(low_byte, high_byte, pec_byte=None, address=0x5A, register=0x07):
    if pec_byte is not None:
        expected_pec = compute_crc8_pec(
            [address << 1, register, (address << 1) | 1, low_byte, high_byte]
        )
        if expected_pec != pec_byte:
            raise ValueError(f"MLX90614 PEC mismatch: got 0x{pec_byte:02x}, expected 0x{expected_pec:02x}")

    raw_word = (high_byte << 8) | low_byte
    if raw_word & 0x8000:
        raise ValueError(f"MLX90614 error flag set in raw word 0x{raw_word:04x}")
    temp_c = ((raw_word & 0x7FFF) * 0.02) - 273.15
    if temp_c < -75.0 or temp_c > 130.0:
        raise ValueError(f"MLX90614 temperature out of plausible range: {temp_c:.2f}C")
    return round(temp_c, 1)


def read_mlx90614_smbus2(address=0x5A, register=0x07, bus_num=1):
    from smbus2 import SMBus, i2c_msg  # type: ignore

    write = i2c_msg.write(address, [register])
    read = i2c_msg.read(address, 3)  # LSB, MSB, PEC
    with SMBus(bus_num) as bus:
        bus.i2c_rdwr(write, read)
    raw = list(read)
    return decode_mlx90614_word(raw[0], raw[1], raw[2], address=address, register=register)


class BaseSensor:
    """Supervised periodic sensor base class replacing unsupervised threading.Timer chains."""

    def __init__(self, name, cadence=20):
        self.name = name
        self.monitorCadence = float(cadence)
        self.attachedFans = []
        self.attachedHumidityFans = []
        self.fan = False
        self.active = False
        self._data_lock = threading.Lock()
        self.logData = {}
        self._stop_event = threading.Event()
        self.monitorThread = None

    def attachFan(self, fan_obj):
        self.attachedFans.append(fan_obj)
        self.fan = True
        logger.info("Attached fan '%s' to sensor '%s'", getattr(fan_obj, "name", "fan"), self.name)

    def attachHumidityFan(self, fan_obj):
        self.attachedHumidityFans.append(fan_obj)
        logger.info("Attached fan '%s' (humidity) to sensor '%s'", getattr(fan_obj, "name", "fan"), self.name)

    def get_snapshot(self):
        with self._data_lock:
            return dict(self.logData)

    def _update_log_data(self, values):
        with self._data_lock:
            self.logData.update(values)

    def _notify_fans(self, temp):
        if self.fan and temp is not None:
            for f in self.attachedFans:
                try:
                    f.checkFan(temp)
                except Exception as exc:
                    logger.error("Fan '%s' check error: %s", getattr(f, "name", "fan"), exc)

    def _notify_humidity_fans(self, humidity):
        if self.attachedHumidityFans and humidity is not None:
            for f in self.attachedHumidityFans:
                try:
                    f.checkHumidity(humidity)
                except Exception as exc:
                    logger.error("Fan '%s' humidity check error: %s", getattr(f, "name", "fan"), exc)

    def poll_once(self):
        raise NotImplementedError

    def _run_loop(self):
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                logger.exception("Sensor '%s' poll error: %s", self.name, exc)
            self._stop_event.wait(self.monitorCadence)

    def startMonitor(self):
        self._stop_event.clear()
        self.monitorThread = threading.Thread(
            name=f"sensor-{self.name}", target=self._run_loop, daemon=True
        )
        self.monitorThread.start()

    def stopMonitor(self):
        self._stop_event.set()
        if self.monitorThread is not None and self.monitorThread.is_alive():
            self.monitorThread.join(timeout=5)
        for f in self.attachedFans + self.attachedHumidityFans:
            if hasattr(f, "cleanup"):
                f.cleanup()
        logger.info("Sensor '%s' monitor stopped.", self.name)


class sensor_bme280(BaseSensor):
    def __init__(self, config=None):
        cfg = config or {}
        super().__init__(cfg["name"], cfg.get("cadence", 20))
        self.address = int(cfg["address"], 16)
        self.bme280 = None
        self.temperature = None
        self.humidity = None
        self.pressure = None
        self._init_device()

    def _init_device(self):
        try:
            from adafruit_bme280 import basic as adafruit_bme280  # type: ignore

            with I2C_LOCK:
                i2c = get_shared_i2c()
                self.bme280 = adafruit_bme280.Adafruit_BME280_I2C(i2c, address=self.address)
            self.active = True
            logger.info("BME280 '%s' ready at 0x%02x", self.name, self.address)
        except Exception as exc:
            self.bme280 = None
            self.active = False
            logger.error("BME280 '%s' init failed at 0x%02x: %s", self.name, self.address, exc)

    def poll_once(self):
        if not self.active or self.bme280 is None:
            self._init_device()
            if not self.active:
                return
        try:
            with I2C_LOCK:
                temp = round(float(self.bme280.temperature), 1)
                hum = round(float(self.bme280.humidity), 1)
                pres = round(float(self.bme280.pressure), 1)
            self.temperature = temp
            self.humidity = hum
            self.pressure = pres
            self._update_log_data({"temperature": temp, "humidity": hum, "pressure": pres})
            logger.info("%s: %.1fC %.1f%% %.1fhPa", self.name, temp, hum, pres)
            self._notify_fans(temp)
            self._notify_humidity_fans(hum)
        except Exception as exc:
            logger.warning("BME280 '%s' read error: %s", self.name, exc)
            self.active = False


class sensor_bme680(BaseSensor):
    def __init__(self, config=None):
        cfg = config or {}
        super().__init__(cfg["name"], cfg.get("cadence", 20))
        self.address = int(cfg["address"], 16)
        self.bme680 = None
        self.temperature = None
        self.humidity = None
        self.pressure = None
        self._init_device()

    def _init_device(self):
        try:
            import adafruit_bme680  # type: ignore

            with I2C_LOCK:
                i2c = get_shared_i2c()
                self.bme680 = adafruit_bme680.Adafruit_BME680_I2C(i2c, address=self.address)
            self.active = True
            logger.info("BME680 '%s' ready at 0x%02x", self.name, self.address)
        except Exception as exc:
            self.bme680 = None
            self.active = False
            logger.error("BME680 '%s' init failed at 0x%02x: %s", self.name, self.address, exc)

    def poll_once(self):
        if not self.active or self.bme680 is None:
            self._init_device()
            if not self.active:
                return
        try:
            with I2C_LOCK:
                temp = round(float(self.bme680.temperature), 1)
                hum = round(float(self.bme680.humidity), 1)
                pres = round(float(self.bme680.pressure), 1)
            self.temperature = temp
            self.humidity = hum
            self.pressure = pres
            self._update_log_data({"temperature": temp, "humidity": hum, "pressure": pres})
            logger.info("%s: %.1fC %.1f%% %.1fhPa", self.name, temp, hum, pres)
            self._notify_fans(temp)
            self._notify_humidity_fans(hum)
        except Exception as exc:
            logger.warning("BME680 '%s' read error: %s", self.name, exc)
            self.active = False


class sensor_bmp280(BaseSensor):
    def __init__(self, config=None):
        cfg = config or {}
        super().__init__(cfg["name"], cfg.get("cadence", 20))
        self.address = int(cfg["address"], 16)
        self.bmp280 = None
        self.temperature = None
        self.pressure = None
        self._init_device()

    def _init_device(self):
        try:
            import adafruit_bmp280  # type: ignore

            with I2C_LOCK:
                i2c = get_shared_i2c()
                self.bmp280 = adafruit_bmp280.Adafruit_BMP280_I2C(i2c, address=self.address)
            self.active = True
            logger.info("BMP280 '%s' ready at 0x%02x", self.name, self.address)
        except Exception as exc:
            self.bmp280 = None
            self.active = False
            logger.error("BMP280 '%s' init failed at 0x%02x: %s", self.name, self.address, exc)

    def poll_once(self):
        if not self.active or self.bmp280 is None:
            self._init_device()
            if not self.active:
                return
        try:
            with I2C_LOCK:
                temp = round(float(self.bmp280.temperature), 1)
                pres = round(float(self.bmp280.pressure), 1)
            self.temperature = temp
            self.pressure = pres
            self._update_log_data({"temperature": temp, "pressure": pres})
            logger.info("%s: %.1fC %.1fhPa", self.name, temp, pres)
            self._notify_fans(temp)
        except Exception as exc:
            logger.warning("BMP280 '%s' read error: %s", self.name, exc)
            self.active = False


class cpuSensor(BaseSensor):
    def __init__(self, name="cpu", config=None):
        cfg = config or {}
        sensor_name = cfg.get("name", name)
        super().__init__(sensor_name, cfg.get("cadence", 20))
        self.cpuTempPath = cfg.get("address", "/sys/class/thermal/thermal_zone0/temp")
        self.temperature = None
        self.active = True

    def readTemp(self):
        try:
            with open(self.cpuTempPath, "rt", encoding="utf-8") as fh:
                raw = fh.readline().strip()
            self.temperature = round(float(raw) / 1000.0, 2)
            self._update_log_data({"temperature": self.temperature})
            return self.temperature
        except Exception as exc:
            logger.warning("CPU temp read error (%s): %s", self.cpuTempPath, exc)
            return None

    def poll_once(self):
        temp = self.readTemp()
        if temp is not None:
            logger.info("%s: %.2fC", self.name, temp)
            self._notify_fans(temp)


class sensor_MLX90614(BaseSensor):
    def __init__(self, config=None):
        cfg = config or {}
        super().__init__(cfg["name"], cfg.get("cadence", 60))
        self.installPath = cfg.get("installPath", "")
        self.readCommand = cfg.get("readCommand", "readTsky")
        self.address = int(cfg.get("address", "0x5a"), 16)
        self.register = 0x06 if "Tamb" in self.readCommand else 0x07
        self.temperature = None
        self.available = False
        self.active = True

    def readTemp(self):
        # 1. Prefer pure-Python smbus2 (avoids per-minute subprocess forks, checks error bit + PEC)
        try:
            with I2C_LOCK:
                temp = read_mlx90614_smbus2(address=self.address, register=self.register)
            self.temperature = temp
            self.available = True
            self._update_log_data({"temperature": temp})
            return temp
        except ImportError:
            pass
        except Exception as exc:
            logger.debug("MLX90614 '%s' smbus2 read failed: %s", self.name, exc)

        # 2. Fallback to compiled binary if smbus2 is not installed
        binary_path = os.path.join(self.installPath, self.readCommand)
        if self.installPath and os.path.isfile(binary_path) and os.access(binary_path, os.X_OK):
            try:
                with I2C_LOCK:
                    res = subprocess.run(
                        [binary_path],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=True,
                    )
                temp = round(float(res.stdout.splitlines()[0]), 1)
                self.temperature = temp
                self.available = True
                self._update_log_data({"temperature": temp})
                return temp
            except Exception as exc:
                logger.warning("MLX90614 '%s' fallback command failed: %s", self.name, exc)

        self.available = False
        return None

    def poll_once(self):
        temp = self.readTemp()
        if temp is not None:
            logger.info("%s: %.1fC", self.name, temp)
            self._notify_fans(temp)
        else:
            logger.warning("%s: sensor unavailable", self.name)
