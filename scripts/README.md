# Deployment Scripts

This directory contains deployment scripts for the OpenCode Stack.

## deploy.sh

Main deployment script that orchestrates the deployment of all stacks in the correct order.

### Usage

```bash
# Deploy all stacks
./scripts/deploy.sh

# Deploy individual stages
./scripts/deploy.sh network       # Network + Certificate
./scripts/deploy.sh auth          # Auth (OIDC config + auto-create ALB secret)
./scripts/deploy.sh api           # API (ECS + JWT ALB)
./scripts/deploy.sh distribution  # Distribution (Landing page + OIDC ALB)

# Deploy share feature (optional)
./scripts/deploy.sh share         # Share feature (S3, DynamoDB, WebSocket, Lambdas)

# Validate without deploying
./scripts/deploy.sh preflight

# Deploy to specific environment
./scripts/deploy.sh -e prod all
ENVIRONMENT=staging ./scripts/deploy.sh

# Deploy with IdP federation (provision inputs into AWS once, then deploy)
./scripts/bootstrap-idp.sh <env> <client-id> <provider-name> <issuer-url> <client-secret>
./scripts/deploy.sh

# Build and push router image only
./scripts/deploy.sh build-image

# Force ECS service redeployment
./scripts/deploy.sh redeploy

# Show deployment information
./scripts/deploy.sh info
```

### Deployment Stages

1. **network** - Network + Certificate
   - NetworkStack: VPC, subnets, NAT Gateway
   - SharedCertificateStack: ACM certificate for all ALBs

2. **auth** - OIDC Authentication
   - AuthStack: Cognito or external OIDC provider
   - Auto-creates ALB client secret in Secrets Manager (Cognito mode)

3. **api** - API Infrastructure
   - ApiStack: Target group, JWT ALB with HTTPS listener, ECS Fargate router service

4. **distribution** - Landing Page + Browser Auth
   - DistributionStack: S3 bucket, Lambda function, OIDC ALB for browser auth

5. **share** *(optional)* - Session Sharing
   - ShareStack: S3 storage, DynamoDB connections table, WebSocket API Gateway, Lambda functions, ALB listener rules
   - Enabled with `-c enableShareFeature=true` or `./scripts/deploy.sh share`

### Environment Variables

- `ENVIRONMENT` - Environment name (default: dev)
- `AWS_REGION` - AWS region (default: us-east-1)
- `AWS_PROFILE` - AWS profile to use
- `CONTAINER_BUILDER` - Container tool to use: `docker` (default) or `finch`

> **IdP federation:** IdP inputs (client ID, provider name, issuer, client secret) are
> no longer passed via `IDP_CLIENT_ID`/`IDP_CLIENT_SECRET` env vars. They are provisioned
> into AWS (SSM Parameter Store + Secrets Manager) via `scripts/bootstrap-idp.sh` and read
> by the AuthStack at deploy time. See `docs/IDP-FEDERATION.md`.

### Prerequisites

- AWS CLI configured with appropriate credentials
- AWS CDK installed (`npm install -g aws-cdk`)
- Docker or Finch (for building router container image)
- Node.js 18+

### AWS Credentials

This project requires AWS credentials with appropriate permissions:

```bash
# Option 1: AWS SSO (recommended)
aws configure sso
aws sso login --profile your-profile
export AWS_PROFILE=your-profile

# Option 2: Environment variables
export AWS_ACCESS_KEY_ID=your_access_key
export AWS_SECRET_ACCESS_KEY=your_secret_key
export AWS_REGION=us-east-1

# Option 3: IAM role (automatic on EC2/ECS/Lambda)
```

### Container Builder

This project uses [Docker](https://docs.docker.com/get-docker/) as the default container builder. [Finch](https://github.com/runfinch/finch) is also supported as an alternative.

**Using Finch instead:**
If you prefer to use Finch, set the environment variable:
```bash
export CONTAINER_BUILDER=finch
./scripts/deploy.sh
```

### What the Script Does

1. Checks prerequisites (AWS CLI, CDK, Docker/Finch)
2. Builds the CDK project
3. Bootstraps CDK if needed
4. Deploys stacks in order:
   - Network: VPC + Certificate
   - Auth: OIDC configuration + auto-creates ALB client secret in Secrets Manager
   - API: ECS Fargate service + JWT ALB
   - Builds and pushes container image (using Docker or Finch)
   - Forces ECS redeployment to pick up new image
   - Distribution: Landing page Lambda + OIDC ALB
5. Prints deployment information

### Error Handling

The script stops on first error (`set -e`). Each phase must complete successfully before the next phase begins.

### Manual Deployment

If you prefer to deploy manually using CDK:

```bash
# Build CDK
npm run build

# Deploy individual stacks in order
cdk deploy OpenCodeNetwork-dev
cdk deploy OpenCodeCertificate-dev
cdk deploy OpenCodeAuth-dev

# Deploy API Stack (includes Target Group, JWT ALB, and ECS Service)
cdk deploy OpenCodeApi-dev

# Build and push router image (see Manual Container Image Build section)

# Deploy Distribution Stack (includes Lambda, S3, and OIDC ALB)
cdk deploy OpenCodeDistribution-dev

# Deploy Share Stack (optional — requires enableShareFeature context flag)
# First build Lambda code:
cd services/share/lambda && npm install && npm run build && npm prune --omit=dev && cd ../../..
cd services/share/websocket && npm install && npm run build && npm prune --omit=dev && cd ../../..
cdk deploy OpenCodeShare-dev -c enableShareFeature=true
```

**Note:** The ApiStack and DistributionStack are consolidated stacks that create multiple resources. Do not attempt to deploy TargetGroup, JwtAlb, Router, or OidcAlb stacks separately - they have been merged into ApiStack and DistributionStack.

### Manual Container Image Build

If you need to build and push the router image manually:

**Using Docker:**
```bash
cd services/router
docker build -t bedrock-router .
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin <account>.dkr.ecr.us-east-1.amazonaws.com
docker tag bedrock-router:latest <ecr-uri>:latest
docker push <ecr-uri>:latest
```

**Using Finch:**
```bash
cd services/router
finch build -t bedrock-router .
aws ecr get-login-password --region us-east-1 | finch login --username AWS --password-stdin <account>.dkr.ecr.us-east-1.amazonaws.com
finch tag bedrock-router:latest <ecr-uri>:latest
finch push <ecr-uri>:latest
```

## bootstrap-idp.sh

Provisions external IdP (OIDC federation) inputs into AWS for an environment. Writes the
non-secret config (client ID, provider name, issuer) to SSM Parameter Store and the client
secret to Secrets Manager. Run once per environment (and again to update values); the
AuthStack reads these at deploy time — no env vars or `-c` flags required. See
`docs/IDP-FEDERATION.md`.

### Usage

```bash
./scripts/bootstrap-idp.sh <env> <client-id> <provider-name> <issuer-url> <client-secret>
```

## publish-distribution.sh

Builds the `opencode-auth` binaries, packages `opencode-installer.zip`, signs it, and uploads the distribution assets, `config-patch.json` and `version.json` to the distribution bucket. `deploy.sh distribution` runs it for you.

```bash
./scripts/publish-distribution.sh --profile <profile> --environment <env> --version X.Y.Z
```

### Update signing

`publish-distribution.sh` signs a small release manifest, `release.json`:

```json
{"version": "1.3.0", "environment": "dev", "zip_sha256": "...", "config_version": 24, "config_patch_sha256": "..."}
```

`opencode-auth` fetches it with its detached signature from `/v1/update/release` and verifies it against the public keys compiled into the binary.
- **Self-update** installs only a release newer than the running binary (so no downgrade or replay), and only a zip whose SHA-256 matches. The zip is verified and extracted from the same in-memory bytes.
- **Config patches** are applied only when their bytes and `config_version` match the manifest. Patches are applied silently and can rewrite `opencode.json` and `config.json`, so this matters as much as the installer.
- **Environment binding.** Binaries are built with `-X main.releaseEnvironment=<env>` and refuse a release signed for another environment, so a dev release can't be replayed in prod even if both share a signing key.
- A missing, malformed or non-matching signature, a hash mismatch, a different environment, or a build with no public keys refuses the update and skips the patch. In the background (`oc` launch) the reason is printed once; `opencode-auth update --config-only` always prints it and exits non-zero.

The private key lives in Secrets Manager (`opencode/<env>/update-signing-key` by default; override with `--signing-secret-id`). Create it once per environment:

```bash
go -C auth/opencode-auth run ./cmd/sign-update keygen | \
  aws secretsmanager create-secret \
    --name opencode/<env>/update-signing-key \
    --description "opencode-auth update signing key" \
    --secret-string file:///dev/stdin
```

The script builds `cmd/sign-update` once and derives the public key from the secret. It checks the full key list (including `--extra-public-keys`) before building anything, then compiles the keys and environment into the binaries. It builds `config-patch.json`, writes, signs and verifies `release.json`, and only then uploads: zip, binaries, config patch, and the manifest last. A signing failure therefore never leaves new artifacts in the bucket. The private key reaches the signer on stdin, never as an argument. If the secret can't be read, the AWS error is shown.

**`VERSION=dev` publishes** (the default, e.g. from `deploy.sh distribution`) leave `release.json`, `opencode-installer.zip`, `config-patch.json` and `version.json` unchanged. Signing a non-comparable version would replace the real manifest and make every client refuse self-update, and a new zip or patch wouldn't match the signed hashes. The individual `opencode-auth-*` binaries on the landing page are still replaced. Clients keep the last signed release (still installable by self-update) and patch. Model and config changes reach them only with a versioned publish (`--version X.Y.Z`).

**First deploy.** `deploy.sh distribution` and `deploy.sh publish` check for the secret and offer to create it. If you decline, they stop before deploying, because the publish step can't run without it.

**Wrong `--environment`.** Existing clients refuse both the update and the config patch from a release signed for another environment, so they stay on what they run. That's intended. The binaries in that release are also built for the wrong environment: anyone who installs them by hand from the landing page gets a client that refuses this environment's releases. To recover, publish again with the correct `--environment` and a **higher** `--version` than the bad one, then ask anyone who installed manually in the meantime to reinstall.

End users need no AWS access: the public keys are in the binary and the router serves the manifest and presigned downloads.

**Key rotation.** Binaries accept any of their compiled-in keys. To rotate without forcing a reinstall:
1. Generate the next key and keep it ready, without switching the secret yet.
2. Publish a release with `--extra-public-keys <next public key>`. Its binaries accept both keys.
3. Once users have updated, put the next key into the secret. Later releases are signed with it.

Binaries that never received the next key need one manual reinstall.

**Unsigned publishing.** Without the secret the script stops. `--allow-unsigned` publishes anyway and deletes any previous `release.json` / `release.json.sig` from the bucket. Those binaries refuse self-update and config patches, and users reinstall from the landing page.

**Upgrading from unsigned releases.** Binaries released before signing don't check signatures. They apply unsigned config patches and update without verification. Ask users to reinstall once from the landing page so they get a binary with the public key.

Restrict `secretsmanager:GetSecretValue` on the secret to the people and roles that publish releases.
