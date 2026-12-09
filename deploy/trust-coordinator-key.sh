#!/usr/bin/env bash
#
# Add the coordinator's release key to it13's allowed_signers. TAP-14868.
#
#   ~/srv/savethedate/deploy/trust-coordinator-key.sh
#
# Bill runs it once, on it13, from the deploy directory, after a release he signed
# that carries it is live. A key in that file can approve a production release, so
# it writes only when every check below holds, and otherwise writes nothing:
#
# - no deploy is running (it holds the deploy's own lock throughout) and none was
#   left half finished;
# - the checkout has no uncommitted changes to tracked files;
# - allowed_signers lists Bill, and nobody else but this exact coordinator line;
# - the checked-out commit carries a v<N> tag signed by Bill under that name;
# - the installed deploy script and unit are that commit's, and the script has the
#   signer rules and is still pre-production;
# - that commit's deploy/coordinator_release_key.pub is one ed25519 public key that
#   no other principal in the file already has.
#
# Run it again and an unchanged file is left alone. Once the coordinator is listed,
# deploy/setup-deploy.sh refuses to rewrite the file.

set -euo pipefail
export LC_ALL=C

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OWNER="tapp.thornton@gmail.com"
COORDINATOR="savethedate-coordinator"
SIGNERS="${HOME}/.config/savethedate/allowed_signers"
INSTALLED="${HOME}/.local/libexec/savethedate/deploy_release.py"
UNIT="${HOME}/.config/systemd/user/savethedate-deploy.service"
STATE="${HOME}/.local/state/savethedate/deploy"

refuse() {
  echo "REFUSED: $1 Nothing was written." >&2
  exit 1
}

if [ "$#" -ne 0 ]; then
  echo "usage: deploy/trust-coordinator-key.sh   (no arguments)" >&2
  exit 2
fi

# The lock scripts/deploy_release.py takes, held until this script exits.
mkdir -p "$STATE"
exec 9>> "${STATE}/lock"
flock -n 9 || refuse "a deploy is running. Try again when it has finished."
[ ! -e "${STATE}/attempt" ] ||
  refuse "${STATE}/attempt exists, so a deploy is not settled (docs/RUNBOOK.md)."

# Resolved once: every check below is about this one commit.
sha="$(git -C "$ROOT" rev-parse --verify 'HEAD^{commit}')" ||
  refuse "$ROOT has no commit checked out."
changes="$(git -C "$ROOT" status --porcelain --untracked-files=no)" ||
  refuse "git status failed in $ROOT."
[ -z "$changes" ] || refuse "$ROOT has uncommitted changes."

umask 077
scratch="$(mktemp -d)"
trap 'rm -rf -- "$scratch"' EXIT

for path in scripts/deploy_release.py deploy/savethedate-deploy.service \
  deploy/coordinator_release_key.pub; do
  git -C "$ROOT" show "${sha}:${path}" > "${scratch}/$(basename "$path")" ||
    refuse "commit $sha has no $path."
done

# -- the key ----------------------------------------------------------------------

pub="${scratch}/coordinator_release_key.pub"
key_pattern='^ssh-ed25519 ([A-Za-z0-9+/]+={0,2})( [^[:cntrl:]]*)?$'
if [ "$(awk 'END { print NR }' "$pub")" != 1 ] || [[ ! "$(cat "$pub")" =~ $key_pattern ]]; then
  refuse "deploy/coordinator_release_key.pub is not one line, 'ssh-ed25519 <base64> [comment]'."
fi
key="${BASH_REMATCH[1]}"
printf 'ssh-ed25519 %s\n' "$key" > "${scratch}/bare.pub"
fingerprint="$(ssh-keygen -l -f "${scratch}/bare.pub" 2> /dev/null)" ||
  refuse "ssh-keygen cannot read the key in deploy/coordinator_release_key.pub."
wanted="${COORDINATOR} namespaces=\"git\" ssh-ed25519 ${key}"

# -- who the file trusts now ------------------------------------------------------

[ -f "$SIGNERS" ] || refuse "$SIGNERS is missing. Run deploy/setup-deploy.sh first."
reused="$(awk -v c="$COORDINATOR" -v k="$key" \
  '$1 != c && $1 !~ /^#/ { for (i = 2; i <= NF; i++) if ($i == k) print $1 }' "$SIGNERS")"
[ -z "$reused" ] || refuse "$SIGNERS already lists this key for ${reused}."
others="$(awk -v o="$OWNER" -v w="$wanted" 'NF && $1 !~ /^#/ && $1 != o && $0 != w' "$SIGNERS")"
[ -z "$others" ] || refuse "$SIGNERS has a line that is neither ${OWNER}'s nor the wanted one:
${others}
"
owners="$(awk -v o="$OWNER" '$1 == o' "$SIGNERS")"
[ -n "$owners" ] || refuse "$SIGNERS has no line for ${OWNER}."
present="$(awk -v w="$wanted" '$0 == w { n++ } END { print n + 0 }' "$SIGNERS")"
[ "$present" -le 1 ] || refuse "$SIGNERS has the coordinator line more than once."

# -- the live release is Bill's ---------------------------------------------------

release=""
tags="$(git -C "$ROOT" tag --points-at "$sha")" || refuse "git tag failed in $ROOT."
for tag in $tags; do
  [[ "$tag" =~ ^v[0-9]+$ ]] || continue
  # stderr only: git's verdict. stdout is the tag message, which its author wrote.
  verdict="$(git -C "$ROOT" -c gpg.format=ssh -c "gpg.ssh.allowedSignersFile=${SIGNERS}" \
    tag -v "$tag" 2>&1 > /dev/null)" || continue
  signer="$(sed -n 's/^Good "git" signature for \([^ ]*\) with .*/\1/p' <<< "$verdict")"
  [ "$signer" = "$OWNER" ] || continue
  object="$(git -C "$ROOT" cat-file tag "refs/tags/${tag}")" || continue
  named="$(awk '/^$/ { exit } /^tag /' <<< "$object")"
  [ "$named" = "tag ${tag}" ] || continue
  release="$tag"
  break
done
[ -n "$release" ] ||
  refuse "commit $sha has no v<N> tag signed by ${OWNER} under its own name."

# -- what is installed is that release's ------------------------------------------

cmp -s "${scratch}/deploy_release.py" "$INSTALLED" ||
  refuse "$INSTALLED is not ${release}'s scripts/deploy_release.py."
cmp -s "${scratch}/savethedate-deploy.service" "$UNIT" ||
  refuse "$UNIT is not ${release}'s deploy/savethedate-deploy.service."
for line in 'PRE_PRODUCTION = True' 'REFUSES_RULELESS_COPIES = True'; do
  grep -Fxq "$line" "${scratch}/deploy_release.py" ||
    refuse "${release}'s scripts/deploy_release.py does not have the line '${line}'."
done

# -- write ------------------------------------------------------------------------

echo "coordinator key: $fingerprint"
if [ "$present" -eq 1 ]; then
  echo "unchanged: $SIGNERS already trusts the coordinator"
  exit 0
fi
partial="${SIGNERS}.partial"
# On its own line: inside printf's arguments a failed read would be ignored, and the
# file would be rewritten without Bill's line.
current="$(cat "$SIGNERS")"
printf '%s\n%s\n' "$current" "$wanted" > "$partial"
chmod 600 "$partial"
mv -f "$partial" "$SIGNERS"
echo "wrote $SIGNERS (mode 600): ${COORDINATOR} may now approve releases"
