"""
Служебные тексты трекера для агента Claude Code — всё, что трекер пишет в
сессию сам, а не из промтов пользователя: сообщения хода и тексты отказов
инструментов (их агент читает как результат вызова).

Новые тексты пишутся на английском, рядом — комментарий с примерным
переводом. Подстановки — через `str.format`.
"""

from __future__ import annotations

from prompts.catalog import prompt_text

TWG_SESSION_CONTEXT = prompt_text("system.twg")

# --- Пересказ родительской задачи (раздел 6.7) ---

SUMMARY_REQUEST_PROMPT = prompt_text("message.summary_request")
# Первое сообщение — только контекст, работа начинается с ноды.
SUMMARY_DELIVERY_INSTRUCTION = prompt_text("message.summary_delivery").partition("{summary}\n\n")[2]

SUMMARY_DELIVERY_MESSAGE = prompt_text("message.summary_delivery")

# --- Конфликт ребейза (раздел 14) ---

REBASE_RESOLUTION_INTRO = tuple(
    prompt_text("message.rebase_resolution").partition("\n\n{repositories}")[0].splitlines()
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
GIT_AGENT_INSTRUCTIONS = prompt_text("system.git")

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
    "HEAD or working files. Optional target_branch fetches another branch. "
    "Returns remote_sha for an explicit lease after rebase. "
    "Use instead of git fetch origin.",
    # Публиковать проверенный SHA; lease допустим только на явно заданный старый SHA.
    "push": "Push the full verified expected_sha to the task branch. Complete required checks "
    "first. Optional target_branch publishes a commit from this repository (including linked "
    "worktrees) to another branch. For any target branch, pass the previously fetched full "
    "expected_remote_sha to explicitly allow force-with-lease. "
    "Omit target_branch for the existing task-branch checks. Default is fast-forward only. "
    "After rebase, pass the previously fetched full "
    "expected_remote_sha for an explicit force-with-lease. Never use an unconditional force. "
    "Checks base freshness and confirms the actual remote SHA.",
    # Создать либо обновить GitLab MR после подтверждённого push, без merge/deploy.
    "ensure_merge_request": "Create or update a GitLab MR after push; safe to retry. "
    "Optional source_branch/target_branch select the MR pair; defaults are task branches. "
    "Verifies the source remote expected_sha. Does not merge or deploy.",
}

# Настроенные возможности не доказывают права сервера; отсутствие профиля не блокирует работу.
GIT_CAPABILITIES_NOTE = "Settings do not prove server permissions; use check_access."
GIT_READINESS_NOTE = (
    "Only Git read access was checked. Write access, API, external MCPs, dependencies and test "
    "services require checks at the corresponding stage. Missing profiles allow direct "
    "isolated checks. Intentional pauses are preserved."
)


TEST_COMMAND_INSTRUCTIONS = (
    "\nПроверки задачи запускай через MCP tracker-tests, чтобы прогоны, команды и логи "
    "отображались во вкладке тестов. Сначала вызови profiles. Для настроенной проверки "
    "используй run_check с явным scope. Полные проверки (scope=full) и run_ci выполняются "
    "в GitLab после commit и push текущего HEAD, без обязательного создания MR. "
    "Существующие результаты текущей ревизии переиспользуются; не запускай их дубли. "
    "Для конкретных файлов, отдельных тестов или команды репозитория "
    "используй run_command. Отсутствие профиля или подходящей проверки не является причиной "
    "запускать pytest, линтер или другой тестовый исполнитель через Bash: run_command "
    "поддерживает репозитории без профиля. Передай только нужные сервисы; зависимости "
    "профиля включай через start_dependencies, только если они необходимы. Дождись результата "
    "через get_check_result и cleanup_status=done. Сбой проверки или её окружения не обходи "
    "сменой способа запуска. Прямые команды вне журнала допустимы только при фактической "
    "недоступности MCP tracker-tests; объясни причину и явно укажи отсутствие прогона во "
    "вкладке тестов. Не расширяй точечную проверку до полного набора или CI без запроса "
    "пользователя. При retrying жди итог по тому же run_id, не создавай новый прогон: "
    "встроенный исполнитель сам выполняет один ограниченный повтор только временного "
    "сбоя инфраструктуры. Первоначальная ошибка сохраняется в infrastructure_attempts. "
    "Падение самого теста разбирай как ошибку кода, не скрывай его повторами. "
    "Сохраняй действующие исключения пользователя по публикации без тестов."
)
