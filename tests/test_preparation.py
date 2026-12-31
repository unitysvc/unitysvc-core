"""``unitysvc_core.preparation``: spec files to upload payload."""

import json
import shutil
from pathlib import Path

import pytest

from unitysvc_core.preparation import (
    S3_PLACEHOLDER,
    DiskReader,
    SpecReferenceError,
    content_key,
    prepare_member_template,
    prepare_service,
)

FIXTURES = Path(__file__).parent / "fixtures" / "preparation"
# Recorded from the unitysvc-sellers 0.3.34 upload path, which this module replaces.
EXPECTED = json.loads((FIXTURES / "expected.json").read_text())


def _payload(prepared):
    return {"provider": prepared.provider, "offering": prepared.offering, "listing": prepared.listing}


@pytest.mark.parametrize("service", ["specs/acme/alpha", "specs/acme/beta", "pooled-services/acme/pool"])
def test_payload_matches_the_old_sdk_path(service):
    prepared = prepare_service(DiskReader(FIXTURES / "catalog"), service, validate=False)

    assert _payload(prepared) == EXPECTED[service]
    referenced = set()

    def collect(node):
        if isinstance(node, dict):
            url = node.get("external_url", "")
            if url.startswith(S3_PLACEHOLDER):
                referenced.add(url.removeprefix(f"{S3_PLACEHOLDER}/"))
            for value in node.values():
                collect(value)

    collect(_payload(prepared))
    assert referenced <= set(prepared.documents)
    for key, attachment in prepared.documents.items():
        assert content_key(attachment) == key


def test_member_template_matches_the_old_sdk_path():
    reader = DiskReader(FIXTURES / "catalog")

    body = prepare_member_template(reader, "pooled-services/acme/pool/member-template", name="pool")

    assert body == EXPECTED["member_template"]


def test_markdown_assets_are_returned_before_the_file_that_links_them():
    prepared = prepare_service(DiskReader(FIXTURES / "catalog"), "specs/acme/alpha")

    names = [a.file_name for a in prepared.documents.values()]
    assert names.index("diagram.png") < names.index("guide.md")
    guide = next(a for a in prepared.documents.values() if a.file_name == "guide.md")
    assert b"(diagram.png)" not in guide.content
    assert b"[root](/pricing)" in guide.content  # a site-relative link is left alone


def test_key_for_decides_the_url():
    prepared = prepare_service(
        DiskReader(FIXTURES / "catalog"), "specs/acme/beta", key_for=lambda a: f"docs/{a.file_name}"
    )

    assert prepared.listing["documents"]["Company Logo"]["external_url"] == f"{S3_PLACEHOLDER}/docs/logo.svg"
    assert set(prepared.documents) == {"docs/logo.svg", "docs/example.py.j2"}


def _write(folder: Path, listing: dict, offering: dict | None = None, provider: dict | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in (("listing", listing), ("offering", offering or {}), ("provider", provider or {})):
        (folder / f"{name}.json").write_text(json.dumps({"name": "s", **data}))
    return folder


def _document(file_path: str, **extra) -> dict:
    return {"documents": {"D": {"file_path": file_path, **extra}}}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "secret.txt").write_text("secret")
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.mark.parametrize("ref", ["../../secret.txt", "../../absent.txt", "../../repo/../secret.txt"])
def test_a_reference_leaving_the_root_is_rejected(repo, ref):
    _write(repo / "svc", _document(ref))

    with pytest.raises(SpecReferenceError, match="outside the root"):
        prepare_service(DiskReader(repo), "svc")


def test_an_absolute_reference_is_rejected_even_inside_the_root(repo):
    (repo / "inside.txt").write_text("x")
    _write(repo / "svc", _document(str(repo / "inside.txt")))

    with pytest.raises(SpecReferenceError, match="Absolute"):
        prepare_service(DiskReader(repo), "svc")


@pytest.mark.parametrize("field", ["logo", "terms_of_service", "instance_spec"])
def test_shorthand_fields_cannot_leave_the_root(repo, field):
    _write(repo / "svc", {}, offering={field: "../../secret.txt"})

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo), "svc")


def test_a_symlink_to_a_file_outside_the_root_is_rejected(repo):
    _write(repo / "svc", _document("link.txt"))
    (repo / "svc" / "link.txt").symlink_to(repo.parent / "secret.txt")

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo), "svc")


def test_a_symlinked_directory_leading_outside_the_root_is_rejected(repo):
    _write(repo / "svc", _document("shared/secret.txt"))
    (repo / "svc" / "shared").symlink_to(repo.parent, target_is_directory=True)

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo), "svc")


@pytest.mark.parametrize("name", ["listing.json", "offering.json", "provider.json"])
def test_an_entry_file_linked_from_outside_the_root_is_rejected(repo, name):
    _write(repo / "svc", {})
    shutil.move(repo / "svc" / name, repo.parent / name)
    (repo / "svc" / name).symlink_to(repo.parent / name)

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo), "svc")


def test_a_symlink_within_the_root_is_followed(repo):
    (repo / "shared.txt").write_text("shared")
    _write(repo / "svc", _document("link.txt"))
    (repo / "svc" / "link.txt").symlink_to(repo / "shared.txt")

    prepared = prepare_service(DiskReader(repo), "svc")

    assert [a.content for a in prepared.documents.values()] == [b"shared"]


@pytest.mark.parametrize("ref", ["../../secret.txt", "{absolute}"])
def test_markdown_cannot_pull_in_files_from_outside_the_root(repo, ref):
    ref = ref.format(absolute=repo.parent / "secret.txt")
    _write(repo / "svc", _document("readme.md"))
    (repo / "svc" / "readme.md").write_text(f"[x]({ref})")

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo), "svc")


def test_a_preset_file_is_read_from_its_package(repo):
    _write(repo, {"documents": {"C": {"$doc_preset": "s3_connectivity_v1"}}})

    prepared = prepare_service(DiskReader(repo))

    [attachment] = prepared.documents.values()
    assert attachment.file_name == "connectivity-v1.py.j2"
    assert prepared.listing["documents"]["C"]["file_path"] == "connectivity-v1.py.j2"


def test_overriding_a_preset_path_does_not_keep_its_trust(repo):
    secret = str(repo.parent / "secret.txt")
    _write(repo, {"documents": {"C": {"$doc_preset": "s3_connectivity_v1", "file_path": secret}}})

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo))


def test_a_path_in_preset_meta_is_the_authors(repo):
    secret = str(repo.parent / "secret.txt")
    _write(repo, {"documents": {"C": {"$doc_preset": "s3_connectivity_v1", "meta": {"file_path": secret}}}})

    with pytest.raises(SpecReferenceError):
        prepare_service(DiskReader(repo))


def test_document_templates_are_sandboxed(repo):
    _write(repo, _document("x.txt.j2"))
    (repo / "x.txt.j2").write_text("{{ ''.__class__.__mro__[1].__subclasses__() }}")

    with pytest.raises(ValueError, match="unsafe"):
        prepare_service(DiskReader(repo))


@pytest.mark.parametrize(
    "template",
    [
        {"listing_template_file": "../../../secret.txt"},
        {"meta_doc": {"file_path": "/etc/hostname"}},
    ],
)
def test_member_template_references_are_bounded(repo, template):
    folder = repo / "pool" / "member-template"
    folder.mkdir(parents=True)
    (folder / "template.json").write_text(json.dumps(template))
    for name in ("provider", "offering", "listing"):
        (folder / f"{name}.json.j2").write_text("{}")

    with pytest.raises(SpecReferenceError):
        prepare_member_template(DiskReader(repo), "pool/member-template", name="pool")


def test_checks_are_returned_with_the_payload(repo):
    _write(repo, {})

    prepared = prepare_service(DiskReader(repo))

    assert set(prepared.errors) == {"provider", "offering", "listing"}
    assert prepared.errors["offering"]
    assert prepare_service(DiskReader(repo), validate=False).errors == {}


@pytest.mark.parametrize(
    "extra, message",
    [(None, "No offering file"), ("offering.toml", "Multiple offering files")],
)
def test_entry_files_must_be_one_of_each(repo, extra, message):
    _write(repo, {})
    if extra:
        (repo / extra).write_text('name = "s"\n')
    else:
        (repo / "offering.json").unlink()

    with pytest.raises(ValueError, match=message):
        prepare_service(DiskReader(repo))


def test_a_complete_service_passes_the_checks(tmp_path):
    shutil.copytree(FIXTURES / "valid", tmp_path, dirs_exist_ok=True)

    prepared = prepare_service(DiskReader(tmp_path), "svc")

    assert prepared.errors == {"provider": [], "offering": [], "listing": []}


def test_checks_read_document_content_through_the_reader(tmp_path):
    shutil.copytree(FIXTURES / "valid", tmp_path, dirs_exist_ok=True)
    (tmp_path / "docs" / "check.py.j2").write_text("print('no parameter here')\n")

    prepared = prepare_service(DiskReader(tmp_path), "svc")

    assert any("zip" in error for error in prepared.errors["offering"] + prepared.errors["listing"])
