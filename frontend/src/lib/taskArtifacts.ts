export function taskArtifactUrl(taskId: string, path: string): string {
  return `/api/tasks/${encodeURIComponent(taskId)}/artifacts/${path.split("/").map(encodeURIComponent).join("/")}`;
}
