"""Tests for scripts/pip_audit_new.py (fail only on vulnerabilities a change brings in)."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "pip_audit_new.py"
_spec = importlib.util.spec_from_file_location("pip_audit_new", _PATH)
pan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pan)


def _dep(name, version, *vulns):
    return {
        "name": name,
        "version": version,
        "vulns": [
            {"id": vid, "aliases": list(aliases), "fix_versions": list(fixed)}
            for vid, aliases, fixed in vulns
        ],
    }


def _report(*deps):
    return {"dependencies": list(deps)}


PILLOW_OLD = ("CVE-1", ["GHSA-aaaa"], [])


class TestExpand:
    def test_follows_includes_once_and_skips_missing(self):
        files = {
            "requirements/dev.txt": "-r ci.txt\n",
            "requirements/ci.txt": "--requirement=runtime.txt\nfoo==1 \\\n  --hash=x\n",
            "requirements/runtime.txt": "-r ci.txt\n-r gone.txt\nbar==2\n",
        }
        got = pan.expand(
            ["requirements/dev.txt", "requirements/runtime.txt"], files.get
        )
        assert got == [
            "requirements/dev.txt",
            "requirements/ci.txt",
            "requirements/runtime.txt",
        ]


class TestSplit:
    def test_no_baseline_everything_is_new(self):
        head = _report(_dep("Pillow", "13.0.0", PILLOW_OLD), _dep("ok", "1"))
        new, old = pan.split(head, None)
        assert new == [("pillow", "13.0.0", "CVE-1", [])]
        assert old == []

    def test_known_on_baseline_even_after_a_bump(self):
        # Same advisory, different version and id spelling (alias): known.
        head = _report(_dep("pillow", "13.0.1", ("GHSA-aaaa", ["CVE-1"], [])))
        base = _report(_dep("Pillow", "13.0.0", PILLOW_OLD))
        new, old = pan.split(head, base)
        assert new == []
        assert old == [("pillow", "13.0.1", "GHSA-aaaa", [])]

    def test_new_advisory_or_new_package_is_new(self):
        head = _report(
            _dep("pillow", "13.0.0", PILLOW_OLD, ("CVE-2", [], ["13.1"])),
            _dep("evil", "1.0", ("CVE-3", [], [])),
        )
        base = _report(_dep("pillow", "13.0.0", PILLOW_OLD))
        new, old = pan.split(head, base)
        assert new == [
            ("pillow", "13.0.0", "CVE-2", ["13.1"]),
            ("evil", "1.0", "CVE-3", []),
        ]
        assert [f[2] for f in old] == ["CVE-1"]

    def test_same_advisory_on_another_package_is_new(self):
        head = _report(_dep("other", "1", PILLOW_OLD))
        base = _report(_dep("pillow", "13.0.0", PILLOW_OLD))
        new, _ = pan.split(head, base)
        assert [f[0] for f in new] == ["other"]


class TestAudit:
    def test_no_files(self, tmp_path):
        assert pan.audit(tmp_path, []) == {"dependencies": []}

    def test_reads_the_report_even_on_exit_1(self, tmp_path, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            out = Path(cmd[cmd.index("--output") + 1])
            out.write_text(json.dumps(_report(_dep("a", "1", PILLOW_OLD))))
            return subprocess.CompletedProcess(cmd, 1, "", "")

        monkeypatch.setattr(pan.subprocess, "run", fake_run)
        report = pan.audit(tmp_path, ["r.txt"])
        assert report["dependencies"][0]["name"] == "a"
        assert "--disable-pip" in calls[0]
        assert str(tmp_path / "r.txt") in calls[0]

    def test_no_report_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            pan.subprocess,
            "run",
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "ReadTimeout"),
        )
        with pytest.raises(RuntimeError, match="ReadTimeout"):
            pan.audit(tmp_path, ["r.txt"])


class TestMain:
    @pytest.fixture
    def repo(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        req = tmp_path / "requirements"
        req.mkdir()
        (req / "ci.txt").write_text("-r runtime.txt\n")
        (req / "runtime.txt").write_text("pillow==13.0.0\n")
        return tmp_path

    def _fake_audit(self, monkeypatch, head, base):
        seen = []

        def fake(root, files):
            seen.append((root, files))
            return head if root == Path.cwd() else base

        monkeypatch.setattr(pan, "audit", fake)
        monkeypatch.setattr(
            pan,
            "_git_show",
            lambda ref: (
                {
                    "requirements/ci.txt": "-r runtime.txt\n",
                    "requirements/runtime.txt": "pillow==13.0.0\n",
                }.get
            ),
        )
        return seen

    def test_known_only_passes_and_warns_in_ci(self, repo, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        report = _report(_dep("pillow", "13.0.0", PILLOW_OLD))
        seen = self._fake_audit(monkeypatch, report, report)
        rc = pan.main(["--base", "abc", "--json", "out.json", "requirements/ci.txt"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "::warning title=Known vulnerability::pillow 13.0.0: CVE-1" in out
        assert "already on abc" in out
        assert json.loads((repo / "out.json").read_text()) == report
        assert seen[1][1] == ["requirements/ci.txt", "requirements/runtime.txt"]

    def test_new_fails(self, repo, monkeypatch, capsys):
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        head = _report(_dep("pillow", "13.0.0", PILLOW_OLD))
        self._fake_audit(monkeypatch, head, _report())
        assert pan.main(["--base", "abc", "requirements/ci.txt"]) == 1
        assert (
            "NEW VULNERABILITY: pillow 13.0.0: CVE-1 (fixed in: no fixed release yet)"
            in (capsys.readouterr().out)
        )

    def test_no_baseline_fails_on_any(self, repo, monkeypatch, capsys):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        head = _report(_dep("pillow", "13.0.0", ("CVE-9", [], ["14"])))
        self._fake_audit(monkeypatch, head, None)
        assert pan.main(["requirements/ci.txt"]) == 1
        out = capsys.readouterr().out
        assert "::error title=Vulnerability::pillow 13.0.0: CVE-9 (fixed in: 14)" in out

    def test_clean(self, repo, monkeypatch, capsys):
        seen = self._fake_audit(monkeypatch, _report(_dep("a", "1")), None)
        # An absolute path (as the pre-push hook passes) reads the same files.
        assert pan.main([str(repo / "requirements" / "ci.txt")]) == 0
        assert seen[0][1] == ["requirements/ci.txt", "requirements/runtime.txt"]
        assert "1 dependencies audited" in capsys.readouterr().out

    def test_audit_failure_exits_2(self, repo, monkeypatch, capsys):
        def boom(root, files):
            raise RuntimeError("ConnectionError")

        monkeypatch.setattr(pan, "audit", boom)
        assert pan.main(["requirements/ci.txt"]) == 2
        assert "ConnectionError" in capsys.readouterr().err


def test_git_show_reads_a_ref(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / "f.txt").write_text("hello\n")
    subprocess.run(["git", "add", "f.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "g.txt").write_text("in sub\n")
    subprocess.run(["git", "add", "sub/g.txt"], check=True)
    subprocess.run([*git, "commit", "-qm", "y"], check=True)
    read = pan._git_show("HEAD")
    assert read("f.txt") == "hello\n"
    # Relative to the current directory, not the repository root.
    monkeypatch.chdir(tmp_path / "sub")
    assert pan._git_show("HEAD")("g.txt") == "in sub\n"
    monkeypatch.chdir(tmp_path)
    assert read("missing.txt") is None
    assert pan._read_file("f.txt") == "hello\n"
    assert pan._read_file("missing.txt") is None
