#!/bin/bash
# Copy new daily hash lists into a clone of the public hash repo, commit them
# and push. Runs on the server as the hashpub user, from publish-hashes.service.
#
#   deploy/publish_hashes.sh LISTS_DIR CLONE_DIR
#
# It only adds YYYY-MM-DD.sha256 files. It never changes or deletes a list and
# never force-pushes. It refuses, and commits nothing, if:
#   - the clone isn't on main, or has uncommitted changes or untracked files
#   - GitHub's main has commits the clone doesn't (an edit made on GitHub, or
#     rewritten history)
#   - a list already in the clone differs from the collector's copy
# See deploy/README.md, "If the publisher refuses".
#
# A failed fetch or push exits 1; the next run tries again, and pushes every
# commit not yet pushed. A run that fails between copying lists in and
# committing them takes them out again.
set -euo pipefail

usage() { echo "usage: $0 LISTS_DIR CLONE_DIR" >&2; exit 2; }
[ $# -eq 2 ] || usage
lists=$1
clone=$2
[ -d "$lists" ] || { echo "no lists folder: $lists" >&2; exit 2; }
[ -d "$clone/.git" ] || { echo "not a git clone: $clone" >&2; exit 2; }

# A generic author: no person's name or address goes into the public repo.
author=(-c user.name=hash-publisher -c user.email=hash-publisher@example.invalid
        -c commit.gpgsign=false)

refuse() {
  echo "REFUSED: $1" >&2
  echo "Nothing was committed or pushed. See deploy/README.md, \"If the publisher refuses\"." >&2
  exit 1
}

cd "$clone"
[ "$(git symbolic-ref --short HEAD 2>/dev/null)" = main ] || refuse "the clone is not on main"
[ -z "$(git status --porcelain)" ] || refuse "the clone has uncommitted changes or untracked files"

if ! git fetch --quiet origin main; then
  echo "Could not fetch from GitHub; trying again next run." >&2
  exit 1
fi
has_remote=$(git rev-parse --verify --quiet origin/main || true)
has_head=$(git rev-parse --verify --quiet HEAD || true)
if [ -n "$has_remote" ] && ! git merge-base --is-ancestor origin/main HEAD 2>/dev/null; then
  refuse "GitHub's main has commits this clone doesn't: an edit made on GitHub, or rewritten history"
fi

# Check every list before copying any, so a refusal leaves the clone untouched.
new=()
for path in "$lists"/*.sha256; do
  [ -e "$path" ] || continue
  name=${path##*/}
  if [[ ! $name =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}\.sha256$ ]]; then
    echo "Skipping $name: not a list name." >&2
    continue
  fi
  if [ -e "$name" ]; then
    cmp -s "$path" "$name" || refuse "$name in the clone differs from the collector's copy"
  else
    new+=("$name")
  fi
done
for name in *.sha256; do
  [ -e "$name" ] || continue
  [ -e "$lists/$name" ] || echo "Warning: $name is in the clone but not in $lists." >&2
done

# Take the new lists out of the clone again: unstage them and delete the copies.
# A list already in HEAD stays, in case the run was stopped just as the commit
# finished; the next run then pushes that commit.
undo() {
  for name in "${new[@]}"; do
    git cat-file -e "HEAD:$name" 2>/dev/null && continue
    git rm --cached --quiet --ignore-unmatch -f -- "$name" >/dev/null 2>&1 || true
    rm -f -- "$name" || true
  done
}

if [ ${#new[@]} -gt 0 ]; then
  # From the first copy until the commit is made, any exit (a failed command, a
  # refusal, or systemd stopping the run) takes the new lists out again, so the
  # next run finds a clean clone and starts over.
  trap undo EXIT
  trap 'exit 1' TERM INT HUP
  for name in "${new[@]}"; do
    cp "$lists/$name" "$name"
    chmod 444 "$name"
  done
  git add -- "${new[@]}"
  if [ "$(git diff --cached --name-only | sort)" != "$(printf '%s\n' "${new[@]}" | sort)" ]; then
    refuse "the files to commit were not exactly the new lists"
  fi
  git "${author[@]}" commit --quiet -m "Add hash lists: ${new[*]%.sha256}"
  trap - EXIT    # committed: from here a failed push keeps the commit for next run
  echo "Committed ${#new[@]} new list(s): ${new[*]}"
  has_head=yes
fi

if [ -z "$has_head" ]; then
  echo "Nothing to publish."
  exit 0
fi
if [ -n "$has_remote" ] && [ "$(git rev-list --count origin/main..HEAD)" -eq 0 ]; then
  echo "Nothing new to publish."
  exit 0
fi
if ! git push --quiet origin HEAD:refs/heads/main; then
  echo "Push failed; the commit is kept and will be pushed next run." >&2
  exit 1
fi
echo "Pushed $(git rev-parse --short HEAD) to GitHub."
