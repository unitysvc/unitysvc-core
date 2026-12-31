"""The shared template renderer (unitysvc#3377).

The parity fixtures hold what the platform's ``form_render.py`` produced; see
``scripts/generate_render_parity_fixtures.py``.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from unitysvc_core.local_template import load_local_template, local_parameters, validate_local_template
from unitysvc_core.template_render import (
    FormRenderError,
    TemplateSpec,
    _render_string,
    check_no_local_attachments,
    expand_doc_presets,
    render_service_data,
    synthetic_seller_context,
    validate_parameters,
)

FIXTURES = json.loads((Path(__file__).parent / "fixtures" / "template_render_parity.json").read_text("utf-8"))


@pytest.mark.parametrize("case", FIXTURES["renders"], ids=lambda c: c["name"])
def test_render_matches_the_platform(case: dict) -> None:
    arguments = (TemplateSpec(**case["template"]), case["parameters"], FIXTURES["seller"])
    kwargs = {"now": datetime.fromisoformat(FIXTURES["now"]), "platform_service": case["platform_service"]}
    if "data" in case:
        assert render_service_data(*arguments, **kwargs) == case["data"]
        return
    with pytest.raises(FormRenderError) as raised:
        render_service_data(*arguments, **kwargs)
    assert str(raised.value).startswith(case["error"])


@pytest.mark.parametrize("case", FIXTURES["bodies"], ids=lambda c: c["body"][:50])
def test_template_language_matches_the_platform(case: dict) -> None:
    if "output" in case:
        assert _render_string(case["body"], FIXTURES["body_context"], what="t") == case["output"]
        return
    with pytest.raises(FormRenderError) as raised:
        _render_string(case["body"], FIXTURES["body_context"], what="t")
    assert str(raised.value) == case["error"]


@pytest.mark.parametrize("case", FIXTURES["parameters"], ids=lambda c: str(c["parameters"]))
def test_parameter_validation_matches_the_platform(case: dict) -> None:
    template = TemplateSpec(**FIXTURES["parameter_template"])
    assert validate_parameters(template, case["parameters"]) == case["problems"]


@pytest.mark.parametrize(
    "document",
    [
        {"documents": {"a": {"file_path": "/etc/passwd"}}},
        {"documents": {"a": {"$doc_preset": "llm_connectivity", "file_content": "x"}}},
        {"documents": [{"file_path": "relative.md"}]},
    ],
)
def test_templates_cannot_attach_files(document: dict) -> None:
    with pytest.raises(FormRenderError, match="cannot attach files"):
        check_no_local_attachments(document)


def test_presets_and_urls_are_not_attachments() -> None:
    document = {"documents": {"a": {"$doc_preset": "llm_connectivity"}, "b": {"external_url": "https://x.test"}}}
    check_no_local_attachments(document)
    assert expand_doc_presets(document)["documents"]["a"]["file_content"]


# --- local layout ------------------------------------------------------------

PROVIDER = {"name": "acme", "contact_email": "a@acme.com", "homepage": "https://acme.com"}
OFFERING = '{"name": "{{ model }}", "service_type": "{{ kind }}", "summary": "s", "description": "d"}'
LISTING = '{"name": "{{ service_name }}"}'
SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "default": "llm"},
        "model": {"type": "string", "default": "m"},
        "service_name": {"type": "string", "default": "acme/m"},
    },
}


def _template(path: Path, **files: str | None) -> Path:
    contents = {
        "provider.json": json.dumps(PROVIDER),
        "offering.json.j2": OFFERING,
        "listing.json.j2": LISTING,
        "parameter_schema.json": json.dumps(SCHEMA),
        **{name.replace("__", "."): body for name, body in files.items()},
    }
    path.mkdir(parents=True, exist_ok=True)
    for name, body in contents.items():
        if body is not None:
            (path / name).write_text(body, encoding="utf-8")
    return path


def test_local_template_renders_with_path_derived_names(tmp_path: Path) -> None:
    directory = _template(tmp_path / "t")
    template = load_local_template(directory)
    values = local_parameters(template, "acme/chat", {"model": "x"})
    # Only declared path-derived names are sent.
    assert values == {"service_name": "acme/chat", "model": "x"}
    data = render_service_data(template, values, synthetic_seller_context())
    assert data["listing_data"]["name"] == "acme/chat"
    assert data["provider_data"] == PROVIDER
    assert validate_local_template(directory, {"a": ("acme/chat", {"model": "x"})}) == []


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"parameter_schema__json": None}, "missing parameter_schema.json"),
        ({"parameter_schema__json": "[]"}, "must be a JSON object"),
        ({"parameter_schema__json": '{"properties": {"model": {}}}'}, "missing defaults: ['model']"),
        ({"provider__json": None}, "missing template file(s): provider.json"),
        ({"offering__json__j2": "{{ nope }}"}, "missing template variable"),
        ({"listing__json__j2": '{"documents": {"a": {"file_path": "x.sh"}}}'}, "cannot attach files"),
        ({"listing__json__j2": '{"logo": "logo.png"}'}, "cannot attach files"),
    ],
)
def test_local_template_problems(tmp_path: Path, files: dict, expected: str) -> None:
    errors = validate_local_template(_template(tmp_path / "t", **files))
    assert any(expected in error for error in errors), errors


def test_constructs_are_reported_without_a_schema(tmp_path: Path) -> None:
    directory = _template(
        tmp_path / "t", parameter_schema__json=None, offering__json__j2="{% for a in b %}{% endfor %}"
    )
    errors = validate_local_template(directory)
    assert any("For is not allowed" in error for error in errors), errors


def test_service_problems_are_grouped(tmp_path: Path) -> None:
    services = {f"s{i}": (f"acme/s{i}", {"bogus": 1}) for i in range(5)}
    errors = validate_local_template(_template(tmp_path / "t"), services)
    assert len(errors) == 1
    assert errors[0].startswith("unknown parameter(s) ['bogus']")
    assert errors[0].endswith("(in s0, s1, s2 and 2 more)")


def test_one_service_type_per_template(tmp_path: Path) -> None:
    services = {"a": ("acme/a", {"kind": "embedding"})}
    errors = validate_local_template(_template(tmp_path / "t"), services)
    assert any("one service_type" in error for error in errors), errors
