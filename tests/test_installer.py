"""The installer run from the image: ``init`` writes a new install, ``doctor``
checks an existing one without changing it (#875)."""

from __future__ import annotations

import io
import os
import runpy
import socket
import stat
import sys
from pathlib import Path

import pytest
import yaml
from installer import cli, doctor, generate
from installer.generate import InstallError, Settings
from services import backup_age

_DOCKER = Path(__file__).resolve().parent.parent / "docker"
RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"
IDENTITY = "AGE-SECRET-KEY-1" + "Q" * 58


@pytest.fixture(autouse=True)
def _repo_sources(monkeypatch):
    """The reference files from the repository instead of the image's copy,
    and a fixed key pair instead of age-keygen (not installed everywhere)."""
    monkeypatch.setattr(generate, "SOURCES_DIR", _DOCKER)
    monkeypatch.setattr(
        generate,
        "MANAGED_DB_SCRIPT",
        _DOCKER / "managed-database" / "openhangar-database.sh",
    )
    monkeypatch.setattr(backup_age, "generate_key", lambda: (RECIPIENT, IDENTITY))
    monkeypatch.delenv("DOCKER_GID", raising=False)


def _traefik(**kw) -> Settings:
    return Settings(
        mode="traefik",
        hostname="hangar.example.org",
        acme_email="a@example.org",
        docker_gid=972,
        **kw,
    )


def _env(directory: Path) -> dict[str, str]:
    return doctor.read_env(directory / ".env")


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class _Answers:
    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.questions: list[str] = []

    def __call__(self, question: str) -> str:
        self.questions.append(question)
        return self.answers.pop(0)


# ── Checks of single answers ──────────────────────────────────────────────────


class TestChecks:
    def test_hostname(self):
        assert generate.check_hostname(" Hangar.Example.org. ") == "hangar.example.org"
        for bad in ("localhost", "-a.example.org", "a b.org", "https://x.org"):
            with pytest.raises(InstallError):
                generate.check_hostname(bad)

    def test_email(self):
        assert generate.check_email(" a@example.org ") == "a@example.org"
        with pytest.raises(InstallError):
            generate.check_email("nobody")

    def test_recipient(self):
        assert generate.check_recipient(f" {RECIPIENT} ") == RECIPIENT
        with pytest.raises(InstallError):
            generate.check_recipient("age1short")

    def test_bind_address(self):
        assert generate.check_bind_address("192.168.1.20") == "192.168.1.20"
        with pytest.raises(InstallError):
            generate.check_bind_address("my-pi")

    def test_port(self):
        assert generate.check_port("8087") == 8087
        for bad in ("0", "70000", "http", None):
            with pytest.raises(InstallError):
                generate.check_port(bad)

    def test_lan_host(self):
        assert generate.check_lan_host("192.168.1.20") == "192.168.1.20"
        assert generate.check_lan_host("Pi.Local") == "pi.local"
        with pytest.raises(InstallError):
            generate.check_lan_host("not a host")


# ── init: the files ───────────────────────────────────────────────────────────


class TestInstall:
    def test_traefik_install_is_complete_and_private(self, tmp_path):
        result = generate.install(tmp_path, _traefik())

        compose = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
        assert "traefik" in compose["services"]
        assert (tmp_path / "traefik" / "dynamic.yml").read_text() == (
            _DOCKER / "traefik" / "dynamic.yml"
        ).read_text()
        managed = (tmp_path / "openhangar-managed" / "openhangar.yml").read_text()
        assert managed.startswith("# openhangar-managed-database: web=openhangar-web")
        for name in generate.DATA_FOLDERS:
            assert (tmp_path / "openhangar" / "data" / name).is_dir()
        assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600

        env = _env(tmp_path)
        assert env["OPENHANGAR_HOSTNAME"] == "hangar.example.org"
        assert env["SOCKET_PROXY_DOCKER_GID"] == "972"
        assert env["OPENHANGAR_BACKUP_RECIPIENT"] == RECIPIENT
        secrets = [
            env[k]
            for k in (
                "OPENHANGAR_POSTGRES_PASSWORD",
                "OPENHANGAR_SECRET_KEY",
                "OPENHANGAR_SETUP_TOKEN",
            )
        ]
        assert len(set(secrets)) == 3 and all(len(s) >= 32 for s in secrets)
        assert result.setup_url == (
            f"https://hangar.example.org/setup?token={env['OPENHANGAR_SETUP_TOKEN']}"
        )
        assert result.backup_identity == IDENTITY
        assert not list(tmp_path.rglob(".*.tmp"))

    def test_each_install_gets_its_own_secrets(self, tmp_path):
        one, two = tmp_path / "one", tmp_path / "two"
        one.mkdir()
        two.mkdir()
        generate.install(one, _traefik())
        generate.install(two, _traefik())
        assert _env(one)["OPENHANGAR_SECRET_KEY"] != _env(two)["OPENHANGAR_SECRET_KEY"]

    def test_local_install_on_this_machine(self, tmp_path):
        result = generate.install(
            tmp_path, Settings(mode="local", backup_recipient=RECIPIENT)
        )
        compose = yaml.safe_load((tmp_path / "docker-compose.yml").read_text())
        assert "traefik" not in compose["services"]
        assert not (tmp_path / "traefik").exists()
        env = _env(tmp_path)
        assert env["OPENHANGAR_BIND_ADDRESS"] == "127.0.0.1"
        assert env["OPENHANGAR_TRUSTED_HOSTS"] == "localhost,127.0.0.1"
        assert "OPENHANGAR_SESSION_COOKIE_SECURE" not in env
        assert result.backup_identity is None
        assert result.setup_url.startswith("http://127.0.0.1:5000/setup?token=")

    def test_local_install_on_the_network(self, tmp_path):
        settings = Settings(
            mode="local",
            bind_address="0.0.0.0",
            port=8087,
            lan_hosts=["pi.local", "192.168.1.20"],
        )
        result = generate.install(tmp_path, settings)
        env = _env(tmp_path)
        assert (
            env["OPENHANGAR_TRUSTED_HOSTS"]
            == "localhost,127.0.0.1,pi.local,192.168.1.20"
        )
        assert env["OPENHANGAR_SESSION_COOKIE_SECURE"] == "false"
        assert result.setup_url.startswith("http://pi.local:8087/setup?token=")

    def test_setup_url_without_a_lan_name(self):
        assert generate.setup_url(
            Settings(mode="local", bind_address="192.168.1.20"), "t"
        ) == ("http://192.168.1.20:5000/setup?token=t")
        assert generate.setup_url(
            Settings(mode="local", bind_address="fd00::2"), "t"
        ) == ("http://[fd00::2]:5000/setup?token=t")

    def test_refuses_an_existing_install_and_changes_nothing(self, tmp_path):
        (tmp_path / ".env").write_text("KEEP=1\n")
        with pytest.raises(InstallError, match="already holds an install"):
            generate.install(tmp_path, _traefik())
        assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]
        assert (tmp_path / ".env").read_text() == "KEEP=1\n"

    def test_missing_reference_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(generate, "SOURCES_DIR", tmp_path / "nowhere")
        with pytest.raises(InstallError, match="lacks the installer's files"):
            generate.install(tmp_path, _traefik())

    def test_a_failed_write_leaves_nothing_behind(self, tmp_path, monkeypatch):
        real_write = generate._write
        calls = []

        def failing_write(path, text, written, private=False):
            calls.append(path)
            if len(calls) == 3:
                raise OSError("disk full")
            real_write(path, text, written, private)

        monkeypatch.setattr(generate, "_write", failing_write)
        (tmp_path / "keep.txt").write_text("mine")
        (tmp_path / ".stray.tmp").write_text("")
        with pytest.raises(InstallError, match="disk full"):
            generate.install(tmp_path, _traefik())
        assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt"]

    def test_undo_keeps_a_folder_something_else_wrote_into(self, tmp_path):
        folder = tmp_path / "openhangar"
        folder.mkdir()
        (folder / "other").write_text("")
        generate._undo(tmp_path, [], [folder])
        assert (folder / "other").exists()

    def test_keypair_failure(self, monkeypatch):
        def broken():
            raise backup_age.BackupAgeError("Could not create a backup key.")

        monkeypatch.setattr(backup_age, "generate_key", broken)
        with pytest.raises(InstallError, match="backup key"):
            generate.generate_age_keypair()

    def test_database_file_failure(self, monkeypatch, tmp_path):
        monkeypatch.setattr(generate, "MANAGED_DB_SCRIPT", tmp_path / "missing.sh")
        with pytest.raises(InstallError, match="database file"):
            generate.managed_database_file()


def test_local_reference_compose_matches_the_managed_database():
    """The local compose file declares what the managed file needs, and every
    variable it reads is one the installer writes or has a default."""
    compose = yaml.safe_load((_DOCKER / "docker-compose.local.yml").read_text())
    assert compose["include"] == ["openhangar-managed/openhangar.yml"]
    assert compose["networks"]["backend"]["internal"] is True
    web = compose["services"]["openhangar-web"]
    assert web["depends_on"]["openhangar-db"]["condition"] == "service_healthy"
    assert web["ports"][0].startswith("${OPENHANGAR_BIND_ADDRESS:-127.0.0.1}:")
    environment = "\n".join(web["environment"])
    for name in (
        "OPENHANGAR_SETUP_TOKEN",
        "OPENHANGAR_BACKUP_RECIPIENT",
        "OPENHANGAR_ENV=production",
    ):
        assert name in environment


def test_the_image_carries_the_installer_files():
    dockerfile = (_DOCKER / "Dockerfile").read_text()
    assert (
        "docker/docker-compose.yml docker/docker-compose.local.yml /usr/local/share/openhangar/install/"
        in dockerfile
    )
    assert (
        "docker/traefik/dynamic.yml /usr/local/share/openhangar/install/traefik/dynamic.yml"
        in dockerfile
    )
    entrypoint = (_DOCKER / "docker-entrypoint.sh").read_text()
    assert "exec python -m installer" in entrypoint


# ── doctor ────────────────────────────────────────────────────────────────────


def _hand_install(directory: Path, env: str, compose: str | None = None) -> None:
    (directory / "docker-compose.yml").write_text(
        compose if compose is not None else (_DOCKER / "docker-compose.yml").read_text()
    )
    managed = directory / "openhangar-managed"
    managed.mkdir()
    (managed / "openhangar.yml").write_text(
        (_DOCKER / "openhangar-managed" / "openhangar.yml").read_text()
    )
    (directory / "traefik").mkdir()
    (directory / "traefik" / "dynamic.yml").write_text("tls: {}\n")
    (directory / ".env").write_text(env)
    os.chmod(directory / ".env", 0o600)


_GOOD_ENV = (
    "OPENHANGAR_POSTGRES_USER=openhangar\n"
    "OPENHANGAR_POSTGRES_DB=openhangar\n"
    f"OPENHANGAR_POSTGRES_PASSWORD={'p' * 40}\n"
    f"OPENHANGAR_SECRET_KEY={'s' * 64}\n"
    "OPENHANGAR_HOSTNAME=hangar.example.org\n"
    "TRAEFIK_ACME_EMAIL=a@example.org\n"
    "SOCKET_PROXY_DOCKER_GID=972\n"
    f"OPENHANGAR_BACKUP_RECIPIENT={RECIPIENT}\n"
    "OPENHANGAR_IMAGE=ghcr.io/e2jk/openhangar:latest\n"
)


def _readable_by_others(path: Path) -> None:
    """Re-create ``path`` as a plain new file under the common umask (022),
    the way a .env copied by hand ends up readable by every user."""
    text = path.read_text()
    path.unlink()
    previous = os.umask(0o022)
    try:
        path.write_text(text)
    finally:
        os.umask(previous)


def _messages(findings: list[doctor.Finding]) -> str:
    return "\n".join(f"{f.level}: {f.message}" for f in findings)


class TestDoctor:
    def test_fresh_init_output_is_clean(self, tmp_path):
        generate.install(tmp_path, _traefik())
        assert doctor.check(tmp_path, docker_gid=972) == []
        local = tmp_path / "local"
        local.mkdir()
        generate.install(
            local,
            Settings(mode="local", bind_address="0.0.0.0", lan_hosts=["pi.local"]),
        )
        assert doctor.check(local) == []

    def test_no_compose_file_or_env(self, tmp_path):
        assert "No docker-compose.yml" in _messages(doctor.check(tmp_path))
        (tmp_path / "compose.yml").write_text("services: {}\n")
        assert "No .env next to compose.yml" in _messages(doctor.check(tmp_path))

    def test_read_env_like_compose(self, tmp_path):
        path = tmp_path / ".env"
        path.write_text("# c\n\nexport A='1'\nB=\"two\"\nC=x=y\nnot a setting\nD=\n")
        assert doctor.read_env(path) == {"A": "1", "B": "two", "C": "x=y", "D": ""}

    def test_the_documented_by_hand_install(self, tmp_path):
        """The 2026-12-11 audit's findings, on the samples as shipped."""
        env = (
            (_DOCKER / ".env.example")
            .read_text()
            .replace("# OPENHANGAR_SETUP_TOKEN=", "OPENHANGAR_SETUP_TOKEN=abc")
        )
        _hand_install(tmp_path, env + "OPENHANGAR_ALERT_NTFY_TOKEN=change-me-token\n")
        (tmp_path / "traefik" / "dynamic.yml").unlink()
        (tmp_path / "traefik" / "dynamic.yml").mkdir()
        _readable_by_others(tmp_path / ".env")
        text = _messages(doctor.check(tmp_path, docker_gid=972))
        assert "warning: .env can be read by other users" in text
        assert (
            "problem: OPENHANGAR_POSTGRES_PASSWORD is still the sample's placeholder"
            in text
        )
        assert "before the database's first start" in text
        assert (
            "problem: OPENHANGAR_SECRET_KEY is still the sample's placeholder" in text
        )
        assert (
            "warning: OPENHANGAR_ALERT_NTFY_TOKEN still looks like a sample placeholder"
            in text
        )
        assert "./traefik/dynamic.yml is a folder" in text
        assert (
            "SOCKET_PROXY_DOCKER_GID is 999, but the Docker socket's group is 972"
            in text
        )

    def test_a_setting_never_passed_to_the_app(self, tmp_path):
        compose = (
            (_DOCKER / "docker-compose.yml")
            .read_text()
            .replace("${OPENHANGAR_SETUP_TOKEN", "${X")
        )
        _hand_install(
            tmp_path,
            _GOOD_ENV + "OPENHANGAR_SETUP_TOKEN=abc\nOPENHANGAR_NOT_A_SETTING=1\n",
            compose,
        )
        text = _messages(doctor.check(tmp_path))
        assert (
            "problem: OPENHANGAR_SETUP_TOKEN is set in .env but docker-compose.yml never uses it"
            in text
        )
        assert "warning: OPENHANGAR_NOT_A_SETTING is set in .env" in text

    def test_secrets(self, tmp_path):
        env = _GOOD_ENV.replace("p" * 40, "").replace("s" * 64, "short")
        _hand_install(tmp_path, env)
        text = _messages(doctor.check(tmp_path))
        assert "OPENHANGAR_POSTGRES_PASSWORD is empty" in text
        assert "OPENHANGAR_SECRET_KEY is shorter than 32 characters" in text

    def test_secret_from_a_file(self, tmp_path):
        compose = (
            (_DOCKER / "docker-compose.yml")
            .read_text()
            .replace("# - OPENHANGAR_SECRET_KEY_FILE", "- OPENHANGAR_SECRET_KEY_FILE")
        )
        _hand_install(tmp_path, _GOOD_ENV.replace("s" * 64, ""), compose)
        assert "OPENHANGAR_SECRET_KEY" not in _messages(doctor.check(tmp_path))

    def test_a_compose_file_without_the_secrets(self, tmp_path):
        _hand_install(
            tmp_path, "OPENHANGAR_SETUP_TOKEN=x\n", "services:\n  web:\n    image: x\n"
        )
        text = _messages(doctor.check(tmp_path))
        assert "is empty" not in text

    def test_no_setup_token_on_a_public_site_and_no_backup_key(self, tmp_path):
        _hand_install(
            tmp_path,
            _GOOD_ENV.replace(f"OPENHANGAR_BACKUP_RECIPIENT={RECIPIENT}\n", ""),
        )
        text = _messages(doctor.check(tmp_path))
        assert "warning: No OPENHANGAR_SETUP_TOKEN" in text
        assert "warning: No backup key" in text

    def test_missing_included_and_mounted_files(self, tmp_path):
        _hand_install(tmp_path, _GOOD_ENV)
        (tmp_path / "openhangar-managed" / "openhangar.yml").unlink()
        (tmp_path / "traefik" / "dynamic.yml").unlink()
        text = _messages(doctor.check(tmp_path))
        assert "includes openhangar-managed/openhangar.yml, which is missing" in text
        assert "./traefik/dynamic.yml is missing" in text

    def test_data_folders_without_the_setup_service(self, tmp_path, monkeypatch):
        compose = "services:\n  web:\n    volumes:\n      - ./openhangar/data/uploads:/data/uploads\n"
        _hand_install(tmp_path, _GOOD_ENV, compose)
        uploads = tmp_path / "openhangar" / "data" / "uploads"
        uploads.mkdir(parents=True)
        real_stat = Path.stat

        def stat_as(self, **kw):
            result = real_stat(self, **kw)
            if self == uploads:
                return os.stat_result((result.st_mode, 0, 0, 0, 0, 0, 0, 0, 0, 0))
            return result

        monkeypatch.setattr(Path, "stat", stat_as)
        assert "openhangar/data/uploads isn't owned by uid 1000" in _messages(
            doctor.check(tmp_path)
        )

    def test_socket_proxy_group_not_set(self, tmp_path):
        _hand_install(tmp_path, _GOOD_ENV.replace("SOCKET_PROXY_DOCKER_GID=972\n", ""))
        assert "SOCKET_PROXY_DOCKER_GID isn't set" in _messages(doctor.check(tmp_path))

    def test_foreign_image(self, tmp_path):
        _hand_install(
            tmp_path,
            _GOOD_ENV.replace("ghcr.io/e2jk/openhangar:latest", "example/fork:1"),
        )
        assert "OPENHANGAR_IMAGE is example/fork:1" in _messages(doctor.check(tmp_path))


# ── Command line ──────────────────────────────────────────────────────────────


class TestAsker:
    def test_without_a_terminal_takes_the_default_or_refuses(self):
        asker = cli._Asker(interactive=False)
        assert asker.ask("--port", "Port", generate.check_port, "5000") == 5000
        with pytest.raises(InstallError, match="--hostname is required"):
            asker.ask("--hostname", "Site", generate.check_hostname)

    def test_asks_again_after_a_wrong_answer(self, capsys):
        answers = _Answers("nope", "")
        asker = cli._Asker(interactive=True, read=answers)
        assert asker.ask("--port", "Port", generate.check_port, "5000") == 5000
        assert answers.questions == ["Port [5000]: ", "Port [5000]: "]
        assert "not a port number" in capsys.readouterr().out

    def test_choose_mode(self):
        assert cli._choose_mode("1") == "traefik"
        assert cli._choose_mode(" LAN ") == "local"
        with pytest.raises(InstallError):
            cli._choose_mode("3")


@pytest.fixture
def tty(monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", _Tty())


class TestInit:
    def test_traefik_with_flags(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("DOCKER_GID", "972")
        monkeypatch.setattr(cli, "_dns_preflight", lambda host: [f"{host} checked"])
        code = cli.main(
            [
                "init",
                "--dir",
                str(tmp_path),
                "--mode",
                "traefik",
                "--hostname",
                "hangar.example.org",
                "--acme-email",
                "a@example.org",
                "--yes",
            ]
        )
        out = capsys.readouterr().out
        assert code == 0
        assert "Note: hangar.example.org checked" in out
        assert IDENTITY in out
        assert (
            f"https://hangar.example.org/setup?token={_env(tmp_path)['OPENHANGAR_SETUP_TOKEN']}"
            in out
        )
        assert "Let's Encrypt issues the certificate" in out

    def test_traefik_by_questions(self, tmp_path, monkeypatch, tty, capsys):
        monkeypatch.setenv("DOCKER_GID", "972")
        monkeypatch.setattr(cli, "_dns_preflight", lambda host: [])
        answers = _Answers("1", "hangar.example.org", "a@example.org", "later", "saved")
        assert cli.main(["init", "--dir", str(tmp_path)], read=answers) == 0
        assert answers.questions[-1].startswith("Type 'saved'")
        assert "1. traefik" in capsys.readouterr().out

    def test_traefik_needs_the_socket_group(self, tmp_path, monkeypatch, tty, capsys):
        monkeypatch.delenv("DOCKER_GID", raising=False)
        code = cli.main(
            [
                "init",
                "--dir",
                str(tmp_path),
                "--mode",
                "traefik",
                "--hostname",
                "hangar.example.org",
                "--acme-email",
                "a@example.org",
            ]
        )
        assert code == 2
        assert "DOCKER_GID" in capsys.readouterr().err
        assert list(tmp_path.iterdir()) == []

    def test_local_by_questions_on_the_network(self, tmp_path, tty, capsys):
        answers = _Answers("2", "0.0.0.0", "8087", "pi.local")
        code = cli.main(
            ["init", "--dir", str(tmp_path), "--backup-recipient", RECIPIENT],
            read=answers,
        )
        assert code == 0
        assert "http://pi.local:8087/setup?token=" in capsys.readouterr().out
        assert _env(tmp_path)["OPENHANGAR_BACKUP_RECIPIENT"] == RECIPIENT

    def test_local_with_flags(self, tmp_path, capsys):
        code = cli.main(
            [
                "init",
                "--dir",
                str(tmp_path),
                "--mode",
                "local",
                "--bind",
                "192.168.1.20",
                "--port",
                "8087",
                "--lan-host",
                "pi.local",
                "--yes",
            ]
        )
        assert code == 0
        assert (
            _env(tmp_path)["OPENHANGAR_TRUSTED_HOSTS"]
            == "localhost,127.0.0.1,192.168.1.20,pi.local"
        )
        assert "http://192.168.1.20:8087/setup" in capsys.readouterr().out

    def test_local_defaults_without_a_terminal(self, tmp_path):
        assert cli.main(["init", "--dir", str(tmp_path), "--mode", "local"]) == 0
        assert _env(tmp_path)["OPENHANGAR_BIND_ADDRESS"] == "127.0.0.1"

    def test_unattended_missing_mode_lists_choices(self, tmp_path, capsys):
        assert cli.main(["init", "--dir", str(tmp_path), "--yes"]) == 2
        error = capsys.readouterr().err
        assert "--mode local or --mode traefik" in error
        assert list(tmp_path.iterdir()) == []

    def test_unattended_traefik_lists_all_requirements(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.delenv("DOCKER_GID", raising=False)
        assert cli.main(["init", "--dir", str(tmp_path), "--mode", "traefik"]) == 2
        error = capsys.readouterr().err
        assert all(
            flag in error for flag in ("--hostname", "--acme-email", "DOCKER_GID")
        )
        assert list(tmp_path.iterdir()) == []

    def test_unattended_secret_safe_output(self, tmp_path, tty, capsys):
        options = [
            "init",
            "--dir",
            str(tmp_path),
            "--mode",
            "local",
            "--yes",
            "--no-print-secrets",
        ]
        answers = _Answers()
        assert cli.main(options, read=answers) == 2
        assert "--backup-recipient" in capsys.readouterr().err
        assert list(tmp_path.iterdir()) == []
        assert cli.main([*options, "--backup-recipient", RECIPIENT], read=answers) == 0
        out = capsys.readouterr().out
        env = _env(tmp_path)
        assert env["OPENHANGAR_BACKUP_RECIPIENT"] == RECIPIENT
        assert env["OPENHANGAR_SETUP_TOKEN"] not in out
        assert IDENTITY not in out
        assert "Read it privately" in out
        assert not answers.questions

    def test_not_a_folder(self, tmp_path, capsys):
        assert cli.main(["init", "--dir", str(tmp_path / "missing"), "--yes"]) == 2
        assert "is not a folder" in capsys.readouterr().err

    def test_existing_install_points_to_doctor(self, tmp_path, capsys):
        (tmp_path / "docker-compose.yml").write_text("")
        assert cli.main(["init", "--dir", str(tmp_path), "--yes"]) == 2
        assert "`doctor`" in capsys.readouterr().err

    def test_stopped_before_writing(self, tmp_path, tty, capsys):
        def interrupt(question):
            raise KeyboardInterrupt

        assert cli.main(["init", "--dir", str(tmp_path)], read=interrupt) == 130
        assert "nothing was written" in capsys.readouterr().err
        assert list(tmp_path.iterdir()) == []

    def test_stopped_at_the_backup_key(self, tmp_path, tty, capsys):
        answers = _Answers("2", "", "")

        def read(question):
            if question.startswith("Type 'saved'"):
                raise EOFError
            return answers(question)

        assert cli.main(["init", "--dir", str(tmp_path)], read=read) == 130
        assert "stored nowhere else" in capsys.readouterr().err
        assert (tmp_path / ".env").exists()


class TestDnsPreflight:
    def test_unresolved(self, monkeypatch):
        def fail(*a, **kw):
            raise socket.gaierror("no")

        monkeypatch.setattr(cli.socket, "getaddrinfo", fail)
        assert "doesn't resolve yet" in cli._dns_preflight("hangar.example.org")[0]

    def test_private_and_public_addresses(self, monkeypatch):
        def resolve(addresses):
            return lambda *a, **kw: [
                (None, None, None, "", (a, 443)) for a in addresses
            ]

        monkeypatch.setattr(cli.socket, "getaddrinfo", resolve(["192.168.1.20"]))
        notes = cli._dns_preflight("hangar.example.org")
        assert "resolves to 192.168.1.20" in notes[0]
        assert "aren't public" in notes[1]
        monkeypatch.setattr(
            cli.socket, "getaddrinfo", resolve(["203.0.113.5", "8.8.8.8"])
        )
        assert len(cli._dns_preflight("hangar.example.org")) == 1


class TestDoctorCommand:
    def test_clean(self, tmp_path, capsys):
        generate.install(tmp_path, Settings(mode="local"))
        assert cli.main(["doctor", "--dir", str(tmp_path)]) == 0
        assert "No problem found" in capsys.readouterr().out

    def test_warnings_only(self, tmp_path, capsys):
        generate.install(tmp_path, Settings(mode="local"))
        _readable_by_others(tmp_path / ".env")
        assert cli.main(["doctor", "--dir", str(tmp_path)]) == 0
        assert (
            "0 problem(s), 1 warning(s). Nothing was changed."
            in capsys.readouterr().out
        )

    def test_problems(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setenv("DOCKER_GID", "999")
        generate.install(tmp_path, _traefik())
        assert cli.main(["doctor", "--dir", str(tmp_path)]) == 1
        assert "PROBLEM: SOCKET_PROXY_DOCKER_GID is 972" in capsys.readouterr().out


def test_module_entry_point(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["installer", "doctor", "--dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module("installer", run_name="__main__")
    assert exit_info.value.code == 1
    assert "No docker-compose.yml" in capsys.readouterr().out
