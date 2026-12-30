#!/usr/bin/env python3

# Copyright (c) 2026 Battelle Energy Alliance, LLC. All rights reserved.

import fcntl
import logging
import magic
import os
import re
import subprocess
import sys
import time
from tempfile import gettempdir
from subprocess import DEVNULL
from typing import List, Tuple, Optional, Any

from malcolm_utils import LoadFileIfJson, deep_get, set_logging, get_verbosity_env_var_count

# --------------------------------------------------------------------
# Configuration and globals
# --------------------------------------------------------------------

lock_filename = os.path.join(gettempdir(), f'{os.path.basename(__file__)}.lock')

filebeat_registry_filenames = [
    os.getenv('FILEBEAT_REGISTRY_FILE', "/usr/share/filebeat-logs/data/registry/filebeat/log.json"),
    os.getenv('FILEBEAT_REDIS_REGISTRY_FILE', "/usr/share/filebeat-zeek-files-logs/data/registry/filebeat/log.json"),
]

zeek_dir = os.path.join(os.getenv('FILEBEAT_ZEEK_DIR', "/zeek/"), '')
zeek_live_dir = os.path.join(zeek_dir, "live/logs/")
zeek_current_dir = os.path.join(zeek_dir, "current/")
zeek_processed_dir = os.path.join(zeek_dir, "processed/")

suricata_dir = os.path.join(os.getenv('FILEBEAT_SURICATA_LOG_PATH', "/suricata/"), '')

filescan_dir = os.path.join(os.getenv('FILEBEAT_FILESCAN_LOG_PATH', "/filescan/"), '')

# We're only able to do this pruning because we're forwarding the logs along to Logstash
#   so they're not needed here anymore. If we're *not* forwarding, we can't delete them
#   based on age like that.


def _env_count(name: str) -> int:
    """A non-negative integer from the environment; 0 (unused) if it's missing or invalid."""
    try:
        return max(0, int(os.getenv(name, "0") or "0"))
    except ValueError:
        return 0


if (os.getenv('MALCOLM_PROFILE') == 'hedgehog') and not os.getenv('LOGSTASH_HOST'):
    clean_log_seconds = 0
    clean_zip_seconds = 0
    max_zeek_files = 0
    max_suricata_files = 0
else:
    clean_log_seconds = int(os.getenv('LOG_CLEANUP_MINUTES', "30")) * 60
    clean_zip_seconds = int(os.getenv('ZIP_CLEANUP_MINUTES', "120")) * 60
    # Limits on the number of files kept regardless of age (0 = no limit). Once a directory holds
    #   more, the oldest files that filebeat is done with are removed until it's back at the limit.
    #   Large file counts make container startup ownership checks slow.
    max_zeek_files = _env_count('LOG_CLEANUP_MAX_ZEEK_FILES')
    max_suricata_files = _env_count('LOG_CLEANUP_MAX_SURICATA_FILES')

# The file count limits never remove a file modified more recently than this, so filebeat has
#   time to start reading a new file (after which its registry entry protects it).
count_cleanup_min_age_seconds = 300

now_time = time.time()

_LOG_MIME_TYPES = (
    "application/json",
    "application/x-ndjson",
    "text/html",
    "text/plain",
    "text/x-file",
)

_ARCHIVE_MIME_TYPES = (
    "application/gzip",
    "application/vnd.rar",
    "application/x-7z-compressed",
    "application/x-bzip2",
    "application/x-cpio",
    "application/x-gzip",
    "application/x-lzip",
    "application/x-lzma",
    "application/x-rar",
    "application/x-rar-compressed",
    "application/x-tar",
    "application/x-xz",
    "application/zip",
    "application/x-ms-evtx",
)

_LOG_FILE_TYPE_PATTERNS = [
    re.compile(r'^MS\s+Windows.*Event\s+Log', re.IGNORECASE),
    re.compile(r'\b(JSON|ASCII)\s+text\b', re.IGNORECASE),
]

_ARCHIVE_FILE_TYPE_PATTERNS = [
    re.compile(r'\b(archive|compressed)\s+data\b', re.IGNORECASE),
]

# --------------------------------------------------------------------
# Helper functions
# --------------------------------------------------------------------


def silent_remove(filename: str) -> None:
    """Remove a file, link, or directory without raising exceptions."""
    try:
        if os.path.isfile(filename) or os.path.islink(filename):
            os.remove(filename)
        elif os.path.isdir(filename):
            os.rmdir(filename)
    except OSError:
        pass


def check_file(
    filename: str,
    fb_files: List[Tuple[int, int]],
    check_logs: bool = True,
    check_archives: bool = True,
    over_count_limit: bool = False,
) -> bool:
    """Check if a file can be deleted based on age, type, and registry usage, and delete it if so.

    With over_count_limit the file is being removed to bring a directory back under its file
    count limit, so it's removed regardless of LOG_CLEANUP_MINUTES/ZIP_CLEANUP_MINUTES (but only
    if it's older than count_cleanup_min_age_seconds). Returns True if the file was removed.
    """
    try:
        # first check to see if it's in the filebeat registry
        file_stat = os.stat(filename)
        if (file_stat.st_dev, file_stat.st_ino) in fb_files:
            # It's still in the filebeat registry.
            return False

        log_time = os.path.getmtime(filename)
        last_use_time = now_time - log_time
        if over_count_limit:
            if last_use_time < count_cleanup_min_age_seconds:
                return False
        elif last_use_time < min(clean_log_seconds, clean_zip_seconds):
            # Too new to remove regardless of type.
            return False

        # now see if the file is in use by any other process in the system
        fuser_proc = subprocess.run(["fuser", "-s", filename], stdout=DEVNULL, stderr=DEVNULL)
        if fuser_proc.returncode == 0:
            # The file is in use by another process.
            return False

        # get the file type (treat zero-length files as log files)
        clean_seconds = 0
        do_log_check = check_logs and (over_count_limit or clean_log_seconds > 0)
        do_archive_check = check_archives and (over_count_limit or clean_zip_seconds > 0)
        file_mime_type = magic.from_file(filename, mime=True)
        file_type = None
        if do_log_check and ((file_stat.st_size == 0) or (file_mime_type in _LOG_MIME_TYPES)):
            clean_seconds = clean_log_seconds
        elif do_archive_check and (file_mime_type in _ARCHIVE_MIME_TYPES):
            clean_seconds = clean_zip_seconds
        else:
            # mime type didn't match, fall back to the non-MIME file magic description
            # e.g., "application/octet-stream" vs "MS Windows Vista Event Log""
            file_type = magic.from_file(filename, mime=False)
            if do_log_check and any(p.search(file_type) for p in _LOG_FILE_TYPE_PATTERNS):
                clean_seconds = clean_log_seconds
            elif do_archive_check and any(p.search(file_type) for p in _ARCHIVE_FILE_TYPE_PATTERNS):
                clean_seconds = clean_zip_seconds
            else:
                # not a file we're going to be messing with
                logging.debug(f"Ignoring {filename} of type {file_type} ({file_mime_type})")
                return False

        if over_count_limit:
            # this is a closed file of a type we clean up, and its directory has too many files
            silent_remove(filename)
            logging.debug(
                f'Removed file "{filename}" over the file count limit ({file_type or file_mime_type}, used {last_use_time:.0f} seconds ago)'
            )
            return not os.path.lexists(filename)

        if (clean_seconds > 0) and (last_use_time >= clean_seconds):
            # this is a closed file that is old, so delete it
            silent_remove(filename)
            logging.info(
                f'Removed old file "{filename}" ({file_type or file_mime_type}, used {last_use_time:.0f} seconds ago)'
            )
            return True

    except FileNotFoundError:
        # file's already gone, oh well
        pass

    except Exception as e:
        logging.error(f"{type(e).__name__} for '{filename}': {e}")

    return False


def list_files_in_dir(base_dir: str, sort_by_age: bool = False) -> List[str]:
    """Recursively list all files in a directory."""
    if not os.path.isdir(base_dir):
        return []
    files = [os.path.join(root, f) for root, _, filenames in os.walk(base_dir) for f in filenames]
    return sorted(files, key=os.path.getmtime) if sort_by_age else files


def load_filebeat_registries(registry_paths: List[str]) -> List[Tuple[int, int]]:
    """Load the filebeat registry file(s) and extract (device, inode) tuples."""
    fb_files = []

    for registry_path in registry_paths:
        if not os.path.isfile(registry_path):
            continue
        try:
            with open(registry_path) as f:
                fb_reg = LoadFileIfJson(f, attemptLines=True)
        except Exception as e:
            logging.error(f"Failed to load filebeat registry: {e}")
            continue

        if isinstance(fb_reg, dict):
            fb_reg = [fb_reg]
        if fb_reg:
            for entry in fb_reg:
                device = deep_get(entry, ['v', 'FileStateOS', 'device'])
                inode = deep_get(entry, ['v', 'FileStateOS', 'inode'])
                if device is not None and inode is not None:
                    fb_files.append((int(device), int(inode)))

    return fb_files


def process_files(
    files: List[str],
    fb_files: List[Tuple[int, int]],
    check_logs: bool = True,
    check_archives: bool = True,
    label: str = "",
) -> None:
    """Run check_file() on a batch of files and log processing statistics."""
    if not files:
        return
    start = time.time()
    for file in files:
        check_file(file, fb_files=fb_files, check_logs=check_logs, check_archives=check_archives)
    duration = time.time() - start
    if duration > 0:
        rate = len(files) / duration
        logging.debug(f"Checked {len(files)} {label} files at a rate of {rate:.0f} files/second.")
    else:
        logging.debug(f"Checked {len(files)} {label} files.")


def _mtime_or_zero(filename: str) -> float:
    try:
        return os.path.getmtime(filename)
    except OSError:
        return 0.0


def enforce_max_files(
    groups: List[Tuple[str, bool, bool]],
    max_files: int,
    fb_files: List[Tuple[int, int]],
    label: str = "",
) -> None:
    """Remove the oldest files until the directories in groups together hold no more than max_files.

    groups is a list of (directory, check_logs, check_archives). Every file counts toward the
    limit, but only files check_file() may remove (closed, not in the filebeat registry, of a type
    cleaned up in that directory, and older than count_cleanup_min_age_seconds) are removed.
    """
    if max_files <= 0:
        return
    candidates = []
    for directory, check_logs, check_archives in groups:
        for filename in list_files_in_dir(directory):
            candidates.append((_mtime_or_zero(filename), filename, check_logs, check_archives))
    excess = len(candidates) - max_files
    if excess <= 0:
        logging.debug(f"{len(candidates)} {label} files, within the limit of {max_files}.")
        return
    candidates.sort()
    removed = 0
    for _, filename, check_logs, check_archives in candidates:
        if removed >= excess:
            break
        if check_file(filename, fb_files, check_logs=check_logs, check_archives=check_archives, over_count_limit=True):
            removed += 1
    message = f"Removed {removed} of the oldest {label} files to stay within the limit of {max_files} ({len(candidates) - removed} remain)"
    if removed < excess:
        logging.warning(f"{message}; the rest are still in use, too new, or not log files")
    else:
        logging.info(message)


def cleanup_dead_symlinks(directory: str) -> None:
    """Remove dead symlinks within a directory."""
    if not os.path.isdir(directory):
        return
    for entry in os.listdir(directory):
        path = os.path.join(directory, entry)
        if os.path.islink(path) and not os.path.exists(path):
            silent_remove(path)
            logging.info(f'Removed dead symlink "{path}"')


def cleanup_empty_dirs(base_dirs: List[str], clean_dir_seconds: int) -> None:
    """Remove empty directories older than clean_dir_seconds."""
    candidate_dirs = []
    for base_dir in base_dirs:
        if not os.path.isdir(base_dir):
            continue
        for root, dirs, _ in os.walk(base_dir, topdown=False):
            for d in dirs:
                candidate_dirs.append(os.path.join(root, d))

    candidate_dirs = list(set(candidate_dirs))
    candidate_dirs.sort(key=len, reverse=True)
    candidate_dirs_times = zip(candidate_dirs, [os.path.getmtime(dir_to_rm) for dir_to_rm in candidate_dirs])
    for dir_to_rm, dir_time in candidate_dirs_times:
        dir_age = now_time - dir_time
        if dir_age >= clean_dir_seconds:
            try:
                os.rmdir(dir_to_rm)
                logging.info(f'Removed empty directory "{dir_to_rm}" (used {dir_age} seconds ago)')
            except OSError:
                pass


def prune_files() -> None:
    """Main cleanup logic: prune Zeek and Suricata logs, remove old dirs and symlinks."""
    age_cleanup = (clean_log_seconds > 0) or (clean_zip_seconds > 0)
    if not age_cleanup:
        if (max_zeek_files > 0) or (max_suricata_files > 0):
            fb_files = load_filebeat_registries(filebeat_registry_filenames)
            enforce_max_files(
                [(zeek_processed_dir, True, True), (zeek_live_dir, False, True)], max_zeek_files, fb_files, "Zeek"
            )
            enforce_max_files([(suricata_dir, True, False)], max_suricata_files, fb_files, "Suricata")
        return

    fb_files = load_filebeat_registries(filebeat_registry_filenames)

    # look for regular Zeek files in the processed/ directory
    zeek_found = list_files_in_dir(zeek_processed_dir)
    logging.debug(f"Found {len(zeek_found)} Zeek processed files to consider.")

    # look for rotated files from live zeek instance
    zeek_rotated = list_files_in_dir(zeek_live_dir)
    logging.debug(f"Found {len(zeek_rotated)} Zeek live files to consider.")

    process_files(zeek_found, fb_files, check_logs=True, check_archives=True, label="Zeek processed")
    process_files(zeek_rotated, fb_files, check_logs=False, check_archives=True, label="Zeek live")

    # clean up any broken symlinks in the Zeek current/ directory
    cleanup_dead_symlinks(zeek_current_dir)

    # check the suricata logs (live and otherwise) as well
    suricata_files = list_files_in_dir(suricata_dir)
    logging.debug(f"Found {len(suricata_files)} Suricata files to consider.")
    process_files(suricata_files, fb_files, check_logs=True, check_archives=False, label="Suricata")

    # then, if there are still more files than the limits allow, remove the oldest regardless of age
    enforce_max_files([(zeek_processed_dir, True, True), (zeek_live_dir, False, True)], max_zeek_files, fb_files, "Zeek")
    enforce_max_files([(suricata_dir, True, False)], max_suricata_files, fb_files, "Suricata")

    # check the filescan logs
    filescan_files = list_files_in_dir(filescan_dir, sort_by_age=True)
    if filescan_files:
        # filescan_files is sorted oldest to newest; don't consider the newest file for deletion
        filescan_files.pop()
    logging.debug(f"Found {len(filescan_files)} filescan files to consider.")
    process_files(filescan_files, fb_files, check_logs=True, check_archives=False, label="Filescan")

    # clean up any old and empty directories in Zeek processed/ and suricata non-live directories
    clean_dir_seconds = min(i for i in (clean_log_seconds, clean_zip_seconds) if i > 0)
    cleanup_empty_dirs([zeek_processed_dir, filescan_dir, suricata_dir], clean_dir_seconds)

    logging.debug("Finished pruning files.")


def main() -> None:
    """Entry point: acquire lock, perform cleanup, and release lock."""
    set_logging(
        os.getenv("FILEBEAT_CLEANUP_LOGLEVEL", ""),
        get_verbosity_env_var_count("FILEBEAT_CLEANUP_VERBOSITY"),
        set_traceback_limit=True,
        logfmt='%(message)s',
    )

    # Keep the pathname stable so all runners lock the same inode.
    with open(lock_filename, 'a') as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except IOError:
            return
        else:
            prune_files()


if __name__ == '__main__':
    main()
