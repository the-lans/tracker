#!/usr/bin/env bash
# v1/v2: полная потоковая проверка, затем восстановление без промежуточной копии томов.
# sudo bash restore.sh <tracker-backup-*.gpg>
# bash restore.sh <tracker-backup-*.gpg> --extract-only <каталог>
set -euo pipefail
INSTALL_SCRIPT_URL_TEMPLATE="https://raw.githubusercontent.com/the-lans/tracker/%s/deploy/install.sh"
# Установщик должен понимать потоковый формат независимо от возраста самой копии.
INSTALLER_REF="@INSTALLER_REF@"
log() { echo "[restore.sh] $*"; }
die() { log "Ошибка: $*"; exit 1; }
usage() { echo "Использование: $0 <tracker-backup-*.gpg> [--extract-only <каталог>]"; }
require_tools() {
  local tool
  for tool in "$@"; do command -v "${tool}" >/dev/null 2>&1 || die "нет ${tool}"; done
}
decrypt() {
  local archive="$1"
  local args=(--decrypt)
  if [ -n "${BACKUP_PASSPHRASE_FILE:-}" ]; then
    args=(--batch --pinentry-mode loopback --passphrase-file "${BACKUP_PASSPHRASE_FILE}" --decrypt)
  fi
  gpg "${args[@]}" "${archive}"
}
prepare_helper() {
  cat > "$1" <<'TRACKER_STREAM_READER_PY_EOF'
@STREAM_HELPER@
TRACKER_STREAM_READER_PY_EOF
  chmod 600 "$1"
}
main() {
  [ "$#" -ge 1 ] || { usage; exit 2; }
  local archive extract_dir="" work_dir bundle commit helper
  archive="$1"; shift
  case "${1:-}" in
    "") ;;
    --extract-only) [ "$#" -eq 2 ] || { usage; exit 2; }; extract_dir="$2" ;;
    *) usage; exit 2 ;;
  esac
  [ -f "${archive}" ] || die "файл копии ${archive} не найден"
  require_tools gpg python3
  archive="$(cd "$(dirname "${archive}")" && pwd)/$(basename "${archive}")"
  work_dir="${extract_dir:-${RESTORE_WORK_DIR:-$(pwd)/tracker-restore}}"
  mkdir -p "${work_dir}"
  work_dir="$(cd "${work_dir}" && pwd)"
  helper="${work_dir}/.restore-stream.py"
  prepare_helper "${helper}"
  log "Потоковая проверка всех данных; на диск сохраняются только метаданные и дамп БД"
  decrypt "${archive}" | python3 "${helper}" "${work_dir}" > "${work_dir}/.scan-result.json" \
    || die "контрольные суммы, формат или расшифровка копии не прошли проверку"
  bundle="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["directory"])' "${work_dir}/.scan-result.json")"
  cp "${helper}" "${bundle}/.restore-stream.py"
  printf '%s\n' "${archive}" > "${bundle}/.restore-archive"
  chmod 600 "${bundle}/.restore-archive" "${bundle}/.restore-stream.py"
  if [ -n "${extract_dir}" ]; then
    python3 -c 'import json,sys,pathlib; b=pathlib.Path(sys.argv[1]); m=json.loads((b/"manifest.json").read_text()); print(json.dumps({c["name"]:str(pathlib.Path(sys.argv[2])/"volumes"/c["name"]) for c in m["components"] if c["present"]}))' \
      "${bundle}" "${work_dir}" > "${work_dir}/.targets.json"
    decrypt "${archive}" | python3 "${helper}" "${work_dir}/.second-pass" \
      --targets "${work_dir}/.targets.json" --skip-database > /dev/null
    rm -rf "${work_dir}/.second-pass"
    log "Готово: метаданные — ${bundle}, данные — ${work_dir}/volumes"
    return
  fi
  [ "$(id -u)" -eq 0 ] || die "восстановление сервера — от root или через sudo"
  require_tools curl
  commit="$(python3 -c 'import json,re,sys; c=json.load(open(sys.argv[1]))["tracker_commit"]; print(c if re.fullmatch("[0-9a-f]{40}",c) else "main")' "${bundle}/manifest.json")"
  local installer="${work_dir}/install.sh"
  # shellcheck disable=SC2059
  curl -fsSL "$(printf "${INSTALL_SCRIPT_URL_TEMPLATE}" "${INSTALLER_REF}")" -o "${installer}"
  log "Запуск install.sh --restore ${bundle} --ref ${commit}"
  bash "${installer}" --restore "${bundle}" --ref "${commit}"
}
main "$@"
