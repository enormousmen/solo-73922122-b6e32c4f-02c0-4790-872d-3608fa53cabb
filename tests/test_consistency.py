"""Consistency tests for the `/api/v1/deletions` query.

The query must be a single committed view: Jobs, their blockers and the
ConfigMap list all come from the same snapshot, standalone ConfigMap
deletions are listed too, and an in-progress read must never block writes.
"""

from __future__ import annotations

import threading
import time

from .conftest import attach, complete, make_configmap, make_job


def _assert_snapshot_is_consistent(snapshot: dict) -> None:
    """Every blocker is backed by an entry in deleting_configmaps."""
    configmaps = {cm["uid"]: cm for cm in snapshot["deleting_configmaps"]}
    for job in snapshot["deleting_jobs"]:
        for blocker in job["blockers"]:
            uid = blocker["configmap_uid"]
            assert uid in configmaps, (
                f"Job {job['name']!r} is blocked by ConfigMap "
                f"{blocker['configmap_name']!r} ({uid}) which the same response "
                "does not list"
            )
            # The same UID must agree across both places in the response.
            listed = configmaps[uid]
            assert listed["name"] == blocker["configmap_name"]
            assert listed["deletion_started_at"] is not None
            assert listed["pending_finalizers"] == blocker["pending_finalizers"]
            assert blocker["state"] == "deleting"

    configmap_uids = [cm["uid"] for cm in snapshot["deleting_configmaps"]]
    job_uids = [job["uid"] for job in snapshot["deleting_jobs"]]
    assert len(configmap_uids) == len(set(configmap_uids))
    assert len(job_uids) == len(set(job_uids))


def test_standalone_configmap_deletion_is_listed(client):
    """A ConfigMap deleted on its own (no Job involved) is reported."""
    cm = make_configmap(client, "standalone", finalizers=["example.com/hold"])
    deleted = client.delete("/api/v1/configmaps/standalone").json()["result"]
    assert deleted["state"] == "deleting"

    snapshot = client.get("/api/v1/deletions").json()
    assert snapshot["deleting_jobs"] == []
    assert snapshot["deleting_configmaps"] == [
        {
            "name": "standalone",
            "uid": cm["uid"],
            "deletion_started_at": deleted["deletion_started_at"],
            "pending_finalizers": ["example.com/hold"],
        }
    ]
    _assert_snapshot_is_consistent(snapshot)

    confirm = complete(client, "standalone", "example.com/hold", cm["uid"])
    assert confirm.status_code == 200
    assert client.get("/api/v1/deletions").json() == {
        "deleting_jobs": [],
        "deleting_configmaps": [],
    }


def test_standalone_and_job_blocked_configmaps_are_listed_together(client):
    make_job(client, "blocked")
    shared = make_configmap(client, "shared", finalizers=["example.com/hold"])
    solo = make_configmap(client, "solo", finalizers=["example.com/other"])
    attach(client, "shared", "blocked")
    client.delete("/api/v1/jobs/blocked")
    client.delete("/api/v1/configmaps/solo")

    snapshot = client.get("/api/v1/deletions").json()
    assert [cm["name"] for cm in snapshot["deleting_configmaps"]] == [
        "shared",
        "solo",
    ]
    assert [job["name"] for job in snapshot["deleting_jobs"]] == ["blocked"]
    _assert_snapshot_is_consistent(snapshot)

    # Finishing the unrelated ConfigMap leaves the blocked Job untouched.
    complete(client, "solo", "example.com/other", solo["uid"])
    snapshot = client.get("/api/v1/deletions").json()
    assert [cm["name"] for cm in snapshot["deleting_configmaps"]] == ["shared"]
    _assert_snapshot_is_consistent(snapshot)

    complete(client, "shared", "example.com/hold", shared["uid"])
    assert client.get("/api/v1/deletions").json() == {
        "deleting_jobs": [],
        "deleting_configmaps": [],
    }


def test_inflight_read_does_not_block_writes_and_keeps_its_snapshot(
    store, monkeypatch
):
    """A paused ConfigMap read must neither block writers nor drift.

    The reader is frozen just before it reads ``configmaps``.  While it is
    frozen a finalizer confirmation must commit (no lock is held by a read),
    and once released the reader must still answer from the committed state
    it started with.  Only after that does a fresh query show the cleanup.
    """
    store.create_job("blocked", {})
    cm = store.create_configmap("held", ["example.com/hold"], {})
    store.add_owner("held", "blocked")
    store.delete_job("blocked")

    entered = threading.Event()
    release = threading.Event()
    results: dict[str, object] = {}
    errors: list[BaseException] = []
    original_connect = store._connect
    paused: list[bool] = []

    def pausing_connect():
        conn = original_connect()
        reader_ident = reader.ident

        def trace(sql: str) -> None:
            if (
                threading.get_ident() == reader_ident
                and "FROM configmaps" in sql
                and not paused
            ):
                paused.append(True)
                entered.set()
                assert release.wait(10), "test did not release the reader"

        conn.set_trace_callback(trace)
        return conn

    def read() -> None:
        try:
            results["snapshot"] = store.list_deletions()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    def write() -> None:
        try:
            store.remove_finalizer("held", "example.com/hold", cm["uid"])
            unrelated = store.create_job("unrelated", {})
            store.delete_job(unrelated["name"])
            results["write"] = "committed"
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    reader = threading.Thread(target=read)
    writer = threading.Thread(target=write)
    monkeypatch.setattr(store, "_connect", pausing_connect)
    try:
        reader.start()
        assert entered.wait(10), "reader never reached the ConfigMap query"

        # The read is suspended inside its transaction.  Both writes must
        # commit without waiting for it.
        writer.start()
        writer.join(5)
        assert not writer.is_alive(), "writes blocked behind the in-progress read"
    finally:
        release.set()
        reader.join(10)
        writer.join(10)

    assert not reader.is_alive(), "reader did not finish"
    assert not errors, errors
    assert results["write"] == "committed"

    snapshot = results["snapshot"]
    assert [job["name"] for job in snapshot["deleting_jobs"]] == ["blocked"]
    assert snapshot["deleting_jobs"][0]["blockers"] == [
        {
            "configmap_name": "held",
            "configmap_uid": cm["uid"],
            "state": "deleting",
            "pending_finalizers": ["example.com/hold"],
        }
    ]
    assert [cm_["uid"] for cm_ in snapshot["deleting_configmaps"]] == [cm["uid"]]
    assert snapshot["deleting_configmaps"][0]["pending_finalizers"] == [
        "example.com/hold"
    ]
    _assert_snapshot_is_consistent(snapshot)

    # A query started after the confirmation committed reflects the cleanup.
    assert store.list_deletions() == {
        "deleting_jobs": [],
        "deleting_configmaps": [],
    }
    assert store.list_jobs() == []
    assert store.list_configmaps() == []


def test_concurrent_mutations_always_yield_consistent_deletions(store):
    """Hammer the state machine while reading; every read must be coherent."""
    writer_count = 3
    iterations = 25
    stop = threading.Event()
    failures: list[BaseException] = []

    def writer(worker: int) -> None:
        try:
            for index in range(iterations):
                job_name = f"job-{worker}-{index}"
                cm_name = f"cm-{worker}-{index}"
                store.create_job(job_name, {})
                cm = store.create_configmap(cm_name, ["example.com/hold"], {})
                store.add_owner(cm_name, job_name)
                store.delete_job(job_name)
                # Yield so readers can observe a half-finished deletion.
                time.sleep(0.001)
                store.remove_finalizer(cm_name, "example.com/hold", cm["uid"])
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)
        finally:
            if worker == 0:
                stop.set()

    def reader() -> None:
        try:
            while not stop.is_set():
                _assert_snapshot_is_consistent(store.list_deletions())
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)
            stop.set()

    writers = [
        threading.Thread(target=writer, args=(worker,))
        for worker in range(writer_count)
    ]
    reader_thread = threading.Thread(target=reader)
    for thread in writers:
        thread.start()
    reader_thread.start()
    for thread in writers:
        thread.join(30)
    stop.set()
    reader_thread.join(30)
    for thread in writers + [reader_thread]:
        assert not thread.is_alive(), "a thread did not finish"
    assert not failures, failures

    # Everything was cleaned up; nothing is left in flight.
    assert store.list_deletions() == {
        "deleting_jobs": [],
        "deleting_configmaps": [],
    }
