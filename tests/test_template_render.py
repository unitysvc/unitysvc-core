"""The shared template renderer (unitysvc#3377).

The parity fixtures hold what the platform's ``form_render.py`` produced; see
``scripts/generate_render_parity_fixtures.py``.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import jinja2
import pytest
from unitysvc_data import list_presets

from unitysvc_core import template_render
from unitysvc_core.local_template import (
    load_local_template,
    local_parameters,
    render_local_service,
    validate_local_template,
)
from unitysvc_core.template_render import (
    FormRenderError,
    TemplateSpec,
    _render_string,
    check_no_local_attachments,
    check_template_body,
    expand_doc_presets,
    merge_mappings,
    render_service_data,
    synthetic_seller_context,
    validate_parameters,
    validate_template_renderable,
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


@pytest.mark.parametrize(
    "prop",
    [
        {"type": "integer", "default": "m"},
        # Only wrong once the expression is evaluated against the seller.
        {"type": "integer", "default": "{{ seller.contact_email }}"},
        {"type": "string", "maxLength": 3, "default": "{{ seller.contact_email }}"},
        {"type": "nonsense", "default": "m"},
    ],
)
def test_defaults_must_satisfy_the_schema(tmp_path: Path, prop: dict) -> None:
    schema = {**SCHEMA, "properties": {**SCHEMA["properties"], "model": prop}}
    directory = _template(tmp_path / "t", parameter_schema__json=json.dumps(schema))
    errors = validate_local_template(directory)
    assert any("model" in e or "nonsense" in e for e in errors), errors


def test_a_seller_dependent_default_that_fits_is_accepted(tmp_path: Path) -> None:
    prop = {"type": "string", "pattern": "@", "default": "{{ seller.contact_email }}"}
    schema = {**SCHEMA, "properties": {**SCHEMA["properties"], "model": prop}}
    offering = OFFERING.replace("{{ model }}", "m")
    directory = _template(tmp_path / "t", parameter_schema__json=json.dumps(schema), offering__json__j2=offering)
    assert validate_local_template(directory) == []


def test_every_render_needs_a_service_type(tmp_path: Path) -> None:
    offering = '{"name": "{{ model }}", "summary": "s", "description": "d"}'
    errors = validate_local_template(_template(tmp_path / "t", offering__json__j2=offering))
    assert errors == ["offering_template: no service_type (in default parameters)"]


def test_one_service_without_a_service_type_is_reported(tmp_path: Path) -> None:
    offering = (
        '{"name": "{{ model }}", {% if model != "x" %}"service_type": "llm",{% endif %}'
        ' "summary": "s", "description": "d"}'
    )
    services = {"a": ("acme/a", {"model": "y"}), "b": ("acme/b", {"model": "x"})}
    errors = validate_local_template(_template(tmp_path / "t", offering__json__j2=offering), services)
    assert errors == ["offering_template: no service_type (in b)"]


@pytest.mark.parametrize("sentinel", ["$doc_preset", "$file_preset"])
def test_an_unknown_preset_is_reported(tmp_path: Path, sentinel: str) -> None:
    listing = json.dumps({"name": "{{ service_name }}", "documents": {"D": {sentinel: "no_such_preset"}}})
    errors = validate_local_template(_template(tmp_path / "t", listing__json__j2=listing))
    assert len(errors) == 1 and "listing.documents.D" in errors[0], errors
    assert "no_such_preset" in errors[0] and "default parameters" in errors[0]


def test_known_presets_stay_as_written(tmp_path: Path) -> None:
    name = list_presets()[0][0]
    listing = json.dumps({"name": "{{ service_name }}", "documents": {"D": {"$doc_preset": name}}})
    directory = _template(tmp_path / "t", listing__json__j2=listing)
    assert validate_local_template(directory) == []
    data = render_local_service(load_local_template(directory), {})
    assert data["listing_data"]["documents"]["D"] == {"$doc_preset": name}


@pytest.mark.parametrize("name", ["pooled_service", "platform_service"])
def test_a_default_can_read_the_pooled_service(tmp_path: Path, name: str) -> None:
    schema = {**SCHEMA, "properties": {**SCHEMA["properties"], "model": {"type": "string", "default": "x"}}}
    schema["properties"]["model"]["default"] = "{{ " + name + ".name }}"
    template = load_local_template(_template(tmp_path / "t", parameter_schema__json=json.dumps(schema)))
    data = validate_template_renderable(template, platform_service={"name": "pool"})
    assert data["offering_data"]["name"] == "pool"


def _with_model(tmp_path: Path, prop: dict, **extra: object) -> Path:
    schema = {**SCHEMA, "properties": {**SCHEMA["properties"], "model": prop}, **extra}
    return _template(tmp_path / "t", parameter_schema__json=json.dumps(schema))


def test_a_local_reference_is_followed(tmp_path: Path) -> None:
    directory = _with_model(
        tmp_path, {"$ref": "#/$defs/modelName", "default": "m"}, **{"$defs": {"modelName": {"type": "string"}}}
    )
    assert validate_local_template(directory, {"a": ("acme/a", {"model": "y"})}) == []
    [error] = validate_local_template(directory, {"a": ("acme/a", {"model": 1})})
    assert "'model'" in error and "(in a)" in error


def test_a_default_is_checked_through_its_reference(tmp_path: Path) -> None:
    directory = _with_model(
        tmp_path, {"$ref": "#/$defs/count", "default": "m"}, **{"$defs": {"count": {"type": "integer"}}}
    )
    errors = validate_local_template(directory)
    assert any("invalid parameter defaults" in e and "'model'" in e for e in errors), errors


@pytest.mark.parametrize(
    ("prop", "extra", "expected"),
    [
        ({"$ref": "https://example.com/s.json", "default": "m"}, {}, "only references within"),
        ({"$ref": "#/$defs/missing", "default": "m"}, {}, "model"),
        ({"$ref": "#/$defs/key", "default": ""}, {"$defs": {"key": {"format": "secret"}}}, "secret"),
    ],
)
def test_unsupported_references_are_reported(tmp_path: Path, prop: dict, extra: dict, expected: str) -> None:
    errors = validate_local_template(_with_model(tmp_path, prop, **extra), {"a": ("acme/a", {"model": "y"})})
    assert any(expected in e for e in errors), errors


def test_the_schema_is_checked_once_for_many_services(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    real = template_render._check_references
    monkeypatch.setattr(template_render, "_check_references", lambda s: (calls.append(1), real(s)))
    template_render._compiled_validator.cache_clear()
    properties = {f"p{i}": {"type": "string", "default": "x"} for i in range(30)}
    template = TemplateSpec(
        parameter_schema={"type": "object", "properties": properties},
        provider_template="",
        offering_template="",
        listing_template="",
    )
    for _ in range(3):
        assert validate_parameters(template, {key: "y" for key in properties}) == []
    assert len(calls) == 1
    [error] = validate_parameters(template, {"p7": 1})
    assert error.startswith("parameter 'p7':")


def _render(source: str, context: dict) -> str:
    check_template_body(source, what="offering_template")
    return template_render._render_string(source, context, what="offering_template")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("{{ a | merge(b) | tojson }}", '{"x": 1, "y": 3, "z": 4}'),
        ('{{ a | merge(b, {"x": 9}) | tojson }}', '{"x": 9, "y": 3, "z": 4}'),
        ("{{ {} | merge(a) | tojson }}", '{"x": 1, "y": 2}'),
        ('{{ (a | merge(b))["z"] }}', "4"),
        ('{{ (a | merge(b))["nope"] | default("none") }}', "none"),
    ],
)
def test_merge(source: str, expected: str) -> None:
    assert _render(source, {"a": {"x": 1, "y": 2}, "b": {"y": 3, "z": 4}}) == expected


def test_merge_leaves_its_inputs_alone() -> None:
    a, b = {"x": 1}, {"x": 2}
    _render("{% set c = a | merge(b) %}{{ c.x }}", {"a": a, "b": b})
    assert (a, b) == ({"x": 1}, {"x": 2})


@pytest.mark.parametrize("source", ["{{ a | merge(1) }}", "{{ 'text' | merge(a) }}", "{{ a | merge([1]) }}"])
def test_merge_takes_only_mappings(source: str) -> None:
    with pytest.raises(FormRenderError, match="merge"):
        _render(source, {"a": {"x": 1}})


def test_merge_of_a_missing_value_is_a_missing_variable() -> None:
    with pytest.raises(FormRenderError, match="missing template variable"):
        _render("{{ a | merge(nope) }}", {"a": {}})


def test_merge_is_bounded() -> None:
    big = {str(i): i for i in range(3000)}
    other = {f"k{i}": i for i in range(3000)}
    with pytest.raises(FormRenderError, match="more than"):
        _render("{{ a | merge(b) | length }}", {"a": big, "b": other})


def test_merge_mappings_in_another_environment() -> None:
    env = jinja2.Environment()  # lenient about undefined names, unlike the renderer
    env.filters["merge"] = merge_mappings

    assert env.from_string("{{ {'x': 1} | merge({'x': 2}) }}").render() == "{'x': 2}"
    with pytest.raises(jinja2.UndefinedError):
        env.from_string("{{ {} | merge(nope) }}").render()
    with pytest.raises(jinja2.TemplateRuntimeError, match="merge takes mappings"):
        env.from_string("{{ {} | merge(1) }}").render()
