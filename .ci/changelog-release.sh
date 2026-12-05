#!/bin/sh
# Reads the most recent released version from CHANGELOG.md (the first `## [X.Y.Z]` heading, skipping
# `[Unreleased]`). Shared by the GitHub and GitLab pipelines so both agree on the version, the commit and the notes.
#
#   changelog-release.sh version   prints the version (1.8.0)
#   changelog-release.sh commit    prints the SHA of the commit that added its heading (needs full git history)
#   changelog-release.sh notes     prints its section, without the heading, to use as release notes
set -eu

changelog=${CHANGELOG:-CHANGELOG.md}

version=$(sed -nE 's/^## \[([0-9]+\.[0-9]+\.[0-9]+[^]]*)\].*/\1/p' "$changelog" | head -n1)
if [ -z "$version" ]; then
    echo "No released version heading (## [X.Y.Z]) found in $changelog" >&2
    exit 1
fi
heading="## [$version]"

case ${1:-} in
version)
    echo "$version"
    ;;
commit)
    # The release commit is the one that turned `[Unreleased]` into this heading. Tagging it (instead of whatever
    # commit triggered the pipeline) keeps later `[Unreleased]` work out of the tag, and makes the GitHub and GitLab
    # tags point to the same commit. Pickaxe skips merge commits, so a merge that brings it in isn't picked.
    sha=$(git log --reverse --format=%H -S"$heading" -- "$changelog" | head -n1)
    if [ -z "$sha" ]; then
        echo "No commit adding '$heading' to $changelog found (shallow clone?)" >&2
        exit 1
    fi
    echo "$sha"
    ;;
notes)
    # Lines between this heading and the next `## [` heading, with leading and trailing blank lines dropped.
    awk -v h="$heading" '
        index($0, h) == 1 { on = 1; next }
        !on { next }
        /^## \[/ { exit }
        NF == 0 { if (started) blank++; next }
        { for (; blank > 0; blank--) print ""; print; started = 1 }
    ' "$changelog"
    ;;
*)
    echo "usage: $0 version|commit|notes" >&2
    exit 2
    ;;
esac
