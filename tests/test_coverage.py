import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
import unittest

from briefing.coverage import TOPICS, configure


ROOT = Path(__file__).resolve().parents[1]


class TopicCoverageTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
        self.sources = json.loads((ROOT / 'sources.json').read_text(encoding='utf-8'))

    def test_each_sector_has_bilingual_leaders_and_primary_outlets(self):
        for topic, (_, sectors) in TOPICS.items():
            config, sources = configure(self.config, self.sources, topic)
            self.assertEqual(list(config['sectors']), list(sectors))
            self.assertEqual(len({s['id'] for s in sources}), len(sources))
            for source in sources:
                self.assertTrue(set(source['sectors']).issubset(sectors))
                self.assertTrue(source['feeds'] or source.get('discovery_query'))
            for sector, details in config['sectors'].items():
                with self.subTest(topic=topic, sector=sector):
                    self.assertEqual(details['group'], topic)
                    self.assertIn(details['scenario'], details['scope'])
                    leaders = details['leaders']
                    self.assertTrue(10 <= len(leaders) <= 20)
                    self.assertEqual(len({r[0] for r in leaders}), len(leaders))
                    for lang in ('ko', 'en'):
                        queries = details['discovery_queries'][lang]
                        self.assertTrue(queries['policy'] and queries['industry'])
                        self.assertEqual(len(queries['company']), len(leaders))
                        for name, row in zip(queries['company'], leaders):
                            self.assertIn(name, row)
                    publishers = [s for s in sources if sector in s['sectors']]
                    self.assertTrue(any(s['kind'] == 'official' for s in publishers))
                    self.assertEqual(Counter(s['region'] for s in publishers if not s.get('supplemental')),
                                     {'국내': 3, '해외': 3})

    def test_topic_configuration_does_not_leak_between_calls(self):
        original = deepcopy((self.config, self.sources))
        ai, sources = configure(self.config, self.sources, 'ai')
        ai['sectors']['ai_cloud']['leaders'].clear()
        sources[0]['domains'].clear()
        self.assertEqual((self.config, self.sources), original)
        ai, sources = configure(self.config, self.sources, 'ai')
        self.assertTrue(ai['sectors']['ai_cloud']['leaders'])
        self.assertTrue(sources[0]['domains'])
        self.assertIn('Nebius', ai['sectors']['ai_cloud']['companies'])
        power, _ = configure(self.config, self.sources, 'power')
        self.assertIn('BESS', power['sectors']['batteries']['search_terms']['en'])
        self.assertNotIn('EV', power['sectors']['batteries']['search_terms']['en'])
        consumer, _ = configure(self.config, self.sources, 'consumer')
        self.assertIn('HYBE', consumer['sectors']['entertainment']['companies'])
        self.assertIn('실리콘투', consumer['sectors']['beauty']['companies'])
