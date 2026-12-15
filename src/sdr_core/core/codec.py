"""Typed JSON codec: dataclasses out, validated dataclasses in, every error names its JSON path."""

import dataclasses
import math
import types
import typing
from collections.abc import Mapping
from datetime import date, datetime
from enum import StrEnum
from typing import Any, TypeAlias, TypeVar, Union

JsonValue: TypeAlias = Union[  # noqa: UP007
    bool, int, float, str, list["JsonValue"], dict[str, "JsonValue"], None
]
JsonObject: TypeAlias = dict[str, JsonValue]

T = TypeVar("T")


class DecodeError(ValueError):
    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path


def camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.title() for part in rest)


def encode(value: object) -> JsonValue:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, str):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        kind = getattr(value, "KIND", None)
        tag: JsonObject = {"kind": kind} if kind is not None else {}
        return tag | {
            camel(f.name): encode(getattr(value, f.name))
            for f in dataclasses.fields(value)
            # New optional observations must preserve earlier archive and draft digests.
            if not (f.metadata.get("omit_empty") and not getattr(value, f.name))
        }
    if isinstance(value, Mapping):
        return {str(key): encode(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [encode(item) for item in value]
    raise TypeError(f"cannot encode {type(value).__name__}")


def decode(cls: type[T], data: object, path: str = "$") -> T:
    return typing.cast(T, _decode(cls, data, path))


def _decode(hint: Any, data: object, path: str) -> Any:
    if hint is JsonValue:
        return _json(data, path)
    origin = typing.get_origin(hint)
    if origin is Union or origin is types.UnionType:
        return _union(typing.get_args(hint), data, path)
    if origin is tuple:
        item, *rest = typing.get_args(hint)
        if rest != [Ellipsis]:
            raise TypeError(f"unsupported annotation {hint!r}: use tuple[X, ...]")
        items = _expect(list, data, path, "an array")
        return tuple(_decode(item, value, f"{path}[{i}]") for i, value in enumerate(items))
    if origin is dict or origin is Mapping:
        key_type, value_type = typing.get_args(hint)
        if not (isinstance(key_type, type) and issubclass(key_type, str)):
            raise TypeError(f"unsupported annotation {hint!r}: keys must be str")
        obj = _expect(dict, data, path, "an object")
        return {
            _scalar(key_type, key, f"{path}.{key}"): _decode(value_type, value, f"{path}.{key}")
            for key, value in obj.items()
        }
    if not isinstance(hint, type):
        raise TypeError(f"unsupported annotation {hint!r}")
    if hint is bool:
        return _expect(bool, data, path, "a boolean")
    if hint is int:
        if isinstance(data, bool) or not isinstance(data, int):
            raise DecodeError(path, "expected an integer")
        return data
    if hint is float:
        if isinstance(data, bool) or not isinstance(data, int | float) or not math.isfinite(data):
            raise DecodeError(path, "expected a finite number")
        return float(data)
    if issubclass(hint, str):
        return _scalar(hint, data, path)
    if hint is date:
        text = _expect(str, data, path, "an ISO 8601 date")
        try:
            day = date.fromisoformat(text)
            if day.isoformat() != text:
                raise ValueError
            return day
        except ValueError:
            raise DecodeError(path, f"invalid date {text!r}, expected YYYY-MM-DD") from None
    if hint is datetime:
        text = _expect(str, data, path, "an ISO 8601 timestamp")
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            raise DecodeError(path, f"invalid ISO 8601 timestamp {text!r}") from None
        if stamp.tzinfo is None:
            raise DecodeError(path, "timestamp must carry a timezone")
        return stamp
    if dataclasses.is_dataclass(hint):
        return _dataclass(hint, data, path)
    raise TypeError(f"unsupported annotation {hint!r}")


def _expect(kind: type[T], data: object, path: str, label: str) -> T:
    if not isinstance(data, kind):
        raise DecodeError(path, f"expected {label}")
    return data


def _scalar(cls: type[str], data: object, path: str) -> str:
    text = _expect(str, data, path, "a string")
    if cls is str:
        return text
    try:
        return cls(text)
    except ValueError as error:
        raise DecodeError(path, str(error)) from None


def _union(options: tuple[Any, ...], data: object, path: str) -> Any:
    if data is None and type(None) in options:
        return None
    rest = [option for option in options if option is not type(None)]
    if len(rest) == 1:
        return _decode(rest[0], data, path)
    by_kind = {getattr(option, "KIND", None): option for option in rest}
    if None in by_kind or not all(dataclasses.is_dataclass(option) for option in rest):
        raise TypeError(f"unsupported union {options!r}: members must be dataclasses with KIND")
    obj = _expect(dict, data, path, "an object")
    kind = obj.get("kind")
    if kind not in by_kind:
        raise DecodeError(f"{path}.kind", f"expected one of {sorted(by_kind)}")
    return _dataclass(by_kind[kind], obj, path)


def _dataclass(cls: type[Any], data: object, path: str) -> Any:
    obj = _expect(dict, data, path, "an object")
    fields = {camel(f.name): f for f in dataclasses.fields(cls)}
    kind = getattr(cls, "KIND", None)
    if kind is not None and obj.get("kind", kind) != kind:
        raise DecodeError(f"{path}.kind", f"expected {kind!r}")
    unknown = sorted(set(obj) - set(fields) - ({"kind"} if kind is not None else set()))
    if unknown:
        raise DecodeError(f"{path}.{unknown[0]}", "unknown key")
    values = {}
    for key, f in fields.items():
        if isinstance(f.type, str):
            raise TypeError(f"{cls.__name__}.{f.name}: string annotations are not supported")
        if key in obj:
            values[f.name] = _decode(f.type, obj[key], f"{path}.{key}")
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            raise DecodeError(f"{path}.{key}", "missing key")
    try:
        return cls(**values)
    except ValueError as error:
        raise DecodeError(path, str(error)) from None


def _json(data: object, path: str) -> JsonValue:
    if data is None or isinstance(data, bool | int | str):
        return data
    if isinstance(data, float):
        if not math.isfinite(data):
            raise DecodeError(path, "expected a finite number")
        return data
    if isinstance(data, list):
        return [_json(item, f"{path}[{i}]") for i, item in enumerate(data)]
    if isinstance(data, dict):
        out: JsonObject = {}
        for key, value in data.items():
            if not isinstance(key, str):
                raise DecodeError(path, "object keys must be strings")
            out[key] = _json(value, f"{path}.{key}")
        return out
    raise DecodeError(path, f"not a JSON value: {type(data).__name__}")
