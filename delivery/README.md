# delivery

A [Pulumi Delivery](https://www.pulumi.com/docs/delivery/) pipeline (public preview) that deploys the
app stack in `../deploy` (`pulumi-events-infra`) from Pulumi Cloud instead of a local machine.
It declares one pipeline, no cloud resources of its own.

| Stage | What runs | Gate |
|---|---|---|
| `verify` | `Job`: `uv sync`, ruff check/format check, pytest | none |
| `deploy` | `Stacks`: `pulumi up` on `pulumi-events-infra/dev`, `deploy/` directory | after `verify` succeeds |
| `deploy` | `Job` `smoke`: `python3 delivery/smoke.py` against the stack's `public_url` | after `pulumi up` (reads its outputs) |

Trigger: a push to `main` that changes `src/**`, `tests/**`, `Dockerfile`, `pyproject.toml`, `uv.lock`,
`.python-version`, `README.md`, `deploy/**` or `delivery/**`. Override repo, branch, stack and paths with
`pulumi config set` (see `Pulumi.yaml`) or edit `__main__.py`. For a prod stack, add a `Stage` with
`when=delivery.RuleArgs(kind="manual", ...)`.

## How the image gets built

No Docker daemon is needed on the runner. `deploy/__main__.py` builds the container with EC2 Image Builder:

1. Source files (`src/`, `pyproject.toml`, `uv.lock`, `.python-version`, `README.md`) are zipped into an S3 object.
2. An Image Builder component downloads the zip into a `python:3.12-slim-bookworm` parent image and runs the same
   `uv sync --frozen --no-dev` steps as the root `Dockerfile` (that file stays the reference for local builds;
   keep the component in `deploy/__main__.py` in sync with it).
3. The image is pushed to the ECR repo with tag `latest`. The ECS task definition pins the digest of that build
   (`repo@sha256:...`), never the mutable tag. Component and recipe versions are derived from a hash of the build
   definition, so editing the component gets a new immutable version automatically (`imageRecipeVersion` overrides).
   The build instance is a Graviton `t4g.large`, because the ECS task runs on ARM64. The recipe pins its AMI to
   the arm64 ECS-optimized Amazon Linux 2023 image (`/aws/service/ecs/optimized-ami/amazon-linux-2023/arm64/recommended/image_id`);
   without it Image Builder picks an x86_64 AMI and the launch fails with an architecture mismatch. The AMI ID
   is part of the version hash, so a new AMI release produces a new recipe version.
   The component and recipe set an explicit `name`, which makes the AWS provider delete before replacing. Both set
   `delete_before_replace=False`, so the new version is created first and the image pipeline moves to it before
   the old one is deleted; otherwise AWS refuses the delete with `ResourceDependencyException`.
4. An `aws.imagebuilder.Image` resource carries a `source-hash` tag with `replace_on_changes`. Any change to the
   source hash replaces it, starts a build, and `pulumi up` waits for the build before the ECS task definition
   is updated. An `IMAGE_SOURCE_HASH` env var in the task definition forces a new revision and rollout.
5. `aws.imagebuilder.ImagePipeline` exists for out-of-band rebuilds (base image patches):
   `aws imagebuilder start-image-pipeline-execution --image-pipeline-arn <arn>`, or set
   `pulumi config set imageRebuildSchedule "cron(0 4 ? * mon *)"` in the app stack. A pipeline rebuild
   overwrites `latest` only. Running tasks, restarts and scale-out keep the pinned digest until the next
   `pulumi up` picks up the new digest.

## Smoke test

`smoke.py` runs in the `deploy` stage after `pulumi up`; it gets `ENDPOINT` from the app stack's `public_url`
output, so Delivery starts it only once the update is done. If a check fails, the job, the stage and the run fail.
It checks, in order:

1. `GET /health` returns `{"status": "ok"}`, retried for up to `SMOKE_WAIT` seconds (600) while the new ECS
   task and any CloudFront change roll out. TLS is verified, so a broken custom-domain certificate fails here.
2. `/.well-known/oauth-protected-resource/mcp` advertises `ENDPOINT/mcp`. A wrong `PULUMI_EVENTS_BASE_URL`
   would send OAuth clients (the claude.ai connector) to the wrong host.
3. An unauthenticated `POST /mcp` gets 401 with `resource_metadata` on `ENDPOINT`.
4. With the static token, MCP `initialize` and `tools/list` return exactly the tools declared with `@mcp.tool`
   in `src/pulumi_events/tools` at the deployed commit.

The token is read with `pulumi env open pulumi/marketing/pulumi-events` using the job's pipeline identity, which
already has Environment Open there (Bootstrap step 3), and is never printed. Run it locally with
`ENDPOINT=https://events-mcp.pulumi.com python3 delivery/smoke.py` (uses your own `pulumi login`, or set
`MCP_AUTH_TOKEN`). The script is stdlib only, so the job needs no `uv sync`.

## Bootstrap (one time)

1. Need a Pulumi Cloud org and Pulumi CLI >= 3.277.0. Install the GitHub integration in Pulumi Cloud and grant it
   `pulumi/pulumi-events`.
2. The target stack must already exist (Delivery does not create stacks):
   `cd deploy && pulumi stack init <org>/dev` (if not done), with its ESC imports in `Pulumi.dev.yaml`.
3. Make sure the ESC environment `marketing/aws-auth` yields AWS credentials for a role that can also manage
   Image Builder, S3, IAM, EC2 and ECR. Delivery runs stack updates as the pipeline's service principal
   (generated, named `Delivery pulumi-events-delivery dev`, or set `service_principal` on `delivery.Pipeline`).
   In Pulumi Cloud, Access Management, give that service principal:
   - **Environment Open** on `marketing/aws-auth` and `marketing/pulumi-events` (both imported by
     `deploy/Pulumi.dev.yaml`). Without it, `pulumi up` stops with "does not have permission to open it".
   - **Stack write** on `pulumi-events-infra/dev`.

   The AWS credentials come from ESC's own `aws-login` in `marketing/aws-auth`, so the role's trust policy does
   not need to know about Delivery.
4. Register the pipeline, then commit and push:

   ```bash
   cd delivery
   uv sync
   pulumi stack init pulumi/dev   # already created
   pulumi delivery register       # writes delivery:source into Pulumi.dev.yaml; commit it
   cd .. && git add delivery && git commit -m "chore(delivery): register pipeline"   # then open a PR
   ```

   Run this from a normal machine, not a sandbox whose proxy rewrites the `Authorization` header: the proxy
   replaces the per-update lease token with the access token and the update fails with 401
   ("this command requires logging in").

   Registering does not start a run; the push does. Follow it in Pulumi Cloud under Delivery, Pipelines.
   The `register` update always ends as "failed" with "update has awaiting resources": the job and stack
   members wait for a run that registration never starts. That is expected; the pipeline is still registered.
5. Later edits to `delivery/` are picked up on push to the default branch.

## Checking runs

The CLI has no command to list runs. Use the REST API (note the `/api/preview/` prefix) with a Pulumi token:

```bash
B=https://api.pulumi.com/api/preview/stacks/pulumi/pulumi-events-delivery/dev/delivery
curl -s -H "Authorization: token $PULUMI_ACCESS_TOKEN" "$B/runs"                  # runs and stage status
curl -s -H "Authorization: token $PULUMI_ACCESS_TOKEN" "$B/runs/<n>"              # members with their ids
curl -s -H "Authorization: token $PULUMI_ACCESS_TOKEN" "$B/runs/<n>/members/<member-id>/attempts/<k>/logs"
curl -s -X POST -H "Authorization: token $PULUMI_ACCESS_TOKEN" "$B/runs/<n>/retry"
```

The logs endpoint is not in the OpenAPI spec (`https://api.pulumi.com/api/openapi/pulumi-spec.json`) but is what
the console uses; it returns `{"lines": [{"step", "text"}]}`. A failed `deploy#app` member that never shows up in
the app stack's history failed before `pulumi up` changed anything, usually on ESC or stack permissions.

The app stack previously built its image with `pulumi-docker-build`; the first Delivery deploy (run 5) removed that
`image` resource from state. `pulumi-docker-build` and `pulumi-docker` stay in `deploy/uv.lock` only as dependencies
of `pulumi-awsx` (used for the VPC), so `uv lock` cannot drop them.

## Custom domain (events-mcp.pulumi.com)

The domain follows the `brand.pulumi.com` pattern: our stack owns a Route 53 zone for the subdomain, and the
`pulumi.com` zone in the `production` account delegates to it. Both config keys live in the `marketing/pulumi-events`
ESC environment under `pulumiConfig`, not in `deploy/Pulumi.dev.yaml`. All three steps are done: delegation
went in with pulumi/home#5288 (the `pulumi.com` records now live in `pulumi/home` `infrastructure/public-dns`), and
`configureCert` is on, so the server is served at `https://events-mcp.pulumi.com`.

1. `pulumi-events-infra:domainName: events-mcp.pulumi.com` creates the hosted zone and exports `domain_name_servers`.
   Nothing user-facing changes; the server keeps its `cloudfront.net` base URL.
2. Add an `NS` record set for the domain to `infrastructure/public-dns/zones/pulumi.com.ts` in `pulumi/home`, with
   the four name servers from `pulumi stack output domain_name_servers` (see pulumi/home#5288). The stack is deployed
   by someone with production access; ask in #questions.
3. Once `dig ns events-mcp.pulumi.com` returns them, add `https://events-mcp.pulumi.com/auth/callback` to the
   Google OAuth client's redirect URIs, then set `pulumi-events-infra:configureCert: true`. That issues the ACM certificate in
   `us-east-1`, adds the CloudFront alias and A/AAAA records, and switches `PULUMI_EVENTS_BASE_URL` to the domain.
   Turning it on before delegation makes certificate validation hang and the deploy fail.

After step 3 the `cloudfront.net` URL still answers, but the server advertises the new base URL in its OAuth
metadata, so OAuth clients (such as the claude.ai connector) should reconnect with
`https://events-mcp.pulumi.com/mcp`. Static-token clients work on either URL.

## Open points

- Delivery is a public preview, and the docs say the Python SDK sample was not run end to end. Expect API changes.
- The `verify` job runs in the default Delivery image (Pulumi CLI image with pyenv Python 3.12); `uv` is installed by
  the pre-run command. If that image changes, set `image=` on the `Job`.
- Image Builder with a non-AL/Ubuntu parent (`python:slim`, Debian) relies on `platform_override="Linux"`.
  If the first build rejects the parent image, switch `PARENT_IMAGE` to an Amazon Linux or Ubuntu based
  image and install Python 3.12 in the component.
- The build instance runs in a private subnet through the NAT gateway; first builds take several minutes.
