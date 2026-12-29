package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestKeygenSignVerifyRoundTrip(t *testing.T) {
	var keys bytes.Buffer
	if err := run([]string{"keygen"}, nil, &keys); err != nil {
		t.Fatal(err)
	}
	var kp struct{ PrivateKey, PublicKey string }
	if err := json.Unmarshal(keys.Bytes(), &struct {
		PrivateKey *string `json:"private_key"`
		PublicKey  *string `json:"public_key"`
	}{&kp.PrivateKey, &kp.PublicKey}); err != nil {
		t.Fatal(err)
	}

	dir := t.TempDir()
	file := filepath.Join(dir, "pkg.zip")
	os.WriteFile(file, []byte("installer"), 0o600)

	// pubkey from the raw seed and from the JSON secret value must agree
	for _, in := range []string{kp.PrivateKey + "\n", keys.String()} {
		var pub bytes.Buffer
		if err := run([]string{"pubkey"}, strings.NewReader(in), &pub); err != nil {
			t.Fatal(err)
		}
		if strings.TrimSpace(pub.String()) != kp.PublicKey {
			t.Fatalf("pubkey mismatch: %q vs %q", pub.String(), kp.PublicKey)
		}
	}

	var sig bytes.Buffer
	if err := run([]string{"sign", file}, strings.NewReader(keys.String()), &sig); err != nil {
		t.Fatal(err)
	}
	sigFile := filepath.Join(dir, "pkg.zip.sig")
	os.WriteFile(sigFile, sig.Bytes(), 0o600)

	var out bytes.Buffer
	if err := run([]string{"verify", kp.PublicKey, file, sigFile}, nil, &out); err != nil {
		t.Fatalf("verify: %v", err)
	}

	os.WriteFile(file, []byte("tampered"), 0o600)
	if err := run([]string{"verify", kp.PublicKey, file, sigFile}, nil, &out); err == nil {
		t.Fatal("expected verify to fail on tampered file")
	}
}

func TestReadPrivateKeyErrors(t *testing.T) {
	for _, in := range []string{"", "not base64!", "c2hvcnQ=", `{"private_key": 1}`} {
		if _, err := readPrivateKey(strings.NewReader(in)); err == nil {
			t.Fatalf("expected error for %q", in)
		}
	}
}
