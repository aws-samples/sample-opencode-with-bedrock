package signing

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"testing"
)

func TestVerifyAny_SingleKey(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	otherPub, _, _ := ed25519.GenerateKey(rand.Reader)
	data := []byte("manifest bytes")
	sig, err := ParseSignature([]byte(base64.StdEncoding.EncodeToString(ed25519.Sign(priv, data)) + "\n"))
	if err != nil {
		t.Fatalf("ParseSignature: %v", err)
	}
	if err := VerifyAny([]ed25519.PublicKey{pub}, data, sig); err != nil {
		t.Fatalf("expected valid signature, got %v", err)
	}
	if err := VerifyAny([]ed25519.PublicKey{pub}, []byte("tampered"), sig); err == nil {
		t.Fatal("expected tampered data to fail")
	}
	if err := VerifyAny([]ed25519.PublicKey{otherPub}, data, sig); err == nil {
		t.Fatal("expected wrong key to fail")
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

func TestParsePublicKeysAndVerifyAny(t *testing.T) {
	pub1, priv1, _ := ed25519.GenerateKey(rand.Reader)
	pub2, priv2, _ := ed25519.GenerateKey(rand.Reader)
	_, other, _ := ed25519.GenerateKey(rand.Reader)
	enc := base64.StdEncoding.EncodeToString

	keys, err := ParsePublicKeys(enc(pub1) + ", " + enc(pub2) + ",")
	if err != nil || len(keys) != 2 {
		t.Fatalf("ParsePublicKeys: %v (%d keys)", err, len(keys))
	}
	data := []byte("release.json")
	for name, priv := range map[string]ed25519.PrivateKey{"current": priv1, "next": priv2} {
		if err := VerifyAny(keys, data, ed25519.Sign(priv, data)); err != nil {
			t.Fatalf("%s key: %v", name, err)
		}
	}
	if err := VerifyAny(keys, data, ed25519.Sign(other, data)); err == nil {
		t.Fatal("expected unknown key to be rejected")
	}
	if _, err := ParsePublicKeys(" , "); !errors.Is(err, ErrNoPublicKey) {
		t.Fatalf("expected ErrNoPublicKey, got %v", err)
	}
	if _, err := ParsePublicKeys(enc(pub1) + ",bad!"); err == nil {
		t.Fatal("expected error for a malformed key in the list")
	}
}
