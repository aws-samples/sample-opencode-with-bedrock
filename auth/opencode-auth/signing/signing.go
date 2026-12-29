// Package signing verifies Ed25519 signatures on self-update packages.
//
// The release pipeline signs the raw bytes of opencode-installer.zip with an
// Ed25519 private key and publishes the 64-byte signature, base64-encoded, as
// opencode-installer.zip.sig. The matching public key is compiled into the
// binary, so a tampered package or a package served from a hijacked download
// host is rejected before it is extracted or executed.
package signing

import (
	"crypto/ed25519"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"os"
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

// VerifyFile checks that sig is a valid signature by pub over the full
// contents of the file at path.
func VerifyFile(pub ed25519.PublicKey, path string, sig []byte) error {
	f, err := os.Open(path)
	if err != nil {
		return fmt.Errorf("opening update package: %w", err)
	}
	defer f.Close()

	data, err := io.ReadAll(f)
	if err != nil {
		return fmt.Errorf("reading update package: %w", err)
	}
	if !ed25519.Verify(pub, data, sig) {
		return errors.New("update package signature is invalid")
	}
	return nil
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
