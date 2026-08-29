"""Tests for config: read paths must be side-effect free; readonly compat."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_config(path: Path, marker: str, *, valid_project_schema: bool = False):
    payload = {"marker": marker}
    if valid_project_schema:
        payload.update(
            {
                "version": "4.8.1",
                "paths": {"data_dir": "data"},
                "storage": {"backend": "file"},
            }
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_config_read_does_not_create_file(tmp_path, monkeypatch):
    """读路径（实例化 + get）不落盘，只有显式 init/set 才创建 config.json。"""
    import config as cfg_mod

    config_path = tmp_path / "config.json"
    monkeypatch.setenv("OPC_CONFIG", str(config_path))

    cfg = cfg_mod.Config()
    assert cfg.get("storage.backend") == "file"
    assert cfg.get("version") is not None
    assert not config_path.exists(), "config get 不应该静默创建 config.json"


def test_config_set_creates_file(tmp_path, monkeypatch):
    import config as cfg_mod

    config_path = tmp_path / "config.json"
    monkeypatch.setenv("OPC_CONFIG", str(config_path))

    cfg = cfg_mod.Config()
    cfg.set("storage.backend", "sqlite")
    assert config_path.exists()
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["storage"]["backend"] == "sqlite"


def test_opc_config_wins_over_opc_home_and_cwd(tmp_path, monkeypatch):
    import config as cfg_mod

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    explicit = tmp_path / "explicit.json"
    opc_home = tmp_path / "opc-home"
    _write_config(explicit, "explicit")
    _write_config(opc_home / "config.json", "opc-home")
    _write_config(cwd / "config.json", "cwd", valid_project_schema=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("OPC_CONFIG", str(explicit))
    monkeypatch.setenv("OPC_HOME", str(opc_home))

    cfg = cfg_mod.Config(project_mode=True)

    assert cfg.config_file == explicit
    assert cfg.get("marker") == "explicit"


def test_opc_home_wins_over_unrelated_cwd_config(tmp_path, monkeypatch):
    import config as cfg_mod

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    opc_home = tmp_path / "opc-home"
    _write_config(opc_home / "config.json", "opc-home")
    _write_config(cwd / "config.json", "cwd", valid_project_schema=True)
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("OPC_CONFIG", raising=False)
    monkeypatch.setenv("OPC_HOME", str(opc_home))

    cfg = cfg_mod.Config(project_mode=True)

    assert cfg.config_file == opc_home / "config.json"
    assert cfg.get("marker") == "opc-home"


def test_user_config_wins_over_unrelated_cwd_config(tmp_path, monkeypatch):
    import config as cfg_mod

    home = tmp_path / "home"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    user_config = home / ".opc-team" / "config.json"
    _write_config(user_config, "user")
    _write_config(cwd / "config.json", "cwd", valid_project_schema=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("OPC_CONFIG", raising=False)
    monkeypatch.delenv("OPC_HOME", raising=False)

    cfg = cfg_mod.Config(project_mode=True)

    assert cfg.config_file == user_config
    assert cfg.get("marker") == "user"


def test_cwd_config_requires_explicit_project_mode(tmp_path, monkeypatch):
    import config as cfg_mod

    home = tmp_path / "home"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    project_config = cwd / "config.json"
    _write_config(project_config, "project", valid_project_schema=True)
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("OPC_CONFIG", raising=False)
    monkeypatch.delenv("OPC_HOME", raising=False)

    regular = cfg_mod.Config()
    project = cfg_mod.Config(project_mode=True)

    assert regular.config_file == home / ".opc-team" / "config.json"
    assert regular.get("marker") is None
    assert project.config_file == project_config
    assert project.get("marker") == "project"


def test_project_mode_rejects_cwd_config_with_invalid_schema(tmp_path, monkeypatch):
    import config as cfg_mod

    home = tmp_path / "home"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    _write_config(cwd / "config.json", "not-opc")
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("OPC_CONFIG", raising=False)
    monkeypatch.delenv("OPC_HOME", raising=False)

    with pytest.raises(ValueError, match="项目配置"):
        cfg_mod.Config(project_mode=True)


def test_readonly_mode_top_level_also_blocks(opc_env, capsys):
    """顶层 readonly_mode 写法与 features.readonly_mode 等效。"""
    import runtime
    cfg = opc_env["config"]
    cfg.set("readonly_mode", True)

    with pytest.raises(SystemExit):
        runtime.require_writable("写入测试")

    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["success"] is False
    assert "readonly_mode" in payload["error"]


def test_readonly_mode_features_form_blocks(opc_env, capsys):
    import runtime
    cfg = opc_env["config"]
    cfg.set("features.readonly_mode", True)

    with pytest.raises(SystemExit):
        runtime.require_writable("写入测试")

    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["success"] is False
