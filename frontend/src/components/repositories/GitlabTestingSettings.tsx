import { Input, Textarea } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { GitlabTestConfig } from "@/lib/types";

const DEFAULT_JOBS: GitlabTestConfig["jobs"] = {
  preparation: ["build:test"], unit: ["test:unit"], lint: ["lint"], integration: ["test:integration"],
};
const GROUPS = [
  { key: "preparation", label: "Подготовка" }, { key: "lint", label: "Линтеры" },
  { key: "unit", label: "Unit-тесты" }, { key: "integration", label: "Интеграционные тесты" },
] as const;

export function GitlabTestingSettings({ value, onChange, onDetectProject, detectingProject }: {
  value: GitlabTestConfig | null | undefined;
  onChange: (value: GitlabTestConfig | null) => void;
  onDetectProject: () => void;
  detectingProject: boolean;
}) {
  const update = (patch: Partial<GitlabTestConfig>) => value && onChange({ ...value, ...patch });
  return <fieldset className="min-w-0 space-y-3 rounded border border-border p-3">
    <legend className="px-1 text-sm font-bold text-text">Полные проверки в GitLab</legend>
    <div className="flex items-center gap-2">
      <Switch id="gitlab-tests" checked={!!value} onCheckedChange={enabled => onChange(enabled ? {
        project_id: 0, configuration_version: "", jobs: { ...DEFAULT_JOBS },
        test_only_jobs: { ...DEFAULT_JOBS },
      } : null)} />
      <Label htmlFor="gitlab-tests">Использовать существующие runners</Label>
    </div>
    {value && <>
      <div><Label htmlFor="gitlab-project-id">Project ID</Label>
        <Input id="gitlab-project-id" readOnly className="bg-surface-2 font-mono" value={value.project_id > 0 ? value.project_id : ""} placeholder="Определяется автоматически" />
        <p className="mt-1 text-small text-text-3">Получается из GitLab API по Git URL репозитория.</p>
        <Button type="button" variant="secondary" className="mt-2" disabled={detectingProject} onClick={onDetectProject}>
          {detectingProject ? "Определение Project ID…" : "Определить автоматически"}
        </Button>
      </div>
      <Tabs defaultValue="normal" className="min-w-0 space-y-3">
        <TabsList aria-label="Тип GitLab pipeline" className="grid w-full grid-cols-2">
          <TabsTrigger value="normal" className="min-w-0 px-2">Обычные jobs</TabsTrigger>
          <TabsTrigger value="test-only" className="min-w-0 px-2">TEST_ONLY</TabsTrigger>
        </TabsList>
        <TabsContent value="normal" className="space-y-3">
      {GROUPS.map(({ key, label }) => <div key={key}>
        <Label htmlFor={`gitlab-jobs-${key}`}>{label}</Label>
        <Textarea id={`gitlab-jobs-${key}`} value={(value.jobs[key] ?? DEFAULT_JOBS[key] ?? []).join("\n")}
          onChange={event => update({ jobs: { ...value.jobs, [key]: event.target.value.split("\n").map(name => name.trim()).filter(Boolean) } })} />
      </div>)}
        </TabsContent>
        <TabsContent value="test-only" className="space-y-3">
          <div><Label htmlFor="gitlab-config-version">Версия конфигурации проверки</Label><Input id="gitlab-config-version" value={value.configuration_version} onChange={event => update({ configuration_version: event.target.value })} /></div>
          <div><Label htmlFor="gitlab-test-timeout">Таймаут полного прогона, секунды</Label><Input id="gitlab-test-timeout" type="number" min="60" max="86400" value={value.timeout_seconds ?? 7200} onChange={event => update({ timeout_seconds: Number(event.target.value) })} /></div>
      {GROUPS.map(({ key, label }) => <div key={`test-only-${key}`}>
        <Label htmlFor={`gitlab-test-only-jobs-${key}`}>{label}</Label>
        <Textarea id={`gitlab-test-only-jobs-${key}`} value={(value.test_only_jobs?.[key] ?? DEFAULT_JOBS[key] ?? []).join("\n")}
          onChange={event => update({ test_only_jobs: { ...(value.test_only_jobs ?? DEFAULT_JOBS), [key]: event.target.value.split("\n").map(name => name.trim()).filter(Boolean) } })} />
      </div>)}
        </TabsContent>
      </Tabs>
      <p className="text-small text-text-3">Точные имена jobs, по одному на строку. Обычные и TEST_ONLY pipelines используют отдельные соответствия. Пустая группа отключает набор для выбранного типа pipeline. Для совпадения версий инструментов используйте штатные GitLab-проверки; точечные команды общего образа Tracker могут отличаться от CI. Токен берётся из учётных данных Git.</p>
    </>}
  </fieldset>;
}
