"""Public-key backup age wrapper and its subprocess boundaries."""

import os
import shutil
import subprocess
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from services import backup_age

PUBLIC = "age1" + "q" * 58
SECRET = "AGE-SECRET-KEY-1" + "Q" * 58


def test_public_key_parser() -> None:
    assert backup_age.parse_recipients(f"{PUBLIC}, {PUBLIC}") == [PUBLIC]
    for invalid in ("", "--help", SECRET):
        with pytest.raises(backup_age.BackupAgeError):
            backup_age.parse_recipients(invalid)


def test_generate_key_reads_pair_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args == ["age-keygen", "-pq=false"]
        assert kwargs["check"]
        return subprocess.CompletedProcess(
            args, 0, f"# public key: {PUBLIC}\n{SECRET}\n"
        )

    monkeypatch.setattr(backup_age.subprocess, "run", run)
    assert backup_age.generate_key() == (PUBLIC, SECRET)
    with pytest.raises(backup_age.BackupAgeError):
        backup_age.decrypt(BytesIO(), BytesIO(), PUBLIC)


def test_subprocess_errors_hide_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(args: list[str], **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, args, stderr=SECRET)

    monkeypatch.setattr(backup_age.subprocess, "run", run)
    for operation in (
        lambda: backup_age.validate_recipients(PUBLIC),
        backup_age.generate_key,
    ):
        with pytest.raises(backup_age.BackupAgeError) as error:
            operation()
        assert SECRET not in str(error.value)


def test_encrypt_and_decrypt_process_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    input_file = tmp_path / "input"
    input_file.write_bytes(b"backup payload")
    target = BytesIO()

    def run(args: list[str], **kwargs: Any) -> None:
        assert SECRET not in " ".join(args)
        assert "env" not in kwargs
        assert kwargs["start_new_session"]
        if not isinstance(kwargs["stdin"], int):
            assert os.read(kwargs["stdin"].fileno(), 4096) == b"backup payload"
        if "--decrypt" in args:
            (fd,) = kwargs["pass_fds"]
            assert os.read(fd, 4096) == (SECRET + "\n").encode()
        else:
            assert f"--recipient={PUBLIC}" in args
            assert kwargs["pass_fds"] == ()

    monkeypatch.setattr(backup_age.subprocess, "run", run)
    assert backup_age.validate_recipients(PUBLIC) == [PUBLIC]
    with input_file.open("rb") as source:
        source.read(3)
        source.seek(0)
        backup_age.encrypt(source, target, [PUBLIC])
    with input_file.open("rb") as source:
        source.read(3)
        source.seek(0)
        backup_age.decrypt(source, target, "# exported by age-keygen\n" + SECRET)


@pytest.mark.skipif(
    not shutil.which("age") or not shutil.which("age-keygen"),
    reason="official age CLI not installed",
)
def test_real_age_round_trip(tmp_path: Path) -> None:
    public, secret = backup_age.generate_key()
    source, encrypted, clear = (
        tmp_path / name for name in ("source", "encrypted", "clear")
    )
    content = b"test backup" * 65536
    source.write_bytes(content)
    with source.open("rb") as src, encrypted.open("wb") as dst:
        assert src.read(12)
        src.seek(0)
        backup_age.encrypt(src, dst, [public])
    with encrypted.open("rb") as src, clear.open("wb") as dst:
        assert src.read(len(backup_age.AGE_MAGIC)) == backup_age.AGE_MAGIC
        src.seek(0)
        backup_age.decrypt(src, dst, secret)
    assert encrypted.read_bytes().startswith(backup_age.AGE_MAGIC)
    assert clear.read_bytes() == content
