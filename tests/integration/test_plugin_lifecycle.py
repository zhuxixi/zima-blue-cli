"""Integration tests for plugin Git lifecycle, rollback, and persistence (A5, A12)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.plugins.installer import (
    PluginInstallError,
    install_plugin,
    remove_plugin,
    update_plugin,
    validate_plugin_target,
)
from zima.plugins.scaffold import init_plugin_repo
from zima.plugins.store import PluginStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Zima Tester")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _make_bare_plugin_repo(
    tmp_path: Path, code: str, plugin_type: str = "pull-python"
) -> tuple[Path, Path, str]:
    work = tmp_path / f"src-{code}"
    bare = tmp_path / f"{code}.git"
    init_plugin_repo(code, plugin_type=plugin_type, target_dir=work, init_git=True)
    sha1 = _commit_all(work, "initial plugin v0.1.0")
    _git(work, "tag", "v0.1.0")
    subprocess.run(
        ["git", "clone", "--bare", str(work), str(bare)], check=True, capture_output=True
    )
    _git(work, "remote", "add", "origin", str(bare))
    return work, bare, sha1


class TestPluginLifecycle:
    def test_install_pin_ref_list_show_validate_update_and_remove(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        work, bare, sha1 = _make_bare_plugin_repo(tmp_path, "jira-ops", "pull-python")

        # Push a v0.2.0 commit to the bare repo so we can verify --ref v0.1.0 pinning then update!
        manifest_path = work / "zima-plugin.yaml"
        manifest_path.write_text(
            manifest_path.read_text(encoding="utf-8").replace(
                'version: "0.1.0"', 'version: "0.2.0"'
            ),
            encoding="utf-8",
        )
        sha2 = _commit_all(work, "bump to v0.2.0")
        _git(work, "tag", "v0.2.0")
        _git(work, "push", "origin", "HEAD", "--tags")
        assert sha1 != sha2

        runner = CliRunner()

        # Install pinned at v0.1.0
        res_install = runner.invoke(
            app, ["plugin", "install", str(bare), "--ref", "v0.1.0", "--json"]
        )
        assert res_install.exit_code == 0, res_install.output
        data = json.loads(res_install.output)
        assert data["plugin"]["name"] == "jira-ops"
        assert data["plugin"]["commit_sha"] == sha1
        assert data["plugin"]["version"] == "0.1.0"
        assert data["venv_created"] is True
        assert data["deps_installed"] is False
        # Zero touch on configs/
        assert not (zima_home / "configs").exists()

        # Duplicate install refused fail-closed
        res_dup = runner.invoke(app, ["plugin", "install", str(bare), "--ref", "v0.1.0"])
        assert res_dup.exit_code == 1
        assert "already installed" in res_dup.output

        # list / show / validate (post-install validate skips .venv symlinks!)
        res_list = runner.invoke(app, ["plugin", "list", "--json"])
        assert res_list.exit_code == 0
        assert len(json.loads(res_list.output)) == 1

        res_show = runner.invoke(app, ["plugin", "show", "jira-ops", "--json"])
        assert res_show.exit_code == 0
        assert json.loads(res_show.output)["commit_sha"] == sha1

        res_val = runner.invoke(app, ["plugin", "validate", "jira-ops"])
        assert res_val.exit_code == 0, res_val.output

        # Update to v0.2.0
        res_upd = runner.invoke(app, ["plugin", "update", "jira-ops", "--ref", "v0.2.0", "--json"])
        assert res_upd.exit_code == 0, res_upd.output
        upd_data = json.loads(res_upd.output)
        assert upd_data["previous_commit_sha"] == sha1
        assert upd_data["plugin"]["commit_sha"] == sha2
        assert upd_data["plugin"]["version"] == "0.2.0"

        # Add a Pull source referencing jira-ops and verify remove warns without mutating configs/
        sources_dir = zima_home / "configs" / "sources"
        sources_dir.mkdir(parents=True)
        src_yaml = sources_dir / "jira-main.yaml"
        src_yaml.write_text(
            "apiVersion: zima.io/v1\nkind: Source\nmetadata:\n  code: jira-main\n  name: Jira\n"
            "spec:\n  driver: plugin\n  plugin: jira-ops\n",
            encoding="utf-8",
        )
        original_src_text = src_yaml.read_text(encoding="utf-8")

        res_rm = runner.invoke(app, ["plugin", "remove", "jira-ops", "--json"])
        assert res_rm.exit_code == 0, res_rm.output
        rm_data = json.loads(res_rm.output)
        assert rm_data["removed"] == "jira-ops"
        assert rm_data["referencing_sources"] == ["jira-main"]
        assert src_yaml.read_text(encoding="utf-8") == original_src_text
        assert not (zima_home / "plugins" / "jira-ops").exists()

    def test_update_rolls_back_cleanly_on_venv_failure(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        plugins_dir = tmp_path / "zima-home" / "plugins"
        work, bare, sha1 = _make_bare_plugin_repo(tmp_path, "rollback-demo", "pull-python")
        outcome = install_plugin(str(bare), plugins_dir=plugins_dir)
        assert outcome.record.commit_sha == sha1

        # Push v0.2.0
        manifest_path = work / "zima-plugin.yaml"
        manifest_path.write_text(
            manifest_path.read_text(encoding="utf-8").replace(
                'version: "0.1.0"', 'version: "0.2.0"'
            ),
            encoding="utf-8",
        )
        _commit_all(work, "v0.2.0")
        _git(work, "push", "origin", "HEAD")

        # Simulate venv creation failing during update
        import zima.plugins.installer as installer_mod

        def _boom(*_args, **_kwargs):
            raise PluginInstallError("simulated venv failure")

        monkeypatch.setattr(installer_mod, "_create_python_venv_and_install_deps", _boom)

        with pytest.raises(PluginInstallError, match="simulated venv failure"):
            update_plugin("rollback-demo", plugins_dir=plugins_dir)

        # Previous v0.1.0 installation and directory must remain intact!
        store = PluginStore(plugins_dir=plugins_dir, read_only=True)
        rec = store.get_record("rollback-demo")
        assert rec is not None
        assert rec.commit_sha == sha1
        assert rec.version == "0.1.0"
        assert validate_plugin_target("rollback-demo", plugins_dir=plugins_dir).valid is True

    def test_rejects_orphan_dir_escaping_symlink_and_action_provider(self, tmp_path: Path) -> None:
        plugins_dir = tmp_path / "zima-home" / "plugins"
        work, bare, _ = _make_bare_plugin_repo(tmp_path, "orphan-demo", "pull-cli")

        # Orphan directory on disk blocks install fail-closed
        orphan = plugins_dir / "orphan-demo"
        orphan.mkdir(parents=True)
        (orphan / "stray.txt").write_text("x", encoding="utf-8")
        with pytest.raises(PluginInstallError, match="orphan"):
            install_plugin(str(bare), plugins_dir=plugins_dir)

        # Action provider reserved kind fails install
        work_act = tmp_path / "act-src"
        init_plugin_repo("act-demo", plugin_type="pull-cli", target_dir=work_act, init_git=True)
        mp = work_act / "zima-plugin.yaml"
        mp.write_text(
            mp.read_text(encoding="utf-8").replace("kind: pull-source", "kind: action-provider"),
            encoding="utf-8",
        )
        _commit_all(work_act, "reserved action provider")
        # Offline validate succeeds with warning, install rejects fail-closed
        rep = validate_plugin_target(str(work_act))
        assert rep.valid is True
        assert any("reserved" in w.lower() for w in rep.warnings)
        with pytest.raises(PluginInstallError, match="reserved"):
            install_plugin(str(work_act), plugins_dir=plugins_dir)

        # Escaping symlink in repo fails install
        outside = tmp_path / "host-secret.txt"
        outside.write_text("top-secret", encoding="utf-8")
        work_sym = tmp_path / "sym-src"
        init_plugin_repo("sym-demo", plugin_type="pull-cli", target_dir=work_sym, init_git=True)
        (work_sym / "src" / "leak.txt").symlink_to(outside)
        _commit_all(work_sym, "add escaping symlink")
        with pytest.raises(PluginInstallError, match="escapes plugin repository root"):
            install_plugin(str(work_sym), plugins_dir=plugins_dir)

    def test_plugin_persistence_across_zima_reinstall(self, tmp_path: Path) -> None:
        """A12: Installed plugins in <ZIMA_HOME>/plugins/ remain intact across Zima upgrades."""
        zima_home = tmp_path / "zima-home"
        plugins_dir = zima_home / "plugins"
        _, bare, sha1 = _make_bare_plugin_repo(tmp_path, "persist-demo", "pull-python")

        install_plugin(str(bare), plugins_dir=plugins_dir)

        # Simulate wiping/recreating a separate Zima tool install dir while ZIMA_HOME persists
        fake_tool_dir = tmp_path / "uv-tool-zima-v0.12"
        fake_tool_dir.mkdir()
        (fake_tool_dir / "marker").write_text("old-zima", encoding="utf-8")
        import shutil

        shutil.rmtree(fake_tool_dir)

        fresh_store = PluginStore(plugins_dir=plugins_dir, read_only=True)
        rec = fresh_store.get_record("persist-demo")
        assert rec is not None
        assert rec.commit_sha == sha1
        assert validate_plugin_target("persist-demo", plugins_dir=plugins_dir).valid is True
        remove_plugin("persist-demo", plugins_dir=plugins_dir)
        assert fresh_store.list_records() == []

    def test_update_does_not_rollback_committed_update_if_backup_cleanup_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        plugins_dir = tmp_path / "zima-home" / "plugins"
        work, bare, _ = _make_bare_plugin_repo(tmp_path, "cleanup-demo", "pull-cli")
        install_plugin(str(bare), plugins_dir=plugins_dir)

        mp = work / "zima-plugin.yaml"
        mp.write_text(
            mp.read_text(encoding="utf-8").replace('version: "0.1.0"', 'version: "0.2.0"'),
            encoding="utf-8",
        )
        sha2 = _commit_all(work, "v0.2.0")
        _git(work, "push", "origin", "HEAD")

        import zima.plugins.installer as installer_mod

        real_rm = installer_mod.remove_tree_readonly_safe

        def _fail_backup_cleanup(path: Path) -> None:
            if ".backup" in str(path):
                raise PermissionError("simulated locked backup file")
            real_rm(path)

        monkeypatch.setattr(installer_mod, "remove_tree_readonly_safe", _fail_backup_cleanup)
        outcome = update_plugin("cleanup-demo", plugins_dir=plugins_dir)
        assert outcome.record.commit_sha == sha2
        assert outcome.record.version == "0.2.0"
        assert validate_plugin_target("cleanup-demo", plugins_dir=plugins_dir).valid is True

    def test_binary_corrupt_installed_json_handled_cleanly(self, tmp_path: Path) -> None:
        plugins_dir = tmp_path / "zima-home" / "plugins"
        plugins_dir.mkdir(parents=True)
        (plugins_dir / "installed.json").write_bytes(b"\xff\xfe\x00invalid-utf8")
        store = PluginStore(plugins_dir=plugins_dir, read_only=True)
        recs, err = store.list_records_with_error()
        assert recs == []
        assert "Failed to read plugin registry" in err
