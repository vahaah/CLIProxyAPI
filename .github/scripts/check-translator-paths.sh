#!/usr/bin/env bash
set -euo pipefail

base=$1
head=$2
upstream=$(git merge-base "$head" "$3")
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

printf 'Translator paths match the upstream merge for %s\n' "$upstream"
