package main

import (
	"archive/tar"
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

func imageArchive(t *testing.T, tag string, extra map[string]string) []byte {
	t.Helper()
	var buf bytes.Buffer
	tw := tar.NewWriter(&buf)
	m, _ := json.Marshal([]map[string]any{{"Config": "config.json", "RepoTags": []string{tag}, "Layers": []string{}}})
	files := map[string]string{"manifest.json": string(m), "config.json": "{}"}
	for k, v := range extra {
		files[k] = v
	}
	for name, data := range files {
		if err := tw.WriteHeader(&tar.Header{Name: name, Mode: 0600, Size: int64(len(data))}); err != nil {
			t.Fatal(err)
		}
		tw.Write([]byte(data))
	}
	tw.Close()
	return buf.Bytes()
}
func TestImageImportsCannotOverwriteDeployment(t *testing.T) {
	for _, tag := range []string{"tracker-backend:latest", "postgres:15-alpine", "attacker/tracker-check-11111111222243338444555555555555:latest", "tracker-session:latest"} {
		if validateArchive(bytes.NewReader(imageArchive(t, tag, nil))) == nil {
			t.Fatal("protected import accepted", tag)
		}
	}
	for _, tag := range []string{"tracker-check-11111111222243338444555555555555-app:latest", "docker.io/library/tracker-check-11111111222243338444555555555555-app:latest"} {
		if err := validateArchive(bytes.NewReader(imageArchive(t, tag, nil))); err != nil {
			t.Fatal(err)
		}
	}
}
func TestImageImportRejectsAmbiguousPathsAndHiddenTags(t *testing.T) {
	tag := "tracker-check-11111111222243338444555555555555-app:latest"
	for _, extra := range []map[string]string{
		{"../outside": "x"},
		{"index.json": `{"manifests":[{"annotations":{"io.containerd.image.name":"tracker-backend:latest"}}]}`},
		{"/absolute": "x"},
	} {
		if validateArchive(bytes.NewReader(imageArchive(t, tag, extra))) == nil {
			t.Fatal("ambiguous image accepted")
		}
	}
	if validateArchive(strings.NewReader("not a tar")) == nil {
		t.Fatal("invalid archive accepted")
	}
}

func TestBuildKitShortTagIsNormalizedBeforeDaemon(t *testing.T) {
	tag := "tracker-check-11111111222243338444555555555555-app:latest"
	index := `{"schemaVersion":2,"manifests":[{"digest":"sha256:` + strings.Repeat("a", 64) + `","annotations":{"io.containerd.image.name":"docker.io/library/` + tag + `","org.opencontainers.image.ref.name":"latest"}}]}`
	raw := imageArchive(t, tag, map[string]string{"index.json": index})
	if err := validateArchive(bytes.NewReader(raw)); err != nil {
		t.Fatal(err)
	}
	var normalized bytes.Buffer
	if err := normalizedArchive(bytes.NewReader(raw), &normalized); err != nil {
		t.Fatal(err)
	}
	reader := tar.NewReader(&normalized)
	for {
		h, err := reader.Next()
		if err != nil {
			t.Fatal("index not found", err)
		}
		if h.Name == "index.json" {
			b := make([]byte, h.Size)
			reader.Read(b)
			if bytes.Contains(b, []byte(`"org.opencontainers.image.ref.name":"latest"`)) {
				t.Fatal("ambiguous short tag forwarded")
			}
			break
		}
	}
}

func TestNamedOCIArchiveSupported(t *testing.T) {
	tag := "tracker-check-11111111222243338444555555555555-app:latest"
	var buffer bytes.Buffer
	tw := tar.NewWriter(&buffer)
	raw := `{"schemaVersion":2,"manifests":[{"digest":"sha256:` + strings.Repeat("a", 64) + `","annotations":{"io.containerd.image.name":"docker.io/library/` + tag + `","org.opencontainers.image.ref.name":"latest"}}]}`
	tw.WriteHeader(&tar.Header{Name: "index.json", Mode: 0600, Size: int64(len(raw))})
	tw.Write([]byte(raw))
	tw.Close()
	if err := validateArchive(bytes.NewReader(buffer.Bytes())); err != nil {
		t.Fatal(err)
	}
}
