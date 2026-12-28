import contextlib
import logging
import threading
import time

logger = logging.getLogger("skywatch.gpio")


class OutputPin:
    """Cross-OS Raspberry Pi GPIO output pin supporting lgpio/gpiozero (Debian 13) and RPi.GPIO (Bullseye)."""

    def __init__(self, bcm_pin, initial_high=False):
        self.pin = int(bcm_pin)
        self._backend = None
        self._device = None
        self._state = bool(initial_high)
        self._init_backend(initial_high)

    def _init_backend(self, initial_high):
        # 1. Prefer gpiozero (uses lgpio on Debian 13 / kernel 6.12 cleanly)
        try:
            from gpiozero import OutputDevice  # type: ignore

            self._device = OutputDevice(self.pin, initial_value=bool(initial_high))
            self._backend = "gpiozero"
            logger.info("GPIO%d initialized via gpiozero", self.pin)
            return
        except Exception:
            pass

        # 2. Try lgpio directly (Debian 13 / kernel 6.12 native chip interface)
        try:
            import lgpio  # type: ignore

            handle = lgpio.gpiochip_open(0)
            lgpio.gpio_claim_output(handle, self.pin, 1 if initial_high else 0)
            self._device = (lgpio, handle)
            self._backend = "lgpio"
            logger.info("GPIO%d initialized via lgpio", self.pin)
            return
        except Exception:
            pass

        # 3. Fallback to RPi.GPIO (older Bullseye / Bookworm devices)
        try:
            import RPi.GPIO as GPIO  # type: ignore

            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            GPIO.setup(self.pin, GPIO.OUT, initial=GPIO.HIGH if initial_high else GPIO.LOW)
            self._device = GPIO
            self._backend = "rpi_gpio"
            logger.info("GPIO%d initialized via RPi.GPIO", self.pin)
            return
        except Exception as exc:
            logger.warning("GPIO%d running in mock/no-op mode (no GPIO backend available): %s", self.pin, exc)
            self._backend = "noop"

    def write(self, high):
        val = bool(high)
        if self._backend == "gpiozero":
            if val:
                self._device.on()
            else:
                self._device.off()
        elif self._backend == "lgpio":
            lgpio_mod, handle = self._device
            lgpio_mod.gpio_write(handle, self.pin, 1 if val else 0)
        elif self._backend == "rpi_gpio":
            self._device.output(self.pin, self._device.HIGH if val else self._device.LOW)
        self._state = val

    def close(self):
        try:
            if self._backend == "gpiozero" and self._device is not None:
                self._device.off()
                self._device.close()
            elif self._backend == "lgpio" and self._device is not None:
                lgpio_mod, handle = self._device
                lgpio_mod.gpio_write(handle, self.pin, 0)
                lgpio_mod.gpiochip_close(handle)
            elif self._backend == "rpi_gpio" and self._device is not None:
                self._device.output(self.pin, self._device.LOW)
                self._device.cleanup(self.pin)
        except Exception as exc:
            logger.warning("Error cleaning up GPIO%d: %s", self.pin, exc)
        finally:
            self._device = None


class fan:
    def __init__(self, config=None, pin_driver=None):
        cfg = config or {}
        self.GPIO = int(cfg["GPIO"])
        self.name = cfg["name"]
        self.triggerTemperature = float(cfg["tempstart"])
        self.stopTemperature = float(cfg["tempstop"])
        self.hysterisis = self.triggerTemperature - self.stopTemperature

        raw_hum_start = cfg.get("humiditystart")
        if raw_hum_start is not None:
            self.triggerHumidity = float(raw_hum_start)
            self.stopHumidity = float(cfg.get("humiditystop", self.triggerHumidity - 3.0))
            self.humidityDuration = max(0.0, float(cfg.get("humidityduration", 300.0)))
        else:
            self.triggerHumidity = None
            self.stopHumidity = None
            self.humidityDuration = 300.0

        self._lock = threading.Lock()
        self._pin = pin_driver if pin_driver is not None else OutputPin(self.GPIO, initial_high=False)
        self.fanOn = None
        self._temp_demand = False
        self._humidity_demand = False
        self._humidity_high_since = None
        self._pause_count = 0
        self._resume_manual = False
        self._cleaned_up = False
        self.logData = {"status": "unknown"}

        if self.triggerHumidity is not None:
            logger.info(
                "Fan '%s' initialized on GPIO%d (temp on > %.1fC, off < %.1fC; humidity on > %.1f%% for %.0fs, off < %.1f%%)",
                self.name,
                self.GPIO,
                self.triggerTemperature,
                self.stopTemperature,
                self.triggerHumidity,
                self.humidityDuration,
                self.stopHumidity,
            )
        else:
            logger.info(
                "Fan '%s' initialized on GPIO%d (on > %.1fC, off < %.1fC)",
                self.name,
                self.GPIO,
                self.triggerTemperature,
                self.stopTemperature,
            )

    @property
    def is_paused(self):
        with self._lock:
            return self._pause_count > 0

    def _apply_demand_locked(self, reason):
        desired = self._temp_demand or self._humidity_demand or self._resume_manual
        if self._pause_count > 0:
            if self.fanOn is True:
                self._pin.write(False)
                self.fanOn = False
            if desired:
                self.logData = {"status": "paused"}
                logger.info("%s: fan '%s' activation deferred while paused", reason, self.name)
            return
        if desired:
            if self.fanOn is not True:
                logger.info("%s: turning ON fan '%s'", reason, self.name)
                self._pin.write(True)
                self.fanOn = True
                self.logData = {"status": "on"}
        else:
            if self.fanOn is not False:
                logger.info("%s: turning OFF fan '%s'", reason, self.name)
                self._pin.write(False)
                self.fanOn = False
                self.logData = {"status": "off"}

    def pause(self, reason="long exposure"):
        """Pause fan operation (e.g. during a long camera exposure).

        Returns True if the fan was actively spinning when paused, False otherwise.
        """
        with self._lock:
            if self._cleaned_up:
                return False
            was_running = self.fanOn is True
            if self._pause_count == 0:
                self._resume_manual = was_running and not (self._temp_demand or self._humidity_demand)
            self._pause_count += 1
            if was_running:
                logger.info("Pausing fan '%s' (%s)", self.name, reason)
                self._pin.write(False)
                self.fanOn = False
                self.logData = {"status": "paused"}
            return was_running

    def resume(self, reason="exposure complete"):
        """Release one pause lock and restore fan state if demand is active.

        Returns True if the fan is running after resume, False otherwise.
        """
        with self._lock:
            if self._pause_count == 0:
                return False
            self._pause_count -= 1
            if self._pause_count > 0 or self._cleaned_up:
                return False
            should_run = self._temp_demand or self._humidity_demand or self._resume_manual
            self._resume_manual = False
            if should_run:
                if self.fanOn is not True:
                    logger.info("Resuming fan '%s' (%s)", self.name, reason)
                    self._pin.write(True)
                    self.fanOn = True
                    self.logData = {"status": "on"}
                return True
            if self.logData.get("status") == "paused":
                self.logData = {"status": "off"}
            return False

    @contextlib.contextmanager
    def paused(self, reason="long exposure"):
        was_running = self.pause(reason=reason)
        try:
            yield was_running
        finally:
            self.resume()

    def checkFan(self, temp):
        if temp is None or temp <= -100:
            # Never act on invalid/sentinel sensor readings
            return
        with self._lock:
            if temp > self.triggerTemperature:
                self._temp_demand = True
                self._apply_demand_locked(f"Temperature {temp:.1f}C > {self.triggerTemperature:.1f}C")
            elif temp < self.stopTemperature:
                if self._temp_demand and self._humidity_demand:
                    logger.info(
                        "Temperature %.1fC < %.1fC for fan '%s'; temperature demand cleared (humidity keeping fan ON)",
                        temp,
                        self.stopTemperature,
                        self.name,
                    )
                self._temp_demand = False
                self._apply_demand_locked(f"Temperature {temp:.1f}C < {self.stopTemperature:.1f}C")

    def checkHumidity(self, humidity, now=None):
        if self.triggerHumidity is None:
            return
        if humidity is None or humidity < 0.0 or humidity > 105.0:
            # Never act on invalid/sentinel sensor readings
            return
        t_now = time.monotonic() if now is None else float(now)
        with self._lock:
            if humidity > self.triggerHumidity:
                if self._humidity_high_since is None:
                    self._humidity_high_since = t_now
                    logger.info(
                        "Humidity %.1f%% > %.1f%% for fan '%s'; starting %.0fs sustain timer",
                        humidity,
                        self.triggerHumidity,
                        self.name,
                        self.humidityDuration,
                    )
                elapsed = t_now - self._humidity_high_since
                if elapsed >= self.humidityDuration:
                    self._humidity_demand = True
                    self._apply_demand_locked(
                        f"Humidity {humidity:.1f}% > {self.triggerHumidity:.1f}% for {elapsed:.0f}s"
                    )
            else:
                if self._humidity_high_since is not None and not self._humidity_demand:
                    logger.info(
                        "Humidity %.1f%% <= %.1f%% for fan '%s'; resetting sustain timer",
                        humidity,
                        self.triggerHumidity,
                        self.name,
                    )
                self._humidity_high_since = None
                if humidity < self.stopHumidity:
                    if self._humidity_demand and self._temp_demand:
                        logger.info(
                            "Humidity %.1f%% < %.1f%% for fan '%s'; humidity demand cleared (temperature keeping fan ON)",
                            humidity,
                            self.stopHumidity,
                            self.name,
                        )
                    self._humidity_demand = False
                    self._apply_demand_locked(f"Humidity {humidity:.1f}% < {self.stopHumidity:.1f}%")

    def on(self):
        with self._lock:
            if self._cleaned_up:
                return
            if self._pause_count > 0:
                self._resume_manual = True
                self.logData = {"status": "paused"}
                return
            self._pin.write(True)
            self.fanOn = True
            self.logData = {"status": "on"}

    def off(self):
        with self._lock:
            self._resume_manual = False
            self._pin.write(False)
            self.fanOn = False
            self.logData = {"status": "off"}

    def flip(self):
        with self._lock:
            if self._cleaned_up:
                return
            if self._pause_count > 0:
                self._resume_manual = not self._resume_manual
                return
            if self.fanOn:
                self._resume_manual = False
                self._pin.write(False)
                self.fanOn = False
                self.logData = {"status": "off"}
            else:
                self._pin.write(True)
                self.fanOn = True
                self.logData = {"status": "on"}

    def cleanup(self):
        with self._lock:
            if self._cleaned_up:
                return
            self._cleaned_up = True
            self._temp_demand = False
            self._humidity_demand = False
            self._humidity_high_since = None
            self._pause_count = 0
            self._resume_manual = False
            self._pin.close()
            self.fanOn = False
            self.logData = {"status": "off"}
