"""The demo's next reset, worked out from the cron line that resets it (#893)."""

import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from demo import wipe_schedule as ws  # pyright: ignore[reportMissingImports]

REPO = Path(__file__).resolve().parent.parent


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class TestParse:
    @pytest.mark.parametrize(
        ("line", "minutes", "hours"),
        [
            ("7 */3 * * *", {7}, {0, 3, 6, 9, 12, 15, 18, 21}),
            ("7 */5 * * *", {7}, {0, 5, 10, 15, 20}),
            ("0,30 9-17 * * *", {0, 30}, set(range(9, 18))),
            ("15 2/6 * * *", {15}, {2, 8, 14, 20}),
            ("*/20 1-7/3 * * *", {0, 20, 40}, {1, 4, 7}),
        ],
    )
    def test_schedules(self, line, minutes, hours):
        assert ws.parse(line) == (minutes, hours)

    @pytest.mark.parametrize(
        "line",
        [
            "",
            "7 */3 * *",
            "7 */3 1 * *",
            "7 */3 * * 1",
            "60 * * * *",
            "7 24 * * *",
            "7 */0 * * *",
            "7 */x * * *",
            "7 5-2 * * *",
            "7 a-2 * * *",
            "x 3 * * *",
            "@daily",
        ],
    )
    def test_refused(self, line):
        assert ws.parse(line) is None


class TestNextWipe:
    def test_every_three_hours(self):
        started = _at("2026-12-14T09:07:40")
        assert ws.next_wipe("7 */3 * * *", started, started) == _at(
            "2026-12-14T12:07:00"
        )

    def test_hours_not_dividing_a_day_restart_at_midnight(self):
        started = _at("2026-12-14T20:07:30")
        assert ws.next_wipe("7 */5 * * *", started, started) == _at(
            "2026-12-15T00:07:00"
        )

    def test_a_restart_between_resets_changes_nothing(self):
        assert ws.next_wipe(
            "7 */3 * * *", _at("2026-12-14T10:30:00"), _at("2026-12-14T11:00:00")
        ) == _at("2026-12-14T12:07:00")

    def test_kept_until_the_container_is_recreated(self):
        # Past 12:07 the old container still says 12:07: the pages wait for
        # the new one, which says 15:07.
        assert ws.next_wipe(
            "7 */3 * * *", _at("2026-12-14T09:07:40"), _at("2026-12-14T12:09:00")
        ) == _at("2026-12-14T12:07:00")

    def test_a_reset_that_never_came(self):
        assert ws.next_wipe(
            "7 */3 * * *", _at("2026-12-14T09:07:40"), _at("2026-12-14T13:00:00")
        ) == _at("2026-12-14T15:07:00")

    def test_not_a_schedule(self, caplog):
        now = _at("2026-12-14T09:00:00")
        assert ws.next_wipe("@daily", now, now) is None
        assert "not a schedule" in caplog.text


class TestFromTheEnvironment:
    def test_the_old_fixed_time(self, monkeypatch):
        monkeypatch.delenv(ws.CRON_ENV, raising=False)
        monkeypatch.setenv(ws.LEGACY_ENV, "2099-01-01T00:00:00Z")
        assert ws.next_wipe_utc() == "2099-01-01T00:00:00Z"
        monkeypatch.setenv(ws.LEGACY_ENV, "")
        assert ws.next_wipe_utc() is None

    def test_the_schedule_wins(self, monkeypatch):
        monkeypatch.setenv(ws.CRON_ENV, " 7 */3 * * * ")
        monkeypatch.setenv(ws.LEGACY_ENV, "2099-01-01T00:00:00Z")
        monkeypatch.setattr(ws, "container_started", lambda: _at("2026-12-14T09:07:40"))
        assert ws.next_wipe_utc(_at("2026-12-14T10:00:00")) == "2026-12-14T12:07:00Z"

    def test_a_bad_schedule(self, monkeypatch):
        monkeypatch.setenv(ws.CRON_ENV, "every three hours")
        assert ws.next_wipe_utc() is None


class TestContainerStarted:
    def test_from_proc(self):
        if not os.path.exists("/proc/1/stat"):
            pytest.skip("no /proc")
        started = ws.container_started()
        assert started <= datetime.now(UTC)

    def test_without_proc(self, monkeypatch):
        def refuse(*_args, **_kwargs):
            raise OSError("no /proc")

        monkeypatch.setattr("builtins.open", refuse)
        assert ws.container_started() == ws._PROCESS_START


# ── refresh.sh ────────────────────────────────────────────────────────────────


def _refresh(
    tmp_path: Path, crontab: str | None, env_lines: str
) -> tuple[str, str, str]:
    """Run refresh.sh with stand-in crontab and docker commands; returns the
    log, the .env afterwards and the schedule docker compose was given."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "compose-env"
    (bin_dir / "docker").write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        f'  compose) printf "%s" "$OPENHANGAR_DEMO_WIPE_CRON" > {seen} ;;\n'
        "  inspect) echo healthy ;;\n"
        "  image) echo sha256:x ;;\n"
        "esac\n"
    )
    if crontab is None:
        (bin_dir / "crontab").write_text(
            "#!/bin/sh\necho 'no crontab for user' >&2\nexit 1\n"
        )
    else:
        (bin_dir / "crontab").write_text(f"#!/bin/sh\ncat <<'CRON'\n{crontab}\nCRON\n")
    for tool in ("docker", "crontab"):
        (bin_dir / tool).chmod(0o755)
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    (compose_dir / ".env").write_text(env_lines)
    shutil.copy(REPO / "demo" / "refresh.sh", compose_dir / "refresh.sh")
    result = subprocess.run(
        ["bash", str(compose_dir / "refresh.sh")],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "TZ": "UTC",
            "OPENHANGAR_SCRIPT_DIR": str(compose_dir),
            "OPENHANGAR_VERIFIED_IMAGE": "ghcr.io/e2jk/openhangar@sha256:x",
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout, (compose_dir / ".env").read_text(), seen.read_text()


CRONTAB = """# m h dom mon dow command
MAILTO=""
* * * * * /srv/prod/openhangar-launcher.sh upgrade >> /srv/prod/upgrade.log 2>&1
7 */3 * * * /srv/demo/openhangar-launcher.sh refresh >> /srv/demo/demo.log 2>&1"""


class TestRefreshScript:
    def test_the_schedule_comes_from_the_crontab(self, tmp_path):
        out, env, given = _refresh(
            tmp_path,
            CRONTAB,
            "A=1\nOPENHANGAR_DEMO_NEXT_WIPE_UTC=2026-12-14T09:07:08Z\nB=2\n",
        )
        assert given == "7 */3 * * *"
        assert env == "A=1\nB=2\n"
        assert "Reset schedule from the crontab: 7 */3 * * *" in out
        assert "Removed OPENHANGAR_DEMO_NEXT_WIPE_UTC" in out

    def test_nothing_written_once_the_old_line_is_gone(self, tmp_path):
        out, env, given = _refresh(tmp_path, CRONTAB, "A=1\n")
        assert (given, env) == ("7 */3 * * *", "A=1\n")
        assert "Removed" not in out

    def test_else_the_schedule_in_env(self, tmp_path):
        out, _env, given = _refresh(
            tmp_path, None, "OPENHANGAR_DEMO_WIPE_CRON=15 */4 * * *\n"
        )
        assert given == "15 */4 * * *"
        assert "Reset schedule from .env" in out

    def test_else_the_old_fixed_time(self, tmp_path):
        out, env, given = _refresh(tmp_path, "# nothing here", "A=1\n")
        assert given == ""
        assert env.startswith("A=1\nOPENHANGAR_DEMO_NEXT_WIPE_UTC=20")
        assert "No reset schedule found" in out
