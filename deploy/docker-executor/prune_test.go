package main

import (
	"net/http/httptest"
	"testing"
)

func TestActualCLIPruneFilterFormats(t *testing.T) {
	g, _ := fixture(t, "maintenance")
	for _, raw := range []string{
		`{"label":{"tracker.task":true},"label!":{"com.docker.compose.project":true},"until":{"24h":true}}`,
		`{"label":["tracker.task_code"],"label!":["com.docker.compose.project"],"until":["48h"]}`,
	} {
		r := httptest.NewRequest("POST", "/containers/prune", nil)
		q := r.URL.Query()
		q.Set("filters", raw)
		r.URL.RawQuery = q.Encode()
		if err := g.authorize(r); err != nil {
			t.Fatal(err)
		}
	}
	for _, raw := range []string{
		`{"label":{"tracker.task":false},"label!":{"com.docker.compose.project":true},"until":{"24h":true}}`,
		`{"label":{"tracker.task":true},"label!":{"com.docker.compose.project":false},"until":{"24h":true}}`,
		`{"label":["tracker.task"],"label!":["com.docker.compose.project"],"until":["-1h"]}`,
	} {
		r := httptest.NewRequest("POST", "/containers/prune", nil)
		q := r.URL.Query()
		q.Set("filters", raw)
		r.URL.RawQuery = q.Encode()
		if g.authorize(r) == nil {
			t.Fatal("unsafe filters accepted", raw)
		}
	}
}
func TestTestRoleCanOnlyPruneOldBuildCache(t *testing.T) {
	g, _ := fixture(t, "tests")
	if err := g.authorize(httptest.NewRequest("GET", "/system/df", nil)); err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		filters, all string
		allowed      bool
	}{
		{`{"until":{"24h":true}}`, "0", true},
		{`{"until":["48h"]}`, "false", true},
		{`{"until":{"1h":true}}`, "0", false},
		{`{"until":{"24h":true}}`, "1", false},
		{`{}`, "0", false},
	} {
		r := httptest.NewRequest("POST", "/build/prune", nil)
		q := r.URL.Query()
		q.Set("filters", tc.filters)
		q.Set("all", tc.all)
		r.URL.RawQuery = q.Encode()
		if err := g.authorize(r); (err == nil) != tc.allowed {
			t.Fatal(tc, err)
		}
	}
	if g.authorize(httptest.NewRequest("POST", "/containers/prune", nil)) == nil {
		t.Fatal("test role can prune containers")
	}
	if g.authorize(httptest.NewRequest("POST", "/volumes/prune", nil)) == nil {
		t.Fatal("test role can prune volumes")
	}
}
