#!/usr/bin/env bash
set -euo pipefail

head=$2
base=$(git merge-base "$1" "$head")
if git diff --quiet "$base" "$head" -- internal/translator; then
  exit 0
fi

git fetch --no-tags "$3" refs/heads/main
upstream=$(git merge-base "$head" FETCH_HEAD)
fork_point=$(git merge-base "$base" "$upstream")
merged_tree=$(git merge-tree --write-tree --no-messages -Xtheirs "$base" "$upstream")

git diff --name-only --no-renames -z "$merged_tree" "$head" -- internal/translator |
  while IFS= read -r -d '' path; do
    upstream_change=$(git --literal-pathspecs diff --name-only --no-renames "$fork_point" "$upstream" -- "$path")
    if [[ -n "$upstream_change" ]] && git --literal-pathspecs diff --quiet "$upstream" "$head" -- "$path"; then
      continue
    fi
    printf 'Translator path contains a new fork change: %q\n' "$path" >&2
    exit 1
  done

printf 'Translator changes verified against upstream %s\n' "$upstream"
