# 07 — Deploy Your Own

> Step-by-step: bring up your own DescribeAT backend.

---

## Before you start

This guide assumes:

- You have a cloud account (AWS recommended, but the architecture works on any cloud)
- You're comfortable with the basics of deploying serverless/containerised services
- You have a domain name you control
- You have chosen your fingerprinting engine (see [`04-t2s-sync-engine.md`](04-t2s-sync-engine.md))

**Total time:** 2-4 days for a basic deployment, 1-2 weeks for a production-ready one.

**Total cost:** ~$50-150/month for a small deployment. See [`08-cost-estimates.md`](08-cost-estimates.md).

---

## The 8-step deployment

### Step 1: Domain and DNS

You need a domain for the listeners to access the PWA. You also need subdomains for the various services.

**Subdomains you'll need:**

| Subdomain | Purpose | Points to |
|-----------|---------|-----------|
| `app.{your-domain}` | The PWA itself | CDN |
| `api.{your-domain}` | The data layer (GraphQL) | CDN → data layer origin |
| `t2s.{your-domain}` | The fingerprinting engine | CDN → matcher origin |
| `media.{your-domain}` | AD track audio, posters | CDN → public bucket |
| `auth.{your-domain}` | OAuth hosted UI | Auth provider |
| `admin.{your-domain}` | The admin portal | CDN |

**DNS configuration:** Add the subdomains as CNAMEs to the CDN, or as A records to the CDN's anycast IPs.

**TLS certificates:** Most CDNs (CloudFront, Cloudflare) issue free TLS certificates. For custom origins, use ACM or Let's Encrypt.

---

### Step 2: Auth provider

Set up the two pools as described in [`02-auth.md`](02-auth.md).

**For AWS Cognito:**

```bash
# Create the app pool
aws cognito-idp create-user-pool \
  --pool-name "describeat-app-pool" \
  --auto-verified-attributes email \
  --username-attributes email

# Create the admin pool (with domain allowlist)
aws cognito-idp create-user-pool \
  --pool-name "describeat-admin-pool" \
  --auto-verified-attributes email \
  --username-attributes email \
  --lambda-config "PreSignUp=arn:aws:lambda:REGION:ACCOUNT:function:domain-allowlist"

# Create an OAuth client for the app pool
aws cognito-idp create-user-pool-client \
  --user-pool-id "APP_POOL_ID" \
  --client-name "describeat-app-web" \
  --generate-secret \
  --allowed-o-auth-flows "code" \
  --allowed-o-auth-scopes "openid email profile" \
  --callback-urls "https://app.{your-domain}/auth/callback"

# Create an OAuth client for the admin pool
aws cognito-idp create-user-pool-client \
  --user-pool-id "ADMIN_POOL_ID" \
  --client-name "describeat-admin-web" \
  --generate-secret \
  --allowed-o-auth-flows "code" \
  --allowed-o-auth-scopes "openid email profile" \
  --callback-urls "https://admin.{your-domain}/auth/callback"
```

The `domain-allowlist` Lambda:

```javascript
exports.handler = async (event) => {
  const email = event.request.userAttributes.email;
  const allowedDomains = ['your-org.com', 'partners.org'];  // ← YOUR DOMAINS
  const domain = email.split('@')[1];
  if (!allowedDomains.includes(domain)) {
    throw new Error('Sign-up is not allowed for this email domain.');
  }
  return event;
};
```

**For non-AWS providers (Auth0, Keycloak, Clerk):** Follow their respective documentation for the equivalent setup. The two-pool model is the same regardless of provider.

---

### Step 3: Storage

Create the two buckets.

```bash
# Public bucket
aws s3api create-bucket \
  --bucket "{your-name}-describeat-public" \
  --region "us-east-1"  # or your preferred region

# Block all public access; the CDN will use OAC (Origin Access Control)
aws s3api put-public-access-block \
  --bucket "{your-name}-describeat-public" \
  --public-access-block-configuration \
    "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"

# Private bucket
aws s3api create-bucket \
  --bucket "{your-name}-describeat-private" \
  --region "us-east-1"

# Private bucket: no public access, signed URLs only
aws s3api put-public-access-block \
  --bucket "{your-name}-describeat-private" \
  --public-access-block-configuration \
    "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
```

Set up lifecycle policies to delete the admin upload staging after 24 hours.

---

### Step 4: Data layer

You have three main options:

#### Option A: AWS AppSync + DynamoDB (managed, AWS-only)

Pros: Easiest on AWS. Cons: Vendor lock-in.

```bash
# Define the GraphQL schema (use the schema from this repo's docs/03-data-model.md)
# Use AWS AppSync to deploy the API
# Use DynamoDB tables for each entity
# Use IAM auth or Cognito user pool auth
```

#### Option B: Hasura + Postgres (open-source, portable)

Pros: Open-source, portable to any cloud. Cons: More setup.

```bash
# Deploy Hasura (Docker container or Hasura Cloud)
# Create Postgres database
# Connect Hasura to Postgres
# Define tables matching the schema in this repo
# Set up permissions (per-user vs admin)
# Expose GraphQL endpoint
```

#### Option C: Custom GraphQL server (most flexible)

Pros: Total control. Cons: Most work.

Use Apollo Server, GraphQL Yoga, or similar. Implement the resolvers, auth, and authorization yourself.

**For most self-hosters:** **Option B (Hasura + Postgres)** is the best balance. You get a real GraphQL API without vendor lock-in, and the migration path to a custom solution is straightforward.

---

### Step 5: Fingerprinting engine

#### Matcher (always-on)

**The matcher in this repository:**

```bash
docker build -f services/match-service/Dockerfile -t describeat-match .
docker run --rm -p 5000:5000 \
  -v /srv/catalogue:/data:ro \
  -e DESCRIBEAT_MATCH_MODEL=/data/model.pt \
  -e DESCRIBEAT_MATCH_INDEX=/data/index.pt \
  -e DESCRIBEAT_MATCH_CATALOGUE=/data/catalogue.json \
  describeat-match
```

The image holds the code, not the catalogue. The model, the index and
the catalogue file are mounted, because they are deployment artifacts
and they change whenever the catalogue grows. Baking them in would
mean a new image for every new title.

#### Where the three artifacts come from

The matcher needs three files, and the services in this repository
produce all three. A self-hoster who has a catalogue of reference audio
goes from one to the other in three commands.

**1. The checkpoint** — the trained encoder, from the training service:

```bash
describeat-match-train train \
  --catalogue /srv/reference \
  --out /srv/catalogue/model.pt
```

**2. The index** — the catalogue, searchable:

```bash
describeat-match-train index \
  --catalogue /srv/reference \
  --model /srv/catalogue/model.pt \
  --out /srv/catalogue/index.pt
```

**3. The catalogue file** — the title ids, from the fingerprinter. It is
written as titles are added, and each title needs the app's own UUID:

```bash
describeat-match-fingerprint add \
  --title-id the-kitchen \
  --reference /srv/reference/the-kitchen.wav \
  --model /srv/catalogue/model.pt \
  --index /srv/catalogue/index.pt \
  --catalogue /srv/catalogue/catalogue.json \
  --title-uuid 2b237778-288a-4b05-b075-798804d26537 \
  --song-id 42 \
  --title-name "The Kitchen"
```

Then mount that directory and point the service at the three files.

**The catalogue file is not optional in practice.** The index answers
with a title id, and the app looks the title up by its own UUID. An
index without a catalogue file behind it produces answers the app
cannot resolve — the sync lands nowhere. The service says so in
`/health` rather than failing quietly, but the fix is the file.

**Where the artifacts live is the deployment's business.** The three
files are large and they change, so they belong somewhere that a
deployment can mount them from and update without rebuilding the image.
There are two ways, and both are supported.

**A shared volume.** The fingerprinter writes to a directory the
matcher instances mount, and everything is already in place: the
matcher reloads the index when the file changes, so adding a title
does not mean restarting anything. This is the simplest option and it
needs nothing else.

**An object store.** The three files are published to a bucket and the
deployment fetches them from there. This is the option for a platform
with no shared volume — Fargate, Cloud Run, or Kubernetes without a
volume claim — where a file written by one container is not visible to
another.

The [`match-artifacts`](../services/match-artifacts) tool does the
publishing and the fetching:

```bash
# Publish, from the machine that has the artefacts.
describeat-match-artifacts publish \
  --model /srv/catalogue/model.pt \
  --index /srv/catalogue/index.pt \
  --catalogue /srv/catalogue/catalogue.json \
  --bucket my-describeat-catalogue

# Fetch, into the directory the matcher mounts.
describeat-match-artifacts fetch \
  --destination /data \
  --bucket my-describeat-catalogue
```

**The three are published as a set, not as three files.** An index
that is newer than the catalogue file describes titles the app cannot
resolve, so a deployment that fetched the two at different moments
would be broken in a way nothing reports. A manifest names the set and
is written last, so a fetcher that reads it always gets a matched set.

To pick up a new title without restarting the instances, run the
fetcher continuously instead of once:

```bash
describeat-match-artifacts watch \
  --destination /data \
  --bucket my-describeat-catalogue
```

It reads the manifest on each pass, which is one small request, and
only downloads the artefacts when the version has changed. The matcher
reloads the index when the file changes, so the new title reaches the
running instances on its own.

The bucket needs `s3:PutObject` to publish and `s3:GetObject` to
fetch. The tool needs `boto3`, which is an extra:

```bash
pip install "describeat-match-artifacts[aws]"
```

**The health check** is `GET /health`. It answers 200 when the service
can do its job and 503 when it cannot, and it says why in the body:

```json
{"status": "FAILED", "titles": 0, "problems": ["The catalogue index holds no titles."]}
```

Point the load balancer at that path rather than at `/`. A service
that is running with an empty index is alive and useless, and a health
check that says "fine" for it sends real listener requests into it.

**Memory** is dominated by the index, which the service holds in
memory: 484,781 patches for 173 titles. Budget for roughly a hundred
megabytes per hundred titles, and measure against your own catalogue
before sizing the instance.

**Deployment:** Run 2-4 instances behind a load balancer, each holding
the same index in memory. The index is loaded at startup, and the
service reloads it when the file changes, so adding a title does not
mean restarting the instances.

The reload watches the index and the catalogue for a change in their
size or modification time, and reads the new one only when there is
one. A reload that fails leaves the service with the index it already
had, rather than with none.

For the reload to work, the instances have to see the same file that
the fingerprinter writes — so it must be a shared volume, or a bucket
the service watches, rather than a file inside one container. With a
shared volume that is automatic. With a bucket, the `match-artifacts`
fetcher keeps the mounted directory current, and the matcher picks the
change up from there.

#### Fingerprinter (on-demand)

Same image as the matcher, but with a different entry point — the
fingerprinter is a command, not a server:

```bash
docker run --rm -v /srv/catalogue:/data \
  describeat-match \
  describeat-match-fingerprint add \
    --title-id oppenheimer \
    --reference /data/reference/oppenheimer.wav \
    --model /data/model.pt \
    --index /data/index.pt \
    --catalogue /data/catalogue.json \
    --title-uuid 2b237778-288a-4b05-b075-798804d26537 \
    --song-id 42
```

The fingerprinter writes the index atomically, so a matcher reading it
while it is written sees either the old index or the new one.

#### MCP server (for other agents)

Same image as the matcher, with a different entry point. Where the
matcher serves the app over HTTP, this serves an agent over MCP — the
same catalogue and the same matcher, so both give the same answer to
the same question.

```bash
docker run --rm -v /srv/catalogue:/data -p 8000:8000 \
  describeat-match \
  describeat-match-mcp \
    --transport streamable-http --port 8000 --stateless
```

The server listens on every interface by default. A server in a
container that listens only on its own loopback address cannot be
reached from outside it, so the `-p` above would forward to nothing.

Use `--stateless` behind a load balancer, where a client's next request
may reach a different instance. For a local agent that launches the
command as a child process, use `--transport stdio` — which is the
default — and give it the same environment variables.

The tool set is three: search the catalogue, match a recording, and
report whether the service can be trusted. The service's own README
explains why there is deliberately no tool for describing what happens
at a moment in a title.

**For AWS Fargate:** Set desired count to 0. Use a Lambda to start a new task when needed; the task scales back to 0 after processing.

**For Kubernetes:** Use a Job or Deployment with HPA. Set min replicas to 0.

**For a simple server:** Run on a small instance. Trigger via cron or webhook. Scale manually if needed.

**For Dejavu-based or a commercial library:** Follow that engine's own deployment guide. The pattern is the same — a stateless HTTP service that takes audio in and returns a match out.

---

### Step 6: CDN

Set up the CDN with the routing rules from [`05-storage-cdn.md`](05-storage-cdn.md).

**For AWS CloudFront:**

```yaml
# cloudfront-config.yaml
DistributionConfig:
  Origins:
    - Id: public-bucket
      DomainName: "{your-name}-describeat-public.s3.amazonaws.com"
      S3OriginConfig:
        OriginAccessIdentity: "origin-access-identity/cloudfront/OAI_ID"
    - Id: data-layer
      DomainName: "api.{your-domain}"
      CustomOriginConfig:
        HTTPPort: 443
        OriginProtocolPolicy: https-only
    - Id: matcher
      DomainName: "t2s.{your-domain}"
      CustomOriginConfig:
        HTTPPort: 443
        OriginProtocolPolicy: https-only

  DefaultCacheBehavior:
    TargetOriginId: public-bucket
    ViewerProtocolPolicy: redirect-to-https
    AllowedMethods: [GET, HEAD, OPTIONS]
    CachedMethods: [GET, HEAD]
    TTL: 300

  CacheBehaviors:
    - PathPattern: "/t2s/*"
      TargetOriginId: matcher
      ViewerProtocolPolicy: redirect-to-https
      AllowedMethods: [GET, HEAD, OPTIONS, POST]
      CachedMethods: []
      TTL: 0
      Forward: "QueryString"
    - PathPattern: "/api/*"
      TargetOriginId: data-layer
      ViewerProtocolPolicy: redirect-to-https
      AllowedMethods: [GET, HEAD, OPTIONS, POST]
      CachedMethods: []
      TTL: 0
    - PathPattern: "/media/*"
      TargetOriginId: public-bucket
      ViewerProtocolPolicy: redirect-to-https
      AllowedMethods: [GET, HEAD]
      CachedMethods: [GET, HEAD]
      TTL: 2592000  # 30 days

  Aliases:
    - "app.{your-domain}"
    - "api.{your-domain}"
    - "t2s.{your-domain}"
    - "media.{your-domain}"

  ViewerCertificate:
    AcmCertificateArn: "arn:aws:acm:..."
    SslSupportMethod: sni-only
```

---

### Step 7: Point the PWA at your backend

The DescribeAT PWA (in the [`describeat-app`](https://github.com/ShazaCin/describeat-app-public) repository) needs to know your backend endpoints. These are environment variables in the PWA's build:

```bash
# .env.production
VITE_API_ENDPOINT=https://api.{your-domain}/graphql
VITE_T2S_ENDPOINT=https://t2s.{your-domain}/t2s/sync
VITE_MEDIA_CDN_BASE=https://media.{your-domain}
VITE_COGNITO_USER_POOL_ID=us-east-1_XXXXXX
VITE_COGNITO_CLIENT_ID=xxxxxxxxxxxxxxxx
VITE_COGNITO_DOMAIN=auth.{your-domain}
```

Build the PWA and deploy the static assets to your public bucket.

---

### Step 8: Test, test, test

Before going live:

- [ ] **End-to-end sync test:** Record 5 different shows with known titleIds, verify all 5 return matches with confidence > 0.85
- [ ] **iOS push test:** Install the PWA on an iOS device, add to home screen, grant notification permission, send a test notification, verify it arrives
- [ ] **Android push test:** Same on Android
- [ ] **Web push test:** Same on Chrome, Firefox, Edge
- [ ] **Admin flow test:** Sign in as admin, upload a new title, verify the title appears in the app
- [ ] **Fingerprinting pipeline test:** Upload a new AD track, verify it gets fingerprinted and matchable within 5 minutes
- [ ] **Auth boundary test:** Verify a listener cannot read another listener's feedback
- [ ] **Domain allowlist test:** Verify a non-allowlisted email cannot sign up as admin
- [ ] **Load test:** Send 100 concurrent sync requests, verify the matcher returns within 3 seconds for all of them
- [ ] **Failover test:** Take down the matcher, verify the system returns 503 (not 500 or hangs)
- [ ] **Backup test:** Restore a backup to a test environment, verify it works

---

## Going live

When all tests pass:

1. Set the DNS to point to the production CDN
2. Enable monitoring and alerting
3. Document the on-call rotation
4. Publish a status page
5. Announce to your users

---

## After going live

The first week is the hardest. Plan to be available for questions and bug fixes.

- **Day 1-3:** Watch the metrics. Fix any issues that show up in the first 100 users.
- **Day 4-7:** Tune the fingerprinting parameters based on real-world match rates.
- **Week 2+:** Settle into steady-state operations.

---

## What to do if something goes wrong

See [`workflows/incident-response.md`](../workflows/incident-response.md) for the runbook.

---

## Contributing improvements back

If you deploy DescribeAT and find something the docs got wrong, or you build a tool that other deployers would benefit from, please contribute it back. See [`CONTRIBUTING.md`](../../CONTRIBUTING.md).

The strength of an open-source project is the cumulative improvements from the community. Don't keep your improvements to yourself.

---

## Next

- [`08-cost-estimates.md`](08-cost-estimates.md) — what to budget
- [`09-orphaned-resources.md`](09-orphaned-resources.md) — keeping your account tidy
- [`10-adrs.md`](10-adrs.md) — why we made the choices we did
