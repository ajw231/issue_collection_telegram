from datetime import timedelta
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlparse

from briefing.core import choose_review_candidates
from briefing.services import discover_sectors
from test_contextual import CONFIG, NOW, article


class CompanyDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.leaders = [['Issuer' + str(n), '기업' + str(n)] for n in range(9)]
        self.leaders[0].extend(['Bright Cloud', 'BC'])
        details = dict(CONFIG['sectors']['power'], leaders=self.leaders)
        self.config = dict(CONFIG, scenario_mode=True, sectors={'power': details})

    def test_grouped_queries_include_aliases_and_official_sources_and_merge_hits(self):
        sources = [{'id': lang, 'sectors': ['power'], 'language': lang,
                    'domains': [lang + '.example.org'], 'name': 'News', 'kind': 'media', 'region': '국내'}
                   for lang in ('ko', 'en')]
        sources.append(dict(sources[1], id='ir', kind='official', domains=['ir.example.org']))
        http = Mock()
        xml = ('<rss><channel><item><title>Issuer0 expands capacity</title>'
               '<link>https://ir.example.org/announcement</link><pubDate>2026-12-05T12:00:00+09:00</pubDate>'
               '<source url="https://ir.example.org">News</source></item></channel></rss>').encode()
        http.fetch.return_value = xml, '', 'utf-8'
        rows, statuses = discover_sectors(sources, self.config, NOW - timedelta(hours=12), NOW, http)
        calls = [parse_qs(urlparse(call.args[0]).query)['q'][0] for call in http.fetch.call_args_list]
        batches = [s for s in statuses if s['lane'] == 'company']
        self.assertEqual(len(batches), 6)
        self.assertTrue(any('"Bright Cloud"' in q and 'site:ir.example.org' in q for q in calls))
        self.assertTrue(any('"기업0"' in q and '"BC"' in q for q in calls))
        self.assertFalse(any('"Issuer0"' in q and '"Issuer4"' in q for q in calls))
        self.assertEqual([r.source_id for r in rows], ['ir'])
        self.assertIn('official', rows[0].discovery['power'])
        self.assertIn('company', rows[0].discovery['power'])

    def test_mixed_outlets_do_not_hide_thinly_covered_companies_or_newcomers(self):
        rows = [article('power', n, title=('Issuer0', '기업0', 'Bright Cloud')[n % 3] + ' order ' + str(n),
                        source='wire' + str(n % 4), lane='company') for n in range(60)]
        other = [article('power', n + 100, title='Issuer' + str(n) + ' new shipment', lane='company')
                 for n in range(1, 9)]
        other.append(article('power', 200, title='New entrant expands market share', lane='industry'))
        other.append(article('power', 201, title='New regulation approved', lane='policy'))
        other.append(article('power', 202, title='Unknown entrant scales up', lane='feed'))
        selected = choose_review_candidates(rows + other, 'power', dict(self.config, max_candidates_per_sector=12))
        self.assertEqual(len(selected), 12)
        self.assertTrue(all(a in selected for a in other))
        self.assertEqual(len(choose_review_candidates(rows, 'power', self.config)), 32)
