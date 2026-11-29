import unittest
import json
import logging

from minutes.observability import _JsonFormatter, _redact


class ObservabilityTests(unittest.TestCase):
    def test_redacts_signed_query_parameters(self):
        message = "GET https://downloader.example/public/secret?signature=signature-value"
        redacted = _redact(message)
        self.assertIn("https://downloader.example/[REDACTED]", redacted)
        self.assertNotIn("secret", redacted)
        self.assertNotIn("signature-value", redacted)

    def test_redacts_credentials_in_exception_text(self):
        message = "Authorization: Bearer test-token and api_key=another-test-token"
        redacted = _redact(message)
        self.assertNotIn("test-token", redacted)
        self.assertNotIn("another-test-token", redacted)

    def test_url_redaction_keeps_jsonl_valid(self):
        record = logging.LogRecord(
            "worker", logging.ERROR, "worker.py", 1,
            'provider failed for https://provider.example/private/signed "', (), None,
        )
        formatted = _JsonFormatter("worker").format(record)
        parsed = json.loads(formatted)
        self.assertIn("https://provider.example/[REDACTED]", parsed["message"])


if __name__ == "__main__":
    unittest.main()
