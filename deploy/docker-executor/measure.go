package main

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
)

var fullID = regexp.MustCompile(`^[0-9a-f]{64}$`)

func (g *gateway) measurement(w http.ResponseWriter, r *http.Request) bool {
	if !strings.HasPrefix(r.URL.Path, "/tracker/") {
		return false
	}
	if g.role != "tests" {
		apiError(w, 403, "measurement is only available to test executor")
		return true
	}
	var result any
	if r.URL.Path == "/tracker/storage" && r.Method == "GET" {
		var st syscall.Statfs_t
		if err := syscall.Statfs("/docker-storage", &st); err != nil {
			apiError(w, 503, "Docker storage measurement unavailable")
			return true
		}
		result = map[string]uint64{"free_bytes": uint64(st.Bavail) * uint64(st.Bsize), "free_inodes": uint64(st.Ffree)}
	} else if r.URL.Path == "/tracker/memory" && r.Method == "POST" {
		body, err := readJSON(r)
		if err != nil {
			apiError(w, 400, "invalid measurement request")
			return true
		}
		ids := listValue(body, "ids")
		if len(ids) > 256 {
			apiError(w, 400, "too many containers")
			return true
		}
		rows := map[string]any{}
		for _, value := range ids {
			id, ok := value.(string)
			if !ok || !fullID.MatchString(id) {
				apiError(w, 400, "invalid container ID")
				return true
			}
			d, err := g.inspect("containers", id)
			if err != nil {
				apiError(w, 503, "container inspection unavailable")
				return true
			}
			if d == nil {
				apiError(w, 409, "container changed during measurement")
				return true
			}
			if !g.ownsContainer(d) && !g.isWorker(d) {
				apiError(w, 403, "container measurement is outside executor role")
				return true
			}
			if m, ok := cgroupMemory("/host-cgroup", id); ok {
				rows[id] = m
			}
		}
		result = rows
	} else {
		apiError(w, 404, "unknown measurement endpoint")
		return true
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(result)
	return true
}
func readCounter(dir, name string) (uint64, bool) {
	b, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		return 0, false
	}
	n, err := strconv.ParseUint(strings.TrimSpace(string(b)), 10, 64)
	return n, err == nil
}
func counters(dir, name string) map[string]uint64 {
	out := map[string]uint64{}
	b, err := os.ReadFile(filepath.Join(dir, name))
	if err != nil {
		return out
	}
	for _, line := range strings.Split(string(b), "\n") {
		parts := strings.Fields(line)
		if len(parts) != 2 {
			continue
		}
		if n, err := strconv.ParseUint(parts[1], 10, 64); err == nil {
			out[parts[0]] = n
		}
	}
	return out
}
func cgroupMemory(root, id string) (map[string]any, bool) {
	for _, sub := range []string{"system.slice/docker-" + id + ".scope", "docker/" + id, id, "memory/docker/" + id, "memory/system.slice/docker-" + id + ".scope"} {
		dir := filepath.Join(root, sub)
		ram, ok := readCounter(dir, "memory.current")
		if ok {
			swap, _ := readCounter(dir, "memory.swap.current")
			cpu := counters(dir, "cpu.stat")
			events := counters(dir, "memory.events")
			return map[string]any{"ram_bytes": ram, "swap_bytes": swap, "oom_kills": optionalCounter(events, "oom_kill"), "cpu_periods": optionalCounter(cpu, "nr_periods"), "cpu_throttled_periods": optionalCounter(cpu, "nr_throttled"), "cpu_throttled_usec": optionalCounter(cpu, "throttled_usec")}, true
		}
		if ram, ok = readCounter(dir, "memory.usage_in_bytes"); ok {
			total, ok := readCounter(dir, "memory.memsw.usage_in_bytes")
			swap := uint64(0)
			if ok && total > ram {
				swap = total - ram
			}
			return map[string]any{"ram_bytes": ram, "swap_bytes": swap}, true
		}
	}
	return nil, false
}

func optionalCounter(values map[string]uint64, key string) any {
	if n, ok := values[key]; ok {
		return n
	}
	return nil
}
