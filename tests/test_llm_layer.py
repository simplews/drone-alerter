import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta

import httpx

from src.engine.models import AlertLevel, DroneType, RawPost
from src.engine.tracker import TargetTracker
from src.learning.reference import (
    ActiveReferenceCache,
    ReferenceRepository,
    seed_from_profile,
)
from src.learning.store import LearningStore
from src.nlp.llm_layer import LLMExtraction, LLMLayer
from src.nlp.normalizer import MessageNormalizer


class TestLLMLayer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = ReferenceRepository(self.tmp.name + "/ref")
        v1 = self.repo.save_new(seed_from_profile())
        self.repo.promote(v1.version)
        self.ref_cache = ActiveReferenceCache(self.repo)
        self.normalizer = MessageNormalizer(self.ref_cache)
        self.store = LearningStore(self.tmp.name + "/learning.db")
        self.tracker = TargetTracker(self.ref_cache, store=self.store)
        self.t0 = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_gate_filters_digests_and_triggers_on_uncertain_posts(self):
        layer = LLMLayer(self.ref_cache)

        # 1. Protected city + jet/direction without points -> triggers
        p_city = RawPost("chan_a", 1, "Івано-Франківськ — небезпека, реактивний рухається поруч", self.t0)
        parsed_city = self.normalizer.parse(p_city)
        self.assertTrue(layer.should_query(p_city, parsed_city, self.normalizer))

        # 2. Multi-line digest -> skipped
        digest = "\n".join([f"Область {i}: БпЛА курсом на місто {i}" for i in range(7)])
        p_digest = RawPost("chan_a", 2, digest, self.t0)
        self.assertFalse(layer.should_query(p_digest, self.normalizer.parse(p_digest), self.normalizer))

        # 3. Clear / reconnaissance -> skipped
        p_clear = RawPost("chan_a", 3, "Франківщина — дорозвідка по БпЛА", self.t0)
        self.assertFalse(layer.should_query(p_clear, self.normalizer.parse(p_clear), self.normalizer))

        # 4. Point found as CONVENTIONAL while channel had recent jet context -> triggers
        p_jet = RawPost("chan_a", 4, "1 реактивна герань на Борщів", self.t0)
        self.normalizer.parse(p_jet)
        p_follow = RawPost("chan_a", 5, "Тлумач — увага", self.t0 + timedelta(minutes=2))
        parsed_follow = self.normalizer.parse(p_follow)
        # Note: if normalizer already inherited JET, gate isn't needed; if CONVENTIONAL, gate triggers
        if parsed_follow.drone_type == DroneType.CONVENTIONAL:
            self.assertTrue(layer.should_query(p_follow, parsed_follow, self.normalizer))

    async def test_extract_validates_schema_drops_unknown_ids_and_caches(self):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            body = json.loads(request.content.decode("utf-8"))
            user_msg = body["messages"][1]["content"]
            self.assertIn("<post_data>", user_msg)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({
                                    "target_type": "jet",
                                    "toward_target_city": "yes",
                                    "point_ids": ["tlumach", "nonexistent_point"],
                                    "unknown_places": ["Нове Село"],
                                    "action": "none",
                                    "confidence": "high",
                                })
                            }
                        }
                    ]
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        layer = LLMLayer(self.ref_cache, api_key="test-key", client=client)
        post = RawPost("chan_a", 10, "Реактивний підлітає до Тлумача", self.t0)

        res1 = await layer.extract(post)
        res2 = await layer.extract(post)  # cached
        await client.aclose()

        self.assertIsNotNone(res1)
        self.assertEqual(res1.point_ids, ["tlumach"])
        self.assertEqual(res1.unknown_places, ["Нове Село"])
        self.assertEqual(res2, res1)
        self.assertEqual(calls, 1)

    async def test_circuit_breaker_opens_after_repeated_failures(self):
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(500, json={"error": "upstream error"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        layer = LLMLayer(self.ref_cache, api_key="test-key", max_rpm=20, client=client)

        for i in range(7):
            post = RawPost("chan_a", 100 + i, f"Загроза біля Франківська #{i}", self.t0 + timedelta(seconds=i))
            res = await layer.extract(post)
            self.assertIsNone(res)

        await client.aclose()
        # Opened after 5 failures; 6th and 7th did not hit transport
        self.assertEqual(calls, 5)

    def test_modes_shadow_context_only_and_capped_alerts(self):
        post = RawPost("chan_a", 20, "Реактивний поблизу невідомого пункту на заході", self.t0)
        regex_parsed = self.normalizer.parse(post)
        self.assertEqual(regex_parsed.points, [])
        extraction = LLMExtraction(
            target_type="jet",
            toward_target_city="yes",
            point_ids=["tlumach"],
            unknown_places=["Невідомий Пункт"],
            action="downed",
            confidence="high",
        )

        # 1. Shadow mode: records alias candidate, no context or alerts
        shadow = LLMLayer(self.ref_cache, mode="shadow")
        alerts = shadow.apply_result(post, regex_parsed, extraction, self.normalizer, self.tracker, store=self.store)
        self.assertEqual(alerts, [])
        self.assertNotIn("chan_a", self.normalizer._channel_jet_context)
        candidates = self.store.alias_candidates(min_count=1)
        self.assertEqual(len(candidates), 1)

        # 2. Context-only mode: sets jet context, still no alerts
        ctx_layer = LLMLayer(self.ref_cache, mode="context_only")
        alerts = ctx_layer.apply_result(post, regex_parsed, extraction, self.normalizer, self.tracker, store=self.store)
        self.assertEqual(alerts, [])
        self.assertIn("chan_a", self.normalizer._channel_jet_context)

        # 3. Alerts mode: emits alert capped at LEVEL_2 (never LEVEL_3A/3B) and ignores LLM downed action
        alerts_layer = LLMLayer(self.ref_cache, mode="alerts")
        alerts = alerts_layer.apply_result(post, regex_parsed, extraction, self.normalizer, self.tracker, store=self.store)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0].level, AlertLevel.LEVEL_2)
        self.assertFalse(alerts[0].is_silent)
        self.assertEqual(len(self.tracker.get_active_targets()), 1)


if __name__ == "__main__":
    unittest.main()
