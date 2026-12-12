"""Stable pointers into the text actually shown to the model, scoped to one request."""
import re


def indexed_text(title, snippet):
    refs = {'@title': title[:200]} if len(title[:200].strip()) >= 12 else {}
    lines = []
    for line in snippet.splitlines():
        line = line.strip()
        while line:
            cut = len(line) if len(line) <= 200 else max(
                line.rfind(' ', 96, 200), line.rfind('。', 96, 200) + 1) or 200
            chunk = line[:cut].strip()
            line = line[cut:].lstrip()
            if len(chunk) < 12:
                lines.append(chunk)
                continue
            ref = '@b' + str(len(lines) + 1)
            refs[ref] = chunk
            lines.append(ref + ' ' + chunk)
    return '\n'.join(lines), refs


def expand_refs(rows, catalog, required_passages=None):
    for row in rows:
        evidence = row.get('evidence')
        if not isinstance(evidence, list):
            continue
        ref = row.get('repair_ref')
        allowed = (required_passages or {}).get(ref) if isinstance(ref, str) else None
        for item in evidence:
            if not isinstance(item, dict):
                continue
            article, quote = item.get('article_id'), item.get('quote')
            if isinstance(article, str) and isinstance(quote, str):
                passages = catalog.get(article, {})
                if allowed is None:
                    item['quote'] = passages.get(quote, quote)
                else:
                    item['quote'] = passages.get(quote, '') if article in allowed else ''
        ref = row.get('scope_quote')
        if allowed is not None:
            row['scope_quote'] = ''
        if isinstance(ref, str) and re.fullmatch(r'@e[1-6]', ref):
            pos = int(ref[-1]) - 1
            if pos < len(evidence) and isinstance(evidence[pos], dict):
                row['scope_quote'] = evidence[pos].get('quote', '')
