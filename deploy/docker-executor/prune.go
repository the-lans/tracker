package main

import (
	"encoding/json"
	"net/http"
	"sort"
	"time"
)

// Docker CLI sends boolean sets; older clients send arrays of values.
func pruneFilters(r *http.Request) (map[string][]string, error) {
	var raw map[string]json.RawMessage
	if json.Unmarshal([]byte(r.URL.Query().Get("filters")), &raw) != nil || len(raw) == 0 {
		return nil, denied("scoped prune filters are required")
	}
	result := make(map[string][]string, len(raw))
	for name, value := range raw {
		var values []string
		if json.Unmarshal(value, &values) == nil && values != nil {
			result[name] = values
			continue
		}
		var set map[string]bool
		if json.Unmarshal(value, &set) != nil || set == nil {
			return nil, denied("invalid prune filter values")
		}
		for v, enabled := range set {
			if enabled {
				result[name] = append(result[name], v)
			}
		}
		sort.Strings(result[name])
	}
	return result, nil
}

func pruneAge(filters map[string][]string, minimum time.Duration) error {
	if len(filters["until"]) != 1 {
		return denied("prune must have one age limit")
	}
	age, err := time.ParseDuration(filters["until"][0])
	if err != nil || age <= 0 || age < minimum {
		return denied("prune age is below the permitted minimum")
	}
	return nil
}

func testCachePrune(r *http.Request) error {
	if all := r.URL.Query().Get("all"); all != "" && all != "0" && all != "false" {
		return denied("test executor cannot prune all build cache")
	}
	filters, err := pruneFilters(r)
	if err != nil {
		return err
	}
	for key := range filters {
		if key != "until" {
			return denied("test cache prune only supports an age limit")
		}
	}
	return pruneAge(filters, 24*time.Hour)
}
