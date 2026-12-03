"""Guard the shared football-blog prompt and private provenance."""
import unittest

from expert_beta import EXPERT_PROMPT, SECTIONS
from expert_provider import OpenAIProvider, report_schema


class ExpertConversationalVoiceTests(unittest.TestCase):
    def test_single_prompt_controls_the_wire_request(self):
        body = OpenAIProvider(model="test-model").request_body(
            {"instruction": EXPERT_PROMPT, "evidence": {}})
        self.assertEqual(body["instructions"], EXPERT_PROMPT)
        for phrase in ("independent NFL sports analyst", "250–400 words",
                       "affects both markets", "An omitted injury row does not establish health"):
            self.assertIn(phrase, body["instructions"])
        self.assertNotIn("Scout", body["instructions"])
        self.assertNotIn("six sections", body["instructions"])

    def test_schema_replaces_the_legacy_sections(self):
        self.assertIn("What Scout Sees", SECTIONS)
        self.assertEqual(set(report_schema()["properties"]), {
            "headline", "article_body", "summary", "ats_side", "ats_line",
            "total_side", "total_line", "projected_away_score", "projected_home_score",
        })
