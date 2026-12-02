# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for allocation failures and safe lifecycle operations."""

import json

import pytest

from epa_orchestrator import daemon_handler as handler
from epa_orchestrator import hugepages_db, memory_manager


def request(action, **kwargs):
    """Exercise the daemon's public JSON protocol."""
    return json.loads(
        handler.handle_daemon_request(json.dumps(dict(action=action, **kwargs)).encode())
    )


@pytest.mark.parametrize("remove", [False, True])
def test_hugepage_write_failure_restores_record(monkeypatch, remove):
    """Failed allocation/release must not claim success or lose the old record."""
    hugepages_db.upsert_allocation("ovs", 0, 1048576, 2)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(hugepages_db._store, "update_section", fail)
    monkeypatch.setattr(handler, "_get_hugepages_context", lambda *args: (10, 2))
    result = request(
        "allocate_hugepages",
        service_name="ovs",
        node_id=0,
        size_kb=1048576,
        hugepages_requested=-1 if remove else 3,
    )
    assert "disk full" in result["error"]
    assert hugepages_db.get_allocation("ovs")[0]["count"] == 2


def test_hugepage_read_failure_preserves_cache(monkeypatch):
    """Unreadable state must not be interpreted as no reservations."""
    hugepages_db.upsert_allocation("ovs", 0, 2048, 2)

    def fail(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(hugepages_db._store, "read_section", fail)
    with pytest.raises(PermissionError):
        hugepages_db._load_from_store()
    assert hugepages_db._allocations["ovs"][0]["count"] == 2
    result = request(
        "allocate_hugepages",
        service_name="ovs",
        node_id=0,
        size_kb=2048,
        hugepages_requested=-1,
    )
    assert "denied" in result["error"]


def test_cpu_write_failure_restores_records(monkeypatch, fresh_allocations_db):
    """A failed CPU release remains visible and raises an error."""
    db = fresh_allocations_db
    db.allocate_cores("ovs", "2-3")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(db._state_store, "update_section", fail)
    with pytest.raises(OSError):
        db.remove_allocation("ovs")
    assert db._allocations == {"ovs": "2-3"}


def test_post_replace_failure_reloads_committed_state(monkeypatch):
    """An uncertain durability result must reload the actual on-disk allocation."""
    hugepages_db.upsert_allocation("ovs", 0, 2048, 2)
    update = hugepages_db._store.update_section

    def fail_after_write(*args):
        update(*args)
        raise OSError("directory fsync failed")

    monkeypatch.setattr(hugepages_db._store, "update_section", fail_after_write)
    with pytest.raises(OSError, match="fsync"):
        hugepages_db.upsert_allocation("ovs", 0, 2048, 3)
    assert hugepages_db._allocations["ovs"][0]["count"] == 3


def test_cpu_allocation_write_failure_restores_records(monkeypatch, fresh_allocations_db):
    """A failed replacement does not leave a new in-memory allocation behind."""
    db = fresh_allocations_db
    db.allocate_cores("ovs", "2-3")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(db._state_store, "update_section", fail)
    with pytest.raises(OSError):
        db.allocate_cores("ovs", "4-5")
    assert db._allocations == {"ovs": "2-3"}
    assert db._allocated_cpus == {2, 3}


def test_stale_cpu_listing_and_release(monkeypatch, fresh_allocations_db):
    """Service-wide release works without isolated CPUs or readable topology."""
    db = fresh_allocations_db
    db.allocate_cores("ovs", "20-21")
    db.allocate_cores("other", "22")
    monkeypatch.setattr(handler, "allocations_db", db)
    monkeypatch.setattr(handler, "get_isolated_cpus", lambda: "")
    result = request("list_allocations")
    assert result["total_allocated_cpus"] == 3
    assert result["remaining_available_cpus"] == 0
    assert len(result["allocations"]) == 2

    def fail():
        raise OSError("inventory unavailable")

    monkeypatch.setattr(handler, "get_isolated_cpus", fail)
    for _ in range(2):
        assert "error" not in request("allocate_cores", service_name="ovs", num_of_cores=-1)
    assert db.get_allocation("ovs") is None
    assert db.get_allocation("other") == "22"


def test_non_reclaiming_numa_request(monkeypatch, fresh_allocations_db):
    """Opt-in protection preserves Nova CPUs and existing DPDK identities."""
    db = fresh_allocations_db
    monkeypatch.setattr(handler, "allocations_db", db)
    monkeypatch.setattr(handler, "get_isolated_cpus", lambda: "0-3")
    monkeypatch.setattr(handler, "get_numa_node_cpus", lambda: {0: {0, 1, 2, 3}})
    monkeypatch.setattr("epa_orchestrator.allocations_db.get_isolated_cpus", lambda: "0-3")
    monkeypatch.setattr("epa_orchestrator.utils.get_numa_node_cpus", lambda: {0: {0, 1, 2, 3}})
    db.allocate_cores("nova", "0-1")
    result = request(
        "allocate_numa_cores",
        service_name="ovs",
        numa_node=0,
        num_of_cores=2,
        allow_reclaim=False,
    )
    assert result["cores_allocated"] == "2-3"
    assert db.get_allocation("nova") == "0-1"
    db.remove_allocation("nova")
    repeated = request(
        "allocate_numa_cores",
        service_name="ovs",
        numa_node=0,
        num_of_cores=2,
        allow_reclaim=False,
    )
    assert repeated["cores_allocated"] == "2-3"
    db.allocate_cores("nova", "0-1")
    failed = request(
        "allocate_numa_cores",
        service_name="ovs",
        numa_node=0,
        num_of_cores=3,
        allow_reclaim=False,
    )
    assert "error" in failed
    assert db.get_allocation("ovs") == "2-3"
    assert db.get_allocation("nova") == "0-1"


@pytest.mark.parametrize("value", ["invalid", "-1"])
def test_invalid_memory_inventory_fails(tmp_path, monkeypatch, value):
    """Invalid counts are errors rather than an unprepared-host result."""
    directory = tmp_path / "node0" / "hugepages" / "hugepages-1048576kB"
    directory.mkdir(parents=True)
    (directory / "nr_hugepages").write_text(value)
    monkeypatch.setattr(memory_manager, "NODES_BASE_PATH", str(tmp_path))
    result = request("get_memory_info")
    assert "error" in result


def test_memory_inventory_read_failure(monkeypatch):
    """I/O failures reach the API instead of reporting an empty NUMA map."""

    def fail(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(memory_manager.os, "listdir", fail)
    assert "denied" in request("get_memory_info")["error"]


def test_missing_numa_sysfs_is_empty(tmp_path, monkeypatch):
    """A kernel without NUMA sysfs reports no nodes rather than an error."""
    monkeypatch.setattr(memory_manager, "NODES_BASE_PATH", str(tmp_path / "missing"))
    result = request("get_memory_info")
    assert "error" not in result


def test_numa_release_without_cpu_inventory(monkeypatch, fresh_allocations_db):
    """Per-node release works when isolated CPUs cannot be read."""
    db = fresh_allocations_db
    db.allocate_cores("ovs", "0-1")
    monkeypatch.setattr(handler, "allocations_db", db)

    def fail():
        raise OSError("inventory unavailable")

    monkeypatch.setattr(handler, "get_isolated_cpus", fail)
    monkeypatch.setattr("epa_orchestrator.allocations_db.get_isolated_cpus", fail)
    monkeypatch.setattr(handler, "get_numa_node_cpus", lambda: {0: {0, 1}})
    monkeypatch.setattr("epa_orchestrator.utils.get_numa_node_cpus", lambda: {0: {0, 1}})
    result = request("allocate_numa_cores", service_name="ovs", numa_node=0, num_of_cores=-1)
    assert "error" not in result
    assert db.get_allocation("ovs") is None


@pytest.mark.parametrize("percent", [-1, 0])
def test_percent_release_without_cpu_inventory(monkeypatch, fresh_allocations_db, percent):
    """Percent-based release does not read the CPU inventory."""
    db = fresh_allocations_db
    db.allocate_cores("ovs", "0-1")
    monkeypatch.setattr(handler, "allocations_db", db)

    def fail():
        raise OSError("inventory unavailable")

    monkeypatch.setattr(handler, "get_isolated_cpus", fail)
    result = request("allocate_cores_percent", service_name="ovs", percent=percent)
    assert "error" not in result
    assert db.get_allocation("ovs") is None


def test_non_reclaiming_failure_reports_rejected(monkeypatch, fresh_allocations_db):
    """The error explains allow_reclaim=false rejections and lists the CPUs."""
    db = fresh_allocations_db
    monkeypatch.setattr(handler, "allocations_db", db)
    monkeypatch.setattr(handler, "get_isolated_cpus", lambda: "0-3")
    monkeypatch.setattr(handler, "get_numa_node_cpus", lambda: {0: {0, 1, 2, 3}})
    monkeypatch.setattr("epa_orchestrator.allocations_db.get_isolated_cpus", lambda: "0-3")
    monkeypatch.setattr("epa_orchestrator.utils.get_numa_node_cpus", lambda: {0: {0, 1, 2, 3}})
    db.allocate_cores("nova", "0-2")
    result = request(
        "allocate_numa_cores",
        service_name="ovs",
        numa_node=0,
        num_of_cores=2,
        allow_reclaim=False,
    )
    assert "allow_reclaim=false" in result["error"]
    assert "0-2" in result["error"]


def test_numa_shrink_and_grow_keep_existing(monkeypatch, fresh_allocations_db):
    """Count changes keep CPUs the service already holds."""
    db = fresh_allocations_db
    monkeypatch.setattr("epa_orchestrator.allocations_db.get_isolated_cpus", lambda: "0-7")
    monkeypatch.setattr("epa_orchestrator.utils.get_numa_node_cpus", lambda: {0: set(range(8))})
    first = set(db._parse_cpu_ranges(db.allocate_numa_cores("ovs", 0, 4)[0]))
    shrunk = set(db._parse_cpu_ranges(db.allocate_numa_cores("ovs", 0, 2)[0]))
    assert shrunk <= first
    grown = set(db._parse_cpu_ranges(db.allocate_numa_cores("ovs", 0, 5)[0]))
    assert shrunk <= grown and len(grown) == 5


def test_negative_allocate_cores_rejected():
    """num_of_cores below -1 is rejected by schema validation."""
    assert "error" in request("allocate_cores", service_name="ovs", num_of_cores=-2)


def test_persist_reload_failure_keeps_write_error(monkeypatch, fresh_allocations_db):
    """A failing reload does not mask the original write error."""
    db = fresh_allocations_db

    def fail_write(*args):
        raise OSError("disk full")

    def fail_read(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(db._state_store, "update_section", fail_write)
    monkeypatch.setattr(db._state_store, "read_section", fail_read)
    with pytest.raises(OSError, match="disk full"):
        db._persist()


def test_hugepages_import_survives_unreadable_state(monkeypatch):
    """Startup read failure is deferred to the first request."""
    import importlib

    from epa_orchestrator import state_store

    def fail(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(state_store.StateStore, "read_section", fail)
    module = importlib.reload(hugepages_db)
    with pytest.raises(PermissionError):
        module.list_allocations()
    monkeypatch.undo()
    importlib.reload(hugepages_db)
