import unittest

from briefing.dispatch import settings
from briefing.priority import news_priority, out_of_scope
from test_contextual import article


class NewsPriorityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = {s: cfg for cfg in [settings(t)[0] for t in ('ai', 'power', 'consumer')]
                   for s in cfg['sectors']}

    def test_concrete_events_across_all_sectors(self):
        cases = [
            ('ai_cloud', 'CoreWeave raises annual revenue guidance', 4),
            ('compute_foundry', '미 상원, 대중 AI 반도체 수출통제 강화 법안 만장일치 통과', 5),
            ('memory', '삼성전자·SK하이닉스, 올해 반도체 설비투자 120조원대 전망', 4),
            ('components', '한미반도체, 대만서 신규 장비 수주', 4),
            ('infrastructure', 'LG전자, 데이터센터 냉각 솔루션 수주 3조원 돌파', 4),
            ('power', '미 의회, 송전 인허가 개혁 법안 발의', 4),
            ('power', 'Hyosung HICO wins $450 million contract', 4),
            ('generation', 'PJM capacity auction prices rise again', 4),
            ('batteries', 'LG엔솔 북미 공장 ESS용 배터리 양산 개시', 3),
            ('beauty', '메디큐브, 미국 드럭스토어 신규 입점', 3),
            ('food', '삼양식품, 불닭 해외 매출 30% 증가', 3),
            ('retail', 'Nike inventories fall 17% as demand recovers', 3),
            ('travel', '외국인 관광객 200만명 돌파', 3),
            ('entertainment', 'Netflix adds 5 million subscribers', 3),
        ]
        for sector, title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(news_priority(article(sector, title=title), sector, self.cfg[sector]), expected)

    def test_irrelevant_or_promotion_does_not_preempt_business_signals(self):
        cases = [
            ('memory', '삼성전자, 내년 TV용 LCD 패널 조달 규모 3800만장 전망'),
            ('compute_foundry', '삼성디스플레이, 팹 활용으로 스마트워치용 마이크로 LED 개발 추진'),
            ('components', 'Food packaging capacity expansion approved'),
            ('retail', '비트코인 가격 급락으로 전체 유통량의 58%가 손실권 진입'),
            ('batteries', '테슬라 전기차 판매량 20% 증가'),
            ('power', '서대문구 대현동 변압기 화재로 5곳 일시 정전 및 복구'),
            ('beauty', '올리브영, 기획전 구매 고객에 경품 증정'),
            ('ai_cloud', 'Microsoft shares rise 10%'),
            ('travel', '정상회담 참석 대통령 전용기 도착'),
        ]
        for sector, title in cases:
            with self.subTest(title=title):
                item = article(sector, title=title)
                self.assertTrue(out_of_scope(item, sector, self.cfg[sector]))
                self.assertEqual(news_priority(item, sector, self.cfg[sector]), 0)

    def test_uncertain_title_is_not_a_hard_exclusion(self):
        for sector, title in [('ai_cloud', 'A new era for our customers'),
                              ('entertainment', '하이브리드 차량 판매 25% 증가'),
                              ('memory', 'SK하이닉스, 미래를 이야기하다'),
                              ('retail', 'Amazon cloud revenue rose 25%'),
                              ('components', 'Retail sales rose 10%')]:
            with self.subTest(title=title):
                item = article(sector, title=title)
                self.assertFalse(out_of_scope(item, sector, self.cfg[sector]))
                self.assertEqual(news_priority(item, sector, self.cfg[sector]), 0)

    def test_real_events_despite_adjacent_noise(self):
        for sector, title in [('memory', '스마트폰 부진에도 HBM 수요 급증'),
                              ('retail', '편의점 비트코인 결제 도입'),
                              ('compute_foundry', 'NVIDIA shares soar on earnings guidance'),
                              ('batteries', 'LG에너지솔루션, 전기차 라인 ESS로 전환하고 공급계약 체결')]:
            with self.subTest(title=title):
                self.assertGreaterEqual(news_priority(article(sector, title=title), sector, self.cfg[sector]), 3)
