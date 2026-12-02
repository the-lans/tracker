"""
Служебные тексты трекера для агента Claude Code — всё, что трекер пишет в
сессию сам, а не из промтов пользователя: сообщения хода и тексты отказов
инструментов (их агент читает как результат вызова).

Новые тексты пишутся на английском, рядом — комментарий с примерным
переводом. Подстановки — через `str.format`.
"""

from __future__ import annotations

TWG_SESSION_CONTEXT = (
    "TWG CLI и навыки плагина twg установлены в образе сессии. "
    "Подключение Atlassian настраивается автором задачи в профиле Tracker → Подключения → TWG. "
    "Если авторизация отсутствует или истекла, сообщите об этом; "
    "доступные MCP можно использовать отдельно. "
    "Не запускайте login, setup, upgrade или установку навыков из задачи: "
    "пакет обновляется со сборкой Tracker. "
    "Не выводите TWG_TOKEN и другие секреты. "
    "Используйте только права автора и поручение текущей задачи."
)

# --- Пересказ родительской задачи (раздел 6.7) ---

SUMMARY_REQUEST_PROMPT = (
    "Кратко перескажи историю этой задачи для дочерней задачи {child_code} «{child_title}»: "
    "цель, принятые решения и утверждённый план, что сделано, что осталось, важные нюансы и "
    "ограничения. Ответь только пересказом, ничего не меняй в файлах и не запускай инструменты."
)
# Первое сообщение — только контекст, работа начинается с ноды.
SUMMARY_DELIVERY_INSTRUCTION = (
    "Учитывай его в работе над этой задачей. Сейчас ничего не делай и не запускай "
    "инструменты: задание придёт следующим сообщением."
)
SUMMARY_DELIVERY_MESSAGE = (
    "Контекст родительской задачи {parent_code} «{parent_title}» — пересказ её сессии:\n\n"
    "{summary}\n\n" + SUMMARY_DELIVERY_INSTRUCTION
)

# --- Конфликт ребейза (раздел 14) ---

REBASE_RESOLUTION_INTRO = (
    "Базовая ветка обновилась, и автоматический ребейз рабочей ветки упал на конфликте.",
    "Для каждого репозитория ниже:",
    "1. перейди в его директорию и выполни `git rebase origin/<базовая ветка>`;",
    "2. разреши конфликты, сохранив смысл изменений обеих сторон;",
    "3. заверши ребейз (`git add` и `git rebase --continue`), не используя `--abort`.",
)
REBASE_RESOLUTION_REPOSITORY = "- `{name}/`: ветка `{branch}`, база `origin/{base_branch}`"

# --- Режимы разрешений и решения пользователя (раздел 9) ---
# У отказа всегда есть текст: пустой отказ API Claude отклоняет (400), и
# сессия с ним в истории больше не отвечает.

PLAN_MODE_WRITE_DENIED = (
    "В режиме планирования изменения запрещены: сначала предложите план (ExitPlanMode)"
)
# Принятый план завершает ход планирования. Реализацию начнёт отдельный
# запрос той же ноды; текущий ответ после принятия прерывается.
PLAN_ACCEPTED_MESSAGE = (
    "План принят пользователем. Реализацию выполнит следующий запрос — "
    "заверши ход без дополнительных сообщений."
)
# План показывается пользователю только в ноде планирования; вызов
# ExitPlanMode / EnterPlanMode в обычном ходе (после принятого плана)
# отклоняется без окна — агент продолжает работу.
# Перевод: «Режим планирования сейчас не включён: план заново не нужен —
# продолжайте выполнять задание».
PLANNING_NOT_ACTIVE_DENIED = (
    "Planning mode is not active and no plan is needed now. Do not call "
    "ExitPlanMode or EnterPlanMode: continue carrying out the task."
)
PLAN_ACCEPTED_TOOL_DENIED = "План принят: изменения — в следующем запросе. Заверши ответ."
CONTEXT_ONLY_TOOL_DENIED = "Сейчас только прими контекст: задание придёт следующим сообщением."
EMPTY_PLAN_DENIED = "Передайте непустой текст плана в ExitPlanMode."
DECISION_TIMEOUT_DENIED = "Истекло время ожидания решения пользователя"
PLAN_REVISE_DENIED = "Пользователь просит доработать план"
TOOL_DENIED_BY_USER = "Пользователь запретил это действие"
NO_ACTIVE_NODE_DENIED = "Нет активной ноды для обработки решения"
NO_QUESTIONS_DENIED = "Нет вопросов для пользователя"

# --- Репозитории, добавленные к задаче по ходу работы (раздел 3.2) ---

# «Сообщение трекера: к задаче добавлены репозитории, они уже склонированы:»
ADDED_REPOSITORIES_HEADER = (
    "Tracker notice: repositories were added to the task and are already cloned:"
)
# «- {имя} ({роль}): {путь}»
ADDED_REPOSITORY_LINE = "- {name} ({role}): {path}"
# «только чтение, изменения не пушатся»
ADDED_REPOSITORY_READ_ONLY = "read-only, changes are not pushed"
# «чтение и запись»
ADDED_REPOSITORY_READ_WRITE = "read-write"


# Сетевой Git: доступы остаются у воркера; сначала проверка готовности, затем
# публикация проверенного SHA. После rebase допустим только явный lease на старый
# удалённый SHA; роли, паузы и обязательные проверки сохраняются.
GIT_AGENT_INSTRUCTIONS = (
    "\nFor network Git operations use MCP tracker-git: repositories lists task "
    "repositories, roles, branches, test profiles and MR capabilities; check_access "
    "checks connectivity without writing. At the start of repository work, call "
    "readiness to find inaccessible repositories and intentional pauses early. "
    "Its report does not verify dependencies, test services, write permissions or CI. "
    "Use fetch instead of git fetch/pull origin, "
    "and push with the full verified commit SHA instead of git push. fetch returns remote_sha; "
    "after rebase, pass that previously observed SHA as expected_remote_sha to push. "
    "Otherwise omit expected_remote_sha for a normal fast-forward push. Credentials "
    "are held by the worker, not your shell; do not install credential helpers or "
    "request secrets. Local status/diff/add/commit/rebase remain shell operations. "
    "Use ensure_merge_request for configured GitLab API publication; it returns "
    "the actual MR URL and SHA. Other providers require an available authorized "
    "provider tool; do not treat GitLab API as a universal requirement. "
    "Only require capabilities needed by the requested stage. Preserve configured "
    "roles, base branches and user approval pauses. Never use an unconditional force push "
    "or bypass "
    "failed mandatory checks. After code changes/rebase, rerun affected required "
    "checks before publication. A successful model reply is not proof of delivery: "
    "report confirmed remote SHA, MR URL when required, actual check outcomes and "
    "unresolved blockers. On transient failures retry at most twice; on an uncertain "
    "push result verify remote state by retrying the same SHA, and on uncertain MR "
    "creation retry ensure_merge_request. Never report failed operations as completed."
)

# Описания встроенных инструментов Git: готовность, доступ, fetch, push и MR.
GIT_TOOL_DESCRIPTIONS = {
    # Проверить доступы и показать намеренные паузы без изменения маршрута.
    "readiness": "Before implementation check Git read access for all task repositories and list "
    "check/publication settings and intentional pauses. Does not change the pipeline or require "
    "push/API access for research tasks. Does not prove CI passed.",
    # Показать репозитории, роли, ветки и доступные проверки.
    "repositories": "List task repositories, roles, branches, check profiles and MR settings. "
    "Missing profiles allow direct isolated checks. Does not verify server permissions.",
    # Проверить только Git либо дополнительно чтение API; запись не подтверждается.
    "check_access": "Check Git read access without changing branches. capability=git checks Git "
    "only; capability=merge_request also checks configured GitLab API read access. "
    "Does not prove permission to push or create an MR.",
    # Обновить origin refs, сохранив HEAD и рабочие файлы; вернуть remote_sha для lease.
    "fetch": "Authenticated fetch of origin/<base> and existing origin/<task> without changing "
    "HEAD or working files. Returns remote_sha for an explicit lease after rebase. "
    "Use instead of git fetch origin.",
    # Публиковать проверенный SHA; lease допустим только на явно заданный старый SHA.
    "push": "Push the full verified expected_sha to the task branch. Complete required checks "
    "first. Default is fast-forward only. After rebase, pass the previously fetched full "
    "expected_remote_sha for an explicit force-with-lease. Never use an unconditional force. "
    "Checks base freshness and confirms the actual remote SHA.",
    # Создать либо обновить GitLab MR после подтверждённого push, без merge/deploy.
    "ensure_merge_request": "Create or update a GitLab MR after push; safe to retry. "
    "Uses task source/target branches and verifies expected_sha. Does not merge or deploy.",
}

# Настроенные возможности не доказывают права сервера; отсутствие профиля не блокирует работу.
GIT_CAPABILITIES_NOTE = "Settings do not prove server permissions; use check_access."
GIT_READINESS_NOTE = (
    "Only Git read access was checked. Write access, API, external MCPs, dependencies and test "
    "services require checks at the corresponding stage. Missing profiles allow direct "
    "isolated checks. Intentional pauses are preserved."
)
