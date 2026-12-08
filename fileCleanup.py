#!/usr/bin/env python3
import argparse
import json
import logging
import os
import shutil
import sys
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("skywatch.cleanup")


def cleanup_directory(directory: str, max_age_days: float, dry_run: bool = False) -> int:
    if not os.path.isdir(directory):
        logger.warning("Directory does not exist, skipping: %s", directory)
        return 0

    now = time.time()
    cutoff = max_age_days * 86400.0
    removed = 0

    for entry in os.scandir(directory):
        if not entry.is_file(follow_symlinks=False):
            continue
        try:
            age_seconds = now - entry.stat().st_mtime
            if age_seconds > cutoff:
                if dry_run:
                    logger.info("[DRY RUN] Would delete %s (%.1f days old)", entry.path, age_seconds / 86400.0)
                else:
                    os.remove(entry.path)
                    logger.info("Deleted %s (%.1f days old)", entry.path, age_seconds / 86400.0)
                removed += 1
        except OSError as exc:
            logger.warning("Failed to inspect/remove %s: %s", entry.path, exc)
    return removed


def enforce_min_free_gb(directories, min_free_gb: float, dry_run: bool = False) -> int:
    if min_free_gb <= 0:
        return 0
    free_gb = shutil.disk_usage("/").free / (2**30)
    if free_gb >= min_free_gb:
        return 0

    logger.warning("Low disk space (%.2f GB free < %.2f GB); pruning oldest camera files", free_gb, min_free_gb)
    candidates = []
    for d in directories:
        if not os.path.isdir(d):
            continue
        for entry in os.scandir(d):
            if entry.is_file(follow_symlinks=False):
                try:
                    candidates.append((entry.stat().st_mtime, entry.path))
                except OSError:
                    continue

    candidates.sort(key=lambda item: item[0])
    removed = 0
    for _, path in candidates:
        if shutil.disk_usage("/").free / (2**30) >= min_free_gb:
            break
        try:
            if dry_run:
                logger.info("[DRY RUN] Emergency delete %s", path)
            else:
                os.remove(path)
                logger.info("Emergency deleted %s", path)
            removed += 1
        except OSError as exc:
            logger.warning("Emergency delete failed for %s: %s", path, exc)
    return removed


def directories_from_config(config_path: str):
    with open(config_path, "rt", encoding="utf-8") as fh:
        cfg = json.load(fh)
    dirs = []
    cam = cfg.get("camera", {})
    proc = cfg.get("processor", {})
    for candidate in (
        cam.get("outputpath"),
        cam.get("JSONpath"),
        proc.get("processedpath"),
        proc.get("webPath"),
    ):
        if candidate and candidate not in dirs:
            dirs.append(candidate)
    return dirs


def main():
    parser = argparse.ArgumentParser(description="Removes old skyWATCH image/json files and enforces free space.")
    parser.add_argument("paths", nargs="*", help="One or more folders to clean up.")
    parser.add_argument("-c", "--config", type=str, default=None, help="Read camera directories from config file.")
    parser.add_argument("-d", "--days", type=float, default=5.0, help="Delete files older than N days (default 5).")
    parser.add_argument("--min-free-gb", type=float, default=2.0, help="Prune oldest files if free GB falls below threshold.")
    parser.add_argument("-l", "--list", action="store_true", default=False, help="Dry run (list files without deleting).")
    args = parser.parse_args()

    target_dirs = list(args.paths)
    if args.config:
        target_dirs.extend(directories_from_config(args.config))

    if not target_dirs:
        parser.error("Provide at least one path or -c/--config")

    total_removed = 0
    for directory in target_dirs:
        total_removed += cleanup_directory(directory, args.days, dry_run=args.list)

    total_removed += enforce_min_free_gb(target_dirs, args.min_free_gb, dry_run=args.list)
    logger.info("Cleanup finished (%d files %s)", total_removed, "matched" if args.list else "deleted")


if __name__ == "__main__":
    main()
