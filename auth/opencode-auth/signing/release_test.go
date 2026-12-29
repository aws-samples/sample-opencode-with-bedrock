package signing

import (
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"testing"
)

func signedRelease(t *testing.T, priv ed25519.PrivateKey, r Release) (manifest, sig []byte) {
	t.Helper()
	manifest, err := json.Marshal(r)
	if err != nil {
		t.Fatal(err)
	}
	return manifest, []byte(base64.StdEncoding.EncodeToString(ed25519.Sign(priv, manifest)) + "\n")
}

func sha(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

func TestVerifyRelease(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	_, other, _ := ed25519.GenerateKey(rand.Reader)
	zip, patch := []byte("zip bytes"), []byte(`{"config_version":5}`)
	want := Release{Version: "1.3.0", ZipSHA256: sha(zip), ConfigVersion: 5, ConfigPatchSHA256: sha(patch)}

	m, s := signedRelease(t, priv, want)
	r, err := VerifyRelease([]ed25519.PublicKey{pub}, m, s)
	if err != nil {
		t.Fatalf("VerifyRelease: %v", err)
	}
	if *r != want {
		t.Fatalf("got %+v", *r)
	}
	if err := r.CheckZip(zip); err != nil {
		t.Fatal(err)
	}
	if err := r.CheckZip([]byte("other")); err == nil {
		t.Fatal("expected zip hash mismatch")
	}
	if err := r.CheckConfigPatch(patch); err != nil {
		t.Fatal(err)
	}
	if err := r.CheckConfigPatch([]byte("{}")); err == nil {
		t.Fatal("expected config patch hash mismatch")
	}

	// Tampered manifest (e.g. bumped version) breaks the signature.
	if _, err := VerifyRelease([]ed25519.PublicKey{pub}, append(m, ' '), s); err == nil {
		t.Fatal("expected tampered manifest to fail")
	}
	// Signed by an unknown key.
	m2, s2 := signedRelease(t, other, want)
	if _, err := VerifyRelease([]ed25519.PublicKey{pub}, m2, s2); err == nil {
		t.Fatal("expected unknown key to fail")
	}
	// Validly signed but incomplete.
	m3, s3 := signedRelease(t, priv, Release{Version: "1.3.0"})
	if _, err := VerifyRelease([]ed25519.PublicKey{pub}, m3, s3); err == nil {
		t.Fatal("expected missing zip_sha256 to fail")
	}
	// No config patch hash.
	r4 := Release{Version: "1.3.0", ZipSHA256: sha(zip)}
	if err := r4.CheckConfigPatch(patch); err == nil {
		t.Fatal("expected error when config_patch_sha256 is absent")
	}
}

func TestCheckEnvironment(t *testing.T) {
	r := Release{Environment: "dev"}
	if err := r.CheckEnvironment("dev"); err != nil {
		t.Fatal(err)
	}
	if err := r.CheckEnvironment(""); err != nil {
		t.Fatal("a build without an environment should accept any release")
	}
	if err := r.CheckEnvironment("prod"); err == nil {
		t.Fatal("expected dev release to be refused by a prod build")
	}
	if err := (&Release{}).CheckEnvironment("prod"); err == nil {
		t.Fatal("expected a release without an environment to be refused by a prod build")
	}
}
