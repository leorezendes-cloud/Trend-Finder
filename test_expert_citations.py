"""Validation at the editorial boundary and bounded optional search."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from decimal import Decimal

from expert_auto_queue import BudgetExhausted, openai_draft, request_reserve
from expert_beta import EXPERT_PROMPT, generate_draft
from expert_provider import OpenAIProvider, matchup_input, validate_response_structure
from test_expert_beta import fixture, editorial_response


class ExpertRequestContractTests(unittest.TestCase):
    def test_spread_is_signed_for_the_selected_team(self):
        scout = fixture()
        output = editorial_response(matchup_input(scout, {}))
        output['ats_line'] *= -1
        with self.assertRaisesRegex(ValueError, 'signed sportsbook'):
            generate_draft(scout, lambda _: output)

    def test_pass_retains_total_and_expert_can_disagree(self):
        scout = fixture()
        output = editorial_response(matchup_input(scout, {}))
        output.update(ats_side=scout['game']['home_team'], ats_line=-3, total_side=None)
        result = generate_draft(scout, lambda _: output)
        self.assertNotEqual(result['ats_side'], scout['spread']['side'])
        self.assertEqual(result['total_line'], 45)
        self.assertNotIn('disagreement_reason', result)

    def test_projected_scores_cannot_be_boolean_or_infinite(self):
        output = editorial_response(matchup_input(fixture(), {}))
        for value in (True, float('inf'), -1, 101):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_response_structure({**output, 'projected_home_score': value})

    def test_newsletter_uses_the_approved_teaser(self):
        from newsletter_draft import _expert_newsletter_story
        output = editorial_response(matchup_input(fixture(), {}))
        output['decision_policy'] = 'independent-editorial-v1'
        self.assertEqual(_expert_newsletter_story(output), output['summary'])

    def test_budget_and_request_caps_block_transport(self):
        row = {'version': 'a' * 64, 'scout': fixture()}
        cases = [(Decimal('0'), 32, 16, 0, []),
                 (Decimal('1'), 32, 16, 32, []),
                 (Decimal('1'), 32, 1, 0, [object()])]
        for budget, weekly, daily, used, attempts in cases:
            with tempfile.TemporaryDirectory() as folder, \
                    patch.dict('os.environ', {'OPENAI_API_KEY': 'mock'}, clear=True), \
                    patch('expert_auto_queue.week_usage', return_value=(Decimal('0'), used)), \
                    patch('expert_auto_queue.recent_attempts', return_value=attempts), \
                    patch.object(OpenAIProvider, '__call__') as transport:
                with self.assertRaises(BudgetExhausted):
                    openai_draft(Path(folder), row, [row], 'gpt-5.4-mini', budget, weekly, daily)
                transport.assert_not_called()
                self.assertEqual(list((Path(folder) / 'drafts').iterdir()), [])

    def test_web_search_is_capped_and_fully_reserved(self):
        model = 'gpt-5.4-mini'
        packet = {'instruction': EXPERT_PROMPT, 'evidence': matchup_input(fixture(), {})}
        local = OpenAIProvider(model=model).request_body(packet)
        search = OpenAIProvider(model=model, web_search=True).request_body(packet)
        self.assertNotIn('tools', local)
        self.assertEqual(search['max_tool_calls'], 1)
        self.assertEqual(search['tools'], [{'type': 'web_search', 'search_context_size': 'low'}])
        self.assertEqual(request_reserve(model, search), Decimal('0.321250'))
        with self.assertRaises(ValueError):
            OpenAIProvider(model='unreviewed', web_search=True).request_body(packet)
