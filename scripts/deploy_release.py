"""Deploy the newest release tag signed by a trusted key. TAP-12474.

    python3 ~/.local/libexec/savethedate/deploy_release.py

`savethedate-deploy.service` runs this on it13 every five minutes. Before it,
production changed only when someone logged in and ran `scripts/prod.sh deploy` by
hand. The approval is now a tag: a signed `v<N>`, pushed. That signature is the
production approval, and nothing else moves production.

Two principals in `allowed_signers` can approve (docs/RUNBOOK.md, "Deploying a
change"), and every other principal is refused:

- the owner, OWNER_PRINCIPAL. Refused if the message has an `Approved-via:` line
  naming the coordinator, which only the coordinator's own key may claim.
- the coordinator, COORDINATOR_PRINCIPAL, only while PRE_PRODUCTION is true. Its
  message needs exactly one filled line each of COORDINATOR_LINES. `Decided-commit`
  must be the tag's full commit sha, `Rollback` must be the live release tag, and the
  tag's commit must be a strict descendant of the live one. So the first release,
  with nothing live to name, is the owner's. The other lines are a record: nothing
  here checks what they say.

"Live" means the tag `image.env` pins, never whatever tag describes the checkout's
commit: anyone who can push can tag that commit. The pinned tag is the live release
only while it still names the checked-out commit, verifies, carries its own name and
has a signer who may approve. When that tag exists and does not, there is nothing to
name as a `Rollback`, and a coordinator tag that reaches this check refuses the tick,
even one that failed before: it still supersedes the older approvals, so none of them
ships in its place. A newer tag from the owner clears it. Its number is still the floor.
A pin whose tag is not `v<N>`, or an `image.env` with no readable pin, refuses the tick
once there is any release tag.

The principal is the one `git tag -v` reports on stderr. Its stdout is the tag
message, which whoever made the tag wrote.

While `allowed_signers` lists COORDINATOR_PRINCIPAL, an approved tag from either
signer must also name a commit whose copy of this file has the whole line
`REFUSES_RULELESS_COPIES = True`. Shipping an older copy would install a script that
accepts any key in that file with none of these rules. An approved tag without the
line refuses the whole tick, even one that failed before: it still supersedes the
older approvals, so none of them ships in its place.
`deploy/trust-coordinator-key.sh` is what adds the coordinator to the file.

One tick:

1. Fetch `main` and the tags from `origin` into the deploy directory,
   `~/srv/savethedate`: a clone of the repository that is nobody's working copy, with
   `.env.prod` and `image.env` beside the compose file (TAP-10322).
2. Look at the `v<N>` tags numbered above the pinned one, newest first. A tag counts
   only if its signature verifies against `allowed_signers`, the name inside the
   signed tag object is the name it was pushed as (an old tag object pushed again
   under a higher number is refused), the commit it names is on `origin/main`, and
   its signer may approve it, as above: only merged code that was decided on ships.
   Tags that do not count are skipped and logged, so an unsigned tag cannot block a
   real one. If none count, the tick is refused and nothing changes.
3. Take the newest tag that counts. Refuse if it lacks the line above while the
   coordinator is listed. Otherwise stop quietly if it has failed before. A failed tag
   is never retried, and an older approval is never shipped in its place; the fix is
   a new tag.
4. Refuse if the live commit's compose file does not run the image `image.env`
   pins. A rollback restores the previous pin, which brings nothing back when the
   previous commit builds its own image and ignores the pin (any commit from before
   TAP-10322). Then pull the image that was built for the tag, `<repository>:v<N>`, and read its
   digest. Nothing is built on it13. The repository is the one `image.env` already
   names. The image must carry the tag's commit in its
   `org.opencontainers.image.revision` label, which `scripts/build-image.sh` sets. No
   image yet, or one built from another commit, is a refusal: nothing has moved, and
   the next tick looks again.
5. Move the checkout to the tag, write `image.env` with the image pinned by tag and
   digest, and run the tag's own `scripts/prod.sh deploy`. That is pull, migrate to
   completion, start the app, then wait for `/health`. If that fails, record the tag
   as failed, move the checkout back, put the previous pin back in `image.env` and
   start the previous app without re-running migrations. The unit
   then fails, and `scripts/prod.sh status` lists it under FAILED UNITS. The previous
   app is then running on whatever schema the new migration left; that is safe only
   for backward-compatible migrations, and a /health failure there is reported as
   PRODUCTION MAY BE DOWN.
6. A tick that was killed mid-deploy leaves an `attempt` file, and the next tick rolls
   it back the same way.
7. Once the app is settled, at the new tag or back at the previous commit, run that
   checkout's own `deploy/install-timers.sh` (TAP-12499). It replaces the installed
   copy of this file and the units with the ones from the commit now serving, so the
   installed copy never runs ahead of, or behind, what is live. The attempt file is
   cleared first, so an installer that hangs or crashes cannot send later ticks into
   recovery. If it fails after a good deploy, nothing is rolled back: the unit fails
   with EXIT_REINSTALL_FAILED and later ticks run whatever copy is installed.

This file is stdlib-only and is installed OUTSIDE the checkout it moves
(`deploy/install-timers.sh` copies it). The code that decides what ships is not
replaced by the thing it is about to check out: a tag is verified by the copy already
installed, and its own copy is installed only after it has shipped, to verify the
next one. That is WebsiteDup's ADR-0044 split, verify with the live tag's code.

It never removes a volume and never runs `down`. The guest list is in that volume.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

# Every exit but EXIT_DONE fails the unit, so `scripts/prod.sh status` lists it.
EXIT_DONE = 0  # deployed, or nothing to do
EXIT_FAILED = 1  # the deploy failed; the previous app is back and serving
EXIT_REFUSED = 2  # a check before anything moved did not hold; nothing changed
EXIT_ROLLBACK_FAILED = 3  # PRODUCTION MAY BE DOWN; the attempt file is kept for a retry
# The tag deployed and is serving, but install-timers.sh failed afterwards, so the
# installed deploy copy and units may be stale. Nothing is rolled back. TAP-12499.
EXIT_REINSTALL_FAILED = 4

COMPOSE_FILE = "docker-compose.prod.yml"
# The one line of `image.env`, which Compose reads as `${SAVETHEDATE_IMAGE}`.
IMAGE_VARIABLE = "SAVETHEDATE_IMAGE"
# repository:tag@sha256:<64 hex>. `scripts/prod.sh` refuses anything else too.
PIN_PATTERN = re.compile(
    r"^(?P<repository>[^\s@]+):(?P<tag>[^\s@:/]+)@(?P<digest>sha256:[0-9a-f]{64})$"
)
# Set by `scripts/build-image.sh` to the commit the image was built from.
REVISION_LABEL = "org.opencontainers.image.revision"
TAG_PATTERN = re.compile(r"^v(\d+)$")
# A whole line of `git tag -v`'s stderr, from its start: nothing quoted inside another
# line can pass for it.
GOOD_SIGNATURE = re.compile(r'^Good "git" signature for (\S+) with ', re.MULTILINE)
SSH_SIGNATURE_START = "\n-----BEGIN SSH SIGNATURE-----"

# Who may approve a release. The coordinator counts only before go-live: setting
# PRE_PRODUCTION to False and releasing that is how it stops (docs/RUNBOOK.md).
PRE_PRODUCTION = True
OWNER_PRINCIPAL = "tapp.thornton@gmail.com"  # what deploy/setup-deploy.sh installs
COORDINATOR_PRINCIPAL = "savethedate-coordinator"
COORDINATOR_LINES = (
    "Approved-via",
    "Decided-by",
    "Evidence-full-check",
    "Evidence-review",
    "Decided-commit",
    "Rollback",
)
CLAIMS_COORDINATOR = re.compile(r"^\s*Approved-via:.*coordinator", re.IGNORECASE | re.MULTILINE)
# Marks a copy of this file that knows the signer rules. It is read as text from a
# tag's commit (and by deploy/trust-coordinator-key.sh), so keep the line as written.
REFUSES_RULELESS_COPIES = True
RULES_LINE = "REFUSES_RULELESS_COPIES = True"

Runner = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]
HealthCheck = Callable[[], bool]


def run_command(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    # `replace`: a tag message is bytes anyone who can push chose, and one that is not
    # UTF-8 must be a tag to refuse, not a crash on every tick.
    return subprocess.run(
        list(argv), cwd=cwd, capture_output=True, text=True, errors="replace", check=False
    )


class Refusal(Exception):
    """A check before anything moved did not hold. Nothing was changed."""


@dataclass(frozen=True)
class Signed:
    """A tag whose signature, name and signer hold, and the object that was signed."""

    signer: str
    tag_object: str


@dataclass(frozen=True)
class Config:
    checkout: Path
    allowed_signers: Path
    state_dir: Path
    pre_production: bool = PRE_PRODUCTION
    owner_principal: str = OWNER_PRINCIPAL

    @classmethod
    def from_environment(cls) -> Config:
        home = Path.home()
        return cls(
            # Not under ~/code. Production must keep running with that directory gone.
            checkout=Path(os.environ.get("SAVETHEDATE_DEPLOY_DIR", home / "srv" / "savethedate")),
            allowed_signers=home / ".config" / "savethedate" / "allowed_signers",
            state_dir=home / ".local" / "state" / "savethedate" / "deploy",
            pre_production=PRE_PRODUCTION,
            owner_principal=OWNER_PRINCIPAL,
        )

    @property
    def image_file(self) -> Path:
        """The image production runs, pinned by tag and digest. Gitignored."""
        return self.checkout / "image.env"

    @property
    def failed_tags_file(self) -> Path:
        return self.state_dir / "failed-tags"

    @property
    def attempt_file(self) -> Path:
        """Written before the checkout moves, removed once the deploy is settled."""
        return self.state_dir / "attempt"


def tag_number(tag: str) -> int | None:
    match = TAG_PATTERN.match(tag)
    return int(match.group(1)) if match else None


class Deployer:
    def __init__(
        self,
        config: Config,
        run: Runner = run_command,
        healthy: HealthCheck | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        self.config = config
        self._run = run
        self._healthy = healthy
        self.log = log

    # -- plumbing --------------------------------------------------------

    def _cmd(self, *argv: str) -> subprocess.CompletedProcess[str]:
        return self._run(argv, self.config.checkout)

    def _git(self, *argv: str) -> str:
        result = self._cmd("git", *argv)
        if result.returncode != 0:
            raise Refusal(f"git {' '.join(argv)} failed: {result.stderr.strip()}")
        return result.stdout.strip()

    def _failed_tags(self) -> set[str]:
        try:
            return set(self.config.failed_tags_file.read_text().split())
        except FileNotFoundError:
            return set()

    def _record_failed(self, tag: str) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        with self.config.failed_tags_file.open("a") as handle:
            handle.write(f"{tag}\n")

    # -- the tick --------------------------------------------------------

    def run(self) -> int:
        if not self.config.checkout.is_dir():
            # Before the move there is no deploy directory. Every command below runs
            # in it, so this would otherwise be a traceback from the first of them.
            self.log(
                f"REFUSED: the deploy directory {self.config.checkout} does not exist. "
                "Production has not been moved there: docs/RUNBOOK.md, "
                "'Moving production out of `~/code`'. Nothing was changed."
            )
            return EXIT_REFUSED
        if self.config.attempt_file.exists():
            settled = self.recover()
            if settled is not None:
                return settled
        try:
            tag = self.choose_tag()
        except Refusal as refusal:
            self.log(f"REFUSED: {refusal}. Nothing was changed.")
            return EXIT_REFUSED
        if tag is None:
            return EXIT_DONE
        return self.deploy(tag)

    def choose_tag(self) -> str | None:
        if not self.config.allowed_signers.is_file():
            raise Refusal(f"{self.config.allowed_signers} is missing, so no tag can be verified")
        if self._git("status", "--porcelain", "--untracked-files=no"):
            raise Refusal(f"{self.config.checkout} has uncommitted changes")

        self._git("fetch", "--quiet", "--tags", "--force", "origin", "main")

        tags = [t for t in self._git("tag", "--list", "v*").split() if tag_number(t) is not None]
        if not tags:
            self.log("No release tag yet.")
            return None

        # The floor holds even when the pinned tag no longer verifies: otherwise
        # replacing that tag would let an older approval ship.
        pinned = self.pinned_tag()
        floor = tag_number(pinned) or 0
        newer = sorted(
            (t for t in tags if (tag_number(t) or 0) > floor),
            key=lambda t: tag_number(t) or 0,
            reverse=True,
        )
        if not newer:
            self.log(f"{pinned} is live and no release tag is newer.")
            return None

        # Newest first, skipping any tag that is not an approval. An unsigned `v99`
        # that anyone could push must not stand in front of the next real release.
        refused: list[str] = []
        failed = self._failed_tags()
        for tag in newer:
            problem = self.problem_with(tag)
            if problem is not None:
                self.log(f"Ignoring {tag}: {problem}.")
                refused.append(f"{tag} ({problem})")
                continue
            if tag in failed:
                # Never fall back to an older approval: that would ship something
                # a newer approval has superseded.
                self.log(f"{tag} failed to deploy earlier and is not retried. Tag a fix as new.")
                return None
            return tag
        raise Refusal(f"no tag newer than what is live is approved: {', '.join(refused)}")

    def problem_with(self, tag: str) -> str | None:
        """Why `tag` is not a production approval, or None when it is one.

        Raises Refusal for an approval that must not ship and must not be skipped
        either: skipping it would ship an older approval it supersedes.
        """
        signed = self.signed_approval(tag)
        if isinstance(signed, str):
            return signed
        on_main = self._cmd(
            "git", "merge-base", "--is-ancestor", f"{tag}^{{commit}}", "origin/main"
        )
        if on_main.returncode != 0:
            return "signed, but names a commit that is not on origin/main"
        signer = signed.signer
        if signer == COORDINATOR_PRINCIPAL:
            problem = self.problem_with_coordinator_release(tag, signed.tag_object)
            if problem is not None:
                return f"signed by the coordinator, but {problem}"
        if self.coordinator_is_listed():
            carried = self._cmd("git", "show", f"{tag}^{{commit}}:scripts/deploy_release.py")
            if carried.returncode != 0 or RULES_LINE not in carried.stdout.split("\n"):
                raise Refusal(
                    f"{tag} is approved, but its release would install a deploy script that "
                    f"accepts any key in {self.config.allowed_signers} with no rules, while "
                    f"{COORDINATOR_PRINCIPAL} is listed there. No older tag is shipped in "
                    "its place"
                )
        self.log(f"{tag} is signed by {signer} and is on origin/main.")
        return None

    def signed_approval(self, tag: str) -> Signed | str:
        """`tag` as signed by someone who approves releases, or why it is not.

        What a new release and the live one must both pass.
        """
        verified = self._cmd(
            "git",
            "-c",
            "gpg.format=ssh",
            "-c",
            f"gpg.ssh.allowedSignersFile={self.config.allowed_signers}",
            "tag",
            "-v",
            tag,
        )
        match = GOOD_SIGNATURE.search(verified.stderr)
        if verified.returncode != 0 or match is None:
            return f"not signed by a key in {self.config.allowed_signers}"
        shown = self._cmd("git", "cat-file", "tag", f"refs/tags/{tag}")
        if shown.returncode != 0:
            return "its tag object cannot be read"
        headers = shown.stdout.partition("\n\n")[0].split("\n")
        if [line for line in headers if line.startswith("tag ")] != [f"tag {tag}"]:
            return "signed, but under another name than the one it was pushed as"
        signer = match.group(1)
        if signer == self.config.owner_principal:
            if CLAIMS_COORDINATOR.search(shown.stdout):
                return "says the coordinator approved it, but is signed with the owner's key"
        elif signer != COORDINATOR_PRINCIPAL:
            return f"signed by {signer}, who does not approve releases"
        return Signed(signer, shown.stdout)

    def coordinator_is_listed(self) -> bool:
        """Whether any `allowed_signers` line names the coordinator as a principal.

        The first field may be a quoted, comma-separated list of principals.
        """
        text = self.config.allowed_signers.read_text(errors="replace")
        return any(
            COORDINATOR_PRINCIPAL in fields[0].replace('"', "").split(",")
            for fields in (line.split() for line in text.splitlines())
            if fields and not fields[0].startswith("#")
        )

    def problem_with_coordinator_release(self, tag: str, tag_object: str) -> str | None:
        if not self.config.pre_production:
            return "its releases stopped counting at go-live"
        # Only what is above the signature is signed. Git still verifies a tag object
        # with lines added below it, so those lines are not read.
        message = tag_object.partition(SSH_SIGNATURE_START)[0].partition("\n\n")[2]
        said: dict[str, str] = {}
        for name in COORDINATOR_LINES:
            prefix = f"{name}:"
            values = [
                line.removeprefix(prefix).strip()
                for line in message.split("\n")
                if line.startswith(prefix)
            ]
            if len(values) != 1 or not values[0]:
                return f"the message does not have exactly one filled `{prefix}` line"
            said[name] = values[0]

        commit = self._git("rev-parse", f"{tag}^{{commit}}")
        if said["Decided-commit"] != commit:
            return f"`Decided-commit:` is not the tagged commit, {commit}"
        live = self.live_tag()
        if live is None:
            pinned = self.pinned_tag()
            exists = self._cmd("git", "rev-parse", "--verify", "--quiet", f"refs/tags/{pinned}")
            if exists.returncode != 0:
                return "no release tag is live to roll back to; the first release is the owner's"
            # Not a skip: an older approval must not ship in place of this newer one.
            raise Refusal(
                f"{tag} is signed by the coordinator, but image.env pins {pinned}, but tag "
                f"{pinned} no longer passes the checks on the live commit; the owner's next "
                "release clears it. No older tag is shipped in its place"
            )
        if said["Rollback"] != live:
            return f"`Rollback:` is not the live release tag, {live}"
        descends = self._cmd("git", "merge-base", "--is-ancestor", "HEAD", commit)
        if commit == self._git("rev-parse", "HEAD") or descends.returncode != 0:
            return "the tagged commit is not ahead of the live one"
        return None

    def pinned_tag(self) -> str:
        """The tag of the image `image.env` pins, which is the release that is live."""
        pin, _ = self.current_pin()
        tag = pin.partition("@")[0].rpartition(":")[2]
        if tag_number(tag) is None:
            raise Refusal(
                f"{self.config.image_file} pins {tag}, which is not a release tag (v<N>), so "
                "there is no telling which release is live"
            )
        return tag

    def live_tag(self) -> str | None:
        """The pinned release, while its tag still vouches for the commit checked out.

        Any tag can be pushed on the live commit, so the tags there do not say which
        release is live; the pin does.
        """
        tag = self.pinned_tag()
        tagged = self._cmd("git", "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}")
        if tagged.returncode != 0 or tagged.stdout.strip() != self._git("rev-parse", "HEAD"):
            return None
        return None if isinstance(self.signed_approval(tag), str) else tag

    def current_pin(self) -> tuple[str, str]:
        """The pinned image `image.env` names now, and the repository it is in.

        The pin is the way back. The repository is where the next release is pulled
        from, so it is written down in exactly one place.
        """
        try:
            lines = self.config.image_file.read_text().splitlines()
        except FileNotFoundError:
            raise Refusal(
                f"{self.config.image_file} is missing, so there is no image repository to "
                "pull from and no image to go back to"
            ) from None
        # The same rule as scripts/prod.sh: exactly one assignment in the file, and it
        # is the pin, written with no spaces and no `export`. Compose takes the last
        # value it reads, so a pin with anything after it is not a pin.
        assignments = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
        name, _, value = assignments[0].partition("=") if len(assignments) == 1 else ("", "", "")
        match = PIN_PATTERN.match(value) if name == IMAGE_VARIABLE else None
        if match is None:
            raise Refusal(
                f"{self.config.image_file} does not hold exactly one line, "
                f"{IMAGE_VARIABLE}=repository:tag@sha256:digest"
            )
        return value, match.group("repository")

    def require_a_way_back(self) -> None:
        """Refuse to deploy over a live commit that does not run the pinned image.

        A rollback checks the previous commit out again and puts the previous pin
        back in `image.env`. That brings the previous app back only if the previous
        commit's compose file runs what `image.env` names. A commit from before
        TAP-10322 does not: it has `build:` and `image: savethedate-prod:latest`, and
        never reads the pin. Rolling back to it would start whatever that local tag
        last pointed at, or rebuild it, and then report the previous app as serving.

        So it is checked here, before anything has moved. Production reaches a pinned
        commit by the one-time move in the runbook, not by a deploy.
        """
        shown = self._cmd("git", "show", f"HEAD:{COMPOSE_FILE}")
        settings = [
            line.strip()
            for line in (shown.stdout if shown.returncode == 0 else "").splitlines()
            if not line.lstrip().startswith("#")
        ]
        reads_the_pin = any("${" + IMAGE_VARIABLE + ":?" in line for line in settings)
        can_build = any(line.startswith("build:") for line in settings)
        if not reads_the_pin or can_build:
            raise Refusal(
                f"the live commit's {COMPOSE_FILE} does not run the image {IMAGE_VARIABLE} "
                "pins (it predates TAP-10322, or builds its own), so a failed deploy could "
                "not be rolled back to it. Move production onto a pinned release by hand: "
                "docs/RUNBOOK.md, 'Moving production out of `~/code`'"
            )

    def pin_for(self, tag: str, repository: str) -> str:
        """Pull the image built for `tag` and return it pinned by tag and digest.

        Runs before anything has moved, so every failure here is a Refusal. An image
        that has not been pushed yet is the ordinary case: the tag can arrive first.
        """
        reference = f"{repository}:{tag}"
        pulled = self._cmd("docker", "pull", "--quiet", reference)
        if pulled.returncode != 0:
            raise Refusal(
                f"{reference} could not be pulled ({pulled.stderr.strip() or 'no output'}). "
                "Build and push it with scripts/build-image.sh on nlt-dev"
            )
        inspected = self._cmd("docker", "image", "inspect", reference)
        if inspected.returncode != 0:
            raise Refusal(f"docker image inspect {reference} failed: {inspected.stderr.strip()}")
        try:
            image = json.loads(inspected.stdout)[0]
            labels = image["Config"].get("Labels") or {}
            digests = [
                name.partition("@")[2]
                for name in image.get("RepoDigests") or []
                if name.partition("@")[0] == repository
            ]
        except (ValueError, LookupError, TypeError, AttributeError):
            raise Refusal(f"docker image inspect {reference} gave nothing readable") from None

        # The signature approves a commit. This is what ties the image to it: built
        # from any other commit, it is not what was signed. It catches the wrong
        # image under the right tag. It is not a defence against whoever can push to
        # the registry, who can write any label; the registry is trusted to that extent.
        commit = self._git("rev-parse", f"{tag}^{{commit}}")
        built_from = labels.get(REVISION_LABEL)
        if built_from != commit:
            raise Refusal(
                f"{reference} was built from {built_from or 'an unlabelled commit'}, "
                f"but {tag} names {commit}"
            )
        pin = f"{reference}@{digests[0]}" if len(digests) == 1 else ""
        if PIN_PATTERN.match(pin) is None:
            raise Refusal(f"{reference} has no single registry digest for {repository}: {digests}")
        return pin

    def _write_pin(self, pin: str) -> None:
        # Whole or not at all, like the attempt file: Compose must never read half a line.
        partial = self.config.image_file.with_suffix(".partial")
        partial.write_text(f"{IMAGE_VARIABLE}={pin}\n")
        os.replace(partial, self.config.image_file)

    def deploy(self, tag: str) -> int:
        previous_commit = self._git("rev-parse", "HEAD")
        try:
            self.require_a_way_back()
            previous_pin, repository = self.current_pin()
            pin = self.pin_for(tag, repository)
        except Refusal as refusal:
            self.log(f"REFUSED: {refusal}. Nothing was changed.")
            return EXIT_REFUSED

        self.log(f"Deploying {tag} as {pin} over {previous_commit[:12]}.")
        self._write_attempt(f"{tag} {previous_commit} {previous_pin}\n")
        try:
            self._git("checkout", "--quiet", "--detach", tag)
            self._write_pin(pin)
        except (Refusal, OSError) as problem:
            self.log(f"FAILED: {problem}.")
            return self.fail(tag, previous_commit, previous_pin)
        deployed = self._cmd("scripts/prod.sh", "deploy")
        self.log(deployed.stdout + deployed.stderr)
        if deployed.returncode == 0:
            # Settled before the reinstall, on purpose. The release is live and
            # healthy; a reinstall that fails or is killed must not leave an attempt
            # behind, or the next tick would roll back a good release.
            self.config.attempt_file.unlink()
            self.log(f"DEPLOYED {tag}.")
            if not self.reinstall(tag):
                self.log(f"{tag} is serving and is NOT rolled back; only the reinstall failed.")
                return EXIT_REINSTALL_FAILED
            return EXIT_DONE

        self.log(f"FAILED: {tag} did not deploy. Rolling back to {previous_commit[:12]}.")
        return self.fail(tag, previous_commit, previous_pin)

    def reinstall(self, live: str) -> bool:
        """Install this script and the units from the checkout, which is now `live`.

        It runs the checkout's own `deploy/install-timers.sh`, so the copy the next
        tick runs is the one from the tag (or the rolled-back commit) that is serving.
        Only ever called once that is settled: the code being installed has already
        run as prod.sh, and it decides nothing about the tag it came from. It does
        decide about the next one, which is how a fix to this file ships with the
        release that carries it rather than by hand.

        The installer renames a finished copy over this file, so the process running
        now is untouched, and it only daemon-reloads and enables timers, which affect
        later runs of this unit, not this one.
        """
        try:
            installed = self._cmd("bash", "deploy/install-timers.sh")
        except OSError as exc:
            # bash itself could not be started. Reported like any other failure, so
            # the unit fails with its own exit instead of a traceback.
            outcome = f"could not be started ({exc})"
        else:
            if installed.returncode == 0:
                self.log(f"Installed the deploy script and units from {live}.")
                return True
            self.log(f"{installed.stdout}{installed.stderr}".rstrip())
            outcome = f"exited {installed.returncode}"
        self.log(
            f"REINSTALL FAILED: deploy/install-timers.sh at {live} {outcome}. The installed "
            f"deploy script and units may be stale: they may not be {live}'s. Later ticks "
            "keep running whatever copy is installed."
        )
        self.log(
            f"Once the cause is fixed, run deploy/install-timers.sh from {self.config.checkout} "
            "on it13, or let the next release reinstall it."
        )
        return False

    def _write_attempt(self, text: str) -> None:
        # Written whole or not at all, so a kill mid-write cannot leave a file that
        # every later tick fails to read.
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        partial = self.config.attempt_file.with_suffix(".partial")
        partial.write_text(text)
        os.replace(partial, self.config.attempt_file)

    def recover(self) -> int | None:
        """A tick that was killed mid-deploy left its attempt behind.

        The checkout and `image.env` may already name that tag, so without this the next
        tick would read it as live and the half-finished deploy would stand. It is a failure, and
        it is rolled back like one. The exit code, or None when the record turned out
        to be stale and this tick should carry on.
        """
        fields = self.config.attempt_file.read_text().split()
        named_a_tag = bool(fields) and tag_number(fields[0]) is not None
        if named_a_tag and (len(fields) == 2 or (len(fields) == 3 and fields[2] in ("0", "1"))):
            return self._recover_from_before_the_move(fields[0])
        if not named_a_tag or len(fields) != 3 or PIN_PATTERN.match(fields[2]) is None:
            return self._stuck(f"is not an attempt record: {fields!r}")
        tag, previous_commit, previous_pin = fields
        self.log(
            f"FAILED: the deploy of {tag} was interrupted. Rolling back to {previous_commit[:12]}."
        )
        return self.fail(tag, previous_commit, previous_pin)

    def _stuck(self, why: str) -> int:
        self.log(f"STUCK: {self.config.attempt_file} {why}.")
        self.log("A deploy may be half finished. Check scripts/prod.sh status on it13,")
        self.log("then remove the file by hand. No deploy runs until then.")
        return EXIT_ROLLBACK_FAILED

    def _recover_from_before_the_move(self, tag: str) -> int | None:
        """An attempt in the format the deploy script wrote before TAP-10322.

        `tag commit 0|1`: no pin. It is about a deploy in the old checkout, which this
        script does not move, and it names nothing this script could roll back to.
        Production was started in this directory by hand, at the move. If it is
        serving the pinned image now, the record describes nothing that is still
        true, and leaving it would block every deploy until someone logged in.
        If it is not serving, a person has to look, as for any unreadable record.
        """
        try:
            self.current_pin()
        except Refusal as refusal:
            return self._stuck(f"is from before production was moved, and {refusal}")
        if not self.app_healthy():
            return self._stuck(
                "is from before production was moved, and the app does not answer /health"
            )
        self.config.attempt_file.unlink()
        self.log(
            f"Cleared an attempt at {tag} from before production was moved. It was a deploy "
            "in the old checkout; the app here is serving the pinned image."
        )
        return None

    def fail(self, tag: str, previous_commit: str, previous_pin: str) -> int:
        self._record_failed(tag)
        result = self.rollback(previous_commit, previous_pin)
        if result == EXIT_ROLLBACK_FAILED:
            # Kept after a failed rollback, so the next tick tries the rollback again.
            return result
        # The previous app answers /health, so the attempt is settled, and it is
        # cleared BEFORE the reinstall, as after a good deploy. An installer that hangs
        # until the unit's timeout kills it must not leave an attempt behind: every
        # later tick would restart the previous app, reinstall, and never ship again.
        self.config.attempt_file.unlink()
        # A failure here is logged by reinstall(). The exit stays EXIT_FAILED, because
        # the failed deploy is the news.
        self.reinstall(previous_commit[:12])
        return result

    def rollback(self, previous_commit: str, previous_pin: str) -> int:
        moved_back = self._cmd("git", "checkout", "--quiet", "--detach", previous_commit)
        if moved_back.returncode != 0:
            self.log(f"ROLLBACK FAILED at the checkout: {moved_back.stderr.strip()}")
            self.log("PRODUCTION MAY BE DOWN. Run scripts/prod.sh status on it13.")
            return EXIT_ROLLBACK_FAILED
        # The previous image is still on this box, and the pin names it by digest, so
        # going back is one line in a file and needs no registry.
        try:
            self._write_pin(previous_pin)
        except OSError as exc:
            self.log(f"ROLLBACK FAILED writing {self.config.image_file}: {exc}")
            self.log("PRODUCTION MAY BE DOWN. Run scripts/prod.sh status on it13.")
            return EXIT_ROLLBACK_FAILED
        # --no-deps: the schema may already be at the new revision, which the previous
        # code's `alembic upgrade head` does not know, so migrate must not run again.
        # That also means the previous app now runs on the NEW schema. It comes back
        # only if the migration was backward compatible (expand, then contract in a
        # later release); if it dropped something the previous code reads, /health
        # fails below and this says so.
        step = ("scripts/prod.sh", "compose", "up", "-d", "--no-deps", "db", "app")
        result = self._cmd(*step)
        if result.returncode != 0:
            self.log(f"ROLLBACK FAILED at `{' '.join(step)}`: {result.stderr.strip()}")
            self.log("PRODUCTION MAY BE DOWN. Run scripts/prod.sh status on it13.")
            return EXIT_ROLLBACK_FAILED
        if not self.app_healthy():
            self.log("ROLLBACK FAILED: the previous app does not answer /health.")
            self.log("PRODUCTION MAY BE DOWN. Run scripts/prod.sh status on it13.")
            return EXIT_ROLLBACK_FAILED
        self.log("Rolled back. The previous app is serving.")
        return EXIT_FAILED

    def app_healthy(self) -> bool:
        if self._healthy is not None:
            return self._healthy()
        # `compose port` prints `127.0.0.1:8100`. The fallback is prod.sh's own default.
        published = self._cmd("scripts/prod.sh", "compose", "port", "app", "8000").stdout.strip()
        port = published.rsplit(":", 1)[-1] if published else "8100"
        url = f"http://127.0.0.1:{port}/health"
        last_error = "no answer"
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=3) as response:
                    if response.status == 200:
                        return True
                    last_error = f"HTTP {response.status}"
            except (urllib.error.URLError, OSError) as exc:
                # Expected while the container starts; kept so the final failure says why.
                last_error = str(exc)
            time.sleep(1)
        self.log(f"{url}: {last_error}")
        return False


def main() -> int:
    config = Config.from_environment()
    config.state_dir.mkdir(parents=True, exist_ok=True)
    with (config.state_dir / "lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Another deploy is running.")
            return EXIT_DONE
        return Deployer(config).run()


if __name__ == "__main__":
    sys.exit(main())
