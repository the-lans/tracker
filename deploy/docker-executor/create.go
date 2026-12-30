package main

import (
	"fmt"
	"path"
	"strings"
)

func (g *gateway) validateCreate(b map[string]any, name string) error {
	labels := mapValue(b, "Labels")
	if stringValue(labels, "com.docker.compose.project") == g.cfg.Project {
		return denied("deployment service labels are reserved")
	}
	if !g.ownsCreate(name, labels) {
		return denied("container must have a Tracker task identity")
	}
	if err := allowFields(b, "Hostname Domainname User AttachStdin AttachStdout AttachStderr ExposedPorts Tty OpenStdin StdinOnce Env Cmd Healthcheck ArgsEscaped Image Volumes WorkingDir Entrypoint NetworkDisabled MacAddress OnBuild Labels StopSignal StopTimeout Shell HostConfig NetworkingConfig"); err != nil {
		return err
	}
	if active(b["OnBuild"]) {
		return denied("OnBuild is forbidden")
	}
	if stringValue(b, "Image") == "" {
		return denied("container image is required")
	}

	if g.isBuilder(b, name) {
		return g.validateBuilder(b)
	}
	h := mapValue(b, "HostConfig")
	if h == nil {
		return denied("HostConfig is required")
	}
	if err := allowFields(h, "Binds Mounts LogConfig NetworkMode AutoRemove CapDrop SecurityOpt Tmpfs ReadonlyRootfs Init ShmSize Memory MemorySwap MemoryReservation MemorySwappiness OomKillDisable OomScoreAdj CpuShares CpuPeriod CpuQuota NanoCpus CpusetCpus PidsLimit Ulimits BlkioWeight Dns DnsOptions DnsSearch ExtraHosts GroupAdd ConsoleSize RestartPolicy IpcMode CgroupnsMode Runtime MaskedPaths ReadonlyPaths"); err != nil {
		return err
	}
	for _, k := range []string{"MaskedPaths", "ReadonlyPaths"} {
		// null uses daemon defaults; [] explicitly disables those defaults.
		if v, ok := h[k]; ok && v != nil {
			return denied("custom kernel path visibility is forbidden")
		}
	}
	for k, allowed := range map[string][]string{
		"IpcMode": {"", "private"}, "CgroupnsMode": {"", "private"}, "Runtime": {"", "runc"},
	} {
		if !contains(allowed, stringValue(h, k)) {
			return denied("host namespace or runtime is forbidden")
		}
	}
	for _, value := range listValue(h, "SecurityOpt") {
		s, _ := value.(string)
		if !contains([]string{"no-new-privileges", "no-new-privileges=true", "no-new-privileges:true"}, s) {
			return denied("security profile override is forbidden")
		}
	}
	for _, value := range listValue(h, "ExtraHosts") {
		if strings.Contains(fmt.Sprint(value), "host-gateway") {
			return denied("host-gateway alias is forbidden")
		}
	}
	logConfig := mapValue(h, "LogConfig")
	if !contains([]string{"", "json-file", "local", "none"}, stringValue(logConfig, "Type")) {
		return denied("logging driver is forbidden")
	}
	if err := allowFields(mapValue(logConfig, "Config"), "max-size max-file compress"); err != nil {
		return err
	}
	if err := g.validateNetwork(stringValue(h, "NetworkMode")); err != nil {
		return err
	}
	networking := mapValue(b, "NetworkingConfig")
	if err := allowFields(networking, "EndpointsConfig"); err != nil {
		return err
	}
	for network, value := range mapValue(networking, "EndpointsConfig") {
		if err := g.validateNetwork(network); err != nil {
			return err
		}
		endpoint, ok := value.(map[string]any)
		if !ok {
			return denied("invalid endpoint configuration")
		}
		if err := allowFields(endpoint, "Aliases NetworkID"); err != nil {
			return err
		}
		if id := stringValue(endpoint, "NetworkID"); id != "" {
			d, err := g.inspect("networks", network)
			if err != nil {
				return err
			}
			if d == nil || stringValue(d, "Id") != id {
				return denied("endpoint network identity mismatch")
			}
		}
	}
	for _, v := range listValue(h, "Binds") {
		s, ok := v.(string)
		if !ok {
			return denied("invalid bind mount")
		}
		pieces := strings.Split(s, ":")
		if len(pieces) < 2 || len(pieces) > 3 {
			return denied("invalid bind mount")
		}
		// Shared data requires volume-subpath; host paths are forbidden.
		volume, err := g.inspect("volumes", pieces[0])
		if err != nil {
			return err
		}
		if volume == nil || !g.ownsNamed(pieces[0], mapValue(volume, "Labels")) {
			return denied("legacy mount is not an owned data volume")
		}
		if err := safeLocalVolume(volume); err != nil {
			return err
		}
		if len(pieces) == 3 && !contains([]string{"rw", "ro"}, pieces[2]) {
			return denied("mount options are forbidden")
		}
	}
	for _, v := range listValue(h, "Mounts") {
		m, ok := v.(map[string]any)
		if !ok {
			return denied("invalid mount")
		}
		if err := g.validateMount(m); err != nil {
			return err
		}
	}
	if g.role == "backup" {
		if stringValue(b, "Image") != g.cfg.BackupImage {
			return denied("backup verifier image is not allowed")
		}
		if len(listValue(h, "Mounts"))+len(listValue(h, "Binds")) > 0 || stringValue(h, "NetworkMode") != "none" {
			return denied("backup verifier must have no mounts and no network")
		}
	}
	return nil
}

func (g *gateway) validateNetwork(network string) error {
	if network == "none" {
		return nil
	}
	if g.role == "backup" {
		return denied("backup networking is forbidden")
	}
	if network == g.cfg.Project+"-llm-sessions" {
		return nil
	}
	d, err := g.inspect("networks", network)
	if err != nil {
		return err
	}
	if d != nil && g.ownsNamed(stringValue(d, "Name"), mapValue(d, "Labels")) {
		return nil
	}
	return denied("network is not a Tracker execution network")
}

func (g *gateway) validateMount(m map[string]any) error {
	if err := allowFields(m, "Type Source Target ReadOnly Consistency VolumeOptions BindOptions TmpfsOptions"); err != nil {
		return err
	}
	source, target := stringValue(m, "Source"), stringValue(m, "Target")
	if !strings.HasPrefix(target, "/") || path.Clean(target) != target {
		return denied("noncanonical mount target")
	}
	if stringValue(m, "Type") == "bind" {
		root := strings.TrimSuffix(g.cfg.Kubernetes, "/")
		if root != "" && m["ReadOnly"] == true && ((source == root+"/kubectl" && target == "/usr/local/bin/kubectl") || (source == root+"/config" && target == "/opt/tracker-kubernetes/config")) {
			if err := allowFields(mapValue(m, "BindOptions"), "CreateMountpoint"); err != nil {
				return err
			}
			return nil
		}
		return denied("host bind mount is forbidden")
	}
	if stringValue(m, "Type") != "volume" {
		return denied("unsupported mount type")
	}
	if active(m["BindOptions"]) || active(m["TmpfsOptions"]) {
		return denied("unexpected mount options")
	}
	opts := mapValue(m, "VolumeOptions")
	if err := allowFields(opts, "NoCopy Subpath"); err != nil {
		return err
	}
	volume, err := g.inspect("volumes", source)
	if err != nil {
		return err
	}
	if volume == nil {
		return denied("volume does not exist")
	}
	if err := safeLocalVolume(volume); err != nil {
		return err
	}
	if g.sharedVolume(source) {
		sub := stringValue(opts, "Subpath")
		if sub == "" || sub == "." || strings.HasPrefix(sub, "/") || path.Clean(sub) != sub || sub == ".." || strings.HasPrefix(sub, "../") || strings.ContainsAny(sub, "\\\x00") {
			return denied("shared volume requires a confined nonempty subpath")
		}
		if source == g.cfg.Project+"_knowledge" && m["ReadOnly"] != true {
			return denied("knowledge mounts must be read-only")
		}
		return nil
	}
	if !g.ownsNamed(source, mapValue(volume, "Labels")) {
		return denied("volume is outside this executor role")
	}
	return nil
}
func safeLocalVolume(d map[string]any) error {
	if stringValue(d, "Driver") != "local" || active(d["Options"]) {
		return denied("volume must use the local driver without options")
	}
	return nil
}
