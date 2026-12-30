package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"strings"
)

func (g *gateway) filterResponse(r *http.Response) error {
	if r.StatusCode != 200 {
		return nil
	}
	p := apiPath(r.Request.URL.Path)
	transform := p == "/containers/json" || p == "/networks" || p == "/volumes" || (strings.HasPrefix(p, "/containers/") && strings.HasSuffix(p, "/json"))
	if !transform {
		return nil
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, (32<<20)+1))
	r.Body.Close()
	if err != nil {
		return err
	}
	if len(raw) > 32<<20 {
		return denied("Docker listing exceeds response limit")
	}
	var value any
	if err := json.Unmarshal(raw, &value); err != nil {
		return err
	}
	switch p {
	case "/containers/json":
		rows, ok := value.([]any)
		if !ok {
			return denied("invalid container listing")
		}
		filtered := []any{}
		for _, row := range rows {
			d, ok := row.(map[string]any)
			if !ok {
				continue
			}
			labels := mapValue(d, "Labels")
			name := ""
			if names := listValue(d, "Names"); len(names) > 0 {
				s, _ := names[0].(string)
				name = strings.TrimPrefix(s, "/")
			}
			ownTestWorker := g.role == "tests" && stringValue(labels, "com.docker.compose.project") == g.cfg.Project && stringValue(labels, "com.docker.compose.service") == "test-worker"
			if g.role == "maintenance" || ownTestWorker || (stringValue(labels, "com.docker.compose.project") != g.cfg.Project && g.ownsCreate(name, labels)) {
				filtered = append(filtered, row)
			}
		}
		value = filtered
	case "/networks":
		rows, ok := value.([]any)
		if !ok {
			return denied("invalid network listing")
		}
		filtered := []any{}
		for _, row := range rows {
			d, ok := row.(map[string]any)
			if ok && (g.ownsNamed(stringValue(d, "Name"), mapValue(d, "Labels")) || g.isSessionNetwork(d)) {
				filtered = append(filtered, row)
			}
		}
		value = filtered
	case "/volumes":
		d, ok := value.(map[string]any)
		if !ok {
			return denied("invalid volume listing")
		}
		filtered := []any{}
		for _, row := range listValue(d, "Volumes") {
			v, ok := row.(map[string]any)
			if ok && (g.role == "maintenance" || g.sharedVolume(stringValue(v, "Name")) || g.ownsNamed(stringValue(v, "Name"), mapValue(v, "Labels"))) {
				filtered = append(filtered, row)
			}
		}
		d["Volumes"] = filtered
	default:
		d, ok := value.(map[string]any)
		if !ok {
			return denied("invalid container inspection")
		}
		if g.isWorker(d) || (g.role == "maintenance" && !g.ownsContainer(d)) {
			mounts := []any{}
			for _, row := range listValue(d, "Mounts") {
				m, ok := row.(map[string]any)
				if !ok {
					continue
				}
				if contains([]string{"/data/repos", "/data/user-files", "/data/claude-sessions", "/data/knowledge", "/data/log-archive"}, stringValue(m, "Destination")) {
					mounts = append(mounts, row)
				}
			}

			limits := map[string]any{}
			for _, k := range []string{"Memory", "MemorySwap", "NanoCpus", "CpuQuota", "CpuPeriod", "PidsLimit"} {
				limits[k] = mapValue(d, "HostConfig")[k]
			}
			value = map[string]any{"Id": d["Id"], "Name": d["Name"], "Image": d["Image"], "State": d["State"], "Mounts": mounts, "HostConfig": limits, "Config": map[string]any{"Labels": mapValue(mapValue(d, "Config"), "Labels")}}
		}
	}
	result, err := json.Marshal(value)
	if err != nil {
		return err
	}
	r.Body = io.NopCloser(bytes.NewReader(result))
	r.ContentLength = int64(len(result))
	r.Header.Set("Content-Length", strconv.Itoa(len(result)))
	r.Header.Del("Content-Encoding")
	return nil
}
