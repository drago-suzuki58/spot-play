import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).parents[1] / "examples/minecraft-java"
SCRIPTS = EXAMPLE / "slot/scripts"


@pytest.mark.parametrize("use_argfile", [False, True])
def test_restore_checks_the_selected_launcher(tmp_path, use_argfile):
    launcher = tmp_path / ("libraries/neoforge/unix_args.txt" if use_argfile else "server.jar")
    env = {**os.environ, "SP_WORK_DIR": str(tmp_path)}
    env["SERVER_ARGS_FILE" if use_argfile else "SERVER_JAR"] = str(launcher)
    command = ["bash", str(SCRIPTS / "restore.sh")]
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.touch()
    subprocess.run(command, env=env, check=True)


@pytest.mark.parametrize("use_argfile", [False, True])
def test_start_keeps_java_pid_and_supports_fixed_heap(tmp_path, use_argfile):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "start.sh").write_text((SCRIPTS / "start.sh").read_text())
    (scripts / "rcon.py").write_text("import sys\nprint('ready')\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    java = bin_dir / "java"
    java.write_text(
        '#!/bin/bash\nprintf \'%s\\n\' "$@" > "$SP_WORK_DIR/java-args"\nexec sleep 300\n'
    )
    java.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(bin_dir) + ":" + os.environ["PATH"],
        "SP_WORK_DIR": str(tmp_path),
        "SP_MEM_MB": "32768",
        "GAME_PORT": "25565",
        "RCON_PORT": "25575",
        "WHITELIST_PLAYERS": "",
    }
    if use_argfile:
        env.update(SERVER_ARGS_FILE="libraries/neoforge/unix_args.txt", HEAP_MB="12288")
    else:
        env.update(SERVER_JAR="server.jar", HEAP_RATIO="0.75")
    pid = None
    try:
        subprocess.run(["bash", str(scripts / "start.sh")], env=env, check=True)
        pid = int((tmp_path / "server.pid").read_text())
        deadline = time.monotonic() + 5
        while not (tmp_path / "java-args").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        args = (tmp_path / "java-args").read_text().splitlines()
        expected = ["-Xms12288M", "-Xmx12288M", "@libraries/neoforge/unix_args.txt", "nogui"]
        if not use_argfile:
            expected = ["-Xms24576M", "-Xmx24576M", "-jar", "server.jar", "nogui"]
        assert args == expected
        assert (tmp_path / ".rcon-password").stat().st_mode & 0o777 == 0o600
        os.kill(pid, 0)
    finally:
        if pid:
            os.killpg(pid, signal.SIGTERM)


@pytest.mark.parametrize("heap", ["0", "-1", "32768", "99999", "bad"])
def test_start_rejects_invalid_fixed_heap(tmp_path, heap):
    env = {
        **os.environ,
        "SP_WORK_DIR": str(tmp_path),
        "SP_MEM_MB": "32768",
        "GAME_PORT": "25565",
        "RCON_PORT": "25575",
        "HEAP_MB": heap,
    }
    result = subprocess.run(
        ["bash", str(SCRIPTS / "start.sh")], env=env, capture_output=True, check=False
    )
    assert result.returncode != 0
    assert b"heap must be positive" in result.stderr
    assert not (tmp_path / "server.pid").exists()


def test_neoforge_builder_requires_eula_and_refuses_overwrite(tmp_path):
    command = ["bash", str(EXAMPLE / "make-neoforge-base.sh"), str(tmp_path / "base"), "21.1.215"]
    env = {**os.environ, "MINECRAFT_EULA": "false"}
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    env["MINECRAFT_EULA"] = "true"
    (tmp_path / "base").write_text("keep")
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode != 0
    assert (tmp_path / "base").read_text() == "keep"
