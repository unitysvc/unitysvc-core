"""Record what the platform's template renderer produces, as parity fixtures.

    python scripts/generate_render_parity_fixtures.py <unitysvc checkout>/backend/app/core/form_render.py

Loads the backend's ``form_render.py`` from the given path (with stubs for its
application imports), runs every case below through it and writes the results to
``tests/fixtures/template_render_parity.json``. ``tests/test_template_render.py``
then holds this package's renderer to them.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel

from unitysvc_core.models import ProviderData, ServiceListingData, ServiceOfferingData

OUTPUT = Path(__file__).parent.parent / "tests" / "fixtures" / "template_render_parity.json"
NOW = "2026-01-02T03:04:05+00:00"

SELLER = {
    "name": "acme-ai",
    "display_name": "ACME AI",
    "contact_email": "ops@acme.ai",
    "secondary_contact_email": None,
    "homepage": "https://acme.ai",
    "description": 'Acme "AI" <services> & more',
}

PROVIDER = """{"name": "{{ seller.name }}", "display_name": "{{ seller.display_name }}",
 "contact_email": "{{ seller.contact_email }}", "homepage": "{{ seller.homepage }}",
 "description": {{ seller.description | tojson }}}
"""
OFFERING = """{
  "name": "{{ model }}",
  "service_type": "llm",
  "summary": "Model {{ model }} {{ label }}.",
  "description": {{ (notes or "No notes.") | tojson }},
  "upstream_access_config": {
    "{{ channel }}": {"access_method": "http", "base_url": "{{ base_url.rstrip('/') ~ '/v1' }}",
      "api_key": "${ secrets.{{ secret }} }", "routing_key": {"model": "{{ model }}"}}
  }
}
"""
LISTING = """{% set parts = model.split('/') -%}
{
  "name": "{{ model | slugify }}",
  "display_name": "{{ parts[1] if parts | length >= 2 else model }}",
  "time_created": "{{ time_created }}",
  {%- if pooled_service is defined %}
  "list_price": {{ pooled_service.list_price | tojson }},
  {%- endif %}
  "documents": {"Connectivity test": {"$doc_preset": "llm_connectivity"}}
}
"""
SCHEMA = {
    "type": "object",
    "properties": {
        "model": {"type": "string", "default": "acme/model:1b"},
        "label": {"type": "string", "default": "{{ seller.display_name }}"},
        "notes": {"type": ["string", "null"], "default": None},
        "base_url": {"type": "string", "default": "https://api.example.com/"},
        "secret": {"type": "string", "format": "secret", "default": "UPSTREAM_API_KEY"},
    },
}
TEMPLATE = {
    "parameter_schema": SCHEMA,
    "constants": {"channel": "Upstream API"},
    "provider_template": PROVIDER,
    "offering_template": OFFERING,
    "listing_template": LISTING,
}
PLATFORM_SERVICE = {"id": None, "name": "labs/x", "display_name": "X", "list_price": {"type": "constant", "price": "1"}}

RENDER_CASES: dict[str, dict] = {
    "defaults": {},
    "supplied values are data, not templates": {"parameters": {"label": "{{ literal }}", "model": "My Model!"}},
    "constants win over parameters": {"parameters": {"channel": "Sneaky"}},
    "member template": {"platform_service": PLATFORM_SERVICE},
    "undefined variable": {"template": {"offering_template": '{"name": "{{ nope }}"}'}},
    "undefined attribute": {"template": {"offering_template": '{"name": "{{ seller.nope }}"}'}},
    "whitespace is not trimmed": {
        "template": {"offering_template": '{"service_type": "llm", "name": "a{% if true %}\nb{% endif %}"}'}
    },
    "invalid json": {"template": {"listing_template": "{{ model }}: no"}},
    "not an object": {"template": {"listing_template": "[]"}},
    "schema invalid": {"template": {"provider_template": '{"name": "a", "contact_email": "no"}'}},
}

# Template bodies the renderer must refuse, or accept, exactly as the platform does.
BODIES = [
    "{{ cycler.__init__.__globals__.os.getpid() }}",
    "{{ ''.__class__.__mro__ }}",
    "{% for i in x %}{% endfor %}",
    "{% macro f() %}x{% endmacro %}{{ f() }}",
    "{% include 'a' %}",
    "{% set a %}b{% endset %}",
    "{{ 1 + 2 }}",
    "{{ x[-1] }}",
    "{{ 'x' * 1000000000 }}",
    "{{ dict(a=1) }}",
    "{{ d.get('a') }}",
    "{% set _ = d.update({}) %}",
    "{{ x | join(',') }}",
    "{{ x | select('odd') | list }}",
    "{% set a = 'xx' %}" + "{% set a = a ~ a %}" * 20 + "{{ a }}",
    "{{ 'abc' | replace('', 'z') }}",
    "".join(f"{{% set v{i} = 'x' %}}" for i in range(33)),
    "{{ 'abc'.split('') }}",
    "{{ 'a-b' | replace('-', '_', -1) }}",
    "{{ (missing | default('Z')) | lower }} {{ d | tojson }} {{ x[1:] | length }}",
    "{{ 'broken' ",
]
BODY_CONTEXT = {"x": [1, 2], "d": {"a": 1}}

PARAMETER_CASES = [
    {},
    {"model": "ok"},
    {"bogus": 1},
    {"model": 42},
    {"secret": "sk-live-123"},
    {"secret": "${ secrets.MY_KEY }"},
    {"secret": "MY_KEY"},
    {"secret": ""},
]


class _ServiceDataInput(BaseModel):
    provider_data: ProviderData
    offering_data: ServiceOfferingData
    listing_data: ServiceListingData


def _stub(name: str, **attributes: object) -> None:
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules[name] = module


def load_backend(path: Path):
    for package in ("app", "app.core", "app.models", "sqlalchemy", "sqlalchemy.orm"):
        _stub(package)
    _stub("sqlalchemy.orm.attributes", set_committed_value=setattr)
    _stub("app.core.account_name", shown_name=lambda display, name, fallback: display or name or fallback)
    _stub("app.models.secret", SECRET_NAME_PATTERN=r"^[A-Z_][A-Z0-9_]*$")
    _stub("app.models.seller", Seller=types.SimpleNamespace)
    _stub("app.models.service_data", ServiceDataInput=_ServiceDataInput)
    _stub("app.models.service_template", ServiceTemplate=types.SimpleNamespace)
    spec = importlib.util.spec_from_file_location("backend_form_render", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(path: Path) -> None:
    backend = load_backend(path)
    seller = types.SimpleNamespace(**SELLER)
    now = datetime.fromisoformat(NOW).astimezone(UTC)

    renders = []
    for name, case in RENDER_CASES.items():
        spec = {**TEMPLATE, **case.get("template", {})}
        template = types.SimpleNamespace(**spec)
        record = {
            "name": name,
            "template": spec,
            "parameters": case.get("parameters", {}),
            "platform_service": case.get("platform_service"),
        }
        kwargs = {"now": now, "platform_service": record["platform_service"]}
        try:
            backend.render_service_data(template, record["parameters"], seller, **kwargs)
            context = backend.build_render_context(template, record["parameters"], seller, **kwargs)
            record["data"] = {
                f"{kind}_data": backend._render_json_body(
                    getattr(template, f"{kind}_template"), context, what=f"{kind}_template"
                )
                for kind in ("provider", "offering", "listing")
            }
        except backend.FormRenderError as exc:
            # Model validation messages name the backend's wrapper model.
            message = str(exc)
            prefix = "rendered service data failed validation"
            record["error"] = prefix if message.startswith(prefix) else message
        renders.append(record)

    bodies = []
    for body in BODIES:
        try:
            bodies.append({"body": body, "output": backend._render_string(body, BODY_CONTEXT, what="t")})
        except backend.FormRenderError as exc:
            bodies.append({"body": body, "error": str(exc)})

    template = types.SimpleNamespace(**TEMPLATE)
    parameters = [{"parameters": p, "problems": backend.validate_parameters(template, p)} for p in PARAMETER_CASES]

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    fixtures = {
        "now": NOW,
        "seller": SELLER,
        "renders": renders,
        "body_context": BODY_CONTEXT,
        "bodies": bodies,
        "parameter_template": TEMPLATE,
        "parameters": parameters,
    }
    OUTPUT.write_text(json.dumps(fixtures, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUTPUT}: {len(renders)} renders, {len(bodies)} bodies, {len(parameters)} parameter sets")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
