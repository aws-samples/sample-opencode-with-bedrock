package signing

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func writeTemp(t *testing.T, data []byte) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "pkg.zip")
	if err := os.WriteFile(p, data, 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestVerifyFile_Valid(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	data := []byte("installer bytes")
	sig := ed25519.Sign(priv, data)

	encoded := base64.StdEncoding.EncodeToString(sig) + "\n"
	parsed, err := ParseSignature([]byte(encoded))
	if err != nil {
		t.Fatalf("ParseSignature: %v", err)
	}
	if err := VerifyFile(pub, writeTemp(t, data), parsed); err != nil {
		t.Fatalf("expected valid signature, got %v", err)
	}
}

func TestVerifyFile_TamperedData(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	sig := ed25519.Sign(priv, []byte("original"))
	if err := VerifyFile(pub, writeTemp(t, []byte("tampered")), sig); err == nil {
		t.Fatal("expected tampered package to fail verification")
	}
}

func TestVerifyFile_WrongKey(t *testing.T) {
	_, priv, _ := ed25519.GenerateKey(rand.Reader)
	otherPub, _, _ := ed25519.GenerateKey(rand.Reader)
	data := []byte("installer bytes")
	sig := ed25519.Sign(priv, data)
	if err := VerifyFile(otherPub, writeTemp(t, data), sig); err == nil {
		t.Fatal("expected signature from another key to fail verification")
	}
}

func TestVerifyFile_MissingFile(t *testing.T) {
	pub, _, _ := ed25519.GenerateKey(rand.Reader)
	if err := VerifyFile(pub, filepath.Join(t.TempDir(), "nope.zip"), make([]byte, ed25519.SignatureSize)); err == nil {
		t.Fatal("expected error for missing file")
	}
}

func TestParsePublicKey(t *testing.T) {
	pub, _, _ := ed25519.GenerateKey(rand.Reader)

	for name, enc := range map[string]string{
		"std":     base64.StdEncoding.EncodeToString(pub),
		"raw-std": base64.RawStdEncoding.EncodeToString(pub),
		"url":     base64.URLEncoding.EncodeToString(pub),
		"spaces":  "  " + base64.StdEncoding.EncodeToString(pub) + "\n",
	} {
		got, err := ParsePublicKey(enc)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		if !got.Equal(pub) {
			t.Fatalf("%s: key mismatch", name)
		}
	}
}

func TestParsePublicKey_Empty(t *testing.T) {
	if _, err := ParsePublicKey(""); !errors.Is(err, ErrNoPublicKey) {
		t.Fatalf("expected ErrNoPublicKey, got %v", err)
	}
}

func TestParsePublicKey_WrongLength(t *testing.T) {
	if _, err := ParsePublicKey(base64.StdEncoding.EncodeToString([]byte("short"))); err == nil {
		t.Fatal("expected length error")
	}
}

func TestParsePublicKey_NotBase64(t *testing.T) {
	if _, err := ParsePublicKey("not base64 !!!"); err == nil {
		t.Fatal("expected decode error")
	}
}

func TestParseSignature_Errors(t *testing.T) {
	if _, err := ParseSignature([]byte("  \n")); err == nil {
		t.Fatal("expected error for empty signature")
	}
	if _, err := ParseSignature([]byte(base64.StdEncoding.EncodeToString([]byte("short")))); err == nil {
		t.Fatal("expected length error")
	}
}
