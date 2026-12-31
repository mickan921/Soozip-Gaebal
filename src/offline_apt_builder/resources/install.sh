#!/usr/bin/env bash
# Shipped standalone installer. Requires only standard Ubuntu 24.04 tools.
set -Eeuo pipefail
export LC_ALL=C

usage() {
  echo 'Usage: sudo ./install.sh [--dry-run|--preview] [--yes] [--allow-upgrades] [--allow-downgrades]'
}
dry_run=0
preview=0
approval_token=""
assume_yes=0
allow_upgrades=0
allow_downgrades=0
bundle_root=""
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=1 ;;
    --preview) dry_run=1; preview=1 ;;
    --approval-token=*) approval_token="${arg#*=}" ;;
    --bundle-root=*) bundle_root="${arg#*=}" ;;
    --yes) assume_yes=1 ;;
    --allow-upgrades) allow_upgrades=1 ;;
    --allow-downgrades) allow_downgrades=1 ;;
    --help|-h) usage; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done
((EUID == 0 || preview == 1)) || { echo 'Run this installer with sudo.' >&2; exit 1; }
installer="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/$(basename -- "${BASH_SOURCE[0]}")"
root="$(cd -- "${bundle_root:-$(dirname -- "$installer")}" && pwd -P)"

# A separate worker retains errexit semantics while tee records diagnostics.
# This avoids process-substitution logging and keeps all APT state temporary.
if [[ "${_OFFLINE_APT_LOGGED:-}" != 1 ]] && ((preview == 0)); then
  log_dir="$(mktemp -d /tmp/offline-apt-log.XXXXXX)"
  finish_log() {
    code=$?
    if ((code == 0)); then
      rm -rf -- "$log_dir"
    else
      echo "Installation failed (exit $code). Diagnostics retained: $log_dir/install.log" >&2
    fi
  }
  trap finish_log EXIT
  _OFFLINE_APT_LOGGED=1 bash "$installer" "$@" 2>&1 | tee "$log_dir/install.log"
  exit 0
fi

fail() { echo "ERROR: $*" >&2; exit 1; }
stage=preflight
installer_error() {
  local code="$1" line="$2"
  printf 'ERROR: Installer command failed (exit %s, stage: %s, line: %s).\n' "$code" "$stage" "$line" >&2
  exit "$code"
}
trap 'installer_error "$?" "$LINENO"' ERR
for command in apt-get apt-cache apt-mark dpkg dpkg-query sha256sum awk grep tee mktemp; do
  command -v "$command" >/dev/null || fail "Required Ubuntu tool missing: $command"
done
[[ -r /etc/os-release ]] || fail 'Missing /etc/os-release'
# shellcheck disable=SC1091
source /etc/os-release
[[ "${ID:-}" == ubuntu && "${VERSION_ID:-}" == 24.04 ]] || fail "Requires Ubuntu 24.04; found ${ID:-unknown} ${VERSION_ID:-unknown}."

required=(install.sh architecture.txt with-recommends.txt packages.txt install-targets.txt manifest.json build-info.txt README-offline.txt test-report.json repo/Packages repo/Packages.gz repo/Packages.xz)
[[ -f "$root/SHA256SUMS" ]] || fail 'Missing SHA256SUMS'
for file in "${required[@]}"; do
  [[ -f "$root/$file" && ! -L "$root/$file" ]] || fail "Missing or unsafe bundle file: $file"
  # Every operational input must itself be covered by checksum verification.
  awk -v path="./$file" '$2 == path && NF == 2 && length($1) == 64 { found++ } END { exit(found != 1) }' "$root/SHA256SUMS" || fail "Checksum entry missing or duplicated for $file"
done
stage=checksums
echo '[1/4] Verifying bundle checksums...'
(cd -- "$root" && sha256sum --strict --check --quiet SHA256SUMS) || fail 'Checksum verification failed; transfer a fresh verified archive.'
[[ "$(cat "$root/architecture.txt")" == amd64 && "$(dpkg --print-architecture)" == amd64 ]] || fail 'Requires an amd64 bundle and amd64 target.'
recommends="$(cat "$root/with-recommends.txt")"
[[ "$recommends" == 0 || "$recommends" == 1 ]] || fail 'Invalid Recommends setting'
mapfile -t targets < "$root/install-targets.txt"
((${#targets[@]})) || fail 'Empty installation target list'
for target in "${targets[@]}"; do
  [[ "$target" =~ ^[a-z0-9][a-z0-9+.-]+=[a-zA-Z0-9.+:~_-]+$ ]] || fail "Invalid resolved installation target: $target"
done

stage=repository-setup
tmp="$(mktemp -d /tmp/offline-apt-state.XXXXXX)"
trap 'rm -rf -- "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -p "$tmp/empty" "$tmp/lists/partial" "$tmp/archives/partial" "$tmp/methods" "$tmp/log"
# The alias keeps source-list syntax independent of spaces/# in extraction paths.
ln -s -- "$root/repo" "$tmp/repo"
# APT has no HTTP/HTTPS (or other remote) acquisition handler in this transaction.
for method in file copy store; do
  [[ -x "/usr/lib/apt/methods/$method" ]] || fail "Missing APT method: $method"
  ln -s "/usr/lib/apt/methods/$method" "$tmp/methods/$method"
done
printf 'deb [trusted=yes] file:%s/repo ./\n' "$tmp" > "$tmp/offline.list"
cat > "$tmp/apt.conf" <<CONFIG
Dir::Etc::parts "$tmp/empty";
Dir::Etc::main "/dev/null";
Dir::Etc::sourcelist "$tmp/offline.list";
Dir::Etc::sourceparts "$tmp/empty";
Dir::State::status "/var/lib/dpkg/status";
Dir::State::lists "$tmp/lists";
Dir::Cache::archives "$tmp/archives";
Dir::Cache::pkgcache "";
Dir::Cache::srcpkgcache "";
Dir::Bin::Methods "$tmp/methods";
Dir::Log "$tmp/log";
APT::Install-Recommends "$recommends";
APT::Install-Suggests "false";
APT::Get::Always-Include-Phased-Updates "true";
APT::Sandbox::User "$(id -un)";
Acquire::Languages "none";
Acquire::Retries "0";
APT::Update::Error-Mode "any";
DPkg::Lock::Timeout "30";
CONFIG
export APT_CONFIG="$tmp/apt.conf"
echo 'Integrity: verified SHA-256 checksums; the local repository uses trusted=yes.'
echo '[2/4] Loading the local-only APT repository...'
apt-get update
# Query each group in bounded batches. Bind a priority to both the package
# header and version; two unrelated packages often have the same version.
declare -A priorities=() package_status=() package_version=() binary_name=()
load_policy() {
  local name version priority key
  # A missing or newly forbidden version after simulation must not inherit
  # the priority from the preliminary check of the requested targets.
  priorities=()
  while (($#)); do
    apt-cache policy "${@:1:256}" | awk '
      /^[^[:space:]]+:$/ { name=$1; sub(/:$/, "", name); next }
      !name { next }
      { sub(/[[:space:]]+\(phased [0-9]+%\)$/, "") }
      $1 == "***" && NF == 3 && $3 ~ /^-?[0-9]+$/ { print name "\t" $2 "\t" $3; next }
      NF == 2 && $2 ~ /^-?[0-9]+$/ { print name "\t" $1 "\t" $2 }
    ' > "$tmp/policy"
    while IFS=$'\t' read -r name version priority; do
      key="${name%:amd64}=$version"
      if [[ ! -v priorities[$key] ]]; then priorities[$key]=$priority; fi
    done < "$tmp/policy"
    shift "$(( $# > 256 ? 256 : $# ))"
  done
}
check_policy() {
  local name="$1" version="$2" priority
  priority="${priorities[${name%:amd64}=$version]:-}"
  [[ "$priority" =~ ^-?[0-9]+$ ]] || fail "Cannot determine target APT policy for $name=$version."
  ((priority > 0)) || fail "Target APT pinning forbids $name=$version (priority $priority)."
}
# A complete snapshot distinguishes absent packages from a failed query.
# Refresh it after installation, never across a transaction boundary.
load_status() {
  local name status version key
  package_status=() package_version=() binary_name=()
  dpkg-query -W -f='${binary:Package}\t${db:Status-Status}\t${Version}\n' > "$tmp/status"
  while IFS=$'\t' read -r name status version; do
    [[ "$name" =~ ^[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?$ ]] || fail 'Invalid dpkg package record.'
    key="${name%:amd64}"
    package_status[$key]=$status
    package_version[$key]=$version
    binary_name[$key]=$name
  done < "$tmp/status"
}
state_fingerprint() {
  {
    sha256sum /var/lib/dpkg/status
    for file in /var/lib/apt/extended_states /etc/apt/preferences; do
      if [[ -e "$file" ]]; then sha256sum "$file"; fi
    done
    if [[ -d /etc/apt/preferences.d ]]; then
      find -L /etc/apt/preferences.d -type f -print0 | sort -z | xargs -0 -r sha256sum
    fi
    apt-mark showhold | sort
  } | sha256sum | awk '{print $1}'
}
stage=policy
state_before="$(state_fingerprint)"
load_policy "${targets[@]%%=*}"
for target in "${targets[@]}"; do
  check_policy "${target%%=*}" "${target#*=}"
done
stage=preview
load_status
apt-mark showhold | sed 's/:.*//' > "$tmp/holds"
declare -A held=() planned=()
while IFS= read -r name; do held[$name]=1; done < "$tmp/holds"
echo '[3/4] Planned changes:'

# APT's default alternative can conflict with an installed provider even when
# another bundled provider works. Retain every proposed removal explicitly and
# retry, without ever permitting removals or changing package state to plan.
solver_targets=("${targets[@]}")
preserved_packages=()
declare -A preserved=() requested=()
for target in "${targets[@]}"; do requested["${target%%=*}"]=1; done
plan_ready=0
for attempt in 0 1 2 3 4; do
  attempt_log="$tmp/attempt-$attempt"
  if apt-get --simulate --no-remove install "${solver_targets[@]}" > "$attempt_log" 2>&1 &&
      ! grep -Eq '^Remv[[:space:]]' "$attempt_log"; then
    cp -- "$attempt_log" "$tmp/simulation"
    plan_ready=1
    break
  fi
  # The no-remove error often has no Remv records, only the wrapped list.
  awk '
    /^The following packages will be REMOVED:$/ { removals=1; next }
    removals && /^  / { for (i=1; i<=NF; i++) print $i; next }
    { removals=0 }
    $1 == "Remv" { print $2 }
  ' "$attempt_log" | sort -u > "$tmp/removals"
  added=0
  while IFS= read -r name; do
    [[ "$name" =~ ^[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?$ ]] || continue
    [[ "${package_status[${name%:amd64}]:-}" == installed ]] || continue
    canonical="${binary_name[${name%:amd64}]}"
    [[ "$canonical" =~ ^[a-z0-9][a-z0-9+.-]*(:[a-z0-9-]+)?$ ]] || continue
    # Never let a retry override an explicitly requested exact version.
    [[ -z "${requested[${canonical%%:*}]:-}" && -z "${preserved[$canonical]:-}" ]] || continue
    preserved["$canonical"]=1
    preserved_packages+=("$canonical")
    solver_targets+=("$canonical+")
    added=1
  done < "$tmp/removals"
  ((added)) || break
done
if ((plan_ready == 0)); then
  cat "$tmp"/attempt-*
  fail 'Cannot safely install these bundle versions on this machine. Review the APT details above for conflicting versions, missing dependencies, or package-manager problems. No packages were changed; resolve the conflict or build a compatible bundle, then reopen it.'
fi
if ((${#preserved_packages[@]})); then
  printf 'Keeping installed packages while selecting compatible dependencies: %s\n' "${preserved_packages[*]}"
fi
cat "$tmp/simulation"
if grep -Eq '^Remv[[:space:]]' "$tmp/simulation"; then
  fail 'Package removals are forbidden. Resolve the conflict without removing packages.'
fi
awk '$1 == "Inst" { ver=$0; sub(/^[^(]*\(/,"",ver); sub(/ .*/,"",ver); print $2 "\t" ver }' "$tmp/simulation" > "$tmp/changes"
: > "$tmp/upgrades"
: > "$tmp/downgrades"
: > "$tmp/actions"
stage=policy
cut -f1 "$tmp/changes" > "$tmp/changed-names"
mapfile -t changed_names < "$tmp/changed-names"
load_policy "${changed_names[@]}"
stage=preview
while IFS=$'\t' read -r name new; do
  [[ -n "$name" ]] || continue
  [[ "$new" =~ ^[a-zA-Z0-9.+:~_-]+$ ]] || fail 'Cannot parse APT simulation; refusing installation.'
  stage=policy
  check_policy "$name" "$new"
  stage=preview
  old=''
  case "${package_status[${name%:amd64}]:-}" in
    installed|unpacked|half-configured|half-installed|triggers-pending|triggers-awaited)
      old="${package_version[${name%:amd64}]}" ;;
  esac
  planned["$name"]=1
  if [[ -n "${held[${name%%:*}]:-}" ]]; then
    fail "Changing held package $name is forbidden."
  fi
  action=install
  if [[ -n "$old" ]]; then
    action=reinstall
    if dpkg --compare-versions "$new" gt "$old"; then
      action=upgrade
      printf '%s %s -> %s\n' "$name" "$old" "$new" >> "$tmp/upgrades"
    elif dpkg --compare-versions "$new" lt "$old"; then
      action=downgrade
      printf '%s %s -> %s\n' "$name" "$old" "$new" >> "$tmp/downgrades"
    fi
  fi
  printf 'PLAN\t%s\t%s\t%s\t%s\n' "$name" "$action" "$old" "$new" >> "$tmp/actions"
done < "$tmp/changes"
# APT may only configure an unpacked package, without an Inst record. Include
# that work in the reviewed transaction rather than declaring it a no-op.
awk '$1 == "Conf" { ver=$3; sub(/^\(/,"",ver); sub(/\)$/,"",ver); print $2 "\t" ver }' "$tmp/simulation" > "$tmp/configures"
while IFS=$'\t' read -r name new; do
  [[ -n "$name" ]] || continue
  [[ -z "${planned[$name]:-}" ]] || continue
  planned["$name"]=1
  [[ "$new" =~ ^[a-zA-Z0-9.+:~_-]+$ ]] || fail 'Cannot parse APT configuration plan; refusing installation.'
  if [[ -n "${held[${name%%:*}]:-}" ]]; then fail "Changing held package $name is forbidden."; fi
  current="${package_version[${name%:amd64}]:-}"
  printf 'PLAN\t%s\tconfigure\t%s\t%s\n' "$name" "$current" "$new" >> "$tmp/actions"
done < "$tmp/configures"
# Exact versions that APT will leave untouched still belong in the UI preview.
for target in "${targets[@]}"; do
  name="${target%%=*}"
  [[ -z "${planned[$name]:-}${planned[$name:amd64]:-}" ]] || continue
  planned["$name"]=1
  expected="${target#*=}"
  [[ "${package_status[$name]:-}" == installed && "${package_version[$name]:-}" == "$expected" ]] || fail "APT did not plan installation of $name=$expected. Reopen the bundle after resolving the package state."
  printf 'PLAN\t%s\tkeep\t%s\t%s\n' "$name" "$expected" "$expected" >> "$tmp/actions"
done
# Show retained providers in the review even when their versions do not change.
for name in "${preserved_packages[@]}"; do
  key="${name%:amd64}"
  [[ -z "${planned[$key]:-}${planned[$key:amd64]:-}" ]] || continue
  current="${package_version[$key]}"
  printf 'PLAN\t%s\tkeep\t%s\t%s\n' "$name" "$current" "$current" >> "$tmp/actions"
done
[[ "$(state_fingerprint)" == "$state_before" ]] || fail 'Target state changed during preview; review again.'
computed_token="$({ printf '%s\n' "$state_before"; (cd -- "$root" && sha256sum SHA256SUMS); sha256sum "$installer" | awk '{print $1}'; printf '%s\n' "${solver_targets[@]}"; cat "$tmp/actions"; } | sha256sum | awk '{print $1}')"
if ((preview)); then
  cat "$tmp/actions"
  printf 'APPROVAL\t%s\n' "$computed_token"
fi
if [[ -n "$approval_token" && "$approval_token" != "$computed_token" ]]; then
  fail 'The approved bundle or target transaction changed. Review the bundle again.'
fi
if [[ -s "$tmp/upgrades" ]]; then echo 'Upgrades requiring explicit approval:'; cat "$tmp/upgrades"; fi
if [[ -s "$tmp/downgrades" ]]; then echo 'Downgrades requiring explicit approval:'; cat "$tmp/downgrades"; fi
if ((dry_run)); then echo 'Dry run complete; no packages were installed.'; exit 0; fi

approve() {
  local prompt="$1" answer
  [[ -t 0 ]] || fail "Noninteractive installation needs explicit approval: $prompt"
  read -r -p "$prompt [y/N] " answer || fail 'No approval received.'
  case "$answer" in y|Y|yes|YES) ;; *) fail 'Installation cancelled; no packages installed.' ;; esac
}
if [[ -s "$tmp/upgrades" ]] && ((allow_upgrades == 0)); then
  ((assume_yes == 0)) || fail 'Use --allow-upgrades to approve the listed upgrades; --yes does not approve them.'
  approve 'Approve all listed upgrades?'
  allow_upgrades=1
fi
if [[ -s "$tmp/downgrades" ]] && ((allow_downgrades == 0)); then
  ((assume_yes == 0)) || fail 'Use --allow-downgrades to approve the listed downgrades; --yes does not approve them.'
  approve 'Approve all listed downgrades?'
  allow_downgrades=1
fi
if ((assume_yes == 0)); then approve 'Install the displayed package transaction?'; fi
[[ "$(state_fingerprint)" == "$state_before" ]] || fail 'Installed package state changed during review. Run the installer again to obtain a fresh plan.'
# Preserve locally edited conffiles when dpkg would otherwise prompt on stdin
# (the desktop helper has no terminal). Use dpkg's default when available.
options=(--assume-yes --no-remove -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)
if ((allow_downgrades)); then options+=(--allow-downgrades); fi
if ((assume_yes)); then export DEBIAN_FRONTEND=noninteractive; fi
stage=install
echo '[4/4] Installing and checking dependency consistency...'
if awk -F '\t' '$3 != "keep" { changed=1 } END { exit !changed }' "$tmp/actions"; then
  # Explicit retention constraints must not turn automatic dependencies into
  # manually installed packages. Restore only their original automatic flags.
  preserved_auto=()
  if ((${#preserved_packages[@]})); then
    apt-mark showauto "${preserved_packages[@]}" > "$tmp/preserved-auto"
    mapfile -t preserved_auto < "$tmp/preserved-auto"
  fi
  install_code=0
  apt-get "${options[@]}" install "${solver_targets[@]}" || install_code=$?
  if ((${#preserved_auto[@]})); then apt-mark auto "${preserved_auto[@]}"; fi
  ((install_code == 0)) || fail "APT installation failed (exit $install_code). Review the details above; completed package changes are not rolled back."
else
  echo 'All requested package versions are already installed; no package changes needed.'
fi
apt-get check
load_status
for name in "${preserved_packages[@]}"; do
  [[ "${package_status[${name%:amd64}]:-}" == installed ]] || fail "Retained package $name is not fully installed."
done
for target in "${targets[@]}"; do
  name="${target%%=*}"
  expected="${target#*=}"
  [[ "${package_status[$name]:-}" == installed && "${package_version[$name]:-}" == "$expected" ]] || fail "Requested package/provider $name is not fully installed at $expected."
  printf 'INSTALLED\t%s\t%s\n' "$name" "$expected"
done
echo 'SUCCESS: requested packages and providers installed; APT dependency check passed.'
