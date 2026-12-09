"""The coordinator's key reaches it13's signer file only when every check holds. TAP-14868.

`deploy/trust-coordinator-key.sh` runs here for real, from a real git checkout in a
temporary HOME, with real ssh keys. A key in that file can approve a production
release, so each refusal is checked to have left the file as it was.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
OWNER = "tapp.thornton@gmail.com"
SCRIPT = "deploy/trust-coordinator-key.sh"
DEPLOY_SCRIPT = "scripts/deploy_release.py"
UNIT = "deploy/savethedate-deploy.service"
KEY_FILE = "deploy/coordinator_release_key.pub"
# The committed key, as docs/RUNBOOK.md gives it to compare against.
FINGERPRINT = "SHA256:8pgq9Qga8k/r96GHBJHPI9sKiWka7d+Y5rDcno/aFTU"


def _keypair(directory: Path, name: str) -> Path:
    key = directory / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)],
        check=True,
    )
    return key


def _public(key: Path) -> str:
    return " ".join(key.with_suffix(".pub").read_text().split()[:2])


class Box:
    """it13 with a release signed by the owner live and installed."""

    def __init__(self, tmp: Path) -> None:
        self.home = tmp / "home"
        self.checkout = self.home / "srv" / "savethedate"
        for path in (SCRIPT, DEPLOY_SCRIPT, UNIT, KEY_FILE):
            (self.checkout / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / path, self.checkout / path)
        self.owner = _keypair(tmp, "owner")
        self.other = _keypair(tmp, "other")
        self.owner_line = f'{OWNER} namespaces="git" {_public(self.owner)}'
        self.signers = self.home / ".config" / "savethedate" / "allowed_signers"
        self.signers.parent.mkdir(parents=True)
        self.signers.write_text(f"{self.owner_line}\n")
        self.state = self.home / ".local" / "state" / "savethedate" / "deploy"
        self.installed = self.home / ".local" / "libexec" / "savethedate" / "deploy_release.py"
        self.unit = self.home / ".config" / "systemd" / "user" / "savethedate-deploy.service"
        self.git("init", "-q")
        self.release("v1")

    def git(self, *argv: str) -> str:
        result = subprocess.run(
            ["git", *argv], cwd=self.checkout, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def tag(self, name: str, key: Path | None) -> None:
        if key is None:
            self.git("tag", "-a", name, "-m", name)
        else:
            signing = ("-c", "gpg.format=ssh", "-c", f"user.signingkey={key}")
            self.git(*signing, "tag", "-s", name, "-m", name)

    def install(self) -> None:
        """What deploy/install-timers.sh leaves behind: copies of the live commit's files."""
        for source, destination in ((DEPLOY_SCRIPT, self.installed), (UNIT, self.unit)):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(self.checkout / source, destination)

    def release(self, name: str) -> None:
        self.commit(name)
        self.tag(name, self.owner)
        self.install()

    def change_and_release(self, path: str, text: str) -> None:
        (self.checkout / path).write_text(text)
        self.release("v2")

    def trust(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.checkout / SCRIPT), *args],
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True,
            text=True,
            check=False,
        )

    def wanted_line(self) -> str:
        key = " ".join((ROOT / KEY_FILE).read_text().split()[:2])
        return f'savethedate-coordinator namespaces="git" {key}'

    def assert_refused(self, why: str) -> None:
        before = self.signers.read_bytes() if self.signers.exists() else None

        result = self.trust()

        assert result.returncode == 1, result.stdout + result.stderr
        assert "REFUSED" in result.stderr
        assert why in result.stderr
        assert (self.signers.read_bytes() if self.signers.exists() else None) == before
        assert not self.signers.with_name("allowed_signers.partial").exists()


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Box:
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return Box(tmp_path)


def test_it_adds_the_committed_key_after_the_owner_at_mode_600(box: Box) -> None:
    result = box.trust()

    assert result.returncode == 0, result.stderr
    assert box.signers.read_text() == f"{box.owner_line}\n{box.wanted_line()}\n"
    assert stat.S_IMODE(box.signers.stat().st_mode) == 0o600
    assert FINGERPRINT in result.stdout


def test_running_it_again_changes_nothing(box: Box) -> None:
    assert box.trust().returncode == 0
    before = box.signers.stat().st_mtime_ns

    again = box.trust()

    assert again.returncode == 0, again.stderr
    assert "unchanged" in again.stdout
    assert box.signers.stat().st_mtime_ns == before


def test_an_already_trusted_key_does_not_skip_the_other_checks(box: Box) -> None:
    assert box.trust().returncode == 0
    box.installed.write_text("# an older copy\n")

    box.assert_refused("is not v1's scripts/deploy_release.py")


def test_it_takes_no_arguments(box: Box) -> None:
    assert box.trust("--force").returncode == 2
    assert box.signers.read_text() == f"{box.owner_line}\n"


def test_a_running_deploy_is_refused(box: Box) -> None:
    box.state.mkdir(parents=True)
    # The same call scripts/deploy_release.py makes.
    with (box.state / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        box.assert_refused("a deploy is running")


def test_an_unsettled_deploy_is_refused(box: Box) -> None:
    box.state.mkdir(parents=True)
    (box.state / "attempt").write_text("v2 abc pin\n")

    box.assert_refused("not settled")


def test_a_dirty_checkout_is_refused(box: Box) -> None:
    (box.checkout / KEY_FILE).write_text(f"{_public(box.other)}\n")

    box.assert_refused("uncommitted changes")


@pytest.mark.parametrize(
    "extra",
    [
        "ops@example.com ssh-ed25519 AAAA",
        f"{OWNER},ops@example.com ssh-ed25519 AAAA",
        "savethedate-coordinator ssh-ed25519 AAAA",
    ],
    ids=["another-principal", "principal-list", "another-coordinator-line"],
)
def test_any_other_line_in_the_signers_file_is_refused(box: Box, extra: str) -> None:
    box.signers.write_text(f"{box.owner_line}\n{extra}\n")

    box.assert_refused("neither")


def test_a_signers_file_without_the_owner_is_refused(box: Box) -> None:
    box.signers.write_text(f"{box.wanted_line()}\n")

    box.assert_refused(f"no line for {OWNER}")


def test_a_missing_signers_file_is_refused(box: Box) -> None:
    box.signers.unlink()

    box.assert_refused("is missing")


@pytest.mark.parametrize("signer", [None, "other"], ids=["unsigned", "not-the-owner"])
def test_a_live_commit_without_the_owners_signature_is_refused(
    box: Box, signer: str | None
) -> None:
    box.commit("later")
    box.tag("v2", box.other if signer else None)

    box.assert_refused("no v<N> tag signed by")


def test_an_owner_tag_object_under_another_name_is_refused(box: Box) -> None:
    old = box.git("rev-parse", "refs/tags/v1")
    box.git("update-ref", "refs/tags/v9", old)
    box.git("update-ref", "-d", "refs/tags/v1")

    box.assert_refused("no v<N> tag signed by")


@pytest.mark.parametrize("which", ["installed", "unit"])
def test_an_installed_file_that_is_not_the_live_one_is_refused(box: Box, which: str) -> None:
    path: Path = box.installed if which == "installed" else box.unit
    path.write_text(path.read_text() + "# changed by hand\n")

    box.assert_refused(f"{path} is not v1's")


@pytest.mark.parametrize("line", ["PRE_PRODUCTION = True", "REFUSES_RULELESS_COPIES = True"])
def test_a_live_deploy_script_without_a_needed_line_is_refused(box: Box, line: str) -> None:
    text = (box.checkout / DEPLOY_SCRIPT).read_text()
    box.change_and_release(DEPLOY_SCRIPT, text.replace(f"\n{line}\n", f"\n# {line}\n"))

    box.assert_refused(f"does not have the line '{line}'")


@pytest.mark.parametrize(
    ("content", "why"),
    [
        ("{key}\n{key}\n", "is not one line"),
        ("{key}\n\n", "is not one line"),
        ('namespaces="git" {key}\n', "is not one line"),
        ("ssh-rsa AAAAB3NzaC1yc2E\n", "is not one line"),
        ("ssh-ed25519 AAAAtruncated\n", "ssh-keygen cannot read"),
        ("{owner}\n", f"already lists this key for {OWNER}"),
    ],
    ids=["two-keys", "extra-line", "options", "rsa", "truncated", "the-owners-key"],
)
def test_a_key_file_that_is_not_one_new_ed25519_key_is_refused(
    box: Box, content: str, why: str
) -> None:
    key = (ROOT / KEY_FILE).read_text().strip()
    box.change_and_release(KEY_FILE, content.format(key=key, owner=_public(box.owner)))

    box.assert_refused(why)
