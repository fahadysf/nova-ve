# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the Bridge-Cloud deploy helpers.

Covers:
- ``deploy/scripts/nova-ve-netplan-gen.py`` — YAML shape + safe-load
  round-trip (plan AC3-ci).
- ``deploy/scripts/nova-ve-backup.py`` — snapshot/restore symlink refusal
  (plan §4.6 / §6.2 T3).
- ``deploy/scripts/nova-ve-marker.sh`` — atomic write + 0600 perms
  (plan §4.1).
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import textwrap

import pytest


REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOY_SCRIPTS = REPO_ROOT / "deploy" / "scripts"
NETPLAN_GEN = DEPLOY_SCRIPTS / "nova-ve-netplan-gen.py"
BACKUP_PY = DEPLOY_SCRIPTS / "nova-ve-backup.py"
MARKER_SH = DEPLOY_SCRIPTS / "nova-ve-marker.sh"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


# ---------------------------------------------------------------------------
# nova-ve-netplan-gen.py
# ---------------------------------------------------------------------------


def test_netplan_gen_produces_expected_shape(tmp_path):
    out = tmp_path / "60-nova-ve-bridge-cloud.yaml"
    rc = subprocess.run(
        [sys.executable, str(NETPLAN_GEN), "eth0", "eth1", "--out", str(out)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode == 0, rc.stderr

    import yaml

    parsed = yaml.safe_load(out.read_text())
    assert parsed["network"]["version"] == 2
    assert parsed["network"]["renderer"] == "networkd"
    assert parsed["network"]["ethernets"]["eth0"] == {"dhcp4": False, "dhcp6": False}
    assert parsed["network"]["ethernets"]["eth1"] == {"dhcp4": False, "dhcp6": False}
    assert parsed["network"]["bridges"]["br-eth0"]["dhcp4"] is True
    assert parsed["network"]["bridges"]["br-eth0"]["dhcp6"] is False
    assert parsed["network"]["bridges"]["br-eth0"]["interfaces"] == ["eth0"]
    assert parsed["network"]["bridges"]["br-eth0"]["parameters"]["stp"] is False
    assert parsed["network"]["bridges"]["br-eth1"]["interfaces"] == ["eth1"]


def test_netplan_gen_round_trips_safe_load_dump(tmp_path):
    out = tmp_path / "cfg.yaml"
    subprocess.run(
        [sys.executable, str(NETPLAN_GEN), "eth0", "--out", str(out)],
        check=True,
    )
    import yaml

    body = out.read_text()
    redumped = yaml.safe_dump(
        yaml.safe_load(body), sort_keys=False, default_flow_style=False
    )
    assert redumped == body


def test_netplan_gen_rejects_invalid_iface_names(tmp_path):
    out = tmp_path / "cfg.yaml"
    rc = subprocess.run(
        [sys.executable, str(NETPLAN_GEN), "eth0", "br-eth0", "--out", str(out)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode != 0
    assert "invalid iface name" in rc.stderr.lower()


def test_netplan_gen_stdout_mode_writes_to_stdout():
    rc = subprocess.run(
        [sys.executable, str(NETPLAN_GEN), "eth0", "--out", "-"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "bridges:" in rc.stdout
    assert "br-eth0:" in rc.stdout


# ---------------------------------------------------------------------------
# nova-ve-backup.py
# ---------------------------------------------------------------------------


def test_backup_snapshot_refuses_symlink_in_src(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.yaml").write_text("hello\n")
    # Drop a symlink among the *.yaml files.
    (src / "evil.yaml").symlink_to(tmp_path / "external")
    dst = tmp_path / "dst"
    rc = subprocess.run(
        [sys.executable, str(BACKUP_PY), "snapshot", str(src), str(dst)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode != 0
    assert "refusing symlink" in rc.stderr


def test_backup_restore_refuses_to_overwrite_symlink(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.yaml").write_text("ok\n")
    dst = tmp_path / "dst"
    dst.mkdir()
    # Place a symlink at the destination path that restore would clobber.
    (dst / "a.yaml").symlink_to(tmp_path / "external")
    rc = subprocess.run(
        [sys.executable, str(BACKUP_PY), "restore", str(src), str(dst)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode != 0
    assert "refusing to restore over symlink" in rc.stderr


def test_backup_snapshot_writes_0600_files(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.yaml").write_text("ok\n")
    (src / "b.yaml").write_text("two\n")
    dst = tmp_path / "dst"
    rc = subprocess.run(
        [sys.executable, str(BACKUP_PY), "snapshot", str(src), str(dst)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert rc.returncode == 0, rc.stderr
    for name in ("a.yaml", "b.yaml"):
        mode = stat.S_IMODE((dst / name).stat().st_mode)
        assert mode == 0o600, f"{name} mode {oct(mode)} != 0600"


# ---------------------------------------------------------------------------
# nova-ve-marker.sh
# ---------------------------------------------------------------------------


def test_marker_helper_writes_atomically(tmp_path):
    # Override _NOVA_VE_MARKER_DIR via env-style script wrapper so the
    # helper writes inside the tmpdir instead of /etc/nova-ve.
    script = tmp_path / "wrap.sh"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            _NOVA_VE_MARKER_DIR={tmp_path}/etc-nova-ve
            _NOVA_VE_MARKER_PATH="$_NOVA_VE_MARKER_DIR/bridge-cloud.state"
            mkdir -p "$_NOVA_VE_MARKER_DIR"
            source {MARKER_SH}
            _write_marker_atomic complete || exit 1
            cat "$_NOVA_VE_MARKER_PATH"
            stat -f '%Sp' "$_NOVA_VE_MARKER_PATH" 2>/dev/null \\
                || stat -c '%a' "$_NOVA_VE_MARKER_PATH"
            """
        )
    )
    script.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(script)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    assert lines[0] == "complete"
    # Last line is the mode.  Accept either ``-rw-------`` (BSD/macOS) or
    # ``600`` (Linux GNU coreutils).
    mode_line = lines[-1]
    assert mode_line in ("-rw-------", "600"), f"unexpected mode: {mode_line}"


def test_marker_helper_overwrites_existing_marker(tmp_path):
    script = tmp_path / "wrap.sh"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            _NOVA_VE_MARKER_DIR={tmp_path}/etc-nova-ve
            _NOVA_VE_MARKER_PATH="$_NOVA_VE_MARKER_DIR/bridge-cloud.state"
            mkdir -p "$_NOVA_VE_MARKER_DIR"
            source {MARKER_SH}
            _write_marker_atomic naming-flipped
            _write_marker_atomic complete
            cat "$_NOVA_VE_MARKER_PATH"
            """
        )
    )
    script.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(script)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "complete"


def test_marker_helper_no_leftover_temp_files(tmp_path):
    script = tmp_path / "wrap.sh"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!/bin/bash
            _NOVA_VE_MARKER_DIR={tmp_path}/etc-nova-ve
            _NOVA_VE_MARKER_PATH="$_NOVA_VE_MARKER_DIR/bridge-cloud.state"
            mkdir -p "$_NOVA_VE_MARKER_DIR"
            source {MARKER_SH}
            _write_marker_atomic complete
            ls -1a "$_NOVA_VE_MARKER_DIR"
            """
        )
    )
    script.chmod(0o755)
    proc = subprocess.run(
        ["bash", str(script)],
        check=False,
        capture_output=True,
        text=True,
    )
    listing = set(line.strip() for line in proc.stdout.splitlines() if line.strip())
    # No leftover ``.bridge-cloud.state.*`` temp files.
    assert not any(name.startswith(".bridge-cloud.state.") for name in listing), listing


# ---------------------------------------------------------------------------
# provision-ubuntu-2604.sh — bridge_cloud_predictable_ifaces_sorted
# ---------------------------------------------------------------------------


PROVISION_SH = REPO_ROOT / "deploy" / "scripts" / "provision-ubuntu-2604.sh"
INSTALL_SH = REPO_ROOT / "install.sh"
SUDOERS_TEMPLATE = REPO_ROOT / "deploy" / "nova-ve-sudoers"
IMPORT_EVENG_SH = REPO_ROOT / "deploy" / "scripts" / "import-eveng-templates.sh"
INSTALL_VYOS_SH = REPO_ROOT / "deploy" / "scripts" / "install-vyos-template.sh"


def test_installer_defaults_to_dedicated_service_account():
    body = INSTALL_SH.read_text()
    assert 'APP_OWNER="${NOVA_VE_SERVICE_USER:-${NOVA_VE_OWNER:-nova-ve}}"' in body
    assert "useradd --system --create-home" in body
    assert "Existing legacy checkout found" in body
    assert 'NOVA_VE_REPO_DIR="${REPO_DIR}"' in body


def test_installer_summary_documents_generated_credentials():
    body = INSTALL_SH.read_text()
    assert 'DATABASE_URL_SUMMARY="${DATABASE_URL:-}"' in body
    assert 'DB_PASSWORD_FILE="${BASE_DATA_DIR}/db_password"' in body
    assert "auto: postgresql+asyncpg://${DB_USER}:<${DB_PASSWORD_FILE}>" in body
    assert "Retrieve generated credentials later:" in body
    assert "/^NOVA_VE_ADMIN_PASSWORD=/" in body
    assert "sudo cat ${DB_PASSWORD_FILE}" in body
    assert "| \\`${DB_PASSWORD_FILE}\\` | Generated application database password" in body
    assert "| \\`DATABASE_URL\\` | \\`${DATABASE_URL_SUMMARY}\\` |" in body


def test_provisioner_renders_sudoers_for_service_account():
    body = PROVISION_SH.read_text()
    sudoers = SUDOERS_TEMPLATE.read_text()
    assert 'APP_OWNER="${NOVA_VE_SERVICE_USER:-${NOVA_VE_OWNER:-nova-ve}}"' in body
    assert 'ensure_env_var "NOVA_VE_SERVICE_USER" "${APP_OWNER}"' in body
    assert "render_template \"${sudoers_src}\" \"${sudoers_tmp}\"" in body
    assert "__APP_OWNER__ ALL=(root) NOPASSWD:" in sudoers
    assert "ubuntu ALL=(root) NOPASSWD:" not in sudoers


def test_provisioner_generates_secret_env_values_after_comment_only_example():
    body = PROVISION_SH.read_text()
    assert (
        'install -m 0600 "${REPO_ROOT}/deploy/env/backend.env.example" "${ENV_FILE}"'
        in body
    )
    assert 'ensure_env_var "SECRET_KEY"' in body
    assert 'ensure_env_var "NOVA_VE_ADMIN_PASSWORD"' in body
    assert 'ensure_env_var "GUACAMOLE_JSON_SECRET_KEY"' in body
    assert 'BASE_DATA_DIR:-/var/lib/nova-ve}/db_password' in body


def test_provisioner_no_longer_creates_default_database_password():
    body = PROVISION_SH.read_text()
    assert "CREATE ROLE nova LOGIN PASSWORD 'nova'" not in body
    assert "ALTER ROLE ${db_user} WITH PASSWORD" in body
    assert "cat \"${pw_file}\"" in body
    assert 'chown "${APP_OWNER}:${APP_GROUP}" "${pw_file}"' in body
    assert 'chmod 0600 "${pw_file}"' in body


def test_provisioner_installs_required_runtime_packages():
    # Issue #230: the backend defaults to /usr/bin/qemu-system-x86_64 and
    # /usr/bin/qemu-img, but the provisioner never installed the packages
    # providing them, so QEMU nodes failed on a clean install. iproute2
    # provides the ip/bridge binaries the backend and nova-ve-net.py shell
    # out to; pin it explicitly rather than relying on the base image.
    body = PROVISION_SH.read_text()
    assert "qemu-system-x86 \\" in body
    assert "qemu-utils \\" in body
    assert "iproute2 \\" in body


def test_provisioner_installs_dnsmasq_base_without_system_service():
    # Issue #511: the full ``dnsmasq`` package ships an enabled system-wide
    # service that fails on port 53 (systemd-resolved holds it) and leaves the
    # system degraded. The provisioner must install ``dnsmasq-base`` (binary
    # without the service), matching deploy/scripts/install-agent.sh.
    body = PROVISION_SH.read_text()
    assert "  dnsmasq-base \\\n" in body
    assert "  dnsmasq \\\n" not in body
    assert "ensure_system_dnsmasq_quiet" in body
    assert "dnsmasq-base" in (DEPLOY_SCRIPTS / "install-agent.sh").read_text()


def _dnsmasq_quiet_script(tmp_path, state, dry_run=False):
    body = PROVISION_SH.read_text()
    start = body.index("ensure_system_dnsmasq_quiet() {")
    function = body[start : body.index("\n}\n", start) + 3]
    calls = tmp_path / "calls"
    state_file = tmp_path / "state"
    state_file.write_text(state)
    return (
        f'DRY_RUN={1 if dry_run else 0}\n'
        f'CALLS="{calls}"\nSTATE="{state_file}"\n'
        'systemctl() {\n'
        '  echo "$@" >> "$CALLS"\n'
        '  if [[ "$1" == "is-active" && "$(cat "$STATE")" == "active" ]]; then return 0; fi\n'
        '  if [[ "$1" == "is-failed" && "$(cat "$STATE")" == "failed" ]]; then return 0; fi\n'
        '  if [[ "$1" == "is-active" || "$1" == "is-failed" ]]; then return 3; fi\n'
        '  return 0\n'
        '}\n'
        f'{function}\nensure_system_dnsmasq_quiet\n'
    )


@pytest.mark.parametrize("state", ["inactive", "absent"])
def test_system_dnsmasq_quiet_leaves_nonfailed_unit_alone(tmp_path, state):
    # #511: fresh installs (unit absent with dnsmasq-base, or inactive) need
    # no action; the function must exit 0 without disabling anything.
    script = _dnsmasq_quiet_script(tmp_path, state)
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    assert "disable" not in calls
    assert "reset-failed" not in calls


def test_system_dnsmasq_quiet_disables_failed_unit(tmp_path):
    # #511: existing hosts with the full package have a failed unit; an
    # upgrade must disable it and clear the failure state.
    script = _dnsmasq_quiet_script(tmp_path, "failed")
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text()
    assert "disable dnsmasq.service" in calls
    assert "reset-failed dnsmasq.service" in calls
    assert "failed" in result.stderr


def test_system_dnsmasq_quiet_preserves_running_unit(tmp_path):
    # #511: an operator-configured system dnsmasq that is running
    # successfully must not be disabled.
    script = _dnsmasq_quiet_script(tmp_path, "active")
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    assert "disable" not in calls
    assert "reset-failed" not in calls


def test_system_dnsmasq_quiet_dry_run_does_nothing(tmp_path):
    script = _dnsmasq_quiet_script(tmp_path, "failed", dry_run=True)
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "if dnsmasq.service is failed" in result.stdout
    assert not (tmp_path / "calls").exists()


def test_runner_prereqs_install_ubuntu_compose_package():
    # Issue #503: docker-compose-plugin comes from Docker's own apt repository,
    # which the script never adds, so apt-get aborted on stock Ubuntu 26.04.
    body = (DEPLOY_SCRIPTS / "install-github-runner-prereqs.sh").read_text()
    assert "docker-compose-v2 \\\n" in body
    assert "docker-compose-plugin" not in body


def test_demo_image_build_excludes_heavy_images():
    # Install-time demo images are alpine-only; the Ubuntu XFCE desktop
    # image is documented as a manual build instead.
    body = (DEPLOY_SCRIPTS / "build-demo-images.sh").read_text()
    assert 'build_demo_image "nova-ve/alpine-telnet:latest"' in body
    assert 'build_demo_image "nova-ve/alpine-vnc:latest"' in body
    assert 'build_demo_image "nova-ve/ubuntu-2604-xfce-vnc' not in body
    assert 'pull_if_missing "ubuntu:26.04"' not in body


def test_provisioner_defers_bridge_cloud_reboot_to_installer():
    # Regression: the bridge-cloud naming flip used to reboot inline at the end
    # of provisioning, killing install.sh before it wrote the install summary
    # (the only on-disk copy of the generated admin password). Under
    # NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT=1 the provisioner must drop a sentinel
    # and return instead of rebooting, leaving the reboot to install.sh.
    body = PROVISION_SH.read_text()
    assert '"${NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT:-0}" == "1"' in body
    assert ': > "${BRIDGE_CLOUD_REBOOT_SENTINEL}"' in body
    # The actual reboot lives in a helper the defer branch does NOT call.
    assert "bridge_cloud_reboot_now()" in body
    assert "BRIDGE_CLOUD_REBOOT_SENTINEL=" in body


def test_installer_reboots_after_writing_summary():
    # install.sh must request the deferred reboot and only perform it after the
    # summary file (and credentials banner) are written, using the same tmpfs
    # sentinel path the provisioner drops.
    body = INSTALL_SH.read_text()
    assert "NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT=1" in body
    assert 'REBOOT_SENTINEL="/run/nova-ve-bridge-cloud-reboot-pending"' in body
    # The reboot guard must appear AFTER the summary is written to disk.
    summary_pos = body.index('chmod 0600 "${SUMMARY_PATH}"')
    reboot_pos = body.index('if [[ -e "${REBOOT_SENTINEL}" ]]; then')
    assert summary_pos < reboot_pos
    assert "systemctl reboot --ignore-inhibitors --no-block" in body


def test_provisioner_keeps_base_data_dir_world_traversable():
    # Regression: the credential-hardening pass set /var/lib/nova-ve to 0750,
    # which locked the caddy user out of the webroot (${BASE_DATA_DIR}/www)
    # and broke every fresh install with HTTP 403 on "/". The base data dir
    # must stay 0755; secrets inside it are individually chmod 0600.
    body = PROVISION_SH.read_text()
    assert '-m 0750 "${base_data_dir}"' not in body
    assert 'install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0755 "${base_data_dir}"' in body
    assert "install -d -o \"${APP_OWNER}\" -g \"${APP_GROUP}\" -m 0755 /var/lib/nova-ve" in body


def test_provisioner_creates_private_iourc_dir_for_service_account():
    body = PROVISION_SH.read_text()
    assert 'ensure_env_var "IOURC_DIR" "${iourc_dir}"' in body
    assert 'install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0700 "${iourc_dir}"' in body
    assert "install -d -o \"${APP_OWNER}\" -g \"${APP_GROUP}\" -m 0700 /var/lib/nova-ve/iourc" in body


def test_installer_summary_documents_iourc_dir():
    body = INSTALL_SH.read_text()
    assert 'IOURC_DIR="${IOURC_DIR:-${BASE_DATA_DIR}/iourc}"' in body
    assert "| \\`IOURC_DIR\\` | \\`${IOURC_DIR}\\` |" in body
    assert "System IOURC license directory for IOL / IOU nodes" in body


def test_provisioner_creates_private_snippets_dir_for_service_account():
    # #429: custom console snippet definitions live owner-only, like IOURC,
    # in the directory the backend's environment names.
    body = PROVISION_SH.read_text()
    resolved = 'snippets_dir="$(awk -F= \'/^USER_SNIPPETS_DIR=/{print $2}\' "${ENV_FILE}" | tail -n1)"'
    default = 'snippets_dir="${snippets_dir:-${base_data_dir}/snippets}"'
    recorded = 'ensure_env_var "USER_SNIPPETS_DIR" "${snippets_dir}"'
    created = 'install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0700 "${snippets_dir}"'
    for line in (resolved, default, recorded, created):
        assert line in body, line
    # Read the saved location, apply the default, then record and create it.
    assert body.index(resolved) < body.index(default) < body.index(recorded) < body.index(created)
    assert (
        "install -d -o \"${APP_OWNER}\" -g \"${APP_GROUP}\" -m 0700 /var/lib/nova-ve/iourc /var/lib/nova-ve/snippets"
        in body
    )


def test_installer_summary_documents_snippets_dir():
    body = INSTALL_SH.read_text()
    assert 'USER_SNIPPETS_DIR="${USER_SNIPPETS_DIR:-${BASE_DATA_DIR}/snippets}"' in body
    assert "| \\`USER_SNIPPETS_DIR\\` | \\`${USER_SNIPPETS_DIR}\\` |" in body
    assert "Custom console snippet definitions" in body


def test_console_snippets_off_switch_is_documented_without_being_set():
    """The shipped environment names the definitions directory and documents
    the instance-wide off switch; templates opt in on their own."""
    example = (REPO_ROOT / "deploy" / "env" / "backend.env.example").read_text()
    assert "USER_SNIPPETS_DIR=/var/lib/nova-ve/snippets\n" in example
    assert "# NOVA_VE_CONSOLE_SNIPPETS_ENABLED=false" in example
    assert "\nNOVA_VE_CONSOLE_SNIPPETS_ENABLED=" not in example
    sandbox = (REPO_ROOT / "docker-compose.yml").read_text()
    assert "USER_SNIPPETS_DIR: /data/snippets" in sandbox


def test_local_rancher_setup_does_not_emit_default_database_url():
    body = (DEPLOY_SCRIPTS / "setup-local-rancher.sh").read_text()
    assert "postgresql+asyncpg://nova:nova" not in body
    assert "DB_PASSWORD=" in body
    assert '${LOCAL_ROOT}/db_password' in body
    assert "IOURC_DIR=" in body


def test_import_wrapper_defaults_to_its_checkout_when_env_missing():
    body = IMPORT_EVENG_SH.read_text()
    assert 'SCRIPT_REPO_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"' in body
    assert 'REPO_DIR="${NOVA_VE_REPO_DIR:-${SCRIPT_REPO_DIR}}"' in body


def test_import_wrapper_allows_read_only_commands_without_root():
    body = IMPORT_EVENG_SH.read_text()
    assert "READ_ONLY=0" in body
    assert "--dry-run|--help|-h)" in body
    assert '[ "$EUID" -ne 0 ] && [ "$READ_ONLY" -ne 1 ]' in body
    assert "--dry-run and --help may be run without sudo." in body


def test_import_wrapper_tolerates_unreadable_env_for_non_root_dry_run():
    body = IMPORT_EVENG_SH.read_text()
    assert 'if [ -r "$ENV_FILE" ]; then' in body
    assert "exists but is not readable; using checkout defaults" in body


def test_vyos_installer_resolves_default_owner_group_from_account():
    body = INSTALL_VYOS_SH.read_text()
    assert 'OWNER_GROUP="$(id -gn "${OWNER_USER}")"' in body


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq not installed")
@pytest.mark.parametrize(
    ("config", "expected"),
    [({"dhcp": False}, "false"), ({"dhcp": True}, "true"), ({}, "true"), ({"dhcp": None}, "true")],
)
def test_provisioner_honours_saved_nat_cloud_dhcp_flag(config, expected):
    """#320: jq's ``//`` treats false as missing and re-enabled DHCP on deploy."""
    lines = [line.strip() for line in PROVISION_SH.read_text().splitlines()]
    expressions = [line.rstrip(",") for line in lines if ".value.config.dhcp == false" in line]
    assert len(expressions) == 1

    result = subprocess.run(
        ["jq", "-r", expressions[0]],
        input=json.dumps({"value": {"config": config}}),
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.strip() == expected


def _bash_supports_associative_arrays() -> bool:
    return subprocess.run(["bash", "-c", "declare -A probe"], capture_output=True).returncode == 0


@pytest.mark.skipif(
    shutil.which("jq") is None or not _bash_supports_associative_arrays(),
    reason="needs jq and bash 4+",
)
def test_provisioner_reconciles_nat_cloud_dhcp_from_owner_records(tmp_path):
    """#320: deploys stop disabled DHCP and never mistake a member for its owner."""

    def nat(bridge, cidr, dhcp, **config):
        return {
            "type": "nat_cloud",
            "runtime": {"bridge_name": bridge, **({} if config else {"egress_interface": "eth0"})},
            "config": {
                "cidr": cidr,
                "gateway": cidr.replace(".0/24", ".1"),
                "dhcp": dhcp,
                "dhcp_start": cidr.replace(".0/24", ".100"),
                "dhcp_end": cidr.replace(".0/24", ".254"),
                **config,
            },
        }

    labs = tmp_path / "labs"
    labs.mkdir()
    # Sorts before its owner, and carries a stale copy of the owner's settings.
    (labs / "a-member.json").write_text(
        json.dumps({"networks": {"1": nat("br-owner", "10.20.0.0/24", True, shared_cloud_id="lab:1")}})
    )
    (labs / "b-owner.json").write_text(
        json.dumps(
            {
                "networks": {
                    "1": nat("br-owner", "10.20.0.0/24", False),
                    "2": nat("br-on", "10.21.0.0/24", True),
                }
            }
        )
    )
    log = tmp_path / "calls"
    helper = tmp_path / "helper"
    helper.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n')
    helper.chmod(0o755)
    env_file = tmp_path / "env"
    env_file.write_text(f"LABS_DIR={labs}\n")

    body = PROVISION_SH.read_text()
    start = body.index("reconcile_nat_cloud_runtime() {")
    function = body[start : body.index("\n}\n", start) + 3]
    function, replaced = re.subn(r"(local helper=).*", rf'\1"{helper}"', function)
    assert replaced == 1
    script = f'DRY_RUN=0\nENV_FILE="{env_file}"\nip() {{ return 0; }}\n{function}\nreconcile_nat_cloud_runtime\n'

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "applied=2 skipped=1 failed=0" in result.stdout
    calls = log.read_text().splitlines()
    assert [call for call in calls if call.startswith("dnsmasq")] == [
        "dnsmasq-stop br-owner",
        "dnsmasq-start br-on 10.21.0.1 10.21.0.100 10.21.0.254",
    ]
    assert "nat-apply br-owner 10.20.0.0/24 eth0" in calls

    # A server that will not stop is reported, but NAT is still applied.
    helper.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n[[ "$1" != dnsmasq-stop ]]\n')
    log.unlink()
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert "applied=1 skipped=1 failed=1" in result.stdout
    assert "failed to stop dnsmasq" in result.stderr
    assert "forward-apply br-owner 10.20.0.0/24 eth0" in log.read_text()


def _provisioner_function(name: str, helper: pathlib.Path) -> str:
    body = PROVISION_SH.read_text()
    start = body.index(f"{name}() {{")
    function = body[start : body.index("\n}\n", start) + 3]
    function, replaced = re.subn(r"(local helper=).*", rf'\1"{helper}"', function)
    assert replaced == 1
    return function


@pytest.mark.skipif(
    shutil.which("jq") is None or not _bash_supports_associative_arrays(),
    reason="needs jq and bash 4+",
)
def test_provisioner_counts_failed_dnsmasq_stop_without_egress_as_failed(tmp_path):
    """#320 N2: a server that will not stop is a failure even when NAT is skipped."""
    labs = tmp_path / "labs"
    labs.mkdir()
    network = {
        "type": "nat_cloud",
        "runtime": {"bridge_name": "br-off"},
        "config": {"cidr": "10.30.0.0/24", "gateway": "10.30.0.1", "dhcp": False},
    }
    (labs / "lab.json").write_text(json.dumps({"networks": {"1": network}}))
    helper = tmp_path / "helper"
    # dnsmasq-stop fails and no default route is found.
    helper.write_text('#!/bin/bash\n[[ "$1" != dnsmasq-stop && "$1" != default-egress ]]\n')
    helper.chmod(0o755)
    env_file = tmp_path / "env"
    env_file.write_text(f"LABS_DIR={labs}\n")
    function = _provisioner_function("reconcile_nat_cloud_runtime", helper)
    script = f'DRY_RUN=0\nENV_FILE="{env_file}"\nip() {{ return 0; }}\n{function}\nreconcile_nat_cloud_runtime\n'

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "applied=0 skipped=0 failed=1" in result.stdout


@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_provisioner_reconciles_bridge_dhcp(tmp_path):
    """#325: deploys restore DHCP bridges and clear ones switched off; members,
    bridges with only a CIDR and never-applied flags are left alone."""

    def bridge(name, dhcp, runtime=None, **extra):
        config = {
            "cidr": "10.40.1.0/24",
            "dhcp": dhcp,
            "dhcp_server": "10.40.1.254",
            "dhcp_start": "10.40.1.128",
            "dhcp_end": "10.40.1.253",
        }
        config.update(extra.pop("config", {}))
        return {
            "type": "linux_bridge",
            "runtime": {"bridge_name": name, **(runtime or {})},
            "config": config,
            **extra,
        }

    labs = tmp_path / "labs"
    labs.mkdir()
    (labs / "lab.json").write_text(
        json.dumps(
            {
                "networks": {
                    "1": bridge("nove0001n1", True),
                    # Switched off while applied: the applied address goes.
                    "2": bridge("nove0001n2", False, {"dhcp": True, "dhcp_server": "10.40.1.200"}),
                    # Legacy ``dhcp: true`` without a server was never applied.
                    "3": bridge("nove0001n3", True, config={"dhcp_server": None}),
                    "4": bridge("nove0001n4", True, config={"shared_network_id": "shared-net:x:1"}),
                    "5": {"type": "linux_bridge", "runtime": {"bridge_name": "nove0001n5"}, "config": {}},
                    "6": {
                        "type": "linux_bridge",
                        "runtime": {"bridge_name": "nove0001n6"},
                        "config": {"cidr": "10.40.6.0/24"},
                    },
                    # A CIDR only, with the stored DHCP defaults: never touched.
                    "7": bridge("nove0001n7", False),
                    # Off, applied, runtime without a server: the setting is used.
                    "8": bridge("nove0001n8", False, {"dhcp": True}),
                }
            }
        )
    )
    log = tmp_path / "calls"
    helper = tmp_path / "helper"
    helper.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n')
    helper.chmod(0o755)
    env_file = tmp_path / "env"
    env_file.write_text(f"LABS_DIR={labs}\n")
    function = _provisioner_function("reconcile_bridge_dhcp_runtime", helper)
    script = (
        f'DRY_RUN=0\nENV_FILE="{env_file}"\nip() {{ return 0; }}\n{function}\n'
        "reconcile_bridge_dhcp_runtime\n"
    )

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    assert "applied=3 skipped=0 failed=0" in result.stdout
    assert log.read_text().splitlines() == [
        "bridge-guard-apply nove0001n1",
        "bridge-addr-add nove0001n1 10.40.1.254/24",
        "link-up nove0001n1",
        "dnsmasq-start nove0001n1 10.40.1.254 10.40.1.128 10.40.1.253 --no-router",
        "dnsmasq-stop nove0001n2",
        "bridge-addr-del nove0001n2 10.40.1.200/24",
        "bridge-guard-remove nove0001n2",
        "dnsmasq-stop nove0001n8",
        "bridge-addr-del nove0001n8 10.40.1.254/24",
        "bridge-guard-remove nove0001n8",
    ]

    # A failing step is reported and nothing after it runs for that bridge.
    helper.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n[[ "$1" != bridge-addr-add ]]\n')
    log.unlink()
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert "applied=2 skipped=0 failed=1" in result.stdout
    assert "failed to restore DHCP for bridge nove0001n1" in result.stderr
    assert not any(line.startswith("dnsmasq-start") for line in log.read_text().splitlines())

    # An address that will not go keeps its guard.
    helper.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n[[ "$1" != bridge-addr-del ]]\n')
    log.unlink()
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert "applied=1 skipped=0 failed=2" in result.stdout
    assert not any(line.startswith("bridge-guard-remove") for line in log.read_text().splitlines())


@pytest.mark.skipif(
    shutil.which("jq") is None or not _bash_supports_associative_arrays(),
    reason="needs jq and bash 4+",
)
@pytest.mark.parametrize(
    ("record", "skipped"),
    [
        ('{"state": "active"}', True),
        ('{"state": "left"}', True),
        ("{", True),
        ('{"state": "released"}', False),
        (None, False),
    ],
)
def test_provisioner_leaves_cross_host_bridges_to_the_cluster(tmp_path, record, skipped):
    """#436: a deploy must not start a second DHCP server or gateway."""
    labs = tmp_path / "labs"
    labs.mkdir()
    scope = {
        "cidr": "10.40.1.0/24", "gateway": "10.40.1.1", "dhcp": True,
        "dhcp_server": "10.40.1.254", "dhcp_start": "10.40.1.128", "dhcp_end": "10.40.1.253",
    }
    networks = {
        "1": {"type": "nat_cloud", "runtime": {"bridge_name": "nove0001n1"},
              "config": {**scope, "cidr": "10.41.0.0/24"}},
        "2": {"type": "linux_bridge", "runtime": {"bridge_name": "nove0001n2"}, "config": scope},
    }
    (labs / "lab.json").write_text(json.dumps({"networks": networks}))
    state = tmp_path / "overlay"
    state.mkdir()
    if record is not None:
        for name in ("nove0001n1", "nove0001n2"):
            (state / f"{name}.json").write_text(record)
    log = tmp_path / "calls"
    helper = tmp_path / "helper"
    helper.write_text(
        f'#!/bin/bash\necho "$@" >> "{log}"\n[[ "$1" != default-egress ]] || echo eth0\n'
    )
    helper.chmod(0o755)
    env_file = tmp_path / "env"
    env_file.write_text(f"LABS_DIR={labs}\n")
    body = PROVISION_SH.read_text()
    start = body.index("cross_host_bridge() {")
    gate = body[start : body.index("\n}\n", start) + 3]
    functions = [
        _provisioner_function(name, helper)
        for name in ("reconcile_nat_cloud_runtime", "reconcile_bridge_dhcp_runtime")
    ]
    script = "\n".join([
        f'DRY_RUN=0\nENV_FILE="{env_file}"\nNOVA_VE_OVERLAY_STATE_DIR="{state}"',
        "ip() { return 0; }", gate, *functions,
        "reconcile_nat_cloud_runtime", "reconcile_bridge_dhcp_runtime",
    ])

    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    calls = log.read_text() if log.exists() else ""
    if skipped:
        assert calls == ""
        assert result.stdout.count("applied=0 skipped=1 failed=0") == 2
    else:
        assert "dnsmasq-start nove0001n2" in calls
        assert "nove0001n1" in calls


def test_predictable_ifaces_sorted_handles_ens_enp_names(tmp_path):
    """Behavioral test for the MAC-pin enumerator on hosts with
    predictable interface names (no ``eth*`` exists yet).

    Builds a fake ``/sys/class/net`` tree containing ``ens3`` and
    ``enp4s0`` (plus ``lo`` and a synthetic veth), then calls the bash
    function via an override that points its ``/sys/class/net`` glob at
    the fake tree.  Verifies the function:

    1. Skips ``lo`` and interfaces without ``device`` symlinks.
    2. Emits ``<pci-path>\t<iface>\t<mac>`` per physical iface.
    3. Sorts by PCI path so the order is deterministic.
    """
    fake_sys_net = tmp_path / "sys-class-net"
    fake_pci = tmp_path / "pci"
    fake_sys_net.mkdir()
    fake_pci.mkdir()

    # ens3 — PCI bus 0000:04:00.0, MAC 52:54:00:aa:bb:cc
    (fake_pci / "0000:04:00.0").mkdir()
    (fake_sys_net / "ens3").mkdir()
    (fake_sys_net / "ens3" / "device").symlink_to(fake_pci / "0000:04:00.0")
    (fake_sys_net / "ens3" / "address").write_text("52:54:00:aa:bb:cc\n")

    # enp1s0 — PCI bus 0000:01:00.0, MAC 52:54:00:11:22:33  (sorts FIRST by PCI)
    (fake_pci / "0000:01:00.0").mkdir()
    (fake_sys_net / "enp1s0").mkdir()
    (fake_sys_net / "enp1s0" / "device").symlink_to(fake_pci / "0000:01:00.0")
    (fake_sys_net / "enp1s0" / "address").write_text("52:54:00:11:22:33\n")

    # lo — no device, must be skipped.
    (fake_sys_net / "lo").mkdir()
    (fake_sys_net / "lo" / "address").write_text("00:00:00:00:00:00\n")

    # veth pair (virtual — no device dir) — must be skipped.
    (fake_sys_net / "veth0").mkdir()
    (fake_sys_net / "veth0" / "address").write_text("aa:aa:aa:aa:aa:aa\n")

    # Drive the function with the fake sysfs root.
    harness = tmp_path / "harness.sh"
    harness.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            # Source the provision script's function definitions only.  We
            # extract just the function bodies to avoid running the install
            # flow (which would touch the real /etc and /opt).
            awk '/^bridge_cloud_predictable_ifaces_sorted\\(\\) {{/,/^}}/' \\
              {PROVISION_SH} > "{tmp_path}/_func.sh"
            # Override the /sys/class/net glob target.
            sed -i.bak 's|/sys/class/net/\\*|{fake_sys_net}/*|' "{tmp_path}/_func.sh"
            # shellcheck disable=SC1091
            source "{tmp_path}/_func.sh"
            bridge_cloud_predictable_ifaces_sorted
            """
        )
    )
    harness.chmod(0o755)

    proc = subprocess.run(
        ["bash", str(harness)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip()]

    # Two physical ifaces (ens3 + enp1s0), sorted by PCI path:
    # enp1s0 (0000:01:00.0) FIRST, ens3 (0000:04:00.0) SECOND.
    assert len(lines) == 2, lines
    parsed = [line.split("\t") for line in lines]
    assert parsed[0][1] == "enp1s0", parsed
    assert parsed[0][2] == "52:54:00:11:22:33"
    assert parsed[1][1] == "ens3", parsed
    assert parsed[1][2] == "52:54:00:aa:bb:cc"


# ---------------------------------------------------------------------------
# #497 — Bridge-Cloud gateway reachability fallback + persisted skip override
# ---------------------------------------------------------------------------

BRIDGE_CLOUD_SH = DEPLOY_SCRIPTS / "nova-ve-bridge-cloud.sh"
POSTBOOT_TPL = DEPLOY_SCRIPTS / "nova-ve-postboot.service.tpl"


def _extract_bridge_cloud_gw_helpers() -> str:
    body = BRIDGE_CLOUD_SH.read_text()
    start = body.index("_gw_icmp_reachable() {")
    end = body.index("\n# shellcheck disable=SC1091", start)
    return body[start:end]


def _run_gw_verify(
    tmp_path: pathlib.Path,
    *,
    pre_pingable: int,
    ping_rc: int,
    neigh_out: str = "",
    skip_env: str = "",
) -> subprocess.CompletedProcess[str]:
    helpers = _extract_bridge_cloud_gw_helpers()
    calls_log = tmp_path / "calls.log"
    script = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -u
        LOG() {{ echo "$@" >&2; }}
        sleep() {{ :; }}
        ping() {{ echo "ping $*" >> "{calls_log}"; return {ping_rc}; }}
        ip() {{ echo "ip $*" >> "{calls_log}"; printf '%s\\n' {neigh_out!r}; return 0; }}
        {f'export NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK={skip_env!r}' if skip_env != '' else 'unset NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK'}
        {helpers}
        _verify_gateway_reachability 192.0.2.1 {pre_pingable} br-eth0
        """
    )
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def test_bridge_cloud_gw_check_icmp_passes_when_pre_pingable(tmp_path):
    res = _run_gw_verify(tmp_path, pre_pingable=1, ping_rc=0)
    assert res.returncode == 0, res.stderr
    assert "phase=gateway-check rc=0 method=icmp gw=192.0.2.1" in res.stderr


def test_bridge_cloud_gw_check_icmp_rolls_back_when_pre_pingable_and_lost(tmp_path):
    res = _run_gw_verify(tmp_path, pre_pingable=1, ping_rc=1)
    assert res.returncode == 1, res.stderr
    assert "phase=rollback reason=gateway-unreachable method=icmp gw=192.0.2.1" in res.stderr


def test_bridge_cloud_gw_check_falls_back_to_neighbor_when_icmp_blocked(tmp_path):
    res = _run_gw_verify(
        tmp_path,
        pre_pingable=0,
        ping_rc=1,
        neigh_out="192.0.2.1 lladdr aa:bb:cc:dd:ee:ff REACHABLE",
    )
    assert res.returncode == 0, res.stderr
    assert "note=pre-apply-icmp-blocked" in res.stderr
    assert "phase=gateway-check rc=0 method=neighbor gw=192.0.2.1" in res.stderr


def test_bridge_cloud_gw_check_neighbor_fails_when_arp_incomplete(tmp_path):
    res = _run_gw_verify(
        tmp_path,
        pre_pingable=0,
        ping_rc=1,
        neigh_out="192.0.2.1 INCOMPLETE",
    )
    assert res.returncode == 1, res.stderr
    assert "phase=rollback reason=gateway-unreachable method=neighbor gw=192.0.2.1" in res.stderr


def test_bridge_cloud_gw_check_skipped_with_env_override(tmp_path):
    res = _run_gw_verify(tmp_path, pre_pingable=1, ping_rc=1, skip_env="1")
    assert res.returncode == 0, res.stderr
    assert "phase=gateway-check skipped=1 reason=env-override gw=192.0.2.1" in res.stderr
    assert not (tmp_path / "calls.log").exists()


def test_provisioner_persists_bridge_cloud_skip_gw_check_env_file(tmp_path):
    body = PROVISION_SH.read_text()
    start = body.index("bridge_cloud_write_env_file() {")
    function = body[start : body.index("\n}\n", start) + 3]
    env_file = tmp_path / "etc-nova-ve" / "bridge-cloud.env"

    def run_fn(val: str | None) -> subprocess.CompletedProcess[str]:
        assign = (
            f"NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK={val!r}"
            if val is not None
            else "unset NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK"
        )
        script = "\n".join(
            [
                "set -euo pipefail",
                "install() { mkdir -p \"${@: -1}\"; }",
                "chown() { :; }",
                f"NOVA_VE_BRIDGE_CLOUD_ENV_FILE={str(env_file)!r}",
                assign,
                function,
                "bridge_cloud_write_env_file",
            ]
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    # 1. Setting =1 persists the file with 0600 perms.
    r1 = run_fn("1")
    assert r1.returncode == 0, r1.stderr
    assert env_file.exists()
    assert "NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK=1" in env_file.read_text()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    # 2. Unset preserves an existing env file.
    r2 = run_fn(None)
    assert r2.returncode == 0, r2.stderr
    assert env_file.exists()

    # 3. Explicit =0 clears the env file.
    r3 = run_fn("0")
    assert r3.returncode == 0, r3.stderr
    assert not env_file.exists()


def test_postboot_service_and_installer_wire_bridge_cloud_env():
    unit = POSTBOOT_TPL.read_text()
    assert "EnvironmentFile=-/etc/nova-ve/bridge-cloud.env" in unit

    installer = INSTALL_SH.read_text()
    assert 'NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK="${NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK:-}"' in installer

    phase_c = BRIDGE_CLOUD_SH.read_text()
    assert 'BRIDGE_CLOUD_ENV_FILE="${NOVA_VE_BRIDGE_CLOUD_ENV_FILE:-/etc/nova-ve/bridge-cloud.env}"' in phase_c
    assert 'source "${BRIDGE_CLOUD_ENV_FILE}"' in phase_c


# ---------------------------------------------------------------------------
# #498 — Interactive / easy-mode Bridge-Cloud selection & netplan hardening
# ---------------------------------------------------------------------------


def test_netplan_gen_migrates_static_ip_without_mac_via_iface_orig(tmp_path):
    """Ubuntu Server static netplans often omit match.macaddress; --iface-orig
    must still migrate addresses/routes/nameservers instead of downgrading to DHCP."""
    src_dir = tmp_path / "src-netplan"
    src_dir.mkdir()
    (src_dir / "00-installer-config.yaml").write_text(
        textwrap.dedent(
            """\
            network:
              version: 2
              ethernets:
                ens18:
                  dhcp4: false
                  addresses:
                    - 10.10.20.5/24
                  routes:
                    - to: default
                      via: 10.10.20.1
                  nameservers:
                    addresses: [1.1.1.1]
            """
        )
    )
    import yaml

    trans_out = tmp_path / "transitional.yaml"
    rc1 = subprocess.run(
        [
            sys.executable,
            str(NETPLAN_GEN),
            "--transitional",
            "--migrate-from",
            str(src_dir),
            "--iface-mac",
            "eth0:52:54:00:aa:bb:cc",
            "--iface-orig",
            "eth0:ens18",
            "--out",
            str(trans_out),
            "eth0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rc1.returncode == 0, rc1.stderr
    trans_cfg = yaml.safe_load(trans_out.read_text())
    eth0 = trans_cfg["network"]["ethernets"]["eth0"]
    assert eth0["dhcp4"] is False
    assert eth0["addresses"] == ["10.10.20.5/24"]
    assert eth0["routes"] == [{"to": "default", "via": "10.10.20.1"}]
    assert eth0["nameservers"] == {"addresses": ["1.1.1.1"]}

    bridge_out = tmp_path / "bridge.yaml"
    rc2 = subprocess.run(
        [
            sys.executable,
            str(NETPLAN_GEN),
            "--migrate-from",
            str(src_dir),
            "--iface-mac",
            "eth0:52:54:00:aa:bb:cc",
            "--iface-orig",
            "eth0:ens18",
            "--out",
            str(bridge_out),
            "eth0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rc2.returncode == 0, rc2.stderr
    bridge_cfg = yaml.safe_load(bridge_out.read_text())
    br0 = bridge_cfg["network"]["bridges"]["br-eth0"]
    assert br0["dhcp4"] is False
    assert br0["addresses"] == ["10.10.20.5/24"]
    assert br0["routes"] == [{"to": "default", "via": "10.10.20.1"}]
    assert br0["macaddress"] == "52:54:00:aa:bb:cc"


def test_predictable_ifaces_filters_wireless_and_supports_subset_selection(tmp_path):
    fake_sys_net = tmp_path / "sys-class-net"
    fake_pci = tmp_path / "pci"
    fake_sys_net.mkdir()
    fake_pci.mkdir()

    def add_nic(name: str, pci: str, mac: str, *, link_type: str = "1", wireless: bool = False):
        (fake_pci / pci).mkdir(exist_ok=True)
        d = fake_sys_net / name
        d.mkdir()
        (d / "device").symlink_to(fake_pci / pci)
        (d / "address").write_text(f"{mac}\n")
        (d / "type").write_text(f"{link_type}\n")
        if wireless:
            (d / "wireless").mkdir()

    add_nic("ens192", "0000:01:00.0", "52:54:00:11:11:11")
    add_nic("ens224", "0000:02:00.0", "52:54:00:22:22:22")
    add_nic("wlan0", "0000:03:00.0", "52:54:00:33:33:33", wireless=True)
    add_nic("wwan0", "0000:04:00.0", "52:54:00:44:44:44", link_type="512")

    body = PROVISION_SH.read_text()
    start = body.index("bridge_cloud_predictable_ifaces_sorted() {")
    end = body.index("\nbridge_cloud_install_mac_pin_files() {", start)
    funcs = body[start:end].replace("/sys/class/net/*", f"{fake_sys_net}/*")

    script = textwrap.dedent(
        f"""\
        #!/usr/bin/env bash
        set -euo pipefail
        {funcs}
        echo "ALL:"
        bridge_cloud_predictable_ifaces_sorted
        export NOVA_VE_BRIDGE_CLOUD_IFACES="ens224"
        echo "SUBSET:"
        bridge_cloud_selected_ifaces_sorted
        if bridge_cloud_is_subset_selection; then echo "IS_SUBSET=1"; else echo "IS_SUBSET=0"; fi
        export NOVA_VE_BRIDGE_CLOUD_IFACES="ens192,ens224"
        if bridge_cloud_is_subset_selection; then echo "FULL_SUBSET=1"; else echo "FULL_SUBSET=0"; fi
        """
    )
    proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "ens192" in proc.stdout
    assert "ens224" in proc.stdout
    assert "wlan0" not in proc.stdout
    assert "wwan0" not in proc.stdout
    assert "IS_SUBSET=1" in proc.stdout
    assert "FULL_SUBSET=0" in proc.stdout


def test_installer_help_flag_documents_bridge_cloud_options():
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    for flag in (
        "--yes",
        "--skip-bridge-cloud",
        "--bridge-cloud-ifaces",
        "--force-bridge-cloud",
        "--skip-gw-check",
        "--configure-bridge-cloud",
    ):
        assert flag in proc.stdout


def test_installer_inspect_netplan_detects_custom_sections(tmp_path):
    body = INSTALL_SH.read_text()
    start = body.index("bridge_cloud_inspect_netplan() {")
    end = body.index("\nBRIDGE_CLOUD_PLAN_SUMMARY=", start)
    fn = body[start:end]

    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    (clean_dir / "50-cloud-init.yaml").write_text(
        "network:\n  version: 2\n  ethernets:\n    ens192:\n      dhcp4: true\n"
    )
    # Nova-ve generated files are ignored.
    (clean_dir / "60-nova-ve-bridge-cloud.yaml").write_text("network:\n  bridges:\n    br-eth0: {}\n")
    r_clean = subprocess.run(
        ["bash", "-c", f"{fn}\nbridge_cloud_inspect_netplan {str(clean_dir)!r}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_clean.returncode == 0, r_clean.stdout
    assert r_clean.stdout.strip() == ""

    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    (custom_dir / "01-netcfg.yaml").write_text(
        "network:\n  version: 2\n  renderer: NetworkManager\n  vlans:\n    vlan10:\n      id: 10\n"
    )
    (custom_dir / "02-bonds.yaml").write_text(
        "network:\n  version: 2\n  bonds:\n    bond0:\n      interfaces: [ens1, ens2]\n"
    )
    r_custom = subprocess.run(
        ["bash", "-c", f"{fn}\nbridge_cloud_inspect_netplan {str(custom_dir)!r}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_custom.returncode == 1
    assert "NetworkManager" in r_custom.stdout
    assert "'vlans:'" in r_custom.stdout
    assert "'bonds:'" in r_custom.stdout
    assert "Multiple netplan files" in r_custom.stdout


def test_installer_noninteractive_plan_fails_safe_on_custom_netplan(tmp_path):
    fake_sys_net = tmp_path / "sys-class-net"
    fake_pci = tmp_path / "pci"
    fake_sys_net.mkdir()
    fake_pci.mkdir()
    (fake_pci / "0000:01:00.0").mkdir()
    nic = fake_sys_net / "ens192"
    nic.mkdir()
    (nic / "device").symlink_to(fake_pci / "0000:01:00.0")
    (nic / "address").write_text("52:54:00:11:22:33\n")
    (nic / "type").write_text("1\n")
    (nic / "operstate").write_text("up\n")

    netplan_dir = tmp_path / "netplan"
    netplan_dir.mkdir()
    (netplan_dir / "01-vlan.yaml").write_text("network:\n  version: 2\n  vlans:\n    vlan100:\n      id: 100\n")

    body = INSTALL_SH.read_text()
    start = body.index("bridge_cloud_inspect_netplan() {")
    end = body.index("\nconfigure_bridge_cloud_plan\n", start)
    funcs = body[start:end]

    def run_plan(extra_env: str) -> subprocess.CompletedProcess[str]:
        script = textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            set -euo pipefail
            log() {{ echo "[log] $*"; }}
            ip() {{
                if [[ "$1" == "route" ]]; then echo "default via 10.0.0.1 dev ens192"; fi
                if [[ "$1" == "-o" ]]; then echo "2: ens192 inet 10.0.0.5/24 scope global ens192"; fi
            }}
            export NOVA_VE_SYS_CLASS_NET={str(fake_sys_net)!r}
            export NOVA_VE_NETPLAN_DIR={str(netplan_dir)!r}
            export NOVA_VE_BRIDGE_CLOUD_MARKER={str(tmp_path / 'absent.state')!r}
            export NOVA_VE_NONINTERACTIVE=1
            {extra_env}
            {funcs}
            configure_bridge_cloud_plan
            echo "SKIP=${{NOVA_VE_SKIP_BRIDGE_CLOUD:-0}}"
            echo "SUMMARY=${{BRIDGE_CLOUD_PLAN_SUMMARY}}"
            """
        )
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    # Custom netplan + non-interactive -> skips safely.
    r_safe = run_plan("")
    assert r_safe.returncode == 0, r_safe.stderr
    assert "SKIP=1" in r_safe.stdout
    assert "Custom netplan configuration detected" in r_safe.stdout

    # Custom netplan + --force-bridge-cloud -> proceeds.
    r_force = run_plan("export NOVA_VE_FORCE_BRIDGE_CLOUD=1")
    assert r_force.returncode == 0, r_force.stderr
    assert "SKIP=0" in r_force.stdout
    assert "auto-selected: ens192" in r_force.stdout

    # Clean netplan + non-interactive -> proceeds automatically.
    (netplan_dir / "01-vlan.yaml").write_text(
        "network:\n  version: 2\n  ethernets:\n    ens192:\n      dhcp4: true\n"
    )
    r_clean = run_plan("")
    assert r_clean.returncode == 0, r_clean.stderr
    assert "SKIP=0" in r_clean.stdout
    assert "auto-selected: ens192" in r_clean.stdout

    # Unknown explicit interface -> fails fast with exit 2.
    r_bad = run_plan("export NOVA_VE_BRIDGE_CLOUD_IFACES=ens999")
    assert r_bad.returncode == 2
    assert "not found among wired Ethernet interfaces" in r_bad.stderr


def test_netplan_gen_prune_dir_and_no_mismatched_mac_steal(tmp_path):
    import yaml

    netplan_dir = tmp_path / "netplan"
    netplan_dir.mkdir()
    shared_file = netplan_dir / "50-cloud-init.yaml"
    shared_file.write_text(
        textwrap.dedent(
            """\
            network:
              version: 2
              ethernets:
                ens192:
                  match:
                    macaddress: 52:54:00:11:11:11
                  set-name: ens192
                  dhcp4: true
                ens224:
                  match:
                    macaddress: 52:54:00:22:22:22
                  set-name: ens224
                  addresses: [10.20.0.5/24]
            """
        )
    )
    solo_file = netplan_dir / "60-secondary.yaml"
    solo_file.write_text(
        textwrap.dedent(
            """\
            network:
              version: 2
              ethernets:
                ens256:
                  dhcp4: true
            """
        )
    )

    # Prune ens224 (by MAC) and ens256 (by orig name without MAC); ens192 must stay.
    rc = subprocess.run(
        [
            sys.executable,
            str(NETPLAN_GEN),
            "--prune-dir",
            str(netplan_dir),
            "--iface-mac",
            "eth0:52:54:00:22:22:22",
            "--iface-orig",
            "eth0:ens224",
            "--iface-mac",
            "eth1:52:54:00:33:33:33",
            "--iface-orig",
            "eth1:ens256",
            "eth0",
            "eth1",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rc.returncode == 0, rc.stderr
    assert not solo_file.exists()
    remaining = yaml.safe_load(shared_file.read_text())
    assert list(remaining["network"]["ethernets"].keys()) == ["ens192"]

    # Name fallback must NOT steal a stanza that explicitly specifies a different MAC.
    out = tmp_path / "out.yaml"
    rc2 = subprocess.run(
        [
            sys.executable,
            str(NETPLAN_GEN),
            "--migrate-from",
            str(netplan_dir),
            "--iface-mac",
            "eth0:52:54:00:99:99:99",
            "--iface-orig",
            "eth0:ens192",
            "--out",
            str(out),
            "eth0",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rc2.returncode == 0, rc2.stderr
    cfg = yaml.safe_load(out.read_text())
    assert cfg["network"]["bridges"]["br-eth0"]["macaddress"] == "52:54:00:99:99:99"
    assert cfg["network"]["bridges"]["br-eth0"]["dhcp4"] is True
