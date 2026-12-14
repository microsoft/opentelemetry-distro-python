# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Agent365's adapter to Azure Monitor offline storage."""

from __future__ import annotations

import errno
import json
import multiprocessing
import os
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from azure.monitor.opentelemetry.exporter._storage import LocalFileStorage, StorageExportResult
from azure.monitor.opentelemetry.exporter.statsbeat.customer import _state as storage_state
from azure.monitor.opentelemetry.exporter.statsbeat.customer._utils import track_dropped_items_from_storage

from microsoft.opentelemetry.a365.core.exporters.durable_delivery import IdentityKey
from microsoft.opentelemetry.a365.core.exporters.persistent_storage import DurableRecord, PersistentStorage

KEY = IdentityKey("tenant", "agent", "user", False)
MODULE = "microsoft.opentelemetry.a365.core.exporters.persistent_storage"


def _record(payload='{"resourceSpans":[]}'):
    return DurableRecord.new(KEY, payload)


def test_uses_real_azure_monitor_provider_in_isolated_namespace(tmp_path):
    storage = PersistentStorage(tmp_path)
    try:
        assert isinstance(storage._provider, LocalFileStorage)
        assert storage.directory == tmp_path / "a365"
        assert storage.store(_record())
        files = list(storage.directory.glob("*.blob"))
        assert len(files) == 1
        envelope = json.loads(files[0].read_text(encoding="utf-8"))
        assert envelope["payload"] == _record().payload
        assert envelope["tenant_id"] == "tenant"
        assert "url" not in envelope
        assert not (tmp_path / "queue.db").exists()
    finally:
        storage.close()


def test_sibling_roots_keep_exporter_replay_and_deletion_separate(tmp_path):
    monitor = LocalFileStorage(str(tmp_path / "AzureMonitor"))
    try:
        assert monitor.put([{"azure_monitor": True}], lease_period=0) == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
        with PersistentStorage(tmp_path / "Agent365") as storage:
            assert not storage.claim(10, 30)
            assert storage.store(_record())
            claimed = storage.claim(10, 30)
            assert [record.payload for record in claimed] == [_record().payload]
            assert storage.delete(claimed[0].record_id)
            monitor_blobs = list(monitor.gets())
            assert [blob.get() for blob in monitor_blobs] == [({"azure_monitor": True},)]
            assert storage.store(_record("retained"))
            leased = monitor_blobs[0].lease(30)
            assert leased is not None
            leased.delete()
            assert not list(monitor.gets())
            assert [record.payload for record in storage.claim(10, 30)] == ["retained"]
    finally:
        monitor.close()


@pytest.mark.parametrize("full_cache", ["agent365", "azure_monitor"])
def test_sibling_roots_keep_exporter_capacity_independent(full_cache, tmp_path):
    monitor_directory = tmp_path / "AzureMonitor"
    monitor = LocalFileStorage(str(monitor_directory), max_size=1024)
    try:
        with PersistentStorage(tmp_path / "Agent365", capacity_bytes=1024) as storage:
            monitor_payload = {"azure_monitor": "x" * 512}
            record = _record("x" * 512)
            for _ in range(10):
                if full_cache == "agent365":
                    stored = storage.store(record)
                else:
                    stored = (
                        monitor.put([monitor_payload], lease_period=0) == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
                    )
                if not stored:
                    break
            else:
                pytest.fail("cache did not reach its configured capacity")

            full_directory = storage.directory if full_cache == "agent365" else monitor_directory
            assert sum(blob.stat().st_size for blob in full_directory.glob("*.blob")) >= 1024
            if full_cache == "agent365":
                assert len(storage.claim(10, 30)) > 0
                assert monitor.put([monitor_payload], lease_period=0) == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
                assert [blob.get() for blob in monitor.gets()] == [(monitor_payload,)]
            else:
                assert len(list(monitor.gets())) > 0
                assert storage.store(record)
                assert [claimed.payload for claimed in storage.claim(10, 30)] == [record.payload]
    finally:
        monitor.close()


def test_restart_replays_same_identity_and_payload(tmp_path):
    original = _record()
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(original)
    with PersistentStorage(tmp_path) as restarted:
        records = restarted.claim(10, 30)
        assert len(records) == 1
        assert replace(records[0], record_id=None, lease_until=None) == original
        assert restarted.delete(records[0].record_id)
        assert not restarted.claim(10, 30)


def test_leases_coordinate_two_instances_and_release(tmp_path):
    with PersistentStorage(tmp_path) as first, PersistentStorage(tmp_path) as second:
        assert first.store(_record())
        claimed = first.claim(10, 30)
        assert len(claimed) == 1
        assert not second.claim(10, 30)
        assert first.release(claimed[0].record_id)
        reclaimed = second.claim(10, 30)
        assert len(reclaimed) == 1
        assert second.delete(reclaimed[0].record_id)
        assert not first.claim(10, 30)


def _claim_concurrently(directory, barrier):
    with PersistentStorage(directory) as storage:
        barrier.wait(timeout=60)
        return [record.payload for record in storage.claim(1000, 120)]


def _claim_in_process(directory, barrier, results):
    results.put(_claim_concurrently(directory, barrier))


@pytest.mark.parametrize("record_count", [1, 200])
def test_concurrent_threads_claim_each_blob_once(tmp_path, record_count, caplog):
    expected = [str(index) for index in range(record_count)]
    with PersistentStorage(tmp_path) as storage:
        for payload in expected:
            assert storage.store(_record(payload))

    barrier = threading.Barrier(8)
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_claim_concurrently, tmp_path, barrier) for _ in range(8)]
        claimed = [payload for future in futures for payload in future.result(timeout=90)]

    assert sorted(claimed) == sorted(expected)
    assert "failed to read durable record" not in caplog.text
    with PersistentStorage(tmp_path) as storage:
        assert not storage.claim(1000, 120)


@pytest.mark.parametrize("record_count", [1, 200])
def test_concurrent_processes_claim_each_blob_once(tmp_path, record_count):
    expected = [str(index) for index in range(record_count)]
    with PersistentStorage(tmp_path) as storage:
        for payload in expected:
            assert storage.store(_record(payload))

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(8)
    results = context.Queue()
    processes = [context.Process(target=_claim_in_process, args=(tmp_path, barrier, results)) for _ in range(8)]
    try:
        for process in processes:
            process.start()
        claimed = [payload for _ in processes for payload in results.get(timeout=90)]
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
        assert sorted(claimed) == sorted(expected)
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=30)
        results.close()
        results.join_thread()
    with PersistentStorage(tmp_path) as storage:
        assert not storage.claim(1000, 120)


def test_claim_limit_releases_coordination_for_another_thread(tmp_path):
    with PersistentStorage(tmp_path) as first, PersistentStorage(tmp_path) as second:
        assert first.store(_record("first"))
        assert first.store(_record("second"))
        claimed = first.claim(1, 120)
        with ThreadPoolExecutor(max_workers=1) as executor:
            other = executor.submit(second.claim, 1, 120).result(timeout=10)
        assert sorted(record.payload for record in claimed + other) == ["first", "second"]


@pytest.mark.skipif(os.name != "nt", reason="Windows claim coordination")
def test_windows_lock_failure_disables_storage_without_polluting_monitor_state(tmp_path, caplog):
    with (
        patch("ctypes.WinDLL") as kernel,
        patch.dict(storage_state._LOCAL_STORAGE_SETUP_STATE, {"READONLY": False, "EXCEPTION_OCCURRED": ""}),
    ):
        kernel.return_value.CreateMutexW.return_value = None
        with pytest.raises(OSError, match="Azure Monitor"):
            PersistentStorage(tmp_path)
        assert storage_state.get_local_storage_setup_state_exception() == ""
        assert "storage lock could not be created" in caplog.text


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.EROFS])
@pytest.mark.parametrize("monitor_error", ["", "Azure Monitor setup failed"])
def test_agent365_setup_failure_does_not_change_azure_monitor_sdkstats(tmp_path, error_number, monitor_error):
    monitor = LocalFileStorage(str(tmp_path / "AzureMonitor"))
    try:
        with patch.dict(
            storage_state._LOCAL_STORAGE_SETUP_STATE,
            {"READONLY": False, "EXCEPTION_OCCURRED": monitor_error},
        ):
            with patch(
                "azure.monitor.opentelemetry.exporter._storage._ensure_storage_directory",
                side_effect=OSError(error_number, "Agent365 setup failed"),
            ):
                with pytest.raises(OSError, match="Azure Monitor"):
                    PersistentStorage(tmp_path)
            result = monitor.put([{"azure_monitor": True}], lease_period=0)
            assert result == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
            with patch("azure.monitor.opentelemetry.exporter.statsbeat.customer._utils.track_dropped_items") as dropped:
                track_dropped_items_from_storage(result, [object()])
            assert storage_state.get_local_storage_setup_state_exception() == monitor_error
            assert not storage_state.get_local_storage_setup_state_readonly()
            assert dropped.call_count == (1 if monitor_error else 0)
    finally:
        monitor.close()


def test_expired_lease_survives_restart(tmp_path):
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record())
        assert len(storage.claim(1, 0)) == 1
    with PersistentStorage(tmp_path) as restarted:
        assert len(restarted.claim(1, 30)) == 1


def test_claim_limit_and_unknown_handles(tmp_path):
    with PersistentStorage(tmp_path) as storage:
        for i in range(5):
            assert storage.store(_record(str(i)))
        assert len(storage.claim(3, 30)) == 3
        assert len(storage.claim(3, 30)) == 2
        assert not storage.delete(-1)
        assert not storage.release(-1)


def test_retention_discards_stale_records(tmp_path):
    with PersistentStorage(tmp_path, retention_seconds=10) as storage:
        assert storage.store(replace(_record("stale"), created_at=time.time() - 100))
        assert storage.store(_record("live"))
        assert [r.payload for r in storage.claim(10, 30)] == ["live"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema_version": 999},
        {"tenant_id": ""},
        {"agent_id": " "},
        {"payload": ""},
        {"created_at": "invalid"},
        {"created_at": float("inf")},
        {"use_s2s_endpoint": "false"},
        {"agentic_user_id": {}},
    ],
)
def test_invalid_envelope_is_logged_and_dropped_without_blocking_valid_records(tmp_path, caplog, overrides):
    with PersistentStorage(tmp_path) as storage:
        envelope = asdict(_record())
        envelope.update(overrides)
        # Force invalid-first ordering even with a coarse-resolution Windows clock.
        with (
            patch("azure.monitor.opentelemetry.exporter._storage._now", return_value=datetime.now(timezone.utc)),
            patch("azure.monitor.opentelemetry.exporter._storage.random.getrandbits", side_effect=[0, 1]),
        ):
            assert storage._provider.put([envelope], lease_period=0) == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
            assert storage.store(_record("valid"))
        assert [r.payload for r in storage.claim(1, 30)] == ["valid"]
        assert "dropped invalid durable record" in caplog.text
        assert not storage.claim(1, 30)


@pytest.mark.parametrize("created_at", [10**400, -(10**400)], ids=["positive", "negative"])
def test_oversized_timestamp_does_not_interrupt_replay_batch(tmp_path, caplog, created_at):
    with PersistentStorage(tmp_path) as storage:
        envelope = asdict(_record())
        envelope["created_at"] = created_at
        with (
            patch("azure.monitor.opentelemetry.exporter._storage._now", return_value=datetime.now(timezone.utc)),
            patch("azure.monitor.opentelemetry.exporter._storage.random.getrandbits", side_effect=[0, 1, 2]),
        ):
            assert storage.store(_record("before"))
            assert storage._provider.put([envelope], lease_period=0) == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
            assert storage.store(_record("after"))
        claimed = storage.claim(2, 30)
        assert [record.payload for record in claimed] == ["before", "after"]
        assert "dropped invalid durable record" in caplog.text
        for record in claimed:
            assert storage.delete(record.record_id)
        assert not storage.claim(2, 30)
        assert not list(storage.directory.iterdir())


def test_unreadable_blob_is_logged_and_retained_until_expiry(tmp_path, caplog):
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record())
        blob = next(storage.directory.glob("*.blob"))
        blob.write_text("not json", encoding="utf-8")
        assert not storage.claim(1, 30)
        assert "failed to read durable record" in caplog.text
        assert len(list(storage.directory.iterdir())) == 1


def test_transient_read_failure_never_deletes_undelivered_telemetry(tmp_path, caplog):
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record("retained"))
        with patch(
            "azure.monitor.opentelemetry.exporter._storage.os.fdopen",
            side_effect=PermissionError("temporary read failure"),
        ):
            assert not storage.claim(1, 30)
        assert "failed to read durable record" in caplog.text
        assert len(list(storage.directory.iterdir())) == 1
        assert [r.payload for r in storage.claim(1, 30)] == ["retained"]


def test_capacity_is_reclaimed_after_delete(tmp_path, caplog):
    with PersistentStorage(tmp_path, capacity_bytes=1024) as storage:
        count = 0
        while count < 100 and storage.store(_record("x" * 400)):
            count += 1
        assert 0 < count < 100
        assert "PersistentStorage.store failed" in caplog.text
        for record in storage.claim(100, 30):
            assert storage.delete(record.record_id)
        assert storage.store(_record("x" * 400))


def test_oversized_record_is_rejected(tmp_path, caplog):
    with PersistentStorage(tmp_path, capacity_bytes=1) as storage:
        assert not storage.store(_record())
        assert "capacity" in caplog.text
        assert not list(storage.directory.iterdir())


@pytest.mark.parametrize("result", [StorageExportResult.CLIENT_STORAGE_DISABLED, "disk full"])
def test_upstream_write_failure_is_logged(tmp_path, caplog, result):
    with PersistentStorage(tmp_path) as storage:
        with patch.object(storage._provider, "put", return_value=result):
            assert not storage.store(_record())
        assert "PersistentStorage.store failed" in caplog.text


def test_silent_upstream_delete_failure_is_reported(tmp_path, caplog):
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record())
        claimed = storage.claim(1, 30)
        with patch("azure.monitor.opentelemetry.exporter._storage.os.remove", side_effect=PermissionError("denied")):
            assert not storage.delete(claimed[0].record_id)
        assert "PersistentStorage.delete failed" in caplog.text
        assert storage.delete(claimed[0].record_id)


@pytest.mark.parametrize("error_type", [PermissionError, NotADirectoryError, OSError])
def test_delete_stat_failure_is_logged_and_reported(tmp_path, caplog, error_type):
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record())
        claimed = storage.claim(1, 30)
        with patch.object(Path, "stat", side_effect=error_type("directory access changed")):
            assert not storage.delete(claimed[0].record_id)
        assert "PersistentStorage.delete failed" in caplog.text
        assert "directory access changed" in caplog.text
        assert storage.delete(claimed[0].record_id)


@pytest.mark.parametrize("error_type", [PermissionError, OSError])
def test_delete_stat_failure_does_not_interrupt_replay_batch(tmp_path, caplog, error_type):
    with PersistentStorage(tmp_path) as storage:
        envelope = asdict(_record("invalid"))
        envelope["tenant_id"] = ""
        with (
            patch("azure.monitor.opentelemetry.exporter._storage._now", return_value=datetime.now(timezone.utc)),
            patch("azure.monitor.opentelemetry.exporter._storage.random.getrandbits", side_effect=[0, 1, 2]),
        ):
            assert storage.store(_record("before"))
            assert storage._provider.put([envelope], lease_period=0) == StorageExportResult.LOCAL_FILE_BLOB_SUCCESS
            assert storage.store(_record("after"))
        with patch.object(Path, "stat", side_effect=error_type("directory access changed")):
            claimed = storage.claim(2, 30)
        assert [record.payload for record in claimed] == ["before", "after"]
        assert "PersistentStorage.delete failed" in caplog.text
        assert "directory access changed" in caplog.text
        for record in claimed:
            assert storage.delete(record.record_id)
        assert not storage.claim(2, 30)


def test_provider_setup_failure_raises_for_exporter_nonfatal_disable(tmp_path):
    with patch(
        f"{MODULE}._Agent365LocalFileStorage._check_and_set_folder_permissions",
        return_value=False,
    ):
        with pytest.raises(OSError, match="Azure Monitor"):
            PersistentStorage(tmp_path)


@pytest.mark.parametrize("root", ["", "  ", 123])
def test_invalid_configuration_is_rejected_at_storage_initialization(root):
    with pytest.raises(ValueError, match="storage_directory"):
        PersistentStorage(root)


def test_file_root_fails_without_fallback(tmp_path):
    root = tmp_path / "file"
    root.write_text("unchanged", encoding="utf-8")
    with pytest.raises(OSError, match="Azure Monitor|storage root"):
        PersistentStorage(root)
    assert root.read_text(encoding="utf-8") == "unchanged"


def test_default_directory_uses_azure_monitor_resolver(tmp_path):
    with patch(f"{MODULE}._get_storage_directory", return_value=str(tmp_path / "default")) as resolve:
        with PersistentStorage() as storage:
            assert storage.directory == tmp_path / "default"
            assert storage.store(_record())
        resolve.assert_called_once_with("agent365")


def test_configured_root_uses_provider_normalization(tmp_path):
    (tmp_path / "unused").mkdir()
    root = tmp_path / "unused" / ".." / "root"
    with PersistentStorage(root) as storage:
        assert storage.directory == tmp_path / "root" / "a365"
        assert storage.store(_record())
        assert [record.payload for record in storage.claim(1, 30)] == [_record().payload]


def test_does_not_open_or_migrate_sqlite_backlogs(tmp_path, caplog):
    database = tmp_path / "queue.db"
    database.write_bytes(b"old SQLite backlog")
    with PersistentStorage(tmp_path) as storage:
        assert not storage.claim(10, 30)
        assert storage.store(_record())
    assert database.read_bytes() == b"old SQLite backlog"
    assert "Legacy Agent365 SQLite backlog" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="Unix filesystem permissions")
@pytest.mark.parametrize("mask", [0o000, 0o022, 0o077])
def test_real_unix_permissions_come_from_provider_without_changing_parent(tmp_path, mask):
    parent_mode = stat.S_IMODE(tmp_path.stat().st_mode)
    previous = os.umask(mask)
    try:
        with PersistentStorage(tmp_path) as storage:
            assert storage.store(_record())
            assert stat.S_IMODE(storage.directory.stat().st_mode) == 0o700
            assert stat.S_IMODE(next(storage.directory.glob("*.blob")).stat().st_mode) == 0o600
            assert stat.S_IMODE(tmp_path.stat().st_mode) == parent_mode
    finally:
        os.umask(previous)


@pytest.mark.skipif(os.name == "nt", reason="Unix provider permissions")
def test_provider_repairs_existing_owned_cache_but_not_configured_parent(tmp_path):
    tmp_path.chmod(0o750)
    cache = tmp_path / "a365"
    cache.mkdir()
    cache.chmod(0o755)
    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record())
        assert stat.S_IMODE(cache.stat().st_mode) == 0o700
        assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o750


@pytest.mark.skipif(os.name == "nt", reason="Unix configured-root validation")
def test_configured_root_symlink_is_rejected_before_creating_cache(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o750)
    root = tmp_path / "root"
    root.symlink_to(target, target_is_directory=True)
    before = target.stat().st_mode
    with pytest.raises(PermissionError, match="storage root"):
        with PersistentStorage(root):
            pass
    assert root.is_symlink()
    assert target.stat().st_mode == before
    assert not list(target.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="Unix configured-root validation")
@pytest.mark.parametrize("normalized_mode", [0o700, 0o777], ids=["private", "writable"])
def test_symlink_dot_dot_validates_provider_root(tmp_path, caplog, normalized_mode):
    base = tmp_path / "base"
    base.mkdir()
    normalized_root = base / "root"
    normalized_root.mkdir()
    normalized_root.chmod(normalized_mode)
    target = tmp_path / "target"
    target.mkdir()
    (target / "child").mkdir()
    traversed_root = target / "root"
    traversed_root.mkdir()
    traversed_root.chmod(0o777 if normalized_mode == 0o700 else 0o700)
    (base / "link").symlink_to(target / "child", target_is_directory=True)
    configured_root = base / "link" / ".." / "root"

    if normalized_mode == 0o777:
        with pytest.raises(PermissionError, match="storage root"):
            with PersistentStorage(configured_root):
                pass
        assert not (normalized_root / "a365").exists()
    else:
        legacy_database = normalized_root / "queue.db"
        legacy_database.write_bytes(b"old SQLite backlog")
        with PersistentStorage(configured_root) as storage:
            assert storage.directory == normalized_root / "a365"
            assert storage.store(_record("persisted"))
        assert "Legacy Agent365 SQLite backlog" in caplog.text
        assert str(legacy_database) in caplog.text
        assert legacy_database.read_bytes() == b"old SQLite backlog"
        with PersistentStorage(normalized_root) as restarted:
            assert [record.payload for record in restarted.claim(1, 30)] == ["persisted"]

    assert not (traversed_root / "a365").exists()
    assert stat.S_IMODE(normalized_root.stat().st_mode) == normalized_mode
    assert stat.S_IMODE(traversed_root.stat().st_mode) == (0o777 if normalized_mode == 0o700 else 0o700)


@pytest.mark.skipif(os.name == "nt", reason="Unix configured-root ownership")
@pytest.mark.parametrize(
    ("existing", "mask"),
    [(False, 0o022), (True, 0o022), (True, 0o077)],
    ids=["created", "existing-022", "existing-077"],
)
def test_foreign_owned_configured_root_is_rejected_before_creating_cache(tmp_path, existing, mask):
    root = tmp_path / "root"
    if existing:
        previous = os.umask(mask)
        try:
            root.mkdir(mode=0o750)
        finally:
            os.umask(previous)
    expected_mode = stat.S_IMODE(root.stat().st_mode) if existing else 0o700
    real_lstat = Path.lstat

    def foreign_owner(path):
        info = real_lstat(path)
        if path == root:
            fields = list(info)
            fields[4] = os.getuid() + 1  # pylint: disable=no-member
            return os.stat_result(fields)
        return info

    with patch.object(Path, "lstat", new=foreign_owner):
        with pytest.raises(PermissionError, match="storage root"):
            with PersistentStorage(root):
                pass
    assert not (root / "a365").exists()
    assert stat.S_IMODE(root.stat().st_mode) == expected_mode


@pytest.mark.skipif(os.name == "nt", reason="Unix configured-root permissions")
@pytest.mark.parametrize("mode", [0o770, 0o707])
def test_writable_configured_root_is_rejected_without_permission_repair(tmp_path, mode):
    tmp_path.chmod(mode)
    with pytest.raises(PermissionError, match="storage root"):
        with PersistentStorage(tmp_path):
            pass
    assert stat.S_IMODE(tmp_path.stat().st_mode) == mode
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name == "nt", reason="Unix root and cache creation")
@pytest.mark.parametrize("mask", [0o000, 0o022, 0o077])
def test_new_configured_root_and_cache_are_private_and_survive_restart(tmp_path, mask):
    root = tmp_path / "new"
    parent_mode = tmp_path.stat().st_mode
    previous = os.umask(mask)
    try:
        with PersistentStorage(root) as storage:
            assert stat.S_IMODE(root.stat().st_mode) == 0o700
            assert stat.S_IMODE(storage.directory.stat().st_mode) == 0o700
            assert storage.store(_record("persisted"))
            assert stat.S_IMODE(next(storage.directory.glob("*.blob")).stat().st_mode) == 0o600
        with PersistentStorage(root) as restarted:
            assert [record.payload for record in restarted.claim(1, 30)] == ["persisted"]
    finally:
        os.umask(previous)
    assert tmp_path.stat().st_mode == parent_mode


@pytest.mark.skipif(os.name == "nt", reason="Unix provider symlink protection")
def test_provider_rejects_symlinked_cache_without_changing_target(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o755)
    (tmp_path / "a365").symlink_to(target, target_is_directory=True)
    before = target.stat().st_mode
    with pytest.raises(OSError, match="Azure Monitor"):
        PersistentStorage(tmp_path)
    assert target.stat().st_mode == before
    assert not list(target.iterdir())


@pytest.mark.skipif(os.name != "nt", reason="Windows provider ACLs")
def test_windows_uses_upstream_acl_handling(tmp_path):
    import ntsecuritycon
    import pywintypes
    import win32api
    import win32con
    import win32security
    import winerror

    try:
        token = win32security.OpenThreadToken(win32api.GetCurrentThread(), win32con.TOKEN_QUERY, True)
    except pywintypes.error as error:
        if error.winerror != winerror.ERROR_NO_TOKEN:
            raise
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    with closing(token):
        user = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        user_sid = win32security.ConvertSidToStringSid(user)

    with PersistentStorage(tmp_path) as storage:
        assert storage.store(_record())
        security = win32security.GetFileSecurity(str(storage.directory), win32security.DACL_SECURITY_INFORMATION)
        assert security.GetSecurityDescriptorControl()[0] & win32security.SE_DACL_PROTECTED
        acl = security.GetSecurityDescriptorDacl()
        assert acl is not None
        trustees = set()
        for index in range(acl.GetAceCount()):
            (kind, flags), access, sid = acl.GetAce(index)
            assert kind == win32security.ACCESS_ALLOWED_ACE_TYPE
            assert flags == win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE
            assert access == ntsecuritycon.FILE_ALL_ACCESS
            trustees.add(win32security.ConvertSidToStringSid(sid))
        assert trustees == {user_sid, "S-1-5-18", "S-1-5-32-544"}
