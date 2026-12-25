"""Unit tests for EventEnvelope serialization, validation, and boundary guards (#315)."""

from __future__ import annotations

import pytest

from zima.events.envelope import (
    MAX_ACTOR_LEN,
    MAX_EVENT_ID_LEN,
    MAX_IDEMPOTENCY_KEY_LEN,
    MAX_PAYLOAD_BYTES,
    MAX_RAW_PAYLOAD_BYTES,
    MAX_THREAD_KEY_LEN,
    EventEnvelope,
    normalize_utc_timestamp,
)


def _sample_envelope(**overrides) -> EventEnvelope:
    kwargs = {
        "source": "github",
        "event_type": "pr.review_requested",
        "thread_key": "github:pr:zhuxixi/zima-blue-cli#315",
        "actor": "zhuxixi",
        "idempotency_key": "github:pr_labeled:zhuxixi/zima-blue-cli#315@deadbeef",
        "occurred_at": "2026-12-25T12:00:00+08:00",
        "received_at": "2026-12-25T04:00:01Z",
        "payload": {"repo": "zhuxixi/zima-blue-cli", "pr_number": 315},
        "raw_payload": {"action": "labeled", "number": 315},
        "event_id": "evt_test_001",
    }
    kwargs.update(overrides)
    return EventEnvelope.create(**kwargs)


class TestTimestampNormalization:
    def test_normalizes_offset_and_z_to_canonical_utc(self):
        assert normalize_utc_timestamp("2026-12-25T20:00:00+08:00") == "2026-12-25T12:00:00.000000Z"
        assert normalize_utc_timestamp("2026-12-25T12:00:00z") == "2026-12-25T12:00:00.000000Z"
        assert (
            normalize_utc_timestamp("2026-12-25T12:00:00.123456+00:00")
            == "2026-12-25T12:00:00.123456Z"
        )
        # Fixed-width microsecond strings preserve chronological lexicographic order within a second.
        whole = normalize_utc_timestamp("2026-12-25T12:00:47Z")
        frac = normalize_utc_timestamp("2026-12-25T12:00:47.500000Z")
        assert whole < frac

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "   ",
            None,
            12345,
            "not-a-timestamp",
            "2026-12-25",  # date-only
            "2026-12-25T12:00:00",  # naive without tz
            "2026-12-25T12:00:00Z\n",  # control char
            "2026-13-45T99:99:99Z",
        ],
    )
    def test_rejects_invalid_or_naive_timestamps(self, bad):
        with pytest.raises(ValueError):
            normalize_utc_timestamp(bad, field_name="occurred_at")


class TestEventEnvelopeSerializationAndValidation:
    def test_roundtrip_dict_and_json_preserves_all_fields(self):
        env = _sample_envelope()
        assert env.occurred_at == "2026-12-25T04:00:00.000000Z"
        assert env.received_at == "2026-12-25T04:00:01.000000Z"

        as_dict = env.to_dict()
        restored = EventEnvelope.from_dict(as_dict)
        assert restored == env

        as_json = env.to_json()
        restored_json = EventEnvelope.from_json(as_json)
        assert restored_json == env

        without_raw = env.to_dict(include_raw=False)
        assert "raw_payload" not in without_raw

    def test_from_dict_rejects_missing_required_fields_and_bad_types(self):
        with pytest.raises(ValueError, match="must be a dict"):
            EventEnvelope.from_dict(["not", "a", "dict"])

        full = _sample_envelope().to_dict()
        for required_key in (
            "event_id",
            "source",
            "event_type",
            "thread_key",
            "actor",
            "idempotency_key",
            "occurred_at",
            "received_at",
            "payload",
        ):
            broken = dict(full)
            del broken[required_key]
            with pytest.raises(ValueError, match=required_key):
                EventEnvelope.from_dict(broken)

        with pytest.raises(ValueError, match="Invalid EventEnvelope JSON"):
            EventEnvelope.from_json("{broken json")

    def test_rejects_invalid_source_event_type_and_control_chars(self):
        with pytest.raises(ValueError, match="source"):
            _sample_envelope(source="123-bad")
        with pytest.raises(ValueError, match="source"):
            _sample_envelope(source="bad source")
        with pytest.raises(ValueError, match="event_type"):
            _sample_envelope(event_type="bad event/type")
        with pytest.raises(ValueError, match="control characters"):
            _sample_envelope(thread_key="github:pr:a/b#1\x00evil")
        with pytest.raises(ValueError, match="control characters"):
            _sample_envelope(actor="alice\nbob")

    def test_rejects_overlong_scalar_fields_and_oversized_payloads(self):
        with pytest.raises(ValueError, match="event_id"):
            _sample_envelope(event_id="e" * (MAX_EVENT_ID_LEN + 1))
        with pytest.raises(ValueError, match="thread_key"):
            _sample_envelope(thread_key="t" * (MAX_THREAD_KEY_LEN + 1))
        with pytest.raises(ValueError, match="actor"):
            _sample_envelope(actor="a" * (MAX_ACTOR_LEN + 1))
        with pytest.raises(ValueError, match="idempotency_key"):
            _sample_envelope(idempotency_key="k" * (MAX_IDEMPOTENCY_KEY_LEN + 1))
        with pytest.raises(ValueError, match="payload must be a JSON object"):
            _sample_envelope(payload=["not-a-dict"])  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="payload exceeds maximum size"):
            _sample_envelope(payload={"blob": "x" * (MAX_PAYLOAD_BYTES + 10)})
        with pytest.raises(ValueError, match="raw_payload exceeds maximum size"):
            _sample_envelope(raw_payload={"blob": "y" * (MAX_RAW_PAYLOAD_BYTES + 10)})
        with pytest.raises(ValueError, match="valid JSON-serializable"):
            _sample_envelope(payload={"bad": float("nan")})

    def test_direct_constructor_validate_rejects_non_canonical_timestamps(self):
        for bad_ts in (
            "2026-12-25T20:00:00+08:00",
            "2026-12-25T12:00:00z",
            "2026-12-25T12:00:00Z",
        ):
            direct = EventEnvelope(
                event_id="evt_direct_1",
                source="github",
                event_type="pr.review_requested",
                thread_key="github:pr:owner/repo#1",
                actor="octocat",
                idempotency_key="idem-direct-1",
                occurred_at=bad_ts,
                received_at="2026-12-25T12:00:01.000000Z",
                payload={},
                raw_payload=None,
            )
            errors = direct.validate()
            assert any("canonical UTC microsecond format" in e for e in errors)
