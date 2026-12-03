"""Local-only HTTPS for the Raspberry Pi (docs/raspberry-pi.md, "Local HTTPS").

docker/make-local-certs.py creates a local certificate authority once and
keeps a server certificate signed by it up to date; Traefik serves that
certificate. These tests check the certificates are ones Apple devices and
browsers accept, that renewal keeps the same CA (devices trust it once), and
that the compose files keep the CA's private key out of Traefik.
"""

import datetime
import importlib.util
import ipaddress
import os
import re
from pathlib import Path
from types import ModuleType

import pytest
import yaml
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "docker" / "make-local-certs.py"
_OVERRIDE = _ROOT / "docker" / "docker-compose.raspberry-pi.https.yml"
_DYNAMIC = _ROOT / "docker" / "traefik" / "raspberry-pi-https.yml"
_DOC = _ROOT / "docs" / "raspberry-pi.md"
_NAMES = ["openhangar.local", "raspberrypi.local", "192.168.1.50"]


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("make_local_certs", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mlc = _load_script()


def _cert(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def _server(folder: Path) -> x509.Certificate:
    return _cert(folder / "server" / "openhangar.crt")


def _ca(folder: Path) -> x509.Certificate:
    return _cert(folder / "openhangar-ca.crt")


def _run(folder: Path, *args: str) -> int:
    return mlc.main(["--dir", str(folder), *args])


class TestCreate:
    def test_creates_ca_and_server_certificate(self, tmp_path, capsys):
        assert _run(tmp_path, *_NAMES) == 0
        out = capsys.readouterr().out
        assert "Created a new local CA" in out
        assert "SHA-256 fingerprint" in out
        ca, server = _ca(tmp_path), _server(tmp_path)
        server.verify_directly_issued_by(ca)

        constraints = ca.extensions.get_extension_for_class(x509.BasicConstraints)
        assert constraints.value.ca and constraints.critical
        assert ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
        ca_days = ca.not_valid_after_utc - ca.not_valid_before_utc
        assert ca_days == datetime.timedelta(days=3650)

        sans = server.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        assert sans.value.get_values_for_type(x509.DNSName) == _NAMES[:2]
        assert sans.value.get_values_for_type(x509.IPAddress) == [
            ipaddress.ip_address(_NAMES[2])
        ]
        eku = server.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
        assert list(eku.value) == [ExtendedKeyUsageOID.SERVER_AUTH]
        assert not server.extensions.get_extension_for_class(
            x509.BasicConstraints
        ).value.ca

    def test_server_validity_within_apple_limits(self, tmp_path):
        _run(tmp_path, *_NAMES)
        server = _server(tmp_path)
        lifetime = server.not_valid_after_utc - server.not_valid_before_utc
        # Apple: at most 825 days for a CA the user installed; 397 keeps
        # within the stricter public-certificate limit too.
        assert lifetime <= datetime.timedelta(days=397)
        assert lifetime > datetime.timedelta(days=396)
        assert server.signature_hash_algorithm.name == "sha256"

    def test_private_keys_are_owner_only_and_ca_key_outside_server(self, tmp_path):
        _run(tmp_path, *_NAMES)
        files = {
            p.relative_to(tmp_path).as_posix(): p.stat().st_mode & 0o777
            for p in tmp_path.rglob("*")
            if p.is_file()
        }
        assert files == {
            "openhangar-ca.crt": 0o644,
            "ca/openhangar-ca.key": 0o600,
            "server/openhangar.crt": 0o644,
            "server/openhangar.key": 0o600,
        }

    def test_names_from_environment(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LOCAL_HTTPS_NAMES", "Hangar.local., 10.0.0.2  hangar.local")
        assert _run(tmp_path) == 0
        sans = _server(tmp_path).extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        )
        assert [str(n.value) for n in sans.value] == ["hangar.local", "10.0.0.2"]


class TestRenew:
    def test_up_to_date_certificate_is_kept(self, tmp_path, capsys):
        _run(tmp_path, *_NAMES)
        serial = _server(tmp_path).serial_number
        capsys.readouterr()
        assert _run(tmp_path, *_NAMES) == 0
        assert "up to date" in capsys.readouterr().out
        assert _server(tmp_path).serial_number == serial

    def test_name_change_reissues_with_same_ca(self, tmp_path, capsys):
        _run(tmp_path, *_NAMES)
        ca = _ca(tmp_path)
        _run(tmp_path, "openhangar.local", "192.168.1.60")
        out = capsys.readouterr().out
        assert "Kept" not in out and "the names changed" in out
        assert _ca(tmp_path) == ca
        _server(tmp_path).verify_directly_issued_by(ca)

    def test_renews_within_30_days_of_expiry(self, tmp_path, capsys):
        names = [mlc.parse_name(n) for n in _NAMES]
        mlc.check(tmp_path, names, datetime.timedelta(days=30), 20, [])
        short = _server(tmp_path)
        assert _run(tmp_path, *_NAMES) == 0
        assert "it expires on" in capsys.readouterr().out
        renewed = _server(tmp_path)
        assert renewed.serial_number != short.serial_number
        assert renewed.not_valid_after_utc > short.not_valid_after_utc

    def test_force_and_touch(self, tmp_path):
        dynamic = tmp_path / "traefik"
        dynamic.mkdir()
        conf = dynamic / "openhangar.yml"
        conf.write_text("http: {}\n")
        other = dynamic / "notes.txt"
        other.write_text("")
        os.utime(conf, (0, 0))
        os.utime(other, (0, 0))
        certs = tmp_path / "certs"
        _run(certs, *_NAMES)
        serial = _server(certs).serial_number
        assert _run(certs, "--force", "--touch", str(dynamic), *_NAMES) == 0
        assert _server(certs).serial_number != serial
        assert conf.stat().st_mtime > 0
        assert other.stat().st_mtime == 0

        os.utime(conf, (0, 0))
        assert _run(certs, "--force", "--touch", str(conf), *_NAMES) == 0
        assert conf.stat().st_mtime > 0

    def test_new_ca_reissues_server_certificate(self, tmp_path, capsys):
        _run(tmp_path, *_NAMES)
        (tmp_path / "openhangar-ca.crt").unlink()
        (tmp_path / "ca" / "openhangar-ca.key").unlink()
        capsys.readouterr()
        _run(tmp_path, *_NAMES)
        assert "not one the current CA signed" in capsys.readouterr().out
        _server(tmp_path).verify_directly_issued_by(_ca(tmp_path))

    def test_server_certificate_without_names_is_replaced(self, tmp_path, capsys):
        _run(tmp_path, *_NAMES)
        ca_key = mlc.serialization.load_pem_private_key(
            (tmp_path / "ca" / "openhangar-ca.key").read_bytes(), None
        )
        ca = _ca(tmp_path)
        now = datetime.datetime.now(datetime.UTC)
        bare = (
            x509.CertificateBuilder()
            .subject_name(ca.subject)
            .issuer_name(ca.subject)
            .public_key(ca_key.public_key())
            .serial_number(1)
            .not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=100))
            .sign(ca_key, mlc.hashes.SHA256())
        )
        (tmp_path / "server" / "openhangar.crt").write_bytes(
            bare.public_bytes(mlc.serialization.Encoding.PEM)
        )
        capsys.readouterr()
        _run(tmp_path, *_NAMES)
        assert "has no names" in capsys.readouterr().out

    def test_server_validity_never_outlives_ca(self, tmp_path):
        names = [mlc.parse_name(n) for n in _NAMES]
        now = datetime.datetime.now(datetime.UTC)
        ca, key, _created = mlc.load_or_create_ca(
            tmp_path, now - datetime.timedelta(days=3650 - 10)
        )
        cert = mlc.issue_server_cert(tmp_path, names, ca, key, now)
        assert cert.not_valid_after_utc == ca.not_valid_after_utc


class TestErrors:
    @pytest.mark.parametrize("bad", ["bad_name!", "x-.local", "a..b", "x" * 64])
    def test_rejects_invalid_names(self, tmp_path, capsys, bad):
        assert _run(tmp_path, bad) == 2
        assert "not a host name or IP address" in capsys.readouterr().err
        assert not any(tmp_path.iterdir())

    def test_needs_at_least_one_name(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("LOCAL_HTTPS_NAMES", raising=False)
        assert _run(tmp_path) == 2
        assert "no names" in capsys.readouterr().err

    @pytest.mark.parametrize("days", ["0", "398"])
    def test_rejects_server_days_out_of_range(self, tmp_path, capsys, days):
        assert _run(tmp_path, "--server-days", days, *_NAMES) == 2
        assert "--server-days" in capsys.readouterr().err

    def test_half_a_ca_is_refused(self, tmp_path, capsys):
        _run(tmp_path, *_NAMES)
        (tmp_path / "ca" / "openhangar-ca.key").unlink()
        assert _run(tmp_path, *_NAMES) == 1
        assert "found only one of" in capsys.readouterr().err

    def test_mismatched_ca_files_are_refused(self, tmp_path, capsys):
        _run(tmp_path / "a", *_NAMES)
        _run(tmp_path / "b", *_NAMES)
        (tmp_path / "a" / "openhangar-ca.crt").write_bytes(
            (tmp_path / "b" / "openhangar-ca.crt").read_bytes()
        )
        assert _run(tmp_path / "a", *_NAMES) == 1
        assert "does not belong to" in capsys.readouterr().err

    def test_non_ec_ca_key_is_refused(self, tmp_path, capsys):
        from cryptography.hazmat.primitives.asymmetric import ed25519

        _run(tmp_path, *_NAMES)
        other = ed25519.Ed25519PrivateKey.generate()
        (tmp_path / "ca" / "openhangar-ca.key").write_bytes(mlc._key_pem(other))
        assert _run(tmp_path, *_NAMES) == 1
        assert "not a key this script created" in capsys.readouterr().err

    def test_expired_ca_is_refused(self, tmp_path, capsys):
        long_ago = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=4000)
        mlc.load_or_create_ca(tmp_path, long_ago)
        assert _run(tmp_path, *_NAMES) == 1
        assert "the CA expired" in capsys.readouterr().err


class TestWatch:
    def test_watch_keeps_checking_and_survives_errors(self, tmp_path, monkeypatch):
        """--watch checks again after every sleep, and an error (here a CA
        with its key missing) is logged, not fatal: the next check runs."""
        sleeps: list[float] = []

        class Stop(Exception):
            pass

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 1:
                (tmp_path / "ca" / "openhangar-ca.key").rename(tmp_path / "saved.key")
            elif len(sleeps) == 2:
                (tmp_path / "saved.key").rename(tmp_path / "ca" / "openhangar-ca.key")
            else:
                raise Stop

        monkeypatch.setattr(mlc.time, "sleep", fake_sleep)
        monkeypatch.setattr(mlc.signal, "signal", lambda *args: None)
        with pytest.raises(Stop):
            _run(tmp_path, "--watch", "--check-every", "5", *_NAMES)
        assert sleeps == [5, 5, 5]
        assert (tmp_path / "server" / "openhangar.crt").exists()

    def test_sigterm_handler_exits_cleanly(self):
        with pytest.raises(SystemExit) as excinfo:
            mlc._stop(15, None)
        assert excinfo.value.code == 0


class _ComposeLoader(yaml.SafeLoader):
    """Understands Compose's !reset / !override tags."""


_ComposeLoader.add_constructor("!reset", lambda loader, node: None)
_ComposeLoader.add_constructor(
    "!override", lambda loader, node: loader.construct_sequence(node)
)


def _yaml(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)


class TestComposeFiles:
    def test_traefik_image_matches_reference_setup(self):
        override = _yaml(_OVERRIDE)
        reference = (_ROOT / "docker" / "docker-compose.yml").read_text()
        pinned = re.search(r"\$\{TRAEFIK_IMAGE_TAG:-(traefik:[^}]+)\}", reference)
        assert pinned
        assert override["services"]["traefik"]["image"] == pinned.group(1)

    def test_ca_key_never_reaches_traefik(self):
        traefik = _yaml(_OVERRIDE)["services"]["traefik"]
        sources = [v.split(":")[0] for v in traefik["volumes"]]
        assert sources == ["./traefik", "./certs/server"]
        assert all(v.endswith(":ro") for v in traefik["volumes"])

    def test_no_acme_and_file_provider_watched(self):
        command = _yaml(_OVERRIDE)["services"]["traefik"]["command"]
        assert not any("acme" in c or "certificatesresolvers" in c for c in command)
        assert not any("providers.docker" in c for c in command)
        assert "--providers.file.watch=true" in command
        assert "--entryPoints.web.http.redirections.entryPoint.to=websecure" in command

    def test_web_trusts_one_proxy_and_is_only_reached_through_it(self):
        web = _yaml(_OVERRIDE)["services"]["web"]
        assert web["ports"] is None  # !reset: no direct port 8087 any more
        assert "OPENHANGAR_PROXY_HOPS=1" in web["environment"]
        assert "OPENHANGAR_SESSION_COOKIE_SECURE=true" in web["environment"]

    def test_certs_service_renews_and_touches_the_watched_folder(self):
        certs = _yaml(_OVERRIDE)["services"]["certs"]
        assert certs["command"][:3] == ["--watch", "--touch", "/traefik"]
        targets = {v["source"]: v["target"] for v in certs["volumes"]}
        assert targets == {
            "./make-local-certs.py": "/opt/make-local-certs.py",
            "./certs": "/certs",
            "./traefik": "/traefik",
        }
        assert certs["network_mode"] == "none"

    def test_dynamic_config_serves_the_certificate_traefik_mounts(self):
        dynamic = _yaml(_DYNAMIC)
        cert = dynamic["tls"]["certificates"][0]
        assert cert == {
            "certFile": "/certs/openhangar.crt",
            "keyFile": "/certs/openhangar.key",
        }
        assert dynamic["tls"]["stores"]["default"]["defaultCertificate"] == cert
        assert dynamic["tls"]["options"]["default"]["minVersion"] == "VersionTLS12"
        routers = dynamic["http"]["routers"]
        assert routers["openhangar-auth"]["priority"] > 0

    def test_guide_downloads_the_files_that_exist(self):
        doc = _DOC.read_text(encoding="utf-8")
        assert "RAW=https://raw.githubusercontent.com/e2jk/OpenHangar/main\n" in doc
        for path in (_OVERRIDE, _SCRIPT, _DYNAMIC):
            assert "$RAW/" + path.relative_to(_ROOT).as_posix() + " " in doc
        assert "LOCAL_HTTPS_NAMES" in doc
