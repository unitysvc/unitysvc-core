"""The service template renderer, shared by the platform and the seller tools.

A template is three Jinja2 bodies (provider / offering / listing), a
``parameter_schema`` and fixed ``constants``. It is rendered into provider,
offering and listing documents from:

    context = resolved parameters  (supplied, defaults filled)
            ∪ template.constants   (fixed; wins over parameters)
            ∪ derived              (seller.*, time_created, and for a member
                                    template platform_service.*)

``StrictUndefined``: a missing variable is an error, never a silent blank.
Bodies are limited to a small, size-checked subset of Jinja, because sellers
author them and the platform renders them (unitysvc#2569, #3377).
``$doc_preset`` / ``$file_preset`` references stay intact in the output.

The local directory layout of a template is loaded and checked by
:mod:`unitysvc_core.local_template`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import jinja2
import jinja2.compiler
import jinja2.exceptions
import jinja2.nodes
import jinja2.sandbox
import jsonschema

from .models import ProviderData, ServiceListingData, ServiceOfferingData
from .utils import expand_presets

# A secret-typed parameter holds a secret NAME from the seller's secret store.
SECRET_NAME_PATTERN = r"^[A-Z_][A-Z0-9_]*$"

# Reserved context names the engine owns; parameters and constants must not
# shadow them.
RESERVED_CONTEXT_KEYS = frozenset({"seller", "time_created", "pooled_service", "platform_service"})


class TemplateSource(Protocol):
    """What the renderer reads from a template (a record or a local directory)."""

    @property
    def parameter_schema(self) -> dict[str, Any] | None: ...
    @property
    def constants(self) -> dict[str, Any] | None: ...
    @property
    def provider_template(self) -> str: ...
    @property
    def offering_template(self) -> str: ...
    @property
    def listing_template(self) -> str: ...


@dataclass
class TemplateSpec:
    """A plain :class:`TemplateSource`."""

    provider_template: str
    offering_template: str
    listing_template: str
    parameter_schema: dict[str, Any] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=dict)


# Template bodies are no longer admin-only — a trusted/partner seller publishes
# the member template of its platform service (#2569), and the backend renders
# it. Blocking dangerous constructs one by one is a losing game, so bodies are
# limited to the small subset of Jinja that real templates use (every admin-data
# and platform-service template ever committed fits it), checked statically
# before rendering by ``_check_template_language``:
#
# - output, ``{% if %}``, ``{% set %}``, conditional expressions, comparisons,
#   ``and``/``or``/``not``, ``is`` tests, attribute/item access and slices,
#   list/tuple/dict literals, and ``~`` concatenation;
# - the filters in ``_ALLOWED_FILTERS`` and the methods in ``_ALLOWED_METHODS``.
#
# Not allowed: loops, macros, includes/imports, arithmetic and ``%``
# formatting, any other method or function call. Nothing can repeat or
# multiply a value except ``~`` and ``replace``, which are size-checked
# (``merge`` only unites mappings and is capped in keys)
# (``_TemplateSandbox.bounded_join``, ``_bounded_replace``), and the output is
# streamed against ``MAX_TEMPLATE_BODY_CHARS``. The sandbox itself still
# refuses attribute access into Python internals.

# Upper bound on one template body, on any one value it builds, and on its
# rendered output: no real offering/listing/provider body comes close.
MAX_TEMPLATE_BODY_CHARS = 256 * 1024
_MAX_ASSIGNMENTS = 32
_MAX_MERGED_KEYS = 4096

_ALLOWED_NODES: tuple[type[jinja2.nodes.Node], ...] = (
    jinja2.nodes.Template,
    jinja2.nodes.Output,
    jinja2.nodes.TemplateData,
    jinja2.nodes.If,
    jinja2.nodes.Assign,
    jinja2.nodes.Name,
    jinja2.nodes.Const,
    jinja2.nodes.Getattr,
    jinja2.nodes.Getitem,
    jinja2.nodes.Slice,
    jinja2.nodes.Filter,
    jinja2.nodes.Test,
    jinja2.nodes.Call,
    jinja2.nodes.Keyword,
    jinja2.nodes.CondExpr,
    jinja2.nodes.Compare,
    jinja2.nodes.Operand,
    jinja2.nodes.And,
    jinja2.nodes.Or,
    jinja2.nodes.Not,
    jinja2.nodes.Concat,
    jinja2.nodes.List,
    jinja2.nodes.Tuple,
    jinja2.nodes.Dict,
    jinja2.nodes.Pair,
)
_ALLOWED_FILTERS = frozenset(
    {
        "tojson",
        "default",
        "d",
        "length",
        "count",
        "lower",
        "upper",
        "trim",
        "slugify",
        "replace",
        "string",
        "merge",
    }
)
_ALLOWED_TESTS = frozenset(
    {
        "defined",
        "undefined",
        "none",
        "string",
        "number",
        "mapping",
        "sequence",
        "boolean",
        "true",
        "false",
        "eq",
        "ne",
        "in",
    }
)
# Methods on strings whose output is bounded by their input.
_ALLOWED_METHODS = frozenset(
    {
        "split",
        "rsplit",
        "startswith",
        "endswith",
        "lower",
        "upper",
        "strip",
        "lstrip",
        "rstrip",
    }
)


class _TemplateSandbox(jinja2.sandbox.ImmutableSandboxedEnvironment):
    def call(
        __self,  # noqa: N805 — Jinja's own signature (avoids kwarg clashes)
        __context: Any,
        __obj: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """The language check allows only ``_ALLOWED_METHODS`` by name; also
        require the receiver to be a string, so a same-named method on any
        other object is never called."""
        if not (
            isinstance(getattr(__obj, "__self__", None), str) and getattr(__obj, "__name__", None) in _ALLOWED_METHODS
        ):
            raise jinja2.exceptions.SecurityError("only string methods may be called in templates")
        return super().call(__context, __obj, *args, **kwargs)

    def bounded_join(self, parts: Any) -> str:
        """``~`` concatenation, refused past ``MAX_TEMPLATE_BODY_CHARS``."""
        pieces = [str(p) for p in parts]
        if sum(len(p) for p in pieces) > MAX_TEMPLATE_BODY_CHARS:
            raise OverflowError("concatenation too large in template")
        return "".join(pieces)


class _BoundedCodeGenerator(jinja2.compiler.CodeGenerator):
    """Compiles ``~`` to ``environment.bounded_join`` (plain bodies: no autoescape)."""

    def visit_Concat(  # noqa: N802 — Jinja's visitor naming
        self, node: jinja2.nodes.Concat, frame: Any
    ) -> None:
        self.write("environment.bounded_join((")
        for arg in node.nodes:
            self.visit(arg, frame)
            self.write(", ")
        self.write("))")


_TemplateSandbox.code_generator_class = _BoundedCodeGenerator


def _bounded_replace(value: Any, old: str, new: str, count: int | None = None) -> str:
    """The ``replace`` filter, refused when its result would be too large.

    ``count`` is normalized once and the same value bounds the size check and
    the replacement: ``str.replace`` treats any negative count as "all".
    """
    text, old, new = str(value), str(old), str(new)
    if not old:
        raise OverflowError("replace() needs a non-empty substring in templates")
    if count is not None and (isinstance(count, bool) or not isinstance(count, int)):
        raise OverflowError("replace() count must be an integer in templates")
    occurrences = text.count(old)
    limit = occurrences if count is None or count < 0 else min(count, occurrences)
    if len(text) + limit * (len(new) - len(old)) > MAX_TEMPLATE_BODY_CHARS:
        raise OverflowError("replace() result too large in template")
    return text.replace(old, new, limit)


_env = _TemplateSandbox(undefined=jinja2.StrictUndefined)
_env.filters["replace"] = _bounded_replace


def merge_mappings(value: Any, *others: Any) -> dict[Any, Any]:
    """``a | merge(b, c)``: a new mapping of all their keys; later ones win.

    Shallow, and the inputs are left as they are. It stands in for the ``dict``
    calls and methods the language refuses.

    Public so that other renderers of service templates (the seller tools) can
    register this same filter: ``env.filters["merge"] = merge_mappings``.
    """
    result: dict[Any, Any] = {}
    for mapping in (value, *others):
        if isinstance(mapping, jinja2.Undefined):
            mapping._fail_with_undefined_error()
        if not isinstance(mapping, Mapping):
            raise jinja2.exceptions.TemplateRuntimeError(f"merge takes mappings, not {type(mapping).__name__}")
        result.update(mapping)
        if len(result) > _MAX_MERGED_KEYS:
            raise jinja2.exceptions.TemplateRuntimeError(f"merge: more than {_MAX_MERGED_KEYS} keys")
    return result


_env.filters["merge"] = merge_mappings
# No loops are allowed, so these could only be reached by a call, which the
# language check refuses anyway; drop them so nothing depends on that alone.
for _global in ("range", "namespace", "lipsum", "cycler", "joiner", "dict"):
    _env.globals.pop(_global, None)


def _check_template_language(source: str, *, what: str) -> None:
    """Refuse anything outside the template subset described above."""
    try:
        tree = _env.parse(source)
    except jinja2.TemplateSyntaxError:
        return  # rendering reports the syntax error with context
    # Each ``set`` may hold a value up to the size cap; bound how many there are
    # so their sum is bounded too.
    assignments = sum(1 for _ in tree.find_all(jinja2.nodes.Assign))
    if assignments > _MAX_ASSIGNMENTS:
        raise FormRenderError(f"{what}: at most {_MAX_ASSIGNMENTS} {{% set %}} statements are allowed")
    for node in tree.find_all(jinja2.nodes.Node):
        if not isinstance(node, _ALLOWED_NODES):
            raise FormRenderError(f"{what}: {type(node).__name__} is not allowed in templates")
        if isinstance(node, jinja2.nodes.Filter) and node.name not in _ALLOWED_FILTERS:
            raise FormRenderError(f"{what}: the {node.name!r} filter is not allowed in templates")
        if isinstance(node, jinja2.nodes.Test) and node.name not in _ALLOWED_TESTS:
            raise FormRenderError(f"{what}: the {node.name!r} test is not allowed in templates")
        if isinstance(node, jinja2.nodes.Call) and not (
            isinstance(node.node, jinja2.nodes.Getattr)
            and node.node.attr in _ALLOWED_METHODS
            and not node.dyn_args
            and not node.dyn_kwargs
        ):
            raise FormRenderError(f"{what}: only the {sorted(_ALLOWED_METHODS)} methods may be called in templates")


# Secret-typed parameters hold secret NAMES (the canonical store pattern);
# the template body wraps them into ${ secrets.NAME } references.
_secret_name_re = re.compile(SECRET_NAME_PATTERN)

# Characters NOT allowed in service/listing name segments (the grammar is
# letters, digits, '.', '-', '_', with '/'-separated segments — see
# unitysvc_core.models.validators). Used by the ``slugify`` filter.
_invalid_name_chars_re = re.compile(r"[^A-Za-z0-9._/-]+")


def _slugify_service_name(value: Any) -> str:
    """Jinja2 ``slugify`` filter: coerce a string into the service-name grammar.

    Unlike generic slugifiers it PRESERVES dots, slashes, and case (all legal
    in service names) and only replaces genuinely invalid characters with
    '-': ``llama3.2:1b`` -> ``llama3.2-1b``, ``My Model!`` -> ``My-Model``.
    Lets templates derive listing/offering names from free-form ids
    (upstream model tags, display names) without burdening the seller:
    ``"name": "{{ user_model_name | slugify }}"``.
    """
    slug = _invalid_name_chars_re.sub("-", str(value))
    slug = re.sub(r"-{2,}", "-", slug)
    slug = re.sub(r"^[^A-Za-z0-9]+", "", slug).rstrip("-")
    return slug


_env.filters["slugify"] = _slugify_service_name


class FormRenderError(ValueError):
    """A template failed to render or its output failed validation.

    Carries a human-readable message naming the failing body so API layers
    can surface it as a 422 with actionable detail.
    """


def _check_references(schema: dict[str, Any]) -> None:
    """Refuse a ``$ref`` that leaves the schema, and a secret declared behind one.

    A remote reference would make the validator fetch a URL the template's
    author chose. ``format: secret`` is read off the property itself, so one
    reached through a definition would accept a literal key.
    """
    properties = schema.get("properties")
    direct = [id(prop) for prop in properties.values()] if isinstance(properties, dict) else []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key in ("$ref", "$dynamicRef", "$recursiveRef"):
                target = node.get(key)
                if isinstance(target, str) and not target.startswith("#"):
                    raise ValueError(
                        f"parameter_schema: only references within the schema are supported, not {target!r}"
                    )
            if node.get("format") == "secret" and id(node) not in direct:
                raise ValueError("parameter_schema: declare 'format': 'secret' on the parameter itself")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(schema)


def validate_parameter_schema_defaults(schema: dict[str, Any]) -> dict[str, Any]:
    """Require every template parameter to declare a ``default``.

    A default makes the template renderable with no input, which is what the
    default-only render checks. It may be a seller-dependent Jinja expression
    (``"{{ seller.contact_email }}"``).
    """
    if not schema:
        return schema
    try:
        jsonschema.validators.validator_for(schema).check_schema(schema)
    except jsonschema.SchemaError as e:
        where = ".".join(str(part) for part in e.path)
        raise ValueError(f"parameter_schema is not a valid JSON Schema at {where!r}: {e.message}") from e
    _check_references(schema)
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise ValueError("parameter_schema must be a JSON Schema object with a 'properties' mapping")
    missing = [key for key, prop in properties.items() if not isinstance(prop, dict) or "default" not in prop]
    if missing:
        raise ValueError(
            "every template parameter must declare a 'default' (a constant, "
            "or a seller-dependent expression such as "
            "'{{ seller.contact_email }}'); missing defaults: "
            f"{sorted(missing)}"
        )
    return schema


def synthetic_seller_context() -> dict[str, Any]:
    """The ``seller.*`` namespace used to validate a template without a seller."""
    return {
        "name": "template-validation",
        "display_name": "Template Validation",
        "contact_email": "template-validation@example.com",
        "secondary_contact_email": None,
        "homepage": "https://www.unitysvc.com",
        "description": "Synthetic seller used for upload-time template validation.",
    }


@lru_cache(maxsize=128)
def _compiled_validator(schema_json: str) -> Any:
    """A validator for a root schema, with the schema and its references checked.

    Both checks walk the whole schema, so they run once per schema rather than
    once per value: a catalog validates many services against one template.
    """
    schema = json.loads(schema_json)
    _check_references(schema)
    validator_class = jsonschema.validators.validator_for(schema)
    validator_class.check_schema(schema)
    return validator_class(schema)


def validate_parameters(template: TemplateSource, parameters: dict[str, Any]) -> list[str]:
    """Validate seller-supplied parameters against the template's schema.

    The cheap, field-level layer (the expensive layer is a full render +
    ``unitysvc-core`` validation on render/submit). Checks:

    - no unknown keys (the parameter set is bounded by design);
    - jsonschema validation of the supplied values (partial objects are fine —
      defaults cover the rest at render time, so ``required`` is not used);
    - secret-typed values (``format: secret``) must be secret NAMES
      (``UPSTREAM_API_KEY``) from the seller's secret store — the template
      body wraps them into ``${ secrets.NAME }`` references. Literal keys are
      structurally rejected (names are ``[A-Z_][A-Z0-9_]*``), and the routes
      additionally verify the named secret exists for the seller.

    Returns a list of human-readable problems (empty = valid).
    """
    problems: list[str] = []
    schema = template.parameter_schema or {}
    properties: dict[str, Any] = schema.get("properties", {})

    unknown = sorted(set(parameters) - set(properties))
    if unknown:
        problems.append(f"unknown parameter(s) {unknown}; this template accepts {sorted(properties)}")

    # Each value is validated as a property of the root schema, so that
    # "#/$defs/..." references resolve.
    root = {k: schema[k] for k in ("$schema", "$id", "$defs", "definitions", "properties") if k in schema}
    compiled = json.dumps(root)

    for key, prop in properties.items():
        if key not in parameters:
            continue
        value = parameters[key]
        if prop.get("format") == "secret":
            if value == "":
                # Blank = the upstream needs no key; the template body omits
                # the api_key field entirely (open upstreams, e.g. Ollama).
                continue
            if isinstance(value, str) and "${" in value:
                problems.append(
                    f"parameter {key!r}: provide just the secret NAME "
                    "(e.g. UPSTREAM_API_KEY) — the template adds the "
                    "'${ secrets.NAME }' reference"
                )
            elif not isinstance(value, str) or not _secret_name_re.match(value):
                problems.append(
                    f"parameter {key!r} is secret-typed and must be the name "
                    "of a secret from your secret store (uppercase letters, "
                    "digits, underscores — e.g. UPSTREAM_API_KEY), never a "
                    "literal key value"
                )
            continue
        try:
            validator = _compiled_validator(compiled)
            error = jsonschema.exceptions.best_match(validator.iter_errors({key: value}))
        except Exception as e:  # noqa: BLE001 — an unusable schema raises many kinds
            problems.append(f"parameter {key!r}: unusable parameter_schema — {e}")
        else:
            if error is not None:
                problems.append(f"parameter {key!r}: {error.message}")

    return problems


def check_template_body(source: str, *, what: str) -> None:
    """Refuse a body that is too large, does not parse, or uses anything
    outside the template language. Needs no parameters."""
    if len(source) > MAX_TEMPLATE_BODY_CHARS:
        raise FormRenderError(f"{what}: template is larger than {MAX_TEMPLATE_BODY_CHARS} characters")
    try:
        _env.parse(source)
    except jinja2.TemplateSyntaxError as e:
        raise FormRenderError(f"{what}: template error — {e}") from e
    _check_template_language(source, what=what)


def _render_string(source: str, context: dict[str, Any], *, what: str) -> str:
    if len(source) > MAX_TEMPLATE_BODY_CHARS:
        raise FormRenderError(f"{what}: template is larger than {MAX_TEMPLATE_BODY_CHARS} characters")
    _check_template_language(source, what=what)
    try:
        # Streamed, so the output cap holds while rendering, not after.
        chunks: list[str] = []
        size = 0
        for chunk in _env.from_string(source).generate(**context):
            size += len(chunk)
            if size > MAX_TEMPLATE_BODY_CHARS:
                raise FormRenderError(f"{what}: rendered output is larger than {MAX_TEMPLATE_BODY_CHARS} characters")
            chunks.append(chunk)
    except FormRenderError:
        raise  # the output cap above; already describes itself
    except jinja2.UndefinedError as e:
        raise FormRenderError(f"{what}: missing template variable — {e}") from e
    except jinja2.TemplateError as e:
        # Includes jinja2.sandbox.SecurityError (an unsafe attribute or call).
        raise FormRenderError(f"{what}: template error — {e}") from e
    except (OverflowError, ValueError, TypeError) as e:
        # A ``~`` or ``replace`` result past the size cap, or a bad argument to
        # an allowed method (e.g. ``split("")``): a refusal, not a crash.
        raise FormRenderError(f"{what}: template error — {e}") from e
    return "".join(chunks)


def resolve_parameters(
    template: TemplateSource,
    parameters: dict[str, Any],
    *,
    base_context: dict[str, Any],
) -> dict[str, Any]:
    """Fill every schema parameter, seller values first, defaults for the rest.

    Every property in ``parameter_schema`` is guaranteed a ``default`` (the
    ingest invariant), so the result always covers the full parameter set.
    String defaults may be seller-dependent expressions
    (``"{{ seller.contact_email }}"``) and are rendered against
    ``base_context``; seller-*supplied* values are used verbatim — sellers
    type values, not templates.
    """
    properties: dict[str, Any] = (template.parameter_schema or {}).get("properties", {})
    resolved: dict[str, Any] = {}
    for key, prop in properties.items():
        if key in parameters:
            resolved[key] = parameters[key]
            continue
        default = prop.get("default")
        if isinstance(default, str) and ("{{" in default or "{%" in default):
            default = _render_string(default, base_context, what=f"default for parameter {key!r}")
        resolved[key] = default
    return resolved


def _derived_context(
    seller: Mapping[str, Any],
    *,
    now: datetime | None = None,
    platform_service: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The names the engine provides, which defaults and bodies may both read."""
    derived: dict[str, Any] = {
        "seller": dict(seller),
        "time_created": (now or datetime.now(UTC)).isoformat(),
    }
    if platform_service is not None:
        derived["pooled_service"] = platform_service
        # The former name, which stored member templates still use.
        derived["platform_service"] = platform_service
    return derived


def build_render_context(
    template: TemplateSource,
    parameters: dict[str, Any],
    seller: Mapping[str, Any],
    *,
    now: datetime | None = None,
    platform_service: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the full Jinja2 context for the three template bodies.

    Precedence on key collision: derived (reserved) > constants > parameters —
    a seller value can never shadow a platform constant, and nothing shadows
    the engine-owned names.

    ``seller`` is the ``seller.*`` namespace (``name``, ``display_name``,
    ``contact_email``, ``secondary_contact_email``, ``homepage``,
    ``description``). ``platform_service`` is the platform service a member
    template belongs to (unitysvc#2569).
    """
    derived = _derived_context(seller, now=now, platform_service=platform_service)
    return {
        **resolve_parameters(template, parameters, base_context=derived),
        **(template.constants or {}),
        **derived,
    }


def _render_json_body(source: str, context: dict[str, Any], *, what: str) -> dict[str, Any]:
    rendered = _render_string(source, context, what=what)
    try:
        data = json.loads(rendered)
    except json.JSONDecodeError as e:
        raise FormRenderError(f"{what}: rendered output is not valid JSON — {e}") from e
    if not isinstance(data, dict):
        raise FormRenderError(f"{what}: rendered output must be a JSON object")
    return data


def render_service_data(
    template: TemplateSource,
    parameters: dict[str, Any],
    seller: Mapping[str, Any],
    *,
    now: datetime | None = None,
    platform_service: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Render and validate the three bodies.

    Returns ``{"provider_data": ..., "offering_data": ..., "listing_data": ...}``
    as rendered (preset sentinels intact).

    Raises FormRenderError on any render, JSON, or schema failure.
    """
    context = build_render_context(template, parameters, seller, now=now, platform_service=platform_service)
    data = {
        "provider_data": _render_json_body(template.provider_template, context, what="provider_template"),
        "offering_data": _render_json_body(template.offering_template, context, what="offering_template"),
        "listing_data": _render_json_body(template.listing_template, context, what="listing_template"),
    }
    problems: list[str] = []
    for key, model in (
        ("provider_data", ProviderData),
        ("offering_data", ServiceOfferingData),
        ("listing_data", ServiceListingData),
    ):
        try:
            model.model_validate(data[key])
        except ValueError as e:
            problems.append(f"{key}: {e}")
    if problems:
        raise FormRenderError("rendered service data failed validation: " + "; ".join(problems))
    return data


def check_parameter_defaults(template: TemplateSource, *, platform_service: dict[str, Any] | None = None) -> None:
    """Hold the defaults to the rules supplied values meet.

    Checked after evaluation, since a default may be an expression over the
    seller. Raises FormRenderError naming each parameter that fails.
    """
    base = _derived_context(synthetic_seller_context(), platform_service=platform_service)
    problems = validate_parameters(template, resolve_parameters(template, {}, base_context=base))
    if problems:
        raise FormRenderError("invalid parameter defaults: " + "; ".join(problems))


def validate_template_renderable(
    template: TemplateSource,
    *,
    platform_service: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Render with defaults only, against a synthetic seller, and validate."""
    check_parameter_defaults(template, platform_service=platform_service)
    return render_service_data(template, {}, synthetic_seller_context(), platform_service=platform_service)


def check_no_local_attachments(data: Any, path: str = "") -> None:
    """The preset-only rule: a rendered document may not attach a file.

    Call this on rendered output BEFORE preset expansion (which produces
    ``file_path`` itself): a template that writes ``file_path`` would otherwise
    make the renderer read that path.

    Raises FormRenderError naming the first ``file_path`` / ``file_content``.
    """
    if isinstance(data, dict):
        for key, value in data.items():
            where = f"{path}.{key}" if path else str(key)
            if key in ("file_path", "file_content") and isinstance(value, str):
                raise FormRenderError(
                    f"{where}: templates cannot attach files — use $doc_preset / $file_preset or an external_url"
                )
            check_no_local_attachments(value, where)
    elif isinstance(data, list):
        for index, item in enumerate(data):
            check_no_local_attachments(item, f"{path}[{index}]")


def _inline_file_paths(node: Any) -> None:
    """Inline ``file_path`` references produced by preset expansion.

    ``expand_presets`` materializes preset bodies to absolute temp files and
    leaves ``file_path`` pointing at them. The ingest pipeline requires
    ``file_content`` (or ``external_url``) — the seller CLI does this same
    inlining client-side before upload. The ``.j2`` basename is preserved so
    the backend recognizes executable documents as render-at-consumption
    templates (#877 / #878).
    """
    if isinstance(node, dict):
        file_path = node.get("file_path")
        if (
            isinstance(file_path, str)
            and Path(file_path).is_absolute()
            and not node.get("file_content")
            and not node.get("external_url")
        ):
            path = Path(file_path)
            if path.is_file():
                node["file_content"] = path.read_text(encoding="utf-8")
                node["file_path"] = path.name
        for value in node.values():
            _inline_file_paths(value)
    elif isinstance(node, list):
        for item in node:
            _inline_file_paths(item)


def expand_doc_presets(data: dict[str, Any]) -> dict[str, Any]:
    """Expand ``$doc_preset``/``$file_preset`` sentinels for the publish path.

    Replicates what ``usvc_seller data upload`` does client-side: sentinels
    become full document dicts (category, meta, ...) via ``unitysvc-data``,
    and their materialized file bodies are inlined as ``file_content``.
    Called at SUBMIT only — preview/download keep sentinels intact so a
    downloaded spec stays byte-identical to SDK source files.
    """
    expanded: dict[str, Any] = expand_presets(data)
    _inline_file_paths(expanded)
    return expanded
