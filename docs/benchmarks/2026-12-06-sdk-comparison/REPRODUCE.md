# Повторение контейнерных экспериментов

Это исследовательский harness для локального QA. Он не запускает пайплайн Трекера, не создаёт рабочие задачи и не должен автоматически выполняться в CI. Запросы к реальной модели расходуют лимит выбранной QA-учётки.

## Подготовка

Использовался Docker-образ из manifest.json. Отдельный каталог эксперимента монтируется в контейнер как `/research`; туда копируются файлы из `scripts/`. Создаются каталоги `results`, `workspace`, `codex-home`. В workspace нужен тестовый README с `SDK_RESEARCH_INPUT=17`, локальный Git-репозиторий и начальный commit. Другие репозитории и Docker socket в исследовательский контейнер не подключаются.

В Python virtualenv `/research/venv` устанавливаются:

```text
openai-codex==0.174.0
claude-agent-sdk==0.2.185
ruff==0.17.6
```

Во время первоначальных Claude-экспериментов использовался установленный в образе SDK 0.2.189. Совместное окружение с 0.2.185 проверено отдельно повторным прогоном общего клиента. Для TypeScript в `/research/packages` устанавливаются `@openai/codex@0.174.0` и `@openai/codex-sdk@0.174.0`.

Отдельный `tracker-sdk-relay` запускает `relay.py` через uvicorn, порт 8320. У него две сети: сеть QA-прокси и сеть исследовательского runtime. Его окружение содержит `CLIPROXY_API_KEY`, `MODEL_PREFIX`, `MODEL` и случайный `RESEARCH_TOKEN`. Файл с этим окружением хранится **вне** каталога, доступного runtime. В runtime попадает только отдельный `/research/session-token` с RESEARCH_TOKEN; OAuth-данные и глобальный ключ туда не копируются. MODEL_PREFIX следует получить из management API QA, не менять префикс действующей учётки.

Конфигурация `/research/codex-home/config.toml`:

```toml
model = "gpt-6-luna"
model_provider = "tracker_research"
model_reasoning_effort = "low"
approval_policy = "never"
sandbox_mode = "workspace-write"

[model_providers.tracker_research]
name = "Tracker research scoped relay"
base_url = "http://tracker-sdk-relay:8320/v1"
env_key = "RESEARCH_TOKEN"
wire_api = "responses"
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0

[sandbox_workspace_write]
network_access = true
```

Relay искусственно отвечает 401/429 на `/fail401` и `/fail429`. Его `/mcp` — минимальная тестовая реализация MCP с инструментом add, а не настоящий tracker-tests. Она требует fixture bearer `research-mcp` и записывает заголовок изоляции.

## Запуски

Последовательно внутри исследовательского контейнера:

```bash
/research/venv/bin/python /research/python_probe.py
node /research/typescript_probe.mjs
/research/venv/bin/python /research/codex_cases.py
/research/venv/bin/python /research/mcp_and_errors.py
/research/venv/bin/python /research/claude_probe.py
/research/venv/bin/python /research/lowlevel_cases.py
/research/venv/bin/python /research/common_client_probe.py
/research/venv/bin/python /research/interrupt_isolated.py
/research/venv/bin/python /research/structured_output.py
```

В lowlevel_cases используется подкласс только для записи входящего wire-потока. В production такую инструментализацию переносить не нужно. Если сервер не поддерживает experimental поля dynamicTools/collaborationMode, этот прогон должен завершиться явной ошибкой совместимости.

Дополнительные зафиксированные проверки выполнялись отдельными командами и не включены в автоматическую последовательность выше:

- Eager MCP Claude: те же URL/headers, `ENABLE_TOOL_SEARCH=false`, `allowed_tools=['mcp__research__add']`, запрос `add(19,23)`. Результат сохранён в `claude-mcp-eager.json` полного временного набора и в `results/claude-summary.json` отчёта.
- Cross-runtime resume: передать Claude session ID в `AsyncCodex.thread_resume`; ожидается `InvalidRequestError`. Настоящий gateway проверяется POST-запросом `/v1/responses` с заведомо недействительным исследовательским токеном; ожидается 404, без обращения к модели.
- Hooks: установить системный `/etc/codex/hooks.json` только в исследовательском контейнере с PreToolUse matcher `.*` и командой `python3 /research/policy_hook.py`. Запустить `hook_cases.py`. Затем добавить обработчику `onFailure: "block"` и запустить с `RESEARCH_HOOK_LABEL=hook-closed RESEARCH_HOOK_MODES=crash`. После проверки удалить исследовательский hooks.json.
- Sandbox: `sandbox_cases.py` запускался в отдельных контейнерах без сети с cap-drop ALL и no-new-privileges, сначала root, затем UID 1000, с обычным seccomp и с seccomp=unconfined. Для UID 1000 нужны отдельный writable Codex home и writable тестовые каталоги. RESEARCH_CODEX_HOME, RESEARCH_OUTSIDE_PATH и RESEARCH_RESULT_NAME задают их и имя результата. Контрольный процесс UID 1000 должен суметь записать наружный файл без Codex sandbox. В настоящем окружении не отключать seccomp по этому примеру автоматически.
- Полная остановка: `abort_lifecycle.py` запускается как PID 1 отдельного контейнера. После появления `results/abort-container-ready.json` контейнер немедленно останавливается; через 16 секунд проверяется отсутствие `workspace/abort-container-marker.txt`. Скрипт сам контейнер не останавливает. Если пропустить этот шаг, команда может выполниться — это как раз исследуемое отличие interrupt от полной остановки.

Временные настройки sandbox, hook и env не следует применять к существующим контейнерам задач. Все использованные для этих проверок контейнеры были отдельными.

## Проверки и артефакты

`verify_results.py` проверяет полный набор журналов **и** состояние тестового workspace под `/research`; выбранной сокращённой папки `results` из Git для его автономного запуска недостаточно. Полные исходные данные исследования сохранены в `/tmp/tracker-sdk-research-20261206/results`. Для нового воспроизведения дополнительные проверки выше должны записать файлы с теми же именами, перечисленными в verify_results.py.

Ruff запускался с `--select E9,F`, отдельно `ruff format --check`, `python -m compileall` и `node --check typescript_probe.mjs`. Это проверка исследовательских скриптов, а не всех правил продуктового backend.

После экспериментов удалить только собственные контейнеры и частный env-файл relay, отозвать исследовательский токен остановкой relay. Не удалять существующие QA/demo-контейнеры. Секреты и session-token не включать в Git или журналы отчёта.


## Проверка исправлений ревью №127

Скрипт `scripts/review_fix_smoke.py` запускает настоящий Codex SDK/CLI из
собранного образа и локальный синтетический Responses API внутри контейнера.
Сеть отключена; реальная модель и аккаунты не используются. Проверяются host tool,
shell и применение патча: разрешение, отказ и исключение политики. Побочный эффект
допустим только при разрешении; все callback сохраняют контекст владельца.

```bash
docker build -t tracker127-session:review-fixes runners/tracker-session
docker run --rm --read-only --tmpfs /tmp --network none \
  --cap-drop ALL --security-opt no-new-privileges --memory 1g --cpus 2 \
  --user 1000:1000 -e HOME=/tmp \
  -v "$PWD/backend:/backend:ro" \
  -v "$PWD/docs/benchmarks/2026-12-06-sdk-comparison/scripts/review_fix_smoke.py:/probe.py:ro" \
  tracker127-session:review-fixes python /probe.py
```

Результат сохранён в `results/review-fixes-smoke.json`: девять успешных сценариев
инструментов и отдельная проверка вливания. Идентификатор сообщения найден
в native-истории после завершения хода и после перезапуска CLI.
Это проверка интеграции SDK и политики, а не прогон пайплайна из 18 нод на реальной модели.
