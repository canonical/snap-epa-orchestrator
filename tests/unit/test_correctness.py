# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Regression tests for allocation failures and safe lifecycle operations."""

import json
from unittest.mock import patch

import pytest

from epa_orchestrator import daemon_handler as handler
from epa_orchestrator import hugepages_db, memory_manager
from epa_orchestrator.cpu_pool import CpuPools


def request(action, provider=None, **kwargs):
    """Exercise the daemon's public JSON protocol."""
    return json.loads(
        handler.handle_daemon_request(json.dumps(dict(action=action, **kwargs)).encode(), provider)
    )


@pytest.fixture(params=[False, True], ids=["legacy-topology", "l3-topology"])
def pool(request, mock_cpu_files_empty, tmp_path, monkeypatch):
    """Provide a general pool of CPUs 0-3 on NUMA node 0 without snapd access."""
    if request.param:
        from epa_orchestrator import cpu_pool

        monkeypatch.setattr(cpu_pool, "CPU_SYSFS", tmp_path)
        for group in ("0-1", "2-3"):
            for cpu in handler.parse_cpu_ranges(group):
                path = tmp_path / f"cpu{cpu}" / "cache" / "index3"
                path.mkdir(parents=True)
                (path / "level").write_text("3")
                (path / "type").write_text("Unified")
                (path / "shared_cpu_list").write_text(group)
    with (
        patch(
            "epa_orchestrator.daemon_handler.get_numa_node_cpus", return_value={0: set(range(8))}
        ),
        patch("epa_orchestrator.utils.get_numa_node_cpus", return_value={0: set(range(8))}),
        patch("epa_orchestrator.cpu_pinning._read_file_strict", return_value="0-7"),
    ):
        yield CpuPools("0-3")


def numa(provider, service, count, **kwargs):
    """Request NUMA node 0 cores from the general pool."""
    return request(
        "allocate_numa_cores",
        provider,
        service_name=service,
        numa_node=0,
        num_of_cores=count,
        pool="general",
        **kwargs,
    )


@pytest.mark.parametrize("remove", [False, True])
def test_hugepage_write_failure_restores_record(monkeypatch, remove):
    """Failed allocation/release must not claim success or lose the old record."""
    hugepages_db.upsert_allocation("ovs", 0, 1048576, 2)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(hugepages_db._store, "transaction_section", fail)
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
    monkeypatch.setattr(hugepages_db._store, "transaction_section", fail)
    with pytest.raises(PermissionError):
        hugepages_db._load_from_store()
    assert hugepages_db._allocations["ovs"][0]["count"] == 2
    monkeypatch.setattr(handler, "_get_hugepages_context", lambda *args: (10, 2))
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

    monkeypatch.setattr(db._state_store, "transaction_section", fail)
    with pytest.raises(OSError):
        db.remove_allocation("ovs")
    assert db._allocations == {"ovs": "2-3"}


def test_post_replace_failure_reloads_committed_state(monkeypatch):
    """An uncertain durability result must reload the actual on-disk allocation."""
    hugepages_db.upsert_allocation("ovs", 0, 2048, 2)
    transaction = hugepages_db._store.transaction_section

    def fail_after_write(*args):
        transaction(*args)
        raise OSError("directory fsync failed")

    monkeypatch.setattr(hugepages_db._store, "transaction_section", fail_after_write)
    with pytest.raises(OSError, match="fsync"):
        hugepages_db.upsert_allocation("ovs", 0, 2048, 3)
    assert hugepages_db._allocations["ovs"][0]["count"] == 3


def test_cpu_allocation_write_failure_restores_records(monkeypatch, fresh_allocations_db):
    """A failed replacement does not leave a new in-memory allocation behind."""
    db = fresh_allocations_db
    db.allocate_cores("ovs", "2-3")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(db._state_store, "transaction_section", fail)
    with pytest.raises(OSError):
        db.allocate_cores("ovs", "4-5")
    assert db._allocations == {"ovs": "2-3"}
    assert db._allocated_cpus == {2, 3}


def test_persist_reload_failure_keeps_write_error(monkeypatch, fresh_allocations_db):
    """A failing reload does not mask the original write error."""
    db = fresh_allocations_db

    def fail_write(*args):
        raise OSError("disk full")

    def fail_read(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(db._state_store, "transaction_section", fail_write)
    monkeypatch.setattr(db._state_store, "read_section", fail_read)
    with pytest.raises(OSError, match="disk full"):
        db.transaction(lambda candidate: None)


def test_hugepage_reload_failure_keeps_write_error(monkeypatch):
    """A failing hugepage reload does not mask the original write error."""

    def fail_write(*args):
        raise OSError("disk full")

    def fail_read(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(hugepages_db._store, "transaction_section", fail_write)
    monkeypatch.setattr(hugepages_db._store, "read_section", fail_read)
    with pytest.raises(OSError, match="disk full"):
        hugepages_db.upsert_allocation("ovs", 0, 2048, 1)


def test_non_reclaiming_numa_request(pool):
    """Opt-in protection preserves Nova CPUs and existing DPDK identities."""
    from epa_orchestrator.allocations_db import allocations_db

    assert "error" not in request(
        "allocate_cores", pool, service_name="nova", num_of_cores=2, pool="general"
    )
    nova = allocations_db.get_allocation("nova")
    result = numa(pool, "ovs", 2, allow_reclaim=False)
    assert "error" not in result
    ovs = result["cores_allocated"]
    assert not set(handler.parse_cpu_ranges(ovs)) & set(handler.parse_cpu_ranges(nova))
    assert allocations_db.get_allocation("nova") == nova
    assert "error" not in request(
        "allocate_cores", pool, service_name="nova", num_of_cores=-1, pool="general"
    )
    assert numa(pool, "ovs", 2, allow_reclaim=False)["cores_allocated"] == ovs
    assert "error" not in request(
        "allocate_cores", pool, service_name="nova", num_of_cores=2, pool="general"
    )
    assert allocations_db.get_allocation("nova") == nova
    failed = numa(pool, "ovs", 3, allow_reclaim=False)
    assert "allow_reclaim=false" in failed["error"]
    assert nova in failed["error"]
    assert allocations_db.get_allocation("ovs") == ovs
    assert allocations_db.get_allocation("nova") == nova


def test_reclaiming_is_default(pool):
    """Without allow_reclaim=false, use free CPUs first and reclaim only the shortfall."""
    from epa_orchestrator.allocations_db import allocations_db

    assert "error" not in request(
        "allocate_cores", pool, service_name="nova", num_of_cores=2, pool="general"
    )
    initial_nova = set(handler.parse_cpu_ranges(allocations_db.get_allocation("nova") or ""))
    assert initial_nova == {0, 1}
    assert set(handler.parse_cpu_ranges(numa(pool, "ovs", 2)["cores_allocated"])) == {2, 3}
    assert set(handler.parse_cpu_ranges(allocations_db.get_allocation("nova") or "")) == {0, 1}
    ovs = set(handler.parse_cpu_ranges(numa(pool, "ovs", 3)["cores_allocated"]))
    nova = set(handler.parse_cpu_ranges(allocations_db.get_allocation("nova") or ""))
    assert {2, 3} <= ovs and len(ovs) == 3
    assert len(initial_nova & ovs) == 1
    assert nova == initial_nova - ovs == {1}


def test_reclaim_keeps_non_overlapping_cpus(fresh_allocations_db):
    """A reclaimed service keeps the CPUs the NUMA request did not take."""
    db = fresh_allocations_db
    db.allocate_cores("nova", "0-3")
    with patch("epa_orchestrator.utils.get_numa_node_cpus", return_value={0: set(range(4))}):
        allocated, _ = db.allocate_numa_cores(
            "ovs", 0, 2, eligible_cpus=set(range(4)), check_online=lambda cpus: None
        )
    taken = set(handler.parse_cpu_ranges(allocated))
    assert len(taken) == 2
    assert set(handler.parse_cpu_ranges(db.get_allocation("nova"))) == set(range(4)) - taken


def test_numa_shrink_and_grow_keep_existing(pool):
    """Protected or non-reclaiming count changes keep CPUs the service already holds."""
    assert "error" not in request(
        "allocate_cores", pool, service_name="nova", num_of_cores=2, pool="general"
    )
    first = set(
        handler.parse_cpu_ranges(numa(pool, "ovs", 2, allow_reclaim=False)["cores_allocated"])
    )
    assert first == {2, 3}
    assert "error" not in request(
        "allocate_cores", pool, service_name="nova", num_of_cores=-1, pool="general"
    )
    shrunk = set(
        handler.parse_cpu_ranges(numa(pool, "ovs", 1, allow_reclaim=False)["cores_allocated"])
    )
    assert shrunk < first and shrunk == {2}
    grown = set(
        handler.parse_cpu_ranges(numa(pool, "ovs", 2, allow_reclaim=False)["cores_allocated"])
    )
    assert shrunk < grown and len(grown) == 2 and grown != {0, 1}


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


def test_negative_allocate_cores_rejected():
    """num_of_cores below -1 is rejected by schema validation."""
    assert "error" in request("allocate_cores", service_name="ovs", num_of_cores=-2)


def test_hugepages_import_survives_unreadable_state(monkeypatch):
    """Startup read failure is deferred to the first request while corruption still fails."""
    import importlib

    from epa_orchestrator import allocations_db, state_store

    def fail(*args):
        raise PermissionError("denied")

    monkeypatch.setattr(state_store.StateStore, "read_section", fail)
    module = importlib.reload(hugepages_db)
    db = allocations_db.AllocationsDB()
    with pytest.raises(PermissionError):
        module.list_allocations()
    with pytest.raises(PermissionError):
        db.get_all_allocations()

    def corrupt(*args):
        raise state_store.StateCorruptionError("corrupt")

    monkeypatch.setattr(state_store.StateStore, "read_section", corrupt)
    with pytest.raises(state_store.StateCorruptionError):
        importlib.reload(hugepages_db)
    with pytest.raises(state_store.StateCorruptionError):
        allocations_db.AllocationsDB()
    monkeypatch.undo()
    importlib.reload(hugepages_db)


def test_startup_pool_tolerates_unreadable_state(pool, monkeypatch):
    """Startup validation defers non-corruption read failures but still aborts on corruption."""
    from epa_orchestrator.allocations_db import allocations_db
    from epa_orchestrator.state_store import StateCorruptionError

    def fail(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(allocations_db._state_store, "read_section", fail)
    handler.validate_startup_pool(pool)

    def corrupt(*args, **kwargs):
        raise StateCorruptionError("corrupt")

    monkeypatch.setattr(allocations_db._state_store, "read_section", corrupt)
    with pytest.raises(StateCorruptionError):
        handler.validate_startup_pool(pool)
