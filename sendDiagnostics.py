#!/usr/bin/env python3
import argparse
import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid

import requests

from netclient import NetClient, load_api_token


def setup_logger(as_service: bool) -> logging.Logger:
    log = logging.getLogger("skywatch.diagnostics")
    log.setLevel(logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    log.addHandler(stream)

    if as_service:
        log_path = "/var/log/skywatch/diagnostic.log"
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            rotating = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
            rotating.setFormatter(fmt)
            log.addHandler(rotating)
        except OSError:
            pass
    return log


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(3.0)
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return "unknown"


def get_public_ip() -> str:
    for url in ("https://api.ipify.org?format=json", "http://rashley.eu/ip"):
        try:
            resp = requests.get(url, timeout=(5, 10))
            try:
                if resp.status_code == 200:
                    data = resp.json()
                    ip = data.get("ip") or data.get("publicIP")
                    if ip:
                        return str(ip)
            finally:
                resp.close()
        except Exception:
            continue
    return "unknown"


def get_wifi_ssid() -> str:
    # Works on Debian 13 (iw / nmcli) and older Raspberry Pi OS (iwgetid) without sudo
    commands = [
        (["iwgetid", "-r"], lambda out: out.strip()),
        (["iw", "dev", "wlan0", "link"], lambda out: _parse_iw_ssid(out)),
        (["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"], lambda out: _parse_nmcli_ssid(out)),
    ]
    for cmd, parser in commands:
        if not shutil.which(cmd[0]):
            continue
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
            if res.returncode == 0:
                ssid = parser(res.stdout)
                if ssid:
                    return ssid
        except Exception:
            continue
    return "none"


def _parse_iw_ssid(output: str) -> str:
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("SSID:"):
            return line.split("SSID:", 1)[1].strip()
    return ""


def _parse_nmcli_ssid(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("yes:"):
            return line.split("yes:", 1)[1].strip()
    return ""


def collect_diagnostics() -> dict:
    now = datetime.datetime.now(datetime.timezone.utc)
    hostname = socket.gethostname()
    mac = ":".join(f"{(uuid.getnode() >> ele) & 0xFF:02x}" for ele in range(0, 48, 8))[::-1]
    # Re-format cleanly in standard MSB order
    node_int = uuid.getnode()
    mac = ":".join(f"{(node_int >> shift) & 0xFF:02x}" for shift in range(40, -1, -8))

    uptime_seconds = 0.0
    try:
        with open("/proc/uptime", "rt", encoding="utf-8") as fh:
            uptime_seconds = float(fh.readline().split()[0])
    except OSError:
        pass

    total, used, free = shutil.disk_usage("/")

    cpu_temp = None
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "rt", encoding="utf-8") as fh:
            cpu_temp = round(float(fh.readline().strip()) / 1000.0, 2)
    except OSError:
        pass

    os_version = "unknown"
    try:
        with open("/proc/version", "rt", encoding="utf-8") as fh:
            os_version = fh.readline().strip()
    except OSError:
        pass

    return {
        "datetimeutc": now.strftime("%Y-%m-%d %H:%M:%S+00:00"),
        "hostname": hostname,
        "localip": get_local_ip(),
        "publicIP": get_public_ip(),
        "SSID": get_wifi_ssid(),
        "macaddress": mac,
        "uptime": uptime_seconds,
        "disktotal": total // (2**30),
        "diskused": used // (2**30),
        "diskfree": free // (2**30),
        "cputemp": cpu_temp if cpu_temp is not None else -999,
        "osversion": os_version,
    }


def main():
    parser = argparse.ArgumentParser(description="Reports diagnostic information to skyWATCH server.")
    parser.add_argument("-c", "--config", type=str, default="meteopi.cfg", help="Config file.")
    parser.add_argument("-w", "--wait", action="store_true", default=False, help="Wait 60s before sending.")
    parser.add_argument("-s", "--service", action="store_true", default=False, help="Log to rotating file.")
    parser.add_argument("-l", "--local", action="store_true", default=False, help="Use localURL from config.")
    args = parser.parse_args()

    log = setup_logger(args.service)
    if args.wait:
        time.sleep(60)

    with open(args.config, "rt", encoding="utf-8") as fh:
        cfg = json.load(fh)

    base_url = cfg["localURL"] if args.local else cfg["diagnosticServer"]
    upload_url = f"{base_url.rstrip('/')}/diagnostics"

    diagnostics = collect_diagnostics()
    log.info("Collected diagnostics for host '%s' (diskfree=%sGB)", diagnostics["hostname"], diagnostics["diskfree"])

    client = NetClient(token=load_api_token(cfg))
    try:
        ok = client.post_form(upload_url, diagnostics)
        if not ok:
            log.error("Failed to upload diagnostics to %s", upload_url)
            sys.exit(1)
        log.info("Diagnostics uploaded successfully to %s", upload_url)
    finally:
        client.close()


if __name__ == "__main__":
    main()
