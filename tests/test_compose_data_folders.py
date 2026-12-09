"""The sample compose files hand the data folders to the app's user on a
first start, with a one-shot service that can do nothing else, and the
entrypoint says exactly what to do when a folder still isn't writable."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = {
    "docker/docker-compose.yml": ("openhangar-setup", "openhangar-web"),
    "docker/docker-compose.raspberry-pi.yml": ("setup", "web"),
}


def _services(name):
    return yaml.safe_load((ROOT / name).read_text())["services"]


def _data_mounts(service):
    return {
        v.split(":")[1]: v.split(":")[0]
        for v in service.get("volumes", [])
        if ":/data/" in v
    }


@pytest.mark.parametrize(("name", "names"), COMPOSE.items())
def test_setup_service_may_only_change_owners(name, names):
    setup = _services(name)[names[0]]
    assert setup["user"] == "0:0"
    assert setup["cap_drop"] == ["ALL"]
    assert setup["cap_add"] == ["CHOWN"]
    assert setup["network_mode"] == "none"
    assert setup["read_only"] is True
    assert "no-new-privileges:true" in setup["security_opt"]
    assert setup["restart"] == "no"
    script = setup["entrypoint"][-1]
    assert "chown 1000:1000" in script and "!= 1000" in script


@pytest.mark.parametrize(("name", "names"), COMPOSE.items())
def test_web_waits_for_it_and_both_mount_the_same_folders(name, names):
    services = _services(name)
    setup, web = services[names[0]], services[names[1]]
    assert web["depends_on"][names[0]] == {
        "condition": "service_completed_successfully"
    }
    assert web["cap_drop"] == ["ALL"] and "cap_add" not in web
    web_mounts = _data_mounts(web)
    assert {"/data/uploads", "/data/backups", "/data/logs"} <= set(web_mounts)
    assert _data_mounts(setup) == web_mounts


def test_the_entrypoint_explains_an_unwritable_folder_before_anything_else():
    script = (ROOT / "docker/docker-entrypoint.sh").read_text()
    check = script.index("for folder in /data/uploads /data/backups; do")
    assert check < script.index("Waiting for PostgreSQL")
    assert "sudo chown 1000:1000" in script
    assert 'folder_banner /data/logs "Starting anyway' in script
