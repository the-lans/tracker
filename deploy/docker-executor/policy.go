package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"path"
	"regexp"
	"strings"
)

var versionPrefix = regexp.MustCompile(`^/v[0-9]+\.[0-9]+/`)
var runName = regexp.MustCompile(`^tracker-check-[0-9a-f]{32}([-_].+)?$`)
var uuidValue = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
var imageParser = regexp.MustCompile(`^tracker-image-profile-[0-9a-f]{32}$`)

func apiPath(raw string) string { return versionPrefix.ReplaceAllString(raw, "/") }
func denied(s string) error     { return fmt.Errorf("%s", s) }

func (g *gateway) authorize(r *http.Request) error {
	p := apiPath(r.URL.Path)
	// The upstream must see the exact same decoded path as the policy.
	if path.Clean(p) != p || strings.ContainsAny(p, "\\\x00\r\n") {
		return denied("noncanonical API path")
	}
	if (r.Method == "GET" || r.Method == "HEAD") && (p == "/_ping" || p == "/version" || p == "/info") {
		return nil
	}
	if r.Method == "GET" {
		switch p {
		case "/containers/json", "/images/json", "/networks", "/volumes":
			return nil // response filtered below
		case "/events":
			if g.role == "maintenance" && r.URL.Query().Get("until") != "" {
				return nil
			}
		case "/system/df":
			if g.role == "maintenance" {
				return nil
			}
		}
	}
	if g.role == "maintenance" && r.Method == "POST" && p == "/build/prune" {
		// Build cache has no host privileges; pruning never deletes running containers.
		return nil
	}
	if g.role == "maintenance" && r.Method == "POST" && p == "/containers/prune" {
		var filters map[string][]string
		if json.Unmarshal([]byte(r.URL.Query().Get("filters")), &filters) != nil {
			return denied("scoped prune filters are required")
		}
		if !contains(filters["label!"], "com.docker.compose.project") {
			return denied("prune must exclude every Compose service")
		}
		if !contains(filters["label"], "tracker.task") && !contains(filters["label"], "tracker.task_code") {
			return denied("prune must require a Tracker task label")
		}
		if len(filters["until"]) != 1 || filters["until"][0] == "" {
			return denied("prune must have an age limit")
		}
		return nil
	}

	if p == "/containers/create" && r.Method == "POST" {
		body, err := readJSON(r)
		if err != nil {
			return err
		}
		return g.validateCreate(body, r.URL.Query().Get("name"))
	}
	parts := strings.Split(strings.TrimPrefix(p, "/"), "/")
	if len(parts) >= 2 && parts[0] == "containers" {
		d, err := g.inspect("containers", parts[1])
		if err != nil {
			return err
		}
		// Preserve Docker's normal 404 for absent resources; never forward a mutation
		// against an unknown name (it could be created between inspection and proxying).
		if d == nil {
			if r.Method == "GET" && len(parts) == 3 && parts[2] == "json" {
				return nil
			}
			return denied("container does not exist")
		}
		if (g.isWorker(d) || g.role == "maintenance") && r.Method == "GET" && len(parts) == 3 && contains([]string{"json", "stats"}, parts[2]) {
			return nil
		}

		labels := mapValue(mapValue(d, "Config"), "Labels")
		deployStop := g.role == "maintenance" && r.Method == "POST" && len(parts) == 3 && parts[2] == "stop" && stringValue(labels, "com.docker.compose.project") == g.cfg.Project && stringValue(labels, "com.docker.compose.service") == "session-worker"
		if !g.ownsContainer(d) && !deployStop {
			return denied("container is outside this executor role")
		}
		// Use the immutable ID after authorization, eliminating name replacement races.
		r.URL.Path = strings.Replace(r.URL.Path, "/containers/"+parts[1], "/containers/"+stringValue(d, "Id"), 1)
		r.URL.RawPath = ""
		if len(parts) == 2 && r.Method == "DELETE" {
			return nil
		}
		if len(parts) == 3 {
			action := parts[2]
			if r.Method == "GET" && contains([]string{"json", "logs", "stats", "top", "archive", "export"}, action) {
				return nil
			}
			if r.Method == "HEAD" && action == "archive" {
				return nil
			}
			if r.Method == "POST" && contains([]string{"start", "stop", "kill", "wait", "attach", "resize"}, action) {
				return nil
			}
			if r.Method == "POST" && action == "exec" {
				body, err := readJSON(r)
				if err != nil {
					return err
				}
				if active(body["Privileged"]) {
					return denied("privileged exec is forbidden")
				}

				builderID := stringValue(mapValue(mapValue(d, "Config"), "Labels"), "tracker.test_builder")
				if builderID != "" {
					cmd, _ := json.Marshal(body["Cmd"])
					if string(cmd) != `["buildctl","dial-stdio"]` && string(cmd) != `["buildctl","debug","workers"]` {
						return denied("rootless builder exec command is fixed")
					}
					if user := stringValue(body, "User"); user != "" && user != "1000" && user != "1000:1000" {
						return denied("rootless builder exec user is fixed")
					}
					if active(body["Env"]) {
						return denied("rootless builder exec environment is fixed")
					}
				}
				// Unknown exec fields must not introduce future privilege controls.
				if err := allowFields(body, "AttachStdin AttachStdout AttachStderr DetachKeys Tty Env Cmd Privileged User WorkingDir ConsoleSize"); err != nil {
					return err
				}
				return nil
			}
			if r.Method == "POST" && action == "update" {
				body, err := readJSON(r)
				if err != nil {
					return err
				}
				return allowFields(body, "Memory MemorySwap MemoryReservation CpuShares CpuPeriod CpuQuota NanoCpus CpusetCpus PidsLimit BlkioWeight RestartPolicy")
			}
		}
	}
	if len(parts) == 3 && parts[0] == "exec" {
		// Exec IDs are daemon-issued and cannot be rebound to another container.
		res, err := g.client.Get("http://docker/exec/" + parts[1] + "/json")
		if err != nil {
			return denied("exec inspection unavailable")
		}
		defer res.Body.Close()
		var info map[string]any
		if res.StatusCode != 200 || json.NewDecoder(io.LimitReader(res.Body, 1<<20)).Decode(&info) != nil {
			return denied("exec does not exist")
		}
		c, err := g.inspect("containers", stringValue(info, "ContainerID"))
		if err != nil {
			return err
		}
		if c == nil || !g.ownsContainer(c) {
			return denied("exec is outside this executor role")
		}
		if r.Method == "GET" && parts[2] == "json" {
			return nil
		}
		if r.Method == "POST" && parts[2] == "resize" {
			return nil
		}
		if r.Method == "POST" && parts[2] == "start" {
			b, err := readJSON(r)
			if err != nil {
				return err
			}
			return allowFields(b, "Detach Tty ConsoleSize")
		}
	}
	if p == "/networks/create" && r.Method == "POST" {
		b, err := readJSON(r)
		if err != nil {
			return err
		}
		if !g.ownsNamed(stringValue(b, "Name"), mapValue(b, "Labels")) {
			return denied("network must belong to a Tracker test environment")
		}
		if err := allowFields(b, "Name CheckDuplicate Driver Internal Attachable EnableIPv6 IPAM Labels Options"); err != nil {
			return err
		}
		if v := stringValue(b, "Driver"); v != "" && v != "bridge" {
			return denied("network driver is forbidden")
		}
		if active(b["Options"]) {
			return denied("network driver options are forbidden")
		}
		ipam := mapValue(b, "IPAM")
		if v := stringValue(ipam, "Driver"); v != "" && v != "default" {
			return denied("IPAM driver is forbidden")
		}
		if active(ipam["Options"]) || active(ipam["Config"]) {
			return denied("custom IPAM configuration is forbidden")
		}
		return nil
	}
	if len(parts) >= 2 && parts[0] == "networks" {
		d, err := g.inspect("networks", parts[1])
		if err != nil {
			return err
		}
		if d == nil && r.Method == "GET" && len(parts) == 2 {
			return nil
		}
		if d == nil || (!g.ownsNamed(stringValue(d, "Name"), mapValue(d, "Labels")) && !g.isSessionNetwork(d)) {
			return denied("network is outside this executor role")
		}
		r.URL.Path = strings.Replace(r.URL.Path, "/networks/"+parts[1], "/networks/"+stringValue(d, "Id"), 1)
		r.URL.RawPath = ""
		if len(parts) == 2 && r.Method == "GET" {
			return nil
		}
		if g.isSessionNetwork(d) {
			return denied("shared session network cannot be modified")
		}
		if len(parts) == 2 && r.Method == "DELETE" {
			return nil
		}
		if len(parts) == 3 && r.Method == "POST" && contains([]string{"connect", "disconnect"}, parts[2]) {
			b, err := readJSON(r)
			if err != nil {
				return err
			}
			if err := allowFields(b, "Container EndpointConfig Force"); err != nil {
				return err
			}
			c, err := g.inspect("containers", stringValue(b, "Container"))
			if err != nil {
				return err
			}
			if c == nil || !g.ownsContainer(c) {
				return denied("network endpoint is outside this executor role")
			}
			// Only aliases are needed; static host routing and arbitrary endpoint settings are not.
			if err := allowFields(mapValue(b, "EndpointConfig"), "Aliases"); err != nil {
				return err
			}
			b["Container"] = stringValue(c, "Id")
			replaceJSON(r, b)
			return nil
		}
	}
	if p == "/volumes/create" && r.Method == "POST" {
		b, err := readJSON(r)
		if err != nil {
			return err
		}
		if !g.ownsNamed(stringValue(b, "Name"), mapValue(b, "Labels")) {
			return denied("volume must belong to a Tracker test environment")
		}
		if err := allowFields(b, "Name Driver DriverOpts Labels"); err != nil {
			return err
		}
		if v := stringValue(b, "Driver"); v != "" && v != "local" {
			return denied("volume driver is forbidden")
		}
		if active(b["DriverOpts"]) {
			return denied("volume driver options are forbidden")
		}
		return nil
	}
	if len(parts) == 2 && parts[0] == "volumes" {
		d, err := g.inspect("volumes", parts[1])
		if err != nil {
			return err
		}
		if r.Method == "GET" && (d == nil || g.role == "maintenance" || g.sharedVolume(parts[1]) || g.ownsNamed(stringValue(d, "Name"), mapValue(d, "Labels"))) {
			return nil
		}
		if r.Method == "DELETE" && d != nil && g.ownsNamed(stringValue(d, "Name"), mapValue(d, "Labels")) {
			return nil
		}
	}
	if parts[0] == "images" {
		if p == "/images/load" && r.Method == "POST" && g.role == "tests" {
			return nil
		}
		if r.Method == "GET" && strings.HasSuffix(p, "/get") {
			return nil
		}

		if r.Method == "GET" && strings.HasSuffix(p, "/json") {
			return nil
		}
		if p == "/images/create" && r.Method == "POST" {
			// Pull only; imports can overwrite deployment images and bypass build restrictions.
			q := r.URL.Query()
			if q.Get("fromSrc") != "" || q.Get("repo") != "" {
				return denied("image import is forbidden")
			}
			image := q.Get("fromImage")
			if image == "" {
				return denied("pull image is required")
			}
			if g.role == "backup" && image != "postgres" && image != g.cfg.BackupImage {
				return denied("backup image is not allowed")
			}
			return nil
		}
		if r.Method == "DELETE" && (g.role == "maintenance" || g.role == "tests") {
			image, err := g.inspect("images", strings.TrimPrefix(p, "/images/"))
			if err != nil {
				return err
			}
			if image == nil {
				return denied("image does not exist")
			}

			if g.role == "tests" {
				if len(listValue(image, "RepoTags")) == 0 {
					return denied("test image must have a disposable tag")
				}
				for _, v := range listValue(image, "RepoTags") {
					s, ok := v.(string)
					if !ok || !allowedImageTag(s) {
						return denied("non-test image is protected")
					}
				}
			}
			// Only dangling images or disposable test images. Deployment/runner tags are protected.
			for _, tag := range listValue(image, "RepoTags") {
				s, _ := tag.(string)
				repo := strings.Split(s, ":")[0]
				if strings.HasPrefix(repo, "tracker-") && !runName.MatchString(repo) {
					return denied("deployment and runner images are protected")
				}
				if s == g.cfg.SessionImage {
					return denied("session image is protected")
				}
			}
			if r.URL.Query().Get("force") == "true" || r.URL.Query().Get("force") == "1" {
				return denied("forced image deletion is forbidden")
			}
			r.URL.Path = strings.TrimSuffix(r.URL.Path, p) + "/images/" + stringValue(image, "Id")
			r.URL.RawPath = ""
			return nil
		}
	}
	return denied("API operation is not allowed")
}

func contains(ss []string, s string) bool {
	for _, v := range ss {
		if s == v {
			return true
		}
	}
	return false
}
func readJSON(r *http.Request) (map[string]any, error) {
	b, err := io.ReadAll(io.LimitReader(r.Body, (1<<20)+1))
	if err != nil || len(b) > 1<<20 {
		return nil, denied("invalid or oversized JSON request")
	}
	r.Body.Close()
	var d map[string]any
	dec := json.NewDecoder(bytes.NewReader(b))
	if dec.Decode(&d) != nil || d == nil {
		return nil, denied("invalid JSON request")
	}
	var trailing any
	if dec.Decode(&trailing) != io.EOF {
		return nil, denied("multiple JSON values are forbidden")
	}
	// Canonicalize duplicates and types for a single interpretation by the policy and daemon.
	replaceJSON(r, d)
	return d, nil
}
func replaceJSON(r *http.Request, d map[string]any) {
	b, _ := json.Marshal(d)
	r.Body = io.NopCloser(bytes.NewReader(b))
	r.ContentLength = int64(len(b))
	r.TransferEncoding = nil
	r.Header.Set("Content-Type", "application/json")
}
func allowFields(d map[string]any, fields string) error {
	allowed := strings.Fields(fields)
	for k, v := range d {
		if active(v) && !contains(allowed, k) {
			return denied("unsupported field: " + k)
		}
	}
	return nil
}

func (g *gateway) isWorker(d map[string]any) bool {
	names := map[string]string{"maintenance": "worker", "sessions": "session-worker", "backup": "backup-worker", "tests": "test-worker"}
	labels := mapValue(mapValue(d, "Config"), "Labels")
	return stringValue(labels, "com.docker.compose.project") == g.cfg.Project && stringValue(labels, "com.docker.compose.service") == names[g.role]
}
func (g *gateway) ownsContainer(d map[string]any) bool {
	labels := mapValue(mapValue(d, "Config"), "Labels")
	if stringValue(labels, "com.docker.compose.project") == g.cfg.Project {
		return false
	}
	return g.ownsCreate(strings.TrimPrefix(stringValue(d, "Name"), "/"), labels)
}
func (g *gateway) ownsCreate(name string, labels map[string]any) bool {
	if g.role == "backup" {
		return stringValue(labels, "tracker.backup-verify") == "1"
	}
	if g.role == "maintenance" && imageParser.MatchString(name) {
		return true
	}
	for _, kind := range []string{"task", "chat"} {
		id := stringValue(labels, "tracker."+kind)
		if uuidValue.MatchString(id) && strings.HasPrefix(name, "tracker-"+map[string]string{"task": "session", "chat": "chat"}[kind]+"-"+id+"-") {
			return true
		}
	}
	if strings.HasPrefix(name, "tracker-node-") && stringValue(labels, "tracker.task_code") != "" {
		return true
	}
	if g.role == "maintenance" || g.role == "sessions" || g.role == "tests" {
		if uuidValue.MatchString(stringValue(labels, "tracker.test_run")) || uuidValue.MatchString(stringValue(labels, "tracker.test_agent")) {
			return true
		}
		return g.ownsNamed(name, labels)
	}
	return false
}
func (g *gateway) ownsNamed(name string, labels map[string]any) bool {
	if g.role == "backup" {
		return false
	}
	if name == "" {
		return false
	}
	if runName.MatchString(name) && (uuidValue.MatchString(stringValue(labels, "tracker.test_run")) || runName.MatchString(stringValue(labels, "com.docker.compose.project"))) {
		return true
	}
	if strings.HasPrefix(name, "tracker-testenv-") && stringValue(labels, "tracker.test-environment") == "1" && uuidValue.MatchString(stringValue(labels, "tracker.task")) {
		return true
	}
	return strings.HasPrefix(name, "tracker-test-pool") && stringValue(labels, "tracker.test_pool") == "tracker-test-pool"
}
func (g *gateway) isSessionNetwork(d map[string]any) bool {
	return g.role != "backup" && stringValue(d, "Name") == g.cfg.Project+"-llm-sessions"
}
func (g *gateway) sharedVolume(name string) bool {
	if g.role == "backup" {
		return false
	}
	for _, suffix := range []string{"task_repos", "user_files", "claude_sessions", "knowledge"} {
		if name == g.cfg.Project+"_"+suffix {
			return true
		}
	}
	return false
}
