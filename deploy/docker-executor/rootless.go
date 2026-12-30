package main

import (
	"encoding/json"
	"strings"
)

const rootlessImage = "moby/buildkit@sha256:0d706fe3ed5604c894881c3c2b15a15f786f90520c3e40d3954b93c03db52585"

func (g *gateway) isBuilder(b map[string]any, name string) bool {
	id := stringValue(mapValue(b, "Labels"), "tracker.test_builder")
	return g.role == "tests" && uuidValue.MatchString(id) && name == "buildx_buildkit_tracker-check-"+strings.ReplaceAll(id, "-", "")+"0"
}

func (g *gateway) validateBuilder(b map[string]any) error {
	if err := allowFields(b, "Hostname User AttachStdin AttachStdout AttachStderr OpenStdin StdinOnce Image Cmd Labels HostConfig NetworkingConfig"); err != nil {
		return err
	}
	if err := allowFields(mapValue(b, "NetworkingConfig"), "EndpointsConfig"); err != nil {
		return err
	}
	if stringValue(b, "Image") != rootlessImage || stringValue(b, "User") != "1000:1000" {
		return denied("rootless builder identity is fixed")
	}
	if active(b["Entrypoint"]) || active(b["Env"]) {
		return denied("rootless builder startup cannot be overridden")
	}
	raw, _ := json.Marshal(b["Cmd"])
	if string(raw) != `["--config","/etc/tracker-buildkit/buildkit.toml"]` {
		return denied("rootless builder command is fixed")
	}
	h := mapValue(b, "HostConfig")
	logConfig := mapValue(h, "LogConfig")
	if !contains([]string{"", "json-file", "local", "none"}, stringValue(logConfig, "Type")) {
		return denied("rootless builder log driver is fixed")
	}
	if err := allowFields(mapValue(logConfig, "Config"), "max-size max-file compress"); err != nil {
		return err
	}

	if err := allowFields(h, "Mounts LogConfig NetworkMode AutoRemove SecurityOpt ShmSize Memory MemorySwap MemoryReservation MemorySwappiness OomScoreAdj CpuShares CpuPeriod CpuQuota NanoCpus PidsLimit ConsoleSize RestartPolicy IpcMode CgroupnsMode Runtime MaskedPaths ReadonlyPaths"); err != nil {
		return err
	}
	for k, options := range map[string][]string{"IpcMode": {"", "private"}, "CgroupnsMode": {"", "private"}, "Runtime": {"", "runc"}} {
		if !contains(options, stringValue(h, k)) {
			return denied("rootless builder namespace is fixed")
		}
	}
	opts := listValue(h, "SecurityOpt")
	if len(opts) != 1 || opts[0] != "seccomp=unconfined" {
		return denied("unexpected rootless builder security options")
	}
	// Docker CLI expands systempaths=unconfined into these two empty arrays.
	for _, k := range []string{"MaskedPaths", "ReadonlyPaths"} {
		if v, ok := h[k]; !ok || v == nil || len(listValue(h, k)) != 0 {
			return denied("rootless builder requires its documented process sandbox")
		}
	}
	id := stringValue(mapValue(b, "Labels"), "tracker.test_builder")
	if stringValue(h, "NetworkMode") != "tracker-check-"+strings.ReplaceAll(id, "-", "")+"-build" {
		return denied("rootless builder requires its own build network")
	}
	if err := g.validateNetwork(stringValue(h, "NetworkMode")); err != nil {
		return err
	}
	mounts := listValue(h, "Mounts")
	if len(mounts) != 1 {
		return denied("rootless builder requires exactly its read-only run directory")
	}
	m, ok := mounts[0].(map[string]any)
	if !ok {
		return denied("invalid rootless builder mount")
	}
	if stringValue(m, "Type") != "volume" || stringValue(m, "Source") != g.cfg.Project+"_task_repos" || stringValue(m, "Target") != "/etc/tracker-buildkit" || m["ReadOnly"] != true || !strings.HasSuffix(stringValue(mapValue(m, "VolumeOptions"), "Subpath"), "/.tracker-test-runs/"+id) {
		return denied("rootless builder mount is outside its run")
	}
	if err := g.validateMount(m); err != nil {
		return err
	}
	// NetworkingConfig supplied by docker run may only name this same network.
	for network, v := range mapValue(mapValue(b, "NetworkingConfig"), "EndpointsConfig") {
		if network != stringValue(h, "NetworkMode") {
			return denied("extra rootless builder network is forbidden")
		}
		ep, ok := v.(map[string]any)
		if !ok {
			return denied("invalid rootless builder endpoint")
		}
		if err := allowFields(ep, "Aliases"); err != nil {
			return err
		}
	}
	return nil
}
