"""The supplied HTTPS routers share Traefik's default TLS options."""

from pathlib import Path

import yaml

DOCKER = Path(__file__).resolve().parents[1] / "docker"


def test_compose_routers_use_default_tls_options() -> None:
    compose = (DOCKER / "docker-compose.yml").read_text()
    assert ".tls.options=" not in compose

    options = yaml.safe_load((DOCKER / "traefik/dynamic.yml").read_text())["tls"][
        "options"
    ]
    pi_options = yaml.safe_load(
        (DOCKER / "traefik/raspberry-pi-https.yml").read_text()
    )["tls"]["options"]
    assert options == {"default": pi_options["default"]}
    assert options["default"]["minVersion"] == "VersionTLS12"
