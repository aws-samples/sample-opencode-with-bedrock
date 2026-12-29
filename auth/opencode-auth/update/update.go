// Package update implements the self-update mechanism for opencode-auth.
// It downloads the installer zip and its detached Ed25519 signature via
// JWT-authenticated presigned URLs, verifies the signature against the public
// key compiled into the binary, and only then runs install.sh to replace the
// current binary.
package update

import (
	"archive/zip"
	"bytes"
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/aws-samples/sample-opencode-with-bedrock/auth/opencode-auth/signing"
)

// DownloadURLResponse is the response from /v1/update/download-url.
type DownloadURLResponse struct {
	DownloadURL string `json:"download_url"`
	ExpiresIn   int    `json:"expires_in"`
}

// ReleaseResponse is the response from /v1/update/release: the raw signed
// release manifest and its detached base64 Ed25519 signature.
type ReleaseResponse struct {
	Manifest  string `json:"manifest"`
	Signature string `json:"signature"`
}

// GetDownloadURL fetches a presigned download URL from the API via the proxy.
func GetDownloadURL(proxyURL string) (*DownloadURLResponse, error) {
	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Get(proxyURL + "/v1/update/download-url")
	if err != nil {
		return nil, fmt.Errorf("fetching download URL: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		return nil, fmt.Errorf("download URL returned status %d: %s", resp.StatusCode, string(body))
	}

	var dlResp DownloadURLResponse
	if err := json.NewDecoder(resp.Body).Decode(&dlResp); err != nil {
		return nil, fmt.Errorf("parsing download URL response: %w", err)
	}

	return &dlResp, nil
}

// DownloadZip downloads the installer zip from the presigned URL to a temp file.
func DownloadZip(downloadURL string) (string, error) {
	client := &http.Client{Timeout: 5 * time.Minute}
	resp, err := client.Get(downloadURL)
	if err != nil {
		return "", fmt.Errorf("downloading installer: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("download returned status %d", resp.StatusCode)
	}

	tmpFile, err := os.CreateTemp("", "opencode-installer-*.zip")
	if err != nil {
		return "", fmt.Errorf("creating temp file: %w", err)
	}
	defer tmpFile.Close()

	if _, err := io.Copy(tmpFile, resp.Body); err != nil {
		os.Remove(tmpFile.Name())
		return "", fmt.Errorf("writing installer zip: %w", err)
	}

	return tmpFile.Name(), nil
}

// GetSignedRelease fetches and verifies the signed release manifest without
// a binary-version check. Config patches use it: the patch is pinned by hash,
// and the caller skips any signed config_version it has already applied.
func GetSignedRelease(proxyURL string, keys []ed25519.PublicKey) (*signing.Release, error) {
	return GetRelease(proxyURL, keys, "", nil)
}

// GetRelease fetches the signed release manifest from the API via the proxy,
// verifies it with keys, and rejects any version that isn't newer than
// currentVersion (no downgrade or replay of an older signed release).
func GetRelease(proxyURL string, keys []ed25519.PublicKey, currentVersion string, compare func(a, b string) (int, error)) (*signing.Release, error) {
	client := &http.Client{Timeout: 10 * time.Second}
	resp, err := client.Get(proxyURL + "/v1/update/release")
	if err != nil {
		return nil, fmt.Errorf("fetching release manifest: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("release manifest returned status %d; refusing unsigned update", resp.StatusCode)
	}
	var rr ReleaseResponse
	if err := json.NewDecoder(io.LimitReader(resp.Body, 64*1024)).Decode(&rr); err != nil {
		return nil, fmt.Errorf("parsing release response: %w", err)
	}
	rel, err := signing.VerifyRelease(keys, []byte(rr.Manifest), []byte(rr.Signature))
	if err != nil {
		return nil, err
	}
	if compare == nil {
		return rel, nil
	}
	cmp, err := compare(rel.Version, currentVersion)
	if err != nil {
		return nil, fmt.Errorf("comparing release version: %w", err)
	}
	if cmp <= 0 {
		return nil, fmt.Errorf("signed release %s is not newer than installed %s; refusing downgrade", rel.Version, currentVersion)
	}
	return rel, nil
}

// ErrPatchAlreadyApplied means the signed config_version has already been
// applied on this machine; it is not a failure.
var ErrPatchAlreadyApplied = errors.New("config patch already applied")

// VerifyPatch decides whether a fetched config patch may be applied. It must
// match the signed release exactly (bytes and config_version), belong to this
// build's environment, and be newer than the last version applied here.
func VerifyPatch(rel *signing.Release, raw []byte, patchConfigVersion, lastApplied int, environment string) error {
	if err := rel.CheckEnvironment(environment); err != nil {
		return err
	}
	if err := rel.CheckConfigPatch(raw); err != nil {
		return err
	}
	if patchConfigVersion != rel.ConfigVersion {
		return fmt.Errorf("config patch version %d does not match signed release (%d)", patchConfigVersion, rel.ConfigVersion)
	}
	// version.json is unsigned; re-check the signed config_version so a
	// replayed older release can't re-apply an older patch.
	if rel.ConfigVersion <= lastApplied {
		return ErrPatchAlreadyApplied
	}
	return nil
}

// VerifyAndInstall reads the downloaded zip once, checks it against the hash
// in the verified release manifest, and only then extracts those same bytes
// and runs install.sh. Nothing is re-read from disk after the check.
func VerifyAndInstall(rel *signing.Release, zipPath string) error {
	data, err := os.ReadFile(zipPath)
	if err != nil {
		return fmt.Errorf("reading update package: %w", err)
	}
	if err := rel.CheckZip(data); err != nil {
		return err
	}
	return installFromBytes(data)
}

// installFromBytes extracts a verified zip held in memory and runs install.sh.
func installFromBytes(data []byte) error {
	if runtime.GOOS == "windows" {
		return fmt.Errorf("self-update is not supported on Windows; please download and install manually")
	}

	// Create temp directory for extraction
	tmpDir, err := os.MkdirTemp("", "opencode-update-*")
	if err != nil {
		return fmt.Errorf("creating temp dir: %w", err)
	}
	defer os.RemoveAll(tmpDir)

	// Extract zip
	if err := extractZip(data, tmpDir); err != nil {
		return fmt.Errorf("extracting zip: %w", err)
	}

	// Find and run install.sh
	installScript := filepath.Join(tmpDir, "install.sh")
	if _, err := os.Stat(installScript); os.IsNotExist(err) {
		return fmt.Errorf("install.sh not found in update package")
	}

	cmd := exec.Command("bash", installScript)
	cmd.Dir = tmpDir
	cmd.Stdout = os.Stderr // install.sh output goes to stderr
	cmd.Stderr = os.Stderr
	cmd.Stdin = os.Stdin

	if err := cmd.Run(); err != nil {
		return fmt.Errorf("install.sh failed: %w", err)
	}

	return nil
}

// extractZip extracts an in-memory zip to the destination directory.
func extractZip(data []byte, destDir string) error {
	r, err := zip.NewReader(bytes.NewReader(data), int64(len(data)))
	if err != nil {
		return err
	}

	for _, f := range r.File {
		destPath := filepath.Join(destDir, f.Name)

		// Prevent zip slip — filepath.HasPrefix is deprecated; use
		// strings.HasPrefix on the cleaned, absolute path instead.
		cleanDest := filepath.Clean(destPath)
		cleanDir := filepath.Clean(destDir) + string(os.PathSeparator)
		if !strings.HasPrefix(cleanDest, cleanDir) && cleanDest != filepath.Clean(destDir) {
			return fmt.Errorf("illegal file path in zip: %s", f.Name)
		}

		if f.FileInfo().IsDir() {
			os.MkdirAll(destPath, f.Mode())
			continue
		}

		// Create parent directories
		os.MkdirAll(filepath.Dir(destPath), 0755)

		outFile, err := os.OpenFile(destPath, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, f.Mode())
		if err != nil {
			return err
		}

		rc, err := f.Open()
		if err != nil {
			outFile.Close()
			return err
		}

		_, err = io.Copy(outFile, rc)
		rc.Close()
		outFile.Close()
		if err != nil {
			return err
		}
	}

	return nil
}
