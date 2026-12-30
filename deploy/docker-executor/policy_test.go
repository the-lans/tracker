package main

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const taskID = "11111111-2222-4333-8444-555555555555"

func fixture(t *testing.T, role string) (*gateway, *int) {
	t.Helper()
	calls := new(int)
	socket := shortSocket(t)
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	server := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		*calls++
		switch apiPath(r.URL.Path) {
		case "/volumes/tracker_task_repos", "/volumes/tracker_knowledge":
			name := strings.TrimPrefix(r.URL.Path, "/volumes/")
			fmt.Fprintf(w, `{"Name":%q,"Driver":"local","Options":null}`, name)

		case "/networks/tracker-check-11111111222243338444555555555555-build":
			fmt.Fprintf(w, `{"Id":"build-network","Name":"tracker-check-11111111222243338444555555555555-build","Labels":{"tracker.test_run":%q}}`, taskID)
		case "/volumes/unsafe-volume":
			fmt.Fprint(w, `{"Name":"unsafe-volume","Driver":"local","Options":{"type":"none","device":"/","o":"bind"}}`)
		case "/containers/owned/json":
			fmt.Fprintf(w, `{"Id":"immutable-task-id","Name":"/tracker-session-%s-abc","Config":{"Labels":{"tracker.task":%q}},"Mounts":[]}`, taskID, taskID)
		case "/containers/protected/json", "/containers/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/json":
			fmt.Fprint(w, `{"Id":"server-id","Name":"/tracker-postgres-1","Config":{"Env":["SECRET=never-return"],"Labels":{"com.docker.compose.project":"tracker","com.docker.compose.service":"postgres"}}}`)
		case "/containers/self/json", "/containers/self-id/json":
			fmt.Fprint(w, `{"Id":"self-id","Name":"/tracker-session-worker-1","Config":{"Env":["SECRET=never-return"],"Labels":{"com.docker.compose.project":"tracker","com.docker.compose.service":"session-worker"}},"Mounts":[{"Destination":"/data/repos","Name":"tracker_task_repos"},{"Destination":"/var/run/docker.sock"}]}`)
		case "/containers/json":
			fmt.Fprintf(w, `[{"Id":"owned","Names":["/tracker-session-%s-abc"],"Labels":{"tracker.task":%q}},{"Id":"protected","Names":["/tracker-postgres-1"],"Labels":{"com.docker.compose.project":"tracker"}}]`, taskID, taskID)
		case "/containers/cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc/json":
			w.WriteHeader(500)
		case "/exec/owned-exec/json":
			fmt.Fprint(w, `{"ContainerID":"owned"}`)
		case "/exec/protected-exec/json":
			fmt.Fprint(w, `{"ContainerID":"protected"}`)
		case "/containers/immutable-task-id/start":
			w.WriteHeader(204)
		default:
			w.WriteHeader(404)
			fmt.Fprint(w, `{"message":"No such container"}`)
		}
	})}
	go server.Serve(listener)
	t.Cleanup(func() { server.Close() })
	return newGateway(config{Project: "tracker", Socket: socket, SessionImage: "tracker-session:latest", BackupImage: "postgres:15-alpine"}, role), calls
}

func sessionBody() map[string]any {
	return map[string]any{"Image": "tracker-session:latest", "Labels": map[string]any{"tracker.task": taskID}, "HostConfig": map[string]any{"NetworkMode": "tracker-llm-sessions", "CapDrop": []any{"ALL"}, "SecurityOpt": []any{"no-new-privileges"}, "Mounts": []any{map[string]any{"Type": "volume", "Source": "tracker_task_repos", "Target": "/data/repos/task", "VolumeOptions": map[string]any{"Subpath": "task"}}}}}
}
func requestJSON(method, target string, b map[string]any) *http.Request {
	raw, _ := json.Marshal(b)
	return httptest.NewRequest(method, target, strings.NewReader(string(raw)))
}
func TestSessionCreate(t *testing.T) {
	g, _ := fixture(t, "sessions")
	r := requestJSON("POST", "/v1.47/containers/create?name=tracker-session-"+taskID+"-abc", sessionBody())
	if err := g.authorize(r); err != nil {
		t.Fatal(err)
	}
}
func TestDangerousCreateRejected(t *testing.T) {
	cases := map[string]func(map[string]any){
		"privileged":          func(h map[string]any) { h["Privileged"] = true },
		"cap-add":             func(h map[string]any) { h["CapAdd"] = []any{"SYS_ADMIN"} },
		"host-network":        func(h map[string]any) { h["NetworkMode"] = "host" },
		"host-pid":            func(h map[string]any) { h["PidMode"] = "host" },
		"container-pid":       func(h map[string]any) { h["PidMode"] = "container:tracker-backend-1" },
		"host-ipc":            func(h map[string]any) { h["IpcMode"] = "host" },
		"host-userns":         func(h map[string]any) { h["UsernsMode"] = "host" },
		"devices":             func(h map[string]any) { h["Devices"] = []any{map[string]any{"PathOnHost": "/dev/sda"}} },
		"security-unconfined": func(h map[string]any) { h["SecurityOpt"] = []any{"seccomp=unconfined"} },
		"host-root-bind":      func(h map[string]any) { h["Binds"] = []any{"/:/host"} },
		"docker-socket": func(h map[string]any) {
			h["Mounts"] = []any{map[string]any{"Type": "bind", "Source": "/var/run/docker.sock", "Target": "/var/run/docker.sock"}}
		},
		"whole-shared-volume": func(h map[string]any) {
			h["Mounts"] = []any{map[string]any{"Type": "volume", "Source": "tracker_task_repos", "Target": "/data"}}
		},
		"subpath-traversal": func(h map[string]any) {
			h["Mounts"] = []any{map[string]any{"Type": "volume", "Source": "tracker_task_repos", "Target": "/data", "VolumeOptions": map[string]any{"Subpath": "../"}}}
		},
		"volume-driver": func(h map[string]any) { h["VolumeDriver"] = "nfs" },
		"volumes-from":  func(h map[string]any) { h["VolumesFrom"] = []any{"tracker-backend-1"} },
		"published-port": func(h map[string]any) {
			h["PortBindings"] = map[string]any{"22/tcp": []any{map[string]any{"HostPort": "2223"}}}
		},
		"disabled-masks":        func(h map[string]any) { h["MaskedPaths"] = []any{} },
		"log-plugin":            func(h map[string]any) { h["LogConfig"] = map[string]any{"Type": "syslog"} },
		"unknown-future-option": func(h map[string]any) { h["NewPrivilege"] = true },
	}
	for name, change := range cases {
		t.Run(name, func(t *testing.T) {
			g, _ := fixture(t, "sessions")
			b := sessionBody()
			change(mapValue(b, "HostConfig"))
			r := requestJSON("POST", "/containers/create?name=tracker-session-"+taskID+"-abc", b)
			if err := g.authorize(r); err == nil {
				t.Fatal("unsafe request accepted")
			}
		})
	}
}
func TestProtectedResources(t *testing.T) {
	for _, target := range []string{"/containers/protected/start", "/containers/protected/exec", "/exec/protected-exec/start", "/containers/self/exec", "/plugins/create", "/build", "/grpc", "/session", "/containers/prune", "/networks/prune", "/images/load", "/commit"} {
		t.Run(target, func(t *testing.T) {
			g, _ := fixture(t, "sessions")
			r := requestJSON("POST", target, map[string]any{})
			if g.authorize(r) == nil {
				t.Fatal("protected operation accepted")
			}
		})
	}
}
func TestImmutableContainerMutation(t *testing.T) {
	g, _ := fixture(t, "sessions")
	r := requestJSON("POST", "/v1.47/containers/owned/start", map[string]any{})
	if err := g.authorize(r); err != nil {
		t.Fatal(err)
	}
	if r.URL.Path != "/v1.47/containers/immutable-task-id/start" {
		t.Fatal(r.URL.Path)
	}
}
func TestSelfInspectRedactsSecrets(t *testing.T) {
	g, _ := fixture(t, "sessions")
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("GET", "/containers/self/json", nil))
	if w.Code != 200 {
		t.Fatal(w.Code, w.Body.String())
	}
	if strings.Contains(w.Body.String(), "never-return") || strings.Contains(w.Body.String(), "docker.sock") {
		t.Fatal("secret metadata returned")
	}
	if !strings.Contains(w.Body.String(), "tracker_task_repos") {
		t.Fatal("mount discovery broken")
	}
}
func TestListsFiltered(t *testing.T) {
	g, _ := fixture(t, "sessions")
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("GET", "/containers/json", nil))
	if w.Code != 200 || strings.Contains(w.Body.String(), "protected") || !strings.Contains(w.Body.String(), "owned") {
		t.Fatal(w.Code, w.Body.String())
	}
}
func TestBackupIsolation(t *testing.T) {
	g, _ := fixture(t, "backup")
	b := map[string]any{"Image": "postgres:15-alpine", "Labels": map[string]any{"tracker.backup-verify": "1"}, "HostConfig": map[string]any{"NetworkMode": "none"}}
	if err := g.authorize(requestJSON("POST", "/containers/create", b)); err != nil {
		t.Fatal(err)
	}
	b["Image"] = "other-image"
	if g.authorize(requestJSON("POST", "/containers/create", b)) == nil {
		t.Fatal("arbitrary backup image allowed")
	}
}
func TestMalformedAndDuplicateJSON(t *testing.T) {
	g, _ := fixture(t, "sessions")
	for _, raw := range []string{`[]`, `null`, `{} {}`, strings.Repeat("x", (1<<20)+2)} {
		if g.authorize(httptest.NewRequest("POST", "/containers/create", strings.NewReader(raw))) == nil {
			t.Fatal("malformed JSON accepted")
		}
	}
	r := httptest.NewRequest("POST", "/containers/create?name=tracker-session-"+taskID+"-abc", strings.NewReader(fmt.Sprintf(`{"Image":"x","Labels":{"tracker.task":%q},"HostConfig":{"NetworkMode":"none","Privileged":true,"Privileged":false}}`, taskID)))
	if err := g.authorize(r); err != nil {
		t.Fatal(err)
	}
	raw, _ := io.ReadAll(r.Body)
	if strings.Contains(string(raw), `"Privileged":true`) {
		t.Fatal("ambiguous JSON forwarded")
	}
}
func TestNoForwardOnDeny(t *testing.T) {
	g, calls := fixture(t, "sessions")
	w := httptest.NewRecorder()
	g.ServeHTTP(w, httptest.NewRequest("POST", "/plugins/create", nil))
	if w.Code != 403 || *calls != 0 {
		t.Fatal(w.Code, *calls)
	}
}
func TestStreamingHijack(t *testing.T) {
	// Docker run -i and exec -i use HTTP upgrade; verify both directions survive the proxy.
	socket := shortSocket(t)
	l, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	backend := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if strings.HasSuffix(r.URL.Path, "/json") {
			fmt.Fprintf(w, `{"Id":"immutable-task-id","Name":"/tracker-session-%s-abc","Config":{"Labels":{"tracker.task":%q}}}`, taskID, taskID)
			return
		}
		c, rw, err := w.(http.Hijacker).Hijack()
		if err != nil {
			return
		}
		defer c.Close()
		rw.WriteString("HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
		rw.Flush()
		line, _ := rw.ReadString('\n')
		rw.WriteString("echo:" + line)
		rw.Flush()
	})}
	go backend.Serve(l)
	defer backend.Close()
	g := newGateway(config{Project: "tracker", Socket: socket}, "sessions")
	proxy := httptest.NewServer(g)
	defer proxy.Close()
	transport := &http.Transport{}
	req, _ := http.NewRequestWithContext(context.Background(), "POST", proxy.URL+"/containers/owned/attach?stream=1", nil)
	req.Header.Set("Connection", "Upgrade")
	req.Header.Set("Upgrade", "tcp")
	res, err := transport.RoundTrip(req)
	if err != nil {
		t.Fatal(err)
	}
	defer res.Body.Close()
	if res.StatusCode != 101 {
		t.Fatal(res.StatusCode)
	}
	rw, ok := res.Body.(io.ReadWriteCloser)
	if !ok {
		t.Fatal("stream is not bidirectional")
	}
	fmt.Fprint(rw, "hello\n")
	line, err := bufio.NewReader(rw).ReadString('\n')
	if err != nil || line != "echo:hello\n" {
		t.Fatal(line, err)
	}
}

func shortSocket(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "dex-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	return filepath.Join(dir, "d.sock")
}

func TestDeploymentStopDoesNotGrantExec(t *testing.T) {
	g, _ := fixture(t, "maintenance")
	if err := g.authorize(httptest.NewRequest("POST", "/containers/self/stop", nil)); err != nil {
		t.Fatal(err)
	}
	for _, action := range []string{"exec", "start", "update", "attach"} {
		if g.authorize(requestJSON("POST", "/containers/self/"+action, map[string]any{})) == nil {
			t.Fatalf("deployment permission incorrectly grants %s", action)
		}
	}
}
func TestScopedPruneOnly(t *testing.T) {
	g, _ := fixture(t, "maintenance")
	for _, raw := range []string{`{}`, `{"label":["tracker.task"]}`, `{"label!":["com.docker.compose.project"]}`} {
		r := httptest.NewRequest("POST", "/containers/prune", nil)
		q := r.URL.Query()
		q.Set("filters", raw)
		r.URL.RawQuery = q.Encode()
		if g.authorize(r) == nil {
			t.Fatal("broad prune accepted")
		}
	}
	r := httptest.NewRequest("POST", "/containers/prune", nil)
	q := r.URL.Query()
	q.Set("filters", `{"label":["tracker.task"],"label!":["com.docker.compose.project"],"until":["24h"]}`)
	r.URL.RawQuery = q.Encode()
	if err := g.authorize(r); err != nil {
		t.Fatal(err)
	}
}
func TestVolumeDriverAndNetworkOptionsRejected(t *testing.T) {
	g, _ := fixture(t, "sessions")
	b := map[string]any{"Name": "tracker-check-11111111222243338444555555555555-data", "Labels": map[string]any{"tracker.test_run": taskID}, "Driver": "local", "DriverOpts": map[string]any{"type": "none", "device": "/", "o": "bind"}}
	if g.authorize(requestJSON("POST", "/volumes/create", b)) == nil {
		t.Fatal("host bind through volume driver accepted")
	}
	b["DriverOpts"] = nil
	if err := g.authorize(requestJSON("POST", "/volumes/create", b)); err != nil {
		t.Fatal(err)
	}
	b["Driver"] = "macvlan"
	if g.authorize(requestJSON("POST", "/networks/create", b)) == nil {
		t.Fatal("host network driver accepted")
	}
}
func TestRoleSeparation(t *testing.T) {
	for _, role := range []string{"maintenance", "sessions", "tests"} {
		g, _ := fixture(t, role)
		b := map[string]any{"Image": "postgres:15-alpine", "Labels": map[string]any{"tracker.backup-verify": "1"}, "HostConfig": map[string]any{"NetworkMode": "none"}}
		if g.authorize(requestJSON("POST", "/containers/create", b)) == nil {
			t.Fatal(role, "can create backup resources")
		}
	}
}
