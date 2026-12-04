package modelreplay

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func TestNativeLLMIdentityKeepsHTTPRetriesDistinctAndReplayExact(t *testing.T) {
	s, err := New(Options{Mode: "replay", Identity: testIdentity("native-call"), AccessToken: []byte(testToken),
		Tape: fixtureTape(t), Timing: Timing{Mode: "zero"}, OutputDir: filepath.Join(t.TempDir(), "model")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	cases := []struct {
		turn               int
		values             []string
		wantID, wantStatus string
	}{
		{0, []string{"native-call-1"}, "native-call-1", "exact"},
		{0, []string{"native-call-1"}, "native-call-1", "exact"}, // Cached retry, same native call.
		{0, []string{"private invalid value"}, "", "invalid"},
		{0, []string{testToken}, "", "invalid"},
		{0, []string{"native-call-1", "another-call"}, "", "invalid"},
		{1, nil, "", ""},
		{2, []string{"native-call-3"}, "native-call-3", "exact"},
	}
	for _, tc := range cases {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(requestAt(tc.turn)))
		r.Header.Set("Authorization", "Bearer "+testToken)
		for _, value := range tc.values {
			r.Header.Add(nativeLLMCallIDHeader, value)
		}
		w := httptest.NewRecorder()
		s.ServeHTTP(w, r)
		if w.Code != 200 || !bytes.Equal(w.Body.Bytes(), bytes.Join(framesAt(tc.turn), nil)) {
			t.Fatal("identity observation changed Strict replay or SSE output")
		}
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	requests := assertBoundaryRequests(t, s, uint64(len(cases)))
	events, _ := readBoundaries(t, s)
	position := 0
	for _, event := range events {
		if event.Event == "http_request_received" {
			if event.NativeLLMCallID != "" || event.NativeLLMIdentityStatus != "" {
				t.Fatal("identity was accepted before authorization")
			}
			continue
		}
		tc := cases[position]
		if event.NativeLLMCallID != tc.wantID || event.NativeLLMIdentityStatus != tc.wantStatus {
			t.Fatal("native identity was lost, changed or unsafe metadata retained")
		}
		if event.Event == "http_request_finished" {
			position++
		}
	}
	if position != len(cases) || len(requests) != len(cases) {
		t.Fatal("native call identity merged separate HTTP requests")
	}
}

func TestNativeHTTPRequestMetadataIsAuthenticatedAndNeverChangesReplay(t *testing.T) {
	s, err := New(Options{Mode: "replay", Identity: testIdentity("http-id"), AccessToken: []byte(testToken), Tape: fixtureTape(t), Timing: Timing{Mode: "zero"}, OutputDir: filepath.Join(t.TempDir(), "model")})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = s.Close() })
	cases := []struct {
		call         string
		values       []string
		want, status string
	}{
		{"native-call", []string{strings.Repeat("a", 32)}, strings.Repeat("a", 32), "exact"},
		{"native-call", []string{strings.Repeat("b", 32)}, strings.Repeat("b", 32), "exact"},
		{"", []string{strings.Repeat("a", 32)}, "", "invalid"},
		{"native-call", []string{testToken}, "", "invalid"},
		{"native-call", []string{strings.Repeat("a", 32), strings.Repeat("b", 32)}, "", "invalid"},
		{"native-call", []string{strings.Repeat("0", 32)}, "", "invalid"},
		{"native-call", nil, "", ""},
	}
	for _, tc := range cases {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(requestAt(0)))
		r.Header.Set("Authorization", "Bearer "+testToken)
		if tc.call != "" {
			r.Header.Set(nativeLLMCallIDHeader, tc.call)
		}
		for _, v := range tc.values {
			r.Header.Add(nativeHTTPRequestIDHeader, v)
		}
		w := httptest.NewRecorder()
		s.ServeHTTP(w, r)
		if w.Code != 200 || !bytes.Equal(w.Body.Bytes(), bytes.Join(framesAt(0), nil)) {
			t.Fatal("HTTP metadata changed replay")
		}
	}
	for turn := 1; turn <= 2; turn++ {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(requestAt(turn)))
		r.Header.Set("Authorization", "Bearer "+testToken)
		w := httptest.NewRecorder()
		s.ServeHTTP(w, r)
		if w.Code != 200 {
			t.Fatal("fixture did not complete")
		}
		cases = append(cases, struct {
			call         string
			values       []string
			want, status string
		}{})
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	events, _ := readBoundaries(t, s)
	position := 0
	for _, e := range events {
		if e.Event == "http_request_received" {
			if e.NativeHTTPRequestID != "" || e.NativeHTTPIdentityStatus != "" {
				t.Fatal("unauthorized HTTP identity recorded")
			}
			continue
		}
		tc := cases[position]
		if e.NativeHTTPRequestID != tc.want || e.NativeHTTPIdentityStatus != tc.status {
			t.Fatal("unsafe or changed HTTP identity")
		}
		if e.Event == "http_request_finished" {
			position++
		}
	}
	if position != len(cases) {
		t.Fatal("HTTP attempts collapsed")
	}
}
