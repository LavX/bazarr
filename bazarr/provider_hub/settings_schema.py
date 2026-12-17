# coding=utf-8
"""The declarative settings page a plugin ships in ``plugin.json`` (``settings_page``).

A plugin describes its settings form, its connection test, the live option
lists it can fetch, the actions it offers (download or delete a model, for
example), the local assets it needs before it can run offline, and the managed
service it can lease. This module validates that declaration strictly and
offers the config sanitizer the host runs on every save, test and call, so the
host never needs code of its own for any one plugin.

Everything here is pure: no state, no filesystem, no worker.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from .manifest import ManifestValidationError

FIELD_TYPES = frozenset(
    {
        "choice",
        "text",
        "secret",
        "integer",
        "number",
        "toggle",
        "textarea",
        "model_picker",
        "service_picker",
        "object_list",
    }
)
OBJECT_LIST_SUBFIELD_TYPES = frozenset(
    {"text", "textarea", "integer", "number", "toggle", "choice"}
)
GRANTS = frozenset({"executable", "read_file"})
RESERVED_ACTION_IDS = frozenset({"prepare_service", "service_status"})

KEY_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
SLUG_RE = re.compile(r"\A[a-z][a-z0-9_-]{0,63}\Z")
OP_RE = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
SERVICE_ID_RE = re.compile(r"\A[a-z][a-z0-9_]{1,63}\Z")
CAPABILITY_RE = re.compile(r"\A[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*\Z")
MODEL_SLUG_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
EXECUTABLE_NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
EXTENSION_RE = re.compile(r"\A\.[A-Za-z0-9]{1,16}\Z")
PATH_PART_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")

MAX_SECTIONS = 32
MAX_FIELDS_PER_SECTION = 64
MAX_OBJECT_LIST_ITEMS = 200
MAX_OBJECT_LIST_FIELDS = 24
MAX_OPTIONS = 256
MAX_ACTIONS = 16
MAX_LOCAL_ASSETS = 16
MAX_CONDITION_VALUES = 32
MAX_INPUTS = 8
MAX_TEXT_LENGTH = 2048
MAX_TEXT_LENGTH_CAP = 65536
MAX_LABEL = 120
MAX_TITLE = 80
MAX_DESCRIPTION = 1000

_DEFAULT_PORT_OF = {"http": 80, "https": 443}
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})

_PAGE_KEYS = frozenset(
    {
        "slug",
        "title",
        "description",
        "test_action",
        "service_capability",
        "service_field",
        "service_mode_field",
        "service_mode_value",
        "origin_field",
        "sections",
        "actions",
        "local_assets",
    }
)
_SECTION_KEYS = frozenset({"id", "title", "description", "visible_when", "fields"})
_FIELD_KEYS = frozenset(
    {
        "key",
        "type",
        "label",
        "description",
        "default",
        "required",
        "options",
        "min",
        "max",
        "step",
        "placeholder",
        "visible_when",
        "options_op",
        "download_action",
        "delete_action",
        "grant",
        "executable_names",
        "companion_names",
        "extensions",
        "origin_bound_secret",
        "host_only",
        "free_text",
        "options_autoload",
        "options_depends_on",
        "max_length",
        "pattern",
        "url",
        "fields",
        "min_items",
        "max_items",
        "item_label_field",
        "add_label",
    }
)
_OPTION_KEYS = frozenset({"value", "label", "description"})
_ACTION_KEYS = frozenset(
    {
        "id",
        "op",
        "label",
        "description",
        "network",
        "heavy",
        "section",
        "visible_when",
        "params",
        "inputs",
        "result_field",
        "confirm",
    }
)
_INPUT_KEYS = frozenset({"key", "label", "placeholder", "required", "pattern"})
_ASSET_KEYS = frozenset(
    {
        "when",
        "model_field",
        "file_template",
        "dir_template",
        "required_files",
        "default_model",
        "allowed_models",
        "skip_prefix",
        "asset_id",
        "relative_path",
        "ggml_magic",
        "download_action",
    }
)


class SettingsValidationError(ValueError):
    """A config value does not satisfy the plugin's settings page."""

    def __init__(self, field_errors: Mapping[str, str]):
        self.field_errors = dict(field_errors)
        first = next(iter(self.field_errors.values()), "invalid settings")
        super().__init__(first)


@dataclass(frozen=True)
class FieldSpec:
    key: str
    type: str
    label: str
    default: Any
    required: bool = False
    options: tuple[Any, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    visible_when: Mapping[str, tuple[Any, ...]] | None = None
    section_visible_when: Mapping[str, tuple[Any, ...]] | None = None
    options_op: str | None = None
    options_depends_on: tuple[str, ...] = ()
    free_text: bool = False
    grant: str | None = None
    executable_names: tuple[str, ...] = ()
    companion_names: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    origin_bound_secret: bool = False
    host_only: bool = False
    max_length: int = MAX_TEXT_LENGTH
    pattern: re.Pattern[str] | None = None
    url: bool = False
    fields: tuple[FieldSpec, ...] = ()
    min_items: int = 0
    max_items: int = MAX_OBJECT_LIST_ITEMS
    item_label_field: str | None = None
    add_label: str = ""

    @property
    def secret(self) -> bool:
        return self.type == "secret"


@dataclass(frozen=True)
class ActionInputSpec:
    key: str
    label: str
    required: bool = False
    pattern: re.Pattern[str] | None = None


@dataclass(frozen=True)
class ActionSpec:
    id: str
    op: str
    label: str
    network: bool = False
    heavy: bool = False
    visible_when: Mapping[str, tuple[Any, ...]] | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    inputs: tuple[ActionInputSpec, ...] = ()
    result_field: str | None = None

    @property
    def input_keys(self) -> tuple[str, ...]:
        return tuple(item.key for item in self.inputs)


@dataclass(frozen=True)
class LocalAssetRule:
    when: Mapping[str, Any]
    download_action: str
    model_field: str | None = None
    file_template: str | None = None
    dir_template: str | None = None
    required_files: tuple[str, ...] = ()
    default_model: str | None = None
    allowed_models: tuple[str, ...] = ()
    skip_prefix: str | None = None
    asset_id: str | None = None
    relative_path: str | None = None
    ggml_magic: bool = False


@dataclass(frozen=True)
class SettingsPage:
    raw: Mapping[str, Any]
    slug: str
    title: str
    fields: Mapping[str, FieldSpec]
    actions: Mapping[str, ActionSpec]
    local_assets: tuple[LocalAssetRule, ...] = ()
    test_op: str = "test"
    origin_field: str | None = None
    service_capability: str | None = None
    service_field: str | None = None
    service_mode_field: str | None = None
    service_mode_value: Any = None

    @property
    def secret_keys(self) -> tuple[str, ...]:
        return tuple(key for key, spec in self.fields.items() if spec.secret)

    @property
    def config_keys(self) -> tuple[str, ...]:
        return tuple(key for key, spec in self.fields.items() if not spec.secret)

    def defaults(self) -> dict[str, Any]:
        return {
            key: copy.deepcopy(spec.default)
            for key, spec in self.fields.items()
            if not spec.secret
        }

    def as_json(self) -> dict[str, Any]:
        return copy.deepcopy(dict(self.raw))

    def service_selected(self, config: Mapping[str, Any]) -> bool:
        """Whether ``config`` asks for the managed service this page can lease."""
        if not self.service_capability or not self.service_mode_field:
            return False
        spec = self.fields[self.service_mode_field]
        return _same(spec, config.get(self.service_mode_field), self.service_mode_value)

    def field_visible(self, key: str, config: Mapping[str, Any]) -> bool:
        spec = self.fields.get(key)
        if spec is None:
            return False
        return evaluate_when(self, spec.section_visible_when, config) and evaluate_when(
            self, spec.visible_when, config
        )


# --------------------------------------------------------------------------- parsing


def _fail(message: str) -> ManifestValidationError:
    return ManifestValidationError(f"settings_page: {message}")


def _check_keys(value: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise _fail(f"{where} has unknown keys: {', '.join(unknown)}")


def _text(value: Any, where: str, *, limit: int, required: bool = True) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise _fail(f"{where} must be a non-empty string")
    if len(value) > limit or "\x00" in value:
        raise _fail(f"{where} is too long or contains invalid characters")
    return value


def _bool(value: Any, where: str) -> bool:
    if value is None:
        return False
    if not isinstance(value, bool):
        raise _fail(f"{where} must be true or false")
    return value


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _number(value: Any, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _fail(f"{where} must be a number")
    if not math.isfinite(float(value)):
        raise _fail(f"{where} must be finite")
    return float(value)


def _names(value: Any, where: str, regex: re.Pattern[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > 16:
        raise _fail(f"{where} must be a list of at most 16 names")
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not regex.match(item) or item in names:
            raise _fail(f"{where} entries must be distinct safe names")
        names.append(item)
    return tuple(names)


def _condition(
    value: Any, where: str, *, list_values: bool = True
) -> dict[str, tuple[Any, ...]] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not value or len(value) > 16:
        raise _fail(f"{where} must be a non-empty object of at most 16 fields")
    parsed: dict[str, tuple[Any, ...]] = {}
    for key, expected in value.items():
        if not isinstance(key, str) or not KEY_RE.match(key):
            raise _fail(f"{where} names an invalid field: {key!r}")
        items = expected if isinstance(expected, list) else [expected]
        if (
            not items
            or len(items) > MAX_CONDITION_VALUES
            or not all(_scalar(item) for item in items)
            or (not list_values and isinstance(expected, list))
        ):
            raise _fail(f"{where}.{key} must be a scalar or a short list of scalars")
        parsed[key] = tuple(items)
    return parsed


def _safe_relative(path: Any, where: str) -> str:
    if not isinstance(path, str) or not path or len(path) > 255 or "\\" in path:
        raise _fail(f"{where} must be a relative POSIX path")
    pure = PurePosixPath(path)
    if pure.is_absolute() or PureWindowsPath(path).drive:
        raise _fail(f"{where} must be relative")
    for part in pure.parts:
        candidate = part.replace("{model}", "model")
        if part in ("", ".", "..") or not PATH_PART_RE.match(candidate):
            raise _fail(f"{where} contains an unsafe path part: {part!r}")
    return path


def _template(value: Any, where: str) -> str:
    text = _safe_relative(value, where)
    stripped = text.replace("{model}", "")
    if "{" in stripped or "}" in stripped:
        raise _fail(f"{where} may only use the {{model}} placeholder")
    if "{model}" not in text:
        raise _fail(f"{where} must use the {{model}} placeholder")
    return text


def _options(value: Any, where: str) -> tuple[Any, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_OPTIONS:
        raise _fail(f"{where} must be a list of at most {MAX_OPTIONS} options")
    values: list[Any] = []
    for index, option in enumerate(value):
        if not isinstance(option, dict):
            raise _fail(f"{where}[{index}] must be an object")
        _check_keys(option, _OPTION_KEYS, f"{where}[{index}]")
        raw = option.get("value")
        if isinstance(raw, bool) or not isinstance(raw, (str, int)) or raw in values:
            raise _fail(f"{where}[{index}].value must be a distinct string or integer")
        _text(option.get("label"), f"{where}[{index}].label", limit=MAX_LABEL)
        _text(
            option.get("description"),
            f"{where}[{index}].description",
            limit=MAX_DESCRIPTION,
            required=False,
        )
        values.append(raw)
    return tuple(values)


def _parse_field(
    raw: Any,
    where: str,
    section_when: Mapping[str, tuple[Any, ...]] | None,
    *,
    allow_object_list: bool = True,
) -> FieldSpec:
    if not isinstance(raw, dict):
        raise _fail(f"{where} must be an object")
    _check_keys(raw, _FIELD_KEYS, where)
    key = raw.get("key")
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise _fail(f"{where}.key must match {KEY_RE.pattern}")
    where = f"field {key}"
    kind = raw.get("type")
    if kind not in FIELD_TYPES:
        raise _fail(f"{where}.type must be one of {', '.join(sorted(FIELD_TYPES))}")
    if not allow_object_list and kind not in OBJECT_LIST_SUBFIELD_TYPES:
        raise _fail(f"{where}.type {kind!r} is not allowed inside an object_list field")
    label = _text(raw.get("label"), f"{where}.label", limit=MAX_LABEL)
    _text(
        raw.get("description"),
        f"{where}.description",
        limit=MAX_DESCRIPTION,
        required=False,
    )
    _text(
        raw.get("placeholder"), f"{where}.placeholder", limit=MAX_LABEL, required=False
    )
    options = _options(raw.get("options"), f"{where}.options")
    options_op = raw.get("options_op")
    if options_op is not None and (
        not isinstance(options_op, str) or not OP_RE.match(options_op)
    ):
        raise _fail(f"{where}.options_op must be an operation name")
    options_depends_on = _names(
        raw.get("options_depends_on"), f"{where}.options_depends_on", KEY_RE
    )
    if key in options_depends_on:
        raise _fail(f"{where}.options_depends_on cannot depend on itself")
    if not allow_object_list and (
        options_op is not None
        or options_depends_on
        or raw.get("options_autoload") is not None
        or raw.get("download_action") is not None
        or raw.get("delete_action") is not None
    ):
        raise _fail(
            f"{where}: dynamic options and model actions are not allowed inside object_list"
        )
    if kind == "choice" and not options and not options_op:
        raise _fail(f"{where} is a choice and needs options or options_op")
    minimum = _number(raw.get("min"), f"{where}.min")
    maximum = _number(raw.get("max"), f"{where}.max")
    _number(raw.get("step"), f"{where}.step")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise _fail(f"{where}.min must not exceed max")
    if (minimum is not None or maximum is not None) and kind not in (
        "integer",
        "number",
    ):
        raise _fail(f"{where}: min and max apply to integer and number fields only")
    max_length = raw.get("max_length", MAX_TEXT_LENGTH)
    if (
        isinstance(max_length, bool)
        or not isinstance(max_length, int)
        or not 1 <= max_length <= MAX_TEXT_LENGTH_CAP
    ):
        raise _fail(f"{where}.max_length must be an integer 1..{MAX_TEXT_LENGTH_CAP}")
    pattern = None
    if raw.get("pattern") is not None:
        source = _text(raw.get("pattern"), f"{where}.pattern", limit=256)
        try:
            pattern = re.compile(source)
        except re.error as exc:
            raise _fail(f"{where}.pattern is not a valid regular expression") from exc
    url = _bool(raw.get("url"), f"{where}.url")
    required_flag = _bool(raw.get("required"), f"{where}.required")
    free_text = _bool(raw.get("free_text"), f"{where}.free_text")
    options_autoload = _bool(raw.get("options_autoload"), f"{where}.options_autoload")
    if (free_text or options_autoload) and kind not in ("model_picker", "choice"):
        raise _fail(
            f"{where}: free_text and options_autoload apply to choice and model_picker fields only"
        )
    origin_bound = _bool(raw.get("origin_bound_secret"), f"{where}.origin_bound_secret")
    if origin_bound and kind != "secret":
        raise _fail(f"{where}: origin_bound_secret applies to secret fields only")
    host_only = _bool(raw.get("host_only"), f"{where}.host_only")
    if host_only and kind != "secret":
        raise _fail(f"{where}: host_only applies to secret fields only")
    if (url or pattern is not None) and kind not in (
        "text",
        "textarea",
        "model_picker",
    ):
        raise _fail(f"{where}: url and pattern apply to text fields only")
    if kind == "object_list" and (
        options
        or options_op is not None
        or options_depends_on
        or raw.get("download_action") is not None
        or raw.get("delete_action") is not None
    ):
        raise _fail(f"{where}: object_list cannot declare options or model actions")
    grant = raw.get("grant")
    executable_names: tuple[str, ...] = ()
    companion_names: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    if grant is not None:
        if not allow_object_list:
            raise _fail(f"{where}: grants are not allowed inside object_list")
        if grant not in GRANTS:
            raise _fail(f"{where}.grant must be executable or read_file")
        if kind != "text":
            raise _fail(f"{where}: grants apply to text fields only")
    if grant == "executable":
        executable_names = _names(
            raw.get("executable_names"), f"{where}.executable_names", EXECUTABLE_NAME_RE
        )
        if not executable_names:
            raise _fail(f"{where} grants an executable and needs executable_names")
        companion_names = _names(
            raw.get("companion_names"), f"{where}.companion_names", EXECUTABLE_NAME_RE
        )
    elif (
        raw.get("executable_names") is not None
        or raw.get("companion_names") is not None
    ):
        raise _fail(f"{where}: executable_names need grant executable")
    if grant == "read_file":
        extensions = tuple(
            item.lower()
            for item in _names(
                raw.get("extensions"), f"{where}.extensions", EXTENSION_RE
            )
        )
    elif raw.get("extensions") is not None:
        raise _fail(f"{where}: extensions need grant read_file")

    sub_fields: tuple[FieldSpec, ...] = ()
    min_items = 0
    max_items = MAX_OBJECT_LIST_ITEMS
    item_label_field: str | None = None
    add_label = ""
    if kind == "object_list":
        raw_sub = raw.get("fields")
        if (
            not isinstance(raw_sub, list)
            or not raw_sub
            or len(raw_sub) > MAX_OBJECT_LIST_FIELDS
        ):
            raise _fail(
                f"{where}.fields must list 1..{MAX_OBJECT_LIST_FIELDS} sub-fields"
            )
        parsed_sub: list[FieldSpec] = []
        sub_keys: set[str] = set()
        for sub_idx, raw_sf in enumerate(raw_sub):
            sf_spec = _parse_field(
                raw_sf,
                f"{where}.fields[{sub_idx}]",
                None,
                allow_object_list=False,
            )
            if sf_spec.key in sub_keys:
                raise _fail(
                    f"{where}.fields declares duplicate sub-field {sf_spec.key}"
                )
            sub_keys.add(sf_spec.key)
            parsed_sub.append(sf_spec)
        for sf_spec in parsed_sub:
            for dep in sf_spec.visible_when or {}:
                if dep not in sub_keys or dep == sf_spec.key:
                    raise _fail(
                        f"{where}.fields.{sf_spec.key}.visible_when names an invalid sub-field: {dep}"
                    )
        sub_fields = tuple(parsed_sub)
        raw_min = raw.get("min_items", 0)
        if isinstance(raw_min, bool) or not isinstance(raw_min, int) or raw_min < 0:
            raise _fail(f"{where}.min_items must be a non-negative integer")
        min_items = raw_min
        raw_max = raw.get("max_items", MAX_OBJECT_LIST_ITEMS)
        if (
            isinstance(raw_max, bool)
            or not isinstance(raw_max, int)
            or not 1 <= raw_max <= MAX_OBJECT_LIST_ITEMS
        ):
            raise _fail(
                f"{where}.max_items must be an integer 1..{MAX_OBJECT_LIST_ITEMS}"
            )
        max_items = raw_max
        if min_items > max_items:
            raise _fail(f"{where}.min_items must not exceed max_items")
        raw_label_field = raw.get("item_label_field")
        if raw_label_field is not None:
            if (
                not isinstance(raw_label_field, str)
                or not KEY_RE.match(raw_label_field)
                or raw_label_field not in sub_keys
            ):
                raise _fail(f"{where}.item_label_field must name a declared sub-field")
            item_label_field = raw_label_field
        add_label = _text(
            raw.get("add_label"), f"{where}.add_label", limit=MAX_LABEL, required=False
        )
    else:
        for ol_key in (
            "fields",
            "min_items",
            "max_items",
            "item_label_field",
            "add_label",
        ):
            if raw.get(ol_key) is not None:
                raise _fail(f"{where}: {ol_key} applies to object_list fields only")

    spec = FieldSpec(
        key=key,
        type=kind,
        label=label,
        default=None,
        required=required_flag,
        options=options,
        minimum=minimum,
        maximum=maximum,
        visible_when=_condition(raw.get("visible_when"), f"{where}.visible_when"),
        section_visible_when=section_when,
        options_op=options_op,
        options_depends_on=options_depends_on,
        free_text=free_text,
        grant=grant,
        executable_names=executable_names,
        companion_names=companion_names,
        extensions=extensions,
        origin_bound_secret=origin_bound,
        host_only=host_only,
        max_length=max_length,
        pattern=pattern,
        url=url,
        fields=sub_fields,
        min_items=min_items,
        max_items=max_items,
        item_label_field=item_label_field,
        add_label=add_label,
    )
    return replace(
        spec, default=_default_for(spec, raw.get("default"), "default" in raw)
    )


def _default_for(spec: FieldSpec, value: Any, present: bool) -> Any:
    if spec.secret:
        if present and value not in (None, ""):
            raise _fail(f"field {spec.key}: a secret cannot carry a default")
        return ""
    if (
        not present
        or value is None
        or (value == "" and spec.type in ("integer", "number"))
    ):
        if spec.type == "toggle":
            return False
        if spec.type == "choice":
            return spec.options[0] if spec.options else ""
        if spec.type == "object_list":
            return []
        if spec.type in ("integer", "number"):
            base = spec.minimum if spec.minimum is not None else 0
            return int(base) if spec.type == "integer" else float(base)
        if spec.grant == "executable":
            return spec.executable_names[0]
        return ""
    try:
        return coerce_value(spec, value)
    except ValueError as exc:
        raise _fail(f"field {spec.key}: default is invalid ({exc})") from exc


def _parse_action(
    raw: Any, index: int, sdk_methods: frozenset[str] | None
) -> ActionSpec:
    where = f"actions[{index}]"
    if not isinstance(raw, dict):
        raise _fail(f"{where} must be an object")
    _check_keys(raw, _ACTION_KEYS, where)
    action_id = raw.get("id")
    if not isinstance(action_id, str) or not KEY_RE.match(action_id):
        raise _fail(f"{where}.id must match {KEY_RE.pattern}")
    if action_id in RESERVED_ACTION_IDS:
        raise _fail(f"{where}.id {action_id} is reserved for the host")
    op = raw.get("op")
    if not isinstance(op, str) or not OP_RE.match(op) or op == "describe":
        raise _fail(f"{where}.op must be an operation name")
    if sdk_methods is not None and op not in sdk_methods:
        raise _fail(f"{where}.op {op} is not an operation of this plugin kind")
    label = _text(raw.get("label"), f"{where}.label", limit=MAX_LABEL)
    _text(
        raw.get("description"),
        f"{where}.description",
        limit=MAX_DESCRIPTION,
        required=False,
    )
    confirm = raw.get("confirm")
    if confirm is not None and not isinstance(confirm, bool):
        _text(confirm, f"{where}.confirm", limit=MAX_DESCRIPTION, required=False)
    section = raw.get("section")
    if section is not None and (
        not isinstance(section, str) or not KEY_RE.match(section)
    ):
        raise _fail(f"{where}.section must be a section id")
    visible_when = _condition(raw.get("visible_when"), f"{where}.visible_when")
    params = raw.get("params") or {}
    if (
        not isinstance(params, dict)
        or len(params) > 16
        or not all(isinstance(k, str) and KEY_RE.match(k) for k in params)
        or not all(_scalar(v) for v in params.values())
    ):
        raise _fail(f"{where}.params must be an object of scalar values")
    inputs = raw.get("inputs") or []
    if not isinstance(inputs, list) or len(inputs) > MAX_INPUTS:
        raise _fail(f"{where}.inputs must be a list of at most {MAX_INPUTS} inputs")
    parsed_inputs: list[ActionInputSpec] = []
    seen_input_keys: set[str] = set()
    for position, item in enumerate(inputs):
        spot = f"{where}.inputs[{position}]"
        if not isinstance(item, dict):
            raise _fail(f"{spot} must be an object")
        _check_keys(item, _INPUT_KEYS, spot)
        key = item.get("key")
        if not isinstance(key, str) or not KEY_RE.match(key) or key in seen_input_keys:
            raise _fail(f"{spot}.key must be a distinct field name")
        input_label = _text(item.get("label"), f"{spot}.label", limit=MAX_LABEL)
        _text(
            item.get("placeholder"),
            f"{spot}.placeholder",
            limit=MAX_LABEL,
            required=False,
        )
        input_required = _bool(item.get("required"), f"{spot}.required")
        input_pattern = None
        if item.get("pattern") is not None:
            try:
                input_pattern = re.compile(
                    _text(item.get("pattern"), f"{spot}.pattern", limit=256)
                )
            except re.error as exc:
                raise _fail(
                    f"{spot}.pattern is not a valid regular expression"
                ) from exc
        seen_input_keys.add(key)
        parsed_inputs.append(
            ActionInputSpec(
                key=key,
                label=input_label,
                required=input_required,
                pattern=input_pattern,
            )
        )
    result_field = raw.get("result_field")
    if result_field is not None and (
        not isinstance(result_field, str) or not KEY_RE.match(result_field)
    ):
        raise _fail(f"{where}.result_field must be a field name")
    return ActionSpec(
        id=action_id,
        op=op,
        label=label,
        network=_bool(raw.get("network"), f"{where}.network"),
        heavy=_bool(raw.get("heavy"), f"{where}.heavy"),
        visible_when=visible_when,
        params=dict(params),
        inputs=tuple(parsed_inputs),
        result_field=result_field,
    )


def _parse_asset(raw: Any, index: int) -> LocalAssetRule:
    where = f"local_assets[{index}]"
    if not isinstance(raw, dict):
        raise _fail(f"{where} must be an object")
    _check_keys(raw, _ASSET_KEYS, where)
    when = _condition(raw.get("when"), f"{where}.when", list_values=False)
    if when is None:
        raise _fail(f"{where}.when is required")
    download_action = raw.get("download_action", "download_model")
    if not isinstance(download_action, str) or not KEY_RE.match(download_action):
        raise _fail(f"{where}.download_action must be an action id")
    ggml_magic = _bool(raw.get("ggml_magic"), f"{where}.ggml_magic")
    common = {
        "when": {key: values[0] for key, values in when.items()},
        "download_action": download_action,
        "ggml_magic": ggml_magic,
    }
    has_model = raw.get("model_field") is not None
    has_asset = raw.get("asset_id") is not None
    if has_model == has_asset:
        raise _fail(f"{where} needs exactly one of model_field or asset_id")
    if has_asset:
        for key in (
            "file_template",
            "dir_template",
            "required_files",
            "default_model",
            "allowed_models",
            "skip_prefix",
        ):
            if raw.get(key) is not None:
                raise _fail(f"{where}: {key} needs model_field")
        asset_id = raw.get("asset_id")
        if not isinstance(asset_id, str) or not MODEL_SLUG_RE.match(asset_id):
            raise _fail(f"{where}.asset_id must be a safe name")
        return LocalAssetRule(
            **common,
            asset_id=asset_id,
            relative_path=_safe_relative(
                raw.get("relative_path"), f"{where}.relative_path"
            ),
        )
    if raw.get("relative_path") is not None:
        raise _fail(f"{where}: relative_path needs asset_id")
    model_field = raw.get("model_field")
    if not isinstance(model_field, str) or not KEY_RE.match(model_field):
        raise _fail(f"{where}.model_field must be a field name")
    file_template = raw.get("file_template")
    dir_template = raw.get("dir_template")
    if (file_template is None) == (dir_template is None):
        raise _fail(f"{where} needs exactly one of file_template or dir_template")
    required_files: tuple[str, ...] = ()
    if dir_template is not None:
        files = raw.get("required_files")
        if not isinstance(files, list) or not files or len(files) > 32:
            raise _fail(f"{where}.required_files must list 1..32 files")
        required_files = tuple(
            _safe_relative(item, f"{where}.required_files") for item in files
        )
        if any("{" in item for item in required_files):
            raise _fail(f"{where}.required_files may not use placeholders")
    elif raw.get("required_files") is not None:
        raise _fail(f"{where}: required_files need dir_template")
    default_model = raw.get("default_model")
    if default_model is not None and (
        not isinstance(default_model, str) or not MODEL_SLUG_RE.match(default_model)
    ):
        raise _fail(f"{where}.default_model must be a safe model name")
    allowed_models = _names(
        raw.get("allowed_models"), f"{where}.allowed_models", MODEL_SLUG_RE
    )
    if allowed_models and default_model not in allowed_models:
        raise _fail(f"{where}.default_model must be one of allowed_models")
    skip_prefix = raw.get("skip_prefix")
    if skip_prefix is not None:
        skip_prefix = _text(skip_prefix, f"{where}.skip_prefix", limit=64)
    return LocalAssetRule(
        **common,
        model_field=model_field,
        file_template=_template(file_template, f"{where}.file_template")
        if file_template is not None
        else None,
        dir_template=_template(dir_template, f"{where}.dir_template")
        if dir_template is not None
        else None,
        required_files=required_files,
        default_model=default_model,
        allowed_models=allowed_models,
        skip_prefix=skip_prefix,
    )


def sdk_methods_for(kind_api: str | None) -> frozenset[str] | None:
    """The operations the bundled SDK declares for ``kind_api``, or None when it declares none."""
    if not kind_api:
        return None
    spec = sdk_method_specs(kind_api)
    return frozenset(spec) if spec else None


def sdk_method_specs(kind_api: str) -> dict[str, Any]:
    """The MethodSpec of each operation of ``kind_api`` in the SDK bundled with the host."""
    import importlib

    try:
        from .sdk_dist.bazarr_plugin_sdk import kinds as sdk_kinds

        module_name = sdk_kinds._KIND_MODULES.get(kind_api)
        if module_name is None:
            return {}
        module: Any = importlib.import_module(f"provider_hub.sdk_dist.{module_name}")
        return dict(module.SPEC.methods)
    except Exception:
        return {}


def parse_settings_page(
    value: Any, *, plugin_id: str, kind_api: str | None = None
) -> SettingsPage:
    """Validate a ``settings_page`` declaration; raises ManifestValidationError."""
    if not isinstance(value, dict):
        raise _fail("must be an object")
    _check_keys(value, _PAGE_KEYS, "settings_page")
    slug = value.get("slug", plugin_id)
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        raise _fail(f"slug must match {SLUG_RE.pattern}")
    title = _text(value.get("title"), "title", limit=MAX_TITLE)
    _text(
        value.get("description"), "description", limit=MAX_DESCRIPTION, required=False
    )

    test_op = "test"
    test_action = value.get("test_action")
    sdk_methods = sdk_methods_for(kind_api)
    if test_action is not None:
        if not isinstance(test_action, dict):
            raise _fail("test_action must be an object")
        _check_keys(test_action, frozenset({"label", "op"}), "test_action")
        _text(test_action.get("label"), "test_action.label", limit=MAX_LABEL)
        test_op = test_action.get("op", "test")
        if not isinstance(test_op, str) or not OP_RE.match(test_op):
            raise _fail("test_action.op must be an operation name")
        if sdk_methods is not None and test_op not in sdk_methods:
            raise _fail(
                f"test_action.op {test_op} is not an operation of this plugin kind"
            )

    sections = value.get("sections")
    if not isinstance(sections, list) or not sections or len(sections) > MAX_SECTIONS:
        raise _fail(f"sections must list 1..{MAX_SECTIONS} sections")
    fields: dict[str, FieldSpec] = {}
    section_ids: set[str] = set()
    conditions: list[tuple[str, Mapping[str, tuple[Any, ...]] | None]] = []
    for index, section in enumerate(sections):
        where = f"sections[{index}]"
        if not isinstance(section, dict):
            raise _fail(f"{where} must be an object")
        _check_keys(section, _SECTION_KEYS, where)
        section_id = section.get("id")
        if (
            not isinstance(section_id, str)
            or not KEY_RE.match(section_id)
            or section_id in section_ids
        ):
            raise _fail(f"{where}.id must be a distinct section id")
        section_ids.add(section_id)
        _text(section.get("title"), f"{where}.title", limit=MAX_TITLE)
        _text(
            section.get("description"),
            f"{where}.description",
            limit=MAX_DESCRIPTION,
            required=False,
        )
        section_when = _condition(section.get("visible_when"), f"{where}.visible_when")
        conditions.append((where, section_when))
        section_fields = section.get("fields")
        if (
            not isinstance(section_fields, list)
            or not section_fields
            or len(section_fields) > MAX_FIELDS_PER_SECTION
        ):
            raise _fail(f"{where}.fields must list 1..{MAX_FIELDS_PER_SECTION} fields")
        for position, raw_field in enumerate(section_fields):
            spec = _parse_field(raw_field, f"{where}.fields[{position}]", section_when)
            if spec.key in fields:
                raise _fail(f"field {spec.key} is declared twice")
            fields[spec.key] = spec
            conditions.append((f"field {spec.key}", spec.visible_when))

    raw_actions = value.get("actions") or []
    if not isinstance(raw_actions, list) or len(raw_actions) > MAX_ACTIONS:
        raise _fail(f"actions must list at most {MAX_ACTIONS} actions")
    actions: dict[str, ActionSpec] = {}
    for index, raw_action in enumerate(raw_actions):
        action = _parse_action(raw_action, index, sdk_methods)
        if action.id in actions:
            raise _fail(f"action {action.id} is declared twice")
        if (
            raw_action.get("section") is not None
            and raw_action["section"] not in section_ids
        ):
            raise _fail(f"action {action.id} names an unknown section")
        conditions.append((f"action {action.id}", action.visible_when))
        actions[action.id] = action
    method_specs = sdk_method_specs(kind_api) if kind_api else {}
    for action in actions.values():
        declared = set(getattr(method_specs.get(action.op), "params", ()) or ())
        for key in (*action.params, *action.input_keys):
            if key == "config" or (key in fields and key not in declared):
                raise _fail(
                    f"action {action.id} input or param {key} would override a settings field"
                )

    raw_assets = value.get("local_assets") or []
    if not isinstance(raw_assets, list) or len(raw_assets) > MAX_LOCAL_ASSETS:
        raise _fail(f"local_assets must list at most {MAX_LOCAL_ASSETS} rules")
    assets = tuple(_parse_asset(item, index) for index, item in enumerate(raw_assets))

    for where, condition in conditions:
        for key in condition or {}:
            if key not in fields or fields[key].secret:
                raise _fail(f"{where}.visible_when names an undeclared field: {key}")
            if fields[key].type == "object_list":
                raise _fail(
                    f"{where}.visible_when cannot reference object_list field: {key}"
                )
    for spec in fields.values():
        for attr in ("download_action", "delete_action"):
            ref = _raw_field(value, spec.key).get(attr)
            if ref is not None and ref not in actions:
                raise _fail(
                    f"field {spec.key}.{attr} names an undeclared action: {ref}"
                )
        if (
            sdk_methods is not None
            and spec.options_op
            and spec.options_op not in sdk_methods
        ):
            raise _fail(
                f"field {spec.key}.options_op is not an operation of this plugin kind"
            )
        for dep in spec.options_depends_on:
            if dep not in fields or fields[dep].secret:
                raise _fail(
                    f"field {spec.key}.options_depends_on names an undeclared field: {dep}"
                )
            if fields[dep].type == "object_list":
                raise _fail(
                    f"field {spec.key}.options_depends_on cannot reference object_list field: {dep}"
                )
    visit_state: dict[str, int] = {}

    def _check_dep_cycle(node: str) -> None:
        state = visit_state.get(node, 0)
        if state == 1:
            raise _fail(f"field {node}.options_depends_on contains a dependency cycle")
        if state == 2:
            return
        visit_state[node] = 1
        for dep in fields[node].options_depends_on:
            _check_dep_cycle(dep)
        visit_state[node] = 2

    for key in fields:
        if fields[key].options_depends_on:
            _check_dep_cycle(key)
    for index, rule in enumerate(assets):
        where = f"local_assets[{index}]"
        for key in rule.when:
            if key not in fields or fields[key].secret:
                raise _fail(f"{where}.when names an undeclared field: {key}")
        if rule.model_field is not None and (
            rule.model_field not in fields or fields[rule.model_field].secret
        ):
            raise _fail(f"{where}.model_field names an undeclared field")
        action = actions.get(rule.download_action)
        if action is None or not action.network:
            raise _fail(f"{where}.download_action must name a declared network action")

    origin_field = value.get("origin_field")
    if origin_field is not None:
        spec = fields.get(origin_field) if isinstance(origin_field, str) else None
        if spec is None or spec.type != "text":
            raise _fail("origin_field must name a declared text field")
    elif any(spec.origin_bound_secret for spec in fields.values()):
        raise _fail("origin_bound_secret needs origin_field")

    capability = value.get("service_capability")
    mode_field = value.get("service_mode_field")
    mode_value = value.get("service_mode_value")
    service_field = value.get("service_field")
    if any(
        item is not None for item in (capability, mode_field, mode_value, service_field)
    ):
        if not isinstance(capability, str) or not CAPABILITY_RE.match(capability):
            raise _fail("service_capability must be a capability id")
        if origin_field is None:
            raise _fail(
                "service_capability needs origin_field to hand the lease address over"
            )
        mode_spec = fields.get(mode_field) if isinstance(mode_field, str) else None
        if mode_spec is None or mode_spec.secret or mode_spec.type == "object_list":
            raise _fail("service_mode_field must name a declared field")
        if not _scalar(mode_value) or mode_value is None:
            raise _fail("service_mode_value must be a scalar")
        if mode_spec.type == "choice" and mode_value not in mode_spec.options:
            raise _fail("service_mode_value must be one of the mode field's options")
        if service_field is not None:
            service_spec = (
                fields.get(service_field) if isinstance(service_field, str) else None
            )
            if service_spec is None or service_spec.type != "service_picker":
                raise _fail("service_field must name a declared service_picker field")

    return SettingsPage(
        raw=copy.deepcopy(value),
        slug=slug,
        title=title,
        fields=fields,
        actions=actions,
        local_assets=assets,
        test_op=test_op,
        origin_field=origin_field,
        service_capability=capability,
        service_field=service_field,
        service_mode_field=mode_field,
        service_mode_value=mode_value,
    )


def _raw_field(page: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    for section in page.get("sections") or ():
        for item in section.get("fields") or ():
            if isinstance(item, dict) and item.get("key") == key:
                return item
    return {}


# --------------------------------------------------------------------------- values


def coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return default


def _clean_text(value: Any) -> str:
    text = "" if value is None else str(value).strip()
    if "\x00" in text:
        raise ValueError("contains invalid characters")
    return text


def _validate_executable(spec: FieldSpec, text: str) -> str:
    if not text:
        return spec.executable_names[0]
    names = {name.lower() for name in spec.executable_names}
    if text.lower() in names:
        return text
    path = (
        PurePosixPath(text)
        if not PureWindowsPath(text).drive
        else PureWindowsPath(text)
    )
    if not path.is_absolute() or path.name.lower() not in names:
        raise ValueError(
            f"must be {' or '.join(spec.executable_names)} or an absolute path to one of them"
        )
    return text


def coerce_value(spec: FieldSpec, value: Any) -> Any:
    """Return ``value`` coerced to the field's type; raises ValueError with a short reason."""
    kind = spec.type
    if kind == "toggle":
        return coerce_bool(value)
    if kind == "integer":
        if value in (None, ""):
            return spec.default if spec.default is not None else 0
        if isinstance(value, bool):
            raise ValueError("must be an integer")
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("must be an integer") from exc
        if isinstance(value, float) and number != value:
            raise ValueError("must be an integer")
        _check_range(spec, number)
        return number
    if kind == "number":
        if value in (None, ""):
            return spec.default if spec.default is not None else 0.0
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("must be a number") from exc
        if not math.isfinite(number):
            raise ValueError("must be a finite number")
        _check_range(spec, number)
        return number
    if kind == "choice":
        if isinstance(value, (bool, dict, list)):
            raise ValueError(
                "must be one of the listed options"
                if spec.options
                else "must be a string"
            )
        for option in spec.options:
            if value == option or (
                isinstance(option, str) and _clean_text(value) == option
            ):
                return option
        lowered = _clean_text(value).lower()
        for option in spec.options:
            if isinstance(option, str) and option.lower() == lowered:
                return option
        if spec.options_op or spec.free_text:
            text = _clean_text(value)
            if len(text) > spec.max_length:
                raise ValueError(f"must be at most {spec.max_length} characters")
            return text
        listed = ", ".join(str(option) for option in spec.options)
        raise ValueError(f"must be one of {listed}")
    if kind == "object_list":
        if value is None:
            items_raw: list[Any] = []
        elif isinstance(value, list):
            items_raw = value
        else:
            raise ValueError("must be a list of objects")
        if len(items_raw) < spec.min_items:
            raise ValueError(f"must contain at least {spec.min_items} items")
        if len(items_raw) > spec.max_items:
            raise ValueError(f"must contain at most {spec.max_items} items")
        coerced_rows: list[dict[str, Any]] = []
        for idx, row in enumerate(items_raw):
            if not isinstance(row, Mapping):
                raise ValueError(f"item {idx + 1} must be an object")
            out_row: dict[str, Any] = {}
            for sub in spec.fields:
                if sub.key in row and row[sub.key] is not None:
                    try:
                        out_row[sub.key] = coerce_value(sub, row[sub.key])
                    except ValueError as exc:
                        raise ValueError(f"item {idx + 1} {sub.label}: {exc}") from exc
                else:
                    out_row[sub.key] = copy.deepcopy(sub.default)
            coerced_rows.append(out_row)
        return coerced_rows
    if kind == "service_picker":
        text = _clean_text(value).lower()
        if text and not SERVICE_ID_RE.match(text):
            raise ValueError("must be empty or a plugin id")
        return text
    if isinstance(value, (dict, list)):
        raise ValueError("must be a string")
    text = _clean_text(value)
    if len(text) > spec.max_length:
        raise ValueError(f"must be at most {spec.max_length} characters")
    if spec.grant == "executable":
        return _validate_executable(spec, text)
    if not text:
        return ""
    if spec.grant == "read_file":
        path = (
            PurePosixPath(text)
            if not PureWindowsPath(text).drive
            else PureWindowsPath(text)
        )
        if not path.is_absolute():
            raise ValueError("must be an absolute file path")
        if spec.extensions and path.suffix.lower() not in spec.extensions:
            raise ValueError(f"must end with {' or '.join(spec.extensions)}")
    if spec.url:
        if origin_of(text) is None:
            raise ValueError("must be a valid http:// or https:// URL")
    if spec.pattern is not None and not spec.pattern.fullmatch(text):
        raise ValueError("does not match the expected format")
    return text


def _check_range(spec: FieldSpec, number: float) -> None:
    low, high = spec.minimum, spec.maximum
    if (low is not None and number < low) or (high is not None and number > high):
        if low is not None and high is not None:
            raise ValueError(f"must be between {_fmt(low)} and {_fmt(high)}")
        if low is not None:
            raise ValueError(f"must be at least {_fmt(low)}")
        raise ValueError(f"must be at most {_fmt(high)}")


def _fmt(number: float | None) -> str:
    if number is None:
        return ""
    return str(int(number)) if float(number).is_integer() else str(number)


def sanitize_config_patch(page: SettingsPage, raw: Mapping[str, Any]) -> dict[str, Any]:
    """The declared non-secret values in ``raw``, each coerced; unknown keys are ignored.

    Raises SettingsValidationError naming every field that is invalid.
    """
    patch: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key, value in raw.items():
        spec = page.fields.get(key) if isinstance(key, str) else None
        if spec is None or spec.secret:
            continue
        try:
            patch[key] = coerce_value(spec, value)
        except ValueError as exc:
            errors[key] = f"{spec.label}: {exc}"
    if errors:
        raise SettingsValidationError(errors)
    return patch


def sanitize_secret_patch(
    page: SettingsPage,
    secrets: Mapping[str, Any] | None,
    clear: Iterable[Any] | None,
) -> tuple[dict[str, str], set[str]]:
    """The secrets a draft sets and the ones it clears, each a declared secret field."""
    values: dict[str, str] = {}
    cleared: set[str] = set()
    secret_keys = set(page.secret_keys)
    errors: dict[str, str] = {}
    for key in clear or ():
        if isinstance(key, str) and key in secret_keys:
            cleared.add(key)
    for key, value in (secrets or {}).items():
        if not isinstance(key, str) or key not in secret_keys or value is None:
            continue
        if not isinstance(value, str):
            errors[key] = f"{page.fields[key].label}: must be a string"
            continue
        text = value.strip()
        if "\x00" in text or len(text) > page.fields[key].max_length:
            errors[key] = f"{page.fields[key].label}: is invalid"
            continue
        if text:
            values[key] = text
            cleared.discard(key)
    if errors:
        raise SettingsValidationError(errors)
    return values, cleared


def origin_of(url: Any) -> tuple[str, str, int] | None:
    text = str(url or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower()
        if scheme not in _DEFAULT_PORT_OF or not host:
            return None
        raw_port = parts.port
        if raw_port is not None and not (1 <= raw_port <= 65535):
            return None
        port = _DEFAULT_PORT_OF[scheme] if raw_port is None else raw_port
    except ValueError:
        return None
    return (scheme, host, int(port))


def ports_of(origins: Iterable[Any]) -> frozenset[int]:
    ports: set[int] = set()
    for origin in origins:
        parsed = origin_of(origin)
        if parsed is not None and 1 <= parsed[2] <= 65535:
            ports.add(parsed[2])
    return frozenset(ports)


def origin_bound_to_clear(
    page: SettingsPage,
    old_config: Mapping[str, Any],
    new_config: Mapping[str, Any],
    replaced: Iterable[str] = (),
) -> set[str]:
    """The origin-bound secrets to drop because ``origin_field`` now names another origin.

    A secret the same draft replaces is kept: the user typed it for the new origin.
    """
    if not page.origin_field:
        return set()
    if origin_of(old_config.get(page.origin_field)) == origin_of(
        new_config.get(page.origin_field)
    ):
        return set()
    keep = set(replaced)
    return {
        key
        for key, spec in page.fields.items()
        if spec.origin_bound_secret and key not in keep
    }


def _same(spec: FieldSpec | None, actual: Any, expected: Any) -> bool:
    if isinstance(actual, (list, dict)) or isinstance(expected, (list, dict)):
        return actual == expected
    if spec is not None and spec.type == "toggle":
        return coerce_bool(actual) == coerce_bool(expected)
    if spec is not None and spec.type in ("integer", "number"):
        try:
            return float(actual) == float(expected)
        except (TypeError, ValueError):
            return False
    if isinstance(actual, str) or isinstance(expected, str):
        return (
            str("" if actual is None else actual).strip()
            == str("" if expected is None else expected).strip()
        )
    return actual == expected


def evaluate_when(
    page: SettingsPage,
    condition: Mapping[str, Any] | None,
    config: Mapping[str, Any],
) -> bool:
    """Whether every field in ``condition`` holds one of the listed values in ``config``."""
    if not condition:
        return True
    for key, expected in condition.items():
        spec = page.fields.get(key)
        actual = config.get(key, spec.default if spec is not None else None)
        choices = expected if isinstance(expected, (list, tuple)) else (expected,)
        if not any(_same(spec, actual, item) for item in choices):
            return False
    return True
