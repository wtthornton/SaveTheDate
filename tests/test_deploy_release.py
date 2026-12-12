"""The release-tag deploy on it13 (TAP-12474) ships only what was approved, and fails safe.

`scripts/deploy_release.py` is the only thing that moves production now. These tests
run it against real git repositories with real SSH-signed tags: an `origin`, and a
clone standing in for it13's deploy directory. Signature verification is git's own.
Only Docker and `scripts/prod.sh` are faked, and the fake records what was asked of
them and where the checkout was at that moment. The fake Docker is also a registry:
it holds the images that were "pushed", each with a digest and the commit it was built
from, so pulling and pinning one (TAP-10322) runs the real code.

The checkout's own `deploy/install-timers.sh` (TAP-12499) runs for real, under a
temporary HOME with `systemctl` and `loginctl` faked on PATH, so "the installed copy"
in these tests is a real file the real installer wrote.

Nothing here starts Docker or touches the network.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from scripts.deploy_release import (
    COORDINATOR_PRINCIPAL,
    EXIT_DONE,
    EXIT_FAILED,
    EXIT_REFUSED,
    EXIT_REINSTALL_FAILED,
    EXIT_ROLLBACK_FAILED,
    PRE_PRODUCTION,
    REVISION_LABEL,
    RULES_LINE,
    Config,
    Deployer,
    run_command,
)

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ("bash", "deploy/install-timers.sh")
COMPOSE_FILE = "docker-compose.prod.yml"
REPOSITORY = "registry.test:5000/savethedate"
ROLLBACK = ("scripts/prod.sh", "compose", "up", "-d", "--no-deps", "db", "app")


def _digest(seed: str) -> str:
    return "sha256:" + (seed.encode().hex() * 64)[:64]


# What it13 was running before any test's release: Bill wrote this pin at setup.
FIRST_PIN = f"{REPOSITORY}:v0@{_digest('v0')}"


def _git(cwd: Path, *argv: str) -> str:
    result = subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def _keypair(directory: Path, name: str) -> Path:
    key = directory / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)],
        check=True,
    )
    return key


@dataclass
class FakeHost:
    """Docker and prod.sh. Records each call with the checkout's commit at the time.

    The installer is recorded too, and then really run, under `installer_env`. Each
    time it is asked for, whether the attempt file exists at that moment is kept.

    `images` is the registry: reference -> (digest, the commit it was built from).
    `pins` is what `image.env` held each time prod.sh was run, which is the image that
    call would have started.
    """

    checkout: Path
    installer_env: dict[str, str]
    attempt_file: Path
    failing: set[tuple[str, ...]] = field(default_factory=set)
    raising: set[tuple[str, ...]] = field(default_factory=set)
    calls: list[tuple[tuple[str, ...], str]] = field(default_factory=list)
    attempt_at_install: list[bool] = field(default_factory=list)
    images: dict[str, tuple[str, str]] = field(default_factory=dict)
    pins: list[tuple[tuple[str, ...], str]] = field(default_factory=list)

    def _docker(self, call: tuple[str, ...]) -> subprocess.CompletedProcess[str] | None:
        reference = call[-1]
        if call[:2] == ("docker", "pull"):
            known = reference in self.images
            return subprocess.CompletedProcess(call, 0 if known else 1, "", "" if known else "gone")
        if call[:3] == ("docker", "image", "inspect") and reference in self.images:
            digest, revision = self.images[reference]
            repository = reference.rpartition(":")[0]
            image = {
                # A second name for the same image, as a box that pulled it from two
                # places would report. Only the pinned repository's digest counts.
                "RepoDigests": [
                    f"elsewhere.test/copy@{_digest('other')}",
                    f"{repository}@{digest}",
                ],
                "Config": {"Labels": {REVISION_LABEL: revision}},
            }
            return subprocess.CompletedProcess(call, 0, json.dumps([image]), "")
        return None

    def note(self, *call: str) -> None:
        self.calls.append((call, _git(self.checkout, "rev-parse", "HEAD")))

    def run(self, argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        if argv[0] == "git":
            return run_command(argv, cwd)
        call = tuple(argv)
        self.note(*call)
        if call[0] == "scripts/prod.sh":
            self.pins.append((call, (self.checkout / "image.env").read_text()))
        if call == INSTALLER:
            self.attempt_at_install.append(self.attempt_file.exists())
        if call in self.raising:
            # What run_command raises when the program cannot be started at all.
            raise FileNotFoundError(2, "No such file or directory", call[0])
        failed = any(call[: len(prefix)] == prefix for prefix in self.failing)
        answer = None if failed else self._docker(call)
        if answer is not None:
            return answer
        if call == INSTALLER and not failed:
            return subprocess.run(
                call, cwd=cwd, env=self.installer_env, capture_output=True, text=True, check=False
            )
        return subprocess.CompletedProcess(call, 1 if failed else 0, "", "boom" if failed else "")

    def asked(self, *prefix: str) -> list[str]:
        """The checkout commit at each call that starts with `prefix`."""
        return [head for call, head in self.calls if call[: len(prefix)] == prefix]


class World:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.origin = tmp / "origin.git"
        self.dev = tmp / "dev"
        self.checkout = tmp / "it13-checkout"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.dev)], check=True)
        # The real installer and units, so the checkout can reinstall from itself.
        shutil.copytree(ROOT / "deploy", self.dev / "deploy")
        (self.dev / "scripts").mkdir()
        # The real compose file: the deploy reads the live commit's copy to see that
        # it runs the pinned image, which is what makes `image.env` a way back.
        shutil.copy(ROOT / COMPOSE_FILE, self.dev / COMPOSE_FILE)
        _git(self.dev, "add", "deploy", COMPOSE_FILE)
        self.commit("first", deploy_script="# deploy_release.py as of the first commit\n")
        _git(self.dev, "push", "-q", "origin", "main")
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.checkout)], check=True)
        # Untracked, as on it13 where it is gitignored: it never makes the checkout dirty.
        (self.checkout / "image.env").write_text(f"SAVETHEDATE_IMAGE={FIRST_PIN}\n")

        self.bill = _keypair(tmp, "bill")
        self.stranger = _keypair(tmp, "stranger")
        self.coordinator = _keypair(tmp, "coordinator")
        # Trusted by the file, and nobody who approves releases.
        self.bot = _keypair(tmp, "bot")
        self.allowed_signers = tmp / "allowed_signers"
        self.allowed_signers.write_text(
            "".join(
                f'{principal} namespaces="git" {key.with_suffix(".pub").read_text().strip()}\n'
                for principal, key in (
                    ("bill@example.com", self.bill),
                    (COORDINATOR_PRINCIPAL, self.coordinator),
                    ("bot@example.com", self.bot),
                )
            )
        )

        self.config = Config(
            checkout=self.checkout,
            allowed_signers=self.allowed_signers,
            state_dir=tmp / "state",
            # Said here, so these tests hold after go-live flips the committed constant.
            pre_production=True,
            owner_principal="bill@example.com",
        )
        self.home = tmp / "home"
        self.home.mkdir()
        # The directory the installed units run from; the installer looks for it.
        (self.home / "srv" / "savethedate").mkdir(parents=True)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        self.systemctl_calls = tmp / "systemctl-calls"
        self.linger("yes")
        self._fake("systemctl", f'echo "$*" >> {self.systemctl_calls}')
        installer_env = {
            **os.environ,
            "HOME": str(self.home),
            "USER": "wtthornton",
            "PATH": f"{self.bin}:{os.environ['PATH']}",
        }
        self.host = FakeHost(self.checkout, installer_env, self.config.attempt_file)
        self.healthy = True
        self.log: list[str] = []

    def _fake(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\nexit 0\n")
        path.chmod(0o755)

    def linger(self, answer: str) -> None:
        """What `loginctl show-user -p Linger` says. The installer refuses on "no"."""
        self._fake("loginctl", f"echo {answer}")

    def commit(
        self,
        message: str,
        deploy_script: str | None = None,
        compose: str | None = None,
        rules: str = f"{RULES_LINE}\n",
    ) -> str:
        """`rules` ends a new `deploy_script`: the line that says it knows the signer rules."""
        (self.dev / "file.txt").write_text(message)
        _git(self.dev, "add", "file.txt")
        if compose is not None:
            (self.dev / COMPOSE_FILE).write_text(compose)
            _git(self.dev, "add", COMPOSE_FILE)
        if deploy_script is not None:
            (self.dev / "scripts" / "deploy_release.py").write_text(deploy_script + rules)
            _git(self.dev, "add", "scripts/deploy_release.py")
        _git(self.dev, "commit", "-q", "-m", message)
        return _git(self.dev, "rev-parse", "HEAD")

    @property
    def installed_script(self) -> Path:
        return self.home / ".local" / "libexec" / "savethedate" / "deploy_release.py"

    def deploy_script_at(self, revision: str) -> bytes:
        return subprocess.run(
            ["git", "show", f"{revision}:scripts/deploy_release.py"],
            cwd=self.dev,
            capture_output=True,
            check=True,
        ).stdout

    def installer_ran_after(self, *prefix: str) -> bool:
        """The installer ran, and only after the last call starting with `prefix`."""
        names = [call for call, _ in self.host.calls]
        matching = [i for i, call in enumerate(names) if call[: len(prefix)] == prefix]
        return bool(matching) and INSTALLER in names[matching[-1] :]

    def push_main(self) -> None:
        _git(self.dev, "push", "-q", "origin", "main")

    def push_image(self, name: str, built_from: str | None = None) -> str:
        """What `scripts/build-image.sh` leaves in the registry. Returns the pin."""
        revision = built_from or _git(self.dev, "rev-parse", f"{name}^{{commit}}")
        reference = f"{REPOSITORY}:{name}"
        self.host.images[reference] = (_digest(name), revision)
        return f"{reference}@{_digest(name)}"

    def pin(self) -> str:
        """The image `image.env` names now, which is what Compose would run."""
        return (self.checkout / "image.env").read_text().strip().partition("=")[2]

    def tag(
        self,
        name: str,
        key: Path | None = None,
        commit: str = "HEAD",
        image: bool = True,
        message: str | None = None,
    ) -> None:
        if key is None:
            _git(self.dev, "tag", "-a", name, "-m", message or name, commit)
        else:
            _git(
                self.dev,
                "-c",
                "gpg.format=ssh",
                "-c",
                f"user.signingkey={key}",
                "tag",
                "-s",
                name,
                "-m",
                message or name,
                commit,
            )
        _git(self.dev, "push", "-q", "origin", name)
        if image:
            self.push_image(name)

    def deploy(self) -> int:
        deployer = Deployer(
            self.config, run=self.host.run, healthy=self._health_check, log=self.log.append
        )
        return deployer.run()

    def _health_check(self) -> bool:
        self.host.note("health")  # recorded in order, so a test can say what came after
        return self.healthy

    def head(self) -> str:
        return _git(self.checkout, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    # Keep the developer's own git config (signing defaults, hooks) out of it.
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return World(tmp_path)


# -- What ships ---------------------------------------------------------------


def test_a_tag_bill_signed_on_main_is_deployed_from_the_tag(world: World) -> None:
    """The happy path, in the order that keeps a way back.

    The tag's image is pulled BEFORE the checkout moves, so a missing image costs
    nothing. The deploy then runs with the checkout at the tag, so it is the tag's own
    prod.sh that runs, and `image.env` already pins the tag's image by digest when it
    does. Nothing is built: Docker is asked to pull and to inspect, and nothing else.
    """
    before = world.head()
    tagged = world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)

    assert world.deploy() == EXIT_DONE

    assert world.head() == tagged
    assert world.host.asked("docker", "pull", "--quiet", f"{REPOSITORY}:v1") == [before]
    assert world.host.asked("scripts/prod.sh", "deploy") == [tagged]
    pin = f"{REPOSITORY}:v1@{_digest('v1')}"
    assert world.host.pins == [(("scripts/prod.sh", "deploy"), f"SAVETHEDATE_IMAGE={pin}\n")]
    assert {call[:2] for call, _ in world.host.calls if call[0] == "docker"} == {
        ("docker", "pull"),
        ("docker", "image"),
    }
    assert not world.config.attempt_file.exists()


def test_a_tick_with_nothing_new_changes_nothing(world: World) -> None:
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    assert world.deploy() == EXIT_DONE
    world.host.calls.clear()

    assert world.deploy() == EXIT_DONE
    assert world.host.calls == []


def test_no_tag_at_all_changes_nothing(world: World) -> None:
    before = world.head()
    assert world.deploy() == EXIT_DONE
    assert world.head() == before
    assert world.host.calls == []


def test_an_older_tag_never_replaces_a_newer_live_one(world: World) -> None:
    """A tag numbered below what is live is not a release, it is a downgrade."""
    first = world.commit("one")
    world.commit("two")
    world.push_main()
    world.tag("v2", world.bill)
    assert world.deploy() == EXIT_DONE
    live = world.head()
    world.host.calls.clear()

    world.tag("v1", world.bill, commit=first)
    assert world.deploy() == EXIT_DONE
    assert world.head() == live
    assert world.host.calls == []


# -- What is refused ------------------------------------------------------------


@pytest.mark.parametrize("signer", ["unsigned", "stranger"])
def test_a_tag_bill_did_not_sign_is_refused_and_nothing_moves(world: World, signer: str) -> None:
    """The signature IS the production approval.

    An unsigned annotated tag, and a tag signed by a key that is not in
    `allowed_signers`, both leave the checkout where it was and never reach Docker.
    """
    before = world.head()
    world.commit("unapproved")
    world.push_main()
    world.tag("v1", None if signer == "unsigned" else world.stranger)

    assert world.deploy() == EXIT_REFUSED
    assert world.head() == before
    assert world.host.calls == []


def test_an_unsigned_tag_cannot_stand_in_front_of_a_signed_one(world: World) -> None:
    """Anyone who can push can push `v99`. It is skipped, not obeyed and not blocking."""
    approved = world.commit("approved")
    world.push_main()
    world.tag("v2", world.bill)
    world.commit("pushed by someone else")
    world.push_main()
    world.tag("v99")

    assert world.deploy() == EXIT_DONE
    assert world.head() == approved
    assert any(line.startswith("Ignoring v99") for line in world.log)


def test_a_signed_tag_on_a_commit_not_on_main_is_refused(world: World) -> None:
    """Only merged code ships, even when Bill signed it."""
    before = world.head()
    world.commit("never merged")
    world.tag("v1", world.bill)  # the tag is pushed; main is not

    assert world.deploy() == EXIT_REFUSED
    assert world.head() == before
    assert world.host.calls == []


def test_a_dirty_checkout_is_refused(world: World) -> None:
    """A hand edit on it13 would otherwise be carried into, or lost by, the move."""
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    (world.checkout / "file.txt").write_text("edited by hand on it13")

    assert world.deploy() == EXIT_REFUSED
    assert world.host.calls == []


def test_without_allowed_signers_nothing_is_deployed(world: World) -> None:
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    world.allowed_signers.unlink()

    assert world.deploy() == EXIT_REFUSED
    assert world.host.calls == []


# -- Who may approve (TAP-14862) --------------------------------------------------


def _live_and_next(world: World) -> tuple[str, str]:
    """v1, signed by the owner, goes live; a newer commit is merged. Both commits."""
    live = world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    assert world.deploy() == EXIT_DONE
    newer = world.commit("release two")
    world.push_main()
    world.host.calls.clear()
    return live, newer


def _decision(commit: str, **changed: str | None) -> str:
    """A coordinator's tag message. `None` leaves a line out."""
    lines: dict[str, str | None] = {
        "Approved-via": "coordinator (pre-production)",
        "Decided-by": "watchdog",
        "Evidence-full-check": "gate log",
        "Evidence-review": "review verdict",
        "Decided-commit": commit,
        "Rollback": "v1",
    }
    lines.update({name.replace("_", "-"): value for name, value in changed.items()})
    body = "\n".join(f"{name}: {value}" for name, value in lines.items() if value is not None)
    return f"v2: a release\n\n{body}"


def _assert_refused(world: World, tag: str, why: str) -> None:
    before = world.head()
    assert world.deploy() == EXIT_REFUSED
    assert world.head() == before
    assert world.host.calls == []
    ignored = next(line for line in world.log if line.startswith(f"Ignoring {tag}:"))
    assert why in ignored


def test_a_coordinator_release_with_everything_in_order_is_deployed(world: World) -> None:
    _, newer = _live_and_next(world)
    world.tag("v2", world.coordinator, message=_decision(newer))

    assert world.deploy() == EXIT_DONE
    assert world.head() == newer


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"Approved_via": None}, "`Approved-via:`"),
        ({"Decided_by": ""}, "`Decided-by:`"),
        ({"Evidence_full_check": None}, "`Evidence-full-check:`"),
        ({"Evidence_review": "one\nEvidence-review: two"}, "`Evidence-review:`"),
        ({"Decided_commit": None}, "`Decided-commit:`"),
        ({"Decided_commit": "0" * 40}, "is not the tagged commit"),
        ({"Rollback": None}, "`Rollback:`"),
        ({"Rollback": "v0"}, "is not the live release tag, v1"),
    ],
    ids=[
        "no-approved-via",
        "empty-decided-by",
        "no-full-check",
        "two-reviews",
        "no-decided-commit",
        "another-commit",
        "no-rollback",
        "another-rollback",
    ],
)
def test_a_coordinator_release_with_a_broken_decision_is_refused(
    world: World, changed: dict[str, str | None], why: str
) -> None:
    _, newer = _live_and_next(world)
    world.tag("v2", world.coordinator, message=_decision(newer, **changed))

    _assert_refused(world, "v2", why)


@pytest.mark.parametrize("target", ["the-live-commit", "behind-the-live-commit"])
def test_a_coordinator_release_must_move_production_forward(world: World, target: str) -> None:
    behind = _git(world.dev, "rev-parse", "HEAD")
    live, _ = _live_and_next(world)
    commit = live if target == "the-live-commit" else behind
    world.tag("v2", world.coordinator, commit=commit, message=_decision(commit))

    _assert_refused(world, "v2", "not ahead of the live one")


def test_the_first_release_cannot_be_the_coordinators(world: World) -> None:
    commit = world.commit("release one")
    world.push_main()
    world.tag("v2", world.coordinator, message=_decision(commit))

    _assert_refused(world, "v2", "the first release is the owner's")


def test_after_go_live_the_coordinator_is_refused_whatever_its_message_says(
    world: World,
) -> None:
    """A line in the message that looks like git's own verdict does not make it Bill's."""
    _, newer = _live_and_next(world)
    forged = 'Good "git" signature for bill@example.com with ED25519 key SHA256:forged'
    world.tag("v2", world.coordinator, message=f"{_decision(newer)}\n{forged}")
    world.config = replace(world.config, pre_production=False)

    _assert_refused(world, "v2", "stopped counting at go-live")


def test_lines_added_below_the_signature_are_not_part_of_the_decision(world: World) -> None:
    _, newer = _live_and_next(world)
    world.tag("v2", world.coordinator, message=_decision(newer, Rollback=None))
    raw = _git(world.dev, "cat-file", "tag", "v2")
    padded = world.tmp / "padded-tag"
    padded.write_text(f"{raw}\nRollback: v1\n")
    padded_object = _git(world.dev, "hash-object", "-t", "tag", "-w", str(padded))
    _git(world.dev, "update-ref", "refs/tags/v2", padded_object)
    _git(world.dev, "push", "-q", "--force", "origin", "v2")

    _assert_refused(world, "v2", "`Rollback:`")


@pytest.mark.parametrize(
    ("signer", "message", "why"),
    [
        ("bill", "v2\n\nApproved-via: coordinator", "signed with the owner's key"),
        ("bot", "v2", "bot@example.com, who does not approve releases"),
    ],
    ids=["owner-key-coordinator-claim", "unknown-principal"],
)
def test_a_signature_that_does_not_fit_its_signer_is_refused(
    world: World, signer: str, message: str, why: str
) -> None:
    _live_and_next(world)
    world.tag("v2", world.bill if signer == "bill" else world.bot, message=message)

    _assert_refused(world, "v2", why)


@pytest.mark.parametrize("principals", [COORDINATOR_PRINCIPAL, f"x@y,{COORDINATOR_PRINCIPAL}"])
@pytest.mark.parametrize(
    "rules", ["", f"# {RULES_LINE}\n"], ids=["no-line", "line-only-in-a-comment"]
)
def test_a_release_that_would_install_a_ruleless_copy_is_refused_while_coordinator_listed(
    world: World, principals: str, rules: str
) -> None:
    _live_and_next(world)
    listed = world.allowed_signers.read_text()
    world.allowed_signers.write_text(listed.replace(COORDINATOR_PRINCIPAL, principals))
    world.commit("an older copy", deploy_script="# no signer rules\n", rules=rules)
    world.push_main()
    world.tag("v2", world.bill)

    _assert_tick_refused_for_a_ruleless_copy(world, "v2")


def _assert_tick_refused_for_a_ruleless_copy(world: World, tag: str) -> None:
    before = world.head()
    assert world.deploy() == EXIT_REFUSED
    assert world.head() == before
    assert world.host.calls == []
    refused = next(line for line in world.log if line.startswith("REFUSED:"))
    assert f"{tag} is approved" in refused
    assert "with no rules" in refused


@pytest.mark.parametrize("failed_before", [False, True], ids=["new", "in-failed-tags"])
def test_a_ruleless_approval_does_not_let_an_older_one_ship_in_its_place(
    world: World, failed_before: bool
) -> None:
    _live_and_next(world)
    world.tag("v2", world.bill)
    world.commit("an older copy", deploy_script="# no signer rules\n", rules="")
    world.push_main()
    world.tag("v3", world.bill)
    if failed_before:
        world.config.state_dir.mkdir(parents=True, exist_ok=True)
        world.config.failed_tags_file.write_text("v3\n")

    _assert_tick_refused_for_a_ruleless_copy(world, "v3")


def test_without_the_coordinator_listed_an_older_copy_still_deploys(world: World) -> None:
    _live_and_next(world)
    lines = world.allowed_signers.read_text().splitlines(keepends=True)
    world.allowed_signers.write_text(
        "".join(line for line in lines if not line.startswith(COORDINATOR_PRINCIPAL))
    )
    older = world.commit("an older copy", deploy_script="# no signer rules\n", rules="")
    world.push_main()
    world.tag("v2", world.bill)

    assert world.deploy() == EXIT_DONE
    assert world.head() == older


def test_the_committed_deploy_script_carries_the_line_it_asks_of_releases() -> None:
    assert RULES_LINE in (ROOT / "scripts" / "deploy_release.py").read_text().split("\n")


def test_an_old_signed_tag_pushed_again_under_a_higher_number_is_refused(world: World) -> None:
    """The signature is good and the commit is on main. The name signed is still v1."""
    _live_and_next(world)
    world.tag("v2", world.bill)
    assert world.deploy() == EXIT_DONE
    world.host.calls.clear()
    _git(world.dev, "push", "-q", "origin", "refs/tags/v1:refs/tags/v99")
    world.push_image("v99", built_from=_git(world.dev, "rev-parse", "v1^{commit}"))

    _assert_refused(world, "v99", "under another name")


def test_a_tag_message_that_is_not_text_cannot_stop_the_next_release(world: World) -> None:
    approved = world.commit("approved")
    world.push_main()
    world.tag("v1", world.bill)
    message = world.tmp / "not-utf8"
    message.write_bytes(b"\xff\xfe\n")
    _git(world.dev, "tag", "-a", "v99", "-F", str(message))
    _git(world.dev, "push", "-q", "origin", "v99")

    assert world.deploy() == EXIT_DONE
    assert world.head() == approved


def test_production_reads_the_committed_go_live_switch() -> None:
    assert isinstance(PRE_PRODUCTION, bool)
    assert Config.from_environment().pre_production is PRE_PRODUCTION


# -- Which release is live (TAP-14866) --------------------------------------------


@pytest.mark.parametrize("junk", ["unsigned", "bot-signed", "old-object-pushed-again"])
def test_a_tag_on_the_live_commit_that_approves_nothing_does_not_block_the_next_release(
    world: World, monkeypatch: pytest.MonkeyPatch, junk: str
) -> None:
    """What is live is what `image.env` pins, not whichever tag describes the commit."""
    live, newer = _live_and_next(world)
    # Dated after v1, so that `git describe` on the live commit would name it.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2090-01-01T00:00:00Z")
    if junk == "old-object-pushed-again":
        _git(world.dev, "push", "-q", "origin", "refs/tags/v1:refs/tags/v99")
    else:
        world.tag("v99", world.bot if junk == "bot-signed" else None, commit=live)
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    world.tag("v2", world.bill)

    assert world.deploy() == EXIT_DONE
    assert world.head() == newer


def _live_v2_over_v1(world: World) -> str:
    """The owner signed v1, then v2 on a newer commit; v2 is live. Its commit."""
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    live = world.commit("release two")
    world.push_main()
    world.tag("v2", world.bill)
    assert world.deploy() == EXIT_DONE
    assert world.head() == live
    world.host.calls.clear()
    return live


def test_a_later_unsigned_tag_with_a_lower_number_is_not_the_live_release(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It must not lower the floor to let v1 ship, nor be named as a `Rollback`."""
    live = _live_v2_over_v1(world)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2090-01-01T00:00:00Z")
    world.tag("v0", commit=live)
    monkeypatch.delenv("GIT_COMMITTER_DATE")

    assert world.deploy() == EXIT_DONE
    assert world.head() == live
    assert world.host.calls == []

    newer = world.commit("release three")
    world.push_main()
    world.tag("v3", world.coordinator, message=_decision(newer, Rollback="v0"))
    _assert_refused(world, "v3", "is not the live release tag, v2")


@pytest.mark.parametrize("how", ["pushed-again-unsigned", "moved-to-another-commit"])
def test_a_live_tag_that_was_replaced_ships_nothing_older_and_the_owner_can_move_on(
    world: World, how: str
) -> None:
    live = _live_v2_over_v1(world)
    newer = world.commit("release three")
    world.push_main()
    if how == "pushed-again-unsigned":
        _git(world.dev, "tag", "-f", "-a", "v2", "-m", "v2", live)
        _git(world.dev, "push", "-q", "--force", "origin", "v2")
    else:
        _git(world.dev, "tag", "-d", "v2")
        _git(world.dev, "push", "-q", "origin", ":refs/tags/v2")
        world.tag("v2", world.bill, commit=newer)

    assert world.deploy() == EXIT_DONE
    assert world.head() == live
    assert world.host.calls == []

    world.tag("v3", world.coordinator, message=_decision(newer, Rollback="v2"))
    _assert_tick_refused_for_a_replaced_live_tag(world, "v3")

    world.tag("v4", world.bill)
    assert world.deploy() == EXIT_DONE
    assert world.head() == newer


def _assert_tick_refused_for_a_replaced_live_tag(world: World, tag: str) -> None:
    before, pin = world.head(), world.pin()
    assert world.deploy() == EXIT_REFUSED
    assert world.head() == before
    assert world.pin() == pin
    assert world.host.calls == []
    refused = next(line for line in world.log if line.startswith("REFUSED:"))
    assert f"{tag} is signed by the coordinator" in refused
    assert (
        "image.env pins v2, but tag v2 no longer passes the checks on the live commit; "
        "the owner's next release clears it"
    ) in refused


@pytest.mark.parametrize("failed_before", [False, True], ids=["new", "in-failed-tags"])
def test_a_replaced_live_tag_does_not_let_an_older_approval_ship_under_a_newer_one(
    world: World, failed_before: bool
) -> None:
    """The coordinator's v4 supersedes the owner's v3, whether or not v4 can ship."""
    live = _live_v2_over_v1(world)
    world.commit("release three")
    world.push_main()
    world.tag("v3", world.bill)
    newer = world.commit("release four")
    world.push_main()
    world.tag("v4", world.coordinator, message=_decision(newer, Rollback="v2"))
    _git(world.dev, "tag", "-f", "-a", "v2", "-m", "v2", live)
    _git(world.dev, "push", "-q", "--force", "origin", "v2")
    if failed_before:
        world.config.state_dir.mkdir(parents=True, exist_ok=True)
        world.config.failed_tags_file.write_text("v4\n")

    _assert_tick_refused_for_a_replaced_live_tag(world, "v4")


def test_a_pinned_tag_that_is_not_a_release_number_refuses_the_tick(world: World) -> None:
    _live_and_next(world)
    world.tag("v2", world.bill)
    before = world.head()
    (world.checkout / "image.env").write_text(
        f"SAVETHEDATE_IMAGE={REPOSITORY}:latest@{_digest('latest')}\n"
    )

    assert world.deploy() == EXIT_REFUSED
    assert world.head() == before
    assert world.host.calls == []
    refused = next(line for line in world.log if line.startswith("REFUSED:"))
    assert "pins latest, which is not a release tag" in refused


# -- What happens when it fails ---------------------------------------------------


def test_a_failed_deploy_rolls_back_and_the_tag_is_never_retried(world: World) -> None:
    """A failed migration or health check puts the previous app back and fails loudly.

    The checkout returns to the previous commit, `image.env` names the previous image
    again, and the previous app is started WITHOUT its dependencies, so migrate does
    not run against a schema the previous code may not know. The exit is a failure,
    so the systemd unit fails and `prod.sh status` shows it.
    """
    before = world.head()
    world.commit("broken release")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.failing.add(("scripts/prod.sh", "deploy"))

    assert world.deploy() == EXIT_FAILED

    assert world.head() == before
    assert world.host.asked(*ROLLBACK) == [before]
    # The previous app is started from the previous pin, not the failed release's.
    assert world.host.pins[-1] == (ROLLBACK, f"SAVETHEDATE_IMAGE={FIRST_PIN}\n")
    assert world.pin() == FIRST_PIN
    assert any("FAILED" in line for line in world.log)

    world.host.calls.clear()
    assert world.deploy() == EXIT_DONE
    assert world.host.calls == []
    assert world.head() == before


def test_a_fixed_release_after_a_failed_one_deploys(world: World) -> None:
    world.commit("broken release")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.failing.add(("scripts/prod.sh", "deploy"))
    assert world.deploy() == EXIT_FAILED

    world.host.failing.clear()
    fixed = world.commit("fixed release")
    world.push_main()
    world.tag("v2", world.bill)
    assert world.deploy() == EXIT_DONE
    assert world.head() == fixed


def test_a_rollback_that_does_not_come_back_healthy_says_production_may_be_down(
    world: World,
) -> None:
    world.commit("broken release")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.failing.add(("scripts/prod.sh", "deploy"))
    world.healthy = False

    assert world.deploy() == EXIT_ROLLBACK_FAILED
    assert any("PRODUCTION MAY BE DOWN" in line for line in world.log)
    # Kept, so the next tick tries the rollback again rather than reading v1 as live.
    assert world.config.attempt_file.exists()


def test_a_tag_that_cannot_be_checked_out_is_a_failure_not_a_crash(world: World) -> None:
    """Git refuses to overwrite an untracked file. That must roll back, not traceback.

    A traceback would leave the attempt file behind and blame the next tick.
    """
    before = world.head()
    (world.dev / "new.txt").write_text("tracked in v1")
    _git(world.dev, "add", "new.txt")
    world.commit("adds new.txt")
    world.push_main()
    world.tag("v1", world.bill)
    (world.checkout / "new.txt").write_text("untracked on it13")

    assert world.deploy() == EXIT_FAILED
    assert world.head() == before
    assert world.host.asked("scripts/prod.sh", "deploy") == []
    assert world.pin() == FIRST_PIN
    assert not world.config.attempt_file.exists()


def test_an_unreadable_attempt_file_stops_everything_loudly(world: World) -> None:
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    world.config.state_dir.mkdir()
    world.config.attempt_file.write_text("")

    assert world.deploy() == EXIT_ROLLBACK_FAILED
    assert any(line.startswith("STUCK") for line in world.log)
    assert world.host.calls == []


def test_a_deploy_killed_halfway_is_rolled_back_by_the_next_tick(world: World) -> None:
    """The checkout already sits at the tag, so it would otherwise read as live."""
    before = world.head()
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    world.config.state_dir.mkdir()
    world.config.attempt_file.write_text(f"v1 {before} {FIRST_PIN}\n")
    _git(world.checkout, "fetch", "-q", "--tags", "origin")
    _git(world.checkout, "checkout", "-q", "--detach", "v1")
    (world.checkout / "image.env").write_text(f"SAVETHEDATE_IMAGE={world.push_image('v1')}\n")

    assert world.deploy() == EXIT_FAILED

    assert world.head() == before
    assert world.pin() == FIRST_PIN
    assert world.host.asked("scripts/prod.sh", "deploy") == []
    assert world.host.asked(*INSTALLER) == [before]
    assert world.installed_script.read_bytes() == world.deploy_script_at(before)
    assert not world.config.attempt_file.exists()
    assert world.deploy() == EXIT_DONE  # v1 is recorded as failed
    assert world.head() == before


# -- The image is pulled and pinned, never built (TAP-10322) -------------------------


def test_a_tag_whose_image_is_not_pushed_yet_waits_and_is_not_burned(world: World) -> None:
    """The tag can reach it13 before the image does. That must cost nothing.

    Refused before anything moved, and NOT recorded as failed: a failed tag is never
    retried, and this one has not been tried. The next tick, with the image there,
    ships it.
    """
    before = world.head()
    tagged = world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill, image=False)

    assert world.deploy() == EXIT_REFUSED

    assert world.head() == before
    assert world.pin() == FIRST_PIN
    assert world.host.asked("scripts/prod.sh") == []
    assert not world.config.attempt_file.exists()
    assert not world.config.failed_tags_file.exists()
    assert any("scripts/build-image.sh" in line for line in world.log)

    world.push_image("v1")
    assert world.deploy() == EXIT_DONE
    assert world.head() == tagged


def test_an_image_built_from_another_commit_is_not_what_bill_signed(world: World) -> None:
    """The signature approves a commit. The image has to be that commit.

    `v1` pushed from the wrong checkout, or from before the last merge, would
    otherwise ship under a tag that approves something else.
    """
    before = world.head()
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill, image=False)
    world.push_image("v1", built_from=before)

    assert world.deploy() == EXIT_REFUSED

    assert world.head() == before
    assert world.pin() == FIRST_PIN
    assert world.host.asked("scripts/prod.sh") == []
    assert any(f"was built from {before}" in line for line in world.log)


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "",
        f"SAVETHEDATE_IMAGE={REPOSITORY}:v0\n",
        f"SAVETHEDATE_IMAGE={REPOSITORY}@{_digest('v0')}\n",
        "SAVETHEDATE_IMAGE=savethedate-prod:latest\n",
        f"SAVETHEDATE_IMAGE={FIRST_PIN}\nexport SAVETHEDATE_IMAGE={REPOSITORY}:v0\n",
        f"SAVETHEDATE_IMAGE={FIRST_PIN}\nPOSTGRES_PASSWORD=something-else\n",
        f"SAVETHEDATE_IMAGE={FIRST_PIN}\nSAVETHEDATE_IMAGE={FIRST_PIN}\n",
    ],
    ids=[
        "missing",
        "empty",
        "tag-only",
        "digest-only",
        "the-old-local-tag",
        "a-pin-then-an-export",
        "a-pin-and-another-variable",
        "the-pin-twice",
    ],
)
def test_without_a_pinned_image_to_go_back_to_nothing_moves(
    world: World, contents: str | None
) -> None:
    """`image.env` is the way back and names where to pull from. No pin, no deploy."""
    before = world.head()
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    image_file = world.checkout / "image.env"
    if contents is None:
        image_file.unlink()
    else:
        image_file.write_text(contents)

    assert world.deploy() == EXIT_REFUSED

    assert world.head() == before
    assert world.host.calls == []
    assert not world.config.attempt_file.exists()


def test_each_release_is_pulled_from_the_repository_the_live_pin_names(world: World) -> None:
    """The repository is written down once, in the pin, and every release follows it."""
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    assert world.deploy() == EXIT_DONE
    world.commit("release two")
    world.push_main()
    world.tag("v2", world.bill)

    assert world.deploy() == EXIT_DONE

    assert world.pin() == f"{REPOSITORY}:v2@{_digest('v2')}"
    assert len(world.host.asked("docker", "pull", "--quiet", f"{REPOSITORY}:v2")) == 1


BUILDS_ITS_OWN_IMAGE = """\
name: savethedate-prod
services:
  app:
    build:
      context: .
    image: savethedate-prod:latest
"""


@pytest.mark.parametrize(
    "live_compose",
    [
        BUILDS_ITS_OWN_IMAGE,
        # Reads the pin but can still build: `up` would build what it cannot pull.
        BUILDS_ITS_OWN_IMAGE.replace("savethedate-prod:latest", "${SAVETHEDATE_IMAGE:?unset}"),
        None,
    ],
    ids=["builds-and-ignores-the-pin", "reads-the-pin-but-can-build", "no-compose-file"],
)
def test_a_live_commit_that_cannot_be_rolled_back_to_by_pin_is_not_deployed_over(
    world: World, live_compose: str | None
) -> None:
    """A rollback puts the previous pin back in `image.env`. That only works if the
    previous commit's compose file runs what `image.env` names.

    A commit from before TAP-10322 builds its own `savethedate-prod:latest` and never
    reads the pin. Rolling back to it would start whatever that local tag last
    pointed at, or rebuild it, and report the previous app as back. So it is refused
    before anything moves, with the one-time move named as the fix. The tag is not
    burned: it deploys once production runs from a pinned commit.
    """
    if live_compose is None:
        _git(world.dev, "rm", "-q", COMPOSE_FILE)
        world.commit("live, with no production compose file")
    else:
        world.commit("live, from before images were pinned", compose=live_compose)
    world.push_main()
    _git(world.checkout, "pull", "-q", "--ff-only")
    before = world.head()
    world.commit("release one", compose=(ROOT / COMPOSE_FILE).read_text())
    world.push_main()
    world.tag("v1", world.bill)

    assert world.deploy() == EXIT_REFUSED

    assert world.head() == before
    assert world.pin() == FIRST_PIN
    assert world.host.calls == []
    assert not world.config.attempt_file.exists()
    assert not world.config.failed_tags_file.exists()
    refusal = next(line for line in world.log if line.startswith("REFUSED"))
    assert "docs/RUNBOOK.md" in refusal
    assert "Moving production out of" in refusal


OLD_ATTEMPTS = pytest.mark.parametrize(
    "record",
    ["v1 {commit} 1\n", "v1 {commit} 0\n", "v1 {commit}\n"],
    ids=["had-an-image", "had-no-image", "two-fields"],
)


@OLD_ATTEMPTS
def test_an_attempt_left_by_the_deployer_from_before_the_move_does_not_block_deploys(
    world: World, record: str
) -> None:
    """The old deployer wrote `tag commit 0|1`, about a deploy in the OLD checkout.

    It names no pin, so there is nothing in it this deployer could roll back to, and
    nothing in this directory that it describes. Production was put here by hand, at
    the move. If the app is serving the pinned image, the record is stale: it is
    cleared, said out loud, and the tick carries on to the next signed tag. The old
    tag is not marked failed; nothing is known against it.
    """
    before = world.head()
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    world.config.state_dir.mkdir()
    world.config.attempt_file.write_text(record.format(commit=before))

    assert world.deploy() == EXIT_DONE

    assert any("from before production was moved" in line for line in world.log)
    assert world.head() == _git(world.dev, "rev-parse", "v1^{commit}")
    assert not world.config.attempt_file.exists()
    assert not world.config.failed_tags_file.exists()


@OLD_ATTEMPTS
def test_an_old_attempt_is_kept_when_the_app_is_not_serving(world: World, record: str) -> None:
    """Then a deploy may really be half finished, and a person has to look."""
    before = world.head()
    world.healthy = False
    world.config.state_dir.mkdir()
    world.config.attempt_file.write_text(record.format(commit=before))

    assert world.deploy() == EXIT_ROLLBACK_FAILED

    assert any(line.startswith("STUCK") for line in world.log)
    assert world.config.attempt_file.exists()
    assert world.head() == before
    assert world.pin() == FIRST_PIN


def test_an_old_attempt_is_kept_when_there_is_no_pin_to_be_serving(world: World) -> None:
    before = world.head()
    (world.checkout / "image.env").unlink()
    world.config.state_dir.mkdir()
    world.config.attempt_file.write_text(f"v1 {before} 1\n")

    assert world.deploy() == EXIT_ROLLBACK_FAILED

    assert any(line.startswith("STUCK") for line in world.log)
    assert world.config.attempt_file.exists()


@pytest.mark.parametrize("attempt", [False, True], ids=["idle", "mid-deploy"])
def test_a_deploy_directory_that_is_not_there_is_a_refusal_not_a_crash(
    world: World, attempt: bool
) -> None:
    """Before the move `~/srv/savethedate` does not exist. Nothing was changed, so it
    is exit 2 with the reason, not a traceback from the first git command."""
    world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    if attempt:
        world.config.state_dir.mkdir()
        world.config.attempt_file.write_text(f"v1 {world.head()} {FIRST_PIN}\n")
    world.checkout.rename(world.tmp / "moved-away")

    assert world.deploy() == EXIT_REFUSED

    refusal = next(line for line in world.log if line.startswith("REFUSED"))
    assert str(world.checkout) in refusal
    assert "Moving production out of" in refusal
    assert world.host.calls == []
    assert world.config.attempt_file.exists() == attempt
    assert not world.config.failed_tags_file.exists()


# -- The installed copy follows the live tag (TAP-12499) ----------------------------


def test_a_successful_deploy_installs_the_deploy_script_and_units_from_the_live_tag(
    world: World,
) -> None:
    """Nobody reruns install-timers.sh by hand. The tag that just went live does it.

    It runs only after the tag's prod.sh deploy succeeded, with the checkout still at
    the tag. The tag's code never runs before the installed copy has taken the tag.
    """
    before = world.head()
    tagged = world.commit("release one", deploy_script="# deploy_release.py as of v1\n")
    world.push_main()
    world.tag("v1", world.bill)
    assert world.deploy_script_at("v1") != world.deploy_script_at(before)

    assert world.deploy() == EXIT_DONE

    assert world.installed_script.read_bytes() == world.deploy_script_at("v1")
    assert world.host.asked(*INSTALLER) == [tagged]
    assert world.installer_ran_after("scripts/prod.sh", "deploy")
    unit = "savethedate-deploy.service"
    installed_unit = world.home / ".config" / "systemd" / "user" / unit
    assert installed_unit.read_bytes() == (world.checkout / "deploy" / unit).read_bytes()
    assert "--user daemon-reload" in world.systemctl_calls.read_text().splitlines()


def test_a_rollback_reinstalls_from_the_commit_it_rolled_back_to(world: World) -> None:
    """The installed copy never runs ahead of, or lags behind, what is live.

    The copy starts out stale here, so only a reinstall at the rolled-back commit can
    make it match. The failed tag's own installer never runs.
    """
    before = world.head()
    world.installed_script.parent.mkdir(parents=True)
    world.installed_script.write_text("# a copy from some older commit\n")
    world.commit("broken release", deploy_script="# deploy_release.py as of v1\n")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.failing.add(("scripts/prod.sh", "deploy"))

    assert world.deploy() == EXIT_FAILED

    assert world.head() == before
    assert world.installed_script.read_bytes() == world.deploy_script_at(before)
    assert world.host.asked(*INSTALLER) == [before]
    assert world.installer_ran_after("scripts/prod.sh", "compose", "up")
    # Not before the previous app answers /health: the guests' site comes back first.
    assert world.installer_ran_after("health")


@pytest.mark.parametrize("path", ["deploy", "rollback"])
def test_the_attempt_is_settled_before_the_installer_runs(world: World, path: str) -> None:
    """An installer that hangs until TimeoutStartSec kills the unit cannot leave it.

    A surviving attempt would send every later tick through recover(): restart the
    previous app, reinstall, and never ship another release.
    """
    world.commit("release one", deploy_script="# deploy_release.py as of v1\n")
    world.push_main()
    world.tag("v1", world.bill)
    if path == "rollback":
        world.host.failing.add(("scripts/prod.sh", "deploy"))

    world.deploy()

    assert world.host.attempt_at_install == [False]


def test_an_installer_that_cannot_even_start_after_a_deploy_is_a_reinstall_failure(
    world: World,
) -> None:
    """`run_command` raises OSError when bash itself is missing. Reported, not a crash."""
    tagged = world.commit("release one")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.raising.add(INSTALLER)

    assert world.deploy() == EXIT_REINSTALL_FAILED

    assert world.head() == tagged
    assert not world.config.attempt_file.exists()
    failure = next(line for line in world.log if line.startswith("REINSTALL FAILED"))
    assert "No such file or directory" in failure

    world.host.calls.clear()
    assert world.deploy() == EXIT_DONE
    assert world.host.calls == []


def test_an_installer_that_cannot_even_start_after_a_rollback_does_not_wedge(
    world: World,
) -> None:
    """The rollback is reported as one, and the next tick is quiet, not another rollback."""
    before = world.head()
    world.commit("broken release")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.failing.add(("scripts/prod.sh", "deploy"))
    world.host.raising.add(INSTALLER)

    assert world.deploy() == EXIT_FAILED

    assert not world.config.attempt_file.exists()
    assert any(line.startswith("REINSTALL FAILED") for line in world.log)
    world.host.calls.clear()
    assert world.deploy() == EXIT_DONE
    assert world.host.calls == []
    assert world.head() == before


def test_a_tag_whose_deploy_script_does_not_compile_keeps_the_installed_one(
    world: World,
) -> None:
    """A signed tag with a syntax error in deploy_release.py must not become the verifier.

    Installed, it would fail at every tick from then on, and only a login would fix
    it. The installer refuses the swap, so the deploy reports exit 4 and the copy that
    works stays.
    """
    world.installed_script.parent.mkdir(parents=True)
    world.installed_script.write_text("# the copy installed before v1\n")
    tagged = world.commit("release one", deploy_script="def broken(:\n")
    world.push_main()
    world.tag("v1", world.bill)

    assert world.deploy() == EXIT_REINSTALL_FAILED

    assert world.head() == tagged
    assert world.installed_script.read_text() == "# the copy installed before v1\n"
    assert sorted(p.name for p in world.installed_script.parent.iterdir()) == ["deploy_release.py"]
    assert any("does not compile" in line for line in world.log)


def test_a_reinstall_that_fails_after_a_deploy_keeps_the_new_app_and_fails_loudly(
    world: World,
) -> None:
    """The release shipped. Only the installed copy is behind, and the log says so.

    No rollback: the app that just passed /health stays. The attempt file is cleared,
    because the deploy itself is settled; kept, the next tick would roll back a good
    release. The next tick finds the tag live and changes nothing, using whatever copy
    is installed.
    """
    world.installed_script.parent.mkdir(parents=True)
    world.installed_script.write_text("# the copy installed before v1\n")
    tagged = world.commit("release one", deploy_script="# deploy_release.py as of v1\n")
    world.push_main()
    world.tag("v1", world.bill)
    world.linger("no")  # the real installer refuses

    assert world.deploy() == EXIT_REINSTALL_FAILED

    assert world.head() == tagged
    assert world.pin() == f"{REPOSITORY}:v1@{_digest('v1')}"
    assert world.host.asked("scripts/prod.sh", "compose", "up", "-d", "--no-deps") == []
    assert not world.config.attempt_file.exists()
    assert not world.config.failed_tags_file.exists()
    assert world.installed_script.read_text() == "# the copy installed before v1\n"
    assert any(line.startswith("REINSTALL FAILED") for line in world.log)
    assert any("may be stale" in line for line in world.log)

    world.host.calls.clear()
    assert world.deploy() == EXIT_DONE
    assert world.host.calls == []
    assert world.head() == tagged


def test_a_reinstall_that_fails_after_a_rollback_still_reports_the_rollback(
    world: World,
) -> None:
    """The deploy failed and the previous app is back; that is the headline, exit 1.

    The attempt is still cleared. Kept, every tick would restart the previous app.
    """
    before = world.head()
    world.commit("broken release")
    world.push_main()
    world.tag("v1", world.bill)
    world.host.failing.update({("scripts/prod.sh", "deploy"), INSTALLER})

    assert world.deploy() == EXIT_FAILED

    assert world.head() == before
    assert not world.config.attempt_file.exists()
    assert any(line.startswith("REINSTALL FAILED") for line in world.log)


# -- The committed wiring ----------------------------------------------------------


def test_prod_sh_migrates_on_its_own_before_up() -> None:
    """`up` recreates every container before starting any, so it cannot be the gate.

    Reproduced with Compose v5.8.0: with `migrate` failing, `up -d` had already removed
    the running app and then never started the new one. Production went down on a
    failed migration. `run --rm migrate` touches no other container.
    """
    text = (ROOT / "scripts" / "prod.sh").read_text()
    body = text.split("deploy() {", 1)[1].split("\n}", 1)[0]
    steps = [line.strip() for line in body.splitlines() if line.strip().startswith(("dc ", "_"))]
    assert steps == ["_obtain_image", "dc run --rm migrate", "dc up -d", "_wait_healthy"]


def test_prod_sh_stops_before_up_when_the_migration_fails(tmp_path: Path) -> None:
    """The real prod.sh, with a fake `docker` that fails only the migration."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "prod.sh", tmp_path / "scripts" / "prod.sh")
    (tmp_path / ".env.prod").write_text("POSTGRES_PASSWORD=not-a-real-one\n")
    (tmp_path / "image.env").write_text(f"SAVETHEDATE_IMAGE={FIRST_PIN}\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker-calls"
    docker = bin_dir / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> {calls}\n'
        'case "$*" in *" run --rm migrate"*) exit 1 ;; esac\n'
        "exit 0\n"
    )
    docker.chmod(0o755)

    result = subprocess.run(
        ["bash", str(tmp_path / "scripts" / "prod.sh"), "deploy"],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    asked = [line.split(" -f ", 1)[1].split(" ", 1)[1] for line in calls.read_text().splitlines()]
    assert asked == ["pull migrate app", "run --rm migrate"]


def test_the_deploy_unit_runs_the_installed_copy_not_the_checkout() -> None:
    """The checkout is what the deploy moves. The code that decides must not move with it."""
    unit = (ROOT / "deploy" / "savethedate-deploy.service").read_text()
    assert "ExecStart=/usr/bin/python3 %h/.local/libexec/savethedate/deploy_release.py" in unit
    assert "code/SaveTheDate/scripts" not in unit

    installer = (ROOT / "deploy" / "install-timers.sh").read_text()
    assert (
        'install_atomically 755 "${ROOT}/scripts/deploy_release.py" '
        '"${LIBEXEC_DIR}/deploy_release.py"' in installer
    )
    for name in ("savethedate-deploy.service", "savethedate-deploy.timer"):
        assert f"  {name}\n" in installer


def test_the_deploy_script_needs_nothing_but_the_standard_library() -> None:
    """it13 runs it with /usr/bin/python3, outside the project's virtualenv."""
    source = (ROOT / "scripts" / "deploy_release.py").read_text()
    imports = {
        line.split()[1].split(".")[0]
        for line in source.splitlines()
        if line.startswith(("import ", "from "))
    }
    assert imports <= {
        "__future__",
        "collections",
        "dataclasses",
        "fcntl",
        "json",
        "os",
        "pathlib",
        "re",
        "subprocess",
        "sys",
        "time",
        "urllib",
    }
