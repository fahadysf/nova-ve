# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "deploy/scripts/run-guacamole.sh"


@pytest.fixture
def guacamole_deploy(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "state"
    state.mkdir()

    def executable(name, script):
        path = bin_dir / name
        path.write_text(script)
        path.chmod(0o755)

    executable("docker", f"#!{sys.executable}\n" + '''
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
state = Path(os.environ["GUAC_FIXTURE_STATE"])
war = state / "fixture.war"
fonts = state / "fonts"
font_target = "/usr/local/share/fonts/nova-ve"
pull_attempts_file = state / "pull-attempts"
pull_log = state / "pull-log"
if args[0] == "image" and args[1] == "inspect":
    raise SystemExit(1 if os.environ.get("GUAC_FIXTURE_IMAGE_MISSING") else 0)
elif args[0] == "pull":
    n = int(pull_attempts_file.read_text()) if pull_attempts_file.exists() else 0
    n += 1
    pull_attempts_file.write_text(str(n))
    with pull_log.open("a") as handle:
        handle.write(args[1] + "\\n")
    fail = os.environ.get("GUAC_FIXTURE_PULL_FAIL", "")
    if fail == "always" or (fail == "once" and n == 1):
        print("failed to copy: read tcp: read: connection timed out", file=sys.stderr)
        raise SystemExit(1)
elif args[0] == "cp" and args[2] == f"guacd:{font_target}/":
    # docker cp keeps source modes: model a checkout made under umask 077.
    shutil.copytree(args[1], fonts, dirs_exist_ok=True)
    for path in fonts.iterdir():
        path.chmod(0o600)
    fonts.chmod(0o700)
elif args[0] == "exec" and "chmod" in args and args[-1] == font_target:
    assert args[1:4] == ["-u", "0", "guacd"]
    subprocess.run([*args[4:-1], str(fonts)], check=True)
elif args[0] == "compose" and "ps" in args:
    print(args[-1])
elif args[0] == "compose" and "port" in args:
    print(os.environ["GUAC_FIXTURE_PUBLISHED"])
elif args[0] == "compose" and "restart" in args:
    (state / "restart").touch()
elif args[0] == "exec" and "psql" in args:
    print("guacamole_entity")
elif args[0] == "exec" and "test" in args:
    raise SystemExit(0 if war.stat().st_mode & stat.S_IROTH else 1)
elif args[0] == "exec" and "chmod" in args:
    war.chmod(int(args[-2], 8))
elif args[0] == "cp" and args[1].startswith("guacamole:"):
    shutil.copyfile(war, args[2])
elif args[0] == "cp" and args[1].endswith("guacamole-patched.war"):
    source = Path(args[1])
    (state / "private-dir-mode").write_text(oct(stat.S_IMODE(source.parent.stat().st_mode)))
    shutil.copy(source, war)
''')
    executable("curl", '#!/bin/sh\nfor final in "$@"; do :; done\nprintf "%s\\n" "$final" >> "$GUAC_FIXTURE_STATE/probes"\nexit "$GUAC_FIXTURE_CURL_EXIT"\n')
    executable("sleep", "#!/bin/sh\nexit 0\n")
    environment_file = tmp_path / "backend.env"
    environment_file.write_text("GUACAMOLE_DB_PASSWORD=local-fixture\n")

    def run(*, fresh=True, patched=False, ready=True, published="127.0.0.1:8081", patch_body=None,
            images_present=True, pull_fail=None):
        war = state / "fixture.war"
        if fresh:
            with zipfile.ZipFile(war, "w") as archive:
                tunnel = "guacamole-common-js/all.min.js"
                source = tunnel + ("?v=nova-ve-websocket" if patched else "")
                if patch_body is None:
                    patch = '<script src="nova-ve-guac-patch.js"></script>' if patched else ""
                else:
                    patch = patch_body
                archive.writestr("index.html", f'<body><script src="{source}"></script>{patch}</body>')
                socket = 'new WebSocket(b+"?"+f)' if patched else 'new WebSocket(b+"?"+f,"guacamole")'
                archive.writestr(tunnel, socket)
                if patched:
                    archive.writestr("nova-ve-guac-patch.js", "// fixture")
            war.chmod(0o600)
        result = subprocess.run(
            ["bash", "-c", 'umask 077; exec bash "$1"', "fixture", str(SCRIPT)],
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                 "NOVA_VE_ENV_FILE": str(environment_file),
                 "GUACAMOLE_STATE_DIR": str(state / "runtime"),
                 "GUAC_FIXTURE_STATE": str(state), "GUAC_FIXTURE_CURL_EXIT": "0" if ready else "22",
                 "GUAC_FIXTURE_PUBLISHED": published,
                 "GUAC_FIXTURE_IMAGE_MISSING": "" if images_present else "1",
                 "GUAC_FIXTURE_PULL_FAIL": pull_fail or ""},
            text=True, capture_output=True, timeout=20,
        )
        return result, state, war

    return run


@pytest.mark.parametrize(("published", "endpoint"), [
    ("127.0.0.1:8081", "http://127.0.0.1:8081/html5/"),
    ("0.0.0.0:18081", "http://127.0.0.1:18081/html5/"),
])
def test_fresh_war_is_readable_with_restrictive_umask(guacamole_deploy, published, endpoint):
    result, state, war = guacamole_deploy(published=published)
    assert result.returncode == 0, result.stderr
    assert war.stat().st_mode & 0o777 == 0o644
    assert (state / "private-dir-mode").read_text() == "0o700"
    assert (state / "restart").exists()
    assert (state / "probes").read_text().splitlines() == [endpoint]


def test_already_patched_unreadable_war_is_repaired(guacamole_deploy):
    result, state, war = guacamole_deploy(patched=True)
    assert result.returncode == 0, result.stderr
    assert war.stat().st_mode & 0o777 == 0o644
    assert (state / "restart").exists()


def test_guacd_fonts_are_readable_after_restrictive_umask_checkout(guacamole_deploy):
    result, state, _ = guacamole_deploy()
    assert result.returncode == 0, result.stderr
    fonts = state / "fonts"
    assert fonts.stat().st_mode & 0o777 == 0o755
    files = list(fonts.iterdir())
    assert any(path.suffix == ".ttf" for path in files)
    assert {path.stat().st_mode & 0o777 for path in files} == {0o644}


def test_guacamole_readiness_failure_is_reported(guacamole_deploy):
    result, _, _ = guacamole_deploy(ready=False)
    assert result.returncode == 1
    assert "Guacamole did not become ready" in result.stderr


def test_image_pull_retries_after_transient_failure(guacamole_deploy):
    """#512: a pull that fails once must be retried and then succeed."""
    result, state, _ = guacamole_deploy(images_present=False, pull_fail="once")
    assert result.returncode == 0, result.stderr
    pulls = (state / "pull-log").read_text().splitlines()
    assert pulls.count("postgres:16-alpine") == 2
    assert "attempt 1/3 failed" in result.stderr


def test_image_pull_failure_names_image_and_says_rerun_is_safe(guacamole_deploy):
    """#512: after the last attempt the installer names the image."""
    result, _, _ = guacamole_deploy(images_present=False, pull_fail="always")
    assert result.returncode != 0
    assert "postgres:16-alpine" in result.stderr
    assert "re-running is safe" in result.stderr


def _war_entries(war):
    with zipfile.ZipFile(war) as archive:
        index = archive.read("index.html").decode()
        script = archive.read("nova-ve-guac-patch.js")
    tag = re.search(r'<script src="nova-ve-guac-patch\.js[^"]*"></script>', index).group(0)
    return tag, script


def test_patch_script_tag_is_stamped_with_its_content_hash(guacamole_deploy):
    result, _, war = guacamole_deploy()
    assert result.returncode == 0, result.stderr
    tag, script = _war_entries(war)
    digest = hashlib.sha256(script).hexdigest()[:12]
    # The served script has no Cache-Control of its own; the hash in the URL
    # is what makes browsers drop a stale copy when the patch changes.
    assert tag == f'<script src="nova-ve-guac-patch.js?v={digest}"></script>'
    assert script == (SCRIPT.parents[2] / "deploy/guacamole/nova-ve-guac-patch.js").read_bytes()


def test_changed_patch_is_repacked_even_when_an_older_copy_is_embedded(guacamole_deploy):
    result, state, war = guacamole_deploy()
    assert result.returncode == 0, result.stderr
    first_tag, _ = _war_entries(war)
    (state / "restart").unlink()

    # Same WAR again: nothing changed, so no repack and no restart.
    result, state, war = guacamole_deploy(fresh=False)
    assert result.returncode == 0, result.stderr
    assert not (state / "restart").exists()
    assert _war_entries(war)[0] == first_tag

    # The checkout's patch moves on: the embedded copy is stale, so the WAR
    # is repacked and the tag picks up the new hash. The patcher runs as a
    # subprocess, so the newer copy has to be on disk for real.
    patch_file = SCRIPT.parents[2] / "deploy/guacamole/nova-ve-guac-patch.js"
    original = patch_file.read_bytes()
    patch_file.write_bytes(b"// newer patch\n")
    try:
        result, state, war = guacamole_deploy(fresh=False)
    finally:
        patch_file.write_bytes(original)
    assert result.returncode == 0, result.stderr
    assert (state / "restart").exists()
    new_tag, embedded = _war_entries(war)
    assert new_tag != first_tag
    assert embedded == b"// newer patch\n"


def test_legacy_unversioned_patch_tag_is_rewritten_to_the_hashed_one(guacamole_deploy):
    result, _, war = guacamole_deploy(
        patched=True, patch_body='<script src="nova-ve-guac-patch.js"></script>')
    assert result.returncode == 0, result.stderr
    tag, _ = _war_entries(war)
    assert re.fullmatch(r'<script src="nova-ve-guac-patch\.js\?v=[0-9a-f]{12}"></script>', tag)


def test_unrelated_script_tags_are_untouched(guacamole_deploy):
    # A vendor script ahead of ours must not be rewritten by the tag regex.
    vendor = '<script src="vendor/other.js"></script>'
    result, _, war = guacamole_deploy(patch_body=vendor)
    assert result.returncode == 0, result.stderr
    with zipfile.ZipFile(war) as archive:
        index = archive.read("index.html").decode()
    assert index.count(vendor) == 1
    assert index.count("nova-ve-guac-patch.js?v=") == 1
    assert index.index(vendor) < index.index("nova-ve-guac-patch.js?v=")
