#!/usr/bin/env bash
set -euo pipefail

HEAD_SHA="${GITHUB_SHA:-}"
LIVE_MAIN_REF="refs/check-not-stale/main"

cleanup() {
  git update-ref -d "${LIVE_MAIN_REF}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

is_shallow="$(git rev-parse --is-shallow-repository)"
if [ "${is_shallow}" != "false" ]; then
  echo "STOP: shallow repository detected (${is_shallow}); checkout must use fetch-depth: 0 before check-not-stale." >&2
  exit 1
fi

actual_head="$(git rev-parse --verify HEAD^{commit})"
if [ -z "${HEAD_SHA}" ] || [ "${actual_head}" != "${HEAD_SHA}" ]; then
  echo "STOP: checked-out HEAD (${actual_head}) does not match GITHUB_SHA (${HEAD_SHA:-<unset>})." >&2
  exit 1
fi

# Fetch live refs/heads/main directly from the run's repository: actions/checkout
# overwrites refs/remotes/origin/main with github.sha when main has moved ahead.
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
  if [ -z "${GH_TOKEN:-}" ]; then
    echo "STOP: github-token is required to fetch live refs/heads/main in GitHub Actions." >&2
    exit 1
  fi
  if [ -z "${GITHUB_REPOSITORY:-}" ]; then
    echo "STOP: GITHUB_REPOSITORY is unset." >&2
    exit 1
  fi
  server_url="${GITHUB_SERVER_URL:-https://github.com}"
  server_url="${server_url%/}"
  if [[ "${server_url}" != https://* ]]; then
    echo "STOP: non-HTTPS GITHUB_SERVER_URL is not allowed." >&2
    exit 1
  fi
  auth_b64="$(printf 'x-access-token:%s' "${GH_TOKEN}" | base64 | tr -d '\r\n')"
  printf '::add-mask::%s\n' "${auth_b64}"
  GIT_TERMINAL_PROMPT=0 \
    GIT_CONFIG_COUNT=2 \
    GIT_CONFIG_KEY_0="http.${server_url}/.extraheader" \
    GIT_CONFIG_VALUE_0="" \
    GIT_CONFIG_KEY_1="http.${server_url}/.extraheader" \
    GIT_CONFIG_VALUE_1="AUTHORIZATION: basic ${auth_b64}" \
    git fetch --no-tags --no-recurse-submodules "${server_url}/${GITHUB_REPOSITORY}.git" "+refs/heads/main:${LIVE_MAIN_REF}"
else
  GIT_TERMINAL_PROMPT=0 \
    git fetch --no-tags --no-recurse-submodules origin "+refs/heads/main:${LIVE_MAIN_REF}"
fi

base_commit="$(git rev-parse --verify "${LIVE_MAIN_REF}^{commit}")"
if ! git merge-base --is-ancestor "${HEAD_SHA}" "${base_commit}"; then
  echo "STOP: commit ${HEAD_SHA} is not an ancestor of origin's live main (${base_commit}); refuse to apply off-branch or rewritten history." >&2
  exit 1
fi

declare -a watch_paths=()
while IFS= read -r raw_line || [ -n "${raw_line}" ]; do
  line="${raw_line%$'\r'}"
  if [ -z "${line}" ]; then
    continue
  fi
  watch_paths+=("${line}")
done <<< "${INPUT_PATHS:-}"

if [ "${#watch_paths[@]}" -eq 0 ]; then
  echo "STOP: paths input must list at least one repo-relative path or glob." >&2
  exit 1
fi

declare -a exclude_specs=()
while IFS= read -r raw_line || [ -n "${raw_line}" ]; do
  line="${raw_line%$'\r'}"
  if [ -z "${line}" ]; then
    continue
  fi
  exclude_specs+=(":(exclude,glob)${line}")
done <<< "${INPUT_EXCLUDES:-}"

empty_tree="$(git hash-object -t tree /dev/null)"
for path in "${watch_paths[@]}"; do
  head_match="$(git diff --ignore-submodules=none --name-only "${empty_tree}" "${HEAD_SHA}" -- "${path}" ${exclude_specs[@]+"${exclude_specs[@]}"})"
  base_match="$(git diff --ignore-submodules=none --name-only "${empty_tree}" "${base_commit}" -- "${path}" ${exclude_specs[@]+"${exclude_specs[@]}"})"
  if [ -z "${head_match}" ] && [ -z "${base_match}" ]; then
    echo "STOP: watched path '${path}' matches no non-excluded tracked files in ${HEAD_SHA} or live main (${base_commit})." >&2
    exit 1
  fi
done

changed="$(git diff --ignore-submodules=none --name-status "${HEAD_SHA}" "${base_commit}" -- "${watch_paths[@]}" ${exclude_specs[@]+"${exclude_specs[@]}"})"
if [ -n "${changed}" ]; then
  echo "STOP: commit ${HEAD_SHA} is stale relative to origin/main (${base_commit}); approve the latest run or dispatch apply on main instead." >&2
  printf '%s\n' "${changed}" >&2
  exit 1
fi
