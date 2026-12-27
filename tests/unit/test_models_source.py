"""Unit tests for declarative Pull SourceConfig model (#350)."""

from __future__ import annotations

import yaml

from zima.models.source import SourceConfig


class TestSourceConfig:
    def test_plugin_source_roundtrip_and_validation(self):
        src = SourceConfig.create(
            code="local-tickets",
            name="Local Tickets",
            description="Incremental JSONL poller",
            driver="plugin",
            plugin="file-jsonl",
            interval_seconds=10.0,
            timeout_seconds=15.0,
            max_events_per_poll=100,
            config={"path": "/tmp/tickets.jsonl"},
        )
        assert src.validate() == []
        assert src.source_name == "local-tickets"

        dumped = src.to_yaml()
        parsed = SourceConfig.from_yaml(dumped)
        assert parsed.kind == "Source"
        assert parsed.metadata.code == "local-tickets"
        assert parsed.driver == "plugin"
        assert parsed.plugin == "file-jsonl"
        assert parsed.interval_seconds == 10.0
        assert parsed.timeout_seconds == 15.0
        assert parsed.max_events_per_poll == 100
        assert parsed.config == {"path": "/tmp/tickets.jsonl"}
        assert parsed.validate() == []

    def test_cli_source_validation_and_camel_case_deserialization(self):
        raw = yaml.safe_load("""
apiVersion: zima.io/v1
kind: Source
metadata:
  code: jira-ops
  name: "Jira OPS"
spec:
  enabled: true
  driver: cli
  command: ["python3", "/opt/poll.py", "--mode", "fast"]
  cwd: /opt
  intervalSeconds: 20
  timeoutSeconds: 12
  maxEventsPerPoll: 50
  maxOutputBytes: 65536
  backoffBaseSeconds: 2
  backoffMaxSeconds: 60
  config:
    project: OPS
""")
        src = SourceConfig.from_dict(raw)
        assert src.validate() == []
        assert src.driver == "cli"
        assert src.command == ["python3", "/opt/poll.py", "--mode", "fast"]
        assert src.cwd == "/opt"
        assert src.interval_seconds == 20
        assert src.max_output_bytes == 65536

    def test_invalid_codes_and_drivers_fail_closed(self):
        # Digit-leading code rejected to stay compatible with EventEnvelope.source regex
        bad_code = SourceConfig.create(
            code="123-source",
            name="Bad Code",
            driver="plugin",
            plugin="file-jsonl",
        )
        assert any("lowercase letter" in err for err in bad_code.validate())

        bad_driver = SourceConfig.create(
            code="bad-drv",
            name="Bad Driver",
            driver="http-push",
        )
        assert any("spec.driver" in err for err in bad_driver.validate())

        # Plugin driver missing plugin & having command
        bad_plugin = SourceConfig.create(
            code="bad-plugin",
            name="Bad Plugin",
            driver="plugin",
            plugin="",
            command=["echo", "hi"],
        )
        errs = bad_plugin.validate()
        assert any("spec.plugin is required" in e for e in errs)
        assert any("spec.command cannot be set" in e for e in errs)

        # CLI driver empty command & having plugin
        bad_cli = SourceConfig.create(
            code="bad-cli",
            name="Bad CLI",
            driver="cli",
            plugin="file-jsonl",
            command=[],
        )
        errs_cli = bad_cli.validate()
        assert any("spec.command must be a non-empty list" in e for e in errs_cli)
        assert any("spec.plugin cannot be set" in e for e in errs_cli)

    def test_numeric_bounds_and_bool_guards(self):
        src = SourceConfig.create(
            code="bounds-check",
            name="Bounds",
            driver="cli",
            command=["python3", "poll.py"],
            interval_seconds=0.01,
            timeout_seconds=True,  # type: ignore[arg-type]
            max_events_per_poll=0,
            max_output_bytes=512,
            backoff_base_seconds=60.0,
            backoff_max_seconds=30.0,
        )
        errs = src.validate()
        assert any("intervalSeconds" in e for e in errs)
        assert any("timeoutSeconds" in e for e in errs)
        assert any("maxEventsPerPoll" in e for e in errs)
        assert any("maxOutputBytes" in e for e in errs)
        assert any("backoffMaxSeconds must be >=" in e for e in errs)
