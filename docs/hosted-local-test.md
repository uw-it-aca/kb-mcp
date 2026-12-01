# Testing hosted mode locally

Hosted mode serves the KB over HTTP and requires GitHub sign-in: the user must
be a member of the GitHub org. This walks through running it on your machine
and connecting VS Code to it, before anything is deployed.

## How sign-in works

```
VS Code ──register──► kb-mcp          (dynamic client registration; loopback redirect URIs only)
VS Code ──authorize─► kb-mcp ──► GitHub sign-in (and UW SSO if GitHub asks)
GitHub ──callback───► kb-mcp: who is this? org member? (checked with the App's own token)
kb-mcp ──code───────► VS Code ──token──► kb-mcp: 8-hour access token + 90-day refresh token
```

- kb-mcp is its own OAuth server and hands only the sign-in step to GitHub.
- Every registration, code and token it issues is signed, not stored, so
  restarts and multiple replicas don't log anyone out.
- Org membership is re-checked hourly, and on every refresh. Someone removed
  from the org loses access within an hour.
- The user's GitHub token is used once, to learn who they are, then discarded.

## 1. Create a development GitHub App

Use a separate app for local testing so the production app never has a
`localhost` callback. In the org: **Settings → Developer settings → GitHub
Apps → New GitHub App**.

| Field | Value |
|---|---|
| Name | `kb-mcp-dev` |
| Homepage URL | the kb-mcp repo URL |
| Callback URL | `http://localhost:8000/auth/callback` |
| Expire user authorization tokens | leave on |
| Request user authorization (OAuth) during installation | off |
| Webhook → Active | **off** |
| Permissions → Organization → Members | **Read-only** (the only permission sign-in needs) |
| Where can this app be installed | Only on this account |

Then:

1. Note the **App ID** and **Client ID** on the app's page.
2. **Generate a new client secret** and copy it.
3. **Generate a private key**; a `.pem` file downloads.
4. **Install App** (in the app's own settings sidebar) → **Install** next to the org.
   GitHub won't ask for repositories: the app has no repository permissions
   yet, so the installation can't reach any repo. Repository selection appears
   once the app gains *Contents: read* for syncing; choose *Only select
   repositories* → `copilot-knowledge-shared` then.

## 2. Run the server

Clone the KB if you haven't, and write a sources file that uses the path
the container will see:

```bash
git clone https://github.com/uw-it-aca/copilot-knowledge-shared ~/devel/copilot-knowledge-shared
```

```bash
printf 'sources:\n  - name: copilot-knowledge-shared\n    role: glue\n    path: /repos/kb\n' > ~/kb-sources.docker.yml
```

Put the settings in a file outside the repo, readable only by you
(`~/kb-mcp-dev.env`):

```bash
KB_PUBLIC_URL=http://localhost:8000
KB_SIGNING_KEY=<output of: openssl rand -hex 32>
GITHUB_ORG=uw-it-aca
GITHUB_APP_ID=<App ID>
GITHUB_APP_CLIENT_ID=<Client ID>
GITHUB_APP_CLIENT_SECRET=<client secret>
GITHUB_APP_PRIVATE_KEY_FILE=/secrets/app.pem
```

`GITHUB_APP_PRIVATE_KEY_FILE` is the path *inside the container*. Leave it as
`/secrets/app.pem` and mount your downloaded key there with `-v` below.

Build and run, from the kb-mcp checkout:

```bash
docker build --target runtime -t kb-mcp:local .
```

```bash
docker run --rm -p 127.0.0.1:8000:8000 --env-file ~/kb-mcp-dev.env -v ~/devel/copilot-knowledge-shared:/repos/kb:ro -v ~/kb-sources.docker.yml:/config/kb-sources.yml:ro -v ~/kb-mcp-dev.private-key.pem:/secrets/app.pem:ro kb-mcp:local --config /config/kb-sources.yml --http --host 0.0.0.0
```

Replace `~/kb-mcp-dev.private-key.pem` with wherever you saved the key GitHub
downloaded. If a `-v` source path doesn't exist, Docker silently creates an
empty directory there instead of failing, so check the path.

`curl http://localhost:8000/healthz` should print `{"ok":true}`.

## 3. Connect VS Code

Add to your user `mcp.json` (Command Palette → *MCP: Open User Configuration*):

```json
{
  "servers": {
    "kb-dev": {
      "type": "http",
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

Start the server from the `mcp.json` code lens or *MCP: List Servers*. VS Code
should offer to sign in, open the browser to GitHub, and come back with the
server running and its six tools listed.

## What to check

1. **The round trip completes** and Copilot agent mode lists the `kb-dev` tools.
2. **A real question works**, e.g. "how do our apps authenticate users?", and
   Copilot calls `search` / `read_file` on its own.
3. **SAML behavior**: note whether GitHub asks for UW SSO during sign-in. It
   shouldn't matter either way, since membership is checked with the App's token.
4. **Restarting the container doesn't log you out**: stop it, start it again,
   ask another question.
5. **A non-member is refused** (optional, needs a second GitHub account): the
   browser lands back in VS Code with "is not a member of uw-it-aca", and the
   server logs `rejected GitHub user id=…`.

Server logs show each sign-in as `signed in GitHub user id=… login=…`.
