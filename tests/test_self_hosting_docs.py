"""Check the self-hosting guide against the shipped Compose configuration."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
GUIDE = (ROOT / "docs/self-hosting.md").read_text()


def test_quick_start_copies_compose_file_dependencies() -> None:
    quick_start = GUIDE.split("## Quick start", 1)[1].split("### Minimal setup", 1)[0]
    compose = yaml.safe_load((ROOT / "docker/docker-compose.yml").read_text())
    for include in compose["include"]:
        assert (ROOT / "docker" / include).is_file()
        assert f"cp -r docker/{Path(include).parent} " in quick_start

    for service in compose["services"].values():
        for mount in service.get("volumes", []):
            source = mount.split(":", 1)[0]
            if source.startswith("./") and (ROOT / "docker" / source).is_file():
                assert f"cp docker/{source[2:]} " in quick_start


def test_minimal_compose_matches_startup_and_ownership_instructions() -> None:
    section = GUIDE.split("### Minimal setup", 1)[1].split("## Configuration", 1)[0]
    example = section.split("```yaml\n", 1)[1].split("```", 1)[0]
    services = yaml.safe_load(example)["services"]
    web = services["openhangar-web"]
    assert web["environment"]["OPENHANGAR_ENV"] == "production"
    assert web["ports"] == ["127.0.0.1:5000:5000"]
    assert web["depends_on"]["openhangar-db"]["condition"] == "service_healthy"
    assert services["openhangar-db"]["healthcheck"]["test"]
    bind_paths = [Path(mount.split(":", 1)[0]).as_posix() for mount in web["volumes"]]
    paths = " ".join(bind_paths)
    assert f"mkdir -p {paths}\n" in section
    assert f"sudo chown 1000:1000 {paths}\n" in section


def test_reference_compose_forwards_documented_app_settings() -> None:
    env_example = (ROOT / "docker/.env.example").read_text()
    compose = yaml.safe_load((ROOT / "docker/docker-compose.yml").read_text())
    environment = dict(
        entry.split("=", 1)
        for entry in compose["services"]["openhangar-web"]["environment"]
    )
    # Host / Compose inputs configure the image, routes, limits and database.
    compose_inputs = {
        "OPENHANGAR_DB_MEM_LIMIT",
        "OPENHANGAR_HOSTNAME",
        "OPENHANGAR_IMAGE",
        "OPENHANGAR_POSTGRES_DB",
        "OPENHANGAR_POSTGRES_HOSTNAME",
        "OPENHANGAR_POSTGRES_PASSWORD",
        "OPENHANGAR_POSTGRES_USER",
        "OPENHANGAR_WEB_MEM_LIMIT",
    }
    settings = {
        line.split("=", 1)[0].removeprefix("# ")
        for line in env_example.splitlines()
        if line.removeprefix("# ").startswith("OPENHANGAR_") and "=" in line
    }
    for name in sorted(settings - compose_inputs):
        assert environment[name].startswith(("${" + name + "}", "${" + name + ":-")), (
            name
        )
    assert environment["OPENHANGAR_SETUP_TOKEN"] == "${OPENHANGAR_SETUP_TOKEN:-}"
