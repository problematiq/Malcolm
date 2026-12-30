"""LOG_CLEANUP_MAX_ZEEK_FILES and LOG_CLEANUP_MAX_SURICATA_FILES in clean-processed-folder.py."""

import gzip
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'filebeat/scripts/clean-processed-folder.py'
NOW = 1760010000


def load(monkeypatch, **env):
    for name in ('LOG_CLEANUP_MAX_ZEEK_FILES', 'LOG_CLEANUP_MAX_SURICATA_FILES', 'MALCOLM_PROFILE', 'LOGSTASH_HOST'):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location('cleanup_max_files', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_log(path, age):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('Example plaintext log record for isolated cleanup test.\n')
    os.utime(path, (NOW - age, NOW - age))
    return path


def make_archive(path, age):
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, 'wb') as handle:
        handle.write(b'Example compressed log record for isolated cleanup test.\n' * 50)
    os.utime(path, (NOW - age, NOW - age))
    return path


@pytest.fixture
def tree(tmp_path):
    return {
        'processed': tmp_path / 'zeek' / 'processed',
        'live': tmp_path / 'zeek' / 'live' / 'logs',
        'suricata': tmp_path / 'suricata',
        'registry': tmp_path / 'registry.json',
        'tmp': tmp_path,
    }


def setup(cleanup, monkeypatch, tree, max_zeek=0, max_suricata=0, log_minutes=60, zip_minutes=120, registered=()):
    entries = []
    for path in registered:
        st = path.stat()
        entries.append({'k': 'filebeat::logs::fixture', 'v': {'FileStateOS': {'device': st.st_dev, 'inode': st.st_ino}}})
    tree['registry'].write_text(json.dumps(entries))
    for name, value in {
        'now_time': NOW,
        'clean_log_seconds': log_minutes * 60,
        'clean_zip_seconds': zip_minutes * 60,
        'max_zeek_files': max_zeek,
        'max_suricata_files': max_suricata,
        'filebeat_registry_filenames': [str(tree['registry'])],
        'zeek_processed_dir': str(tree['processed']) + '/',
        'zeek_live_dir': str(tree['live']) + '/',
        'zeek_current_dir': str(tree['tmp'] / 'zeek' / 'current') + '/',
        'suricata_dir': str(tree['suricata']) + '/',
        'filescan_dir': str(tree['tmp'] / 'filescan') + '/',
    }.items():
        monkeypatch.setattr(cleanup, name, value)
    monkeypatch.setattr(cleanup.subprocess, 'run', Mock(return_value=Mock(returncode=1)))


def test_env_limits_are_read_and_invalid_values_mean_no_limit(monkeypatch):
    cleanup = load(monkeypatch, LOG_CLEANUP_MAX_ZEEK_FILES='5000', LOG_CLEANUP_MAX_SURICATA_FILES='abc')
    assert (cleanup.max_zeek_files, cleanup.max_suricata_files) == (5000, 0)
    cleanup = load(monkeypatch, LOG_CLEANUP_MAX_ZEEK_FILES='-3')
    assert (cleanup.max_zeek_files, cleanup.max_suricata_files) == (0, 0)


def test_hedgehog_without_logstash_never_prunes_by_count(monkeypatch):
    cleanup = load(monkeypatch, MALCOLM_PROFILE='hedgehog', LOG_CLEANUP_MAX_ZEEK_FILES='10', LOG_CLEANUP_MAX_SURICATA_FILES='10')
    assert (cleanup.max_zeek_files, cleanup.max_suricata_files) == (0, 0)


def test_oldest_zeek_files_over_the_limit_are_removed(monkeypatch, tree):
    cleanup = load(monkeypatch)
    # all younger than LOG_CLEANUP_MINUTES, so age cleanup alone keeps them
    files = [make_log(tree['processed'] / f'conn{i}.log', 3000 - i * 100) for i in range(6)]
    setup(cleanup, monkeypatch, tree, max_zeek=3)
    cleanup.prune_files()
    assert [f.exists() for f in files] == [False, False, False, True, True, True]


def test_no_limit_keeps_files_age_cleanup_would_keep(monkeypatch, tree):
    cleanup = load(monkeypatch)
    files = [make_log(tree['processed'] / f'conn{i}.log', 3000 - i * 100) for i in range(6)]
    setup(cleanup, monkeypatch, tree)
    cleanup.prune_files()
    assert all(f.exists() for f in files)


def test_registered_and_recent_files_are_kept_even_over_the_limit(monkeypatch, tree, caplog):
    cleanup = load(monkeypatch)
    registered = make_log(tree['processed'] / 'oldest-still-reading.log', 3500)
    old = [make_log(tree['processed'] / f'conn{i}.log', 3000 - i * 100) for i in range(2)]
    recent = [make_log(tree['processed'] / f'new{i}.log', 60) for i in range(3)]
    setup(cleanup, monkeypatch, tree, max_zeek=1, registered=[registered])
    caplog.set_level('INFO')
    cleanup.prune_files()
    assert registered.exists()
    assert not any(f.exists() for f in old)
    assert all(f.exists() for f in recent)
    assert 'still in use, too new, or not log files' in caplog.text


def test_live_directory_only_loses_archives_and_counts_with_processed(monkeypatch, tree):
    cleanup = load(monkeypatch)
    live_log = make_log(tree['live'] / 'current' / 'conn.log', 4000)
    archives = [make_archive(tree['live'] / '2026-12-29' / f'conn.{i}.log.gz', 3600 - i * 100) for i in range(3)]
    processed = [make_log(tree['processed'] / f'dns{i}.log', 3000 - i * 100) for i in range(2)]
    # 6 files, limit 3: the oldest removable are the 3 archives (the live log isn't removable)
    setup(cleanup, monkeypatch, tree, max_zeek=3)
    cleanup.prune_files()
    assert live_log.exists()
    assert not any(a.exists() for a in archives)
    assert all(p.exists() for p in processed)


def test_suricata_limit_is_separate_from_zeek(monkeypatch, tree):
    cleanup = load(monkeypatch)
    zeek = [make_log(tree['processed'] / f'conn{i}.log', 3000 - i * 100) for i in range(4)]
    suricata = [make_log(tree['suricata'] / 'live' / f'eve-{i}.json', 3000 - i * 100) for i in range(4)]
    setup(cleanup, monkeypatch, tree, max_suricata=1)
    cleanup.prune_files()
    assert all(f.exists() for f in zeek)
    assert [f.exists() for f in suricata] == [False, False, False, True]


def test_limits_apply_with_age_cleanup_turned_off(monkeypatch, tree):
    cleanup = load(monkeypatch)
    zeek = [make_log(tree['processed'] / f'conn{i}.log', 99999 - i * 100) for i in range(3)]
    suricata = [make_log(tree['suricata'] / f'eve-{i}.json', 99999 - i * 100) for i in range(3)]
    setup(cleanup, monkeypatch, tree, max_zeek=1, max_suricata=2, log_minutes=0, zip_minutes=0)
    cleanup.prune_files()
    assert [f.exists() for f in zeek] == [False, False, True]
    assert [f.exists() for f in suricata] == [False, True, True]


def test_age_cleanup_still_runs_first(monkeypatch, tree):
    cleanup = load(monkeypatch)
    expired = [make_log(tree['processed'] / f'old{i}.log', 7200) for i in range(2)]
    kept = [make_log(tree['processed'] / f'conn{i}.log', 600 - i * 10) for i in range(3)]
    setup(cleanup, monkeypatch, tree, max_zeek=3)
    cleanup.prune_files()
    assert not any(f.exists() for f in expired)
    assert all(f.exists() for f in kept)
