from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import pytest

from jobstreetracer import setup


@pytest.fixture
def linux_env(tmp_path: Path, monkeypatch):
    """Force the Linux code path with an isolated XDG_CONFIG_HOME and no systemctl."""
    xdg = tmp_path / "config"
    xdg.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    # Pretend systemctl is not installed so nothing shells out to a real init system.
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    return xdg


# --------------------------------------------------------------------------
# Detection helpers
# --------------------------------------------------------------------------
def test_package_root_contains_src() -> None:
    root = setup.package_root()
    assert (root / "src" / "jobstreetracer").is_dir()


def test_detect_static_dir_finds_web_dist(tmp_path: Path) -> None:
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    assert setup.detect_static_dir(root=tmp_path) == dist.resolve()


def test_detect_static_dir_prefers_web_dist_over_root_dist(tmp_path: Path) -> None:
    for name in ("web/dist", "dist"):
        d = tmp_path / name
        d.mkdir(parents=True)
        (d / "index.html").write_text("<html></html>", encoding="utf-8")
    assert setup.detect_static_dir(root=tmp_path) == (tmp_path / "web" / "dist").resolve()


def test_detect_static_dir_missing_returns_none(tmp_path: Path) -> None:
    assert setup.detect_static_dir(root=tmp_path) is None


def test_detect_config_path_plain(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text("[app]\n", encoding="utf-8")
    assert setup.detect_config_path(root=tmp_path) == cfg.resolve()


def test_detect_config_path_env_takes_precedence(tmp_path: Path, monkeypatch) -> None:
    local = tmp_path / "config.toml"
    local.write_text("[app]\n", encoding="utf-8")
    env_cfg = tmp_path / "elsewhere.toml"
    env_cfg.write_text("[app]\n", encoding="utf-8")
    monkeypatch.setenv("JOBSTREETRACER_CONFIG", str(env_cfg))
    assert setup.detect_config_path(root=tmp_path) == env_cfg.resolve()


def test_detect_config_path_env_missing_falls_back(tmp_path: Path, monkeypatch) -> None:
    local = tmp_path / "config.toml"
    local.write_text("[app]\n", encoding="utf-8")
    monkeypatch.setenv("JOBSTREETRACER_CONFIG", str(tmp_path / "gone.toml"))
    assert setup.detect_config_path(root=tmp_path) == local.resolve()


def test_detect_config_path_none(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    assert setup.detect_config_path(root=tmp_path) is None


# --------------------------------------------------------------------------
# Command composition
# --------------------------------------------------------------------------
def test_resolve_bridge_command_minimal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    cmd = setup.resolve_bridge_command(root=tmp_path, host="127.0.0.1", port=9000)
    assert cmd[:2] == [sys.executable, "-m"]
    assert cmd[2:5] == ["jobstreetracer.bridge", "--host", "127.0.0.1"]
    assert cmd[5:7] == ["--port", "9000"]
    assert "--config" not in cmd
    assert "--static" not in cmd


def test_resolve_bridge_command_includes_detected_paths(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text("[app]\n", encoding="utf-8")
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")

    cmd = setup.resolve_bridge_command(root=tmp_path)

    assert cmd[cmd.index("--config") + 1] == str(cfg.resolve())
    assert cmd[cmd.index("--static") + 1] == str(dist.resolve())


def test_resolve_bridge_command_explicit_overrides(tmp_path: Path) -> None:
    config_path = tmp_path / "custom.toml"
    config_path.write_text('[app]\n', encoding='utf-8')
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    cmd = setup.resolve_bridge_command(
        root=tmp_path, config_path=config_path, static_dir=static_dir
    )
    assert cmd[cmd.index("--config") + 1] == str(config_path.resolve())
    assert cmd[cmd.index("--static") + 1] == str(static_dir.resolve())

def test_resolve_bridge_command_missing_explicit_paths_fall_back(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text("[app]\n", encoding="utf-8")
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    cmd = setup.resolve_bridge_command(
        root=tmp_path,
        config_path=tmp_path / "missing.toml",
        static_dir=tmp_path / "missing-dist",
    )
    # Falls back to detected paths instead of baking broken explicit ones.
    assert cmd[cmd.index("--config") + 1] == str(cfg.resolve())
    assert cmd[cmd.index("--static") + 1] == str(dist.resolve())



def test_command_string_posix_quoting(monkeypatch) -> None:
    monkeypatch.setattr(os, "name", "posix")
    cmd = ["python3", "-m", "pkg", "--msg", "a b"]
    assert setup.command_string(cmd) == "python3 -m pkg --msg 'a b'"


def _desktop_exec_split(line: str) -> list[str]:
    """Tokenize an Exec value per the Desktop Entry Specification."""
    args: list[str] = []
    cur: list[str] = []
    quoted = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
            i += 1
            continue
        if ch.isspace() and not quoted:
            if cur:
                args.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur or quoted:
        args.append("".join(cur))
    return args


def test_desktop_exec_string_quotes_spaces_and_specials() -> None:
    cmd = [
        "/home/sam/My Projects/.venv/bin/python",
        "-m",
        "jobstreetracer.bridge",
        "--msg",
        'say "hi" $now',
    ]
    line = setup._desktop_exec_string(cmd)
    assert "My Projects" in line
    args = _desktop_exec_split(line)
    assert args[0] == "/home/sam/My Projects/.venv/bin/python"
    assert args[4] == 'say "hi" $now'


def test_desktop_exec_string_escapes_percent() -> None:
    line = setup._desktop_exec_string(["python3", "--pct", "50%"])
    assert "50%%" in line
    # Field-code expansion turns %% back into a literal %.
    assert _desktop_exec_split(line.replace("%%", "%"))[2] == "50%"


def test_write_linux_desktop_exec_survives_spaces_in_root(
    linux_env: Path, tmp_path: Path, monkeypatch
) -> None:
    """A checkout path with spaces must tokenize back to the original command."""
    root = tmp_path / "My Projects" / "jobstreetracer"
    root.mkdir(parents=True)
    cmd = setup.resolve_bridge_command(
        root=root,
        config_path=root / "config.toml",
        static_dir=root / "web" / "dist",
        host="127.0.0.1",
        port=8765,
    )
    setup._write_linux_desktop(cmd)
    desktop = linux_env / "autostart" / setup.LINUX_DESKTOP_ID
    content = desktop.read_text(encoding="utf-8")
    exec_value = next(
        line[len("Exec="):] for line in content.splitlines() if line.startswith("Exec=")
    )
    assert _desktop_exec_split(exec_value) == cmd
    # Single-quote shell quoting must not appear in a Desktop Entry Exec line.
    assert "'" not in exec_value


def _systemd_exec_split(line: str) -> list[str]:
    """Tokenize an ExecStart value per systemd.syntax quoting rules."""
    args: list[str] = []
    cur: list[str] = []
    quoted = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            cur.append(line[i + 1])
            i += 2
            continue
        if ch == '"':
            quoted = not quoted
            i += 1
            continue
        if ch.isspace() and not quoted:
            if cur:
                args.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur or quoted:
        args.append("".join(cur))
    return args


def test_systemd_exec_string_quotes_spaces_and_specials() -> None:
    cmd = [
        "/home/sam/My Projects/.venv/bin/python",
        "-m",
        "jobstreetracer.bridge",
        "--msg",
        'say "hi" $now',
    ]
    line = setup._systemd_exec_string(cmd)
    assert "My Projects" in line
    args = _systemd_exec_split(line)
    # $$ is the systemd literal-$ escape; reverse it for comparison.
    assert [a.replace("$$", "$") for a in args] == cmd


def test_systemd_exec_string_escapes_percent() -> None:
    line = setup._systemd_exec_string(["python3", "--pct", "50%"])
    assert "50%%" in line
    assert _systemd_exec_split(line.replace("%%", "%"))[2] == "50%"


def test_write_linux_user_service_exec_survives_spaces_in_root(
    linux_env: Path, tmp_path: Path
) -> None:
    """A checkout path with spaces must tokenize back to the original command."""
    root = tmp_path / "My Projects" / "jobstreetracer"
    root.mkdir(parents=True)
    cmd = setup.resolve_bridge_command(
        root=root,
        config_path=root / "config.toml",
        static_dir=root / "web" / "dist",
        host="127.0.0.1",
        port=8765,
    )
    setup._write_linux_user_service(cmd)
    unit = linux_env / "systemd" / "user" / setup.LINUX_USER_UNIT
    content = unit.read_text(encoding="utf-8")
    exec_value = next(
        line[len("ExecStart=") :]
        for line in content.splitlines()
        if line.startswith("ExecStart=")
    )
    assert [a.replace("$$", "$").replace("%%", "%") for a in _systemd_exec_split(exec_value)] == cmd
    # shlex single-quote quoting must not appear in a systemd ExecStart line.
    assert "'" not in exec_value


# --------------------------------------------------------------------------
# Autostart state machine (linux-login via .desktop)
# --------------------------------------------------------------------------
def test_autostart_status_disabled_by_default(linux_env: Path) -> None:
    state = setup.autostart_status()
    assert state.supported is True
    assert state.enabled is False
    assert state.method == "linux-login"
    assert state.error == ""


def test_enable_disable_autostart_roundtrip(linux_env: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    state = setup.enable_autostart(root=tmp_path, host="127.0.0.1", port=8765)
    assert state.enabled is True
    assert state.method == "linux-login"

    desktop = linux_env / "autostart" / setup.LINUX_DESKTOP_ID
    assert desktop.is_file()
    content = desktop.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in content
    assert setup.APP_NAME in content
    assert "Exec=" in content

    status = setup.autostart_status()
    assert status.enabled is True
    assert status.path == str(desktop)

    disabled = setup.disable_autostart()
    assert disabled.enabled is False
    assert not desktop.exists()


def test_enable_autostart_method_override(linux_env: Path, tmp_path: Path) -> None:
    # An unknown method name falls back to linux-login.
    state = setup.enable_autostart(root=tmp_path, method="bogus")
    assert state.method == "linux-login"
    assert (linux_env / "autostart" / setup.LINUX_DESKTOP_ID).is_file()


def test_enable_autostart_user_service_writes_unit(linux_env: Path, tmp_path: Path) -> None:
    state = setup.enable_autostart(root=tmp_path, method="linux-user-service")
    assert state.enabled is True
    assert state.method == "linux-user-service"

    unit = linux_env / "systemd" / "user" / setup.LINUX_USER_UNIT
    assert unit.is_file()
    content = unit.read_text(encoding="utf-8")
    assert "[Service]" in content
    assert "ExecStart=" in content

    # Status should report the unit's presence, and disable should remove it.
    status = setup.autostart_status()
    assert status.enabled is False  # systemctl unavailable => cannot confirm enabled
    assert status.method == "linux-user-service"
    assert status.detail == "systemd user service is installed."

    disabled = setup.disable_autostart()
    assert disabled.enabled is False
    assert not unit.exists()


def test_enable_autostart_linux_login_removes_user_service(linux_env: Path, tmp_path: Path) -> None:
    service_state = setup.enable_autostart(root=tmp_path, method="linux-user-service")
    assert service_state.enabled is True
    unit = linux_env / "systemd" / "user" / setup.LINUX_USER_UNIT
    assert unit.is_file()

    login_state = setup.enable_autostart(root=tmp_path, method="linux-login")
    assert login_state.enabled is True
    assert login_state.method == "linux-login"

    desktop = linux_env / "autostart" / setup.LINUX_DESKTOP_ID
    assert desktop.is_file()
    assert not unit.exists()


def test_enable_autostart_reports_write_failure(linux_env: Path, tmp_path: Path, monkeypatch) -> None:
    def boom(cmd: list[str]) -> Path:
        raise OSError("disk on fire")

    monkeypatch.setattr(setup, "_write_linux_desktop", boom)
    state = setup.enable_autostart(root=tmp_path)
    assert state.enabled is False
    assert "disk on fire" in state.error
    assert state.detail == "Failed to enable autostart."


def test_enable_autostart_failure_preserves_previous_artifact(
    linux_env: Path, tmp_path: Path, monkeypatch
) -> None:
    service_state = setup.enable_autostart(root=tmp_path, method="linux-user-service")
    assert service_state.enabled is True
    unit = linux_env / "systemd" / "user" / setup.LINUX_USER_UNIT
    assert unit.is_file()

    def boom(cmd: list[str]) -> Path:
        raise OSError("disk on fire")

    monkeypatch.setattr(setup, "_write_linux_desktop", boom)
    state = setup.enable_autostart(root=tmp_path, method="linux-login")
    assert state.enabled is False
    assert "disk on fire" in state.error
    # The previously working unit must survive the failed enable.
    assert unit.is_file()


def test_disable_autostart_is_idempotent(linux_env: Path, tmp_path: Path) -> None:
    state = setup.disable_autostart(root=tmp_path)
    assert state.supported is True
    assert state.enabled is False


# --------------------------------------------------------------------------
# macOS code path (fake HOME)
# --------------------------------------------------------------------------
def test_macos_autostart_roundtrip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    state = setup.enable_autostart(root=tmp_path)
    assert state.enabled is True
    assert state.method == "macos-login"

    plist = tmp_path / "Library" / "LaunchAgents" / setup.MACOS_PLIST
    assert plist.is_file()
    assert "<key>RunAtLoad</key>" in plist.read_text(encoding="utf-8")

    assert setup.autostart_status().enabled is True

    setup.disable_autostart()
    assert not plist.exists()
    assert setup.autostart_status().enabled is False


def test_macos_launch_agent_escapes_xml_in_args(tmp_path: Path, monkeypatch) -> None:
    import plistlib

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    cmd = ["/opt/R&D/python", "-m", "jobstreetracer.bridge", "--msg", "a <b> & c"]
    setup._write_macos_launch_agent(cmd)
    plist_path = tmp_path / "Library" / "LaunchAgents" / setup.MACOS_PLIST
    raw = plist_path.read_bytes()
    parsed = plistlib.loads(raw)
    assert parsed["ProgramArguments"] == cmd


# --------------------------------------------------------------------------
# Unknown platform
# --------------------------------------------------------------------------
def test_unknown_platform_unsupported(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "plan9")
    monkeypatch.setattr(os, "name", "plan9")
    status = setup.autostart_status(root=tmp_path)
    assert status.supported is False
    assert status.enabled is False
    assert status.method == "unknown"

    enabled = setup.enable_autostart(root=tmp_path)
    assert enabled.supported is False

    disabled = setup.disable_autostart(root=tmp_path)
    assert disabled.supported is False


# --------------------------------------------------------------------------
# setup_status aggregate
# --------------------------------------------------------------------------
def test_setup_status_reports_discovered_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(setup.shutil, "which", lambda name: None)
    # Isolate from the real ~/.config/autostart, which may contain a live entry.
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    cfg = tmp_path / "config.toml"
    cfg.write_text("[app]\n", encoding="utf-8")
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")

    info = setup.setup_status(root=tmp_path, host="127.0.0.1", port=8765)

    assert info["config_path"] == str(cfg.resolve())
    assert info["static_dir"] == str(dist.resolve())
    assert info["feed_url"] == "http://127.0.0.1:8765/api/feed"
    assert info["pwa_url"] == "http://127.0.0.1:8765/jobstreetracer/"
    assert info["autostart"]["enabled"] is False
    assert info["command_string"].startswith(sys.executable)


def test_setup_status_falls_back_to_github_pages(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    info = setup.setup_status(root=tmp_path)
    assert info["static_dir"] == ""
    assert info["config_path"] == ""
    assert info["pwa_url"] == "https://brrrassica.github.io/jobstreetracer/"


# --------------------------------------------------------------------------
# cmd_setup exit codes
# --------------------------------------------------------------------------
def _setup_args(**overrides):
    defaults = dict(
        install_command=False,
        enable_autostart=True,
        disable_autostart=False,
        json=True,
        host="127.0.0.1",
        port=8765,
        config=None,
        method="auto",
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_cmd_setup_json_returns_nonzero_on_error(monkeypatch, capsys) -> None:
    from jobstreetracer import cli

    failing = setup.AutostartState(
        supported=True,
        enabled=False,
        method="linux-login",
        error="disk on fire",
        detail="Failed to enable autostart.",
    )
    monkeypatch.setattr(cli, "enable_autostart", lambda **kwargs: failing)
    assert cli.cmd_setup(_setup_args()) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] == "disk on fire"


def test_cmd_setup_json_returns_zero_on_success(monkeypatch, capsys) -> None:
    from jobstreetracer import cli

    ok = setup.AutostartState(
        supported=True,
        enabled=True,
        method="linux-login",
        detail="Autostart enabled via linux-login.",
    )
    monkeypatch.setattr(cli, "enable_autostart", lambda **kwargs: ok)
    assert cli.cmd_setup(_setup_args()) == 0


# --------------------------------------------------------------------------
# Install help text
# --------------------------------------------------------------------------
def test_install_command_text_posix(monkeypatch) -> None:
    monkeypatch.setattr(os, "name", "posix")
    text = setup.install_command_text(root=Path("/opt/app"))
    assert 'cd "/opt/app"' in text
    assert ".venv/bin/pip install -e ." in text
    assert "--enable-autostart" in text


def test_install_command_text_windows(monkeypatch, tmp_path: Path) -> None:
    # os.name is patched but the Path itself stays a posix path so resolve()
    # works; the windows branch only emits static command text anyway.
    monkeypatch.setattr(os, "name", "nt")
    text = setup.install_command_text(root=tmp_path)
    assert f'cd /d "{tmp_path.resolve()}"' in text
    assert "\r\n" in text
    assert ".venv\\Scripts\\pip install -e ." in text
    assert "--enable-autostart" in text

def test_setup_status_warns_for_missing_explicit_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("JOBSTREETRACER_CONFIG", raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    info = setup.setup_status(
        root=tmp_path,
        config_path=tmp_path / "missing.toml",
        static_dir=tmp_path / "missing-dist",
    )
    assert info["config_path"] == ""
    assert info["static_dir"] == ""
    assert any("missing.toml" in w for w in info["warnings"])
    assert any("missing-dist" in w for w in info["warnings"])
