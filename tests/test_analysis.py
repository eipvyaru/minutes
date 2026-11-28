import json
import unittest

from minutes.analysis import analyze


class Response:
    headers = {"X-KodikRouter-Request-Id": "request-1"}

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
            "brief": "Обсудили план.",
            "brief_evidence": [{"segment": 0, "quote": "Обсудили план."}],
            "decisions": [], "tasks": [], "open_questions": [],
            "other_findings": [], "discussion": [],
        }, ensure_ascii=False)}}]}


class Client:
    def post(self, path, json):
        assert path == "/chat/completions"
        return Response()

    def get(self, path, params):
        assert path == "/usage/activity"
        assert params["q"] == "request-1"
        class Usage(Response):
            def json(self):
                return {"items": [{"request_id": "request-1", "cost_rub_exact": "0.366223"}]}
        return Usage()


class AnalysisTests(unittest.TestCase):
    def test_reconciles_exact_ruble_charge_before_publication(self):
        settled = []
        request_ids = []
        result = analyze(Client(), segments={0: "Обсудили план."}, instruction="", model="test",
                         reserve_attempt=lambda: "attempt", settle_attempt=lambda attempt, charge: settled.append((attempt, charge)),
                         record_request_id=lambda attempt, request_id: request_ids.append((attempt, request_id)))
        self.assertEqual(result["brief"], "Обсудили план.")
        self.assertEqual(settled, [("attempt", 37)])
        self.assertEqual(request_ids, [("attempt", "request-1")])
