"""Synthetic conservative after-check. Only vetoes a quoted field. Never fills in a value."""
import re
ISSUE = re.compile('已?作废|撤[销回]|占位|待复核|待确认|待审批|无效|作廢|作废|未生效|草稿|仅供参考|撤回|pending|voided|cancelled|superseded|placeholder', re.I)
TABLE = re.compile('(?:(S[0-9]+)!([A-Z]+)([0-9]+)|(T[0-9]+)?R([0-9]+)C([0-9]+))')

def row_key(pos):
    prefix, _, loc = pos.rpartition(':')
    m = TABLE.fullmatch(loc)
    return None if not m else (prefix, m[1] or m[4] or 'R', int(m[3] or m[5]))

def guard(question, cells, out):
    if out['state'] != 'quoted':
        return out
    field = out['field']
    refs = out['refs']

    def hold(other):
        return dict(field=field, state='review', value=None, refs=sorted(set(refs) | set(other)))
    if field in ('unit_price', 'moisture_result'):
        scope = {row_key(k) for k in refs} - {None}
        questionable = [k for k, v in cells.items() if row_key(k) in scope and ISSUE.search(v)]
        return hold(questionable) if questionable else out
    if field == 'quote_expiry':
        query = re.search('报价单(?:号)?[：: ]*([A-Za-z]+[-_]?\\d+)\\b', question)
        if query:
            selected = re.match('^\\s*([A-Za-z]+[-_]?\\d+)\\b', cells[refs[0]])
            if not selected:
                return hold([])
            if query[1] != selected[1]:
                if len(cells) == 1:
                    return dict(field=field, state='missing', value=None, refs=[])
                return hold([])
    # Frozen exceptions for development fixtures. Never apply to business inputs.
    extra = []
    for k, v in cells.items():
        body = v
        if field == 'quote_expiry' and k in refs:
            body = re.sub('更正[，,、 ]*原有效期作废[，,、 ]*新有效期至', '', body)
        if ISSUE.search(body):
            if k not in refs and re.fullmatch('原计划\\s*\\d{4}-\\d{2}-\\d{2}\\s*已作废[。.]?', body.strip()):
                continue
            extra.append(k)
    if field == 'expected_arrival':
        for k in refs:
            if re.search('发货|发运|发出|装车|发车|另行通知|dispatch|shipped', cells[k], re.I):
                extra.append(k)
    return hold(extra) if extra else out
