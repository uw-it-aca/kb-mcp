# Deployment

kb-mcp runs as one production instance on GKE at
`https://kb-mcp.axdd.s.uw.edu`, deployed by the shared uw-it-aca CI/CD:

```
push to main ─► GitHub Actions (.github/workflows/cicd.yml; skipped when only *.md, docs/ or LICENSE changed)
                 ├─ lint (ruff + license headers), build, test (docker/test.sh), image scan
                 ├─ push image ─► us-docker.pkg.dev/uwit-mci-axdd/containers/kb-mcp:<sha>
                 └─ render django-production-chart with docker/prod-values.yml
                    ─► pull request on gcp-flux-prod (needs approval) ─► Flux ─► GKE
```

Pull requests build and test but don't deploy. There is no test instance;
[testing hosted mode locally](hosted-local-test.md) covers pre-deploy checks.

## What runs

- Namespace `kb-mcp-prod`: a 2-replica Deployment, a Service, and a gateway
  ListenerSet with HTTPRoutes for `kb-mcp.axdd.s.uw.edu` (HTTP redirects to
  HTTPS; the certificate comes from cert-manager).
- Each replica clones `uw-it-aca/copilot-knowledge-shared` at startup, then
  fetches every 5 minutes. It reports ready (`/healthz`) once the first sync
  has indexed files, so a pod with bad GitHub settings never takes traffic.
- Sign-in is stateless, so either replica serves any user and restarts don't
  sign anyone out.
- The chart's Django parts are off: no release job, database, memcached or
  metrics.

## One-time setup

### 1. Production GitHub App

In the org: **Settings → Developer settings → GitHub Apps → New GitHub App**.
Same as `kb-mcp-dev` except:

| Field | Value |
|---|---|
| Name | `uw-it-aca-kb-mcp` (App names are unique across all of GitHub; `kb-mcp` belongs to someone else) |
| Description | `Sign-in for the team knowledge base MCP server (kb-mcp.axdd.s.uw.edu). Checks that you're a uw-it-aca member; reads only the knowledge base repo.` (people see this on GitHub's authorization screen) |
| Homepage URL | `https://github.com/uw-it-aca/kb-mcp` |
| Callback URL | `https://kb-mcp.axdd.s.uw.edu/auth/callback` (only this one; no localhost) |
| Webhook → Active | off |
| Organization → Members | Read-only |
| Repository → Contents | Read-only |
| Where can this app be installed | Only on this account |

Install it on the org → *Only select repositories* →
`copilot-knowledge-shared`. Note the **App ID** and **Client ID**, generate a
**client secret** and a **private key**, and put them straight into Vault
(next step). Don't keep copies elsewhere; the shared dev app is for local work.

### 2. Vault

One entry at `kb-mcp/prod/secrets` (mount `axdd/kv`, the chart's
`mosler-axdd` store), with these properties:

| Property | Value |
|---|---|
| `github-app-id` | App ID (numeric) |
| `github-app-client-id` | Client ID (`Iv…`) |
| `github-app-client-secret` | Client secret |
| `github-app-private-key` | Contents of the downloaded `.pem`, including the BEGIN/END lines |
| `kb-signing-key` | Output of `openssl rand -hex 32`. Changing it later signs everyone out |
| `log-missed-queries` | `false`. See *Settings that change without a deploy* below |

`log-missed-queries` must exist before deploying: an ExternalSecret whose
Vault property is missing doesn't sync, and pods that mount its Secret won't
start. (Rollouts keep the old pods running, so this blocks the rollout, not
the service.)

External Secrets copies these into the Kubernetes Secret
`kb-mcp.axdd.s.uw.edu-secrets`, which the Deployment reads as environment
variables.

### 3. DNS

`kb-mcp.axdd.s.uw.edu` must point at the cluster's gateway, the same way as
other apps' gateway hostnames. cert-manager issues the certificate once the
name resolves.

### 4. Repository access to the CI secrets

The workflow uses the org secrets `GH_AUTH_TOKEN` and `GCP_JSON_KEY`. In the
org's **Settings → Secrets and variables → Actions**, make sure `kb-mcp` is
among the repositories each one is available to.

## Settings that change without a deploy

`log-missed-queries` lives in its own Secret, `kb-mcp.axdd.s.uw.edu-settings`,
mounted as files at `/settings`. Kubelet updates mounted Secret files in place
and the server re-reads them every 30 seconds, so a change needs no deploy or
restart:

1. Set `log-missed-queries` in Vault (`kb-mcp/prod/secrets`) to `true` or `false`.
2. External Secrets picks it up on its next refresh (up to an hour), or at once with:

   ```bash
   kubectl annotate externalsecret kb-mcp.axdd.s.uw.edu-settings force-sync="$(date +%s)" --overwrite -n kb-mcp-prod
   ```

3. Within about a minute each pod logs `setting log-missed-queries is now on`
   (or `off`).

When it's on, a search or grep that finds nothing logs its query text with
the tool-call line, redacted and truncated, with no user identity. See the
README's *What's logged*.

## Reading the logs

Logs are JSON lines, so they can be filtered by field. With `kubectl` and `jq`:

```bash
kubectl logs -n kb-mcp-prod -l app.kubernetes.io/name=kb-mcp --tail=-1 --since=24h | jq -c 'select(.event == "tool_call") | {tool, ok, ms, results, matches, path}'
```

Searches that found nothing (when `log-missed-queries` is on):

```bash
kubectl logs -n kb-mcp-prod -l app.kubernetes.io/name=kb-mcp --tail=-1 --since=24h | jq -r 'select(.query) | .query' | sort | uniq -c | sort -rn
```

`kubectl logs -l` shows only 10 lines per pod unless `--tail=-1` is given.
How long the cluster keeps logs is set by the platform; check before relying
on long-term trends.

## First deploy

1. Merge to `main`. The workflow opens a pull request on `gcp-flux-prod`;
   approve and merge it.
2. Watch it come up:

   ```bash
   kubectl get pods -n kb-mcp-prod
   ```

   ```bash
   kubectl logs deployment/kb-mcp -n kb-mcp-prod
   ```

   Expect `uw-it-aca/copilot-knowledge-shared: none -> <sha>`, then
   `… files indexed`, then uvicorn starting.
3. `curl https://kb-mcp.axdd.s.uw.edu/healthz` prints `{"ok":true}`.
4. In VS Code, add `{"type": "http", "url": "https://kb-mcp.axdd.s.uw.edu/mcp"}`
   to `mcp.json` and sign in.

## When something's wrong

| Symptom | Likely cause |
|---|---|
| Pods running but never ready; log says the App "can't see" the repo | App lacks Contents: read, or the repo isn't selected on its installation |
| Log: `GitHub App is not installed on org uw-it-aca: 401` | `github-app-id` and `github-app-private-key` don't belong to the same app |
| Log: `environment variable … is required` | A Vault property is missing or misnamed; check `kubectl describe externalsecret -n kb-mcp-prod` |
| Browser: "redirect_uri is not associated with this application" | The App's callback URL doesn't match `https://kb-mcp.axdd.s.uw.edu/auth/callback` |
| Log: `sync failed, serving <sha>` | GitHub unreachable or the App's access changed; the pod keeps serving the last good copy |
| Log: `rejected GitHub user id=…` | That person isn't a member of uw-it-aca |
| Log: `redacted …` | A credential is in the KB repo. The value is never served, but remove it from the repo and rotate it |

Don't edit the rendered manifest in `gcp-flux-prod`; change
`docker/prod-values.yml` here and let CI render it again.
