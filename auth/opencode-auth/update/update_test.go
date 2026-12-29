package update

import (
	"archive/zip"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"github.com/aws-samples/sample-opencode-with-bedrock/auth/opencode-auth/signing"
	"github.com/aws-samples/sample-opencode-with-bedrock/auth/opencode-auth/version"
)

func TestGetDownloadURL_Success(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/update/download-url" {
			t.Errorf("unexpected path: %s", r.URL.Path)
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(DownloadURLResponse{
			DownloadURL: "https://example.com/installer.zip",
			ExpiresIn:   3600,
		})
	}))
	defer srv.Close()

	resp, err := GetDownloadURL(srv.URL)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if resp.DownloadURL != "https://example.com/installer.zip" {
		t.Errorf("DownloadURL = %q, want %q", resp.DownloadURL, "https://example.com/installer.zip")
	}
	if resp.ExpiresIn != 3600 {
		t.Errorf("ExpiresIn = %d, want %d", resp.ExpiresIn, 3600)
	}
}

func TestGetDownloadURL_ServerError(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		w.Write([]byte(`{"error": "internal server error"}`))
	}))
	defer srv.Close()

	_, err := GetDownloadURL(srv.URL)
	if err == nil {
		t.Error("expected error for 500 response")
	}
}

func TestGetDownloadURL_Unauthorized(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error": "unauthorized"}`))
	}))
	defer srv.Close()

	_, err := GetDownloadURL(srv.URL)
	if err == nil {
		t.Error("expected error for 401 response")
	}
}

func TestGetDownloadURL_UnreachableServer(t *testing.T) {
	_, err := GetDownloadURL("http://127.0.0.1:1")
	if err == nil {
		t.Error("expected error for unreachable server")
	}
}

func TestDownloadZip_Success(t *testing.T) {
	// Serve a small valid zip file
	zipContent := createTestZip(t, map[string]string{
		"install.sh": "#!/bin/bash\necho hello",
	})

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/zip")
		w.Write(zipContent)
	}))
	defer srv.Close()

	path, err := DownloadZip(srv.URL)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	defer os.Remove(path)

	// Verify the file exists and has content
	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("downloaded file not found: %v", err)
	}
	if info.Size() == 0 {
		t.Error("downloaded file is empty")
	}
}

func TestDownloadZip_ServerError(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusForbidden)
	}))
	defer srv.Close()

	_, err := DownloadZip(srv.URL)
	if err == nil {
		t.Error("expected error for 403 response")
	}
}

func TestExtractZip_ValidZip(t *testing.T) {
	zipContent := createTestZip(t, map[string]string{
		"file1.txt": "hello",
		"file2.txt": "world",
	})

	// Extract
	destDir := t.TempDir()
	if err := extractZip(zipContent, destDir); err != nil {
		t.Fatalf("extractZip() error: %v", err)
	}

	// Verify files
	data, err := os.ReadFile(filepath.Join(destDir, "file1.txt"))
	if err != nil {
		t.Fatalf("file1.txt not found: %v", err)
	}
	if string(data) != "hello" {
		t.Errorf("file1.txt = %q, want %q", string(data), "hello")
	}
}

func TestExtractAndInstall_MissingInstallSh(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("self-update not supported on Windows")
	}

	// Create a zip without install.sh
	zipContent := createTestZip(t, map[string]string{
		"readme.txt": "no installer here",
	})

	err := installFromBytes(zipContent)
	if err == nil {
		t.Error("expected error when install.sh is missing")
	}
	if err != nil && !containsString(err.Error(), "install.sh not found") {
		t.Errorf("unexpected error message: %v", err)
	}
}

func TestExtractAndInstall_WindowsUnsupported(t *testing.T) {
	if runtime.GOOS != "windows" {
		t.Skip("this test only runs on Windows")
	}

	err := installFromBytes([]byte("not a zip"))
	if err == nil {
		t.Error("expected error on Windows")
	}
}

func sha256hex(b []byte) string { s := sha256.Sum256(b); return hex.EncodeToString(s[:]) }

// writeZip writes a zip whose install.sh creates marker; returns its path, the
// marker path and the zip bytes.
func writeZip(t *testing.T) (zipPath, marker string, content []byte) {
	t.Helper()
	marker = filepath.Join(t.TempDir(), "install-ran")
	content = createTestZip(t, map[string]string{
		"install.sh": "#!/bin/bash\ntouch '" + marker + "'\n",
	})
	zipPath = filepath.Join(t.TempDir(), "pkg.zip")
	if err := os.WriteFile(zipPath, content, 0o600); err != nil {
		t.Fatal(err)
	}
	return zipPath, marker, content
}

// releaseServer serves /v1/update/release with a manifest signed by priv.
func releaseServer(t *testing.T, priv ed25519.PrivateKey, rel signing.Release) *httptest.Server {
	t.Helper()
	manifest, err := json.Marshal(rel)
	if err != nil {
		t.Fatal(err)
	}
	sig := base64.StdEncoding.EncodeToString(ed25519.Sign(priv, manifest))
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/update/release" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		json.NewEncoder(w).Encode(ReleaseResponse{Manifest: string(manifest), Signature: sig})
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestGetRelease(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	_, other, _ := ed25519.GenerateKey(rand.Reader)
	keys := []ed25519.PublicKey{pub}
	rel := signing.Release{Version: "1.3.0", ZipSHA256: "ab"}

	if got, err := GetRelease(releaseServer(t, priv, rel).URL, keys, "1.2.4", version.Compare); err != nil || got.Version != "1.3.0" {
		t.Fatalf("newer signed release: %v %+v", err, got)
	}
	for _, installed := range []string{"1.3.0", "1.4.0"} {
		if _, err := GetRelease(releaseServer(t, priv, rel).URL, keys, installed, version.Compare); err == nil {
			t.Fatalf("expected downgrade/replay to %s to be refused", installed)
		}
	}
	if _, err := GetRelease(releaseServer(t, other, rel).URL, keys, "1.2.4", version.Compare); err == nil {
		t.Fatal("expected release signed by an unknown key to be refused")
	}
	missing := httptest.NewServer(http.NotFoundHandler())
	defer missing.Close()
	if _, err := GetRelease(missing.URL, keys, "1.2.4", version.Compare); err == nil {
		t.Fatal("expected missing release manifest to be refused")
	}
}

func TestVerifyAndInstall_MatchingHashRunsInstaller(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("self-update not supported on Windows")
	}
	zipPath, marker, content := writeZip(t)
	if err := VerifyAndInstall(&signing.Release{Version: "1.3.0", ZipSHA256: sha256hex(content)}, zipPath); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if _, err := os.Stat(marker); err != nil {
		t.Fatalf("install.sh did not run: %v", err)
	}
}

func TestVerifyAndInstall_HashMismatchDoesNotRunInstaller(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("self-update not supported on Windows")
	}
	zipPath, marker, content := writeZip(t)
	rel := &signing.Release{Version: "1.3.0", ZipSHA256: sha256hex(content)}
	if err := os.WriteFile(zipPath, append(content, 'x'), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := VerifyAndInstall(rel, zipPath); err == nil {
		t.Fatal("expected hash mismatch for a tampered zip")
	}
	if _, err := os.Stat(marker); !os.IsNotExist(err) {
		t.Fatal("install.sh ran for a tampered package")
	}
}

// createTestZip creates an in-memory zip file with the given files.
func createTestZip(t *testing.T, files map[string]string) []byte {
	t.Helper()

	tmpFile, err := os.CreateTemp("", "testzip-*.zip")
	if err != nil {
		t.Fatal(err)
	}
	defer os.Remove(tmpFile.Name())

	w := zip.NewWriter(tmpFile)
	for name, content := range files {
		f, err := w.Create(name)
		if err != nil {
			t.Fatal(err)
		}
		f.Write([]byte(content))
	}
	w.Close()
	tmpFile.Close()

	data, err := os.ReadFile(tmpFile.Name())
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func containsString(s, substr string) bool {
	return len(s) >= len(substr) && searchString(s, substr)
}

func searchString(s, substr string) bool {
	for i := 0; i <= len(s)-len(substr); i++ {
		if s[i:i+len(substr)] == substr {
			return true
		}
	}
	return false
}

func TestVerifyPatch(t *testing.T) {
	raw := []byte(`{"config_version":7,"patches":{}}`)
	rel := &signing.Release{Version: "1.3.0", Environment: "dev", ZipSHA256: "ab", ConfigVersion: 7, ConfigPatchSHA256: sha256hex(raw)}

	cases := []struct {
		name        string
		raw         []byte
		patchVer    int
		lastApplied int
		env         string
		wantErr     error // nil = apply; ErrPatchAlreadyApplied = skip quietly
		wantAnyErr  bool
	}{
		{"matching patch", raw, 7, 6, "dev", nil, false},
		{"build without environment", raw, 7, 6, "", nil, false},
		{"hash mismatch", []byte(`{"config_version":7,"patches":{"x":{}}}`), 7, 6, "dev", nil, true},
		{"config_version mismatch", raw, 8, 6, "dev", nil, true},
		{"already applied", raw, 7, 7, "dev", ErrPatchAlreadyApplied, true},
		{"older than applied", raw, 7, 9, "dev", ErrPatchAlreadyApplied, true},
		{"other environment", raw, 7, 6, "prod", nil, true},
	}
	for _, c := range cases {
		err := VerifyPatch(rel, c.raw, c.patchVer, c.lastApplied, c.env)
		if !c.wantAnyErr && err != nil {
			t.Errorf("%s: unexpected error %v", c.name, err)
		}
		if c.wantAnyErr && err == nil {
			t.Errorf("%s: expected an error", c.name)
		}
		if c.wantErr != nil && !errors.Is(err, c.wantErr) {
			t.Errorf("%s: got %v, want %v", c.name, err, c.wantErr)
		}
		if c.wantErr == nil && errors.Is(err, ErrPatchAlreadyApplied) {
			t.Errorf("%s: should be a hard failure, not 'already applied'", c.name)
		}
	}

	noHash := &signing.Release{Version: "1.3.0", ZipSHA256: "ab", ConfigVersion: 7}
	if err := VerifyPatch(noHash, raw, 7, 6, ""); err == nil {
		t.Error("expected error when the release has no config_patch_sha256")
	}
}
