// Command sign-update manages the Ed25519 key that signs opencode-auth
// self-update packages.
//
//	sign-update keygen            print a new key pair as JSON {"private_key","public_key"} (base64)
//	sign-update pubkey            read a private key (base64) on stdin, print its public key
//	sign-update sign <file>       read a private key (base64) on stdin, print a base64 signature of <file>
//	sign-update verify <pub> <file> <sigfile>
//
// The private key is read from stdin so it never appears in argv or the
// process list. publish-distribution.sh pipes it in from Secrets Manager.
package main

import (
	"bufio"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/aws-samples/sample-opencode-with-bedrock/auth/opencode-auth/signing"
)

func main() {
	if err := run(os.Args[1:], os.Stdin, os.Stdout); err != nil {
		fmt.Fprintln(os.Stderr, "sign-update:", err)
		os.Exit(1)
	}
}

func run(args []string, stdin io.Reader, stdout io.Writer) error {
	if len(args) == 0 {
		return fmt.Errorf("usage: sign-update keygen | pubkey | sign <file> | verify <pubkey> <file> <sigfile>")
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
	case "verify":
		if len(args) != 4 {
			return fmt.Errorf("usage: sign-update verify <pubkey> <file> <sigfile>")
		}
		pub, err := signing.ParsePublicKey(args[1])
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
		if err := signing.VerifyFile(pub, args[2], sig); err != nil {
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
