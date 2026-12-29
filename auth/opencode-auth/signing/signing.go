// Package signing verifies Ed25519 signatures on release manifests.
//
// The release pipeline signs release.json (version plus SHA-256 hashes of the
// installer zip and config patch) with an Ed25519 private key and publishes the
// 64-byte signature, base64-encoded, as release.json.sig. The matching public
// keys are compiled into the binary, so a tampered or replayed release, or one
// served from a hijacked download host, is rejected before anything is applied.
package signing

import (
	"crypto/ed25519"
	"encoding/base64"
	"errors"
	"fmt"
	"strings"
)

// ErrNoPublicKey means the binary was built without an update signing key.
var ErrNoPublicKey = errors.New("this build has no update signing key; self-update is disabled")

// ParsePublicKey decodes a base64 (standard or URL, padded or not) Ed25519
// public key.
func ParsePublicKey(encoded string) (ed25519.PublicKey, error) {
	encoded = strings.TrimSpace(encoded)
	if encoded == "" {
		return nil, ErrNoPublicKey
	}
	raw, err := decodeBase64(encoded)
	if err != nil {
		return nil, fmt.Errorf("decoding update public key: %w", err)
	}
	if len(raw) != ed25519.PublicKeySize {
		return nil, fmt.Errorf("update public key must be %d bytes, got %d", ed25519.PublicKeySize, len(raw))
	}
	return ed25519.PublicKey(raw), nil
}

// ParseSignature decodes a base64 Ed25519 signature, tolerating surrounding
// whitespace (the .sig file usually ends with a newline).
func ParseSignature(encoded []byte) ([]byte, error) {
	s := strings.TrimSpace(string(encoded))
	if s == "" {
		return nil, errors.New("signature is empty")
	}
	raw, err := decodeBase64(s)
	if err != nil {
		return nil, fmt.Errorf("decoding signature: %w", err)
	}
	if len(raw) != ed25519.SignatureSize {
		return nil, fmt.Errorf("signature must be %d bytes, got %d", ed25519.SignatureSize, len(raw))
	}
	return raw, nil
}

// ParsePublicKeys decodes a comma-separated list of base64 Ed25519 public
// keys. Shipping the next key alongside the current one lets the signing key
// be rotated without forcing every user to reinstall.
func ParsePublicKeys(encoded string) ([]ed25519.PublicKey, error) {
	var keys []ed25519.PublicKey
	for _, part := range strings.Split(encoded, ",") {
		if strings.TrimSpace(part) == "" {
			continue
		}
		k, err := ParsePublicKey(part)
		if err != nil {
			return nil, err
		}
		keys = append(keys, k)
	}
	if len(keys) == 0 {
		return nil, ErrNoPublicKey
	}
	return keys, nil
}

// VerifyAny reports whether sig is a valid signature over data by any of keys.
func VerifyAny(keys []ed25519.PublicKey, data, sig []byte) error {
	for _, k := range keys {
		if ed25519.Verify(k, data, sig) {
			return nil
		}
	}
	return errors.New("signature is invalid")
}

func decodeBase64(s string) ([]byte, error) {
	for _, enc := range []*base64.Encoding{
		base64.StdEncoding, base64.RawStdEncoding, base64.URLEncoding, base64.RawURLEncoding,
	} {
		if b, err := enc.DecodeString(s); err == nil {
			return b, nil
		}
	}
	return nil, errors.New("not valid base64")
}
