"""End-to-end check against live Overleaf, on a throwaway project.

    uv run python scripts/live_check.py [--keep]

Reads OVERLEAF_SESSION from the environment or `.env`. Creates one new project,
touches nothing else, and moves it to trash at the end. --keep leaves it in place
so comments and history can be checked in the browser.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from overleaf_connect.auth import load_cookies
from overleaf_connect.client import OverleafClient
from overleaf_connect.errors import WriteConflictError

MAIN = r"""\documentclass{article}
\begin{document}
Café naïve Łódź. a0 a1 a2 a3
\input{sections/intro}
\end{document}
"""
BROKEN = "Intro text.\n\n\\undefinedmacro\n\nSee \\cite{missing-key}.\n"

failures: list[str] = []


def check(name: str, passed: bool, detail: object = "") -> None:
    print(f"{'PASS' if passed else 'FAIL'}  {name}" + ("" if passed else f"  -> {detail}"))
    if not passed:
        failures.append(name)


def doc_id(client: OverleafClient, project: str, path: str) -> str | None:
    _, files = client._tree(project, refresh=True)
    return next((str(row["id"]) for row in files if row["path"] == path), None)


def run(client: OverleafClient, project: str) -> None:
    original_id = doc_id(client, project, "main.tex")
    check("new project has main.tex", original_id is not None)
    root_doc = client._root_doc_ids.get(project)

    try:
        client.write_file(project, "main.tex", MAIN)
        check("unread file is protected", False, "write was accepted")
    except WriteConflictError:
        check("unread file is protected", True)

    client.read_file(project, "main.tex")
    client.write_file(project, "main.tex", MAIN)
    content = client.read_file(project, "main.tex")["content"]
    check("overwrite round-trips, accents included", content.strip() == MAIN.strip(), content)
    new_id = doc_id(client, project, "main.tex")
    check("overwrite keeps the document id", new_id == original_id, f"{original_id} -> {new_id}")
    new_root = client._root_doc_ids.get(project)
    check("main document setting is unchanged", new_root == root_doc, f"{root_doc} -> {new_root}")

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda i: client.edit_file(project, "main.tex", f"a{i}", f"b{i}"), range(4)))
    content = client.read_file(project, "main.tex")["content"]
    check("parallel edits all survive", "b0 b1 b2 b3" in content, content)

    other = OverleafClient(load_cookies())
    other.edit_file(project, "main.tex", "Café", "Cafés")
    other.close()
    try:
        client.write_file(project, "main.tex", MAIN)
        check("outside change is detected", False, "write was accepted")
    except WriteConflictError:
        check("outside change is detected", True)

    client.write_file(project, "sections/intro.tex", BROKEN)
    result = client.compile(project)
    found = [(e["file"], e["line"]) for e in result["errors"]]
    check("error names its file and line", ("sections/intro.tex", 3) in found, result["errors"])
    cited = any("missing-key" in w["message"] for w in result["warnings"])
    check("undefined citation is a warning", cited, result["warnings"])
    if failures:
        print("--- log tail ---\n" + (result["log_excerpt"] or "(no log)"))

    client.edit_file(project, "sections/intro.tex", "\\undefinedmacro", "Fixed.")
    result = client.compile(project)
    check("fixed project has no errors", not result["errors"], result["errors"])
    pdf = Path(result["pdf_path"]) if result["pdf_path"] else None
    is_pdf = pdf is not None and pdf.read_bytes().startswith(b"%PDF")
    check("PDF downloads", is_pdf, result["status"])


def main() -> int:
    client = OverleafClient(load_cookies())
    created = client.create_project(f"overleaf-connect live check {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Created {created['url']}")
    try:
        run(client, created["id"])
    finally:
        if "--keep" in sys.argv:
            print("Kept the project; trash it when you are done.")
        else:
            client.trash_project(created["id"])
            print("Moved the project to trash.")
        client.close()
    print(f"\n{len(failures)} failed" if failures else "\nAll checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as cache:
        os.environ.setdefault("OVERLEAF_CACHE_DIR", cache)
        sys.exit(main())
