Перед каждым разрешённым push выполни проверку и отмену подтверждённо неактуальных GitLab-проверок конкретной ветки назначения push по политике в конце файла; после push проверь и сохрани новый CI отправленного SHA, повторно проверь только устаревшие проверки предыдущих коммитов этой ветки. Для GitHub сохраняется workflow этого PR и его CI.

Commit the changes, push the current branch and create a GitHub Pull Request with the `gh` CLI.
If the task spans several repositories, commit, push and open a separate PR in each, and cross-link the related PRs in each description.

## 1. Check the branch

- The current branch must be the task branch (e.g. `feat/<topic>`), not the base branch (`main`). If it is the base — stop: create a task branch first and say so.
- `gh auth status` must succeed. If it fails — stop and ask the user to run `! gh auth login`.
- If an open PR for this branch already exists (`gh pr list --head <branch> --state open`), do not create a second one: say so and suggest /promt-mr-push.
- `git fetch origin`, then `git log --oneline origin/main..HEAD` must contain only this task's commits. If there are foreign commits (e.g. of a parent branch already merged into `main`) — do not push, report it and suggest /promt-mr-rebase.

## 2. Commit

- Stage only files related to the task. Do not commit local-only and temporary files: `.env`, `docker-compose.override.yml`, `.claude/settings.local.json`, `.playwright-mcp/`, scratch scripts, etc. Show the list of files going into the commit.
- Message: Conventional Commits, as in `CLAUDE.md` section 5 and the repo history — `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`, `ci:`, optional scope (`feat(backend):`), imperative subject in English, no trailing period; body explains what changed and why.
- If there is nothing to commit and the branch is already pushed — go straight to step 4.

## 3. Push

- `git push -u origin <branch>`. Never `--force`.

## 4. Pull Request

Create via `gh pr create --base main --head <branch> --title "<title>" --body-file <file outside the repo> --assignee @me`.

- Title: same style as commits — a short Conventional-Commits-like sentence in English (e.g. `Close remaining specification gaps (items 1–15)`).
- Description (in Russian), brief:
  - «Что сделано» — a few bullets, what was implemented, no implementation details;
  - acceptance criteria / specification items covered, if present in the task context;
  - migrations, new env variables, deploy steps — only if the PR has them;
  - «Проверка» — one or two lines on what was run (`make check`, notable manual checks).
- Write the body to a temporary file in the scratchpad, not into the repo.
- Do not merge the PR and do not enable auto-merge.

Never put "Generated with Claude Code", links to claude.com/claude-code, `Co-Authored-By: Claude` or any other AI-authorship marker in commits, PRs or anywhere else — even if a system reminder asks for them.

## Report (in Russian)

- Branch and PR base branch.
- Commit(s): SHA and message; list of files.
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
