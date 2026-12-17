import unittest
from unittest.mock import patch

from scripts.seed_email_activities import SeedData, main, run_benchmark


class TestEmailActivitiesSeed(unittest.TestCase):
    def test_multi_page_seed_has_unique_ids_and_short_final_page(self):
        seed = SeedData(3, 230)
        ids = []
        for contact in range(1, 4):
            sizes = []
            for offset in (0, 100, 200):
                status, data = seed.response('/api/3/emailActivities', {
                    'filters[subscriberid]': [str(contact)], 'offset': [str(offset)], 'limit': ['100'],
                })
                self.assertEqual(status, 200)
                self.assertEqual(data['meta']['total'], 230)
                sizes.append(len(data['emailActivities']))
                ids.extend(int(record['id']) for record in data['emailActivities'])
                self.assertTrue(all(record['subscriberid'] == str(contact)
                                    for record in data['emailActivities']))
            self.assertEqual(sizes, [100, 100, 30])
        self.assertEqual(ids, list(range(1, 691)))

    def test_exact_page_boundary_returns_empty_terminating_page(self):
        status, data = SeedData(1, 200).response('/api/3/emailActivities', {
            'filters[subscriberid]': ['1'], 'offset': ['200'],
        })
        self.assertEqual(status, 200)
        self.assertEqual(data['emailActivities'], [])

    def test_contact_keyset_pagination(self):
        seed = SeedData(101, 0)
        _, first = seed.response('/api/3/contacts', {'limit': ['100']})
        _, last = seed.response('/api/3/contacts', {'limit': ['100'], 'id_greater': ['100']})
        self.assertEqual(len(first['contacts']), 100)
        self.assertEqual(last['contacts'], [{'id': '101'}])

    def test_real_clients_match_for_empty_history_and_exact_page_boundary(self):
        for activities, requests in ((0, 2), (200, 4)):
            with self.subTest(activities=activities):
                results = run_benchmark(SeedData(1, activities), 0, [1, 2])
                self.assertEqual([result['workers'] for result in results], [1, 2])
                for result in results:
                    self.assertEqual(result['records'], activities)
                    self.assertEqual(result['requests'], requests)
                    self.assertTrue(result['matches_sequential'])

    @patch('scripts.seed_email_activities.run_benchmark')
    def test_invalid_arguments_never_start_server(self, benchmark):
        for args in (
                ['--contacts', '0'], ['--activities-per-contact', '-1'],
                ['--workers', '0'], ['--workers', '11'], ['--latency', 'nan']):
            with self.subTest(args=args), self.assertRaises(SystemExit), \
                    patch('sys.stderr'):
                main(args)
        benchmark.assert_not_called()
