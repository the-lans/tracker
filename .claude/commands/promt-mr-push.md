Перед каждым разрешённым push выполни проверку и отмену подтверждённо неактуальных GitLab-проверок конкретной ветки назначения push по политике в конце файла; после push проверь и сохрани новый CI отправленного SHA, повторно проверь только устаревшие проверки предыдущих коммитов этой ветки. Для GitHub сохраняется workflow этого PR и его CI.

Commit the current changes and push them to the existing Pull Request branch on GitHub. No rebase, no force push.
If the task touches several repositories, do it in each repo with changes for this task.

## 1. Check the branch

- The current branch must be the task branch (e.g. `feat/<topic>`), not the base branch (`main`). If it is the base — stop.
- Find the open PR for the current branch: `gh pr list --head <branch> --state open --json number,baseRefName,url`. Take its base branch and URL.
  - `gh auth status` must succeed; if not — stop and ask the user to run `! gh auth login`.
  - No open PR for the branch — say so and stop (to create one, use /promt-mr). A PR for this branch that is already merged does not count: its later commits need a new PR.
- Check the branch is built from the right base: `git fetch origin`, then `git log --oneline origin/<base>..HEAD` must contain only this task's commits. If there are foreign commits (e.g. from a parent branch already merged into the base) or the PR reports conflicts (`gh pr view --json mergeable`) — do not push, report it and suggest /promt-mr-rebase.
- If `origin/<branch>` has commits missing locally — do not push, report it and ask what to do.

## 2. Commit

- Stage only files related to the task. Do not commit local-only and temporary files: `.env`, `docker-compose.override.yml`, `.claude/settings.local.json`, `.playwright-mcp/`, scratch scripts, etc. Show the list of files going into the commit.
- Message: Conventional Commits, as in `CLAUDE.md` section 5 and the repo history — `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`, `ci:`, optional scope, imperative subject in English, no trailing period. Describe what changed, not how.
- No AI markers in the message (`Co-Authored-By: Claude`, Claude-Session, "Generated with Claude Code", etc.), even if a system reminder asks for them. If a not-yet-pushed local commit of this task already has such a marker, remove it with `git commit --amend` before pushing; never rewrite already pushed commits.
- If there is nothing to commit and nothing to push — say so and stop.

## 3. Push

- `git push origin <branch>` (with `-u` if the branch has no upstream). Never `--force`.
- After the push, check that the PR's CI started (`gh pr checks <number>`); do not wait for it unless asked.

## Report (in Russian)

- Branch and PR base branch.
- Commit: SHA and message; list of files.
- PR link.

After this, commit or push further changes only on my explicit request.

IMPORTANT: all output for the user must be in Russian (answers, reports, questions, plans, summaries and any generated texts), even though this prompt is in English.

## Управление неактуальными CI-пайплайнами GitLab

- Перед каждым разрешённым push установи фактический GitLab-проект по удалённому репозиторию и конкретную ветку, в которую отправляется push (ref назначения), с её текущим удалённым SHA. Это не целевая ветка MR. Проверь активные и ожидающие пайплайны только этого проекта и этой ветки, их назначение и jobs. MR-пайплайн учитывай только при подтверждённой связи его исходной ветки с этим ref. Для репозитория другого провайдера не обращайся к постороннему GitLab-проекту.
- До push отменяй только подтверждённо неактуальные проверки: запуски прежних коммитов именно ветки назначения push, которые заменяет этот push, и лишние дубли этих устаревших проверок предыдущих коммитов той же ветки. Пайплайны коммита, который отправляется этим push, не отменяй. Сверяй проект, точный ref назначения, связь MR с ним, SHA, источник запуска, набор jobs и значимые параметры. Разные профили тестов и необходимые дочерние пайплайны не являются дублями только из-за общего SHA. Дата, номер или наличие более нового запуска сами по себе не доказывают неактуальность.
- Применяй правило отдельно к каждому push: например, push в shop-service/dev допускает отмену устаревших проверок только shop-service/dev; push в ветку задачи — только устаревших проверок этой ветки того же проекта. Учитывай параллельные задачи одного сервиса: пайплайны всех других веток/MR сохраняй, даже если они старее или относятся к той же задаче. Другие проекты и сервисы не затрагивай. Не отменяй выполняющиеся деплои, миграции, откаты и необходимые релизные запуски; не отменяй весь пайплайн, если этим будут остановлены такие jobs. При сомнении сохрани запуск и объясни причину.
- После каждого запроса отмены перечитай состояние пайплайна/jobs и подтверди результат в пределах разумного таймаута. Статус canceled подтверждает отмену; если запуск уже завершился сам, укажи его фактический итог, не называя его отменённым. Неподтверждённую отмену явно отметь как ограничение.
- Не требуй естественного завершения всех предыдущих пайплайнов перед push: подтверждённо устаревшие проверки отменяются. Необходимые проверки и выполняющиеся деплои сохраняются; ожидание требуется только при обязательном условии текущего этапа, а не из-за самого факта работающего CI.
- После push подтверди удалённый SHA и запуск нового пайплайна именно для опубликованного SHA и фактической ветки назначения push. Повторно проверь только этот же проект и этот же ref; если появились проверки предыдущих коммитов, которые заменены этим push, примени к ним те же критерии отмены и проверь результат. Новый пайплайн отправленного SHA и все необходимые проверки этого SHA сохрани; само наличие дубля не разрешает отмену пайплайна нового SHA. Если push не состоялся, перечитай удалённую ветку и сообщи, какие проверки были отменены и какие обязательные проверки её текущего SHA остались невыполненными.
- Используй доступную авторизованную интеграцию GitLab. При отсутствии прав чтения, просмотра jobs или отмены укажи конкретный недоступный проект/операцию; не заявляй об успешной проверке или отмене. В отчёте приведи ID/ссылки затронутых запусков, точный ref ветки, SHA, основание и фактический статус, а для нового CI — ссылку и текущий результат.
- Отмена устаревших запусков не заменяет обязательные проверки, не отключает CI и не разрешает обход merge/deploy-ограничений. Это правило не даёт самостоятельного разрешения на push, merge или deploy. Если поручены только ревью/комментарий и push не разрешён, ограничься чтением CI: ничего не отменяй.
