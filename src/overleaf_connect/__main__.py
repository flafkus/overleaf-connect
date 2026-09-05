from __future__ import annotations

import json
import sys

from .client import OverleafClient
from .errors import OverleafError


def _print(data: object) -> None:
    print(json.dumps(data, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        print(
            "usage: python -m overleaf_connect "
            "<status|list|create|duplicate|files|read|write|edit|compile|pdf|trash> [...]",
            file=sys.stderr,
        )
        return 0
    command = args[0]
    try:
        client = OverleafClient()
        if command == "status":
            _print(client.status())
        elif command == "list":
            _print(client.list_projects())
        elif command == "create" and len(args) >= 2:
            _print(client.create_project(args[1]))
        elif command == "duplicate" and len(args) >= 3:
            _print(client.duplicate_project(args[1], args[2]))
        elif command == "files" and len(args) >= 2:
            _print(client.list_files(args[1]))
        elif command == "read" and len(args) >= 3:
            _print(client.read_file(args[1], args[2]))
        elif command == "write" and len(args) >= 4:
            _print(client.write_file(args[1], args[2], args[3], force="--force" in args))
        elif command == "edit" and len(args) >= 5:
            _print(client.edit_file(args[1], args[2], args[3], args[4], replace_all="--all" in args))
        elif command == "compile" and len(args) >= 2:
            _print(client.compile(args[1]))
        elif command == "pdf" and len(args) >= 3:
            _print(client.download_pdf(args[1], args[2]))
        elif command == "trash" and len(args) >= 2:
            _print(client.trash_project(args[1]))
        else:
            print(f"unknown or incomplete command: {args}", file=sys.stderr)
            return 2
    except OverleafError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
