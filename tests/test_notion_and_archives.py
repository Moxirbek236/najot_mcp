import json
import pathlib
import tempfile
import zipfile

import pytest

import server


def test_notion_page_id_accepts_public_and_app_urls():
    expected = "38b9033f-9f8f-807b-9b18-d4625de36abe"
    assert server._notion_page_id(
        "https://concise-silverfish-344.notion.site/10-dars-for-38b9033f9f8f807b9b18d4625de36abe"
    ) == expected
    assert server._notion_page_id(
        "https://app.notion.com/p/11-dars-Fayllar-14bf9182d1db80ee95daec740e914677"
    ) == "14bf9182-d1db-80ee-95da-ec740e914677"


def test_notion_rich_text_keeps_formatting_and_links():
    value = [{
        "plain_text": "sample",
        "href": "https://example.com",
        "annotations": {"bold": True, "italic": True, "code": False},
    }]
    rendered = server._notion_rich_text(value)
    assert "**" in rendered
    assert "https://example.com" in rendered


def test_archive_ignored_macos_entries():
    assert server._is_ignored_archive_path("__MACOSX/._answer.cpp")
    assert server._is_ignored_archive_path("src/._main.c++")
    assert not server._is_ignored_archive_path("src/main.c++")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("hello".encode("utf-8"), "hello"),
        ("Привет".encode("cp1251"), "Привет"),
    ],
)
def test_text_encoding_fallback(raw, expected):
    assert server._decode_text_bytes(raw) == expected


def test_cpp_plus_plus_is_read_as_text(tmp_path):
    folder = tmp_path / "archive"
    folder.mkdir()
    (folder / "solution.c++").write_bytes("int main() { return 0; }".encode())
    files, remaining, ignored = server._read_texts(folder, ["solution.c++"], 20000)
    assert files[0]["content"].startswith("int main")
    assert "truncated" not in files[0]
    assert not ignored


def test_truncated_file_has_full_read_instruction(tmp_path):
    folder = tmp_path / "archive"
    folder.mkdir()
    (folder / "large.cpp").write_text("x" * 9000, encoding="utf-8")
    files, _, _ = server._read_texts(folder, ["large.cpp"], 1000)
    assert files[0]["truncated"] is True
    assert files[0]["full_read_tool"] == "read_unzipped_file"
    assert files[0]["full_read_args"]["relative_path"] == "large.cpp"


def test_download_archive_reports_ignored_files_and_reads_cpp(tmp_path, monkeypatch):
    archive_buffer = tempfile.SpooledTemporaryFile()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("project/main.c++", "int main() { return 0; }")
        archive.writestr("__MACOSX/._main.c++", "metadata")
    archive_buffer.seek(0)
    out, names = server._extract(archive_buffer.read(), "submission.zip")
    files, _, ignored = server._read_texts(out, names, 20000)
    assert any(item["path"].endswith("main.c++") for item in files)
    assert any(path.startswith("__MACOSX/") for path in ignored)


def test_fetch_notion_page_backward_compatible_defaults():
    import inspect
    params = inspect.signature(server.fetch_notion_page).parameters
    assert params["max_chars"].default == 30000
    assert params["format"].default == "markdown_tree"
    assert params["offset"].default == 0
