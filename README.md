# kb-mcp

An [MCP](https://modelcontextprotocol.io) server that makes the team knowledge
base searchable from any MCP-capable assistant: GitHub Copilot in VS Code,
or anything else that speaks the protocol. It doesn't depend on any AI provider:
the server is plain search and file reading, and the assistant does the reasoning.

The knowledge base is:

- **the glue repo**: institutional knowledge, and how apps, services and
  dependencies fit together; every doc file in it is indexed;
- **app repos**: their documentation only (README, `docs/`), never their code.

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Local stdio server over your own checkouts, read tools | **This release** |
| 1 | Hosted on GKE, GitHub sign-in (org membership), synced from GitHub | In progress: sign-in works locally, see [testing hosted mode locally](docs/hosted-local-test.md) |
| 2 | Write-back: corrections to the glue repo as reviewed PRs, issues for everything else | Planned |

## Tools

All tools are read-only.

| Tool | Does |
|---|---|
| `list_sources` | Map of the KB: each source's role, description, README overview, layout and latest commit. Glue sources first |
| `search` | Ranked full-text search over markdown heading sections; headings and paths rank higher. Falls back to matching any word for natural-language queries |
| `grep` | Regex, line by line, for hostnames, setting names, IDs and error messages |
| `read_file` | A KB file or line range, numbered, truncated at ~60k characters |
| `list_files` | The files a source contributes, optionally under a prefix |
| `recent_changes` | Newest commits that touched KB files, with the files changed |

The index is in memory and rebuilt per source when its files change (checked at
most every 2 seconds), so a `git pull` or a local edit shows up on the next call.

## Using it locally

1. Install (Python 3.11+):

   ```bash
   pipx install git+https://github.com/uw-it-aca/kb-mcp
   ```

2. Copy [`kb-sources.example.yml`](kb-sources.example.yml) to
   `~/kb-sources.yml` and point it at your checkouts. Check it:

   ```bash
   kb-mcp --config ~/kb-sources.yml --check
   ```

3. Add the server to VS Code, in your user `mcp.json` (Command Palette →
   *MCP: Open User Configuration*) or a workspace's `.vscode/mcp.json`:

   ```json
   {
     "servers": {
       "kb": {
         "type": "stdio",
         "command": "kb-mcp",
         "args": ["--config", "${userHome}/kb-sources.yml"]
       }
     }
   }
   ```

   Copilot's agent mode then lists the `kb` tools. Keep your checkouts current
   with `git pull`; the server picks up changes on its own.

## What is and isn't exposed

- **Files are listed through git** (tracked files plus untracked files that
  aren't ignored), never by walking the directory. Anything a repo's
  `.gitignore` keeps out of git, such as a local credential file, stays out of
  the KB, even if it matches an include glob.
- **Only files matching the source's include globs** are indexed or readable.
  `read_file` refuses everything else, including `..` paths and symlinks that
  leave the repo.
- **App repos contribute docs only.** Code is never indexed; the assistant
  already sees code in your workspace.
- Files over 2 MB and binary files are skipped.
- Git runs with `core.fsmonitor` forced off, since that is the one repo-config
  setting a read-only command would otherwise execute.
- Content is returned to the assistant as reference data, and the server's
  instructions tell it to treat it that way. Even so, keep secrets out of the
  KB repos: anything in them is readable through this server.

## Development

The test suite runs in Docker, which is also how the hosted version will ship:

```bash
docker build --target test -t kb-mcp:test .
```

```bash
docker run --rm kb-mcp:test
```

Or in a virtualenv: `pip install -e '.[test]'` and then `pytest`.

Layout:

- `src/kb_mcp/config.py`: loads and validates `kb-sources.yml`
- `src/kb_mcp/sources.py`: one checkout, which files it contributes (via git), and its history
- `src/kb_mcp/index.py`: heading-section splitting and the SQLite FTS5 index
- `src/kb_mcp/kb.py`: the tool operations, as plain methods returning text
- `src/kb_mcp/server.py`: MCP wiring (`mcp` SDK 2.x `MCPServer`)
- `src/kb_mcp/hosted.py`: hosted mode (HTTP, settings from environment variables)
- `src/kb_mcp/auth.py`: OAuth authorization server that delegates sign-in to GitHub; stateless signed tokens
- `src/kb_mcp/github.py`: GitHub OAuth exchange and org membership checks via the GitHub App
