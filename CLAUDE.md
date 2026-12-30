# CLAUDE.md

Руководство для Claude Code при работе в этом репозитории. Источник истины по
требованиям — `docs/technical_specification.md`; этот файл —
краткая выжимка для повседневной разработки.

## 1. Назначение проекта

AI-трекер задач — веб-приложение для управления автоматизированными задачами
разработки, которые выполняются автономным AI-агентом через общий `AgentSession` / `AgentClient`:
OpenAI — Codex Python SDK / App Server, прочие провайдеры — Claude Agent SDK. Пользователь привязывает к
задаче Git-репозитории, выбирает пайплайн из нод (промт/слэш-команда/скрипт/
очистка контекста/режим планирования) и запускает его вручную или по
расписанию; у задачи один фасад активной сессии, сохраняющий контекст между
ходами и передающий сводку при смене SDK (задача из одних скриптов без стартового LLM-аккаунта
работает без сессии). Трафик моделей идёт через LLM-прокси CLIProxyAPI: аккаунты
провайдеров (Claude, Codex и др.) подключаются входом OAuth из UI, у аккаунта —
модель и уровень рассуждений по умолчанию; трекер сам выбирает аккаунт хода
так, чтобы 5-часовые окна стартовали с равным шагом и порог из профиля не
переступался, а когда все аккаунты на пороге — задача ждёт сброса лимита
(статус «Ждёт лимита»). Форму задачи можно заполнить из Jira;
файлы задачи — артефакты, доступные агенту, скриптам, UI и по SFTP. После
зелёного CI на `main` сервер обновляется сам (GitHub Actions → SSH).

Подробности исполнителей, инструментов, шлюза и границы проверок —
[docs/agent-runtime.md](docs/agent-runtime.md). Старые имена `ClaudeCodeSession`
в импортах могут быть псевдонимами `AgentSession`, а не отдельным Claude runtime.

## 2. Технологический стек

Версии со звёздочкой (*) не зафиксированы техническим заданием напрямую и
приняты как дефолт реализации; для backend/frontend они зафиксированы точно в
`backend/pyproject.toml` / `frontend/package.json` — этот раздел лишь
отражает их.

**Обновление версий не ручное**: `.github/dependabot.yml` еженедельно
проверяет pip- (backend/), npm- (frontend/), Docker- и GitHub Actions-
зависимости и открывает PR при выходе новых релизов. Сам CLAUDE.md
dependabot не трогает — после слияния таких PR таблицы ниже нужно
синхронизировать с `backend/pyproject.toml` / `frontend/package.json`
вручную. Версию `claude-agent-sdk` в `ARG CLAUDE_AGENT_SDK_VERSION`
образа `runners/tracker-session/Dockerfile` dependabot тоже не меняет —
её поднимают в том же PR; то же правило применяется к `openai-codex` и
`ARG CODEX_SDK_VERSION` в Dockerfile. CLI сессии и SDK воркера обновляются
согласованно; совместимость проверяют рабочие сценарии. Контрактные тесты проверяют
используемые вызовы и поведение, а не исчерпывающий список методов, параметров
или служебных полей библиотеки. Совместимые добавления не должны ломать тесты;
удаление используемого API и изменение обязательного поведения должны выявляться.
Несовместимые обновления исключены через `ignore` в
`dependabot.yml` (TypeScript ≥ 6.1, `@vitejs/plugin-react` 6.1.2, смена
minor/major Python в Docker, нечётные не-LTS версии Node). Ручная сверка: `pip index versions <pkg>` (в
`.venv`) / `npm view <pkg> version`; перед приёмом мажорного апдейта — `pip
check` / `npm ls`, чтобы поймать конфликт версий до мержа.

### Backend (`backend/pyproject.toml`)
| Компонент | Версия |
|---|---|
| Python | 3.12* |
| FastAPI (async) | 0.168.4 |
| OpenTelemetry API | 1.46.2* (контракт логирования FastAPI; 1.46.0 несовместима) |
| Uvicorn[standard] | 0.58.0* (ASGI-сервер, не назван в ТЗ напрямую) |
| SQLAlchemy (async) | 2.1.10 |
| asyncpg | 0.32.0* (асинхронный драйвер Postgres для SQLAlchemy async) |
| Alembic | 1.20.1 |
| Celery | 5.7.0 |
| redis-py | 8.2.1 |
| structlog | 26.1.0 |
| claude-agent-sdk | 0.2.205 |
| openai-codex / CLI | 0.180.0 |
| asyncssh | 2.25.0* (SFTP-шлюз, раздел 19.6) |
| httpx | 0.29.0* (клиенты GitLab и Jira, тесты API) |
| cryptography | 51.0.1* (шифрование секретов и токена сессии, раздел 19.4) |
| google-auth | 2.63.7* (проверка Google id_token, раздел 19.1) |
| pywebpush | 2.5.0* (Web Push, раздел 18.1) |
| boto3 | 1.45.8* (выгрузка резервных копий в S3, раздел 20.4) |
| PostgreSQL | 15+ |
| pytest / pytest-asyncio / pytest-cov | 9.2.0 / 1.5.0* / 7.1.0* |
| pip-audit | 2.10.1* (`make audit`, `security.yml`) |
| ruff | 0.17.8 |
| mypy | 2.5.0 |

### Frontend (`frontend/package.json`)
| Компонент | Версия |
|---|---|
| Node.js | 26* (образ сборки `frontend/Dockerfile`; CI — 22) |
| React | 19.3.1 |
| react-dom | 19.3.1* |
| Vite | 8.4.2 |
| @vitejs/plugin-react | 6.3.1* |
| TanStack Query | 5.108.7 |
| shadcn (CLI) | 4.24.1 |
| Tailwind CSS / PostCSS / Autoprefixer | 4.3.5 / 8.5.34 / 10.7.1 |
| TypeScript | 6.0.3 |
| ESLint / typescript-eslint | 10.16.0 / 8.75.0 |
| Vitest / jsdom | 5.1.2 / 31.1.0 |
| Testing Library (react / dom / jest-dom / user-event) | 16.3.3 / 10.4.2 / 8.0.0 / 14.6.15 |

TypeScript закреплён на 6.0.3, а не на новом мажоре 7.x: `typescript-eslint@8.75.0`
пока требует `typescript < 6.1.0` (проверено `npm view typescript-eslint
peerDependencies`) — апгрейд до TS 7 ждёт апгрейда этой цепочки, иначе
`npm ls` покажет конфликт. `@vitejs/plugin-react` закреплён на 6.1.1:
6.1.2 через optional peer-зависимости тянет `@babel/core@8` и ломает
разрешение зависимостей (ERESOLVE). Тесты фронтенда — Vitest в окружении
jsdom и Testing Library (ТЗ 21.1); настройка — секция `test` в
`vite.config.ts`, общая подготовка — `src/test/setup.ts`.

### Инфраструктура
| Компонент | Версия |
|---|---|
| Docker / Docker Compose | latest* |
| Caddy (reverse proxy) | 2.x* |
| CLIProxyAPI (LLM-прокси) | v8.0.48 — `CLIPROXY_VERSION` в `.env.example`; образ собирается из `github.com/router-for-me/CLIProxyAPI` на теге, dependabot его не отслеживает |
| Claude Agent SDK (Python) | `claude-agent-sdk`, версия — в таблице Backend |
| Codex Python SDK / CLI | `openai-codex`, одна закреплённая версия backend и `tracker-session` |

## 3. Структура репозитория

```
backend/
  api/       — HTTP-эндпоинты, валидация входных данных, сериализация ответов
              (auth, tasks, repositories, templates, preview, llm_accounts,
              env_variables, mcp_servers, pipelines, nodes, users, profile,
              periodic_tasks, monitoring — страница «Мониторинг», events —
              лента событий, task_categories — категории задач, push,
              system_settings, jira, daily — «Дейли» (раздел 15.8),
              calendar — вход и синхронизация Google Calendar (раздел 19.8),
              llm_proxy — состояние LLM-прокси для админки);
              tasks/ — эндпоинты задачи по разделам (crud, lifecycle, nodes,
              manual, env_variables, artifacts, day_marks — отметки на
              день, repositories — добавление и удаление репозиториев
              задачи после создания; common.py — доступ к задаче
              и сигнал воркеру); dependencies.py — текущий пользователь и
              require_admin; schemas/ — схемы запросов и ответов по разделам
              (импорт — `from api.schemas import …`)
  services/  — бизнес-логика: пайплайны, сессии, git-операции (min. 85% test coverage);
              access.py — владение записями «своё или admin» (раздел 19.2),
              включая LLM-аккаунты; pipeline_validation.py — проверка ноды и
              всего пайплайна при сохранении (раздел 5.1); task_artifacts.py —
              артефакты задачи в volume user_files и проверка пути
              resolve_inside (раздел 14.3); sftp_access.py — правила входа и
              видимости задач SFTP-шлюза (раздел 19.6); task_codes.py и
              repository_validation.py — коды задач, git_url, имена
              репозиториев и веток, безопасные для путей и git (раздел 3.1);
              ssh_known_hosts.py — разбор known_hosts и отпечатки ключей
              хоста, git_ssh.py — SSH-окружение git воркера: проверка ключа
              хоста и запоминание ключей сервера (раздел 19.3);
              git_credentials.py — учётные данные Git и правило их ключа хоста;
              task_launch.py — проверки перед запуском, в т. ч. LLM-аккаунт
              только для LLM-нод; task_editing.py — правка полей задачи;
              task_categories.py — категории задач и копирование их
              настроек в новую задачу (раздел 15.7);
              task_repositories.py — привязка репозиториев к задаче при
              создании и после него (раздел 3.2); task_workspace.py —
              клон недостающих репозиториев (и между нодами), файлы
              шаблонов, пуш;
              task_archive.py — архив задач (раздел 14.2): уход в
              `archived` и автоочистка репозиториев по срокам автора,
              выборка раздела «Архив» (ArchivePass, RepositoryCleanupPass);
              task_passes.py — общий каркас проходов по завершённым
              задачам: базовый класс TaskPass (блокировка прохода,
              кандидаты, пропуск до следующего запуска), PassResult,
              remove_directory; task_retention.py — удаление истории
              сессии (180 дней в архиве) и артефактов (срок автора)
              архивных задач (SessionHistoryPass, ArtifactsPass, разделы
              6.4, 14.3); app_log_retention.py — срок хранения app_logs
              (раздел 17.2);
              go_cache.py — кеши Go и `GOTMPDIR` сессии в каталоге задачи: порог 2 ГБ между
              нодами и удаление при `done`/`archived` (раздел 19.3);
              prompt_injection.py — влитие промта из очереди в идущий ход
              (команды API → воркер через Redis, `injected`, раздел 7.3);
              очередь задач (раздел 14.4): task_queue.py — слоты автора,
              порядок очереди, ночное окно, ручная смена статуса;
              task_dispatcher.py — проход дневного и ночного воркера
              очереди; refining_chat.py — чат с агентом в «Уточняется»;
              template_files.py — файлы шаблона, загруженные с диска;
              jira_import.py — импорт задачи из Jira и отрисованное описание
              (`description_html`, «Обновить из Jira», раздел 15.6);
              «Дейли» (раздел 15.8): tracker_day.py — день трекера по
              началу дня, окно «Истории» (DayWindow); daily_clock.py — окно
              и начало дня из system_settings; day_marks.py — отметки
              задач; daily_history.py — итог дня по задаче и прошлый
              день; daily_events.py — события дня; daily_plans.py —
              шаблон `{{daily.*}}` и планы; google_calendar.py — вход
              OAuth и подключение, calendar_sync.py — синхронизация
              событий (раздел 19.8);
              LLM-прокси (раздел 19.7): llm_providers.py — реестр
              провайдеров (уровни рассуждений, опрос расхода, план-режим);
              llm_accounts.py и llm_account_login.py — аккаунты, порядок
              переключения, вход OAuth через прокси; llm_usage.py — расход
              5-часового и недельного окна, средняя стоимость хода;
              llm_routing.py — токен сессии и маршрут хода;
              llm_account_choice.py — чистое правило выбора: состояние лимита
              аккаунта, шаг окон, срочность, ожидание; account_router.py —
              аккаунт каждого хода задачи, ворота лимита, сжатие контекста
              при смене; limit_wait.py — статус `awaiting_limit`: ворота
              лимита по типу хода (скрипт и очистка контекста их не
              ждут), вход, возврат с попыткой ждавшей ноды, остановка и
              пауза ожидания; llm_limit_state.py —
              состояние лимита аккаунтов для списка; llm_account_checks.py — периодическая
              сверка аккаунтов с прокси; llm_proxy_admin.py — состояние прокси
              для админки; claude_config.py — каталог сессии задачи
              (`CLAUDE_SESSIONS_ROOT/<код>`); maintenance.py — флаг
              обслуживания `maintenance:deploy` на время обновления сервера;
              session_history_migration.py — перенос истории сессий из
              каталогов прежних LLM-аккаунтов (раздел 20.6);
              library_links.py — нода пайплайна со ссылкой на промт
              библиотеки: привязка, содержимое и аргументы запуска (раздел 7.6);
              events.py — запись и выборка ленты событий (раздел 18.4; пишет
              только notifications.py, вместе с push); «Мониторинг»
              (раздел 15.5): server_status.py — сводка сервера, node_stats.py —
              статистика нод за период, llm_usage_summary.py — расход и
              переключения LLM-аккаунтов, volume_usage.py — замер volume
              (в Redis) и место на диске, container_monitor.py — контейнеры
              задач и признак «осиротел» (общий с purge_* в maintenance_tasks.py);
              backup/ — резервные копии в S3 (раздел 20.4): settings.py —
              настройки и их проверка, storage.py — клиент S3 с повторами,
              components.py — состав копии (= архивы install.sh --restore),
              archive.py — tar.gz volume с пропуском меняющихся файлов,
              dump.py — pg_dump, crypto_gpg.py — шифрование паролем,
              bundle.py — каталог копии (manifest.json, SHA256SUMS,
              after-restore.sql, restore.sh и RESTORE.md из templates/),
              runner.py — бэкап с ротацией, verify.py — проверка
              восстановления во временном postgres:15, runs.py — общая
              блокировка, записи backup_runs и уведомления, jobs.py — запуск
              из периодических задач;
              nodes/ — выполнение нод (dispatch.py, script.py — Docker-раннер,
              clear_context.py); plan_mode.py — callback разрешений SDK:
              решение по плану, вопросы агента, режимы разрешений (раздел 9);
              template_context.py — рендер переменных (RenderedText: текст для
              сессии и замаскированный для показа); session_test_environment.py —
              автономная утилита временных БД и отката подготовки;
              session_test_environment_worker.py — отмена, блокировки и уборка в воркере;
              failure_continuation.py — атомарный пропуск упавшей привязки ноды
              и переход в паузу с защитой от устаревшей доставки;
              session_container.py —
              аргументы контейнера сессии (раздел 19.3), docker_mounts.py —
              монтирование каталогов задачи в контейнеры script-нод и сессии;
              child_rebase.py — ребейз дочерней ветки воркером по
              `rebase_requested_at`; session_heartbeat.py — пульс и единственный
              владелец сессии; node_history.py — история `node_logs` задачи
              для `{{node.*}}` и вкладки «Логи»; node_runs.py — жизненный
              цикл записи `node_logs` (старт, итог, остановка);
              session_events.py — строки ленты «Контекст сброшен» и «Начата новая
              сессия» (`task_session_events`; повторный старт воркера до первого
              хода строку не дублирует);
              redis_connection.py — клиент Redis на операцию; integrity.py —
              запреты удаления (раздел 3.2) и commit_or_conflict
  db/        — ORM-модели (db/base.py — Base), асинхронное подключение
              (db/session.py — engine/session из DATABASE_URL); queries/ —
              запросы к БД без бизнес-решений (статусы и сроки передаёт
              сервис, коммит — тоже за ним): finished_tasks.py — кандидаты
              проходов по завершённым задачам, archived_tasks.py — выборка
              «Архива», parent_summaries.py — идёт ли пересказ для
              дочерней задачи, app_logs.py — удаление старого журнала,
              daily.py — отметки, работа за день, события и календарь
              «Дейли», session_events.py — события сессии для ленты чата, task_repositories.py — блокировка задачи и
              привязанные репозитории, git_credentials.py — запись ключа
              хоста SSH compare-and-swap, users.py — версия сессий входа
  prompts/   — служебные тексты трекера для агента (agent.py): сообщения
              хода (пересказ родителя, конфликт ребейза, добавленные
              репозитории) и тексты отказов инструментов; новые — на
              английском, рядом комментарий с переводом
  clients/   — общий AgentClient и AgentSession, RuntimeFactory, адаптеры
              ClaudeClient/CodexClient и CodexRuntime; совместимые обёртки
              Claude Agent SDK (claude_agent.py, в т. ч.
              OfflineAgentClient для задач без LLM-аккаунта и маршрут хода
              TurnRouter), GitLab API (gitlab.py), Jira REST API (jira.py),
              Google OAuth и Calendar API (google_calendar.py), Telegram Bot API
              (telegram.py, общий stdlib-клиент для приложения и деплоя),
              management API LLM-прокси (cliproxy.py), классы HTTP-сбоев
              внешних API (http_errors.py); конфигурация MCP-серверов
              для сессии — services/mcp_config.py
  llm_gateway/ — шлюз между контейнером сессии и LLM-прокси (сервис
              `llm-gateway`, `python -m llm_gateway`): по токену сессии
              подставляет учётку прокси, модель и уровень рассуждений
              маршрута задачи (rewrite.py), ответ передаёт потоком
  tasks/     — Celery-приложение и задачи: celery_app.py (include модулей,
              очереди sessions и backups, DatabaseScheduler), session_worker.py
              (долгоживущая сессия задачи), periodic.py / periodic_scheduler.py,
              jira_attachments.py (вложения Jira → артефакты, в фоне),
              async_runner.py — run_with_fresh_pool: асинхронное тело задачи
              в своём event loop с пустым пулом БД (правило 12)
  session_cli.py — обёртка `cli_path` SDK: запускает Claude Code CLI в
              контейнере сессии `tracker-session` (белый список окружения)
  docker-entrypoint.sh — применяет alembic-миграции и создаёт роль БД
              SFTP-шлюза перед стартом backend/worker/session-worker/beat
  sftp_gateway/ — SFTP-шлюз (сервис `sftp`, `python -m sftp_gateway`):
              asyncssh-сервер, вход по ключу (auth.py), виртуальная ФС
              /<код>/repos (только чтение) и /<код>/artifacts (filesystem.py),
              ключ хоста (host_key.py), роль БД tracker_sftp (db_role.py,
              вызывается из docker-entrypoint.sh)
  ws/        — WebSocket-обработчики real-time уведомлений (tasks.py —
              `/ws/tasks/{task_id}/status`: смена статуса, смена текущего
              LLM-аккаунта задачи — событие `llm_account`, начало и конец
              чата в «Уточняется» — событие `chat` — и потоковый вывод
              ответа LLM, разделы 14.4, 15.2, 18.1)
  app_logging/ — конфигурация structlog (config.py) и запись в app_logs
              вне транзакции вызывающего кода (app_logs.py) (не "logging" —
              так называется модуль stdlib, вложенный пакет с этим именем
              внутри backend/ его перекрывает)
  alembic.ini — конфиг Alembic (async); script_location указывает на
              корневой alembic/ (см. ниже), строку подключения задаёт
              alembic/env.py из DATABASE_URL, а не сам alembic.ini
  tests/     — pytest (test_*.py, плоско; conftest.py поднимает Postgres и
              Redis в Docker, fakes.py — фейки Claude Agent SDK,
              factories.py — общие тестовые записи (автор, LLM-аккаунт, эталонные SSH-ключи),
              cliproxy_support.py — фейк management API LLM-прокси,
              s3_support.py — фейк S3, backup_support.py — окружение бэкапа,
              git_support.py — локальные bare-репозитории и коммиты для тестов git,
              worker_support.py — обвязка воркера сессии для его тестов и E2E)
frontend/    — React SPA: дашборд, страница задачи (обзор + диалог),
              конструктор пайплайна/библиотека, CRUD-страницы
              (категории задач/репозитории/шаблоны/LLM-аккаунты/переменные
              окружения),
              админка (раздел 15.5, в т. ч. вкладка «LLM-прокси»), страница
              «Мониторинг» (components/monitoring), лента «События»
              (components/events, раздел 18.4) и «Архив» (components/archive,
              pages/ArchivePage.tsx, раздел 15.1), Web Push (public/service-worker.js,
              src/lib/push.ts, раздел 18.1); Dockerfile + nginx.conf —
              продовый образ (сборка на Node, раздача nginx с SPA-фолбэком
              на index.html для клиентских маршрутов). Общие элементы — по
              типам: components/ui (примитивы; `Label required` — красная «*»
              обязательного поля), components/common/{actions,
              avatar,dialogs,feedback,filters,inputs,navigation,typography},
              components/layout; повторяющиеся механики — общими
              компонентами: navigation/PageTabs (вкладки страницы в `?tab=`,
              хук hooks/useUrlTab.ts) и SegmentedControl, filters/FilterSelect
              (фильтр «Все/значение»), inputs/SearchSelect (выбор из
              длинного списка с поиском), feedback/QueryState (загрузка, ошибка
              или содержимое) и ErrorState, tasks/TaskCodeLink (код задачи
              ссылкой), tasks/AutoAcceptPlanField и tasks/OccupiesSlotField
              (настройки задачи и категории), actions/ToggleChip
              (переключатель-«пилюля»: фильтры дашборда, отметки дня),
              actions/ConfirmActionButton (действие с подтверждением),
              inputs/TimeField и lib/clockTime.ts (время «ЧЧ:ММ»),
              inputs/IntegerSettingField (целочисленная настройка админки:
              подпись, поле, подсказка), typography/TitledSection (раздел с
              заголовком и чертой между разделами);
              страница задачи (components/tasks): TaskHeader — шапка (кнопки,
              аккаунт; раскладка и мобильная строка),
              TaskStopButton — «Остановить» по шагам: запросы чата по одному,
              затем красная — задача с подтверждением (lib/manualRequests.ts),
              TaskDetailsDialog — окно «В отдельном окне» (общие части с
              карточками: TaskDescriptionBody, TaskLinks, TaskArtifactList;
              описание правит TaskDescriptionEditor только до запуска, длинное
              в карточке обрезает common/typography/ClampedContent),
              ArtifactPreviewDialog/Body и lib/artifactPreview.ts — просмотр
              артефактов (SVG не открывается в новой вкладке: скрипт
              выполнился бы в origin приложения; предел размера), FeedNotice —
              служебная строка ленты (смена аккаунта, событие сессии, дата),
              lib/chatFeed.ts + hooks/useStickToBottom.ts — сборка ленты и
              автопрокрутка с кнопкой «↓ В конец ленты» (ScrollToBottomButton);
              lib/agentMarkdown.ts — разбор ответа агента (нумерация списков
              продолжается через блоки кода), lib/textPreview.ts — превью
              свёрнутого вывода без обрезки внутри блока кода, lib/jiraKey.ts —
              ключ Jira из вставленной ссылки, lib/manualQueue.ts +
              tasks/QueueInjectBar — индикатор «В очереди» и кнопки влития,
              lib/taskNodes.ts — какие ноды
              задачи можно менять (зеркало services/task_nodes.py),
              layout/SidebarResizer + lib/sidebarWidth.ts — ширина бокового
              меню и режим «только значки», pipelines/RenamePipelineButton —
              переименование пайплайна, common/feedback/CountBadge (`max` — «99+»);
              по разделам — components/{tasks,nodes,profile,admin,
              taskCategories,daily,repositories,templates,llmAccounts,
              envVariables};
              styles/tokens.css + index.css — токены (цвета, шкала шрифтов
              text-caption…text-display), styles/classes.ts — общие наборы
              классов; lib/labels.ts — все подписи и цвета статусов;
              lib/taskStatusTransitions.ts — статусы до запуска и ручные
              переходы (зеркало services/task_queue.py);
              lib/errors.ts — текст и тост ошибки API (errorMessage,
              toastError); hooks/useInvalidatingMutation.ts — мутация с
              перечитыванием списков; common/dialogs/EntityFormDialog —
              диалог создания/правки записи справочника; src/test/ — общее
              для тестов Vitest: fixtures.ts (`test` с фикстурами api и
              toasts, как conftest.py), factories.ts (тестовые записи),
              apiMock.ts (подмена fetch с записью запросов),
              renderWithProviders.tsx (кеш запросов, роутер и вошедший
              пользователь; renderHookWithClient — для хуков),
              fakeWebSocket.ts (подмена WebSocket), setup.ts
deploy/
  caddy/     — конфигурация reverse-proxy (handle_path /api/* — срезает
              префикс перед проксированием на backend)
  cliproxy/  — LLM-прокси: config.template.yaml (обязательные настройки
              трекера) и init.sh — сервис `cliproxy-init`, при каждом старте
              рендерит конфигурацию с ключами из `.env` в volume cliproxy_data
  backup/    — встроенный сервис локальных дампов PostgreSQL по
              расписанию (раздел 20.4): Dockerfile, entrypoint.sh (crond),
              backup.sh (pg_dump + ротация по POSTGRES_BACKUP_RETENTION_DAYS)
  install.sh — единственный скрипт установки по разделу 20.2 ТЗ;
              `--restore <каталог>` — перенос на новый сервер (раздел 20.4):
              дамп БД и архивы volume task_repos, user_files, log_archive,
              claude_sessions, cliproxy_data, sftp_host_keys (архив
              claude_accounts прежней версии — во временный том для
              переноса истории сессий);
              `--update [--ref <sha>] [--wait-idle <мин>]` — обновление
              установленного сервера (раздел 20.6): флаг обслуживания,
              ожидание живых сессий, коммит из origin/main, пересборка всех
              образов (в т. ч. раннеров и tracker-session), дамп БД,
              `.deploy/previous_ref`, `DEPLOYED_AT` в `.env`, миграции,
              перенос истории сессий, после перезапуска сервисов —
              удаление тома claude_accounts и висячих образов трекера
              (без -a), затем общий `deploy/cleanup.sh`
              (кеш сборки до 4 ГБ, остановленные контейнеры вне compose,
              безымянные тома, журналы; он же раз в сутки по
              таймеру `deploy/systemd/tracker-cleanup.*`); при откате — данные
              новой версии в понятный прежней вид (статусы, ссылки на
              библиотеку, новые периодические задачи); код
              выхода 3 — отменено, сервер не изменён
  ci_deploy.sh — принудительная команда SSH-ключа развёртывания (раздел
              20.7): только `deploy <sha> [--force | --wait-idle <мин>]` и
              `previous-ref`
runners/
  tracker-runner-python/ — Docker-образ раннера для script-нод (Python)
  tracker-runner-bash/   — Docker-образ раннера для script-нод (Bash)
  tracker-session/       — Docker-образ контейнера сессии: Claude CLI или
              Codex App Server задачи, обязательная политика Codex (раздел 19.3), запускается обёрткой `cli_path`
alembic/
  env.py       — async env (target_metadata = db.base.Base.metadata)
  versions/    — миграции базы данных (полная схема раздела 3.1,
                 push_subscriptions, nodes.llm_output_last_n, статус paused,
                 task_parent_summaries, system_settings, владельцы записей,
                 SFTP, токен GitLab в system_settings, уникальность
                 task_nodes, подключение к Jira, tasks.reset_at, адрес Jira
                 в system_settings, task_repositories.rebase_requested_at,
                 tasks.context_cleared_at, task_nodes.pause_after, nodes.task_id —
                 свои ноды задачи, node_logs.decision_output_offset — место
                 решения в ответе, node_logs.error_message — причина
                 ошибки, LLM-прокси: провайдер, учётка и порядок аккаунтов,
                 расход окон, пороги пользователя, nodes.reasoning_effort,
                 tasks.current_llm_account_id, аккаунт, модель и уровень хода
                 в node_logs, доступ к GitLab API в git_credentials,
                 статусы до запуска, очередь и слоты задач, лимит
                 пользователя, ночное окно, tasks.chat_active,
                 templates.uploaded_file_paths, контроль лимитов:
                 статус awaiting_limit и поля ожидания задачи (в т. ч.
                 попытка ждущей ноды), старт окна
                 и стоимость хода аккаунта, сжатие при смене аккаунта,
                 бэкап в S3: настройки в system_settings и backup_runs,
                 таблица events, nodes.library_node_id и library_arguments,
                 индекс app_logs.created_at, repositories.default_branch,
                 категории задач
                 task_categories и tasks.category_id, архив задач:
                 статус archived, tasks.finished_at/archived_at/
                 archived_from_status, сроки архива и очистки у users;
                 сроки хранения: tasks.session_cleaned_at/
                 artifacts_cleaned_at, users.artifacts_retention_days,
                 system_settings.app_logs_retention_days, «Дейли»:
                 task_day_marks, daily_events, daily_plans,
                 daily_plan_templates, google_calendar_connections,
                 system_settings.day_start_time,
                 task_repositories.cloned_at,
                 git_credentials.ssh_known_hosts, users.session_version,
                 tasks.description_html — HTML описания из Jira для показа,
                 task_session_events — сброс контекста и новые сессии в ленте чата,
                 tasks.claimed_order_index — нода, выбранная оркестратором до записи node_logs,
                 system_settings.llm_switch_threshold_week_pct — порог недели,
                 system_settings.llm_compact_min_context_chars — минимум контекста для сжатия);
                 новые миграции пишут DDL
                 с IF [NOT] EXISTS, чтобы повторный запуск не падал
scripts/
  verify_sdk.py — точечная проверка claude-agent-sdk (не часть пайплайна
                приложения), запускать backend-venv'ом, см. раздел 4
  seed_admin_allowlist.py — заполняет `allowed_emails` email'ом первого
                администратора (запускается install.sh ДО первого входа —
                без этого войти в систему не может никто, раздел 19.1)
  migrate_claude_sessions.py — перенос истории сессий задач из каталогов
                прежних LLM-аккаунтов (`install.sh --update`/`--restore`,
                идемпотентен)
  seed_periodic_tasks.py  — заполняет `periodic_tasks` (раздел 16.2);
                запускается install.sh на шаге 8, до первого входа
                (`updated_by = NULL`), повторный запуск идемпотентен
  smoke_frontend_image.sh — собирает продовый образ фронтенда и проверяет
                SPA-фолбэк nginx (запускается в CI после make check)
  qa/          — стенд ручного E2E-тестирования (docs/qa_e2e_manual.md):
                stand.sh (.env из qa.env с VAPID-ключами,
                compose-проект tracker-qa, git-хост qa-git по SSH и мок
                qa-mocks в его сети, справочники, сертификат Caddy;
                env/seed/up/data/trust/merge/export/down), qa.env.example —
                шаблон настроек и секретов стенда (копия qa.env — в
                .gitignore), seed_qa_data.py — справочники и эталонный
                пайплайн, pipeline/ — скрипты его script-нод,
                mock_providers.py — мок Jira и GitLab API, git-server/ —
                образ git-хоста, seed/qa-calc — тестовый репозиторий
docs/        — техническая документация: ТЗ, implementation_plan.md (план
              реализации по этапам), migration.md (раздел 20.4 — процедура
              переноса на новый сервер), deployment.md (разделы 20.6–20.7 —
              подготовка сервера к автоматическому развёртыванию), qa_e2e_manual.md (ручное E2E-
              тестирование в браузере), remote_control_findings.md
              (верификация допущения раздела 6.3 и проверка LLM-прокси), design/ (HTML-референсы
              дашборда и страницы задачи), screen/ (скриншоты страницы задачи)
.github/     — workflows/ci.yml (PR и push в main; сборка образов раннеров →
              make check → smoke-тест образа фронтенда), workflows/deploy.yml
              (развёртывание после зелёного CI на main, раздел 20.7;
              scripts/verify_deployment.sh — проверка /api/health и
              index.html, откат на previous_ref), workflows/security.yml
              (pip-audit и npm audit — `make audit`; в PR, на main и раз в
              неделю, не обязательная проверка) и dependabot.yml; действия
              подключаются по SHA с версией в комментарии
              (tests/test_workflow_pins.py)
docker-compose.yml, docker-compose.prod.yml, .env.example — раздел 20.3 ТЗ
.mcp.json    — MCP-серверы для Claude Code (раздел 4 ниже)
.claude/commands/ — команды-промты /promt-* для работы в Claude Code
.playwright-mcp/  — сценарии и снимки Playwright MCP (в .gitignore)
```

## 4. Команды

TWG поставляется с `tracker-session`: версия, SHA-256 Linux-бинарников и ревизии
базовых навыков закреплены в `runners/tracker-session/twg.lock.json`. Проверка:
`bash scripts/smoke_twg_image.sh`. Личные доступы `/profile/twg` хранятся зашифрованными
в `twg_connections`; в контейнер передаются только для автора задачи. Пакет загружается
как SDK-плагин. Развёртывание, ограничения авторизации и обновления — `docs/twg-integration.md`.

Backend требует Python **3.12+** (создайте venv явно нужной версией, если
системный `python3` старее).

### Установка зависимостей
```bash
# backend
cd backend && python3.12 -m venv .venv && source .venv/bin/activate
pip install -c requirements.txt -e ".[dev]"
python -m pip check

# frontend
cd frontend && npm install
```

Python-зависимости, включая транзитивные и dev, закреплены в `backend/requirements.txt`.
Локальная установка и CI (`make check-backend`), а также backend-образ используют
этот файл как constraints; production устанавливает только runtime из `pyproject.toml`.
После изменения версий в `pyproject.toml` обновите lock-файл командой
`make backend-lock` (нужен uv), переустановите окружение и выполните связанные
проверки. `make backend-versions` показывает реально установленные версии;
CI печатает их также при неуспешном прогоне. Не выдавайте проверку старого venv
за проверку новой установки: для проверки обновлений используйте чистое окружение.

### Дев-сервер
```bash
# backend (FastAPI, автоперезагрузка)
cd backend && uvicorn main:app --reload

# Celery: периодические задачи, сессии задач и бэкапы (свои очереди), планировщик
cd backend && celery -A tasks.celery_app worker -Q celery -l info
cd backend && celery -A tasks.celery_app worker -Q sessions -O fair -l info
cd backend && celery -A tasks.celery_app worker -Q backups -c 1 -l info
cd backend && celery -A tasks.celery_app beat -l info

# шлюз сессий к LLM-прокси (нужны REDIS_URL, CLIPROXY_URL, CLIPROXY_API_KEY)
cd backend && python -m llm_gateway

# frontend (Vite)
cd frontend && npm run dev

# полный стек локально
docker compose up -d
```

### Единая проверка (лит + тайпчек + тесты, backend и frontend)
```bash
make check
```
Создаёт/актуализирует `backend/.venv` и `frontend/node_modules` при
необходимости, затем последовательно: `ruff check .` → `mypy .` → `pytest`
(backend; падает, если покрытие `services/` ниже 85%), `eslint .` → `tsc --noEmit` → `vitest run` (frontend). Падает с ненулевым кодом
на первой же ошибке. CI (`.github/workflows/ci.yml`) дополнительно перед
ней собирает образы раннеров, а после — запускает
`scripts/smoke_frontend_image.sh`.

### Уязвимости зависимостей
```bash
make audit   # pip-audit (backend с dev) и npm audit --audit-level=high
```
Не входит в `make check` и в обязательные проверки `main`: в CI её
запускает `.github/workflows/security.yml`. Транзитивную уязвимость сначала
закрывают `npm audit fix` без `--force` (меняет только lock), не ломая
закреплённые версии раздела 2.

### Тесты
```bash
cd backend && .venv/bin/pytest
cd frontend && npm test   # Vitest, один прогон; npm run test:watch — в режиме наблюдения
scripts/smoke_frontend_image.sh   # продовый образ фронтенда + SPA-маршруты
```
Backend-тестам нужен запущенный Docker: `conftest.py` сам поднимает
тестовые Postgres (порт 55432) и Redis (55379) в контейнерах, а тесты
script-нод запускают образы раннеров — их нужно собрать заранее (и
пересобирать после правок `runners/`):
```bash
docker build -t tracker-runner-python:latest runners/tracker-runner-python/
docker build -t tracker-runner-bash:latest runners/tracker-runner-bash/
docker build -t tracker-session:latest runners/tracker-session/
```
Тесты проверяют пользовательское поведение и рабочие сценарии библиотек,
а не закреплённые версии или приватные сигнатуры. Параметры стороннего API
проверяются через результат рабочего сценария, а не сами по себе. Согласованность зависимостей
проверяется штатным resolver и `pip check`; проверки данных, безопасности и
протоколов остаются обязательными.

### Линт
```bash
cd backend && .venv/bin/ruff check .
cd frontend && npm run lint
```

### Тайпчек
```bash
cd backend && .venv/bin/mypy .
cd frontend && npm run typecheck   # tsc --noEmit
```

### Миграции БД
```bash
cd backend && alembic revision --autogenerate -m "описание изменения"
cd backend && alembic upgrade head
```

### Вход в LLM-аккаунт (раздел 19.5)
Только из интерфейса: «LLM-аккаунты» → «Добавить» (пометка и провайдер) →
«Войти» — ссылка провайдера, после входа адрес, на который провайдер вернул
браузер, вставляется в диалог; затем выбираются модель и уровень рассуждений
по умолчанию. Токены хранит LLM-прокси (volume `cliproxy_data`), консоль
сервера не нужна. Состояние прокси и учёток — «Администрирование» →
«LLM-прокси».

### Обновление сервера (разделы 20.6–20.7)
```bash
deploy/install.sh --update [--ref <sha>] [--wait-idle <минуты>]
```
После зелёного CI на `main` это делает `.github/workflows/deploy.yml`
(подготовка сервера — `docs/deployment.md`).

### Доступ к файлам задач по SFTP (раздел 19.6)
Администратор назначает пользователю логин SFTP (`os_username`) в разделе
«Пользователи», пользователь добавляет SSH-ключ в профиле — инструкция с
отпечатком сервера там же. Подключение как диска:
```bash
sshfs -p 2222 <логин>@<домен>:/ ~/tracker -o reconnect
```

### Проверка claude-agent-sdk
```bash
backend/.venv/bin/python scripts/verify_sdk.py
```
Требует рабочего логина Claude Code на машине (использует уже
аутентифицированный CLI, отдельный API-ключ не нужен).

### MCP-серверы для Claude Code (`.mcp.json`)

`playwright`/`context7` работают без настройки. `postgres` (Postgres MCP Pro,
`crystaldba/postgres-mcp` через `uvx`) требует переменную окружения
`DATABASE_URI` в шелле перед запуском Claude Code (например, тестовый
Postgres из `backend/tests/conftest.py`:
`postgresql://tracker:testpass@localhost:55432/tracker`; у Postgres в
`docker-compose.yml` порт наружу не проброшен); без нужного
диапазона версий пакета зависает на несовместимой `mcp 2.x` — версия
0.3.0 явно закреплена через `uvx --with "mcp<2"`, это учтено в конфиге.

## 5. Соглашения по именованию

- **Python-файлы и модули** — `snake_case.py`.
- **Тесты backend** — `test_*.py`, зеркалят структуру `services/`/`api/`.
- **React-компоненты** — `PascalCase.tsx` (один компонент на файл).
- **React-хуки** — `useCamelCase.ts`.
- **Тесты frontend** — `*.test.tsx` / `*.test.ts` рядом с исходником.
- **Таблицы БД** — `snake_case`, во множественном числе (`tasks`, `node_logs`).
- **Enum-значения** — `snake_case` (`plain_prompt`, `awaiting_input`).
- **Celery-задачи** — `snake_case`, глагол в начале (`check_scheduled_tasks_for_autostart`).
- **Шаблонные переменные** — `{{namespace.field}}`, namespace в нижнем
  регистре (`task`, `node`, `env`, `session`), `{{env.VAR_NAME}}` — сама
  переменная в UPPER_SNAKE_CASE.
- **Код задачи** — любой текст без пробелов (например, `RR-12345` или ключ
  Jira), проверка — `services/task_codes.py`; рабочая ветка репозитория —
  `feature/<код>`.
- **Git-коммиты** — Conventional Commits (`feat:`, `fix:`, `chore:`, `docs:`,
  `refactor:`, `test:`, `ci:`), тема в повелительном наклонении, без точки в
  конце.

## 6. Критичные правила проекта (нельзя нарушать)

1. **Одна сессия — один запрос за раз.** Обращения через `AgentSession` к обоим SDK строго
   последовательны через mutex на уровне Celery-задачи; параллельные ручные
   запросы идут через FIFO-очередь `task_manual_request_queue`, а не
   параллельно. Единственное исключение — «Влить в текущий ход» (ТЗ 7.3):
   обычный текстовый промт из очереди уходит в уже идущий ход (статус
   запроса `injected`), а не начинает новый; исполняет его воркер
   (`services/prompt_injection.py`), слэш-команды, промты библиотеки и
   пересказы так не вливаются.
2. **Имя нативной слэш-команды передаётся буквально.** В настроенных
   аргументах нод и промтов библиотеки подставляются `{{task.*}}` общим
   механизмом с сохранением границ аргументов и без повторной интерпретации
   значений. Ручной ввод слэш-команд и аргументов в чате остаётся буквальным.

3. **MCP-сервер с состоянием обязан иметь изоляцию.** Сохранение
   `has_stateful_resource = true` с `isolation_mode = NULL`/`none` запрещено
   валидацией API. Общий persistent-профиль между задачами недопустим ни при
   каких обстоятельствах.
4. **Script-ноды — без сети и без лишних привилегий.** Контейнер запускается
   без сетевого доступа (без исключений), монтируются только директория
   репозиториев и каталог артефактов текущей задачи (read-write; из
   контейнера worker — подпутём volume, найденного через `docker inspect`),
   обязательны лимиты CPU/памяти,
   `--privileged` не используется. Переменные задачи передаются все; токен
   GitLab API — в учётных данных Git (`git_credentials`), а не переменная, и в
   контейнер не попадает. Пути задачи — в `TASK_REPOS_PATH` и
   `TASK_ARTIFACTS_PATH` (текст скрипта не шаблонизируется). Процесс
   Claude Code CLI — тоже в контейнере (`tracker-session`, ТЗ 19.3): только
   репозитории, артефакты и каталог сессии задачи, а также разрешённые
   разделы общей базы знаний только для чтения (запись — через встроенный MCP);
   (`CLAUDE_SESSIONS_ROOT/<код>`), окружение по белому списку (токен сессии
   вместо ключей провайдера), основная сеть — `llm_sessions`, где кроме
   контейнеров сессий лишь `llm-gateway` (к модели — только через него), с
   выходом в интернет для MCP-серверов; без `docker.sock`, ключей шифрования и
   внутренней сети production-сервисов. Для прямых тестов встроенный MCP
   `tracker-tests.prepare_environment` может подключить дополнительную внутреннюю
   сеть только текущей задачи с временными MySQL 8.0, PostgreSQL 16 и Redis 7.
   У сервисов нет host-портов и bind-монтирований; данные лежат в tmpfs.
   Подготовку и очистку сериализует блокировка задачи, которая удерживается
   до остановки фоновой операции, в том числе при отмене. Ошибка подготовки
   откатывает только новые ресурсы этой попытки. После проверок вызывается
   `cleanup_environment`; окружения без пульса воркера удаляет периодическая уборка.
   Если Compose-профиль отсутствует, разрешён прямой запуск штатных команд:
   отсутствие профиля не является блокером. Python-зависимости устанавливаются
   `tracker-prepare-python` в `.venv` из `uv.lock`; group `test` включается явно.
   V1 YAML-конфигурации `golangci-lint run` мигрируются штатным мигратором во
   временную копию с сохранением таймаута и путей; исходные файлы не меняются.
   Пропуски обязательных тестов из-за отсутствующих сервисов не считаются успехом.
   Git воркера не исполняет код из репозитория: без хуков, без системного и
   глобального конфига, локальный `.git/config` — по белому списку.
   Git по SSH проверяет ключ хоста (`git_credentials.ssh_known_hosts`):
   сохранённый — строго, до первого подключения запоминается (TOFU), новые
   ключи сервера приходят через `UpdateHostKeys` и сохраняются
   compare-and-swap; `StrictHostKeyChecking=no` недопустим.
5. **Очистка рабочей директории репозиториев — только в завершённом
   статусе** (`done`/`failed`/`archived`): кнопкой или по сроку автора
   `users.cleanup_repos_after_days` (`services/task_archive.py`, тот же код,
   что у кнопки). Другое автоматическое удаление запрещено. История сессии
   и артефакты удаляются автоматически только у задачи в `archived`
   (`services/task_retention.py`); для всех сроков 0 — бессрочно.
6. **Очистка контекста сессии (`clear_context`) запрещена**, пока существует
   хотя бы одна запись `node_logs` со статусом `running`/`awaiting_decision`.
7. **Retry применяется только к нодам пайплайна** (`trigger_type = pipeline`)
   и никогда — к запускам из библиотеки промтов или к решению «Доработать
   план».
8. **Секреты хранятся только зашифрованными**, ключ шифрования — вне БД
   (переменная окружения сервера). Значения скрыты в UI по умолчанию, в
   предпросмотре промта и в `node_logs.rendered_prompt` — замаскированы
   (`RenderedText.display`); в сессию уходит настоящее значение.
9. **Удаление вместо архивации запрещено** для: пайплайна, используемого хотя
   бы одной задачей; системного промта, привязанного хотя бы к одной задаче
   или выполняемого нодой пайплайна по ссылке (`nodes.library_node_id`).
   Разрешена только архивация. Ноду, которую использует задача,
   LLM-аккаунт, выбранный у задачи, и репозиторий, привязанный к любой
   задаче (`task_repositories` — её история), удалить нельзя — 409 (ТЗ 3.2);
   репозиторий активной задачи нельзя и переименовать.
10. **Создание `task_nodes` при привязке пайплайна — атомарно**, в одной
    транзакции вместе с `tasks.pipeline_id`; частичный снимок недопустим.
11. **Редактирование состава нод задачи** разрешено свободно только в
    статусах до запуска (`new`, `refining`, `defined`, `ready`,
    `night_worker`; там же пайплайн меняется — снимок заменяется целиком;
    после запуска — возвратом из `failed`/`done` в статус до запуска,
    `POST /tasks/{id}/status`); у запущенной задачи (`in_progress`, `paused`,
    `plan_review`, `awaiting_input`, `rebase_conflict`, `awaiting_limit`) —
    только для нод за границей начатых: `order_index` больше наибольшего у
    ноды с записью `node_logs` пайплайна в текущем прогоне (в
    `awaiting_limit` — и больше `limit_wait_order_index`; выбранная
    оркестратором нода без записи — `tasks.claimed_order_index`, он ставится
    под `lock_task`, как и правка состава), пока ничего не начато, доступны
    все (`services/task_status.run_started_frontier`);
    в `failed` — только для нод с `order_index >
    tasks.last_failed_order_index` и для ноды на самой точке перезапуска,
    если она не начинала выполняться в текущем прогоне (остановка на паузе
    после ноды ставит точку сразу за ней) (`services/task_nodes.py`,
    `PATCH /tasks/{id}/nodes/{task_node_id}`). Оркестратор поэтому
    перечитывает снимок нод перед каждой нодой и после контрольной точки и
    ищет следующую по записи `task_nodes`, а не по позиции
    (`services/pipeline_orchestrator.py`). По тем же правилам между
    нодами снимка вставляются, правятся и удаляются свои промты задачи
    (`nodes.task_id`, `POST`/`DELETE /tasks/{id}/nodes…`); своя нода с
    историей `node_logs` не удаляется. Отметка «пауза после»
    (`task_nodes.pause_after`) — управление прогоном, а не состав: меняется
    в любом статусе, после успеха ноды задача встаёт в `paused`.
12. **Celery-задачи обязаны быть идемпотентными**: проверка текущего
    состояния перед изменением, распределённая блокировка Redis (`SET NX` +
    TTL) для критичных операций (пуш в Git, обработка очереди ручных
    запросов, проход воркера очереди задач `services/task_dispatcher.py`).
    Push-уведомление отправляется только после фиксации однократного
    изменения состояния (compare-and-swap статуса и т. п.), а событие,
    которое может повториться, — под ключом `SET NX` с TTL (ТЗ 17.4).
    Асинхронное тело Celery-задачи запускается через
    `tasks/async_runner.run_with_fresh_pool`, а не голым `asyncio.run`:
    иначе вторая задача процесса получит соединение пула чужого event loop.
    У сессии задачи один владелец: ключ пульса ставится `SET NX` с
    токеном и продлевается/снимается только им; повторно доставленное
    продолжение ждёт освобождения ограниченное время и выходит без
    эффектов, `visibility_timeout` брокера больше этого ожидания.
13. **Покрытие тестами `backend/services/`** — не ниже 85%.
14. **Обычный переход в `done`** невозможен, пока хотя бы одна включённая нода
    пайплайна не имеет записи `node_logs` со статусом `success` в текущем
    прогоне. «Остановить» прерывает текущую ноду или промпт и оставляет задачу на паузе.
    Отдельное «Готово» завершает свободную паузу без оставшихся нод и автоматического пуша. После возврата из `failed`/`done` в статус до запуска записи
    раньше `tasks.reset_at` не считаются ни здесь, ни в точке перезапуска.
    Статусы до запуска меняет только пользователь
    (`services/task_queue.change_task_status_manually`), статусы выполнения —
    только система; `failed` слот параллельного запуска не освобождает.
    Переход в `failed` обязан зафиксировать `tasks.last_failed_order_index`
    (`order_index` упавшей ноды); все статусные переходы — через
    compare-and-swap текущего статуса в транзакции БД.
15. **Backend не обращается к содержимому Confluence-страниц** из поля
    `guide_url` — это ответственность LLM через MCP, не backend.
    Единственное исключение — импорт задачи Jira по ключу (раздел 15.6):
    по явному запросу пользователя и его личным токеном, только с сервера
    из `system_settings.jira_url` (адрес задаёт администратор).
16. **Сессией задачи управляет только её воркер** (`tasks/session_worker.py`).
    API не трогает сессию и не меняет статусы `in_progress`/`paused`
    напрямую: ручные промты кладёт в очередь, команды pause/resume/interrupt/stop —
    в Redis (`services/task_control.py`), и будит воркер сигналом. Воркер
    перед каждой нодой выполняет запрошенное переподключение моста, затем
    клонирует репозитории задачи, которых ещё нет в её каталоге (добавленные
    по ходу работы; о впервые склонированных агент получает служебное
    сообщение), выполняет запрошенный ребейз
    (`task_repositories.rebase_requested_at`)
    и обрабатывает конфликт ребейза, очередь ручных запросов FIFO и команды.
    На паузе очередь промптов выполняется без автоматического ребейза:
    запрошенный ребейз и проверка конфликта — после команды «Продолжить»,
    до следующей ноды и пуша; «Остановить» их не запускает. Это относится
    и к восстановлению паузы после сбоя воркера или ожидания лимита;
    статус `paused` — решение пользователя, см.
    `docs/implementation_plan.md`, п. 6. `claude.ai/code` — только для
    просмотра сессии: ввод в сессию идёт только через трекер (п. 8); через
    LLM-прокси мост недоступен (`remote_control_status = unavailable`) —
    его не проверяют и не переподключают.
    Задача, у которой пропал пульс сессии (`services/session_heartbeat.py`),
    после исчерпания попыток переходит в `failed` (ТЗ 6.6).
    В `awaiting_limit` и обратно задачу переводит воркер, пока держит пульс;
    у ждущей задачи воркера нет, поэтому «Остановить» и «Приостановить» в
    ожидании выполняет API (`services/limit_wait.py`, compare-and-swap).
    Чат в `refining` (ТЗ 14.4) — тоже только воркер, режим `chat_only`:
    ручные запросы без пайплайна, статус остаётся `refining` (ожидание
    ответа — через `awaiting_input`/`plan_review` и обратно), признак
    `tasks.chat_active` ставит и снимает только он
    (`services/refining_chat.py`); сбой чата или потеря его пульса
    возвращает задачу в `refining`, а не в `failed`. Перед новым проходом
    чата очищается команда управления предыдущим прогоном. Доставка задач
    очереди повторяется по сохранённому `queued`; `queued_only=true` запрещает
    позднему дублю перезапускать `failed`. Обновление с `--wait-idle` ждёт
    и активные чаты (`chat_active=true`).
17. **Режимы разрешений агента** (`services/plan_mode.py`, ТЗ 9): пока идёт
    этап планирования `plan_prompt`, правки запрещены. После любого принятия
    реализация идёт отдельным ходом той же ноды; успех ноды — после реализации.
    Сохранённый этап `node_logs.plan_execution` позволяет продолжить после сбоя.
    До реализации фиксируется ID сессии; успех требует структурированного
    результата `completed`, блокер или отсутствие результата останавливают ноду.
    `current_permission_mode =
    default` — каждое действие, требующее разрешения, ждёт «Разрешить» /
    «Запретить» в виджете; `NULL`/`acceptEdits` — автономная работа.
    Вопросы агента (`AskUserQuestion`) — в формате SDK: `questions[]` →
    `answers`.
18. **Всё, что попадает в путь или командную строку git, проверяется до
    использования**: код задачи (`services/task_codes.py`), `git_url`, имя
    репозитория и базовая ветка (`services/repository_validation.py`);
    позиционные аргументы git — после `--`.
19. **Трафик моделей — только через LLM-прокси** (ТЗ 19.7). Сессия ходит к
    модели через `llm-gateway` по токену сессии (`services/llm_routing.py`,
    в Redis — только sha256 токена), шлюз подставляет учётку, модель и
    уровень маршрута задачи. Токены OAuth провайдеров хранит только
    CLIProxyAPI (volume `cliproxy_data`), в БД — лишь имя учётки. Аккаунт
    каждого хода выбирает `services/account_router.py`
    (`services/llm_account_choice.py`): порог 5-часового окна из профиля
    автора и порог недельного расхода из системных настроек (98%, один для
    всех) не переступаются; если все аккаунты на
    пороге или исчерпаны, ход модели не начинается — задача ждёт сброса
    (`awaiting_limit`); ворота учитывают тип хода, скрипт и очистка
    контекста их не ждут, пересказ родителя ждёт вместе с задачей. Смена аккаунта на границе хода сжимает контекст
    (`/compact`, буквально) по переключателю профиля, кроме новой сессии и
    короткого контекста (минимум — в системных настройках);
    `tasks.current_llm_account_id` выставляет только воркер (compare-and-swap);
    сбрасывается лишь до запуска — возврат из `failed`/`done` в статус до
    запуска и смена стартового аккаунта.
    Конфигурацию прокси задаёт репозиторий (`deploy/cliproxy/`) — трекер не
    меняет её через management API.
20. **Миграция релиза только добавляет** (ТЗ 20.6): откат
    (`install.sh --update --ref`, автоматический — в `deploy.yml`)
    возвращает код и образы, а схема БД остаётся новой. Удаление и
    переименование столбцов, которыми пользуется предыдущая версия, — не
    раньше следующего релиза. Миграции с явным `backward_compatible = True`
    сохраняются установщиком в старом checkout как игнорируемые артефакты
    сборки: прежний Alembic должен знать текущую ревизию без downgrade.
    Неизвестные и не отмеченные совместимыми цепочки не допускаются.

### Корпоративные ресурсы через VPN

Корпоративные ресурсы из внешней конфигурации, подключаемые к Трекеру и его исполнителям,
направлять через существующий VPN `awcorp`. При добавлении нового домена
проверять его текущие DNS-адреса и фактический маршрут; недостающие IP-префиксы
добавлять в действующие маршруты и `AllowedIPs` серверного
`/etc/amnezia/amneziawg/awcorp.conf`, сохраняя прежние направления.
Общий маршрут сервера и маршрут SSH не переключать. Перед изменением сохранять
серверную резервную копию и обеспечивать откат; VPN без необходимости не
перезапускать. Ключи и полный приватный конфиг в репозиторий не копировать.
В репозитории фиксировать только общее правило, без доменов и IP-адресов, в
`docs/deployment.md`, раздел «Корпоративные ресурсы через VPN».
Шаблон домена не является маршрутом WireGuard: непрерывного автоматического
обновления DNS пока нет, при смене адресов маршруты нужно обновлять.

### Общая база знаний

Раздел `/knowledge` содержит общие файлы. Агент каждой задачи получает встроенный MCP `tracker-knowledge`: читать карту ресурсов через `list`/`read`, изменения сохранять через `write` с проверкой версии. Права соответствуют роли автора задачи и фиксируются при старте сессии. Хранилище не монтируется для прямой записи в контейнер — изменение проходит через серверное версионирование. Volume `knowledge` входит в резервные копии.

Слои базы знаний: `db/models/knowledge.py` — ORM, `db/queries/knowledge.py` — SQL без коммитов и бизнес-решений; `services/knowledge_objects.py` — объекты данных; `knowledge_storage.py` и `knowledge_projection.py` — файловое ядро; `knowledge_files.py` — правила файлов и версий; `knowledge_commands.py` — единые команды HTTP/MCP и завершение записи; `knowledge_admin.py` — управление разделами и сборка мусора; `knowledge_reader.py` — чтение и поиск; `api/schemas/knowledge.py` — схемы. Сборка мусора блокируется во время снятия дампа и архивирования; запись immutable-объектов защищена общей транзакционной блокировкой. Представления `views` не архивируются и восстанавливаются из метаданных и объектов.

### Восстановление задачи после ошибки

В `failed` чат заблокирован. `FailureRecoveryButton` использует общий
`components/common/actions/SplitActionButton`: выбор меняет действие, основная
часть запускает его. Повторный запуск повторяет сбойную ноду; «Продолжить дальше»
ставит `continue_failed_task` в очередь и открывает сессию в `paused`, отключив
только привязку действительно упавшей ноды текущего прогона. Ошибка подготовки
до ноды не пропускает её. На паузе доступны промты для исправления ошибки
без автоматического ребейза.
Обычное «Продолжить» сначала проверяет конфликт, затем запускает пайплайн.
API отвечает 202, переход выполняет воркер; метка ошибки защищает от старой
доставки. Общая кнопка поддерживает варианты оформления, единое наведение
и клавиатурный фокус. На мобильном и в `short` — иконки в строке,
в выпадающем списке — полный текст; часть со стрелкой — 32 px (ТЗ 4.52).

### Автор Git-коммитов

Профиль → «Аккаунт и безопасность» → «Автор Git-коммитов»:
`PUT /profile/git-identity`, `users.git_user_name` / `git_user_email`.
Оба поля задаются вместе или очищаются; fallback — AI Tracker / tracker@localhost.
Для репозиториев задачи применяется профиль `created_by`, через локальный
Git-конфиг при клонировании и между ходами. В контейнере резервная идентичность
задаётся файлом Git-конфига с меньшим приоритетом, без принудительных GIT_AUTHOR_*.
Очистка Git-конфига сохраняет user.name/user.email; настройки GPG/hooks/includes
по-прежнему запрещены. Профиль не переписывает историю коммитов.

### Репозитории в карточке задачи

Привязку можно удалить до запуска или в `failed`, без активного чата,
в том числе после клонирования. Файлы сохраняются; при повторной привязке
воркер использует существующий каталог и запрашивает ребейз на выбранную базу.
Поле «Базовая ветка» доступно в любом статусе кроме `done`/`archived`.
API только сохраняет запрос; git выполняет воркер между ходами, на паузе —
после «Продолжить». Завершение старого ребейза не снимает более новый запрос.

### Ресурсы тестовых прогонов

Тесты: общий бюджет допуска 3072 МиБ RAM + swap, до трёх параллельных прогонов.
Приложение, BuildKit и тестовые СУБД/Redis работают без CPU-квот; CPU shares —
относительный приоритет. PID/сетевая изоляция и политика памяти зависимостей
сохраняются. Профиль выбирает отдельный Compose либо контейнер сессии с явным
списком сервисов, без адаптеров по имени проекта. shared_services=false сохраняет
отказ от пула в контейнере сессии; Compose всегда отдельный. PYTEST_WORKERS и
параметры Django задаются репозиторием, без скрытых подстановок. При откате
публичный services сохраняется отдельно и удаляется из совместимого профиля;
внутренние снимки прогонов не меняются. Восстановление не затирает правки пользователя. Кеш сборки читается параллельно, публикация — только без активных
читателей. timeout_seconds — команда, preparation_timeout_seconds — отдельный
ограниченный бюджет подготовки (по умолчанию равен бюджету команды).
CPU throttling сохраняется существующим сборщиком метрик; недоступный счётчик —
null. Подробности и результаты проверок: docs/test-execution-performance-plan.md.


Подготовка и готовые проверки делят тот же бюджет и три слота без новых
воркеров. Холодную сборку одного репозитория подготавливает один допущенный
прогон; остальные ждут без ticket/контейнеров. Готовые образы, тёплый кеш и разные
репозитории допускаются в пределах общего бюджета. Сетевой сбой build даёт общую
паузу репозитория 5 с и не более одного инфраструктурного повтора; подтверждённый
таймаут скачивания uv учитывается, ошибки тестов/прав/OOM не повторяются.
Готовые проверки обходят заблокированную подготовку с прежним пределом трёх
успешных обходов. План и локальные доказательства: docs/test-build-preparation-plan.md.

### Восстановление тестового исполнителя

Подробности: `docs/test-resource-budget.md`, раздел «Восстановление инфраструктуры
и ранняя диагностика». Test-worker: RAM 640 МиБ, swap отдельно
числовым `memswap_limit: -1` в Compose, concurrency=3. Лёгкая служебная периодика —
60 с, stale heartbeat — 120 с; полный Docker-обход остаётся 15 мин.
Повтор registry-сетевого сбоя ограничен одной попыткой после очистки;
ошибки тестов не повторяются. OOM исполнителя подтверждается приростом cgroup-счётчика,
а не историческим Docker-флагом. Утраченный отчёт не превращает ci_error в passed.
Readonly pytest-помощник известных Python-профилей сохраняет раннюю диагностику;
команды и coverage репозиториев не упрощать ради зелёного результата.

### Уточнения в завершённом ходе планирования

При обязательном ручном принятии плана успешный текстовый ответ без ExitPlanMode
показывается как вопрос через общий виджет (`awaiting_input`). После ответа
планирование продолжается в той же попытке; принятие плана остаётся отдельным.
Пустой ответ или ошибка SDK сохраняют штатную обработку ошибок. Перед ожиданием
диспетчер завершает read-транзакцию; используется общий checkpoint вопросов и
отмена через ActiveNodeContext, без дополнительных воркеров или опроса модели.

### Язык документов и инструкции публикации

Промты и команды для агентов пишутся на английском, вывод пользователю — на русском.
Описательные Markdown-файлы ведутся на русском. При сокращении сохраняются все
правила, исключения, переменные и обязательные результаты; удаляются только повторы.

Перед каждым разрешённым push и после него выполняется
[политика управления CI Tracker](docs/ci-pipeline-policy.md).
Отменяются только подтверждённо устаревшие проверки предыдущих коммитов точной
ветки назначения push того же GitLab-проекта. Проверки других веток, опубликованного
SHA и защищённые операции сохраняются; отмена и новый CI подтверждаются чтением.
Без разрешения на push ревью и комментарии не разрешают отмену CI.
