"""A template kept as a directory in a seller repository (unitysvc#3377).

::

    templates/<name>/              # or templates/ itself
        provider.json              # static provider definition
        offering.json.j2
        listing.json.j2
        parameter_schema.json      # every parameter declared, each with a default

A service is a *param file* ``specs/<provider>/<name>.json``. Its path gives the
service name: ``name`` and ``service_name`` are ``<provider>/<name>`` and
``provider_name`` is ``<provider>``. A template that uses these declares them in
``parameter_schema.json`` like any other parameter.

Rendering is the platform's (:mod:`unitysvc_core.template_render`), plus the
rule that a seller template cannot attach files.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .template_render import (
    FormRenderError,
    TemplateSpec,
    check_no_local_attachments,
    check_parameter_defaults,
    check_template_body,
    render_service_data,
    synthetic_seller_context,
    validate_parameter_schema_defaults,
    validate_parameters,
)
from .utils import DEFAULT_PRESET_FNS, expand_presets

PARAMETER_SCHEMA_FILE = "parameter_schema.json"
_BODY_FILES = {
    "provider_template": "provider.json",
    "offering_template": "offering.json.j2",
    "listing_template": "listing.json.j2",
}
# Listing/offering/provider shorthands that upload turns into a file attachment
# when the value is a local path.
_CONVENIENCE_FILE_FIELDS = ("logo", "terms_of_service", "instance_spec")


def path_derived_parameters(service_name: str) -> dict[str, str]:
    """The parameters a param file's path provides."""
    return {"name": service_name, "service_name": service_name, "provider_name": service_name.split("/")[0]}


def local_parameters(template: TemplateSpec, service_name: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    """The parameters of one param file, as sent to the platform.

    Path-derived values are added only where the schema declares them; values in
    the param file win.
    """
    declared = (template.parameter_schema or {}).get("properties", {})
    derived = {k: v for k, v in path_derived_parameters(service_name).items() if k in declared}
    return {**derived, **parameters}


def _read_bodies(template_dir: Path) -> dict[str, str]:
    missing = [name for name in _BODY_FILES.values() if not (template_dir / name).is_file()]
    if missing:
        raise FormRenderError(f"missing template file(s): {', '.join(missing)}")
    return {key: (template_dir / name).read_text(encoding="utf-8") for key, name in _BODY_FILES.items()}


def _read_parameter_schema(template_dir: Path) -> dict[str, Any]:
    path = template_dir / PARAMETER_SCHEMA_FILE
    if not path.is_file():
        raise FormRenderError(
            f"missing {PARAMETER_SCHEMA_FILE} — declare every parameter the template takes, each with a default"
        )
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise FormRenderError(f"{PARAMETER_SCHEMA_FILE}: not valid JSON — {e}") from e
    if not isinstance(schema, dict):
        raise FormRenderError(f"{PARAMETER_SCHEMA_FILE}: must be a JSON object")
    try:
        return validate_parameter_schema_defaults(schema)
    except ValueError as e:
        raise FormRenderError(f"{PARAMETER_SCHEMA_FILE}: {e}") from e


def load_local_template(template_dir: Path) -> TemplateSpec:
    """Load a template directory; raises FormRenderError if it is incomplete."""
    schema = _read_parameter_schema(template_dir)
    bodies = _read_bodies(template_dir)
    return TemplateSpec(
        parameter_schema=schema,
        provider_template=bodies["provider_template"],
        offering_template=bodies["offering_template"],
        listing_template=bodies["listing_template"],
    )


def _check_convenience_fields(data: Mapping[str, Any]) -> None:
    for kind, document in data.items():
        for field_name in _CONVENIENCE_FILE_FIELDS:
            value = document.get(field_name)
            if isinstance(value, str) and value and not value.startswith(("http://", "https://")):
                raise FormRenderError(
                    f"{kind}.{field_name}: templates cannot attach files — use a URL or a $..._preset, not {value!r}"
                )


def _check_presets(node: Any, path: str) -> None:
    """Refuse a preset reference that cannot be expanded. ``node`` is not changed."""
    if isinstance(node, dict):
        if any(key.startswith("$") and key[1:] in DEFAULT_PRESET_FNS for key in node):
            try:
                expand_presets(node)
            except Exception as exc:  # noqa: BLE001 — each preset raises its own kind
                raise FormRenderError(f"{path}: unusable preset reference — {exc}") from exc
            return
        for key, value in node.items():
            _check_presets(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _check_presets(value, f"{path}[{index}]")


def render_local_service(template: TemplateSpec, parameters: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Render and check one parameter set of a seller template."""
    data = render_service_data(template, parameters, synthetic_seller_context())
    check_no_local_attachments(data)
    _check_convenience_fields(data)
    for key, value in data.items():
        _check_presets(value, key.removesuffix("_data"))
    return data


def validate_local_template(
    template_dir: Path,
    services: Mapping[str, tuple[str, Mapping[str, Any]]] | None = None,
) -> list[str]:
    """Every reason the platform would refuse this template or its services.

    ``services`` maps a label (used in messages) to
    ``(service_name, parameters)``. The template is rendered with defaults
    only and once per service, and must produce a single ``service_type``.
    Identical problems are reported once, with the services that have them.
    """
    try:
        template = load_local_template(template_dir)
    except FormRenderError as exc:
        errors = [str(exc)]
        # Without a usable schema nothing can be rendered, but the bodies can
        # still be checked against the template language.
        for name in _BODY_FILES.values():
            path = template_dir / name
            if not path.is_file():
                continue
            try:
                check_template_body(path.read_text(encoding="utf-8"), what=name)
            except FormRenderError as body_error:
                errors.append(str(body_error))
        return errors

    problems: dict[str, list[str]] = {}
    service_types: dict[str, str] = {}

    def attempt(label: str, parameters: dict[str, Any]) -> None:
        try:
            data = render_local_service(template, parameters)
        except FormRenderError as exc:
            problems.setdefault(str(exc), []).append(label)
            return
        service_type = data["offering_data"].get("service_type")
        if service_type:
            service_types.setdefault(str(service_type), label)
        else:
            problems.setdefault("offering_template: no service_type", []).append(label)

    try:
        check_parameter_defaults(template)
    except FormRenderError as exc:
        problems.setdefault(str(exc), []).append("default parameters")
    attempt("default parameters", {})
    for label, (service_name, parameters) in (services or {}).items():
        values = local_parameters(template, service_name, parameters)
        try:
            invalid = validate_parameters(template, values)
        except Exception as exc:  # noqa: BLE001 — a malformed property schema
            invalid = [f"{PARAMETER_SCHEMA_FILE}: {exc}"]
        for message in invalid:
            problems.setdefault(message, []).append(label)
        if not invalid:
            attempt(label, values)

    errors = []
    for message, labels in problems.items():
        shown = ", ".join(labels[:3]) + (f" and {len(labels) - 3} more" if len(labels) > 3 else "")
        errors.append(f"{message} (in {shown})")
    if len(service_types) > 1:
        found = ", ".join(f"{t!r} ({label})" for t, label in sorted(service_types.items()))
        errors.append(f"a template must produce one service_type, found {found}")
    return errors
