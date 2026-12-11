from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError


def circle(identity, crew, center=(0, 0), radius=100):
    return {'id': identity, 'revision': 1, 'scope': 'zone', 'kind': 'restriction',
            'crew': crew, 'tree': 'p1', 'center': list(center), 'radius_cm': radius,
            'from': '2026-12-11', 'until': '2026-12-12', 'plan': identity}


class FeeOrderTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'fee.db',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def seed(self, crews, stake_fee=6, required=2, stakes=None):
        self.app.dispatch('stage-tree-protection-drawings',
                          {'edition': 'e1', 'source': 'survey',
                           'entries': [circle(c, c) for c in crews]})
        self.app.dispatch('publish-tree-protection-index', {'edition': 'e1', 'expected_generation': 0})
        self.app.dispatch('register-survey-crews', {'crews': crews})
        stake_rows = stakes or [{'stake': 'p1', 'x': 0, 'y': 0,
                                 'fee': stake_fee, 'required_crews': required}]
        self.app.dispatch('register-boundary-stakes', {'stakes': stake_rows})

    def frontier(self, **extra):
        data = {'scope': 'zone', 'day': '2026-12-11', 'budget': 6}
        data.update(extra)
        return self.app.dispatch('preview-survey-fee-order', data)[0]

    def test_three_crew_frontier_matches_the_worked_examples(self):
        self.seed(['jia', 'yi', 'bing'])
        preview = self.frontier()
        self.assertEqual(preview['frontier'][0],
                         {'cash_total': 0, 'guarantee': 0, 'reserve': 6, 'payments': [0, 0, 0]})
        # Maximizing up-front cash gives 2/2/2, guarantee 2, no reserve needed.
        self.assertEqual((preview['cash_total'], preview['guarantee'],
                          preview['reserve_required']), (6, 2, 0))
        self.assertEqual(preview['payments'], {'jia': 2, 'yi': 2, 'bing': 2})

    def test_guarantee_one_with_two_yuan_held_leaves_four_yuan_reserve(self):
        self.seed(['jia', 'yi', 'bing'])
        preview = self.frontier(minimums={'jia': 1, 'yi': 1}, cash_total=2, guarantee_cap=1)
        self.assertEqual(preview['guarantee'], 1)
        self.assertEqual(preview['reserve_required'], 4)
        self.assertTrue(preview['both_requests_satisfied'])
        self.assertEqual(preview['payments'], {'jia': 1, 'yi': 1, 'bing': 0})

    def test_joint_claim_top_up_and_idempotent_receipt(self):
        self.seed(['jia', 'yi', 'bing'])
        self.app.dispatch('open-survey-fee-order', {
            'order': 'o1', 'scope': 'zone', 'day': '2026-12-11', 'budget': 6,
            'minimums': {'jia': 1, 'yi': 1}, 'cash_total': 2, 'guarantee_cap': 1})
        claim, replayed = self.app.dispatch('settle-fee-claim', {
            'order': 'o1', 'claim': 'k1', 'stake': 'p1',
            'crews': ['jia', 'yi']}, 'request-1')
        self.assertFalse(replayed)
        # 6 fee - 1 guarantee - 2 already held = 3 more yuan.
        self.assertEqual(claim['top_up'], 3)
        retry, replayed = self.app.dispatch('settle-fee-claim', {
            'order': 'o1', 'claim': 'k1', 'stake': 'p1',
            'crews': ['jia', 'yi']}, 'request-1')
        self.assertTrue(replayed)
        self.assertEqual(retry['top_up'], 3)
        receipt = self.app.dispatch('read-fee-claim-receipt', {'claim': 'k1'})[0]
        self.assertEqual([m['crew'] for m in receipt['crews']], ['jia', 'yi'])
        self.assertEqual(receipt['stake'], 'p1')
        with self.assertRaises(ServiceError):
            self.app.dispatch('settle-fee-claim', {
                'order': 'o1', 'claim': 'k9', 'stake': 'p1',
                'crews': ['jia', 'yi']}, 'request-1')

    def test_group_holding_enough_cash_gets_no_top_up(self):
        self.seed(['jia', 'yi', 'bing', 'ding'])
        order = self.app.dispatch('open-survey-fee-order', {
            'order': 'o2', 'scope': 'zone', 'day': '2026-12-11', 'budget': 6,
            'minimums': {'bing': 2, 'ding': 3}, 'cash_total': 6, 'guarantee_cap': 12})[0]
        claim = self.app.dispatch('settle-fee-claim', {
            'order': 'o2', 'claim': 'k9', 'stake': 'p1', 'crews': ['bing', 'ding']})[0]
        self.assertEqual(claim['top_up'], 0)

    def test_undercapacity_group_is_rejected(self):
        self.seed(['jia', 'yi', 'bing'])
        self.app.dispatch('open-survey-fee-order', {
            'order': 'o3', 'scope': 'zone', 'day': '2026-12-11', 'budget': 6, 'guarantee_cap': 1})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('settle-fee-claim', {
                'order': 'o3', 'claim': 'k3', 'stake': 'p1', 'crews': ['jia']})
        self.assertEqual(caught.exception.code, 'group_not_qualified')

    def test_correction_reports_shortfall_and_disjoint_claim_groups(self):
        self.seed(['jia', 'yi', 'bing', 'ding'])
        # Re-stage with only jia/yi drawings initially.
        with self.app.storage.connection() as db:
            db.execute('DELETE FROM feed_line')
            db.execute('DELETE FROM source_revision')
            db.execute('DELETE FROM import_commit')
        self.app.dispatch('stage-tree-protection-drawings',
                          {'edition': 'start', 'source': 'survey',
                           'entries': [circle('a', 'jia'), circle('b', 'yi')]})
        self.app.dispatch('publish-tree-protection-index',
                          {'edition': 'start', 'expected_generation': 0})
        self.app.dispatch('open-survey-fee-order', {
            'order': 'o4', 'scope': 'zone', 'day': '2026-12-11',
            'budget': 6, 'guarantee_cap': 0})
        self.app.dispatch('stage-tree-protection-drawings',
                          {'edition': 'more', 'source': 'survey',
                           'entries': [circle('c', 'bing'), circle('dd', 'ding')]})
        self.app.dispatch('publish-tree-protection-index',
                          {'edition': 'more', 'expected_generation': 1})
        correction = self.app.dispatch('correct-survey-fee-order', {'order': 'o4'})[0]
        self.assertFalse(correction['accepted'])
        # Two disjoint groups can each claim the six-yuan stake; the six-yuan
        # reserve only covers one, so six more yuan are required.
        self.assertEqual(correction['additional_funds_required'], 6)
        groups = {tuple(sorted(item['crews'])) for item in correction['funding_claims']}
        self.assertEqual(groups, {('bing', 'ding'), ('jia', 'yi')})
        funded = self.app.dispatch('correct-survey-fee-order',
                                   {'order': 'o4', 'extra_funds': 6})[0]
        self.assertTrue(funded['accepted'])
        self.assertEqual(funded['reserve_remaining'], 12)

    def test_same_crew_correction_needs_no_more_money(self):
        self.seed(['jia', 'yi'])
        self.app.dispatch('open-survey-fee-order', {
            'order': 'o5', 'scope': 'zone', 'day': '2026-12-11',
            'budget': 6, 'guarantee_cap': 0})
        self.app.dispatch('stage-tree-protection-drawings',
                          {'edition': 'second-batch', 'source': 'survey', 'entries': [
                              {'id': 'a2', 'revision': 2, 'scope': 'zone', 'kind': 'restriction',
                               'crew': 'jia', 'tree': 'p1', 'center': [5, 5], 'radius_cm': 100,
                               'from': '2026-12-11', 'until': '2026-12-12', 'plan': 'x'},
                              {'id': 'b2', 'revision': 2, 'scope': 'zone', 'kind': 'restriction',
                               'crew': 'yi', 'tree': 'p1', 'center': [5, 5], 'radius_cm': 100,
                               'from': '2026-12-11', 'until': '2026-12-12', 'plan': 'x'}]})
        self.app.dispatch('publish-tree-protection-index',
                          {'edition': 'second-batch', 'expected_generation': 1})
        correction = self.app.dispatch('correct-survey-fee-order', {'order': 'o5'})[0]
        self.assertTrue(correction['accepted'])
        self.assertEqual(correction['additional_funds_required'], 0)

    def test_claimed_crews_exit_and_cannot_rejoin(self):
        self.seed(['jia', 'yi', 'bing'])
        self.app.dispatch('open-survey-fee-order', {
            'order': 'o6', 'scope': 'zone', 'day': '2026-12-11',
            'budget': 6, 'guarantee_cap': 1})
        self.app.dispatch('settle-fee-claim', {
            'order': 'o6', 'claim': 'q1', 'stake': 'p1', 'crews': ['jia', 'yi']})
        correction = self.app.dispatch('correct-survey-fee-order', {'order': 'o6'})[0]
        self.assertEqual(correction['exited_crews'], ['jia', 'yi'])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('settle-fee-claim', {
                'order': 'o6', 'claim': 'q2', 'stake': 'p1', 'crews': ['jia', 'bing']})
        self.assertEqual(caught.exception.code, 'crew_exited')

    def test_incompatible_demands_return_a_dominated_compromise(self):
        self.seed(['jia', 'yi', 'bing'])
        # Asking for all cash up front and guarantee zero cannot both hold; the
        # response must flag the compromise rather than pretend success.
        preview = self.frontier(cash_total=6, guarantee_cap=0)
        self.assertFalse(preview['both_requests_satisfied'])
        self.assertIsNotNone(preview['guarantee'])
