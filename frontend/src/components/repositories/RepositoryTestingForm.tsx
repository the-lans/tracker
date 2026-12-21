import { GitlabTestingSettings } from "@/components/repositories/GitlabTestingSettings";
import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Label } from "@/components/ui/label";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useUpdateRepository } from "@/hooks/useRepositories";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";
import type { Repository, TestProfile } from "@/lib/types";

const DEFAULT_PROFILE: TestProfile = {
  compose_files: ["compose.yml"], service: "app", commands: {},
  environment: {}, timeout_seconds: 900, report_paths: [],
};
const CHECKS = [{ key: "lint", label: "Линтеры" }, { key: "unit", label: "Unit-тесты" },
  { key: "integration", label: "Интеграционные тесты" }];

export function RepositoryTestingForm({ repository }: { repository: Repository }) {
  const [profile, setProfile] = useState(repository.test_profile ?? DEFAULT_PROFILE);
  const [checkTab, setCheckTab] = useState("unit");
  const [files, setFiles] = useState(profile.compose_files.join("\n"));
  const [reports, setReports] = useState(profile.report_paths.join("\n"));
  const [requiredEnvironment, setRequiredEnvironment] = useState((profile.required_environment ?? []).join("\n"));
  const [failureCodes, setFailureCodes] = useState<Record<string, string>>(
    Object.fromEntries(Object.entries(profile.failure_exit_codes ?? {}).map(([key, codes]) => [key, codes.join(", ")])),
  );
  const [environment, setEnvironment] = useState(Object.entries(profile.environment).map(([k, v]) => `${k}=${v}`).join("\n"));
  const save = useUpdateRepository(repository.id);
  const project = useMutation<{ project_id: number }, Error, number>({
    mutationFn: async () => {
      const result = await api.post<{ project_id: number }>("/repositories/gitlab-project", {
        git_url: repository.git_url, git_credential_id: repository.git_credential_id,
      });
      if (!Number.isInteger(result?.project_id) || result.project_id < 1) {
        throw new Error("GitLab API не вернул действительный Project ID");
      }
      return result;
    },
    onSuccess: (result, expectedId) => setProfile(current => (
      current.gitlab && current.gitlab.project_id === expectedId
        ? { ...current, gitlab: { ...current.gitlab, project_id: result.project_id } }
        : current
    )),
    onError: toastError("Не удалось определить Project ID"),
  });
  const detect = useMutation({
    mutationFn: () => api.post<TestProfile>("/repositories/test-profile/detect", {
      git_url: repository.git_url, git_credential_id: repository.git_credential_id,
      branch: repository.default_branch,
      detect_gitlab: profile.gitlab === undefined,
    }),
    onSuccess: (value) => {
      setProfile({ ...value,
        ...(profile.full_runner === undefined ? {} : { full_runner: profile.full_runner }),
        gitlab: profile.gitlab === undefined ? value.gitlab : profile.gitlab });
      setFailureCodes(Object.fromEntries(Object.entries(value.failure_exit_codes ?? {}).map(([key, codes]) => [key, codes.join(", ")])));
      setFiles(value.compose_files.join("\n"));
      setReports(value.report_paths.join("\n"));
      setRequiredEnvironment((value.required_environment ?? []).join("\n"));
      setEnvironment(Object.entries(value.environment).map(([k, v]) => `${k}=${v}`).join("\n"));
      toast.success("Поля заполнены. Проверьте настройки и сохраните профиль");
    },
    onError: toastError("Не удалось заполнить профиль"),
  });
  function handleSave() {
    if (profile.gitlab && (!Number.isInteger(profile.gitlab.project_id) || profile.gitlab.project_id < 1)) {
      toast.error("Сначала определите Project ID через GitLab API"); return;
    }
    if (profile.gitlab && !profile.gitlab.configuration_version.trim()) {
      toast.error("Укажите версию конфигурации GitLab"); return;
    }
    const timeouts = [profile.timeout_seconds, profile.preparation_timeout_seconds];
    if (timeouts.some((value) => value != null && (!Number.isInteger(value) || value < 10 || value > 7200))) {
      toast.error("Таймаут должен быть целым числом от 10 до 7200 секунд"); return;
    }
    const finishing = profile.finalization_timeout_seconds ?? 300;
    if (!Number.isInteger(finishing) || finishing < 30 || finishing > 1800) {
      toast.error("Таймаут завершения должен быть от 30 до 1800 секунд"); return;
    }
    const requiredNames = requiredEnvironment.split("\n").map((name) => name.trim()).filter(Boolean);
    if (requiredNames.some((name) => !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name))) {
      toast.error("Укажите допустимые имена обязательных переменных"); return;
    }
    for (const [value, max] of [[profile.min_free_disk_mb ?? 0, 1048576], [profile.min_free_inodes ?? 0, 1000000000]]) {
      if (!Number.isInteger(value) || value < 0 || value > max) {
        toast.error("Некорректный порог свободного места или inodes"); return;
      }
    }
    const estimate = profile.memory_reservation_mb ?? 256;
    if (!Number.isInteger(estimate) || estimate < 128 || estimate > 1048576) {
      toast.error("Оценка памяти должна быть целым числом от 128 до 1048576 МиБ"); return;
    }
    const failureExitCodes: Record<string, number[]> = {};
    for (const [key, value] of Object.entries(failureCodes)) {
      const codes = value.trim() ? value.split(",").map((part) => Number(part.trim())) : [];
      if (value.trim() && (!/^\s*\d+(\s*,\s*\d+)*\s*$/.test(value) || codes.some((code) => code < 1 || code > 124))) {
        if (CHECKS.some(check => check.key === key)) setCheckTab(key);
        toast.error("Коды провала проверки задаются числами от 1 до 124 через запятую"); return;
      }
      failureExitCodes[key] = codes;
    }
    const variables: Record<string, string> = {};
    for (const line of environment.split("\n").filter((value) => value.trim())) {
      const separator = line.indexOf("=");
      if (separator < 1) { toast.error("Переменные задаются в формате ИМЯ=значение"); return; }
      variables[line.slice(0, separator).trim()] = line.slice(separator + 1);
    }
    save.mutate({ test_profile: {
      ...profile, required_environment: requiredNames, environment: variables, failure_exit_codes: failureExitCodes,
      start_dependencies: profile.local_runner === "session" ? {} : profile.start_dependencies,
      commands: Object.fromEntries(Object.entries(profile.commands).filter(([, value]) => value.trim())),
      compose_files: files.split("\n").map((value) => value.trim()).filter(Boolean),
      report_paths: reports.split("\n").map((value) => value.trim()).filter(Boolean),
    } }, { onSuccess: () => toast.success("Профиль тестирования сохранён"),
      onError: toastError("Не удалось сохранить профиль") });
  }
  return <div className="flex flex-col gap-3">
    <div><Label htmlFor="local-runner">Локальное окружение</Label>
      <Select value={profile.local_runner ?? "compose"}
        onValueChange={value => setProfile({ ...profile, local_runner: value as TestProfile["local_runner"] })}>
        <SelectTrigger id="local-runner"><SelectValue /></SelectTrigger>
        <SelectContent>
          <SelectItem value="compose">Отдельное окружение Compose</SelectItem>
          <SelectItem value="session">Контейнер сессии Tracker</SelectItem>
        </SelectContent>
      </Select>
      <p className="text-small text-text-3">Compose запускает сервисы репозитория отдельно для каждого прогона. В контейнере сессии команды используют установленные в его образе инструменты; необходимые подключения и подготовку задайте явно.</p>
    </div>
    {profile.local_runner === "session" && <fieldset className="space-y-2 rounded border border-border p-3">
      <legend className="px-1 text-sm font-bold text-text">Тестовые сервисы</legend>
      {(["postgres", "mysql", "redis"] as const).map(service => <div key={service} className="flex items-center gap-2">
        <Switch id={`test-service-${service}`} checked={(profile.services ?? []).includes(service)}
          onCheckedChange={checked => setProfile({ ...profile, services: checked
            ? [...(profile.services ?? []), service]
            : (profile.services ?? []).filter(value => value !== service) })} />
        <Label htmlFor={`test-service-${service}`}>{({ postgres: "PostgreSQL", mysql: "MySQL", redis: "Redis" })[service]}</Label>
      </div>)}
      <p className="text-small text-text-3">Для полного локального прогона Tracker подготовит изолированные подключения TEST_POSTGRES_DSN, TEST_MYSQL_DSN и TEST_REDIS_URL к выбранным сервисам. Если приложение использует другие имена переменных, задайте их в команде. Схему БД готовит команда тестов.</p>
    </fieldset>}
    {profile.local_runner !== "session" && <div><Label htmlFor="check-files">Compose-файлы</Label>
      <Textarea id="check-files" value={files} onChange={(e) => setFiles(e.target.value)} />
      <p className="text-small text-text-3">Тестовые Compose-файлы по порядку, каждый с новой строки. Они должны описывать зависимости, подключения и подготовку БД. Tracker не подставляет настройки конкретного репозитория.</p></div>}
    <div><Label htmlFor="check-memory-estimate">Оценка памяти прогона: RAM + swap, МиБ</Label>
      <Input id="check-memory-estimate" type="number" min={128} max={1048576}
        value={profile.memory_reservation_mb ?? 256}
        onChange={(e) => setProfile({ ...profile, memory_reservation_mb: Number(e.target.value) })} />
      <p className="text-small text-text-3">По умолчанию 256 МиБ. Стартовая оценка уточняется по истории и текущим замерам. Память приложения этим значением не ограничивается.</p>
    </div>
    <div><Label htmlFor="full-runner">Полный прогон тестов</Label>
      <Select value={profile.full_runner ?? "auto"}
        onValueChange={value => setProfile({ ...profile, full_runner: value as TestProfile["full_runner"] })}>
        <SelectTrigger id="full-runner"><SelectValue /></SelectTrigger>
        <SelectContent>
          <SelectItem value="auto">GitLab, при отсутствии TEST_ONLY — локально</SelectItem>
          <SelectItem value="gitlab">Только GitLab</SelectItem>
          <SelectItem value="local">Локально: TEST_ONLY отсутствует</SelectItem>
        </SelectContent>
      </Select>
      <p className="text-small text-text-3">Локально выполняются все настроенные unit-тесты и линтеры либо интеграционный набор. Для интеграционных тестов подготовьте зависимости. Падение тестов не переключает исполнитель.</p>
    </div>
    <GitlabTestingSettings value={profile.gitlab} detectingProject={project.isPending}
      onDetectProject={() => project.mutate(profile.gitlab?.project_id ?? 0)}
      onChange={gitlab => {
        setProfile({ ...profile, gitlab });
        if (gitlab && !profile.gitlab && gitlab.project_id === 0) project.mutate(0);
      }} />
    {profile.local_runner !== "session" && <div><Label htmlFor="check-service">Сервис выполнения</Label>
      <Input id="check-service" value={profile.service} onChange={(e) => setProfile({ ...profile, service: e.target.value })} /></div>}
    <div><Label htmlFor="check-workdir">Рабочая директория в контейнере</Label>
      <Input id="check-workdir" placeholder="Из настроек сервиса или образа"
        value={profile.working_directory ?? ""}
        onChange={(e) => setProfile({ ...profile, working_directory: e.target.value || null })} /></div>
    <fieldset className="min-w-0 space-y-3 rounded border border-border p-3">
      <legend className="px-1 text-sm font-bold text-text">Локальные проверки</legend>
      <Tabs value={checkTab} onValueChange={setCheckTab} className="min-w-0 space-y-3">
        <TabsList aria-label="Тип локальной проверки" className="flex w-full flex-wrap">
          {CHECKS.map(({ key, label }) => <TabsTrigger key={key} value={key} className="grow px-2">{label}</TabsTrigger>)}
        </TabsList>
    {CHECKS.map(({ key }) => <TabsContent key={key} value={key} className="space-y-3">
      <div><Label htmlFor={`check-${key}`}>Команда</Label>
      <Input id={`check-${key}`} placeholder={`sh /app/scripts/${key}.sh`} value={profile.commands[key] ?? ""}
        onChange={(e) => setProfile({ ...profile, commands: { ...profile.commands, [key]: e.target.value } })} /></div>
      {profile.local_runner !== "session" && <div className="my-2 flex items-center gap-2">
        <Switch id={`dependencies-${key}`} checked={profile.start_dependencies?.[key] ?? key !== "lint"}
          onCheckedChange={(checked) => setProfile({ ...profile, start_dependencies: {
            ...profile.start_dependencies, [key]: checked,
          } })} />
        <Label htmlFor={`dependencies-${key}`}>Запускать зависимости Compose</Label>
      </div>}
      <div><Label htmlFor={`failure-${key}`}>Коды провала проверки</Label>
      <Input id={`failure-${key}`} placeholder="Например: 1"
        value={failureCodes[key] ?? ""}
        onChange={(e) => setFailureCodes({ ...failureCodes, [key]: e.target.value })} />
      <p className="mt-1 text-small text-text-3">Коды от 1 до 124, которыми команда сообщает именно о провале проверки. Без настройки результат ненулевого завершения будет неопределённым.</p></div>
    </TabsContent>)}
      </Tabs>
    </fieldset>
    <div><Label htmlFor="check-environment">Переменные окружения</Label>
      <Textarea id="check-environment" value={environment} placeholder="POSTGRES_HOST=db"
        onChange={(e) => setEnvironment(e.target.value)} /></div>
    <div><Label htmlFor="check-timeout">Таймаут команды, секунды</Label>
      <Input id="check-timeout" type="number" min={10} max={7200} value={profile.timeout_seconds}
        onChange={(e) => setProfile({ ...profile, timeout_seconds: Number(e.target.value) })} /></div>
    <div><Label htmlFor="check-preparation-timeout">Таймаут подготовки, секунды</Label>
      <Input id="check-preparation-timeout" type="number" min={10} max={7200}
        placeholder={String(profile.timeout_seconds)} value={profile.preparation_timeout_seconds ?? ""}
        onChange={(e) => setProfile({ ...profile, preparation_timeout_seconds: e.target.value ? Number(e.target.value) : null })} />
      <p className="text-small text-text-3">Отдельный лимит для подготовки и сборки. По умолчанию равен таймауту команды.</p></div>
    <div><Label htmlFor="check-finalization-timeout">Таймаут завершения, секунды</Label>
      <Input id="check-finalization-timeout" type="number" min={30} max={1800}
        value={profile.finalization_timeout_seconds ?? 300}
        onChange={(e) => setProfile({ ...profile, finalization_timeout_seconds: Number(e.target.value) })} />
      <p className="text-small text-text-3">Общий бюджет диагностики, отчётов и первичной очистки.</p></div>
    <div><Label htmlFor="check-required-env">Обязательные переменные окружения</Label>
      <Textarea id="check-required-env" value={requiredEnvironment}
        onChange={(e) => setRequiredEnvironment(e.target.value)} />
      <p className="text-small text-text-3">Только имена, каждое с новой строки. Проверяются до сборки.</p></div>
    <div><Label htmlFor="check-free-disk">Минимум свободного места, МиБ</Label>
      <Input id="check-free-disk" type="number" min={0} max={1048576} value={profile.min_free_disk_mb ?? 0}
        onChange={(e) => setProfile({ ...profile, min_free_disk_mb: Number(e.target.value) })} /></div>
    <div><Label htmlFor="check-free-inodes">Минимум свободных inodes</Label>
      <Input id="check-free-inodes" type="number" min={0} max={1000000000} value={profile.min_free_inodes ?? 0}
        onChange={(e) => setProfile({ ...profile, min_free_inodes: Number(e.target.value) })} />
      <p className="text-small text-text-3">Нулевые пороги: проверяется только наличие свободных ресурсов.</p></div>
    <div><Label htmlFor="check-reports">Пути к отчётам</Label>
      <Textarea id="check-reports" value={reports} onChange={(e) => setReports(e.target.value)} />
      <p className="text-small text-text-3">Пути внутри репозитория. Отчёты сохранятся в файлах задачи.</p></div>
    <div className="flex flex-col gap-2 sm:flex-row sm:justify-between">
      <Button variant="secondary" disabled={detect.isPending || save.isPending} onClick={() => detect.mutate()}>
        {detect.isPending ? "Чтение репозитория…" : "Заполнить из репозитория"}
      </Button>
      <Button disabled={save.isPending || detect.isPending || (project.isPending && !!profile.gitlab) || !profile.service || !files.trim()} onClick={handleSave}>Сохранить</Button>
    </div>
  </div>;
}
