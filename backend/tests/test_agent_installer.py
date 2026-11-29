"""Run the compute agent installer against a throwaway host tree (#436).

System paths in a copy of the script point below ``tmp_path`` and every command
that would change the host is a logging stub, so no root access is needed.
"""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "deploy" / "scripts" / "install-agent.sh"
HOST_ID = "5e092968-d9ae-4a11-814e-03910bae0f9d"
CREDENTIALS = ("config.json", "agent.key", "agent.crt", "ca.crt")

STUB = r"""#!/bin/bash
name="$(basename "$0")"
line="${name} $*"
echo "${line//$'\n'/ }" >>"${STUB_LOG}"
case "${name}" in
  uname) echo x86_64 ;;
  id) if [[ "$1" == -gn ]]; then echo "$2-group"; fi ;;
  dpkg-query)
    package="${@: -1}"
    if [[ " ${MISSING_PACKAGES:-} " == *" ${package} "* ]]; then exit 1; fi
    echo installed ;;
  apt-get) echo "needrestart=${NEEDRESTART_SUSPEND:-}" >>"${STUB_LOG}" ;;
  runuser) shift 3; exec "$@" ;;
  python3)
    if [[ "$1" == -m ]]; then
      mkdir -p "$3/bin"
      cp "$0" "$3/bin/python"
      chmod "${VENV_MODE:-755}" "$3/bin" "$3/bin/python"
    else
      exec "${REAL_PYTHON}" "$@"
    fi ;;
  systemd-run) cat >"${STUB_LOG}.stdin" ;;
  systemctl)
    if [[ "$1" == is-active ]]; then exit "${AGENT_INACTIVE:-0}"; fi
    if [[ "$1" == show ]]; then
      # The first reading of each property is the baseline; later ones may differ.
      counter="${STUB_LOG}.show.$4"
      echo >>"${counter}"
      if [[ "$(wc -l <"${counter}")" -eq 1 ]]; then
        case "$4" in MainPID) echo "${MAINPID_FIRST:-4242}" ;; NRestarts) echo 0 ;; esac
      else
        case "$4" in MainPID) echo "${MAINPID_LATER:-4242}" ;; NRestarts) echo "${NRESTARTS_LATER:-0}" ;; esac
      fi
    fi ;;
  install)
    directory=0
    paths=()
    while [[ "$#" -gt 0 ]]; do
      case "$1" in
        -d) directory=1 ;;
        -m|-o|-g) shift ;;
        *) paths+=("$1") ;;
      esac
      shift
    done
    if [[ "${directory}" -eq 1 ]]; then
      mkdir -p "${paths[@]}"
    else
      cp "${paths[0]}" "${paths[1]}"
    fi ;;
esac
"""

STUBBED = (
    "uname", "id", "dpkg-query", "apt-get", "runuser", "python3", "systemd-run",
    "systemctl", "install", "usermod", "useradd", "getent", "visudo", "sleep",
)


class Host:
    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "host"
        self.release = tmp_path / "release"
        self.log = tmp_path / "commands.log"
        self.bin = tmp_path / "bin"
        self.etc = self.root / "etc/nova-ve"
        self.units = self.root / "etc/systemd/system"
        self.data = self.root / "var/lib/nova-ve"
        self.app = self.root / "opt/nova-ve/agent"
        for path in (self.bin, self.units, self.root / "etc/sudoers.d"):
            path.mkdir(parents=True)
        for name in STUBBED:
            (self.bin / name).write_text(STUB)
            (self.bin / name).chmod(0o755)

        script = INSTALLER.read_text()
        for system in ("/etc/", "/opt/nova-ve", "/var/lib/nova-ve"):
            script = script.replace(system, f"{self.root}{system}")
        (tmp_path / "uuid").write_text(f"{HOST_ID}\n")
        script = script.replace("/proc/sys/kernel/random/uuid", str(tmp_path / "uuid"))
        assert '"${EUID}" -ne 0' in script
        script = script.replace('"${EUID}" -ne 0', '"${TEST_EUID:-0}" -ne 0')
        self.script = self.release / "deploy/scripts/install-agent.sh"
        self.script.parent.mkdir(parents=True)
        self.script.write_text(script)
        for name in (
            "deploy/nova-ve-sudoers", "deploy/nova-ve-net.py",
            "deploy/templates/nova-ve-agent.service.tpl",
        ):
            (self.release / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, self.release / name)
        for name, content in (
            ("backend/app/cluster_agent.py", "RELEASE = 'new'\n"),
            ("backend/requirements.txt", ""),
            ("backend/templates/example.yml", ""),
        ):
            (self.release / name).parent.mkdir(parents=True, exist_ok=True)
            (self.release / name).write_text(content)

    def enrolled(self, user: str = "labsvc") -> "Host":
        agent = self.data / "agent"
        agent.mkdir(parents=True)
        for name in CREDENTIALS:
            content = f'{{"host_id": "{HOST_ID}"}}' if name == "config.json" else f"old {name}\n"
            (agent / name).write_text(content)
            (agent / name).chmod(0o600)
        self.etc.mkdir(parents=True)
        (self.etc / "instance_id").write_text("instance\n")
        (self.etc / "agent.env").write_text("NOVA_VE_AGENT_MODE=true\nOPERATOR_SETTING=kept\n")
        (self.units / "nova-ve-agent.service").write_text(f"[Service]\nUser={user}\n")
        (self.data / "runtime").mkdir()
        (self.data / "runtime/pids.json").write_text('{"node": 42}')
        (self.app / "backend/app").mkdir(parents=True)
        (self.app / "backend/app/stale.py").write_text("old release\n")
        return self

    def run(self, *args: str, stdin: str = "", **env: str):
        return subprocess.run(
            ["bash", str(self.script), *args], input=stdin, text=True,
            capture_output=True, timeout=60,
            env={
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "STUB_LOG": str(self.log), "REAL_PYTHON": sys.executable, **env,
            },
        )

    def commands(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def snapshot(self, *paths: Path) -> dict:
        """Content, mode, inode and modification time of everything below paths."""
        found = {}
        for path in paths or (self.root,):
            for item in [path, *sorted(path.rglob("*"))]:
                info = item.lstat()
                digest = hashlib.sha256(item.read_bytes()).hexdigest() if item.is_file() else ""
                found[str(item)] = (digest, info.st_mode, info.st_ino, info.st_mtime_ns)
        return found


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_script_parses():
    subprocess.run(["bash", "-n", str(INSTALLER)], check=True)


def test_script_can_be_run_as_documented():
    assert os.access(INSTALLER, os.X_OK), "sudo ./deploy/scripts/install-agent.sh needs mode 755"


def test_help_describes_the_upgrade():
    result = subprocess.run(["bash", str(INSTALLER), "--help"], text=True, capture_output=True)
    assert result.returncode == 2
    assert "--upgrade [--dry-run]" in result.stdout
    assert "--token-stdin" in result.stdout
    assert "set -euo" not in result.stdout


@pytest.mark.parametrize("extra", [
    ["--token", "id.secret"], ["--token=id.secret"], ["--token-stdin"], ["--force"],
    ["--controller", "http://192.0.2.1"], ["--ca-fingerprint", "ab"],
    ["--advertise-address", "192.0.2.2"], ["id.secret"],
])
@pytest.mark.parametrize("order", ["before", "after"])
def test_upgrade_refuses_enrollment_arguments(host, extra, order):
    host.enrolled()
    before = host.snapshot()
    args = [*extra, "--upgrade"] if order == "before" else ["--upgrade", *extra]

    result = host.run(*args, stdin="id.secret\n")

    assert result.returncode == 1
    assert "accepts only --dry-run" in result.stderr
    assert "secret" not in result.stdout + result.stderr
    assert host.commands() == []
    assert host.snapshot() == before


def test_dry_run_requires_upgrade(host):
    result = host.run("--dry-run", "--token-stdin", stdin="id.secret\n")
    assert result.returncode == 1
    assert "only supported with --upgrade" in result.stderr
    assert host.commands() == []


def test_upgrade_requires_root(host):
    result = host.enrolled().run("--upgrade", "--dry-run", TEST_EUID="1000")
    assert result.returncode == 1
    assert "Run this script as root" in result.stderr


def test_upgrade_refuses_a_controller(host):
    host.enrolled()
    (host.units / "nova-ve-backend.service").write_text("")
    before = host.snapshot()

    result = host.run("--upgrade")

    assert result.returncode == 1
    assert "runs the nova-ve controller" in result.stderr
    assert host.snapshot() == before


def _remove(name):
    return lambda host: (host.root / name).unlink()


def _write(name, content):
    return lambda host: (host.root / name).write_text(content)


def _symlink_key(host):
    key = host.data / "agent/agent.key"
    key.rename(key.with_suffix(".moved"))
    key.symlink_to(key.with_suffix(".moved"))


@pytest.mark.parametrize("damage", [
    _remove("etc/systemd/system/nova-ve-agent.service"),
    _remove("etc/nova-ve/agent.env"),
    _remove("etc/nova-ve/instance_id"),
    *[_remove(f"var/lib/nova-ve/agent/{name}") for name in CREDENTIALS],
    _write("var/lib/nova-ve/agent/agent.crt", ""),
    _write("var/lib/nova-ve/agent/config.json", "not json"),
    _write("var/lib/nova-ve/agent/config.json", '{"host_id": "$(id)"}'),
    _write("etc/systemd/system/nova-ve-agent.service", "[Service]\nUser=root\n"),
    _write("etc/systemd/system/nova-ve-agent.service", "[Service]\n"),
    _symlink_key,
])
def test_upgrade_refuses_an_incomplete_agent_without_changes(host, damage):
    host.enrolled()
    damage(host)
    before = host.snapshot()

    result = host.run("--upgrade")

    assert result.returncode == 1
    assert "Cannot upgrade" in result.stderr
    assert host.snapshot() == before
    assert not [c for c in host.commands() if c.startswith(("apt-get", "systemctl", "usermod"))]


def test_upgrade_refuses_a_fresh_host(host):
    result = host.run("--upgrade")
    assert result.returncode == 1
    assert "not installed" in result.stderr
    assert not host.data.exists() and not host.etc.exists()


def test_upgrade_refuses_a_different_service_user(host):
    result = host.enrolled().run("--upgrade", NOVA_VE_SERVICE_USER="other")
    assert result.returncode == 1
    assert "differs from the installed" in result.stderr


def test_dry_run_changes_nothing(host):
    host.enrolled()
    before = host.snapshot()

    result = host.run("--upgrade", "--dry-run", MISSING_PACKAGES="tcpdump")

    assert result.returncode == 0, result.stderr
    assert HOST_ID in result.stdout
    assert "Missing packages to install: tcpdump" in result.stdout
    assert host.snapshot() == before
    assert {c.split()[0] for c in host.commands()} <= {
        "uname", "id", "runuser", "python3", "dpkg-query",
    }


def test_upgrade_replaces_code_and_preserves_enrollment_and_runtime(host):
    host.enrolled()
    kept = (host.etc, host.data)
    before = host.snapshot(*kept)

    result = host.run("--upgrade", stdin="id.secret\n")

    assert result.returncode == 0, result.stderr
    assert f"Compute agent {HOST_ID} upgraded" in result.stdout
    assert host.snapshot(*kept) == before
    assert (host.app / "backend/app/cluster_agent.py").read_text() == "RELEASE = 'new'\n"
    assert not (host.app / "backend/app/stale.py").exists()
    unit = (host.units / "nova-ve-agent.service").read_text()
    assert "User=labsvc\n" in unit and "KillMode=process" in unit
    assert "labsvc ALL=" in (host.root / "etc/sudoers.d/nova-ve").read_text()
    commands = host.commands()
    assert "systemctl restart nova-ve-agent" in commands
    assert "systemctl is-active --quiet nova-ve-agent" in commands
    assert "systemctl enable nova-ve-agent" not in commands
    assert not [c for c in commands if c.startswith(("apt-get", "useradd", "systemd-run"))]
    assert not [c for c in commands if c.startswith("systemctl") and "restart docker" in c]
    assert not (host.log.parent / "commands.log.stdin").exists()


def test_upgrade_installs_only_missing_packages_without_upgrading_others(host):
    result = host.enrolled().run("--upgrade", MISSING_PACKAGES="tcpdump openssl")

    assert result.returncode == 0, result.stderr
    commands = host.commands()
    assert (
        "apt-get install -y --no-install-recommends --no-upgrade --no-remove tcpdump openssl"
        in commands
    )
    assert "needrestart=1" in commands


def test_upgrade_reports_an_agent_that_does_not_stay_up(host):
    host.enrolled()
    before = host.snapshot(host.etc, host.data)

    result = host.run("--upgrade", AGENT_INACTIVE="3")

    assert result.returncode == 1
    assert "is not running" in result.stderr
    assert "upgraded." not in result.stdout
    assert host.snapshot(host.etc, host.data) == before


@pytest.mark.parametrize("later", [
    {"NRESTARTS_LATER": "1"},
    {"MAINPID_LATER": "4300"},
    {"MAINPID_FIRST": "0", "MAINPID_LATER": "0"},
], ids=["restarted", "new-main-pid", "no-main-pid"])
def test_upgrade_rejects_a_crash_looping_agent_that_is_briefly_active(host, later):
    host.enrolled()

    result = host.run("--upgrade", **later)

    assert result.returncode == 1
    assert "is not running" in result.stderr
    assert "upgraded." not in result.stdout


def test_upgrade_accepts_a_stable_agent(host):
    result = host.enrolled().run("--upgrade")

    assert result.returncode == 0, result.stderr
    commands = host.commands()
    assert commands.count("systemctl show nova-ve-agent -p MainPID --value") == 2
    assert commands.count("systemctl show nova-ve-agent -p NRestarts --value") == 2


def test_install_makes_code_and_venv_readable_under_a_restrictive_umask(host):
    host.enrolled()
    for path in host.release.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)
    previous = os.umask(0o077)
    try:
        result = host.run("--upgrade", VENV_MODE="700")
    finally:
        os.umask(previous)

    assert result.returncode == 0, result.stderr
    for tree in (host.app / "backend/app", host.app / "deploy", host.app / "backend/.venv"):
        for path in [tree, *tree.rglob("*")]:
            mode = path.stat().st_mode
            assert mode & 0o044 == 0o044, f"{path} is not world-readable"
            assert mode & 0o022 == 0, f"{path} is group- or world-writable"
            if path.is_dir():
                assert mode & 0o011 == 0o011, f"{path} is not searchable"


def test_fresh_enrollment_still_requires_a_token(host):
    result = host.run("--controller", "http://192.0.2.1")
    assert result.returncode == 1
    assert "An enrollment token is required" in result.stderr


def test_fresh_enrollment_passes_the_token_only_on_standard_input(host):
    result = host.run(
        "--controller", "http://192.0.2.1", "--ca-fingerprint", "ab", "--token-stdin",
        stdin="id.secret\n",
    )

    assert result.returncode == 0, result.stderr
    assert (host.log.parent / "commands.log.stdin").read_text() == "id.secret\n"
    assert "id.secret" not in host.log.read_text()
    commands = host.commands()
    [enroll] = [c for c in commands if c.startswith("systemd-run")]
    assert enroll.endswith(
        "enroll --token-stdin --controller http://192.0.2.1 --ca-fingerprint ab"
    )
    assert "apt-get update" in commands
    assert "systemctl enable nova-ve-agent" in commands
    assert (host.etc / "agent.env").read_text().startswith("NOVA_VE_AGENT_MODE=true\n")
