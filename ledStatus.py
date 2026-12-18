#!/usr/bin/env python3
import argparse
import json
import logging
import signal
import sys
import threading

from fans import OutputPin

PATTERNS = {
    "heartbeat": [(1, 0.02), (0, 7.0)],
    "error": [(1, 0.05), (0, 0.15)],
    "off": [(0, 5.0)],
    "on": [(1, 5.0)],
}


def setup_logger(as_service: bool) -> logging.Logger:
    log = logging.getLogger("skywatch.led")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    if as_service:
        try:
            from systemd import journal  # type: ignore

            handler_cls = getattr(journal, "JournalHandler", None) or getattr(journal, "JournaldLogHandler", None)
            if handler_cls is not None:
                log.addHandler(handler_cls())
                return log
        except (ImportError, AttributeError):
            pass
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(handler)
    return log


def read_pattern_name(led_file: str, default: str = "heartbeat") -> str:
    try:
        with open(led_file, "rt", encoding="utf-8") as fh:
            name = fh.readline().strip()
        if name in PATTERNS:
            return name
    except OSError:
        pass
    return default


def main():
    parser = argparse.ArgumentParser(description="Controls the LED status light.")
    parser.add_argument("-t", "--cadence", type=float, default=5.0, help="Poll cadence in seconds.")
    parser.add_argument("-s", "--service", action="store_true", default=False, help="Run as systemd service.")
    parser.add_argument("-c", "--config", type=str, required=True, help="Config file.")
    args = parser.parse_args()

    log = setup_logger(args.service)
    with open(args.config, "rt", encoding="utf-8") as fh:
        cfg = json.load(fh)

    led_file = cfg.get("ledFile", "/var/log/skywatch/status.led")
    pin_id = int(cfg["ledPIN"])
    pin = OutputPin(pin_id, initial_high=False)

    stop_event = threading.Event()
    pattern_lock = threading.Lock()
    current_name = read_pattern_name(led_file, default="heartbeat")
    current_pattern = PATTERNS[current_name]
    log.info("Starting LED status service on GPIO%d (initial=%s)", pin_id, current_name)

    def _blink_loop():
        while not stop_event.is_set():
            with pattern_lock:
                steps = list(current_pattern)
            for state, duration in steps:
                if stop_event.is_set():
                    break
                pin.write(state == 1)
                if stop_event.wait(duration):
                    break

    def _handle_stop(sig, frame):
        log.info("Stopping LED status service (signal %s)", sig)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    blinker = threading.Thread(name="led-blinker", target=_blink_loop, daemon=True)
    blinker.start()

    try:
        while not stop_event.wait(args.cadence):
            next_name = read_pattern_name(led_file, default=current_name)
            if next_name != current_name:
                with pattern_lock:
                    current_name = next_name
                    current_pattern = PATTERNS[next_name]
                log.info("Changed LED pattern to '%s'", next_name)
    finally:
        stop_event.set()
        blinker.join(timeout=3)
        pin.close()


if __name__ == "__main__":
    main()
