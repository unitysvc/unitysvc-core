"""Turn a service's spec files into the typed upload payload.

One implementation, used by the seller SDK (over a directory on disk) and by the
backend (over an uploaded archive). Files are only reached through a
:class:`SpecReader`, which returns nothing from outside its root, and nothing
here calls an API or writes to storage: the files a payload refers to by URL are
returned in :attr:`PreparedService.documents` for the caller to store.

The one exception to the root boundary is a file a ``$doc_preset`` /
``$file_preset`` sentinel points at. The preset function, not the author, chose
that path (see :class:`_PresetPath`).
"""

from __future__ import annotations

import copy
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, cast
from urllib.parse import unquote

import mistune
from jinja2 import TemplateSyntaxError
from jinja2.sandbox import ImmutableSandboxedEnvironment

from .grants import ExportsResolver
from .instance_spec import expand_instance_spec
from .parameter_usage import referenced_param_names
from .utils import DEFAULT_PRESET_FNS, expand_presets
from .validator import DataValidator

#: Placeholder for the public storage URL; the platform resolves it at read time.
S3_PLACEHOLDER = "${UNITYSVC_S3_BASE_URL}"

#: Documents the backend renders itself, so their templates are sent unrendered.
_BACKEND_RENDERED_CATEGORIES = ("code_example", "connectivity_test")

_DATA_SUFFIXES = (".json", ".toml")

# member template.json key -> (request body key, default file name); same
# convention as ``usvc_admin templates upload``.
_MEMBER_BODY_FILES = {
    "provider_template_file": ("provider_template", "provider.json.j2"),
    "offering_template_file": ("offering_template", "offering.json.j2"),
    "listing_template_file": ("listing_template", "listing.json.j2"),
}


class SpecReferenceError(ValueError):
    """A reference to something a reader may not return: an absolute path, or one leaving its root."""


class SpecReader(Protocol):
    """Read access to the files under one root.

    Paths are ``/``-separated and relative to the root; they may contain ``..``
    as long as they stay inside it.
    """

    def read(self, path: str) -> bytes:
        """The file's bytes.

        Raises:
            SpecReferenceError: ``path`` is absolute or leads outside the root.
            FileNotFoundError: there is no such file.
        """
        ...

    def exists(self, path: str) -> bool:
        """Whether ``read`` would return a file.

        Raises:
            SpecReferenceError: ``path`` names something outside the root that
                the reader can tell is there. An archive reader may raise for
                every escaping path.
        """
        ...


class DiskReader:
    """A :class:`SpecReader` over a directory. Symlinks are followed only to targets inside it."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).resolve()

    def _locate(self, path: str) -> tuple[Path, bool]:
        """``(resolved target, whether it may be read)``."""
        absolute = os.path.isabs(path)
        try:
            target = (self.root / path).resolve()
        except (OSError, RuntimeError, ValueError) as exc:  # symlink loop, NUL byte, ...
            raise FileNotFoundError(path) from exc
        return target, not absolute and target.is_relative_to(self.root)

    @staticmethod
    def _refuse(path: str) -> SpecReferenceError:
        if os.path.isabs(path):
            return SpecReferenceError(f"Absolute paths are not allowed: {path}")
        return SpecReferenceError(f"Reference leads outside the root directory: {path}")

    def read(self, path: str) -> bytes:
        target, allowed = self._locate(path)
        if not allowed:
            raise self._refuse(path)
        if not target.is_file():
            raise FileNotFoundError(path)
        return target.read_bytes()

    def exists(self, path: str) -> bool:
        try:
            target, allowed = self._locate(path)
            found = target.is_file()
        except OSError:  # includes a name too long to be a file, e.g. a data: URI
            return False
        if found and not allowed:
            raise self._refuse(path)
        return found


@dataclass(frozen=True)
class Attachment:
    """A file the payload refers to by URL, to be stored by the caller."""

    content: bytes
    file_name: str
    mime_type: str


def content_key(attachment: Attachment) -> str:
    """The default object key: SHA-256 of the content plus the file's lower-cased suffix."""
    return hashlib.sha256(attachment.content).hexdigest() + Path(attachment.file_name).suffix.lower()


@dataclass
class PreparedService:
    """The typed payload of one service and what goes with it."""

    provider: dict[str, Any]
    offering: dict[str, Any]
    listing: dict[str, Any]
    #: Object key -> file, in the order to store them (a Markdown file follows the assets it links).
    documents: dict[str, Attachment] = field(default_factory=dict)
    #: ``{"provider": [...], "offering": [...], "listing": [...]}`` from :class:`DataValidator`.
    errors: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parsing and preset expansion
# ---------------------------------------------------------------------------


class _PresetPath(str):
    """An absolute ``file_path`` chosen by a preset function, which may be read from outside the root.

    A type rather than a list of paths, so that an author cannot obtain the trust by writing the same
    string: an override of a preset's ``file_path`` is an ordinary ``str`` again.
    """


def _trust_paths(value: Any) -> Any:
    if isinstance(value, list):
        return [_trust_paths(item) for item in value]
    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key == "file_path" and isinstance(item, str) and os.path.isabs(item):
            result[key] = _PresetPath(item)
        elif key == "meta":  # authors override ``meta``, so nothing in it is the preset's word
            result[key] = item
        else:
            result[key] = _trust_paths(item)
    return result


def _expand(data: Any) -> Any:
    # Read the registry at call time: callers may wrap its functions.
    def trusting(function: Callable[[Any], Any]) -> Callable[[Any], Any]:
        return lambda source: _trust_paths(function(source))

    return expand_presets(data, {name: trusting(fn) for name, fn in DEFAULT_PRESET_FNS.items()})


def _join(base: str, ref: str) -> str:
    return posixpath.join(base, ref) if base else ref


def _reference(reader: SpecReader, base: str, value: str) -> tuple[SpecReader, str]:
    """The reader and path for a ``file_path`` of a data file in ``base``."""
    if isinstance(value, _PresetPath):
        return DiskReader(Path(value).parent), Path(value).name
    return reader, _join(base, value)


def _text(content: bytes) -> str:
    """Decode as a file opened in text mode would (UTF-8, universal newlines)."""
    return content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _load(reader: SpecReader, path: str) -> dict[str, Any]:
    name = PurePosixPath(path).name
    try:
        text = reader.read(path).decode("utf-8")
        data = tomllib.loads(text) if name.endswith(".toml") else json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Failed to parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected an object")
    return _expand(data)


def _entry_file(reader: SpecReader, service_dir: str, kind: str) -> str:
    names = [f"{kind}{suffix}" for suffix in _DATA_SUFFIXES]
    present = [path for path in (_join(service_dir, name) for name in names) if reader.exists(path)]
    where = service_dir or "the root"
    if not present:
        raise ValueError(f"No {kind} file found in {where}. It must contain exactly one {kind}.{{json,toml}}.")
    if len(present) > 1:
        raise ValueError(f"Multiple {kind} files in {where}: {', '.join(present)}. Keep exactly one.")
    return present[0]


# ---------------------------------------------------------------------------
# Convenience fields
# ---------------------------------------------------------------------------


def _document_mime_type(path_or_url: str) -> str:
    path_lower = path_or_url.lower()
    if path_lower.endswith((".png", ".jpg", ".jpeg")):
        return "png" if ".png" in path_lower else "jpeg"
    if path_lower.endswith(".svg"):
        return "svg"
    if path_lower.endswith(".pdf"):
        return "pdf"
    if path_lower.endswith(".md"):
        return "markdown"
    return "url" if path_or_url.startswith("http") else "markdown"


def convert_convenience_fields_to_documents(
    data: dict[str, Any],
    *,
    logo_field: str = "logo",
    terms_field: str | None = "terms_of_service",
    instance_spec_field: str | None = None,
) -> dict[str, Any]:
    """Turn the ``logo``, ``terms_of_service`` and ``instance_spec`` shorthands into documents.

    A path becomes ``file_path`` (resolved like any other reference) and a URL
    becomes ``external_url``. ``data`` is modified; use the returned dict, which
    is a new one when an instance spec was expanded.
    """
    if data.get("documents") is None:
        data["documents"] = {}

    for field_name, category, title in (
        (logo_field, "logo", "Company Logo"),
        (terms_field, "terms_of_service", "Terms of Service"),
    ):
        if not field_name or not data.get(field_name):
            continue
        value = str(data[field_name])
        document: dict[str, Any] = {"category": category, "mime_type": _document_mime_type(value), "is_public": True}
        document["external_url" if value.startswith("http") else "file_path"] = value
        data["documents"][title] = document
        del data[field_name]

    if instance_spec_field and data.get(instance_spec_field):
        data = expand_instance_spec(data)

    return data


# ---------------------------------------------------------------------------
# Markdown references
# ---------------------------------------------------------------------------

# Where a destination can be written. Some of these are only shown as code; the
# Markdown parser decides which are links (see ``_markdown_links``).
_DESTINATIONS = (
    # Inline links and images: ``](dest`` or ``](<dest>``.
    re.compile(r"\]\([ \t\n]*(?P<dest><[^<>\n]*>|(?:[^\s()<>]|\([^\s()]*\))+)"),
    # Reference definitions, also inside blockquotes.
    re.compile(r"\]:[ \t]*(?:\n[ \t]*(?:>[ \t]*)*)?(?P<dest><[^<>\n]*>|[^\s<>]+)"),
    # HTML ``src`` attributes.
    re.compile(r"""\bsrc=(?P<quote>["'])(?P<dest>.*?)(?P=quote)""", re.IGNORECASE),
)
_HTML_IMG_SRC = re.compile(r'<img\s[^>]*\bsrc=["\']([^"\']+)["\']', re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _markdown_links(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, path)`` of every local image or link destination in ``text``.

    Each candidate is replaced by a marker and the result is parsed once: a
    marker that comes back as a link, an image or an ``<img>`` source was one,
    and a marker inside code or a comment was not. Discovery and rewriting both
    use this list, so they cannot disagree.
    """
    spans: dict[int, int] = {}
    for pattern in _DESTINATIONS:
        for match in pattern.finditer(text):
            start, end = match.span("dest")
            if text[start:end].startswith("<") and text[start:end].endswith(">"):
                start, end = start + 1, end - 1
            if start < end:
                spans[start] = end
    candidates: list[tuple[int, int]] = []
    for start, end in sorted(spans.items()):
        if not candidates or start >= candidates[-1][1]:
            candidates.append((start, end))

    marked, last = [], 0
    for index, (start, end) in enumerate(candidates):
        marked += [text[last:start], f"mdref{index}x"]
        last = end
    marked.append(text[last:])

    kinds: dict[int, set[str]] = {}

    def note(url: str, kind: str) -> None:
        if found := re.fullmatch(r"mdref(\d+)x", url):
            kinds.setdefault(int(found.group(1)), set()).add(kind)

    def walk(tokens: list[dict[str, Any]]) -> None:
        for token in tokens:
            if token["type"] in ("image", "link"):
                note(token.get("attrs", {}).get("url", ""), token["type"])
            elif token["type"] in ("inline_html", "block_html"):
                for match in _HTML_IMG_SRC.finditer(_HTML_COMMENT.sub("", token.get("raw", ""))):
                    note(match.group(1), "image")
            walk(token.get("children") or [])

    # Without a renderer the parser returns its token list, never a string.
    walk(cast(list[dict[str, Any]], mistune.create_markdown(renderer=None)("".join(marked))))

    links = []
    for index, (start, end) in enumerate(candidates):
        written = text[start:end]
        path = unquote(written)
        if index not in kinds or written.startswith(("http://", "https://", S3_PLACEHOLDER)):
            continue
        if "image" not in kinds[index]:
            # A link is a file only if it looks like one.
            if written.startswith(("#", "mailto:")) or not ("." in Path(path).name or "/" in path):
                continue
        links.append((start, end, path))
    return links


def markdown_local_refs(text: str) -> list[str]:
    """The local image and link paths in ``text`` (Markdown syntax and ``<img>`` tags), each once.

    Code and comments are not read.
    """
    return list(dict.fromkeys(path for _, _, path in _markdown_links(text)))


def rewrite_markdown_refs(text: str, urls: dict[str, str]) -> str:
    """Replace each referenced path in ``text`` with its new URL.

    Only the destinations of actual links and images change, so titles,
    reference labels and code are left as written. ``urls`` is keyed by the
    paths :func:`markdown_local_refs` returns.
    """
    for start, end, path in reversed(_markdown_links(text)):
        if path in urls:
            text = text[:start] + urls[path] + text[end:]
    return text


# ---------------------------------------------------------------------------
# File references
# ---------------------------------------------------------------------------


def _reads_params(content: bytes) -> bool:
    """Whether a document template reads an enrollment parameter, or may."""
    try:
        # None means the names cannot be known without rendering (``params[name]``).
        return referenced_param_names(_text(content)) != set()
    except (UnicodeDecodeError, TemplateSyntaxError):
        return False


def _render(source: str, context: dict[str, Any]) -> str:
    # Sandboxed: the backend renders templates that sellers wrote. Immutable, so
    # a document cannot change the service being prepared.
    env = ImmutableSandboxedEnvironment()
    env.filters["tojson"] = json.dumps
    return env.from_string(source).render(**context)


@dataclass
class _Resolver:
    reader: SpecReader
    key_for: Callable[[Attachment], str]
    inline: bool
    documents: dict[str, Attachment] = field(default_factory=dict)

    def resolve(
        self,
        data: dict[str, Any],
        base: str,
        context: dict[str, Any],
        interface: dict[str, Any] | None,
    ) -> dict[str, Any]:
        # An AccessInterface-shaped dict is the context of the documents inside it.
        if "base_url" in data or "interface_type" in data:
            interface = data

        result: dict[str, Any] = {}
        for key, value in data.items():
            if isinstance(value, dict):
                result[key] = self.resolve(value, base, context, interface)
            elif isinstance(value, list):
                result[key] = [
                    self.resolve(item, base, context, interface) if isinstance(item, dict) else item for item in value
                ]
            elif key == "file_path" and isinstance(value, str):
                self._resolve_file(result, data.get("category"), value, base, context, interface)
            else:
                result[key] = value
        return result

    def _resolve_file(
        self,
        result: dict[str, Any],
        category: Any,
        value: str,
        base: str,
        context: dict[str, Any],
        interface: dict[str, Any] | None,
    ) -> None:
        """Put ``file_path`` and either ``file_content`` or ``external_url`` into ``result``."""
        reader, path = _reference(self.reader, base, value)
        try:
            content = reader.read(path)
        except FileNotFoundError:
            raise ValueError(f"File not found: {value}")

        name = PurePosixPath(path).name
        is_template = name.endswith(".j2")
        is_backend_rendered = category in _BACKEND_RENDERED_CATEGORIES
        # A preset's absolute path means nothing to the reader of the payload.
        shown = name if os.path.isabs(value) else str(value)

        if is_backend_rendered and is_template and not self.inline and not _reads_params(content):
            # The raw template, sent by key so that the copy every service in a catalog shares is stored once.
            result["external_url"] = self._attach_file(reader, path, content, value)
            result["file_path"] = shown
        elif is_backend_rendered and is_template:
            # A template that reads enrollment parameters stays inline: ingest checks that each required
            # one is read by a channel or by document content, and it does not fetch a template sent by key.
            try:
                result["file_content"] = _text(content)
            except UnicodeDecodeError as exc:
                raise ValueError(f"Failed to read template '{value}': {exc}") from exc
            result["file_path"] = shown
        elif is_template or self.inline:
            try:
                text = _text(content)
                if is_template:
                    text = _render(
                        text,
                        {
                            **context,
                            "seller": {},
                            "interface": interface or {},
                            "local_testing": False,
                            "customer_display": False,
                        },
                    )
            except Exception as exc:
                hint = ""
                if str(exc).startswith(("'params' is undefined", "'enrollment' is undefined")):
                    hint = (
                        ". A document that is not a code example or connectivity test is rendered "
                        "at upload, before any customer enrolls, so it cannot use params or enrollment"
                    )
                raise ValueError(f"Failed to load/render file content from '{value}': {exc}{hint}") from exc
            if is_template and not self.inline and PurePosixPath(name[:-3]).suffix.lower() == ".md":
                text = self._attach_markdown_assets(reader, path, text)
            result["file_content"] = text
            result["file_path"] = shown[:-3] if is_template else shown
        else:
            result["external_url"] = self._attach_file(reader, path, content, value)
            result["file_path"] = shown

    def _attach_file(self, reader: SpecReader, path: str, content: bytes, value: str) -> str:
        """The URL of the file at ``path``, after the assets a Markdown file links."""
        name = PurePosixPath(path).name
        if PurePosixPath(name).suffix.lower() != ".md":
            return self._attach(content, name, _guess_mime_type(name), value)

        try:
            text = _text(content)
        except UnicodeDecodeError as exc:
            raise ValueError(f"Failed to read '{value}': {exc}") from exc
        text = self._attach_markdown_assets(reader, path, text)
        return self._attach(text.encode("utf-8"), name, "text/markdown", value)

    def _attach_markdown_assets(self, reader: SpecReader, path: str, text: str) -> str:
        """``text`` with the local files it links attached and their URLs in place.

        Links are relative to the directory of ``path``, the file the text came from.
        """
        urls: dict[str, str] = {}
        for ref in markdown_local_refs(text):
            asset = _join(posixpath.dirname(path), ref)
            if not reader.exists(asset):
                continue  # a site-relative link, or a dangling one: left as written
            asset_name = PurePosixPath(asset).name
            urls[ref] = self._attach(reader.read(asset), asset_name, _guess_mime_type(asset_name), ref)
        return rewrite_markdown_refs(text, urls)

    def _attach(self, content: bytes, file_name: str, mime_type: str, value: str) -> str:
        attachment = Attachment(content, file_name, mime_type)
        try:
            key = self.key_for(attachment)
        except Exception as exc:
            raise ValueError(f"Failed to upload '{value}' to S3: {exc}") from exc
        self.documents[key] = attachment
        return f"{S3_PLACEHOLDER}/{key}"


def _guess_mime_type(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def resolve_file_references(
    data: dict[str, Any],
    reader: SpecReader,
    base_dir: str = "",
    *,
    key_for: Callable[[Attachment], str] = content_key,
    inline: bool = False,
    listing: dict[str, Any] | None = None,
    offering: dict[str, Any] | None = None,
    provider: dict[str, Any] | None = None,
    interface: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Attachment]]:
    """Resolve every ``file_path`` in ``data``; return the new data and the files to store.

    References are relative to ``base_dir`` within ``reader``. Code examples and
    connectivity tests keep their Jinja source; other ``.j2`` documents are
    rendered with the given context. Other files are referenced by
    ``external_url`` under the key ``key_for`` gives them, or, with ``inline``,
    included as ``file_content``.
    """
    resolver = _Resolver(reader, key_for, inline)
    context = {"listing": listing or {}, "offering": offering or {}, "provider": provider or {}}
    return resolver.resolve(data, base_dir, context, interface), resolver.documents


# ---------------------------------------------------------------------------
# Preparation
# ---------------------------------------------------------------------------


class _ReaderValidator(DataValidator):
    """:class:`DataValidator` over authored data, reading document content through a :class:`SpecReader`."""

    def __init__(self, reader: SpecReader, base_dir: str, exports_resolver: ExportsResolver | None) -> None:
        super().__init__(Path("."), Path(__file__).parent / "schema", exports_resolver)
        self.reader = reader
        self.base_dir = base_dir

    def _document_text(self, doc: dict[str, Any], service_dir: Path | None) -> str | None:  # type: ignore[override]
        content = doc.get("file_content")
        if isinstance(content, str):
            return content
        value = doc.get("file_path")
        if not isinstance(value, str):
            return None
        reader, path = _reference(self.reader, self.base_dir, value)
        try:
            return _text(reader.read(path))
        except (FileNotFoundError, UnicodeDecodeError):
            return None

    def _with_template_documents(  # type: ignore[override]
        self, data: dict[str, Any], base_dir: Path | None
    ) -> dict[str, Any]:
        documents = data.get("documents")
        if not isinstance(documents, dict):
            return data
        inlined: dict[str, Any] = {}
        for title, doc in documents.items():
            if isinstance(doc, dict) and str(doc.get("file_path", "")).endswith(".j2"):
                text = self._document_text(doc, None)
                if text is not None:
                    doc = {**doc, "file_content": text}
            inlined[title] = doc
        return {**data, "documents": inlined}


def prepare_service(
    reader: SpecReader,
    service_dir: str = "",
    *,
    listing_file: str | None = None,
    key_for: Callable[[Attachment], str] = content_key,
    inline: bool = False,
    validate: bool = True,
    platform_service: bool = False,
    exports_resolver: ExportsResolver | None = None,
) -> PreparedService:
    """Prepare the service whose spec files are in ``service_dir`` of ``reader``.

    Parses provider, offering and listing (JSON or TOML), expands presets and
    shorthand fields, gives an unnamed listing the offering's name, resolves
    file references and, with ``validate``, runs the schema and cross-file
    checks into :attr:`PreparedService.errors`.

    Args:
        reader: Access to the files; its root bounds every reference.
        service_dir: The folder holding the entry files, ``""`` for the root.
        listing_file: The listing's file name, when the caller has already chosen it.
        key_for: The object key a referenced file is stored under. A caller whose
            storage chooses keys can store the file here and return its key.
        inline: Include referenced files as ``file_content`` and return none to store.
        validate: Run the content checks (they need not pass for a payload to be returned).
        platform_service: The listing is a pooled service, addressed at ``/p``.
        exports_resolver: See :class:`DataValidator`.

    Raises:
        SpecReferenceError: a reference is absolute or leaves the reader's root.
        ValueError: a file is missing or cannot be parsed or rendered.
    """
    listing_path = _join(service_dir, listing_file) if listing_file else _entry_file(reader, service_dir, "listing")
    listing = _load(reader, listing_path)
    offering = _load(reader, _entry_file(reader, service_dir, "offering"))
    if not listing.get("name"):
        listing["name"] = offering.get("name")
    provider = _load(reader, _entry_file(reader, service_dir, "provider"))

    # The checks are of the files as authored, which the steps below rewrite.
    authored = copy.deepcopy({"provider": provider, "offering": offering, "listing": listing}) if validate else {}

    provider = convert_convenience_fields_to_documents(provider)
    offering = convert_convenience_fields_to_documents(offering, instance_spec_field="instance_spec")
    listing = convert_convenience_fields_to_documents(listing)

    resolver = _Resolver(reader, key_for, inline)
    provider = resolver.resolve(provider, service_dir, {"listing": {}, "offering": {}, "provider": provider}, None)
    offering = resolver.resolve(
        offering, service_dir, {"listing": {}, "offering": offering, "provider": provider}, None
    )
    listing = resolver.resolve(
        listing, service_dir, {"listing": listing, "offering": offering, "provider": provider}, None
    )

    prepared = PreparedService(provider, offering, listing, resolver.documents)
    if validate:
        validator = _ReaderValidator(reader, service_dir, exports_resolver)
        prepared.errors = validator.validate_service(
            provider=authored["provider"],
            offering=authored["offering"],
            listing=authored["listing"],
            platform_service=platform_service,
        )
        prepared.warnings = [str(warning) for warning in validator.service_warnings(authored["offering"])]
    return prepared


def _inline_preset_files(node: Any) -> None:
    """Replace a preset's absolute file path with the file's content; refuse an authored one."""
    if isinstance(node, dict):
        file_path = node.get("file_path")
        if isinstance(file_path, _PresetPath):
            path = Path(file_path)
            node["file_content"] = _text(path.read_bytes())
            node["file_path"] = path.name
        elif isinstance(file_path, str) and os.path.isabs(file_path):
            raise SpecReferenceError(f"Absolute paths are not allowed: {file_path}")
        for value in node.values():
            _inline_preset_files(value)
    elif isinstance(node, list):
        for item in node:
            _inline_preset_files(item)


def prepare_member_template(reader: SpecReader, template_dir: str, *, name: str) -> dict[str, Any]:
    """A pooled service's member template (``template.json`` and its bodies), as an upload body.

    The template is named ``name``, the pooled service's folder name; a declared
    name must match. The three ``.j2`` bodies are included as text and
    ``$preset`` sentinels in the metadata are expanded.
    """
    meta_path = _join(template_dir, "template.json")
    if not reader.exists(meta_path):
        raise ValueError(f"missing {meta_path}")
    try:
        data = json.loads(reader.read(meta_path).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to parse {meta_path}: {exc}") from exc
    for legacy in ("schema", "schema_version", "time_created"):
        data.pop(legacy, None)

    declared = data.get("name")
    if declared is None:
        data["name"] = name
    elif declared != name:
        raise ValueError(f"{meta_path}: name {declared!r} does not match the pooled service folder {name!r}")

    for file_key, (body_key, default_name) in _MEMBER_BODY_FILES.items():
        file_name = data.pop(file_key, default_name)
        try:
            data[body_key] = _text(reader.read(_join(template_dir, file_name)))
        except FileNotFoundError:
            raise ValueError(f"{template_dir}: missing {file_name} ({body_key})")

    expanded: dict[str, Any] = _expand(data)
    _inline_preset_files(expanded)
    return expanded
