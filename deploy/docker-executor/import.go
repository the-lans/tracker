package main

import (
	"archive/tar"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"path"
	"strings"
	"syscall"
	"time"
)

const maxImportBytes = int64(16 << 30)

const (
	maxArchiveEntries   = 4096
	maxArchiveNameBytes = 1 << 20
	importTimeout       = 10 * time.Minute
)

var importSlots = make(chan struct{}, 1)

type archiveBudget struct {
	names        map[string]bool
	nameBytes    int
	logicalBytes int64
}

func (b *archiveBudget) check(h *tar.Header) error {
	for key, value := range h.PAXRecords {
		if strings.HasPrefix(key, "GNU.sparse.") || key == "SCHILY.realsize" || (key == "SCHILY.filetype" && value == "sparse") {
			return denied("sparse image entries are forbidden")
		}
	}
	if h.Typeflag != tar.TypeReg && h.Typeflag != tar.TypeRegA && h.Typeflag != tar.TypeDir {
		return denied("unsupported image archive entry")
	}
	if h.Size < 0 || h.Size > maxImportBytes-b.logicalBytes {
		return denied("image logical size exceeds limit")
	}
	name := strings.TrimSuffix(h.Name, "/")
	if path.Clean(name) != name || strings.HasPrefix(name, "/") || name == ".." || strings.HasPrefix(name, "../") || b.names[name] {
		return denied("ambiguous image archive path")
	}
	if len(b.names) >= maxArchiveEntries || len(name) > maxArchiveNameBytes-b.nameBytes {
		return denied("image archive metadata exceeds limit")
	}
	if b.names == nil {
		b.names = make(map[string]bool)
	}
	b.names[name] = true
	b.nameBytes += len(name)
	b.logicalBytes += h.Size
	return nil
}

type contextReader struct {
	ctx    context.Context
	reader io.Reader
}

func (r contextReader) Read(p []byte) (int, error) {
	if err := r.ctx.Err(); err != nil {
		return 0, err
	}
	return r.reader.Read(p)
}

type limitedWriter struct {
	writer    io.Writer
	remaining int64
}

func (w *limitedWriter) Write(p []byte) (int, error) {
	if int64(len(p)) > w.remaining {
		return 0, denied("normalized image archive exceeds limit")
	}
	n, err := w.writer.Write(p)
	w.remaining -= int64(n)
	return n, err
}

func allowedImageTag(tag string) bool {
	for _, prefix := range []string{"docker.io/", "index.docker.io/", "library/"} {
		tag = strings.TrimPrefix(tag, prefix)
	}
	return !strings.Contains(tag, "/") && runName.MatchString(strings.Split(tag, ":")[0])
}
func validateArchive(reader io.Reader) error {
	tarReader := tar.NewReader(reader)
	manifestSeen := false
	ociNamed := false
	budget := archiveBudget{}
	for {
		header, err := tarReader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return denied("invalid Docker image archive")
		}
		if err := budget.check(header); err != nil {
			return err
		}
		name := strings.TrimSuffix(header.Name, "/")
		if header.Size <= 2<<20 && header.Typeflag != tar.TypeDir {
			b, err := io.ReadAll(tarReader)
			if err != nil {
				return denied("invalid image metadata")
			}
			if name == "manifest.json" {
				var manifests []struct{ RepoTags []string }
				if json.Unmarshal(b, &manifests) != nil || len(manifests) == 0 {
					return denied("invalid Docker image manifest")
				}
				for _, m := range manifests {
					if len(m.RepoTags) == 0 {
						return denied("imported image must have disposable test tags")
					}
					for _, tag := range m.RepoTags {
						if !allowedImageTag(tag) {
							return denied("image import tag is outside disposable tests")
						}
					}
				}
				manifestSeen = true
			}
			var metadata any
			if json.Unmarshal(b, &metadata) == nil {
				if err := checkAnnotations(metadata, name == "index.json"); err != nil {
					return err
				}
			}
			if name == "index.json" {
				root, ok := metadata.(map[string]any)
				if !ok || root["schemaVersion"] != float64(2) || len(listValue(root, "manifests")) == 0 {
					return denied("invalid OCI index")
				}
				for _, v := range listValue(root, "manifests") {
					descriptor, ok := v.(map[string]any)
					if !ok {
						return denied("invalid OCI descriptor")
					}
					digest := strings.TrimPrefix(stringValue(descriptor, "digest"), "sha256:")
					if !fullID.MatchString(digest) {
						return denied("unsupported OCI content digest")
					}
					a := mapValue(descriptor, "annotations")
					if allowedImageTag(stringValue(a, "io.containerd.image.name")) || allowedImageTag(stringValue(a, "org.opencontainers.image.ref.name")) {
						ociNamed = true
					}
				}
			}

		} else if name == "manifest.json" || name == "index.json" {
			return denied("oversized image metadata")
		}
	}
	if !manifestSeen && !ociNamed {
		return denied("Docker or OCI manifest with explicit test tags is required")
	}
	return nil
}
func checkAnnotations(v any, short bool) error {
	switch d := v.(type) {
	case map[string]any:
		if annotations, ok := d["annotations"].(map[string]any); ok {
			full := stringValue(annotations, "io.containerd.image.name")
			if full != "" && !allowedImageTag(full) {
				return denied("OCI image tag is outside disposable tests")
			}
			if v, ok := annotations["org.opencontainers.image.ref.name"]; ok {
				ref, ok := v.(string)
				if !ok {
					return denied("invalid OCI image reference")
				}
				if !allowedImageTag(ref) {
					// BuildKit emits the short tag alongside its fully qualified name.
					// It is normalized before forwarding, so daemon precedence is irrelevant.
					if !short || full == "" || !allowedImageTag(full) || strings.ContainsAny(ref, "/:@") || !strings.HasSuffix(full, ":"+ref) {
						return denied("OCI image tag is outside disposable tests")
					}
				}
			}
		}
		for _, v := range d {
			if err := checkAnnotations(v, short); err != nil {
				return err
			}
		}
	case []any:
		for _, v := range d {
			if err := checkAnnotations(v, short); err != nil {
				return err
			}
		}
	}
	return nil
}
func normalizeAnnotations(v any) {
	switch d := v.(type) {
	case map[string]any:
		if a, ok := d["annotations"].(map[string]any); ok && stringValue(a, "io.containerd.image.name") != "" {
			if _, exists := a["org.opencontainers.image.ref.name"]; exists {
				a["org.opencontainers.image.ref.name"] = a["io.containerd.image.name"]
			}
		}
		for _, v := range d {
			normalizeAnnotations(v)
		}
	case []any:
		for _, v := range d {
			normalizeAnnotations(v)
		}
	}
}
func normalizedArchive(input io.Reader, output io.Writer) error {
	return normalizeArchive(input, output, maxImportBytes)
}
func normalizeArchive(input io.Reader, output io.Writer, limit int64) error {
	reader := tar.NewReader(input)
	writer := tar.NewWriter(&limitedWriter{writer: output, remaining: limit})
	budget := archiveBudget{}
	for {
		h, err := reader.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			return err
		}
		if err := budget.check(h); err != nil {
			return err
		}
		if h.Name == "index.json" {
			raw, err := io.ReadAll(io.LimitReader(reader, 2<<20))
			if err != nil {
				return err
			}
			var data any
			if err := json.Unmarshal(raw, &data); err != nil {
				return err
			}
			normalizeAnnotations(data)
			raw, err = json.Marshal(data)
			if err != nil {
				return err
			}
			h.Size = int64(len(raw))
			if err := writer.WriteHeader(h); err != nil {
				return err
			}
			if _, err := writer.Write(raw); err != nil {
				return err
			}
		} else {
			if err := writer.WriteHeader(h); err != nil {
				return err
			}
			if _, err := io.Copy(writer, reader); err != nil {
				return err
			}
		}
	}
	return writer.Close()
}
func spoolImportAt(r *http.Request, directory string) (func(), error) {
	if err := r.Context().Err(); err != nil {
		return nil, err
	}
	select {
	case importSlots <- struct{}{}:
	case <-r.Context().Done():
		return nil, r.Context().Err()
	}
	release := func() { <-importSlots }
	if err := r.Context().Err(); err != nil {
		release()
		return nil, err
	}
	var stats syscall.Statfs_t
	if err := syscall.Statfs(directory, &stats); err != nil {
		release()
		return nil, denied("image import storage is unavailable")
	}
	available := int64(uint64(stats.Bavail)*uint64(stats.Bsize)) - (2 << 30)
	if available <= 0 {
		release()
		return nil, denied("image import would exhaust free disk space")
	}
	limit := min(maxImportBytes, available/2)
	if r.ContentLength > limit {
		release()
		return nil, denied("image import exceeds staging budget")
	}

	f, err := os.CreateTemp(directory, "image-*.tar")
	if err != nil {
		release()
		return nil, denied("image import staging unavailable")
	}
	var normalized *os.File
	cleanup := func() {
		f.Close()
		os.Remove(f.Name())
		if normalized != nil {
			normalized.Close()
			os.Remove(normalized.Name())
		}
		release()
	}
	n, err := io.Copy(f, io.LimitReader(contextReader{ctx: r.Context(), reader: r.Body}, limit+1))
	r.Body.Close()
	if err != nil || n > limit {
		cleanup()
		return nil, denied("image import is too large or incomplete")
	}
	if _, err = f.Seek(0, 0); err != nil {
		cleanup()
		return nil, fmt.Errorf("image import staging failed")
	}
	if err = validateArchive(contextReader{ctx: r.Context(), reader: f}); err != nil {
		cleanup()
		return nil, err
	}
	if _, err = f.Seek(0, 0); err != nil {
		cleanup()
		return nil, denied("image import staging failed")
	}
	normalized, err = os.CreateTemp(directory, "normalized-*.tar")
	if err != nil {
		cleanup()
		return nil, denied("image import staging unavailable")
	}
	if err = normalizeArchive(contextReader{ctx: r.Context(), reader: f}, normalized, limit); err != nil {
		cleanup()
		return nil, denied("image archive normalization failed")
	}
	size, err := normalized.Seek(0, io.SeekCurrent)
	if err != nil {
		cleanup()
		return nil, err
	}
	if _, err = normalized.Seek(0, 0); err != nil {
		cleanup()
		return nil, err
	}
	f.Close()
	os.Remove(f.Name())
	r.Body = normalized
	r.ContentLength = size
	r.TransferEncoding = nil
	return cleanup, nil
}
