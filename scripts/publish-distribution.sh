#!/bin/bash
# Publish opencode-auth distribution package to S3
# Usage: ./publish-distribution.sh [--profile PROFILE] [--version VERSION]

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
ASSETS_DIR="$PROJECT_ROOT/services/distribution/assets"
PROFILE="${AWS_PROFILE:-opencode}"
REGION="${AWS_REGION:-us-east-1}"
ENVIRONMENT="${ENVIRONMENT:-dev}"
VERSION="${VERSION:-dev}"
MINIMUM_VERSION=""
CONFIG_VERSION=""
CRITICAL="false"
MESSAGE=""
# Secrets Manager secret holding the Ed25519 update-signing key (see usage)
SIGNING_SECRET_ID="${SIGNING_SECRET_ID:-}"
ALLOW_UNSIGNED="false"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

print_error() { echo -e "${RED}Error: $1${NC}" >&2; }
print_success() { echo -e "${GREEN}$1${NC}"; }
print_warning() { echo -e "${YELLOW}$1${NC}"; }
print_info() { echo -e "${CYAN}$1${NC}"; }

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Package and upload opencode-auth distribution to S3.

Options:
    --profile PROFILE              AWS profile to use (default: opencode)
    --region REGION                AWS region (default: us-east-1)
    --environment ENV              Environment name (default: dev)
    --version VERSION              Version string (default: dev)
    --minimum-version VERSION      Minimum supported client version (for version enforcement)
    --config-version N             Config patch version number (integer)
    --critical                     Mark this release as critical (security fix)
    --message MESSAGE              Release message shown to users
    --signing-secret-id ID         Secrets Manager secret with the update-signing key
                                   (default: opencode/<environment>/update-signing-key)
    --allow-unsigned               Publish without a signing key. Binaries built this way
                                   refuse to self-update; users reinstall manually.
    --help                         Show this help message

Update signing:
    opencode-auth verifies an Ed25519 signature on the installer zip before it
    runs install.sh. Create the signing key once per environment:

        go -C auth/opencode-auth run ./cmd/sign-update keygen | \\
          aws secretsmanager create-secret --name opencode/<environment>/update-signing-key \\
            --description "opencode-auth update signing key" --secret-string file:///dev/stdin

    The public key is derived from the secret and compiled into the binaries,
    so rotating the secret requires users to reinstall once.

Examples:
    $(basename "$0") --profile opencode
    $(basename "$0") --profile opencode --version 1.0.0
    $(basename "$0") --version 1.1.0 --minimum-version 1.0.0 --critical --message "Security fix"
EOF
    exit 0
}

# Parse arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        --profile)
            PROFILE="$2"
            shift 2
            ;;
        --region)
            REGION="$2"
            shift 2
            ;;
        --environment)
            ENVIRONMENT="$2"
            shift 2
            ;;
        --version)
            VERSION="$2"
            shift 2
            ;;
        --minimum-version)
            MINIMUM_VERSION="$2"
            shift 2
            ;;
        --config-version)
            CONFIG_VERSION="$2"
            shift 2
            ;;
        --critical)
            CRITICAL="true"
            shift
            ;;
        --signing-secret-id)
            SIGNING_SECRET_ID="$2"
            shift 2
            ;;
        --allow-unsigned)
            ALLOW_UNSIGNED="true"
            shift
            ;;
        --message)
            MESSAGE="$2"
            shift 2
            ;;
        --help)
            usage
            ;;
        *)
            print_error "Unknown option: $1"
            echo "Use --help for usage information"
            exit 1
            ;;
    esac
done

# Check dependencies
check_dependencies() {
    local missing=()

    if ! command -v zip &> /dev/null; then
        missing+=("zip")
    fi

    if ! command -v aws &> /dev/null; then
        missing+=("aws-cli")
    fi

    if ! command -v go &> /dev/null; then
        missing+=("go")
    fi

    if [[ ${#missing[@]} -gt 0 ]]; then
        print_error "Missing required dependencies: ${missing[*]}"
        echo "Please install them and try again."
        exit 1
    fi
}

# Build opencode-auth binaries for all platforms
build_binaries() {
    print_info "Building opencode-auth binaries..."

    local go_dir="$PROJECT_ROOT/auth/opencode-auth"
    local ldflags="-s -w -X main.version=${VERSION} -X main.updatePublicKey=${UPDATE_PUBLIC_KEY}"

    local targets=(
        "darwin:amd64"
        "darwin:arm64"
        "linux:amd64"
        "windows:amd64"
    )

    for target in "${targets[@]}"; do
        local os_name="${target%%:*}"
        local arch="${target##*:}"
        local output="$ASSETS_DIR/opencode-auth-${os_name}-${arch}"
        [[ "$os_name" == "windows" ]] && output="${output}.exe"

        echo "  Building ${os_name}/${arch}..."
        (cd "$go_dir" && GOOS="$os_name" GOARCH="$arch" go build -ldflags "$ldflags" -o "$output" .)
    done

    # Generate checksums
    echo "  Generating checksums..."
    for binary in "$ASSETS_DIR"/opencode-auth-*; do
        [[ "$binary" == *.sha256 ]] && continue
        [[ ! -f "$binary" ]] && continue
        shasum -a 256 "$binary" | awk '{print $1}' > "${binary}.sha256"
    done

    print_success "Binaries built successfully"
}

echo ""
print_info "╔══════════════════════════════════════════════════════════════╗"
print_info "║          OpenCode Distribution Package Publisher             ║"
print_info "╚══════════════════════════════════════════════════════════════╝"
echo ""

check_dependencies

echo "Configuration:"
echo "  Profile: $PROFILE"
echo "  Region:  $REGION"
echo "  Version: $VERSION"
echo ""

# Load the update-signing key. The public key is derived from it so the
# binaries and the signature can never disagree.
SIGNING_SECRET_ID="${SIGNING_SECRET_ID:-opencode/${ENVIRONMENT}/update-signing-key}"
SIGNING_KEY=""
UPDATE_PUBLIC_KEY=""
print_info "Loading update-signing key from Secrets Manager ($SIGNING_SECRET_ID)..."
if SIGNING_KEY=$(aws secretsmanager get-secret-value \
        --secret-id "$SIGNING_SECRET_ID" \
        --profile "$PROFILE" \
        --region "$REGION" \
        --query SecretString --output text 2>/dev/null) && [[ -n "$SIGNING_KEY" ]]; then
    UPDATE_PUBLIC_KEY=$(printf '%s' "$SIGNING_KEY" | go -C "$PROJECT_ROOT/auth/opencode-auth" run ./cmd/sign-update pubkey)
    echo "  Update public key: $UPDATE_PUBLIC_KEY"
elif [[ "$ALLOW_UNSIGNED" == "true" ]]; then
    SIGNING_KEY=""
    print_warning "  No signing key; publishing UNSIGNED. These binaries will refuse to self-update."
else
    print_error "Could not read signing secret $SIGNING_SECRET_ID."
    echo "Create it once (see --help, 'Update signing'), or pass --allow-unsigned."
    exit 1
fi
echo ""

# Step 0: Build binaries from source
build_binaries
echo ""

# Get S3 bucket name from CloudFormation
print_info "Fetching S3 bucket from CloudFormation..."
BUCKET=$(aws cloudformation describe-stacks \
    --stack-name "OpenCodeDistribution-${ENVIRONMENT}" \
    --region "$REGION" \
    --profile "$PROFILE" \
    --query 'Stacks[0].Outputs[?OutputKey==`AssetsBucketName`].OutputValue' \
    --output text 2>/dev/null)

if [[ -z "$BUCKET" ]] || [[ "$BUCKET" == "None" ]]; then
    print_error "Could not find distribution bucket."
    echo "Is OpenCodeDistribution-${ENVIRONMENT} deployed?"
    exit 1
fi
echo "  Bucket: $BUCKET"

# Get CLI Client ID from Auth stack
CLI_CLIENT_ID=$(aws cloudformation describe-stacks \
    --stack-name "OpenCodeAuth-${ENVIRONMENT}" \
    --region "$REGION" \
    --profile "$PROFILE" \
    --query 'Stacks[0].Outputs[?OutputKey==`CliClientId`].OutputValue' \
    --output text 2>/dev/null || echo "")

# Get OIDC Issuer from Auth stack
OIDC_ISSUER=$(aws cloudformation describe-stacks \
    --stack-name "OpenCodeAuth-${ENVIRONMENT}" \
    --region "$REGION" \
    --profile "$PROFILE" \
    --query 'Stacks[0].Outputs[?OutputKey==`OidcIssuer`].OutputValue' \
    --output text 2>/dev/null || echo "")

# Get API domain from API stack
API_DOMAIN=$(aws cloudformation describe-stacks \
    --stack-name "OpenCodeApi-${ENVIRONMENT}" \
    --region "$REGION" \
    --profile "$PROFILE" \
    --query 'Stacks[0].Outputs[?OutputKey==`ApiDomainName`].OutputValue' \
    --output text 2>/dev/null || echo "")

# Get distribution web domain from Distribution stack
WEB_DOMAIN=$(aws cloudformation describe-stacks \
    --stack-name "OpenCodeDistribution-${ENVIRONMENT}" \
    --region "$REGION" \
    --profile "$PROFILE" \
    --query 'Stacks[0].Outputs[?OutputKey==`WebDomainName`].OutputValue' \
    --output text 2>/dev/null || echo "")

# Get share domain from Share stack (optional -- only exists if share feature is deployed)
SHARE_DOMAIN=$(aws cloudformation describe-stacks \
    --stack-name "OpenCodeShare-${ENVIRONMENT}" \
    --region "$REGION" \
    --profile "$PROFILE" \
    --query 'Stacks[0].Outputs[?OutputKey==`ShareDomain`].OutputValue' \
    --output text 2>/dev/null || echo "")

if [[ -n "$CLI_CLIENT_ID" ]] && [[ "$CLI_CLIENT_ID" != "None" ]]; then
    echo "  CLI Client ID: $CLI_CLIENT_ID"
fi
if [[ -n "$API_DOMAIN" ]] && [[ "$API_DOMAIN" != "None" ]]; then
    echo "  API Domain: $API_DOMAIN"
fi
if [[ -n "$OIDC_ISSUER" ]] && [[ "$OIDC_ISSUER" != "None" ]]; then
    echo "  OIDC Issuer: $OIDC_ISSUER"
fi
if [[ -n "$WEB_DOMAIN" ]] && [[ "$WEB_DOMAIN" != "None" ]]; then
    echo "  Web Domain: $WEB_DOMAIN"
fi
if [[ -n "$SHARE_DOMAIN" ]] && [[ "$SHARE_DOMAIN" != "None" ]]; then
    echo "  Share Domain: $SHARE_DOMAIN"
fi
echo ""

# Step 1: Create zip package
print_info "Step 1: Creating distribution package..."

PACKAGE_DIR=$(mktemp -d)
ZIP_NAME="opencode-installer.zip"
ZIP_PATH="$ASSETS_DIR/$ZIP_NAME"

# Copy binaries
echo "  Copying binaries..."
for binary in "$ASSETS_DIR"/opencode-auth-*; do
    # Skip checksum files
    [[ "$binary" == *.sha256 ]] && continue
    [[ -f "$binary" ]] && cp "$binary" "$PACKAGE_DIR/"
done

# Copy install.sh
echo "  Copying install.sh..."
cp "$ASSETS_DIR/install.sh" "$PACKAGE_DIR/"

# Copy config files and inject values
echo "  Copying config files..."
if [[ -n "$CLI_CLIENT_ID" ]] && [[ "$CLI_CLIENT_ID" != "None" ]] && [[ -n "$API_DOMAIN" ]] && [[ "$API_DOMAIN" != "None" ]]; then
    echo "  Injecting CLI Client ID, API Domain, and OIDC Issuer"
    # Determine share domain value for template (empty string if share not deployed)
    SHARE_DOMAIN_VALUE=""
    if [[ -n "$SHARE_DOMAIN" ]] && [[ "$SHARE_DOMAIN" != "None" ]]; then
        SHARE_DOMAIN_VALUE="$SHARE_DOMAIN"
    fi
    sed -e "s|{{CLIENT_ID}}|$CLI_CLIENT_ID|g" \
        -e "s|{{API_DOMAIN}}|$API_DOMAIN|g" \
        -e "s|{{ISSUER}}|$OIDC_ISSUER|g" \
        -e "s|{{WEB_DOMAIN}}|$WEB_DOMAIN|g" \
        -e "s|{{SHARE_DOMAIN}}|$SHARE_DOMAIN_VALUE|g" \
        "$ASSETS_DIR/opencode-config.json" > "$PACKAGE_DIR/opencode-config.json"
else
    print_warning "Could not fetch values from CloudFormation, using template config"
    cp "$ASSETS_DIR/opencode-config.json" "$PACKAGE_DIR/"
fi

cp "$ASSETS_DIR/opencode.json" "$PACKAGE_DIR/"

# If share feature is deployed, inject enterprise.url and share settings into
# the distributed opencode.json so fresh installs get share support out of the box.
if [[ -n "$SHARE_DOMAIN" ]] && [[ "$SHARE_DOMAIN" != "None" ]]; then
    echo "  Injecting share settings into opencode.json"
    python3 -c "
import json
with open('$PACKAGE_DIR/opencode.json') as f:
    oc = json.load(f)
oc['enterprise'] = {'url': 'http://localhost:18080'}
oc['share'] = 'manual'
with open('$PACKAGE_DIR/opencode.json', 'w') as f:
    json.dump(oc, f, indent=2)
    f.write('\n')
"
fi

# Create zip
echo "  Creating zip..."
rm -f "$ZIP_PATH"
(cd "$PACKAGE_DIR" && zip -r "$ZIP_PATH" .)

# Cleanup temp dir
rm -rf "$PACKAGE_DIR"

# Show package contents
echo ""
echo "  Package contents:"
unzip -l "$ZIP_PATH" | tail -n +4 | sed '$d' | sed '$d' | while read -r line; do
    echo "    $line"
done

ZIP_SIZE=$(du -h "$ZIP_PATH" | cut -f1)
echo ""
echo "  Created: $ZIP_PATH ($ZIP_SIZE)"
echo ""

# Sign the installer zip (detached Ed25519 signature, base64)
SIG_PATH="${ZIP_PATH}.sig"
rm -f "$SIG_PATH"
if [[ -n "$SIGNING_KEY" ]]; then
    echo "  Signing $ZIP_NAME..."
    printf '%s' "$SIGNING_KEY" | go -C "$PROJECT_ROOT/auth/opencode-auth" run ./cmd/sign-update sign "$ZIP_PATH" > "$SIG_PATH"
    go -C "$PROJECT_ROOT/auth/opencode-auth" run ./cmd/sign-update verify "$UPDATE_PUBLIC_KEY" "$ZIP_PATH" "$SIG_PATH" >/dev/null
    print_success "  Signature verified"
fi
unset SIGNING_KEY

# Step 2: Upload to S3
print_info "Step 2: Uploading to S3..."

# The zip and its signature are two S3 objects, so a client downloading
# mid-publish can see a mismatched pair and reject the update. That fails safe;
# the next update check succeeds.
if [[ -f "$SIG_PATH" ]]; then
    echo "  Uploading ${ZIP_NAME}.sig..."
    aws s3 cp "$SIG_PATH" "s3://$BUCKET/downloads/${ZIP_NAME}.sig" \
        --profile "$PROFILE" \
        --region "$REGION" \
        --content-type "text/plain"
fi

# Create downloads prefix if needed
echo "  Uploading $ZIP_NAME..."
aws s3 cp "$ZIP_PATH" "s3://$BUCKET/downloads/$ZIP_NAME" \
    --profile "$PROFILE" \
    --region "$REGION" \
    --content-type "application/zip"

# Upload individual binaries (for direct download from landing page)
echo "  Uploading individual binaries..."
for binary in "$ASSETS_DIR"/opencode-auth-*; do
    # Skip checksum files
    [[ "$binary" == *.sha256 ]] && continue
    [[ ! -f "$binary" ]] && continue

    filename=$(basename "$binary")
    echo "    $filename"
    aws s3 cp "$binary" "s3://$BUCKET/downloads/$filename" \
        --profile "$PROFILE" \
        --region "$REGION" \
        --content-type "application/octet-stream"
done

# Step 3: Generate and upload config-patch.json from opencode.json
print_info "Step 3: Generating config-patch.json from opencode.json..."

# Determine config_version: use --config-version if set, otherwise read from
# existing config-patch.json on S3 and auto-increment
EXISTING_PATCH=$(aws s3 cp "s3://$BUCKET/downloads/config-patch.json" - \
    --profile "$PROFILE" \
    --region "$REGION" 2>/dev/null || echo "")

if [[ -z "$CONFIG_VERSION" ]]; then
    if [[ -n "$EXISTING_PATCH" ]]; then
        PREV_CONFIG_VERSION=$(echo "$EXISTING_PATCH" | python3 -c "import sys,json; print(json.load(sys.stdin).get('config_version',0))" 2>/dev/null || echo "0")
    else
        PREV_CONFIG_VERSION="0"
    fi
    CONFIG_VERSION=$((PREV_CONFIG_VERSION + 1))
    echo "  Auto-incremented config_version: $PREV_CONFIG_VERSION -> $CONFIG_VERSION"
fi

# Build config-patch.json from opencode.json (models, provider npm/options,
# share settings, and config.json connection params). Logic and tests live in
# scripts/build_config_patch.py / scripts/test_build_config_patch.py.
CONFIG_PATCH_JSON=$(python3 "$SCRIPT_DIR/build_config_patch.py" \
    --opencode-json "$ASSETS_DIR/opencode.json" \
    --config-version "$CONFIG_VERSION" \
    --share-domain "$SHARE_DOMAIN" \
    --cli-client-id "$CLI_CLIENT_ID" \
    --api-domain "$API_DOMAIN" \
    --oidc-issuer "$OIDC_ISSUER" \
    --web-domain "$WEB_DOMAIN")

echo "$CONFIG_PATCH_JSON" | aws s3 cp - "s3://$BUCKET/downloads/config-patch.json" \
    --profile "$PROFILE" \
    --region "$REGION" \
    --content-type "application/json"

MODEL_COUNT=$(echo "$CONFIG_PATCH_JSON" | python3 -c "import sys,json; p=json.load(sys.stdin); print(len([k for k in p['patches']['opencode.json']['set_deep'] if k.startswith('provider.') and '.models.' in k]))" 2>/dev/null || echo "?")
echo "  config-patch.json uploaded (config_version: $CONFIG_VERSION, models: $MODEL_COUNT)"
echo ""

# Step 4: Generate and upload version.json manifest
print_info "Step 4: Publishing version manifest..."

if [[ "$VERSION" != "dev" ]]; then
    # Determine minimum version: use --minimum-version if set, otherwise try to read
    # the current minimum from existing version.json on S3
    if [[ -z "$MINIMUM_VERSION" ]]; then
        EXISTING_MANIFEST=$(aws s3 cp "s3://$BUCKET/downloads/version.json" - \
            --profile "$PROFILE" \
            --region "$REGION" 2>/dev/null || echo "")
        if [[ -n "$EXISTING_MANIFEST" ]]; then
            MINIMUM_VERSION=$(echo "$EXISTING_MANIFEST" | python3 -c "import sys,json; print(json.load(sys.stdin).get('minimum',''))" 2>/dev/null || echo "")
        fi
        if [[ -z "$MINIMUM_VERSION" ]]; then
            MINIMUM_VERSION="$VERSION"
        fi
    fi

    # CONFIG_VERSION is already determined in Step 3 (config-patch generation)

    RELEASE_DATE=$(date -u +%Y-%m-%d)

    # Derive download URL from distribution web domain
    DOWNLOAD_URL=""
    if [[ -n "$WEB_DOMAIN" ]] && [[ "$WEB_DOMAIN" != "None" ]]; then
        DOWNLOAD_URL="https://${WEB_DOMAIN}"
    fi

    # Generate version.json
    VERSION_JSON=$(python3 -c "
import json
manifest = {
    'latest': '${VERSION}',
    'minimum': '${MINIMUM_VERSION}',
    'config_version': int('${CONFIG_VERSION}'),
    'released': '${RELEASE_DATE}',
    'download_url': '${DOWNLOAD_URL}',
    'changelog_url': '',
    'critical': $( [ "${CRITICAL}" = "true" ] && echo "True" || echo "False" ),
    'message': '${MESSAGE}'
}
print(json.dumps(manifest, indent=2))
")

    echo "$VERSION_JSON" | aws s3 cp - "s3://$BUCKET/downloads/version.json" \
        --profile "$PROFILE" \
        --region "$REGION" \
        --content-type "application/json" \
        --cache-control "max-age=300"

    echo "  Version manifest uploaded:"
    echo "    latest:         $VERSION"
    echo "    minimum:        $MINIMUM_VERSION"
    echo "    config_version: $CONFIG_VERSION"
    echo "    critical:       $CRITICAL"
    if [[ -n "$MESSAGE" ]]; then
        echo "    message:        $MESSAGE"
    fi
else
    # Even for dev, update config_version in existing version.json so config patches get picked up
    EXISTING_MANIFEST=$(aws s3 cp "s3://$BUCKET/downloads/version.json" - \
        --profile "$PROFILE" \
        --region "$REGION" 2>/dev/null || echo "")
    if [[ -n "$EXISTING_MANIFEST" ]]; then
        UPDATED_MANIFEST=$(echo "$EXISTING_MANIFEST" | python3 -c "
import sys, json
m = json.load(sys.stdin)
m['config_version'] = int('$CONFIG_VERSION')
print(json.dumps(m, indent=2))
")
        echo "$UPDATED_MANIFEST" | aws s3 cp - "s3://$BUCKET/downloads/version.json" \
            --profile "$PROFILE" \
            --region "$REGION" \
            --content-type "application/json" \
            --cache-control "max-age=300"
        echo "  Updated config_version in version.json to $CONFIG_VERSION (version remains unchanged)"
    else
        print_warning "  Skipping version.json update (no existing manifest found)"
    fi
fi

echo ""
print_success "═══════════════════════════════════════════════════════════════"
print_success "                    Publication Complete!                       "
print_success "═══════════════════════════════════════════════════════════════"
echo ""
if [[ -n "$WEB_DOMAIN" ]] && [[ "$WEB_DOMAIN" != "None" ]]; then
    echo "Downloads available at:"
    echo "  https://${WEB_DOMAIN}"
fi
echo ""
echo "Quick start:"
echo "  1. Download and extract the installer zip"
echo "  2. Run: ./install.sh (Mac/Linux)"
echo "  3. Restart your shell"
echo "  4. Run: oc"
echo ""
