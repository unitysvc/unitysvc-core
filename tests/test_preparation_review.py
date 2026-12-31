"""Rendering a document changes nothing else, and every Markdown link form is rewritten."""

import json
from pathlib import Path

import pytest

from unitysvc_core.preparation import DiskReader, prepare_service


def _prepare(tmp_path: Path, files: dict[str, str], documents: dict[str, str]):
    folder = tmp_path / "svc"
    folder.mkdir()
    entries = {
        "provider": {"name": "acme", "tags": ["a"]},
        "offering": {"name": "svc", "details": {"items": ["x"]}},
        "listing": {
            "name": "acme/svc",
            "documents": {title: {"category": "tutorial", "file_path": path} for title, path in documents.items()},
        },
    }
    for name, data in entries.items():
        (folder / f"{name}.json").write_text(json.dumps(data))
    for name, content in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(content.encode())
    return prepare_service(DiskReader(tmp_path), "svc", validate=False)


@pytest.mark.parametrize(
    "mutation",
    [
        "{{ provider.update({'name': 'different'}) }}",
        "{{ provider.tags.append('b') }}",
        "{{ offering.details['items'].clear() }}",
    ],
)
def test_rendering_a_document_cannot_change_the_service(tmp_path: Path, mutation: str) -> None:
    with pytest.raises(ValueError, match="unsafe"):
        _prepare(tmp_path, {"t.md.j2": mutation}, {"T": "t.md.j2"})


def test_a_rendered_markdown_template_keeps_its_attachments(tmp_path: Path) -> None:
    prepared = _prepare(
        tmp_path,
        {"docs/t.md.j2": "# {{ provider.name }}\n![D](diagram.png)\n", "docs/diagram.png": "png"},
        {"T": "docs/t.md.j2"},
    )
    [(key, attachment)] = prepared.documents.items()
    assert attachment.file_name == "diagram.png"
    content = prepared.listing["documents"]["T"]["file_content"]
    assert content.startswith("# acme\n")
    assert key in content and "(diagram.png)" not in content


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("![D](diagram.png)", "![D](URL)"),
        ('![D](diagram.png "Caption")', '![D](URL "Caption")'),
        ("![D](diagram.png 'Caption')", "![D](URL 'Caption')"),
        ("![D](<diagram.png>)", "![D](<URL>)"),
        ('![D][id]\n\n[id]: diagram.png "Caption"\n', '![D][id]\n\n[id]: URL "Caption"\n'),
        ("[D][id]\n\n  [id]: <diagram.png>\n", "[D][id]\n\n  [id]: <URL>\n"),
        ('<img src="diagram.png">', '<img src="URL">'),
    ],
)
def test_every_link_form_is_rewritten(tmp_path: Path, source: str, expected: str) -> None:
    prepared = _prepare(tmp_path, {"t.md": source, "diagram.png": "png"}, {"T": "t.md"})
    by_name = {a.file_name: (key, a) for key, a in prepared.documents.items()}
    image_key, _ = by_name["diagram.png"]
    text = by_name["t.md"][1].content.decode()
    assert image_key in text, text
    assert text == expected.replace("URL", _url(text, image_key))


def _url(text: str, key: str) -> str:
    start = text.rfind("$", 0, text.index(key))
    return text[start : text.index(key) + len(key)]


def test_a_file_name_that_markdown_encodes_is_still_attached(tmp_path: Path) -> None:
    prepared = _prepare(tmp_path, {"t.md": "![D](diagrám.png)", "diagrám.png": "png"}, {"T": "t.md"})
    names = sorted(a.file_name for a in prepared.documents.values())
    assert names == ["diagrám.png", "t.md"]
    assert "(diagrám.png)" not in next(a for a in prepared.documents.values() if a.file_name == "t.md").content.decode()


@pytest.mark.parametrize(
    "code",
    [
        "```markdown\n![Diagram](diagram.png)\n```",
        "~~~\n![Diagram](diagram.png)\n~~~",
        "Write `![Diagram](diagram.png)` to show it.",
        "Text\n\n    ![Diagram](diagram.png)",
        "> ```\n> ![Diagram](diagram.png)\n> ```",
        '```html\n<img src="diagram.png">\n```',
        '`<img src="diagram.png">`',
        '<!-- <img src="diagram.png"> -->',
    ],
)
def test_links_shown_in_code_are_left_alone(tmp_path: Path, code: str) -> None:
    # Beside a real image the code stays byte for byte; alone it collects nothing.
    prepared = _prepare(tmp_path, {"t.md": f"![D](diagram.png)\n\n{code}\n", "diagram.png": "png"}, {"T": "t.md"})
    text = next(a for a in prepared.documents.values() if a.file_name == "t.md").content.decode()
    assert text.startswith("![D]($") and text.endswith(f"\n\n{code}\n"), text


@pytest.mark.parametrize("code", ['```html\n<img src="diagram.png">\n```', "`![D](diagram.png)`"])
def test_a_file_mentioned_only_in_code_is_not_collected(tmp_path: Path, code: str) -> None:
    prepared = _prepare(tmp_path, {"t.md": code, "diagram.png": "png"}, {"T": "t.md"})
    assert [a.file_name for a in prepared.documents.values()] == ["t.md"]
    assert next(iter(prepared.documents.values())).content.decode() == code


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("![D](img%20(1).png)", "img%20(1).png"),
        ("> ![D][id]\n>\n> [id]: <img (1).png>\n", "<img (1).png>"),
        ("[![D](img%20(1).png)](img%20(1).png)", "img%20(1).png"),
    ],
)
def test_every_collected_file_is_linked(tmp_path: Path, source: str, destination: str) -> None:
    prepared = _prepare(tmp_path, {"t.md": source, "img (1).png": "png"}, {"T": "t.md"})
    by_name = {a.file_name: (key, a) for key, a in prepared.documents.items()}
    assert sorted(by_name) == ["img (1).png", "t.md"]
    text = by_name["t.md"][1].content.decode()
    assert by_name["img (1).png"][0] in text
    assert destination.strip("<>") not in text
