import logging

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
        self._pin = pin_driver if pin_driver is not None else OutputPin(self.GPIO, initial_high=False)
        self.fanOn = None
        self.logData = {"status": "unknown"}
        logger.info(
            "Fan '%s' initialized on GPIO%d (on > %.1fC, off < %.1fC)",
            self.name,
            self.GPIO,
            self.triggerTemperature,
            self.stopTemperature,
        )

    def checkFan(self, temp):
        if temp is None or temp <= -100:
            # Never act on invalid/sentinel sensor readings
            return
        if temp > self.triggerTemperature:
            if self.fanOn is not True:
                logger.info(
                    "Temperature %.1fC > %.1fC: turning ON fan '%s'",
                    temp,
                    self.triggerTemperature,
                    self.name,
                )
                self.on()
        elif temp < self.stopTemperature:
            if self.fanOn is not False:
                logger.info(
                    "Temperature %.1fC < %.1fC: turning OFF fan '%s'",
                    temp,
                    self.stopTemperature,
                    self.name,
                )
                self.off()

    def on(self):
        self._pin.write(True)
        self.fanOn = True
        self.logData = {"status": "on"}

    def off(self):
        self._pin.write(False)
        self.fanOn = False
        self.logData = {"status": "off"}

    def flip(self):
        if self.fanOn:
            self.off()
        else:
            self.on()

    def cleanup(self):
        self._pin.close()
        self.fanOn = False
        self.logData = {"status": "off"}
