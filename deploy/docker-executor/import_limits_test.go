package main

import (
	"archive/tar"
	"bytes"
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

func sparseArchive(t *testing.T) []byte {
	t.Helper()
	record := func(key, value string) string {
		content := " " + key + "=" + value + "\n"
		n := len(content) + 1
		for len(strconv.Itoa(n))+len(content) != n {
			n = len(strconv.Itoa(n)) + len(content)
		}
		return strconv.Itoa(n) + content
	}
	var output bytes.Buffer
	entry := func(name string, kind byte, data []byte) {
		h := make([]byte, 512)
		copy(h, name)
		copy(h[100:], "0000644\x00")
		copy(h[108:], "0000000\x00")
		copy(h[116:], "0000000\x00")
		copy(h[124:], fmt.Sprintf("%011o\x00", len(data)))
		copy(h[136:], "00000000000\x00")
		copy(h[148:], "        ")
		h[156] = kind
		copy(h[257:], "ustar\x00")
		copy(h[263:], "00")
		sum := 0
		for _, v := range h {
			sum += int(v)
		}
		copy(h[148:], fmt.Sprintf("%06o\x00 ", sum))
		output.Write(h)
		output.Write(data)
		output.Write(make([]byte, (512-len(data)%512)%512))
	}
	pax := record("GNU.sparse.map", "0,1,59999999999,1") + record("GNU.sparse.numblocks", "2") + record("GNU.sparse.size", "60000000000")
	entry("PaxHeaders/layer", tar.TypeXHeader, []byte(pax))
	entry("layer", tar.TypeReg, []byte("xy"))
	output.Write(make([]byte, 1024))
	data := output.Bytes()
	h, err := tar.NewReader(bytes.NewReader(data)).Next()
	if err != nil || h.Size != 60000000000 {
		t.Fatalf("invalid regression fixture: %v %v", h, err)
	}
	return data
}

func TestSparseRejectedBeforeNormalizationWrites(t *testing.T) {
	data := sparseArchive(t)
	if err := validateArchive(bytes.NewReader(data)); err == nil || !strings.Contains(err.Error(), "sparse") {
		t.Fatal(err)
	}
	var output bytes.Buffer
	if err := normalizedArchive(bytes.NewReader(data), &output); err == nil {
		t.Fatal("sparse normalization accepted")
	}
	if output.Len() != 0 {
		t.Fatal("sparse data was written before rejection")
	}
}

func TestArchiveMetadataAndLogicalBudgets(t *testing.T) {
	var output bytes.Buffer
	tw := tar.NewWriter(&output)
	for i := 0; i <= maxArchiveEntries; i++ {
		if err := tw.WriteHeader(&tar.Header{Name: fmt.Sprintf("extra/%d", i), Mode: 0600}); err != nil {
			t.Fatal(err)
		}
	}
	tw.Close()
	if err := validateArchive(bytes.NewReader(output.Bytes())); err == nil || !strings.Contains(err.Error(), "metadata exceeds") {
		t.Fatal(err)
	}
	budget := archiveBudget{}
	if err := budget.check(&tar.Header{Name: "large", Typeflag: tar.TypeReg, Size: maxImportBytes}); err != nil {
		t.Fatal(err)
	}
	if budget.check(&tar.Header{Name: "overflow", Typeflag: tar.TypeReg, Size: 1}) == nil {
		t.Fatal("logical size not bounded")
	}
	budget = archiveBudget{}
	if err := budget.check(&tar.Header{Name: strings.Repeat("a", maxArchiveNameBytes), Typeflag: tar.TypeReg}); err != nil {
		t.Fatal(err)
	}
	if budget.check(&tar.Header{Name: "extra", Typeflag: tar.TypeReg}) == nil {
		t.Fatal("aggregate name size not bounded")
	}
}
func TestNormalizedOutputHasIndependentLimit(t *testing.T) {
	data := imageArchive(t, "tracker-check-11111111222243338444555555555555-app:latest", nil)
	var output bytes.Buffer
	if err := normalizeArchive(bytes.NewReader(data), &output, 512); err == nil {
		t.Fatal("output limit ignored")
	}
	if output.Len() > 512 {
		t.Fatal("written beyond output budget")
	}
}
func TestCanceledImportDoesNotWaitForSlot(t *testing.T) {
	importSlots <- struct{}{}
	defer func() { <-importSlots }()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	r := httptest.NewRequest("POST", "/images/load", nil).WithContext(ctx)
	done := make(chan error, 1)
	directory := t.TempDir()
	go func() { _, err := spoolImportAt(r, directory); done <- err }()
	select {
	case <-done:
		t.Fatal("slot was not held")
	case <-time.After(10 * time.Millisecond):
	}
	cancel()
	select {
	case err := <-done:
		if err != context.Canceled {
			t.Fatal(err)
		}
	case <-time.After(time.Second):
		t.Fatal("canceled import waited for slot")
	}
}
func TestImportDeadlineAndSlotReuse(t *testing.T) {
	// A real HTTP body read must be interrupted, rather than only checking ctx between reads.
	g, _ := fixture(t, "tests")
	g.cfg.ImportDirectory = t.TempDir()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { g.proxyImport(w, r, 40*time.Millisecond) }))
	defer server.Close()
	input, output := io.Pipe()
	defer input.Close()
	defer output.Close()
	req, _ := http.NewRequest("POST", server.URL+"/images/load", input)
	result := make(chan error, 1)
	go func() {
		response, err := http.DefaultClient.Do(req)
		if response != nil {
			response.Body.Close()
		}
		result <- err
	}()
	// Send a prefix without completing the upload.
	go func() { _, _ = output.Write([]byte("prefix")) }()
	select {
	case <-result:
	case <-time.After(time.Second):
		t.Fatal("stalled upload did not finish")
	}
	r := httptest.NewRequest("POST", "/images/load", bytes.NewReader(imageArchive(t, "tracker-check-11111111222243338444555555555555-app:latest", nil)))
	cleanup, err := spoolImportAt(r, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	cleanup()
}
