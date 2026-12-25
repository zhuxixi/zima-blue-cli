"""Static contract tests for Docker image, Compose example, and deployment docs (#313)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestDockerfileContracts:
    def test_dockerfile_is_systemd_free_uses_tini_non_root_and_healthcheck(self):
        dockerfile = REPO_ROOT / "Dockerfile"
        assert dockerfile.exists()
        content = dockerfile.read_text(encoding="utf-8")

        assert "FROM python:3.12-slim" in content
        assert "tini" in content
        assert 'ENTRYPOINT ["/usr/bin/tini", "--"]' in content
        assert 'CMD ["zima", "serve", "--foreground"]' in content
        assert "HEALTHCHECK" in content
        assert "zima.serve.healthcheck" in content
        assert 'ZIMA_HOME="/data/.zima"' in content
        assert "USER zima" in content
        # Must not install systemd inside the lightweight container image.
        assert "apt-get install" in content
        assert "systemd" not in content.lower().replace("no systemd", "").replace(
            "systemd-free", ""
        )

    def test_dockerignore_excludes_git_worktrees_and_local_envs(self):
        dockerignore = REPO_ROOT / ".dockerignore"
        assert dockerignore.exists()
        lines = {
            line.strip()
            for line in dockerignore.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        for required in {".git", ".worktrees", ".venv", ".env", "tests"}:
            assert required in lines


class TestDockerComposeAndDocsContracts:
    def test_example_compose_is_valid_yaml_with_restart_grace_and_zima_home_volume(self):
        compose_path = REPO_ROOT / "examples" / "docker" / "docker-compose.yml"
        env_example = REPO_ROOT / "examples" / "docker" / ".env.example"
        assert compose_path.exists()
        assert env_example.exists()

        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        svc = data["services"]["zima-gateway"]
        assert svc["restart"] == "unless-stopped"
        assert svc["stop_grace_period"] == "30s"
        assert svc["environment"]["ZIMA_HOME"] == "/data/.zima"
        assert "ZIMA_WEBHOOK_SECRET" in svc["environment"]
        assert any("/data/.zima" in str(v) for v in svc["volumes"])
        assert "zima.serve.healthcheck" in " ".join(svc["healthcheck"]["test"])

    def test_docker_guide_documents_key_operational_topics(self):
        guide = REPO_ROOT / "docs" / "guides" / "docker.md"
        assert guide.exists()
        text = guide.read_text(encoding="utf-8")
        for needle in (
            "tini",
            "HEALTHCHECK",
            "ZIMA_HOME",
            "ZIMA_WEBHOOK_SECRET",
            "stop_grace_period",
            "zima serve --foreground",
        ):
            assert needle in text
