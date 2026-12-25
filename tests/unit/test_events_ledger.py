"""Unit tests for SQLite WAL EventLedger idempotency, persistence, and concurrency (#315)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger


def _make_event(
    *,
    event_id: str | None = None,
    source: str = "github",
    event_type: str = "pr.review_requested",
    thread_key: str = "github:pr:zhuxixi/zima-blue-cli#315",
    actor: str = "zhuxixi",
    idempotency_key: str = "idem-1",
    occurred_at: str = "2026-12-25T12:00:00Z",
    received_at: str = "2026-12-25T12:00:01Z",
    payload: dict | None = None,
) -> EventEnvelope:
    return EventEnvelope.create(
        event_id=event_id,
        source=source,
        event_type=event_type,
        thread_key=thread_key,
        actor=actor,
        idempotency_key=idempotency_key,
        occurred_at=occurred_at,
        received_at=received_at,
        payload=payload if payload is not None else {"ok": True},
        raw_payload={"raw": idempotency_key},
    )


class TestEventLedgerIdempotencyAndPersistence:
    def test_enables_sqlite_wal_mode(self, tmp_path: Path):
        ledger = EventLedger(db_path=tmp_path / "events.db")
        assert ledger.journal_mode() == "wal"

    def test_duplicate_idempotency_key_returns_duplicate_across_reopen(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        ledger1 = EventLedger(db_path=db_path)

        ev1 = _make_event(event_id="evt_first", idempotency_key="github:pr:o/r#1@sha1")
        r1 = ledger1.record(ev1)
        assert r1.status == "recorded"
        assert r1.is_duplicate is False
        assert r1.event_id == "evt_first"

        # Immediate duplicate write with new event_id but same idempotency_key
        ev2 = _make_event(event_id="evt_second", idempotency_key="github:pr:o/r#1@sha1")
        r2 = ledger1.record(ev2)
        assert r2.status == "duplicate"
        assert r2.is_duplicate is True
        assert r2.existing_event_id == "evt_first"
        assert ledger1.count() == 1

        # Simulate process restart: open a brand-new EventLedger on the same DB file
        ledger2 = EventLedger(db_path=db_path)
        ev3 = _make_event(event_id="evt_after_restart", idempotency_key="github:pr:o/r#1@sha1")
        r3 = ledger2.record(ev3)
        assert r3.status == "duplicate"
        assert r3.existing_event_id == "evt_first"
        assert ledger2.count() == 1

        fetched = ledger2.get_by_id("evt_first")
        assert fetched == ev1
        assert ledger2.get_by_idempotency_key("github:pr:o/r#1@sha1") == ev1
        assert ledger2.get_by_id("evt_second") is None

    def test_event_id_collision_with_different_idempotency_key_raises(self, tmp_path: Path):
        ledger = EventLedger(db_path=tmp_path / "events.db")
        ledger.record(_make_event(event_id="evt_same", idempotency_key="key-a"))
        with pytest.raises(ValueError, match="Duplicate event_id"):
            ledger.record(_make_event(event_id="evt_same", idempotency_key="key-b"))
        assert ledger.count() == 1

    def test_list_events_filters_and_ordering(self, tmp_path: Path):
        ledger = EventLedger(db_path=tmp_path / "events.db")
        ledger.record(
            _make_event(
                event_id="evt_1",
                source="github",
                thread_key="github:pr:o/r#1",
                idempotency_key="k1",
                received_at="2026-12-25T10:00:00Z",
            )
        )
        ledger.record(
            _make_event(
                event_id="evt_2",
                source="feishu",
                event_type="message.created",
                thread_key="feishu:thread:oc1:om1",
                idempotency_key="k2",
                received_at="2026-12-25T11:00:00Z",
            )
        )
        ledger.record(
            _make_event(
                event_id="evt_3",
                source="github",
                thread_key="github:pr:o/r#2",
                idempotency_key="k3",
                received_at="2026-12-25T12:00:00Z",
            )
        )

        all_events = ledger.list_events(limit=10)
        assert [e.event_id for e in all_events] == ["evt_3", "evt_2", "evt_1"]

        gh_only = ledger.list_events(source="GITHUB")
        assert [e.event_id for e in gh_only] == ["evt_3", "evt_1"]

        thread_only = ledger.list_events(thread_key="feishu:thread:oc1:om1")
        assert [e.event_id for e in thread_only] == ["evt_2"]

        type_only = ledger.list_events(event_type="message.created")
        assert [e.event_id for e in type_only] == ["evt_2"]

        assert len(ledger.list_events(limit=2)) == 2

        with pytest.raises(ValueError, match="limit"):
            ledger.list_events(limit=0)
        with pytest.raises(ValueError, match="limit"):
            ledger.list_events(limit=5000)

    def test_list_events_orders_mixed_precision_same_second_chronologically(self, tmp_path: Path):
        ledger = EventLedger(db_path=tmp_path / "events.db")
        ledger.record(
            _make_event(
                event_id="evt_whole_47s000",
                idempotency_key="k_whole",
                received_at="2026-12-25T12:00:47Z",
            )
        )
        ledger.record(
            _make_event(
                event_id="evt_frac_47s500",
                idempotency_key="k_frac",
                received_at="2026-12-25T12:00:47.500000Z",
            )
        )
        ordered = ledger.list_events(limit=10)
        assert [e.event_id for e in ordered] == ["evt_frac_47s500", "evt_whole_47s000"]

    def test_record_rejects_direct_envelope_with_non_canonical_timestamp(self, tmp_path: Path):
        ledger = EventLedger(db_path=tmp_path / "events.db")
        non_canonical = EventEnvelope(
            event_id="evt_non_canon",
            source="github",
            event_type="pr.review_requested",
            thread_key="github:pr:o/r#1",
            actor="alice",
            idempotency_key="k_non_canon",
            occurred_at="2026-12-25T20:00:00+08:00",
            received_at="2026-12-25T20:00:01+08:00",
            payload={},
            raw_payload=None,
        )
        with pytest.raises(ValueError, match="canonical UTC microsecond format"):
            ledger.record(non_canonical)
        assert ledger.count() == 0


class TestEventLedgerConcurrency:
    def test_multithreaded_concurrent_writes_never_hit_database_locked(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        # Seed DB once, then stress both shared and separate EventLedger instances concurrently.
        shared_ledger = EventLedger(db_path=db_path)

        num_threads = 12
        per_thread = 15

        def worker(tid: int) -> list[str]:
            # Alternate between shared and independent ledger instances to exercise
            # both in-process locking and cross-connection SQLite WAL busy_timeout.
            ledger = shared_ledger if tid % 2 == 0 else EventLedger(db_path=db_path)
            statuses: list[str] = []
            for idx in range(per_thread):
                ev = _make_event(
                    source="github" if tid % 2 == 0 else "feishu",
                    thread_key=f"thread:{tid}",
                    idempotency_key=f"unique:{tid}:{idx}",
                    received_at=f"2026-12-25T12:00:{idx:02d}Z",
                )
                statuses.append(ledger.record(ev).status)
                # Also contend on a shared idempotency key across all threads
                dup_ev = _make_event(
                    source="github",
                    thread_key="thread:shared",
                    idempotency_key=f"shared:{idx}",
                    received_at=f"2026-12-25T12:01:{idx:02d}Z",
                )
                statuses.append(ledger.record(dup_ev).status)
            return statuses

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            results = list(pool.map(worker, range(num_threads)))

        flat = [st for sub in results for st in sub]
        expected_unique = num_threads * per_thread
        expected_shared = per_thread
        assert flat.count("recorded") == expected_unique + expected_shared
        assert flat.count("duplicate") == (num_threads - 1) * per_thread
        assert shared_ledger.count() == expected_unique + expected_shared
