"""Public-source schema check, no private inputs or outbound messages."""
import json
from .market import universe, quotes
from .market import CHART, KIND, UNIVERSE, get, parse_chart


def shape(obj, depth=0):
    if depth > 4:
        return "..."
    if isinstance(obj, list):
        return [len(obj), shape(obj[0], depth + 1)] if obj else []
    if isinstance(obj, dict):
        return {k: shape(v, depth + 1) for k, v in obj.items() if depth < 2 or isinstance(v, (dict, list)) or k in ("itemCode", "marketValue", "marketValueRaw", "localTradedAt", "closePrice", "accumulatedTradingValue", "date", "datetime", "bizdate", "tradingValue", "datetimeStr", "tradePrice", "officeId", "articleId")} | {"fields": list(obj)[:60]}
    return str(obj)[:35]


def smoke():
    print("universe",len(universe()[0]), universe()[1])
    print("quote",quotes("KOSPI", 1)["005930"])
    for name, url in {
        "list": UNIVERSE, "kind": KIND, "chart": CHART.format("005930"),
        "market": "https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page=1&pageSize=100",
        "stock": "https://m.stock.naver.com/api/stock/005930/integration",
        "day": "https://m.stock.naver.com/api/stock/005930/price?pageSize=21&page=1",
        "news": "https://m.stock.naver.com/api/news/stock/005930?pageSize=12&page=1",
        "rss": "https://dart.fss.or.kr/api/companyRSS.xml?crpCd=00126380",
        "disclosures": "https://m.stock.naver.com/front-api/stock/domestic/disclosure?code=005930&page=1&pageSize=20",
        "google": "https://news.google.com/rss/search?q=%22%EC%82%BC%EC%84%B1%EC%A0%84%EC%9E%90%22+when:7d&hl=ko&gl=KR&ceid=KR:ko",
    }.items():
        try:
            raw = get(url, attempts=1)
            if name == "chart":
                print(name, len(parse_chart(raw)), max(parse_chart(raw)))
            elif name == "disclosures":
                print(name, str(json.loads(raw))[:1200])
            elif name in ("kind", "rss", "google"):
                print(name, len(raw), raw[:800], raw.count(b"<item"))
            elif name == "list":
                print(name, len(json.loads(raw)["companies"]))
            else:
                print(name, str(shape(json.loads(raw)))[:1650])
        except Exception as exc:
            print(name, type(exc).__name__, getattr(exc, "code", None))
