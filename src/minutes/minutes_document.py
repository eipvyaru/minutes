"""Validate grounded meeting minutes and render their local DOCX artifact."""

from collections.abc import Mapping
from datetime import datetime
from io import BytesIO
import re


NOT_STATED = "Не указано в записи"
SECTION_TITLES = {
    "brief": "Краткое содержание",
    "decisions": "Решения",
    "tasks": "Задачи",
    "open_questions": "Открытые вопросы",
    "other_findings": "Прочие наблюдения",
    "discussion": "Обсуждение по темам",
}
_INVALID_XML_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _object_schema(**properties):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(properties),
        "properties": properties,
    }


_EVIDENCE_SCHEMA = {
    "type": "array",
    "minItems": 1,
    "maxItems": 12,
    "items": _object_schema(
        segment={"type": "integer", "minimum": 0},
        quote={"type": "string", "minLength": 1, "maxLength": 1000},
    ),
}
_CLAIM_SCHEMA = _object_schema(
    text={"type": "string", "minLength": 1, "maxLength": 2000},
    evidence=_EVIDENCE_SCHEMA,
)
_TASK_SCHEMA = _object_schema(
    action={"type": "string", "minLength": 1, "maxLength": 2000},
    assignee={"type": ["string", "null"], "minLength": 1, "maxLength": 300},
    due={"type": ["string", "null"], "minLength": 1, "maxLength": 300},
    evidence=_EVIDENCE_SCHEMA,
)
_CLAIM_LIST_SCHEMA = {"type": "array", "maxItems": 100, "items": _CLAIM_SCHEMA}
MINUTES_RESPONSE_SCHEMA = _object_schema(
    brief={"type": "string", "minLength": 1, "maxLength": 5000},
    brief_evidence=_EVIDENCE_SCHEMA,
    decisions=_CLAIM_LIST_SCHEMA,
    tasks={"type": "array", "maxItems": 100, "items": _TASK_SCHEMA},
    open_questions=_CLAIM_LIST_SCHEMA,
    other_findings=_CLAIM_LIST_SCHEMA,
    discussion=_CLAIM_LIST_SCHEMA,
)


class InvalidMinutes(ValueError):
    """The provider response did not conform to the minutes contract."""


def _shape(value, schema):
    kind = schema["type"]
    if isinstance(kind, list):
        if value is None and "null" in kind:
            return
        kind = "string"
    if kind == "object":
        fields = schema["properties"]
        if not isinstance(value, dict) or value.keys() != fields.keys():
            raise InvalidMinutes("incorrect minutes object fields")
        for key, child in fields.items():
            _shape(value[key], child)
    elif kind == "array":
        if not isinstance(value, list) or not schema.get("minItems", 0) <= len(value) <= schema["maxItems"]:
            raise InvalidMinutes("incorrect minutes array")
        for item in value:
            _shape(item, schema["items"])
    elif kind == "integer":
        if type(value) is not int or value < schema["minimum"]:
            raise InvalidMinutes("invalid source segment")
    elif (
        not isinstance(value, str)
        or not value.strip()
        or not schema["minLength"] <= len(value) <= schema["maxLength"]
        or _INVALID_XML_TEXT.search(value)
    ):
        raise InvalidMinutes("invalid minutes text")


def _normalize(text: str) -> str:
    return " ".join(text.split())


def _evidence_quotes(refs: list[dict], source_segments: Mapping[int, str]) -> list[str]:
    quotes = []
    for ref in refs:
        source = source_segments.get(ref["segment"])
        quote = _normalize(ref["quote"])
        if source is None or quote not in source:
            raise InvalidMinutes("evidence quote does not match its source segment")
        quotes.append(quote.casefold())
    return quotes


def _literal_in_quote(value: str, quotes: list[str]) -> bool:
    literal = _normalize(value).casefold()
    prefix = r"(?<!\w)" if literal[0].isalnum() else ""
    suffix = r"(?!\w)" if literal[-1].isalnum() else ""
    pattern = re.compile(prefix + re.escape(literal) + suffix)
    return any(pattern.search(quote) for quote in quotes)


def validate_minutes(payload, source_segments: Mapping[int, str]) -> dict:
    """Check the response shape and source quotes before allowing publication."""
    _shape(payload, MINUTES_RESPONSE_SCHEMA)
    normalized_sources = {segment: _normalize(text) for segment, text in source_segments.items()}
    _evidence_quotes(payload["brief_evidence"], normalized_sources)
    for section in ("decisions", "open_questions", "other_findings", "discussion"):
        for claim in payload[section]:
            _evidence_quotes(claim["evidence"], normalized_sources)
    for task in payload["tasks"]:
        quotes = _evidence_quotes(task["evidence"], normalized_sources)
        for field in ("assignee", "due"):
            if task[field] is not None and not _literal_in_quote(task[field], quotes):
                raise InvalidMinutes(f"task {field} is absent from its evidence")
    return payload


def render_minutes(
    document: dict,
    *,
    title: str,
    filename: str,
    recorded_at: datetime,
    duration_seconds: int,
) -> bytes:
    """Render previously validated minutes and verify that Word can reopen them."""
    from docx import Document

    _shape(document, MINUTES_RESPONSE_SCHEMA)
    if recorded_at.utcoffset() is None or type(duration_seconds) is not int or duration_seconds < 0:
        raise ValueError("invalid recording date or duration")
    for text in (title, filename):
        if not text.strip() or len(text) > 255 or _INVALID_XML_TEXT.search(text):
            raise ValueError("invalid recording title or filename")

    result = Document()
    result.core_properties.title = title
    result.add_heading(title, level=0)
    result.add_paragraph(f"Файл: {filename}")
    result.add_paragraph(f"Запись: {recorded_at.isoformat(sep=' ', timespec='seconds')}")
    hours, remainder = divmod(duration_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    result.add_paragraph(f"Длительность: {hours:02d}:{minutes:02d}:{seconds:02d}")
    for key, heading in SECTION_TITLES.items():
        result.add_heading(heading, level=1)
        if key == "brief":
            result.add_paragraph(document["brief"])
        elif not document[key]:
            result.add_paragraph(NOT_STATED)
        elif key == "tasks":
            for task in document[key]:
                paragraph = result.add_paragraph(task["action"], style="List Bullet")
                paragraph.add_run().add_break()
                paragraph.add_run(f"Ответственный: {task['assignee'] or NOT_STATED}")
                paragraph.add_run().add_break()
                paragraph.add_run(f"Срок: {task['due'] or NOT_STATED}")
        else:
            for claim in document[key]:
                result.add_paragraph(claim["text"], style="List Bullet")

    output = BytesIO()
    result.save(output)
    content = output.getvalue()
    Document(BytesIO(content))
    return content
