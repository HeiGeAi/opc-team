import json
import os
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_installer_selftest_removes_its_temporary_task(tmp_path):
    checkout = tmp_path / "opc-team"
    shutil.copytree(
        ROOT,
        checkout,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", "build", "data", "output"),
    )
    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")

    result = subprocess.run(
        ["bash", "install.sh", "-p", "generic", "--skip-env", "--skip-deps", "-t"],
        cwd=checkout,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert list((checkout / "data" / "tasks").glob("*.json")) == []
    agent_records = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in (checkout / "data" / "agents").glob("**/*.json")
    ]
    assert all(record.get("current_task_id") is None for record in agent_records)


def test_generated_commands_work_under_quoted_home(tmp_path):
    """Check the command copied from the installed skill, including shell quoting."""
    import shlex

    checkout = tmp_path / "source"
    shutil.copytree(
        ROOT,
        checkout,
        ignore=shutil.ignore_patterns(".git", "__pycache__", "*.egg-info", "build", "data", "output"),
    )
    home = tmp_path / "User Demo 中文's home"
    env = {**os.environ, "HOME": str(home)}
    result = subprocess.run(
        ["bash", "install.sh", "-p", "claude_code", "--skip-env", "--skip-deps"],
        cwd=checkout, env=env, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    bundle = home / ".claude" / "skills" / "opc-team"
    text = (bundle / "SKILL.md").read_text(encoding="utf-8")
    command = next(s for s in text.splitlines() if s.startswith("OPC_CONFIG=") and
                   "deal_guard.py rules" in s)
    assert shlex.split(command) == [
        "OPC_CONFIG=" + str(bundle / "config.json"), "python3",
        str(bundle / "tools" / "deal_guard.py"), "rules",
    ]
    run = subprocess.run(["bash", "-c", command], cwd=tmp_path, env=env, text=True,
                         capture_output=True, timeout=30)
    assert run.returncode == 0, run.stderr
