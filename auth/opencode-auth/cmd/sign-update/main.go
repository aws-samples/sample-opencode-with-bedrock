// Command sign-update manages the Ed25519 key that signs opencode-auth
// self-update packages.
//
//	sign-update keygen            print a new key pair as JSON {"private_key","public_key"} (base64)
//	sign-update pubkey            read a private key (base64) on stdin, print its public key
//	sign-update manifest <version> <zip> <config_version> [<config-patch.json> [<environment>]]
//	                              print release.json binding the version to the file hashes
//	sign-update sign <file>       read a private key (base64) on stdin, print a base64 signature of <file>
//	sign-update verify <pubkeys> <file> <sigfile>   pubkeys may be comma-separated
//	sign-update check-keys <pubkeys>                read a private key on stdin; fail unless
//	                              every key parses and the signing key is in the list
//
// The private key is read from stdin so it never appears in argv or the
// process list. publish-distribution.sh pipes it in from Secrets Manager.
package main

import (
	"bufio"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"

	"github.com/aws-samples/sample-opencode-with-bedrock/auth/opencode-auth/signing"
)

func sha256hex(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func main() {
	if err := run(os.Args[1:], os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "sign-update:", err)
		os.Exit(1)
	}
}

func run(args []string, stdin io.Reader, stdout io.Writer) error {
	if len(args) == 0 {
		return fmt.Errorf("usage: sign-update keygen | pubkey | check-keys <pubkeys> | manifest <version> <zip> <config_version> [<patch>] | sign <file> | verify <pubkeys> <file> <sigfile>")
	}
	switch args[0] {
	case "keygen":
		pub, priv, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			return err
		}
		return json.NewEncoder(stdout).Encode(map[string]string{
			"private_key": base64.StdEncoding.EncodeToString(priv.Seed()),
			"public_key":  base64.StdEncoding.EncodeToString(pub),
		})
	case "pubkey":
		priv, err := readPrivateKey(stdin)
		if err != nil {
			return err
		}
		_, err = fmt.Fprintln(stdout, base64.StdEncoding.EncodeToString(priv.Public().(ed25519.PublicKey)))
		return err
	case "manifest":
		if len(args) < 4 || len(args) > 6 {
			return fmt.Errorf("usage: sign-update manifest <version> <zip> <config_version> [<config-patch.json> [<environment>]]")
		}
		zipData, err := os.ReadFile(args[2])
		if err != nil {
			return err
		}
		cv, err := strconv.Atoi(args[3])
		if err != nil {
			return fmt.Errorf("config_version must be an integer: %w", err)
		}
		rel := signing.Release{Version: args[1], ZipSHA256: sha256hex(zipData), ConfigVersion: cv}
		if len(args) >= 5 {
			patch, err := os.ReadFile(args[4])
			if err != nil {
				return err
			}
			rel.ConfigPatchSHA256 = sha256hex(patch)
		}
		if len(args) == 6 {
			rel.Environment = args[5]
		}
		return json.NewEncoder(stdout).Encode(rel)
	case "sign":
		if len(args) != 2 {
			return fmt.Errorf("usage: sign-update sign <file>")
		}
		priv, err := readPrivateKey(stdin)
		if err != nil {
			return err
		}
		data, err := os.ReadFile(args[1])
		if err != nil {
			return err
		}
		_, err = fmt.Fprintln(stdout, base64.StdEncoding.EncodeToString(ed25519.Sign(priv, data)))
		return err
	case "check-keys":
		if len(args) != 2 {
			return fmt.Errorf("usage: sign-update check-keys <pubkeys>")
		}
		keys, err := signing.ParsePublicKeys(args[1])
		if err != nil {
			return err
		}
		priv, err := readPrivateKey(stdin)
		if err != nil {
			return err
		}
		probe := []byte("sign-update check-keys")
		if err := signing.VerifyAny(keys, probe, ed25519.Sign(priv, probe)); err != nil {
			return fmt.Errorf("the signing key's public key is not in the list")
		}
		_, err = fmt.Fprintf(stdout, "OK (%d keys)\n", len(keys))
		return err
	case "verify":
		if len(args) != 4 {
			return fmt.Errorf("usage: sign-update verify <pubkeys> <file> <sigfile> (pubkeys: comma-separated)")
		}
		keys, err := signing.ParsePublicKeys(args[1])
		if err != nil {
			return err
		}
		data, err := os.ReadFile(args[2])
		if err != nil {
			return err
		}
		raw, err := os.ReadFile(args[3])
		if err != nil {
			return err
		}
		sig, err := signing.ParseSignature(raw)
		if err != nil {
			return err
		}
		if err := signing.VerifyAny(keys, data, sig); err != nil {
			return err
		}
		_, err = fmt.Fprintln(stdout, "OK")
		return err
	default:
		return fmt.Errorf("unknown command %q", args[0])
	}
}

// readPrivateKey reads a base64 Ed25519 key from r: either the 32-byte seed,
// or a JSON object with a "private_key" field (the keygen output / secret value).
func readPrivateKey(r io.Reader) (ed25519.PrivateKey, error) {
	raw, err := io.ReadAll(bufio.NewReader(io.LimitReader(r, 64*1024)))
	if err != nil {
		return nil, err
	}
	s := strings.TrimSpace(string(raw))
	if strings.HasPrefix(s, "{") {
		var obj struct {
			PrivateKey string `json:"private_key"`
		}
		if err := json.Unmarshal([]byte(s), &obj); err != nil {
			return nil, fmt.Errorf("parsing private key JSON: %w", err)
		}
		s = obj.PrivateKey
	}
	b, err := base64.StdEncoding.DecodeString(s)
	if err != nil {
		return nil, fmt.Errorf("decoding private key: %w", err)
	}
	switch len(b) {
	case ed25519.SeedSize:
		return ed25519.NewKeyFromSeed(b), nil
	case ed25519.PrivateKeySize:
		return ed25519.PrivateKey(b), nil
	default:
		return nil, fmt.Errorf("private key must be a %d-byte seed, got %d bytes", ed25519.SeedSize, len(b))
	}
}
