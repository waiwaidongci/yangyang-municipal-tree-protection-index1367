from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError


def circle(identity, crew, center=(0, 0), radius=100, tree='p1',
           day_from='2026-12-11', day_until='2026-12-12'):
    return {'id': identity, 'revision': 1, 'scope': 'zone', 'kind': 'restriction',
            'crew': crew, 'tree': tree, 'center': list(center), 'radius_cm': radius,
            'from': day_from, 'until': day_until, 'plan': identity}


class WitnessCoverageTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Application(Path(folder.name) / 'witness.db',
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def stage(self, edition, entries):
        self.app.dispatch('stage-tree-protection-drawings',
                          {'edition': edition, 'source': 'survey sheets', 'entries': entries})
        self.app.dispatch('publish-tree-protection-index',
                          {'edition': edition, 'expected_generation': self.head()})

    def head(self):
        with self.app.storage.connection() as db:
            from service.domain import projection
            return projection.head(db)

    def test_same_crew_batches_count_as_one_independent_source(self):
        self.stage('e1', [circle('a1', 'jia'), circle('a2', 'jia', center=(10, 10)),
                         circle('b', 'yi'), circle('c', 'bing')])
        self.app.dispatch('register-survey-crews', {'crews': ['jia', 'yi', 'bing']})
        self.app.dispatch('register-boundary-stakes', {'stakes': [
            {'stake': 'p1', 'x': 0, 'y': 0, 'fee': 6, 'required_crews': 2}]})
        report = self.app.dispatch('check-stake-witness-coverage',
                                   {'scope': 'zone', 'day': '2026-12-11'})[0]
        stake = report['stakes'][0]
        self.assertEqual(stake['witness_count'], 3)
        jia = next(item for item in stake['witnesses'] if item['crew'] == 'jia')
        self.assertEqual(sorted(jia['circles']), ['a1', 'a2'])

    def test_stake_on_circle_edge_and_date_window_boundaries(self):
        self.stage('e1', [circle('a', 'jia', center=(100, 0))])
        self.app.dispatch('register-survey-crews', {'crews': ['jia']})
        self.app.dispatch('register-boundary-stakes', {'stakes': [
            {'stake': 'edge', 'x': 200, 'y': 0, 'fee': 4, 'required_crews': 1}]})
        active = self.app.dispatch('check-stake-witness-coverage',
                                   {'scope': 'zone', 'day': '2026-12-11'})[0]
        self.assertTrue(active['stakes'][0]['qualified'])
        # The until day is excluded: no circle is active the next morning.
        expired = self.app.dispatch('check-stake-witness-coverage',
                                    {'scope': 'zone', 'day': '2026-12-12'})[0]
        self.assertEqual(expired['stakes'][0]['witness_count'], 0)

    def test_doubled_geometry_keeps_coverage_and_source_counts(self):
        self.stage('e1', [circle('a', 'jia', center=(50, 50), radius=100)])
        self.app.dispatch('register-survey-crews', {'crews': ['jia']})
        self.app.dispatch('register-boundary-stakes', {'stakes': [
            {'stake': 'p1', 'x': 50, 'y': 50, 'fee': 4, 'required_crews': 1}]})
        before = self.app.dispatch('check-stake-witness-coverage',
                                   {'scope': 'zone', 'day': '2026-12-11'})[0]
        self.stage('e2', [circle('a', 'jia', center=(100, 100), radius=200)])
        self.app.dispatch('register-boundary-stakes', {'stakes': [
            {'stake': 'p1', 'x': 100, 'y': 100, 'fee': 4, 'required_crews': 1}]})
        after = self.app.dispatch('check-stake-witness-coverage',
                                  {'scope': 'zone', 'day': '2026-12-11'})[0]
        self.assertEqual(before['stakes'][0]['witness_count'], after['stakes'][0]['witness_count'])
        self.assertEqual(after['stakes'][0]['witnesses'][0]['crew'], 'jia')

    def test_repeated_verification_meets_the_latency_contract(self):
        entries = [circle(f'd{i}-{j}', f'c{i}', center=(j * 10, 0), radius=500)
                   for i in range(8) for j in range(12)]
        self.stage('e1', entries)
        self.app.dispatch('register-survey-crews', {'crews': [f'c{i}' for i in range(8)]})
        self.app.dispatch('register-boundary-stakes', {'stakes': [
            {'stake': f's{j}', 'x': j * 10, 'y': 0, 'fee': 4, 'required_crews': 2}
            for j in range(12)]})
        timings = []
        for _ in range(20):
            start = time.perf_counter()
            report = self.app.dispatch('check-stake-witness-coverage',
                                       {'scope': 'zone', 'day': '2026-12-11'})[0]
            timings.append((time.perf_counter() - start) * 1000)
            self.assertTrue(all(stake['witness_count'] == 8 for stake in report['stakes']))
        self.assertGreaterEqual(sum(ms <= 50 for ms in timings), 19)

    def test_unknown_stake_is_rejected(self):
        self.stage('e1', [circle('a', 'jia')])
        self.app.dispatch('register-survey-crews', {'crews': ['jia']})
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('check-stake-witness-coverage',
                              {'scope': 'zone', 'day': '2026-12-11', 'stakes': ['ghost']})
        self.assertEqual(caught.exception.code, 'stake_missing')
