"""Upstream access channels: ``upstream_access_config`` and its channels and servers.

An offering's ``upstream_access_config`` maps a channel name to a channel. A
channel describes one way the platform reaches the upstream, as a whole: its
protocol (``access_method``), rank, the formats it serves, what it asks the
enrolling customer for (``params``, ``customer_access_requests``), and its
``servers``. Each server holds the connection itself, typed by the channel's
protocol (unitysvc/unitysvc#2730)::

    "upstream_access_config": {
      "plus": {
        "access_method": "http",
        "params": {
          "schema": {"type": "object", "properties": {"folder": {"type": "string"}}, "required": ["folder"]},
          "testing_defaults": {"folder": "ops"}
        },
        "servers": [{"base_url": "https://u/{{ params.folder }}", "api_key": "${ secrets.KEY }"}]
      }
    }

The common one-server case may write the connection fields directly on the
channel; they are read as ``servers[0]``. When a channel has both, a server
inherits each direct field it does not set itself, the gateway's rule.

Any string value may be a template (``{{ params.X }}``, ``${ secrets.X }``,
``${ customer_secrets.X ?? default }``), so a numeric or boolean connection
field also accepts a string.
"""

import builtins
import json
import re
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    GetJsonSchemaHandler,
    RootModel,
    Tag,
    field_validator,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from .container import DNS_LABEL_RE, ContainerEntry, Sizes, check_sizes
from .manifest import MAX_EXCLUDES, MAX_OWNER, check_exclude, parse_persist_source
from .validators import validate_channel_name

# A string field that is a value or a template rendering to one.
_Templated = str


class ChannelParams(BaseModel):
    """The enrollment parameters a channel asks the customer for (unitysvc/unitysvc#2726).

    The channel's templates read them as ``{{ params.NAME }}``.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    json_schema: dict[str, Any] = Field(
        alias="schema",
        description="JSON Schema of the parameters; a property's own `default` pre-fills the customer's form",
    )
    ui_schema: dict[str, Any] | None = Field(default=None, description="Form hints (rjsf uiSchema)")
    testing_defaults: dict[str, Any] | None = Field(
        default=None,
        description="The values the platform tests the channel with; every required parameter needs one",
    )


class RequestTransformer(BaseModel):
    """How the gateway rewrites a request before sending it upstream."""

    model_config = ConfigDict(extra="forbid")

    llm_translator: str | dict[str, Any] | None = Field(
        default=None, description="Translate between LLM request dialects (a preset name or its config)"
    )
    msg_transformer: dict[str, Any] | None = Field(default=None, description="Map the standard msg envelope")
    proxy_rewrite: dict[str, Any] | None = Field(default=None, description="Rewrite the upstream path and headers")
    body_transformer: dict[str, Any] | None = Field(default=None, description="Rewrite the request body")
    set_body: str | None = Field(default=None, description="Replace the request body with this template")


# Response headers a request rule may not set: the gateway manages them, they
# are hop-by-hop, or the response's content type has its own field.
_REFUSED_RULE_HEADERS = frozenset(
    {
        "connection",
        "content-length",
        "content-type",
        "date",
        "keep-alive",
        "server",
        "set-cookie",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*([ \t]*;[ -~]*)?$")
_MAX_RULE_BODY_BYTES = 8192
MAX_RULES = 32
MAX_CONDITION_BYTES = 1024
_MAX_RULE_HEADERS = 16


class RuleResponse(BaseModel):
    """The static response a request rule answers with (unitysvc/unitysvc#2947)."""

    model_config = ConfigDict(extra="forbid")

    status: int = Field(ge=200, le=599, description="HTTP status, 200-599")
    body: dict[str, Any] | list[Any] | str | None = Field(
        default=None,
        description="An object or array is sent as JSON; a string is sent as is, with content_type",
    )
    content_type: str | None = Field(default=None, description="Content type of a string body, e.g. text/plain")
    headers: dict[str, str] | None = Field(default=None, description="Extra response headers")

    @model_validator(mode="after")
    def _check_response(self) -> "RuleResponse":
        if self.body is not None and self.status in (204, 205, 304):
            raise ValueError(f"a {self.status} response has no body")
        if isinstance(self.body, str):
            if self.content_type is None:
                raise ValueError("a string body needs content_type")
            size = len(self.body.encode())
        else:
            if self.content_type is not None:
                raise ValueError("content_type is only for a string body; an object or array is sent as JSON")
            size = len(json.dumps(self.body, ensure_ascii=False).encode()) if self.body is not None else 0
        if size > _MAX_RULE_BODY_BYTES:
            raise ValueError(f"the body is larger than {_MAX_RULE_BODY_BYTES} bytes")
        if self.content_type is not None and not _CONTENT_TYPE_RE.fullmatch(self.content_type):
            raise ValueError(f"content_type {self.content_type!r} is not a media type")
        headers = self.headers or {}
        if len(headers) > _MAX_RULE_HEADERS:
            raise ValueError(f"at most {_MAX_RULE_HEADERS} headers")
        for name, value in headers.items():
            lower = name.lower()
            if not _HEADER_NAME_RE.fullmatch(name):
                raise ValueError(f"header name {name!r} is not valid")
            if lower in _REFUSED_RULE_HEADERS or lower.startswith(("proxy-", "x-unitysvc-")):
                raise ValueError(f"header {name!r} is managed by the gateway and cannot be set by a rule")
            if "\r" in value or "\n" in value or len(value) > 1024:
                raise ValueError(f"header {name!r} must be one line of at most 1024 characters")
        return self


class RequestRule(BaseModel):
    """A condition the gateway checks before dispatch, and the response it answers with when it holds.

    ``when`` is a Lua expression the gateway compiles and evaluates against the
    request (unitysvc/apisix-gateways#94, #96, #98); its language, the values it
    can read and its limits are the gateway's, and core does not parse it.
    Template references (``${ customer_secrets.NAME ?? }``, ``${ secrets.NAME }``,
    ``{{ params.NAME }}``, ``{{ enrollment.code }}``) are bound by the gateway as
    invocation arguments, never spliced into the source; a resolved secret is an
    ordinary value the approved functions may inspect, so anchor a substring
    test on a secret so that only a whole value can match.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9-]{0,47}$",
        description="Shown in logs and the X-UnitySVC-Rule response header",
    )
    when: str | None = Field(
        default=None,
        description='A Lua expression evaluated by the gateway, e.g. header["x-github-event"] == "ping"; '
        "absent means every request",
    )
    respond: RuleResponse = Field(description="The response the gateway answers with when the rule holds")

    @field_validator("when")
    @classmethod
    def _check_condition(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not value.strip():
            raise ValueError("a condition must not be empty; omit `when` to answer every request")
        if len(value.encode()) > MAX_CONDITION_BYTES:
            raise ValueError(f"a condition is longer than {MAX_CONDITION_BYTES} bytes (UTF-8)")
        return value


class _Server(BaseModel):
    """Fields every server has, whatever its protocol."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, description="Server name, unique within the channel")
    weight: int | None = Field(default=None, description="Relative share of traffic among the channel's servers")
    acceptable_formats: list[str] | None = Field(default=None, description="Request formats this server accepts")


class HttpServer(_Server):
    """An HTTP upstream, or a platform service named by a scheme such as ``notify://`` or ``me://``."""

    base_url: _Templated = Field(description="Upstream base URL")
    api_key: _Templated | None = Field(
        default=None,
        description="A secret reference, a writeOnly enrollment parameter as {{ params.NAME }}, "
        "or one of '', '__strip__', '__forward__', '__sigv4__'",
    )
    routing_key: dict[str, Any] | None = Field(default=None, description="Values the gateway routes on, e.g. model")
    upstream_format: str | None = Field(default=None, description="The request format the upstream speaks")
    read_timeout_ms: int | _Templated | None = Field(
        default=None,
        description="How long the gateway waits on this server for response bytes, in ms (gateway default 300000)",
    )
    request_transformer: RequestTransformer | None = Field(
        default=None, description="How the gateway rewrites a request before sending it to this server"
    )
    # AWS SigV4 signing (api_key '__sigv4__')
    access_key: _Templated | None = Field(
        default=None, description="AWS access key ID for SigV4 signing; required when api_key is '__sigv4__'"
    )
    secret_key: _Templated | None = Field(
        default=None, description="AWS secret access key for SigV4 signing; required when api_key is '__sigv4__'"
    )
    session_token: _Templated | None = Field(default=None, description="AWS session token for SigV4 signing; optional")
    region: _Templated | None = Field(default=None, description="AWS region for SigV4 signing; optional")
    sigv4_service: str | None = Field(
        default=None,
        description="AWS service name to sign for, e.g. bedrock; required when api_key is '__sigv4__'",
    )
    # Delivery to an HTTP endpoint (smtp-gateway, notify)
    method: str | None = Field(default=None, description="HTTP method for requests to this server")
    payload_format: _Templated | None = Field(default=None, description="Body format sent upstream, e.g. msg")
    auth_mode: str | None = Field(default=None, description="forward, static, customer_token or none")
    auth_token: _Templated | None = Field(default=None, description="Token used with auth_mode to authenticate")
    headers: dict[str, _Templated] | None = Field(default=None, description="Extra HTTP headers for this server")
    max_message_bytes: int | _Templated | None = Field(default=None, description="Largest message size, in bytes")
    tls_verify: bool | _Templated | None = Field(
        default=None, description="Whether to verify this server's TLS certificate"
    )
    # notify://smtp delivery
    smtp_target: _Templated | None = Field(
        default=None,
        description="notify://smtp with auth_mode forward: the route on the platform's SMTP gateway to deliver "
        "through; required in that mode",
    )
    smtp_host: _Templated | None = Field(
        default=None,
        description="notify://smtp with auth_mode static: the SMTP server to deliver to; required in that mode, "
        "and it may not be the platform's own SMTP gateway",
    )
    smtp_port: int | _Templated | None = Field(default=None, description="Port of smtp_host (default 587)")
    smtp_tls: bool | _Templated | None = Field(
        default=None, description="TLS mode for smtp_host: starttls (the default), ssl or none"
    )
    smtp_username: _Templated | None = Field(
        default=None, description="Login name for smtp_host; without it the message is sent without logging in"
    )
    smtp_password: _Templated | None = Field(default=None, description="Login password for smtp_host")
    mail_from: _Templated | None = Field(
        default=None, description="notify://smtp: the sender when the message names none"
    )
    mail_to: _Templated | None = Field(
        default=None, description="notify://smtp: the recipient when the message names none"
    )


class SmtpServer(_Server):
    """An SMTP relay."""

    host: _Templated = Field(description="Host name of the SMTP relay")
    port: int | _Templated | None = Field(default=None, description="Port of the relay")
    username: _Templated | None = Field(default=None, description="Login name at the relay")
    password: _Templated | None = Field(default=None, description="Login password at the relay")
    tls: bool | _Templated | None = Field(default=None, description="TLS setting for the connection to the relay")
    to: _Templated | None = Field(default=None, description="Recipient that replaces the message's own")


class S3Server(_Server):
    """An S3-compatible bucket."""

    bucket: _Templated = Field(description="Name of the upstream bucket")
    region: _Templated | None = Field(default=None, description="Region of the bucket")
    s3_endpoint: _Templated | None = Field(
        default=None, description="Endpoint URL of the S3-compatible store that holds the bucket"
    )
    access_key: _Templated | None = Field(default=None, description="Access key ID for the bucket")
    secret_key: _Templated | None = Field(default=None, description="Secret access key for the bucket")
    session_token: _Templated | None = Field(default=None, description="Session token for the bucket; optional")
    base_path: _Templated | None = Field(default=None, description="Key prefix inside the bucket")
    addressing_style: Literal["path", "virtual"] | None = Field(
        default=None, description="S3 addressing style for the bucket: path or virtual"
    )
    proxy_mode: Literal["proxy", "redirect"] | None = Field(
        default=None, description="How the gateway serves objects: proxy or redirect"
    )


class McpServer(_Server):
    """A remote MCP server (streamable HTTP)."""

    base_url: _Templated = Field(description="URL of the upstream MCP server")
    auth_mode: str | None = Field(default=None, description="none, seller_token or customer_token")
    api_key: _Templated | None = Field(
        default=None, description="The upstream credential; must be a secret reference, never a literal key"
    )
    credential: _Templated | None = Field(
        default=None,
        description="'caller_api_key' forwards the caller's own UnitySVC key upstream; first-party services only",
    )
    headers: dict[str, _Templated] | None = Field(default=None, description="Extra HTTP headers for this server")
    allowed_hosts: list[str] | None = Field(default=None, description="Host names allowed for this server")


# Derived by the platform. An app with no channel at all (an external app,
# unitysvc/unitysvc#2873) is not a channel type: it declares no channel.
ChannelType = Literal["unbound", "secret_bound", "enrollable", "me_bound"]

# Keys a channel no longer takes, with what to do instead.
RETIRED_CHANNEL_KEYS: dict[str, str] = {
    "raw": "move its keys onto the channel (or server) itself",
    "is_primary": "channels rank by 'sort_order' (lowest first); remove 'is_primary'",
    "user_parameters_schema": "declare the channel's parameters as params.schema",
    "user_parameters_ui_schema": "move it to params.ui_schema",
    "ops_testing_parameters": "move it to params.testing_defaults",
    "grants": "renamed to 'customer_access_requests'",
    "rate_limits": "nothing reads a channel's rate_limits; declare limits on the provider and name them in "
    "'rate_limit_refs', or remove it",
    "storage_type": "set access_method 's3' instead",
    "response_rules": "no gateway reads it; remove it",
    "timeout_ms": "no gateway reads it; remove it",
    "transport": "no gateway reads it; remove it",
    "customer_secrets_required": "the platform derives it at upload; remove it",
    "customer_secrets_optional": "the platform derives it at upload; remove it",
}


class _ChannelBase(BaseModel):
    """What describes a channel as a whole. Connection fields live in ``servers``."""

    model_config = ConfigDict(extra="forbid")

    type: ChannelType | None = Field(
        default=None,
        description="Normally derived by the platform; declare 'enrollable' to state it",
    )
    description: str | None = Field(
        default=None, description="Text shown to customers about this channel where the service says how to use it"
    )
    is_active: bool = Field(
        default=True,
        description="false turns the channel off without deleting it: it is no longer routed, shown or enrollable",
    )
    sort_order: int | None = Field(default=None, description="Channel rank, lowest first")
    request_formats: list[str] | None = Field(default=None, description="Request formats the channel serves")
    rate_limit_refs: list[str] | None = Field(
        default=None, description="Names of the provider's rate limits this channel consumes"
    )
    applicable_interfaces: list[str] | None = Field(
        default=None, description="The user access interfaces that reach this channel (display only)"
    )
    customer_access_requests: list[dict[str, Any]] | None = Field(
        default=None, description="What the enrolling customer is asked to approve; see unitysvc_core.grants"
    )
    params: ChannelParams | None = Field(
        default=None,
        description="The enrollment parameters the channel asks the customer for, read as {{ params.NAME }}",
    )

    # The server type of this channel's protocol; set by each subclass.
    server_model: ClassVar[builtins.type[_Server]] = _Server

    @model_validator(mode="before")
    @classmethod
    def _lift_connection_fields(cls, data: Any) -> Any:
        """Refuse retired keys, then read direct connection fields as ``servers``."""
        if not isinstance(data, dict):
            return data
        if retired := [key for key in RETIRED_CHANNEL_KEYS if key in data]:
            raise ValueError("; ".join(f"'{key}' is not supported: {RETIRED_CHANNEL_KEYS[key]}" for key in retired))
        server_keys = set(cls.server_model.model_fields)
        direct = {key: value for key, value in data.items() if key in server_keys}
        if not direct:
            return data
        channel = {key: value for key, value in data.items() if key not in server_keys}
        servers = data.get("servers")
        if servers is None:
            channel["servers"] = [direct]
        elif isinstance(servers, list):
            # A server inherits each direct field it does not set (the gateway's rule).
            channel["servers"] = [{**direct, **server} if isinstance(server, dict) else server for server in servers]
        return channel

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler) -> JsonSchemaValue:
        """Also list the server's fields on the channel, where the one-server case writes them."""
        json_schema = handler(core_schema)
        channel = handler.resolve_ref_schema(json_schema)
        server = handler.resolve_ref_schema(handler(cls.server_model.__pydantic_core_schema__))
        properties = channel.setdefault("properties", {})
        for name, field_schema in server.get("properties", {}).items():
            properties.setdefault(name, field_schema)
        return json_schema


class HttpChannel(_ChannelBase):
    server_model: ClassVar[builtins.type[_Server]] = HttpServer
    access_method: Literal["http"] = Field(default="http", description="http, the default: an HTTP upstream")
    servers: list[HttpServer] = Field(
        default_factory=list,
        description="The servers the channel reaches. A server field written on the channel itself applies to "
        "every server that does not set it, or is the one server when this is empty",
    )
    request_rules: list[RequestRule] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_RULES,
        description="Rules the gateway checks in order before dispatch; the first that holds answers the request",
    )

    @field_validator("request_rules")
    @classmethod
    def _unique_rule_names(cls, rules: list[RequestRule] | None) -> list[RequestRule] | None:
        names = [rule.name for rule in rules or [] if rule.name is not None]
        if duplicates := sorted({name for name in names if names.count(name) > 1}):
            raise ValueError(f"rule names must be unique: {', '.join(duplicates)}")
        return rules


class SmtpChannel(_ChannelBase):
    server_model: ClassVar[builtins.type[_Server]] = SmtpServer
    access_method: Literal["smtp"] = Field(description="smtp: an SMTP relay")
    servers: list[SmtpServer] = Field(
        default_factory=list,
        description="The servers the channel reaches. A server field written on the channel itself applies to "
        "every server that does not set it, or is the one server when this is empty",
    )


class S3Channel(_ChannelBase):
    server_model: ClassVar[builtins.type[_Server]] = S3Server
    access_method: Literal["s3"] = Field(description="s3: an S3-compatible bucket")
    servers: list[S3Server] = Field(
        default_factory=list,
        description="The servers the channel reaches. A server field written on the channel itself applies to "
        "every server that does not set it, or is the one server when this is empty",
    )


class McpChannel(_ChannelBase):
    server_model: ClassVar[builtins.type[_Server]] = McpServer
    access_method: Literal["mcp"] = Field(description="mcp: a remote MCP server")
    servers: list[McpServer] = Field(
        default_factory=list,
        description="The servers the channel reaches. A server field written on the channel itself applies to "
        "every server that does not set it, or is the one server when this is empty",
    )


_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A Compose volume name.
_VOLUME_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_PARAM_REFERENCE_RE = re.compile(r"\{\{\s*params\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}")
# The key the platform makes for the enrollment (unitysvc/unitysvc#3210). Spaces only inside the braces: the
# backend finds it in the environment's JSON text, where a newline or a tab is not whitespace.
ENROLLMENT_APIKEY_RE = re.compile(r"\{\{ *enrollment\.apikey *\}\}")


class ScratchVolume(BaseModel):
    """A volume that is temporary space (the default): an ``emptyDir`` that survives a container restart, not a
    replacement of the instance. A volume the channel does not name is this too."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["scratch"] = Field(
        default="scratch", description="scratch, the default: temporary space whose files are not kept"
    )


class PersistVolume(BaseModel):
    """A volume whose files outlive the instance (unitysvc/unitysvc#3098).

    The file only says a directory is a volume (``volumes: [home:/home/app]``); whether its files outlive the
    instance is the channel's offer, so one file can back a channel that persists (production) and one that
    does not (a demo). They are copied to and from the customer's storage: restored before the service starts,
    copied back while it runs and when it stops. Needs the customer's ``service:storage`` (or ``service:home``)
    grant, requested in ``customer_access_requests``, and a service of the spec that mounts the volume.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["persist"] = Field(
        description="persist: the files outlive the instance, kept in the customer's storage or home"
    )

    source: str | None = Field(
        default=None,
        description=(
            "Where the files live: ``{{ storage.path }}/<folder>`` (the instance's own folder in the "
            "customer's storage; default: a folder named like the volume) or ``{{ home.path }}/<folder>`` "
            "(a folder of the customer's home, which the customer must grant). Nothing else is accepted."
        ),
    )
    mode: Literal["rw", "ro"] = Field(
        default="rw", description="``rw``: restored and copied back; ``ro``: restored only, never copied back"
    )
    exclude: list[str] | None = Field(
        default=None, description="Globs, relative to the directory, that are neither restored nor copied back"
    )
    uid: int | None = Field(
        default=None, ge=0, le=MAX_OWNER, strict=True, description="Owner of the restored files; with gid, or neither"
    )
    gid: int | None = Field(
        default=None, ge=0, le=MAX_OWNER, strict=True, description="Group of the restored files; with uid, or neither"
    )

    @field_validator("source")
    @classmethod
    def _check_source(cls, value: str | None) -> str | None:
        if value is not None:
            parse_persist_source(value)
        return value

    @field_validator("exclude")
    @classmethod
    def _check_exclude(cls, value: list[str] | None) -> list[str] | None:
        if value is not None:
            if len(value) > MAX_EXCLUDES:
                raise ValueError(f"at most {MAX_EXCLUDES} exclude patterns")
            for pattern in value:
                check_exclude(pattern)
        return value

    @model_validator(mode="after")
    def _check_owner(self) -> "PersistVolume":
        if (self.uid is None) != (self.gid is None):
            raise ValueError("give both uid and gid, or neither")
        return self

    def resolve(self, volume: str) -> dict[str, Any]:
        """The manifest's ``persist`` fields, minus the mount path: the store and folder ``source`` names."""
        store, folder = parse_persist_source(self.source or "{{ storage.path }}/" + volume)
        return {
            "store": store,
            "folder": folder,
            "mode": self.mode,
            "exclude": self.exclude,
            "uid": self.uid,
            "gid": self.gid,
        }


def _volume_type(value: Any) -> str:
    """``type`` of a volume entry; scratch when it is not written."""
    if isinstance(value, dict):
        kind = value.get("type", "scratch")
        return kind if isinstance(kind, str) else ""
    return getattr(value, "type", "")


ChannelVolume = Annotated[
    Annotated[ScratchVolume, Tag("scratch")] | Annotated[PersistVolume, Tag("persist")],
    Discriminator(
        _volume_type,
        custom_error_type="invalid_volume_type",
        custom_error_message="a volume's type must be one of 'scratch', 'persist'",
    ),
]
"""How the channel backs one named volume of the instance spec; ``type`` (default ``scratch``) selects it."""


class ContainerChannel(_ChannelBase):
    """A tier of a service that runs as instances on Kubernetes (unitysvc/unitysvc-core#105).

    The instance spec is the offering's single ``instance_spec`` Document (or its
    ``instance_spec`` shortcut) and every container channel runs it; ``resources``
    names the size the instance runs on (``"nano"`` for a one-service spec, or
    ``{"web": "small", "redis": "nano"}``, the platform maps a size to Kubernetes resources and its
    price) and ``environment`` this channel's environment values, which may read its
    enrollment parameters. ``servers`` is optional and
    has no container-specific meaning: each is an ordinary ``HttpServer`` the
    gateway reaches, and the listing rule (an enrollable channel and a matching
    ``/e/{{ enrollment.code }}`` interface) is checked by the validator, which
    sees the listing. ``entries`` is PROVISIONAL (#105 open 1 and 2).
    """

    server_model: ClassVar[builtins.type[_Server]] = HttpServer
    access_method: Literal["container"] = Field(
        description="container: the channel runs the offering's instance spec; always enrollable"
    )
    servers: list[HttpServer] = Field(
        default_factory=list,
        description="Optional HTTP servers the gateway reaches for this channel, as on an http channel",
    )
    resources: Sizes = Field(
        description=(
            "The size an instance runs on: one size name for a one-service spec, or a map from each service "
            "name to its size. The platform maps a size to Kubernetes resources and a price. A size may end in "
            "``:resumable``: the platform may interrupt the instance and start it again, possibly elsewhere."
        )
    )
    entries: list[ContainerEntry] | None = Field(
        default=None, description="PROVISIONAL (#105 open 1): the URLs the instance is reached at"
    )
    environment: dict[str, dict[str, str]] | None = Field(
        default=None,
        description=(
            "Environment values per service of the instance spec, ``{service: {NAME: value}}``. A value may "
            "be, or contain, ``{{ params.NAME }}``: this channel's enrollment parameter, bound when the instance "
            "starts (unitysvc/unitysvc#3023); or ``{{ enrollment.apikey }}``: an API key the platform makes for "
            "the enrollment with what the customer approved of ``customer_access_requests``, so the channel must "
            "make a required request (unitysvc/unitysvc#3210). Overrides the same name in the spec."
        ),
    )
    volumes: dict[str, ChannelVolume] | None = Field(
        default=None,
        description=(
            "How each named volume of the instance spec is backed, ``{volume: {type: persist, ...}}`` "
            "(unitysvc/unitysvc#3098); ``type`` is ``scratch`` (the default) or ``persist``. Each key must be "
            "a top-level volume of the spec. A volume not named here is scratch, so one file can back a channel "
            "that persists a volume and one that does not."
        ),
    )

    @field_validator("resources", mode="before")
    @classmethod
    def _check_resources(cls, value: Any) -> Sizes:
        return check_sizes(value)

    @field_validator("environment")
    @classmethod
    def _check_environment(cls, value: dict[str, dict[str, str]] | None) -> dict[str, dict[str, str]] | None:
        for service, values in (value or {}).items():
            if not DNS_LABEL_RE.fullmatch(service):
                raise ValueError(f"{service!r} is not a service name (a DNS label)")
            if not values:
                raise ValueError(f"{service}: give at least one NAME: value")
            for key, text in values.items():
                if not _ENV_NAME_RE.fullmatch(key):
                    raise ValueError(f"{service}.{key}: {key!r} is not a valid environment variable name")
                if "{{" in ENROLLMENT_APIKEY_RE.sub("", _PARAM_REFERENCE_RE.sub("", text)):
                    raise ValueError(
                        f"{service}.{key}: the only templates allowed are {{{{ params.NAME }}}} "
                        "and {{ enrollment.apikey }}"
                    )
        return value

    @field_validator("volumes")
    @classmethod
    def _check_volumes(cls, value: dict[str, ChannelVolume] | None) -> dict[str, ChannelVolume] | None:
        for volume in value or {}:
            if not _VOLUME_NAME_RE.fullmatch(volume):
                raise ValueError(f"{volume!r} is not a volume name")
        return value

    @model_validator(mode="after")
    def _check_container(self) -> "ContainerChannel":
        if self.type not in (None, "enrollable"):
            raise ValueError("a container channel is always enrollable: omit 'type' or set it to 'enrollable'")
        names = [entry.name for entry in self.entries or []]
        if duplicates := sorted({n for n in names if names.count(n) > 1}):
            raise ValueError(f"entry names must be unique: {', '.join(duplicates)}")
        sized = self.resources
        for entry in self.entries or []:
            if isinstance(sized, dict) and entry.service not in sized:
                raise ValueError(f"entry {entry.name!r}: service {entry.service!r} has no size in resources")
        return self


def _access_method(value: Any) -> str:
    if isinstance(value, dict):
        method = value.get("access_method", "http")
        return method if isinstance(method, str) else ""
    return getattr(value, "access_method", "")


ChannelConfig = Annotated[
    Annotated[HttpChannel, Tag("http")]
    | Annotated[SmtpChannel, Tag("smtp")]
    | Annotated[S3Channel, Tag("s3")]
    | Annotated[McpChannel, Tag("mcp")]
    | Annotated[ContainerChannel, Tag("container")],
    Discriminator(
        _access_method,
        custom_error_type="invalid_access_method",
        custom_error_message="access_method must be one of 'http', 'smtp', 's3', 'mcp', 'container'",
    ),
]
"""One upstream access channel; ``access_method`` (default ``http``) selects its server type."""


class UpstreamAccessConfig(RootModel[dict[str, ChannelConfig]]):
    """An offering's channels, keyed by channel name."""

    root: dict[str, ChannelConfig] = Field(description="The offering's channels, keyed by channel name")

    @field_validator("root")
    @classmethod
    def _validate_names(cls, value: dict[str, Any]) -> dict[str, Any]:
        for name in value:
            validate_channel_name(name)
        return value
