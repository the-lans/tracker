import { Input, Textarea } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Label } from "@/components/ui/label";
import type { GitlabTestConfig } from "@/lib/types";

const PROJECTS: Record<string, number> = {
  "master-api": 8, "shop-service": 33, "game-api-go": 77, "push-service": 10,
  "push-panel": 73, "analytics-ingest-service": 70, "omp-agent": 59, "omp-info-service": 7,
};
const GROUPS = [
  { key: "preparation", label: "Подготовка" }, { key: "lint", label: "Линтеры" },
  { key: "unit", label: "Unit-тесты" }, { key: "integration", label: "Интеграционные тесты" },
] as const;

export function GitlabTestingSettings({ repositoryName, value, onChange }: {
  repositoryName: string; value: GitlabTestConfig | null | undefined;
  onChange: (value: GitlabTestConfig | null) => void;
}) {
  const update = (patch: Partial<GitlabTestConfig>) => value && onChange({ ...value, ...patch });
  return <fieldset className="min-w-0 space-y-3 rounded border border-border p-3">
    <legend>Полные проверки в GitLab</legend>
    <div className="flex items-center gap-2">
      <Switch id="gitlab-tests" checked={!!value} onCheckedChange={enabled => onChange(enabled ? {
        project_id: PROJECTS[repositoryName] ?? 0, configuration_version: "test-only-v1.8.0",
        jobs: { preparation: ["build:test"], unit: ["test:unit"], lint: ["lint"], integration: repositoryName === "omp-info-service" ? [] : ["test:integration"] },
      } : null)} />
      <Label htmlFor="gitlab-tests">Использовать существующие runners</Label>
    </div>
    {value && <>
      <div><Label htmlFor="gitlab-project-id">Project ID</Label><Input id="gitlab-project-id" type="number" min="1" value={value.project_id} onChange={event => update({ project_id: Number(event.target.value) })} /></div>
      <div><Label htmlFor="gitlab-config-version">Версия конфигурации проверки</Label><Input id="gitlab-config-version" value={value.configuration_version} onChange={event => update({ configuration_version: event.target.value })} /></div>
      <div><Label htmlFor="gitlab-test-timeout">Таймаут полного прогона, секунды</Label><Input id="gitlab-test-timeout" type="number" min="60" max="86400" value={value.timeout_seconds ?? 7200} onChange={event => update({ timeout_seconds: Number(event.target.value) })} /></div>
      {GROUPS.map(({ key, label }) => <div key={key}>
        <Label htmlFor={`gitlab-jobs-${key}`}>Jobs: {label}</Label>
        <Textarea id={`gitlab-jobs-${key}`} value={(value.jobs[key] ?? ["build:test"]).join("\n")}
          onChange={event => update({ jobs: { ...value.jobs, [key]: event.target.value.split("\n").map(name => name.trim()).filter(Boolean) } })} />
      </div>)}
      <p className="text-small text-text-3">Точные имена обязательных jobs, по одному на строку. Пустая группа означает отсутствие набора. Точечные команды остаются в Tracker. Токен берётся из учётных данных Git.</p>
    </>}
  </fieldset>;
}
