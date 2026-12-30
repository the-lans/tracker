Это команда ревью/комментария: без отдельного разрешения на push выполняй только чтение CI, без отмены запусков. Политика в конце файла не расширяет поручение.

Turn each review remark above into one detailed Pull Request comment and publish them to GitHub right away (do not just print text for copying). Write the comments in Russian, in clear Yandex-style communication:
- No formalism or bureaucratese — like a person explaining to a colleague.
- Start with the gist of the problem (1–2 sentences), then explain the risk for the project/users, end with a concrete suggestion.
- No accusatory tone («вы забыли», «это неправильно») — use «здесь есть риск…», «стоит проверить…», «лучше сделать так…».
- For technically complex remarks (races, timeouts, session ownership, Redis signals), explain the essence so a developer without deep knowledge of that subsystem understands it.
- No "Generated with Claude Code" or any other AI marker — neither in the text nor as a signature.

Each remark is a separate comment (separate review comment), not one big text for all remarks.

Each comment must be attached to a specific line/block in the PR diff (inline review comment), not a standalone unattached comment.

## Publishing to GitHub

1. **Identify the PR.** If the PR number/link is given as a command argument or was already discussed in this conversation, use it. If ambiguous (several PRs mentioned, or none at all), ask the user which PR to publish to — do not guess. `gh auth status` must succeed; if not — stop and ask the user to run `! gh auth login`.
2. **Identify the repository.** `gh repo view --json nameWithOwner --jq .nameWithOwner` in the repo the PR belongs to (e.g. `the-lans/tracker`) — do not hardcode it.
3. **Get the PR head commit** in one request:
   ```
   gh pr view <number> --json headRefOid --jq .headRefOid
   ```
   This SHA is the `commit_id` for every inline comment below.
4. **For each remark determine the exact file and line** in the PR head version, if the remark doesn't already have an exact line number:
   - Open the file at the head commit (`git show <headRefOid>:<path>`) and find the exact line/start of block the remark refers to (function, specific expression) — do not guess the number, verify against the actual file content.
   - The line must be part of the PR diff (`gh pr diff <number>`): GitHub rejects inline comments on lines outside the diff hunks.
   - If a remark concerns several scattered places, lies outside the diff or doesn't map to one file (architectural/general remark), do not invent an artificial anchor; publish it as a regular PR comment (`gh pr comment <number> --body-file <file>`) and explicitly tell the user it's a general remark.
5. **Publish each anchored comment** via the GitHub REST API — one request per remark, so each becomes a separate thread on its own line:
   ```
   gh api --method POST repos/<owner>/<repo>/pulls/<number>/comments \
     -f body=@<file with the comment text> \
     -f commit_id=<headRefOid> \
     -f path=<file path relative to repo root> \
     -F line=<line number in the new file version> \
     -f side=RIGHT
   ```
   - For a multi-line block add `-F start_line=<first line> -f start_side=RIGHT` (with `line` = last line).
   - If the remark is about a deleted line (absent in the new version), use `side=LEFT` and the line number in the old version.
   - Keep comment texts in temporary files in the scratchpad, not in the repo.
6. **Verify.** Make sure each request returned `201 Created`, and give the user a short summary in Russian: how many comments were published inline (anchored to a line) and how many as general comments (if any), plus the PR link. If a request failed (e.g. `422` — the line is not part of the diff), show which comment failed and the error text; do not auto-retry it and do not re-anchor it to another line without checking.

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
