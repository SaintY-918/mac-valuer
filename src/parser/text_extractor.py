import re
from typing import Optional

# PTT posts use both ASCII [] and full-width ［］ brackets interchangeably
_OPEN = r'[\[［]'
_CLOSE = r'[\]］]'


def _section(body: str, *tags: str) -> Optional[str]:
    """Return stripped content of the first matching [TAG] section, up to the next tag."""
    for tag in tags:
        pat = rf'{_OPEN}\s*{re.escape(tag)}\s*{_CLOSE}\s*(.*?)(?={_OPEN}|$)'
        m = re.search(pat, body, re.DOTALL | re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return None


# The lookbehind keeps Apple model numbers (A3204, A1644) from reading as prices.
_PRICE_TOKEN = re.compile(r"(?<![A-Za-z\d,.])(?:\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?\s*[kK]?)")
# What may sit between two prices that were written as a list: 、 / + , ; and
# whitespace, plus a currency word. Anything else ("原價", "可議到") means the
# second number is a comment on the first, not another item.
_PRICE_LIST_GAP = re.compile(r"[\s、，,;；/／+＋]*(?:NT\$?|元)?[\s、，,;；/／+＋]*", re.IGNORECASE)


def has_multiple_prices(body: str) -> bool:
    """True when [售價] lists two or more prices side by side (`13000、56000`).

    That is a post selling several items. Which price belongs to the machine
    being scored is unknowable from the section alone, so the caller must not
    pick one.
    """
    content = _section(body, chr(21806) + chr(20729))  # 售價
    if not content:
        return False
    prev_end = None
    run = 0
    for m in _PRICE_TOKEN.finditer(content):
        raw = m.group(0)
        mult = 1000 if raw.rstrip().lower().endswith("k") else 1
        try:
            val = float(raw.lower().rstrip("k").replace(",", "").strip()) * mult
        except ValueError:
            prev_end = None
            run = 0
            continue
        if val < 1000:
            prev_end, run = None, 0
            continue
        adjacent = prev_end is not None and _PRICE_LIST_GAP.fullmatch(content[prev_end:m.start()])
        run = run + 1 if adjacent else 1
        prev_end = m.end()
        if run >= 2:
            return True
    return False


def extract_price(body: str) -> Optional[float]:
    sell_tag = chr(21806) + chr(20729)  # 售價
    content = _section(body, sell_tag)
    if not content:
        return None
    # A list of prices is several items for sale. Taking the first one scored an
    # M5 MacBook at the 13,000 that was the price of the iMac next to it.
    if has_multiple_prices(body):
        return None
    m = re.search(r"([0-9][0-9,.]*)\s*([kK])\b", content)
    k_match = bool(m)
    if not m:
        m = re.search(r"([0-9][0-9,]*)", content)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
        if k_match:
            val *= 1000
        return val if val >= 1000 else None
    except ValueError:
        return None

def extract_location(body: str) -> Optional[str]:
    content = _section(
        body,
        '交易方式/地點', '地點/交易方式',
        '交易方式', '交易地點', '地點',
    )
    if not content:
        return None
    first_line = content.split('\n')[0].strip()
    return first_line[:60] if first_line else None


def extract_warranty(body: str) -> Optional[str]:
    content = _section(body, '保固', '保固期限', '保固狀態')
    if not content:
        return None
    return content.split('\n')[0].strip()[:50]


def extract_spec_line(body: str) -> Optional[str]:
    """Return [規格] or [型號] section text for further RAM/SSD/screen_size parsing."""
    return _section(body, '規格', '機器規格', '配備', '型號')
