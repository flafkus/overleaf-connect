# overleaf-connect

MCP server that talks to Overleaf the way the browser does. Works on a **free** account: no Git integration.

Create or duplicate projects, read and write `.tex` files, and compile to a local PDF.

## Setup

```bash
uv sync
```

Do **not** put a cookie in yet. The server starts without one; `status` will tell you it is missing.

When you are asked for the cookie:

1. Sign in at [overleaf.com](https://www.overleaf.com/project)
2. DevTools → Network → reload the project list → click any `overleaf.com` request → copy the full `Cookie` request header
3. Put that whole string in a gitignored `.env`:

```
OVERLEAF_SESSION=overleaf_session2=s%3A....; GCLB=....
```

A bare `overleaf_session2` value (`s%3A....`) still works.

After the first successful request, Overleaf rolls that cookie and the server saves it to `%LOCALAPPDATA%\\overleaf-connect\\session.json` (or `~/.overleaf-connect/session.json`). Later starts use the saved value, so you only paste again if you stop using it for about five days.

To force a new paste: delete `session.json`, put a fresh value in `.env`, then restart Cursor.

An `OVERLEAF_SESSION` set directly in the process environment takes precedence
over both `.env` and the saved session. Use `.env` instead of a permanent
process setting if you want saved cookie rotation to carry across restarts.
Other optional locations:

```text
OVERLEAF_HOME_DIR=...      # directory containing session.json
OVERLEAF_SESSION_FILE=...  # exact session file path
OVERLEAF_CACHE_DIR=...     # compiled PDF cache
OVERLEAF_OUTPUT_DIR=...    # allowed download_pdf destination root
```

## Cursor

`.cursor/mcp.json` is already wired. After the cookie is in `.env`, restart Cursor and ask it to call `status`.

## Tools

| Tool | What it does |
|---|---|
| `status` | Is the session cookie valid? |
| `list_projects` | id, name, last updated; owner email is opt-in |
| `create_project` | blank project |
| `duplicate_project` | clone an existing project |
| `list_files` | paths in a project |
| `read_file` | text contents |
| `write_file` | whole-file create/replace |
| `edit_file` | exact old/new replace in a file |
| `compile_project` | Overleaf compile → cache `output.pdf` + parsed errors |
| `download_pdf` | compile and copy under `OVERLEAF_OUTPUT_DIR` (default `./output`) |
| `trash_project` | move a project to Overleaf trash |

Writes replace the whole file. Do not edit a file while someone is typing in it in the browser.

The session cookie is equivalent to being logged in. Keep `.env` and `session.json` off git.
