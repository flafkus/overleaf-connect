# overleaf-connect

An MCP server to have agents use Overleaf for free.

Once it's connected, an agent can:

- create or duplicate projects
- list, read, write, and edit `.tex` files
- compile a project and pull the PDF back locally

## Installation

If you dont have `uv` installed, [install it](https://docs.astral.sh/uv/getting-started/installation/).

Then sign in to Overleaf:

```bash
uvx overleaf-connect login
```

This opens a separate browser window. Sign in there as you normally would, and it
closes by itself once your session is saved. It needs Chrome, Edge, Brave, or
Chromium. If you have none of those, or no display, [set the cookie by
hand](#setting-the-cookie-by-hand).

### Claude Code

```bash
claude mcp add overleaf -- uvx overleaf-connect
```

### Claude Desktop

Open **Settings -> Developer -> Edit Config** and add an `overleaf` entry under `mcpServers` (keep any servers you already have):

```json
{
  "mcpServers": {
    "overleaf": {
      "command": "uvx",
      "args": ["overleaf-connect"]
    }
  }
}
```

Afterwards, restart Claude Desktop to reload the MCP servers and get Overleaf connected.

## Authentication

`login` uses a temporary browser profile, so it never touches your normal browser's
cookies, and deletes it afterwards. Only the Overleaf session cookie is kept, in:

- Windows: `%LOCALAPPDATA%\overleaf-connect\session.json`
- macOS / Linux: `~/.overleaf-connect/session.json`

Overleaf extends the session each time the server uses it, so you only need to sign in
again after about five days without use. Run `login` again, or ask your agent to: it
has a `login` tool that opens the same window. A running server picks up the new
session without a restart.

### Setting the cookie by hand

1. Sign in at [overleaf.com](https://www.overleaf.com/project).
2. Open DevTools -> **Application** (**Storage** in Firefox and Safari) -> **Cookies**, and copy the value of `overleaf_session2`.
3. Set it as the `OVERLEAF_SESSION` environment variable of the MCP server, for example:

```bash
claude mcp add overleaf -e OVERLEAF_SESSION="s%3A..." -- uvx overleaf-connect
```

While `OVERLEAF_SESSION` is set, the server always uses it and ignores `login`. It is
the same session as in that browser, so signing out there ends it for the server too.
To switch to `login`, remove the variable and restart the server.

### Optional environment variables

```text
OVERLEAF_SESSION=...       # session cookie, used instead of `login`
OVERLEAF_SESSION_FILE=...  # where `login` saves the session
OVERLEAF_CACHE_DIR=...     # compiled-PDF cache
OVERLEAF_OUTPUT_DIR=...    # allowed download_pdf destination root
                          # (default: ~/Downloads/overleaf-connect, or
                          #  ~/Documents/overleaf-connect, else ~/overleaf-connect)
```

## Tools

| Tool | What it does |
|---|---|
| `status` | check if session cookie works |
| `login` | open a browser window to sign in to Overleaf |
| `list_projects` | id, name, owner email, last updated |
| `create_project` | blank project |
| `duplicate_project` | clone an existing project |
| `list_files` | paths in a project |
| `read_file` | text contents of a file (`full=true` for files over 100k chars) |
| `write_file` | whole-file create/replace (existing files must be read first, or `force=true`) |
| `edit_file` | exact old/new string replace in a file |
| `compile_project` | Overleaf compile -> cached `output.pdf` + parsed errors and warnings |
| `download_pdf` | compile and copy the PDF under `OVERLEAF_OUTPUT_DIR` |
| `trash_project` | move a project to Overleaf trash |

Writes replace the document in place, so its history and comments stay attached.
`write_file` refuses to replace an existing file that was not read in full, or
that changed since - read it with `full=true`, use `edit_file`, or pass
`force=true`.
Don't edit a file while someone is typing in it in the browser.

