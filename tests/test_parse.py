from overleaf_connect.errors import EditError
from overleaf_connect.parse import (
    extract_csrf,
    extract_projects,
    flatten_folder,
    parse_latex_errors,
    replace_exactly,
    root_doc_id_from_join,
    root_folder_from_join,
)

DASHBOARD = """
<html>
  <meta name="ol-csrfToken" content="csrf-token-1">
  <meta name="ol-prefetchedProjectsBlob" content='{"projects":[{"id":"64b7a81751e4d5f6a88f3980","name":"Paper","archived":false,"trashed":false,"lastUpdated":"2026-01-01T00:00:00.000Z","owner":{"email":"a@b.com"}}]}'>
</html>
"""


def test_extract_csrf_and_projects() -> None:
    assert extract_csrf(DASHBOARD) == "csrf-token-1"
    projects = extract_projects(DASHBOARD)
    assert projects[0]["id"] == "64b7a81751e4d5f6a88f3980"
    assert projects[0]["name"] == "Paper"
    assert projects[0]["owner_email"] == "a@b.com"


def test_parse_file_line_errors() -> None:
    log = "main.tex:15: Undefined control sequence.\n./intro.tex:3: Extra }, or forgotten \\endgroup\n"
    errors = parse_latex_errors(log)
    assert errors[0] == {"file": "main.tex", "line": 15, "message": "Undefined control sequence."}
    assert errors[1]["file"] == "./intro.tex"


def test_parse_bang_errors() -> None:
    log = "! Undefined control sequence.\nl.10 \\badcommand\n"
    errors = parse_latex_errors(log)
    assert errors[0]["message"] == "Undefined control sequence."
    assert errors[0]["line"] == 10


def test_root_folder_nested_under_project() -> None:
    payload = {
        "publicId": "P.abc",
        "project": {
            "_id": "proj1",
            "rootFolder": [
                {
                    "_id": "root1",
                    "name": "root",
                    "docs": [{"_id": "d1", "name": "main.tex"}],
                    "fileRefs": [],
                    "folders": [],
                }
            ],
        },
    }
    root = root_folder_from_join(payload)
    assert root["_id"] == "root1"
    assert flatten_folder(root)[0]["path"] == "main.tex"


def test_flatten_and_root_folder() -> None:
    payload = {
        "rootFolder": [
            {
                "_id": "root1",
                "name": "root",
                "docs": [{"_id": "d1", "name": "main.tex"}],
                "fileRefs": [{"_id": "f1", "name": "fig.png", "hash": "abc"}],
                "folders": [
                    {
                        "_id": "dir1",
                        "name": "sections",
                        "docs": [{"_id": "d2", "name": "intro.tex"}],
                        "fileRefs": [],
                        "folders": [],
                    }
                ],
            }
        ]
    }
    root = root_folder_from_join(payload)
    rows = flatten_folder(root)
    paths = {row["path"] for row in rows}
    assert root["_id"] == "root1"
    assert "main.tex" in paths
    assert "sections/intro.tex" in paths
    assert "fig.png" in paths


def test_replace_exactly_once() -> None:
    text, count = replace_exactly("hello world hello", "world", "there")
    assert text == "hello there hello"
    assert count == 1


def test_replace_exactly_ambiguous() -> None:
    try:
        replace_exactly("hello hello", "hello", "hi")
    except EditError as exc:
        assert "2 times" in str(exc)
    else:
        raise AssertionError("expected EditError")


def test_replace_exactly_all() -> None:
    text, count = replace_exactly("hello hello", "hello", "hi", replace_all=True)
    assert text == "hi hi"
    assert count == 2


def test_replace_exactly_missing() -> None:
    try:
        replace_exactly("hello", "goodbye", "x")
    except EditError as exc:
        assert "not found" in str(exc)
    else:
        raise AssertionError("expected EditError")


def test_root_doc_id_is_read_from_the_join_payload() -> None:
    payload = {
        "project": {
            "_id": "proj1",
            "rootDoc_id": "doc-main",
            "rootFolder": [{"_id": "root1", "docs": [], "fileRefs": [], "folders": []}],
        }
    }
    assert root_doc_id_from_join(payload) == "doc-main"


def test_root_doc_id_is_none_when_absent_or_unparseable() -> None:
    payload = {"rootFolder": [{"_id": "root1"}]}
    assert root_doc_id_from_join(payload) is None
    assert root_doc_id_from_join("not a payload") is None
