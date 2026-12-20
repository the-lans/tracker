# Профильная часть _reset_unknown_task_statuses из deploy/install.sh,
# origin/fix/chats-and-tasks, de870e82d88d589ef3359d9f9e3722df3691d2a9.
# SQL сохранён без новой логики deploy_full_test_profile_backups.
_reset_unknown_task_statuses() {
  local commit="$1" query=""
  if ! git -C "${INSTALL_DIR}" grep -q 'local_runner' "${commit}" -- backend/services/test_profile_types.py; then
    query+="CREATE TABLE IF NOT EXISTS deploy_test_profile_backups (repository_id uuid PRIMARY KEY, original_profile jsonb NOT NULL, compatible_profile jsonb); "
    query+="LOCK TABLE repositories IN SHARE ROW EXCLUSIVE MODE; "
    query+="INSERT INTO deploy_test_profile_backups SELECT id, test_profile, CASE WHEN test_profile->>'local_runner' = 'session' THEN NULL ELSE test_profile - 'local_runner' END FROM repositories WHERE test_profile ? 'local_runner' ON CONFLICT (repository_id) DO NOTHING; "
    query+="UPDATE repositories SET test_profile = CASE WHEN test_profile->>'local_runner' = 'session' THEN NULL ELSE test_profile - 'local_runner' END WHERE test_profile ? 'local_runner'; "
    query+="UPDATE test_runs SET profile = profile - 'local_runner' WHERE profile ? 'local_runner'; "
  fi
  if ! git -C "${INSTALL_DIR}" grep -q 'failure_exit_codes' "${commit}" -- backend/services/test_profile_types.py; then
    query+="UPDATE repositories SET test_profile = test_profile - 'failure_exit_codes' WHERE test_profile ? 'failure_exit_codes'; "
    query+="UPDATE test_runs SET profile = profile - 'failure_exit_codes' WHERE profile ? 'failure_exit_codes'; "
  fi
  (cd "${INSTALL_DIR}" && docker compose exec -T postgres \
    sh -c 'psql -v ON_ERROR_STOP=1 -1 -tA -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"' sh "${query}")
}
