package main

import (
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestUnavailableCountersAreNullNotZero(t *testing.T) {
	root := t.TempDir()
	id := strings.Repeat("a", 64)
	dir := filepath.Join(root, "docker", id)
	os.MkdirAll(dir, 0700)
	os.WriteFile(filepath.Join(dir, "memory.current"), []byte("123"), 0600)
	values, ok := cgroupMemory(root, id)
	if !ok {
		t.Fatal("memory measurement missing")
	}
	raw, _ := json.Marshal(values)
	for _, key := range []string{"cpu_periods", "cpu_throttled_periods", "cpu_throttled_usec", "oom_kills"} {
		if values[key] != nil {
			t.Fatalf("missing %s is %v: %s", key, values[key], raw)
		}
	}
	os.WriteFile(filepath.Join(dir, "cpu.stat"), []byte("nr_throttled 0\nthrottled_usec invalid\n"), 0600)
	os.WriteFile(filepath.Join(dir, "memory.events"), []byte("oom_kill 0\n"), 0600)
	values, _ = cgroupMemory(root, id)
	if values["cpu_throttled_periods"] != uint64(0) || values["oom_kills"] != uint64(0) {
		t.Fatal("real zero was lost", values)
	}
	if values["cpu_throttled_usec"] != nil {
		t.Fatal("invalid counter became zero")
	}
}
func TestMeasurementDistinguishesDisappearanceAndForbidden(t *testing.T) {
	g, _ := fixture(t, "tests")
	for _, tc := range []struct {
		id     string
		status int
	}{{strings.Repeat("a", 64), 409}, {strings.Repeat("b", 64), 403}, {strings.Repeat("c", 64), 503}} {
		w := httptest.NewRecorder()
		g.ServeHTTP(w, requestJSON("POST", "/tracker/memory", map[string]any{"ids": []any{tc.id}}))
		if w.Code != tc.status {
			t.Fatal(tc.status, w.Code, w.Body.String())
		}
	}
}
