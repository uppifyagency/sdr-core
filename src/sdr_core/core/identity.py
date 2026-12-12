"""Identifiers shared by deals and CRM records."""

import re
from typing import ClassVar


class Id(str):
    PATTERN: ClassVar[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}")

    def __new__(cls, value: str) -> "Id":
        if not isinstance(value, str) or not cls.PATTERN.fullmatch(value):
            raise ValueError(f"invalid {cls.__name__}: {value!r}")
        return super().__new__(cls, value)


class ProspectId(Id):
    pass


class MessageId(Id):
    pass


class EmailAddress(str):
    PATTERN: ClassVar[re.Pattern[str]] = re.compile(r"[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+")

    def __new__(cls, value: str) -> "EmailAddress":
        normalized = value.strip().lower() if isinstance(value, str) else ""
        if not cls.PATTERN.fullmatch(normalized):
            raise ValueError(f"invalid email address: {value!r}")
        return super().__new__(cls, normalized)
