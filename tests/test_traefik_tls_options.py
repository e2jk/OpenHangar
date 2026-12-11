"""The hardened TLS settings are Traefik's default set, never a named one (#864).

A router asking for a named TLS set makes Traefik answer 421 on a connection
opened while that router was absent (a container being recreated, a reboot).
"""

from pathlib import Path

import yaml

_DOCKER = Path(__file__).resolve().parent.parent / "docker"


def test_dynamic_config_hardens_the_default_set():
    options = yaml.safe_load((_DOCKER / "traefik" / "dynamic.yml").read_text())["tls"][
        "options"
    ]
    assert list(options) == ["default"]
    assert options["default"]["minVersion"] == "VersionTLS12"
    assert options["default"]["cipherSuites"]


def test_no_router_names_a_tls_set():
    for compose in sorted(_DOCKER.glob("docker-compose*.yml")):
        assert "tls.options" not in compose.read_text(), compose.name
