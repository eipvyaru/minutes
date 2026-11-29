import json
import asyncio
import unittest

import httpx

from minutes.analysis import AnalysisCancelled, analyze, analyze_cancellable, conservative_charge_kopecks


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
    def test_cost_envelope_rejects_request_larger_than_interactive_cap(self):
        self.assertLess(conservative_charge_kopecks({0: "Привет"}, ""), 5000)
        self.assertGreater(conservative_charge_kopecks({0: "р" * 600_000}, ""), 10_000)

    def test_reconciles_exact_ruble_charge_before_publication(self):
        settled = []
        request_ids = []
        result = analyze(Client(), segments={0: "Обсудили план."}, instruction="", model="test",
                         reserve_attempt=lambda: "attempt", settle_attempt=lambda attempt, charge: settled.append((attempt, charge)),
                         record_request_id=lambda attempt, request_id: request_ids.append((attempt, request_id)))
        self.assertEqual(result["brief"], "Обсудили план.")
        self.assertEqual(settled, [("attempt", 37)])
        self.assertEqual(request_ids, [("attempt", "request-1")])

    def test_delete_cancels_stream_and_keeps_charge_unreconciled(self):
        class BlockingStream(httpx.AsyncByteStream):
            def __init__(self):
                self.closed = False

            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"{"}}]}\n\n'
                await asyncio.Event().wait()

            async def aclose(self):
                self.closed = True

        stream = BlockingStream()
        def handler(request):
            if request.url.path.endswith("/usage/activity"):
                return httpx.Response(200, json={"items": []})
            return httpx.Response(200, headers={"X-KodikRouter-Request-Id": "request-cancelled"},
                                  stream=stream)

        async_client = httpx.AsyncClient(base_url="https://router.test/v1",
                                         transport=httpx.MockTransport(handler))
        sync_client = httpx.Client(base_url="https://router.test/v1")
        settled, request_ids, checks = [], [], []

        def deleted():
            checks.append(True)
            return len(checks) >= 3

        try:
            with self.assertRaises(AnalysisCancelled):
                asyncio.run(analyze_cancellable(
                    sync_client, segments={0: "Обсудили план."}, instruction="", model="test",
                    reserve_attempt=lambda: "attempt", settle_attempt=lambda *args: settled.append(args),
                    record_request_id=lambda *args: request_ids.append(args), cancelled=deleted,
                    async_client=async_client))
            self.assertTrue(stream.closed)
            self.assertEqual(request_ids, [("attempt", "request-cancelled")])
            self.assertEqual(settled, [])
        finally:
            asyncio.run(async_client.aclose())
            sync_client.close()

    def test_delete_cancels_request_before_provider_headers(self):
        class DelayedHeaders(httpx.AsyncBaseTransport):
            def __init__(self):
                self.closed = False

            async def handle_async_request(self, request):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.closed = True
                    raise

        transport = DelayedHeaders()
        async_client = httpx.AsyncClient(base_url="https://router.test/v1", transport=transport)
        sync_client = httpx.Client(base_url="https://router.test/v1")
        checks, settled = [], []

        def deleted():
            checks.append(True)
            return len(checks) >= 3

        try:
            with self.assertRaises(AnalysisCancelled):
                asyncio.run(analyze_cancellable(
                    sync_client, segments={0: "Обсудили план."}, instruction="", model="test",
                    reserve_attempt=lambda: "attempt", settle_attempt=lambda *args: settled.append(args),
                    record_request_id=lambda *args: None, cancelled=deleted, async_client=async_client))
            self.assertTrue(transport.closed)
            self.assertEqual(settled, [])
        finally:
            asyncio.run(async_client.aclose())
            sync_client.close()

    def test_cancellation_watcher_error_is_not_misreported_as_delete(self):
        class BlockingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                await asyncio.Event().wait()
                yield b""

            async def aclose(self):
                pass

        async_client = httpx.AsyncClient(
            base_url="https://router.test/v1",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=BlockingStream())),
        )
        sync_client = httpx.Client(base_url="https://router.test/v1")
        checks = []

        def cancelled():
            checks.append(True)
            if len(checks) >= 3:
                raise OSError("database temporarily unavailable")
            return False

        try:
            with self.assertRaisesRegex(OSError, "database temporarily unavailable"):
                asyncio.run(analyze_cancellable(
                    sync_client, segments={0: "Обсудили план."}, instruction="", model="test",
                    reserve_attempt=lambda: "attempt", settle_attempt=lambda *args: None,
                    record_request_id=lambda *args: None, cancelled=cancelled, async_client=async_client))
        finally:
            asyncio.run(async_client.aclose())
            sync_client.close()
