from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
import unittest

from minutes.minutes_document import InvalidMinutes, SECTION_TITLES, render_minutes, validate_minutes


class DocumentTests(unittest.TestCase):
    def setUp(self):
        self.sources = {
            0: "Анна проверит реестр к пятнице. Согласовали новый порядок.",
            1: "Отдельно обсуждали график.\nОставили открытым вопрос об отпуске.",
        }
        self.payload = {
            "brief": "Команда обсуждала порядок и график.",
            "brief_evidence": [
                {"segment": 0, "quote": "Согласовали новый порядок."},
                {"segment": 1, "quote": "Отдельно обсуждали график."},
            ],
            "decisions": [{
                "text": "Согласован новый порядок.",
                "evidence": [{"segment": 0, "quote": "Согласовали новый порядок."}],
            }],
            "tasks": [{
                "action": "Проверить реестр.",
                "assignee": "Анна",
                "due": "к пятнице",
                "evidence": [{"segment": 0, "quote": "Анна проверит реестр к пятнице."}],
            }],
            "open_questions": [{
                "text": "График отпусков требует уточнения.",
                "evidence": [{"segment": 1, "quote": "Оставили открытым вопрос об отпуске."}],
            }],
            "other_findings": [],
            "discussion": [{
                "text": "Обсуждение графика и отпусков.",
                "evidence": [{
                    "segment": 1,
                    "quote": "Отдельно обсуждали график. Оставили открытым вопрос об отпуске.",
                }],
            }],
        }

    def test_accepts_strict_shape_and_whitespace_normalized_evidence(self):
        self.assertEqual(validate_minutes(self.payload, self.sources), self.payload)

    def test_rejects_extra_or_missing_fields_and_invalid_xml_text(self):
        invalid = [
            {**self.payload, "raw_transcript": "Не сохранять"},
            {key: value for key, value in self.payload.items() if key != "discussion"},
            {**self.payload, "brief": "Короткий\x00текст"},
            {**self.payload, "brief": " \t "},
            {**self.payload, "decisions": ["Неструктурированное решение."]},
        ]
        for payload in invalid:
            with self.subTest(payload=payload), self.assertRaises(InvalidMinutes):
                validate_minutes(payload, self.sources)

    def test_rejects_missing_fabricated_and_mismatched_evidence(self):
        for refs in (
            [],
            [{"segment": 4, "quote": "Согласовали новый порядок."}],
            [{"segment": 1, "quote": "Согласовали новый порядок."}],
            [{"segment": False, "quote": "Согласовали новый порядок."}],
            [{"segment": 0, "quote": "Новый порядок утвердили единогласно."}],
        ):
            payload = deepcopy(self.payload)
            payload["decisions"][0]["evidence"] = refs
            with self.subTest(refs=refs), self.assertRaises(InvalidMinutes):
                validate_minutes(payload, self.sources)

    def test_requires_literal_grounding_for_attributed_owner_or_deadline(self):
        for field, value in (("assignee", "Ан"), ("assignee", "Борис"), ("due", "до четверга")):
            payload = deepcopy(self.payload)
            payload["tasks"][0][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(InvalidMinutes):
                validate_minutes(payload, self.sources)

    def test_docx_round_trip_has_required_sections_and_explicit_missing_values(self):
        from docx import Document

        self.payload["tasks"][0]["due"] = None
        checked = validate_minutes(self.payload, self.sources)
        artifact = render_minutes(
            checked,
            title="Встреча команды",
            filename="встреча.mp3",
            recorded_at=datetime(2026, 11, 28, 8, tzinfo=timezone.utc),
            duration_seconds=3661,
        )
        parsed = Document(BytesIO(artifact))
        self.assertEqual(parsed.core_properties.title, "Встреча команды")
        self.assertEqual(
            [p.text for p in parsed.paragraphs if p.style.name == "Heading 1"],
            list(SECTION_TITLES.values()),
        )
        text = "\n".join(p.text for p in parsed.paragraphs)
        for expected in (
            "Файл: встреча.mp3",
            "01:01:01",
            "Ответственный: Анна",
            "Срок: Не указано в записи",
            "Обсуждение графика и отпусков.",
        ):
            self.assertIn(expected, text)
