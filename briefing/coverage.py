"""Sector-specific questions, companies, brands and primary sources for the three editions."""
from copy import deepcopy
import json
from pathlib import Path
import re


TOPICS = {
    'ai': ('AI 인프라', ('ai_cloud', 'compute_foundry', 'memory', 'components', 'infrastructure')),
    'power': ('전력·에너지', ('power', 'generation', 'batteries')),
    'consumer': ('소비·엔터', ('beauty', 'retail', 'food', 'travel', 'entertainment')),
}

SCENARIOS = {
    'ai_cloud': 'AI Labs의 유료 이용량·과금·자금조달과 CSP·네오클라우드의 투자 가이던스, GPU 임대 단가·장기 계약·가동률·해지, 자금조달 및 센터 인도 일정이 컴퓨팅 수요의 지속성을 확인하거나 바꾸는가? 전력망 접속·전력 공급계약만 다룬 건은 전력 분야로 분류.',
    'compute_foundry': 'GPU·맞춤형 ASIC·CPU의 고객 채택, 파운드리 수주·수율·가격·공정 전환과 수출 제한이 생산·출하 경로를 확인하거나 바꾸는가?',
    'memory': 'HBM 인증·공급계약, 서버 DRAM 현물가와 계약가, NAND·SSD 재고·가동률, 고객 주문·설비투자가 수급과 제품 믹스를 확인하거나 바꾸는가?',
    'components': '기판·패키징·소재·장비·테스트 업체의 공급사 진입·인증, 발주와 인도, 병목 및 수율로 양산 일정이나 공급 여력에 새 근거가 생겼는가?',
    'infrastructure': 'AI 서버·랙 출하, 광통신·스위치 채택, 액체냉각 수주, 데이터센터 임대·인도·지연과 가동률이 실제 설비 구축 속도에 새 근거를 주는가?',
    'power': '신청 부하의 실제 계약 전환, 유틸리티 투자 승인·집행, 계통접속·송전 인허가·비용 분담, 기기 수주잔고·납기·증설이 전력망 투자나 기자재 수급을 확인하거나 바꾸는가?',
    'generation': '용량 경매·전력구매계약·연료비·발전소 투자 확정, 터빈 인도·원전 허가·재생에너지 준공 또는 지연이 실제 전력 공급과 가격 경로를 바꾸거나 확인하는가?',
    'batteries': 'ESS 입찰·계약, 설치 용량·시간, 셀 조달·가격·생산 전환, 세제·안전 규정이 계통·상업용 저장장치 수요 또는 공급에 직접 영향을 주는가?',
    'beauty': '브랜드의 지역별 판매·재구매, 신규 채널 입점·재주문, 수출·재고, 유통사와 ODM의 발주 및 증설이 수요의 확산·둔화를 확인하는가?',
    'retail': '의류 브랜드의 판매 속도·할인·재고·해외 출점, OEM 주문, 유통의 객단가·방문객·동일점 매출이 소비 방향이나 채널 이동을 확인하는가?',
    'food': '소매 판매·수출·유통망 재발주, 해외 생산시설·판가·원가와 가동률로 브랜드 확산이나 수익성 변화가 확인되는가?',
    'travel': '항공 노선·예약률·운임, 입국자·관광 지출, 객실 단가·점유율, 카지노 매출과 레저 시설 이용객이 여행·레저 수요나 공급 변화를 보여주는가?',
    'entertainment': '공연 좌석 판매·회차 확대, 음반·스트리밍·구독자·광고·박스오피스, 콘텐츠 제작비·유통 계약 및 시장 개방이 IP 수익화나 팬 소비 변화를 보여주는가?',
}

# Broad searches discover events involving firms outside the editable watchlist.
SPECIALTIES = {
    'infrastructure': ('🌐', '서버·광통신·냉각', '서버, 네트워크·광모듈, 냉각과 데이터센터 구축. 발전·송배전 단독 뉴스 제외.',
                       ['AI 서버', '광모듈', '액체냉각', '데이터센터 준공', '서버 출하'],
                       ['AI server', 'optical transceiver', 'liquid cooling', 'data center construction', '800G Ethernet'],
                       ['데이터센터 건축 허가', '서버 수출 규제'], ['data center zoning', 'server export controls']),
    'generation': ('⚙️', '발전원·전력시장', '가스·원전·재생에너지·연료전지·발전사와 전력시장. 독립형 ESS는 저장장치로 분류.',
                   ['가스터빈', '원전', '태양광 발전', '해상풍력', '용량 경매', '전력구매계약'],
                   ['gas turbines', 'nuclear power', 'solar power', 'wind power', 'PJM capacity auction', 'power purchase agreement'],
                   ['발전소 인허가', '원전 계속운전', '발전 보조금'], ['power plant permit', 'nuclear license', 'clean energy tax credit']),
    'batteries': ('🔋', 'ESS·전력저장', '전력 저장과 직접 연결된 배터리·PCS·인버터·시스템·운영사. 전기차 판매 및 차량용 배터리 단독 이슈 제외.',
                  ['ESS', '전력저장장치', '에너지저장장치', '계통용 배터리', 'ESS용 배터리'],
                  ['BESS', 'energy storage', 'grid battery', 'battery storage', 'storage inverter'],
                  ['ESS 입찰', 'ESS 보조금', 'ESS 안전기준'], ['storage procurement', 'energy storage tax credit', 'battery storage safety']),
    'entertainment': ('🎬', '엔터·콘텐츠', '음악·공연·영화·영상·OTT 및 IP 사업. 연예인 근황이나 단순 홍보 제외.',
                      ['콘서트 매출', '월드투어', '음반 판매량', '음원 스트리밍', 'OTT 가입자', '영화 관객수'],
                      ['concert ticket sales', 'world tour', 'album sales', 'music streaming', 'streaming subscribers', 'box office'],
                      ['공연 허가', '콘텐츠 규제', '저작권료'], ['concert permits', 'streaming royalties', 'content regulation']),
}

# Map new sectors to an existing baseline of three domestic and three foreign outlets.
PUBLISHER_EXTENSIONS = {'infrastructure': 'components', 'generation': 'power', 'entertainment': 'travel'}
OFFICIAL = (
    ('coreweave_ir', 'CoreWeave IR', 'investors.coreweave.com', 'en', ['ai_cloud']),
    ('samsung_news', '삼성전자 뉴스룸', 'news.samsung.com', 'ko', ['memory', 'compute_foundry']),
    ('hynix_news', 'SK하이닉스 뉴스룸', 'news.skhynix.co.kr', 'ko', ['memory']),
    ('tsmc_ir', 'TSMC IR', 'investor.tsmc.com', 'en', ['compute_foundry']),
    ('asml_ir', 'ASML IR', 'investor.asml.com', 'en', ['components']),
    ('vertiv_ir', 'Vertiv IR', 'investors.vertiv.com', 'en', ['infrastructure']),
    ('ge_news', 'GE Vernova 뉴스룸', 'gevernova.com', 'en', ['power', 'generation']),
    ('pjm_news', 'PJM Inside Lines', 'insidelines.pjm.com', 'en', ['power', 'generation', 'batteries']),
    ('fluence_ir', 'Fluence IR', 'ir.fluenceenergy.com', 'en', ['batteries']),
    ('amore_news', '아모레퍼시픽 뉴스룸', 'apgroup.com', 'ko', ['beauty']),
    ('coupang_news', '쿠팡 뉴스룸', 'news.coupang.com', 'ko', ['retail']),
    ('cj_news', 'CJ 뉴스룸', 'newsroom.cj.net', 'ko', ['food', 'entertainment']),
    ('kal_news', '대한항공 뉴스룸', 'news.koreanair.com', 'ko', ['travel']),
    ('netflix_news', 'Netflix 뉴스룸', 'about.netflix.com', 'en', ['entertainment']),
)


def _topic_sources(sources, sectors):
    selected = []
    for source in deepcopy(sources):
        for field in ('sectors', 'focus_sectors'):
            if field not in source:
                continue
            include = set(source[field])
            for new, base in PUBLISHER_EXTENSIONS.items():
                if base in include and not (new == 'entertainment' and source['id'] == 'skift'):
                    include.add(new)
            source[field] = [s for s in sectors if s in include]
        if source['sectors']:
            selected.append(source)
    for sid, name, domain, language, relevant in OFFICIAL:
        matching = [s for s in relevant if s in sectors]
        if matching:
            selected.append(dict(id=sid, name=name, kind='official', supplemental=True, language=language,
                                 region='국내' if language == 'ko' else '해외', domains=[domain], feeds=[],
                                 sectors=matching, focus_sectors=matching, discovery_query=f'site:{domain} when:2d'))
    if 'entertainment' in sectors:
        selected.append(dict(id='variety', name='Variety', kind='media', language='en', region='해외',
                             domains=['variety.com'], feeds=[], discovery_query='site:variety.com when:2d',
                             sectors=['entertainment'], focus_sectors=['entertainment']))
    return selected


def _preferred_names(leaders, language):
    pattern = '[가-힣]' if language == 'ko' else '^[^가-힣]+$'
    return [next((name for name in row if re.search(pattern, name)), row[0]) for row in leaders]


def _sector(config, sector, topic, leaders):
    if sector in SPECIALTIES:
        icon, name, scope, ko, en, ko_policy, en_policy = SPECIALTIES[sector]
        details = dict(name=name, icon=icon, scope=scope, keywords=ko + en,
                       search_terms={'ko': ko.copy(), 'en': en.copy()},
                       discovery_queries={'ko': {'industry': ko.copy(), 'policy': ko_policy.copy()},
                                          'en': {'industry': en.copy(), 'policy': en_policy.copy()}})
    else:
        details = config['sectors'][sector]
    if sector == 'ai_cloud':
        details['name'] = 'AI Labs·CSP·네오클라우드'
        details['scope'] = 'AI 모델의 이용량·과금 및 클라우드 인프라와 직접 관련된 사업 변화.'
        details['discovery_queries']['ko']['industry'] += ['네오클라우드', 'GPU 임대료']
        details['discovery_queries']['en']['industry'] += ['neocloud', 'GPU rental']
    if sector == 'power':
        details['name'] = '전력기기·전력망'
        details['scope'] += ' 발전사의 발전소나 터빈 단독 이슈는 발전원으로 분류.'
    details.update(group=topic, leaders=leaders, scenario=SCENARIOS[sector])
    details['companies'] = list(dict.fromkeys(name for row in leaders for name in row))
    for lang in ('ko', 'en'):
        details['discovery_queries'][lang]['company'] = _preferred_names(leaders, lang)
    details['scope'] += ' 검토 질문 — ' + SCENARIOS[sector]
    return details


def configure(config, sources, topic):
    """Build one edition without modifying the shared inputs or the other editions."""
    title, sectors = TOPICS[topic]
    leaders = json.loads((Path(__file__).resolve().parents[1] / 'watchlists.json').read_text(encoding='utf-8'))
    cfg = deepcopy(config)
    cfg['groups'] = {topic: {'name': title}}
    cfg['sectors'] = {s: _sector(cfg, s, topic, leaders[s]) for s in sectors}
    return cfg, _topic_sources(sources, sectors)
