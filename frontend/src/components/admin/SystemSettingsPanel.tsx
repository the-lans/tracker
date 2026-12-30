import { DiskSettingsFields } from "@/components/admin/DiskSettingsFields";
import { diskDrafts, parseDiskSettings } from "@/lib/diskSettings";
import { DeployTelegramCard } from "@/components/admin/DeployTelegramCard";
import { AgentActivitySettings } from "@/components/admin/AgentActivitySettings";
import { useState, type FormEvent, type ReactNode } from "react";
import { toast } from "sonner";
import { Card } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { IntegerSettingField } from "@/components/common/inputs/IntegerSettingField";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useSystemSettings, useUpdateSystemSettings } from "@/hooks/useAdmin";
import { errorMessage } from "@/lib/errors";
import { parseIntegerInRange } from "@/lib/integerInput";
import {
  MAX_LLM_COMPACT_MIN_CONTEXT_CHARS,
  MAX_LLM_THRESHOLD_PCT,
  MAX_RETENTION_DAYS,
  MIN_LLM_THRESHOLD_PCT,
  RETENTION_FOREVER,
  type SystemSettings,
} from "@/lib/types";
import { TimeField } from "@/components/common/inputs/TimeField";
import { apiClockTime, clockTime } from "@/lib/clockTime";
import { cn } from "@/lib/utils";
import { CARD_DIVIDER } from "@/styles/classes";
import { LoadingState } from "@/components/common/feedback/LoadingState";
import { SectionTitle } from "@/components/common/typography/SectionTitle";
import { AppLogsRetentionField } from "@/components/admin/AppLogsRetentionField";
import { LlmAccountsSettingsFields } from "@/components/admin/LlmAccountsSettingsFields";
import { IntegrationsCard } from "@/components/admin/IntegrationsCard";
import { BackupSettingsCard } from "@/components/admin/BackupSettingsCard";

type NumericField =
  | "default_timeout_seconds"
  | "default_max_retries"
  | "default_retry_base_delay_seconds";

const NUMERIC_FIELDS: Array<{ field: NumericField; label: string }> = [
  { field: "default_timeout_seconds", label: "Таймаут ноды без активности, сек." },
  { field: "default_max_retries", label: "Максимум попыток (retry)" },
  {
    field: "default_retry_base_delay_seconds",
    label: "Базовая задержка retry, сек.",
  },
];

type NightWindowField = "night_window_start" | "night_window_end";

const NIGHT_WINDOW_FIELDS: Array<{ field: NightWindowField; label: string }> = [
  { field: "night_window_start", label: "Начало" },
  { field: "night_window_end", label: "Конец" },
];

/** Группа полей формы под чертой: ночное окно, начало дня «Дейли». */
function SettingsFieldset({ legend, children }: { legend: string; children: ReactNode }) {
  return (
    <fieldset className={cn("mt-1 flex flex-col gap-2", CARD_DIVIDER)}>
      <legend className="text-body font-bold text-text">{legend}</legend>
      {children}
    </fieldset>
  );
}

function SettingsForm({ initial }: { initial: SystemSettings }) {
  const [values, setValues] = useState(initial);
  const [disk, setDisk] = useState(() => diskDrafts(initial));
  const update = useUpdateSystemSettings();
  const [testMemory, setTestMemory] = useState(String(initial.test_memory_budget_mb ?? 3072));
  const [testParallel, setTestParallel] = useState(String(initial.test_max_parallel_runs ?? 3));
  const [testCache, setTestCache] = useState(String(initial.test_build_cache_ttl_hours ?? 24));
  const testMemoryValue = parseIntegerInRange(testMemory, 1024, 1048576);
  const testParallelValue = parseIntegerInRange(testParallel, 1, 3);
  const testCacheValue = parseIntegerInRange(testCache, 1, 8760);
  const [testLogs, setTestLogs] = useState(String(initial.test_logs_retention_hours ?? 48));
  const testLogsValue = parseIntegerInRange(testLogs, 0, 8760);
  const [activityDraft, setActivityDraft] = useState(String(initial.agent_activity_limit_mb ?? 512));
  const activityLimit = parseIntegerInRange(activityDraft, 1, 1048576);
  const nightWindowEmpty =
    clockTime(values.night_window_start) === clockTime(values.night_window_end);
  // Черновик строкой: пустое поле не должно молча стать 0 — «бессрочно».
  const [appLogsDraft, setAppLogsDraft] = useState(String(initial.app_logs_retention_days));
  const appLogsDays = parseIntegerInRange(appLogsDraft, RETENTION_FOREVER, MAX_RETENTION_DAYS);
  const [weekThresholdDraft, setWeekThresholdDraft] = useState(
    String(initial.llm_switch_threshold_week_pct),
  );
  const weekThreshold = parseIntegerInRange(
    weekThresholdDraft,
    MIN_LLM_THRESHOLD_PCT,
    MAX_LLM_THRESHOLD_PCT,
  );
  const [compactMinDraft, setCompactMinDraft] = useState(
    String(initial.llm_compact_min_context_chars),
  );
  const compactMin = parseIntegerInRange(compactMinDraft, 0, MAX_LLM_COMPACT_MIN_CONTEXT_CHARS);

  const [historyDaysDraft, setHistoryDaysDraft] = useState(String(initial.chat_direct_history_days ?? 15));
  const historyDays = parseIntegerInRange(historyDaysDraft, 1, 3650);
  const [directDaysDraft, setDirectDaysDraft] = useState(String(initial.chat_hidden_direct_retention_days));
  const [threadDaysDraft, setThreadDaysDraft] = useState(String(initial.chat_hidden_thread_retention_days));
  const directDays = parseIntegerInRange(directDaysDraft, 1, 3650);
  const threadDays = parseIntegerInRange(threadDaysDraft, 1, 3650);

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const diskValues = parseDiskSettings(disk);
    if (!diskValues) return;
    if (!testMemoryValue.valid || !testParallelValue.valid || !testCacheValue.valid || !testLogsValue.valid) return;
    if (!activityLimit.valid || !appLogsDays.valid || !weekThreshold.valid || !compactMin.valid || !historyDays.valid || !directDays.valid || !threadDays.valid) return;
    update.mutate({
      ...values,
      ...diskValues,
      test_memory_budget_mb: testMemoryValue.value,
      test_max_parallel_runs: testParallelValue.value,
      test_build_cache_ttl_hours: testCacheValue.value,
      test_logs_retention_hours: testLogsValue.value,
      agent_activity_limit_mb: activityLimit.value,
      app_logs_retention_days: appLogsDays.value,
      chat_direct_history_days: historyDays.value,
      chat_hidden_direct_retention_days: directDays.value,
      chat_hidden_thread_retention_days: threadDays.value,
      llm_switch_threshold_week_pct: weekThreshold.value,
      llm_compact_min_context_chars: compactMin.value,
    }, {
      onSuccess: () => toast.success("Настройки сохранены"),
      onError: (error) =>
        toast.error(
          errorMessage(error, "Не удалось сохранить настройки"),
        ),
    });
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-3">
      <SettingsFieldset legend="Диск и хранение сессий">
        <DiskSettingsFields drafts={disk} onChange={setDisk} />
      </SettingsFieldset>
      <SettingsFieldset legend="Тестовые прогоны">
        <IntegerSettingField id="test_logs_retention_hours" label="Логи проверок после завершения задачи, ч"
          draft={testLogs} parsed={testLogsValue} min={0} max={8760} onChange={setTestLogs}
          hint="По умолчанию 48 часов. Очистка раз в час после завершения задачи и проверки. Итоги сохраняются; 0 — хранить бессрочно." />
        <IntegerSettingField id="test-memory" label="Бюджет допуска тестов: RAM + swap, МиБ" draft={testMemory}
          parsed={testMemoryValue} min={1024} max={1048576} onChange={setTestMemory}
          hint="3072 МиБ = 3 ГиБ RAM + swap. Учитываются приложения, БД, Redis, сборки и исполнитель. Бюджет управляет допуском новых прогонов, а не ограничивает память работающего приложения." />
        <IntegerSettingField id="test-parallel" label="Максимум параллельных прогонов" draft={testParallel}
          parsed={testParallelValue} min={1} max={3} onChange={setTestParallel}
          hint="Фактическая параллельность зависит от свободной памяти. Работающие проверки не прерываются при уменьшении бюджета." />
        <IntegerSettingField id="test-cache" label="Хранение неиспользуемого кэша сборок, ч" draft={testCache}
          parsed={testCacheValue} min={1} max={8760} onChange={setTestCache}
          hint="По умолчанию 24 часа. Кэш активной сборки не удаляется." />
      </SettingsFieldset>
      {NUMERIC_FIELDS.map(({ field, label }) => (
        <div key={field}>
          <Label htmlFor={field}>{label}</Label>
          <Input
            id={field}
            type="number"
            min={field === "default_retry_base_delay_seconds" ? 0 : 1}
            value={values[field]}
            onChange={(event) =>
              setValues((prev) => ({
                ...prev,
                [field]: Number(event.target.value),
              }))
            }
            required
          />
        </div>
      ))}
      {/* Раздел 14.4: окно ночного воркера; его начало задаёт расписание `dispatch_night_tasks`. */}
      <SettingsFieldset legend="Ночной воркер, МСК">
        <div className="flex flex-wrap gap-3">
          {NIGHT_WINDOW_FIELDS.map(({ field, label }) => (
            <TimeField
              key={field}
              id={field}
              label={label}
              value={clockTime(values[field])}
              onChange={(value) => setValues((prev) => ({ ...prev, [field]: apiClockTime(value) }))}
              required
            />
          ))}
        </div>
        <div className={nightWindowEmpty ? "text-small text-danger-text" : "text-small text-text-3"}>
          {nightWindowEmpty
            ? "Начало и конец окна должны различаться"
            : "В начале окна ночной воркер запускает задачи «Ночной воркер»; окно может переходить через полночь. Начатые ночью задачи после конца окна не прерываются."}
        </div>
      </SettingsFieldset>
      {/* Раздел 15.8: с этого времени по МСК начинается день «Дейли»; с ночным окном не связано. */}
      <SettingsFieldset legend="Дейли, МСК">
        <TimeField
          id="day_start_time"
          label="Начало дня"
          value={clockTime(values.day_start_time)}
          onChange={(value) => setValues((prev) => ({ ...prev, day_start_time: apiClockTime(value) }))}
          required
        />
        <div className="text-small text-text-3">
          Отметки, события и работа по задачам до этого времени относятся к предыдущему дню. Сохранённые отметки и ручные события не пересчитываются.
        </div>
      </SettingsFieldset>
      <LlmAccountsSettingsFields
        week={{ draft: weekThresholdDraft, parsed: weekThreshold, onChange: setWeekThresholdDraft }}
        compact={{ draft: compactMinDraft, parsed: compactMin, onChange: setCompactMinDraft }}
      />
      <SettingsFieldset legend="Чаты">
        <IntegerSettingField id="chat_direct_history_days" label="Личная переписка за последние, дн."
          draft={historyDaysDraft} parsed={historyDays} min={1} max={3650} onChange={setHistoryDaysDraft}
          hint="По умолчанию 15 дней. Более старые сообщения скрыты и не передаются модели; сохранённая история не удаляется." />
        <IntegerSettingField id="chat_hidden_direct_retention_days" label="История скрытых личных чатов, дн."
          draft={directDaysDraft} parsed={directDays} min={1} max={3650} onChange={setDirectDaysDraft}
          hint="По умолчанию 15 дней. Старые сообщения и связанные файлы удаляются; контекст модели начинается заново." />
        <IntegerSettingField id="chat_hidden_thread_retention_days" label="Удаление скрытых тредов через, дн."
          draft={threadDaysDraft} parsed={threadDays} min={1} max={3650} onChange={setThreadDaysDraft}
          hint="По умолчанию 30 дней с момента скрытия. При новом упоминании загрузится доступная история Slack. Локальные обсуждения, черновики и файлы не восстанавливаются." />
        <p className="text-small text-text-3">Очистка выполняется ежедневно. Активная генерация и незавершённая отправка откладывают удаление.</p>
      </SettingsFieldset>
      <AgentActivitySettings draft={activityDraft} onChange={setActivityDraft} />
      <AppLogsRetentionField draft={appLogsDraft} parsed={appLogsDays} onChange={setAppLogsDraft} />
      <div>
        <Button
          type="submit"
          disabled={
            !testMemoryValue.valid || !testParallelValue.valid || !testCacheValue.valid ||
            update.isPending ||
            nightWindowEmpty ||
            !activityLimit.valid ||
            !appLogsDays.valid ||
            !testLogsValue.valid ||
            !weekThreshold.valid ||
            !compactMin.valid ||
            !historyDays.valid ||
            !directDays.valid ||
            !threadDays.valid
          }
        >
          Сохранить
        </Button>
      </div>
    </form>
  );
}

/** Общие параметры выполнения, ночное окно, начало дня «Дейли», срок журнала, интеграции и бэкап в S3. */
export function SystemSettingsPanel() {
  const { data: settings, isLoading } = useSystemSettings();

  return (
    <div className="flex flex-col gap-2">
      <SectionTitle>
        Системные настройки
      </SectionTitle>
      <Card className="text-body text-text-2">
        <div className="mb-3 text-small text-text-3">
          Таймаут действует для всех запросов и нод, повторы — только для нод пайплайна. Для обращения к модели срок идёт от последней активности хода (ответ, вызов или результат инструмента), для скрипта — от запуска. Изменения применяются со следующего запуска.
        </div>
        {isLoading && <LoadingState />}
        {settings && <SettingsForm initial={settings} />}
      </Card>
      <IntegrationsCard />
      <DeployTelegramCard />
      <BackupSettingsCard />
    </div>
  );
}
