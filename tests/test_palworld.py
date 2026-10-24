import importlib.util
import json
import os
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).parents[1] / "examples/palworld/slot/scripts"
spec = importlib.util.spec_from_file_location("palworld", SCRIPTS / "palworld.py")
palworld = importlib.util.module_from_spec(spec)
spec.loader.exec_module(palworld)


def test_configure_keeps_defaults_and_hides_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("SP_WORK_DIR", str(tmp_path))
    for key, value in {
        "SERVER_PASSWORD": "test-password",
        "SERVER_NAME": 'My "world"',
        "MAX_PLAYERS": "8",
        "GAME_PORT": "8211",
        "REST_PORT": "8212",
    }.items():
        monkeypatch.setenv(key, value)
    (tmp_path / "DefaultPalWorldSettings.ini").write_text(
        '[/Script/Pal.PalGameWorldSettings]\nOptionSettings=(ExpRate=1.0,ServerName="old",AdminPassword="old",CrossplayPlatforms=(Steam,Xbox,PS5,Mac))\n'
    )
    palworld.configure()
    path = tmp_path / "Pal/Saved/Config/LinuxServer/PalWorldSettings.ini"
    text = path.read_text()
    assert 'ServerName="My \\"world\\""' in text
    assert "ExpRate=1.0" in text
    assert "CrossplayPlatforms=(Steam,Xbox,PS5,Mac)" in text
    assert "RESTAPIEnabled=True" in text
    assert "RCONEnabled=False" in text
    assert "bIsUseBackupSaveData=False" in text
    assert path.stat().st_mode & 0o777 == 0o600
    previous = (tmp_path / ".admin-password").read_text()
    palworld.configure()
    assert (tmp_path / ".admin-password").read_text() != previous


def test_stop_saves_before_shutdown_and_waits(monkeypatch):
    requests = []
    monkeypatch.setattr(palworld, "api", lambda *a: requests.append(a))
    states = iter([True, True, False])
    monkeypatch.setattr(palworld, "server_alive", lambda: next(states))
    monkeypatch.setattr(palworld.time, "sleep", lambda _: None)
    palworld.stop()
    assert requests[0] == ("save", {})
    assert requests[1][0] == "shutdown"


def test_players_and_errors_do_not_expose_response(monkeypatch, capsys):
    monkeypatch.setattr(palworld, "api", lambda _: {"players": [{}, {}]})
    assert palworld.main(["players"]) == 0
    assert capsys.readouterr().out == "2\n"

    def fail(*args):
        raise ValueError("secret in response")

    monkeypatch.setattr(palworld, "api", fail)
    assert palworld.main(["save"]) == 1
    assert "secret" not in capsys.readouterr().err


def test_archive_includes_world_id_not_password_or_logs(tmp_path):
    files = [
        "Pal/Saved/SaveGames/0/world/Level.sav",
        "Pal/Saved/SaveGames/0/world/backup/old.sav",
        "Pal/Saved/Config/LinuxServer/GameUserSettings.ini",
        "Pal/Saved/Config/LinuxServer/PalWorldSettings.ini",
        "Pal/Saved/Logs/server.log",
        ".admin-password",
    ]
    for name in files:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    archive = tmp_path / "state.tar.zst"
    subprocess.run(
        ["bash", str(SCRIPTS / "archive.sh"), str(archive)],
        env={**os.environ, "SP_WORK_DIR": str(tmp_path)},
        check=True,
    )
    content = subprocess.check_output(["tar", "--zstd", "-tf", str(archive)], text=True)
    assert "Level.sav" in content
    assert "GameUserSettings.ini" in content
    for excluded in ("backup", "PalWorldSettings.ini", "server.log", ".admin-password"):
        assert excluded not in content


def test_slot_is_x86_and_does_not_expose_management_port():
    slot = json.loads((SCRIPTS.parent / "slot.json").read_text())
    assert slot["ports"] == [{"proto": "udp", "from": 8211, "to": 8211}]
