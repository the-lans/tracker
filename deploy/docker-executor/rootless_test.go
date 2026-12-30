package main

import (
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func rootlessBody() map[string]any {
	return map[string]any{
		"Image": rootlessImage, "User": "1000:1000", "Labels": map[string]any{"tracker.test_builder": taskID, "tracker.test_run": taskID}, "Cmd": []any{"--config", "/etc/tracker-buildkit/buildkit.toml"},
		"HostConfig": map[string]any{
			"NetworkMode": "tracker-check-11111111222243338444555555555555-build", "SecurityOpt": []any{"seccomp=unconfined"}, "MaskedPaths": []any{}, "ReadonlyPaths": []any{},
			"Mounts": []any{map[string]any{"Type": "volume", "Source": "tracker_task_repos", "Target": "/etc/tracker-buildkit", "ReadOnly": true, "VolumeOptions": map[string]any{"Subpath": "task/.tracker-test-runs/" + taskID}}},
		},
	}
}
func TestRootlessTemplateRejectsPrivilegeOverrides(t *testing.T) {
	for name, change := range map[string]func(map[string]any){
		"root-user":       func(b map[string]any) { b["User"] = "0" },
		"untrusted-image": func(b map[string]any) { b["Image"] = "attacker/image" },
		"arbitrary-shell": func(b map[string]any) { b["Entrypoint"] = []any{"sh"} },
		"injected-env":    func(b map[string]any) { b["Env"] = []any{"LD_PRELOAD=/evil"} },
		"privileged":      func(b map[string]any) { mapValue(b, "HostConfig")["Privileged"] = true },
		"host-network":    func(b map[string]any) { mapValue(b, "HostConfig")["NetworkMode"] = "host" },
		"host-pid":        func(b map[string]any) { mapValue(b, "HostConfig")["PidMode"] = "host" },
		"cap-add":         func(b map[string]any) { mapValue(b, "HostConfig")["CapAdd"] = []any{"SYS_ADMIN"} },
	} {
		t.Run(name, func(t *testing.T) {
			g, _ := fixture(t, "tests")
			b := rootlessBody()
			change(b)
			if g.validateBuilder(b) == nil {
				t.Fatal("unsafe rootless template accepted")
			}
		})
	}
}
func TestMeasurementsRejectUnownedContainersAndPaths(t *testing.T) {
	g, _ := fixture(t, "sessions")
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("GET", "/tracker/storage", nil))
	if w.Code != 403 {
		t.Fatal(w.Code)
	}
	g, _ = fixture(t, "tests")
	w = httptest.NewRecorder()
	g.ServeHTTP(w, requestJSON("POST", "/tracker/memory", map[string]any{"ids": []any{"../../etc/passwd"}}))
	if w.Code != 400 {
		t.Fatal(w.Code)
	}
}
func TestCgroupCountersIncludeSwapAndThrottling(t *testing.T) {
	root := t.TempDir()
	id := "1111111111111111111111111111111111111111111111111111111111111111"
	dir := filepath.Join(root, "system.slice", "docker-"+id+".scope")
	os.MkdirAll(dir, 0700)
	for file, value := range map[string]string{"memory.current": "1234", "memory.swap.current": "567", "cpu.stat": "nr_periods 10\nnr_throttled 2\nthrottled_usec 30\n", "memory.events": "oom_kill 1\n"} {
		os.WriteFile(filepath.Join(dir, file), []byte(value), 0600)
	}
	got, ok := cgroupMemory(root, id)
	if !ok || got["ram_bytes"] != uint64(1234) || got["swap_bytes"] != uint64(567) || got["oom_kills"] != uint64(1) || got["cpu_throttled_usec"] != uint64(30) {
		t.Fatal(got, ok)
	}
}

func TestApprovedRootlessBuilderTemplate(t *testing.T) {
	g, _ := fixture(t, "tests")
	b := rootlessBody()
	mapValue(b, "HostConfig")["MemorySwappiness"] = float64(-1)
	if err := g.validateBuilder(b); err != nil {
		t.Fatal(err)
	}
}
