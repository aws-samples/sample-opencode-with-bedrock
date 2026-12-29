package main

import (
	"bytes"
	"crypto/ed25519"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/aws-samples/sample-opencode-with-bedrock/auth/opencode-auth/signing"
)

type keyPair struct {
	PrivateKey string `json:"private_key"`
	PublicKey  string `json:"public_key"`
}

func keygen(t *testing.T) (keyPair, string) {
	t.Helper()
	var out bytes.Buffer
	if err := run([]string{"keygen"}, nil, &out); err != nil {
		t.Fatal(err)
	}
	var kp keyPair
	if err := json.Unmarshal(out.Bytes(), &kp); err != nil {
		t.Fatal(err)
	}
	return kp, out.String()
}

func writeFile(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.WriteFile(path, data, 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestManifestSignVerifyRoundTrip(t *testing.T) {
	kp, secret := keygen(t)
	next, _ := keygen(t)
	dir := t.TempDir()
	zip, patch := filepath.Join(dir, "pkg.zip"), filepath.Join(dir, "config-patch.json")
	writeFile(t, zip, []byte("installer"))
	writeFile(t, patch, []byte(`{"config_version":7}`))

	// pubkey from the raw seed and from the JSON secret value must agree
	for _, in := range []string{kp.PrivateKey + "\n", secret} {
		var pub bytes.Buffer
		if err := run([]string{"pubkey"}, strings.NewReader(in), &pub); err != nil {
			t.Fatal(err)
		}
		if strings.TrimSpace(pub.String()) != kp.PublicKey {
			t.Fatalf("pubkey mismatch: %q vs %q", pub.String(), kp.PublicKey)
		}
	}

	var manifest bytes.Buffer
	if err := run([]string{"manifest", "1.3.0", zip, "7", patch}, nil, &manifest); err != nil {
		t.Fatal(err)
	}
	mPath := filepath.Join(dir, "release.json")
	writeFile(t, mPath, manifest.Bytes())

	var sig bytes.Buffer
	if err := run([]string{"sign", mPath}, strings.NewReader(secret), &sig); err != nil {
		t.Fatal(err)
	}
	sigPath := mPath + ".sig"
	writeFile(t, sigPath, sig.Bytes())

	// Verify with a key list that includes the signer (rotation-ready).
	keys := next.PublicKey + "," + kp.PublicKey
	var out bytes.Buffer
	if err := run([]string{"verify", keys, mPath, sigPath}, nil, &out); err != nil {
		t.Fatalf("verify: %v", err)
	}

	rel, err := signing.VerifyRelease(mustKeys(t, keys), manifest.Bytes(), sig.Bytes())
	if err != nil {
		t.Fatal(err)
	}
	if rel.Version != "1.3.0" || rel.ConfigVersion != 7 {
		t.Fatalf("unexpected release %+v", rel)
	}
	if err := rel.CheckZip([]byte("installer")); err != nil {
		t.Fatal(err)
	}
	if err := rel.CheckConfigPatch([]byte(`{"config_version":7}`)); err != nil {
		t.Fatal(err)
	}

	writeFile(t, mPath, []byte(strings.Replace(manifest.String(), "1.3.0", "9.9.9", 1)))
	if err := run([]string{"verify", keys, mPath, sigPath}, nil, &out); err == nil {
		t.Fatal("expected verify to fail on a tampered manifest")
	}
}

func mustKeys(t *testing.T, s string) []ed25519.PublicKey {
	t.Helper()
	k, err := signing.ParsePublicKeys(s)
	if err != nil {
		t.Fatal(err)
	}
	return k
}

func TestManifestArgErrors(t *testing.T) {
	var out bytes.Buffer
	if err := run([]string{"manifest", "1.0.0"}, nil, &out); err == nil {
		t.Fatal("expected usage error")
	}
	zip := filepath.Join(t.TempDir(), "z")
	writeFile(t, zip, []byte("z"))
	if err := run([]string{"manifest", "1.0.0", zip, "x"}, nil, &out); err == nil {
		t.Fatal("expected config_version error")
	}
}

func TestReadPrivateKeyErrors(t *testing.T) {
	for _, in := range []string{"", "not base64!", "c2hvcnQ=", `{"private_key": 1}`} {
		if _, err := readPrivateKey(strings.NewReader(in)); err == nil {
			t.Fatalf("expected error for %q", in)
		}
	}
}

func TestCheckKeys(t *testing.T) {
	kp, secret := keygen(t)
	next, _ := keygen(t)
	var out bytes.Buffer
	if err := run([]string{"check-keys", kp.PublicKey + "," + next.PublicKey}, strings.NewReader(secret), &out); err != nil {
		t.Fatalf("valid list: %v", err)
	}
	if err := run([]string{"check-keys", next.PublicKey}, strings.NewReader(secret), &out); err == nil {
		t.Fatal("expected failure when the signing key is missing from the list")
	}
	if err := run([]string{"check-keys", kp.PublicKey + ",typo!"}, strings.NewReader(secret), &out); err == nil {
		t.Fatal("expected failure for a malformed extra key")
	}
}
