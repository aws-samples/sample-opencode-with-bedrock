package signing

import (
	"crypto/ed25519"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"strings"
)

// Release is the signed release manifest (release.json). It binds a version
// to the exact installer zip and config patch published with it, so a valid
// signature can't be reused for other bytes or replayed for an older version.
type Release struct {
	Version           string `json:"version"`
	ZipSHA256         string `json:"zip_sha256"`
	ConfigVersion     int    `json:"config_version"`
	ConfigPatchSHA256 string `json:"config_patch_sha256,omitempty"`
}

// VerifyRelease checks sig (base64, as served in release.json.sig) over the raw
// manifest bytes with any of keys, then parses the manifest.
func VerifyRelease(keys []ed25519.PublicKey, manifest, sig []byte) (*Release, error) {
	raw, err := ParseSignature(sig)
	if err != nil {
		return nil, fmt.Errorf("release signature: %w", err)
	}
	if err := VerifyAny(keys, manifest, raw); err != nil {
		return nil, fmt.Errorf("release manifest %w", err)
	}
	var r Release
	if err := json.Unmarshal(manifest, &r); err != nil {
		return nil, fmt.Errorf("parsing release manifest: %w", err)
	}
	if r.Version == "" || r.ZipSHA256 == "" {
		return nil, fmt.Errorf("release manifest is missing version or zip_sha256")
	}
	return &r, nil
}

// CheckZip reports whether data hashes to the manifest's zip_sha256.
func (r *Release) CheckZip(data []byte) error {
	return checkSHA256("installer zip", r.ZipSHA256, data)
}

// CheckConfigPatch reports whether data hashes to the manifest's config patch hash.
func (r *Release) CheckConfigPatch(data []byte) error {
	if r.ConfigPatchSHA256 == "" {
		return fmt.Errorf("release manifest has no config_patch_sha256")
	}
	return checkSHA256("config patch", r.ConfigPatchSHA256, data)
}

func checkSHA256(what, want string, data []byte) error {
	sum := sha256.Sum256(data)
	if got := hex.EncodeToString(sum[:]); !strings.EqualFold(got, strings.TrimSpace(want)) {
		return fmt.Errorf("%s hash mismatch (got %s, release manifest says %s)", what, got, want)
	}
	return nil
}
