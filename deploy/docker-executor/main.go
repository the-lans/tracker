// Docker API boundary for Tracker. No TCP listener and no permissive fallback.
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type config struct {
	ImportDirectory string
	Project         string
	Socket          string
	Root            string
	Kubernetes      string
	SessionImage    string
	BackupImage     string
}

type gateway struct {
	cfg    config
	role   string
	client *http.Client
	proxy  *httputil.ReverseProxy
}

func newGateway(cfg config, role string) *gateway {
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, "unix", cfg.Socket)
		},
		ResponseHeaderTimeout: 60 * time.Second,
	}
	g := &gateway{cfg: cfg, role: role, client: &http.Client{Transport: transport, Timeout: 15 * time.Second}}
	g.proxy = &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.Out.URL.Scheme = "http"
			r.Out.URL.Host = "docker"
			r.Out.Host = "docker"
			r.Out.Header.Del("X-Forwarded-For")
			r.Out.Header.Del("Forwarded")
		},
		Transport:      transport,
		FlushInterval:  -1,
		ModifyResponse: g.filterResponse,
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			log.Printf("role=%s proxy_error=%T", role, err)
			apiError(w, http.StatusBadGateway, "Docker executor upstream unavailable")
		},
	}
	return g
}

func apiError(w http.ResponseWriter, status int, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]string{"message": message})
}

func (g *gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if g.measurement(w, r) {
		return
	}

	if err := g.authorize(r); err != nil {
		// Never log headers, bodies, query values, commands, or environment variables.
		log.Printf("role=%s method=%s denied=%s", g.role, r.Method, err)
		apiError(w, http.StatusForbidden, "Docker executor: "+err.Error())
		return
	}

	if apiPath(r.URL.Path) == "/images/load" && r.Method == "POST" {
		g.proxyImport(w, r, importTimeout)
		return
	}
	g.proxy.ServeHTTP(w, r)
}

// Only image uploads have a bounded body deadline; interactive attach stays streaming.
func (g *gateway) proxyImport(w http.ResponseWriter, r *http.Request, timeout time.Duration) {
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	r = r.WithContext(ctx)
	controller := http.NewResponseController(w)
	deadline, _ := ctx.Deadline()
	_ = controller.SetReadDeadline(deadline)
	body := r.Body
	done := make(chan struct{})
	stop := context.AfterFunc(ctx, func() { defer close(done); _ = controller.SetReadDeadline(time.Now()); _ = body.Close() })
	defer func() {
		if !stop() {
			<-done
		}
		_ = controller.SetReadDeadline(time.Time{})
	}()
	directory := g.cfg.ImportDirectory
	if directory == "" {
		directory = "/imports"
	}
	cleanup, err := spoolImportAt(r, directory)
	if err != nil {
		apiError(w, 403, "Docker executor: "+err.Error())
		return
	}
	defer cleanup()
	g.proxy.ServeHTTP(w, r)
}

func (g *gateway) inspect(kind, id string) (map[string]any, error) {
	if id == "" {
		return nil, fmt.Errorf("empty resource identifier")
	}
	endpoint := "/" + kind + "/" + url.PathEscape(id)
	if kind == "containers" || kind == "images" {
		endpoint += "/json"
	}
	r, err := g.client.Get("http://docker" + endpoint)
	if err != nil {
		return nil, fmt.Errorf("resource inspection unavailable")
	}
	defer r.Body.Close()
	if r.StatusCode == 404 {
		return nil, nil
	}
	if r.StatusCode != 200 {
		return nil, fmt.Errorf("resource inspection failed")
	}
	var d map[string]any
	if err = json.NewDecoder(io.LimitReader(r.Body, 8<<20)).Decode(&d); err != nil {
		return nil, fmt.Errorf("invalid resource inspection")
	}
	return d, nil
}

func main() {
	cfg := config{Project: os.Getenv("TRACKER_DOCKER_PROJECT"), Socket: "/var/run/docker.sock", Root: "/run/executor", Kubernetes: os.Getenv("TRACKER_SESSION_KUBERNETES_DIR"), SessionImage: os.Getenv("TRACKER_SESSION_IMAGE"), BackupImage: "postgres:15-alpine"}
	if cfg.Project == "" {
		cfg.Project = "tracker"
	}
	if cfg.SessionImage == "" {
		cfg.SessionImage = "tracker-session:latest"
	}
	if !safeName(cfg.Project) {
		log.Fatal("invalid project")
	}
	if len(os.Args) == 2 && os.Args[1] == "healthcheck" {
		for _, role := range []string{"maintenance", "sessions", "backup", "tests"} {
			socket := filepath.Join(cfg.Root, role, "docker.sock")
			t := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				return (&net.Dialer{}).DialContext(ctx, "unix", socket)
			}}
			c := &http.Client{Transport: t, Timeout: 3 * time.Second}
			r, err := c.Get("http://docker/_ping")
			if err != nil {
				os.Exit(1)
			}
			r.Body.Close()
			if r.StatusCode != 200 {
				os.Exit(1)
			}
		}
		return
	}
	for _, role := range []string{"maintenance", "sessions", "backup", "tests"} {
		dir := filepath.Join(cfg.Root, role)
		if err := os.MkdirAll(dir, 0700); err != nil {
			log.Fatal(err)
		}
		socket := filepath.Join(dir, "docker.sock")
		if err := os.Remove(socket); err != nil && !os.IsNotExist(err) {
			log.Fatal(err)
		}
		l, err := net.Listen("unix", socket)
		if err != nil {
			log.Fatal(err)
		}
		if err := os.Chmod(socket, 0600); err != nil {
			log.Fatal(err)
		}
		server := &http.Server{Handler: newGateway(cfg, role), ReadHeaderTimeout: 10 * time.Second, MaxHeaderBytes: 64 << 10}
		go func() { log.Fatal(server.Serve(l)) }()
	}
	log.Print("Docker executor ready: Unix sockets only; policy enforced")
	select {}
}

func mapValue(m map[string]any, k string) map[string]any { v, _ := m[k].(map[string]any); return v }
func stringValue(m map[string]any, k string) string      { v, _ := m[k].(string); return v }
func listValue(m map[string]any, k string) []any         { v, _ := m[k].([]any); return v }
func active(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case float64:
		return x != 0
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	default:
		return true
	}
}
func safeName(s string) bool {
	return s != "" && !strings.ContainsAny(s, "/\\\x00\r\n") && s != "." && s != ".."
}
