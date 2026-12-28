"""공고문 PDF에서 접수 기간과 보증금·월세를 뽑는다.

표 제목("보증금", "임대료")과 날짜 문구를 규칙으로 찾는다. 확신이 없으면 값을 비워 둔다
— 틀린 금액·날짜를 보여 주는 것보다 "공고문 확인"이 낫다.

parse_terms() 결과 = {
    "apply_start", "apply_end": 접수 기간 YYYY-MM-DD 또는 None,
    "apply_end_time": "18:00" 또는 None,
    "rents": [{"name": 단지명, "kind": "청년 특별", "size": "18.29",
               "options": [[보증금 만원, 월세 만원], ...]}, ...],   # 첫 번째가 기본 조건
}
"""
import io
import re
from datetime import date, timedelta

import pdfplumber

VERSION = 1  # 추출 규칙을 바꾸면 올린다 → 저장해 둔 결과를 버리고 다시 읽는다

# 나에게 해당하지 않는 공급 대상. 같은 줄에 청년·대학생이 함께 있으면 해당으로 본다.
OTHERS = ("신혼", "고령자", "주거급여", "주거약자", "한부모", "수급자")
MINE = ("청년", "대학생")


def parse_terms(pdf_bytes, posted):
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        pages = [(p.extract_text() or "", p.extract_tables()) for p in pdf.pages]
    tables = [[[_clean(c) for c in row] for row in t] for _, ts in pages for t in ts]
    period = _period_from_tables(tables, posted) or _period_from_text(
        "\n".join(text for text, _ in pages), posted)
    start, end, end_time = period or (None, None, None)
    rents = []
    for t in tables:
        rents += _rents_from_table(t)
    return {"apply_start": start, "apply_end": end, "apply_end_time": end_time, "rents": rents}


def _clean(cell):
    return None if cell is None else re.sub(r"\s+", " ", cell.replace("\x00", "")).strip()  # None = 합쳐진 칸


def _squash(text):
    return re.sub(r"[\s\x00]+", "", text or "")


# --- 접수 기간 ------------------------------------------------------------------
# 2026.12.28 / 26.12.14 / 12.30 / 2026년12월28일 / 오타 "2026.12..28". 공백을 없앤 글에 쓴다.
DATE = r"(?:(?:20)?(\d{2})[.년/]+)?(\d{1,2})[.월/]+(\d{1,2})(?!\d|:)"
TIME = re.compile(r"(\d{1,2}):(\d{2})|(\d{1,2})시")
SPAN = r"[^~∼～\-]{0,16}[~∼～\-]"


def _dates(text, posted):
    """글 안의 날짜들을 (date, 끝 위치)로. 연도가 없으면 앞 날짜나 게시일 기준으로 채운다."""
    ref, out = date.fromisoformat(posted), []
    for m in re.finditer(r"(?<![\d:.])" + DATE, text):
        yy, mm, dd = m.groups()
        base = out[-1][0] if out else ref
        try:
            d = date(2000 + int(yy) if yy else base.year, int(mm), int(dd))
            if not yy and d < base - timedelta(days=180):  # 12월 → 1월
                d = d.replace(year=d.year + 1)
        except ValueError:
            continue
        out.append((d, m.end()))
    return out


def _period(text, posted):
    """'12.28(월) 09:00 ~ 12.30(수) 23:00' 꼴 → (시작, 끝, 끝 시각). 게시일과 안 맞으면 None."""
    found = _dates(text, posted)
    if not found:
        return None
    (start, _), (end, pos) = found[0], found[min(1, len(found) - 1)]
    ref = date.fromisoformat(posted)
    if not ref - timedelta(days=1) <= start <= end <= ref + timedelta(days=90):
        return None
    times = TIME.findall(text[pos:pos + 24])
    end_time = None
    if times:
        # 날짜가 하나뿐이면 "10:00~23:00"의 뒤쪽, 둘이면 끝 날짜 바로 뒤의 시각
        h, m, h2 = times[0] if len(found) > 1 else times[-1]
        end_time = f"{int(h or h2):02d}:{m or '00'}"
    return start.isoformat(), end.isoformat(), end_time


def _period_from_tables(tables, posted):
    """청년안심주택 일정표: '입주자 모집공고 ▷ 청약신청 ▷ …' 제목 줄 아래 칸."""
    for t in tables:
        for head, body in zip(t, t[1:]):
            if not any("모집공고" in _squash(c) for c in head):
                continue
            for h, b in zip(head, body):
                if _squash(h).startswith("청약신청"):
                    return _period(_squash(b), posted)
    return None


PERIOD_TEXT = [
    # 앞쪽이 확실한 문구. 서류 접수는 당첨 뒤 절차일 수 있어 다른 문구가 없을 때만 쓴다.
    r"(?:접수기간|신청기간|청약기간|모집기간|청약신청|신청접수|청약접수|신청서접수|입주신청)",
    r"(?:서류접수|서류제출|접수)",
]


def _period_from_text(text, posted):
    text = _squash(text)
    for words in PERIOD_TEXT:
        spans = []
        for m in re.finditer(words + r"[^\d]{0,20}(" + DATE + SPAN + r"[^\d]{0,6}" + DATE + r".{0,14})", text):
            p = _period(m.group(1), posted)
            # 1차 서류심사를 통과한 사람만 내는 "심사서류 제출기간"은 접수 기간이 아니다
            if p and "심사" not in text[max(0, m.start() - 12):m.start()]:
                spans.append(p)
        if spans:
            # 인터넷·방문처럼 기간이 여럿이면 가장 늦은 마감을 쓴다 (열려 있는 공고를 빼지 않도록)
            last = max(spans, key=lambda p: p[1])
            return min(p[0] for p in spans), last[1], last[2]
    return None


# --- 보증금·월세 -----------------------------------------------------------------
MONEY = re.compile(r"^\d{1,3}(?:,\d{3})+$|^\d+(?:\.\d+)?$")
COMMA = re.compile(r"^\d{1,3}(?:,\d{3})+$")


def _rents_from_table(t):
    first = next((i for i, row in enumerate(t) if any(c and COMMA.match(c) for c in row)), None)
    if not first:
        return []
    width = min(len(r) for r in t)
    heads = [_squash("".join(row[c] or "" for row in t[:first])) for c in range(width)]
    pairs = _money_columns(t[:first], width)
    if not pairs:
        return []
    label_cols = range(pairs[0]["dep"])
    size_cols = [c for c in range(width) if re.search(r"전용|타입|형별|유형\(㎡", heads[c])]
    name_col = next((c for c in label_cols if re.search("단지명|주택명", heads[c])), None)
    kind, name, sizes, out = "", "", {}, []
    for row in t[first:]:
        text = _squash("".join(row[c] or "" for c in label_cols))
        if re.search(r"소계|합계", text):
            kind = ""
            continue
        if name_col is not None and row[name_col]:
            name = row[name_col]
        new = _kind(text)
        if new:
            # "일반"만 적힌 줄은 위 칸의 대상(청년 등)을 이어받는다
            kind = new if any(w in new for w in MINE + OTHERS) else _merge(kind, new)
        for c in size_cols:
            if row[c] is not None:  # None = 위 줄과 합쳐진 칸 → 면적을 이어받는다
                sizes[c] = _size(row[c], heads[c])
        groups = {}
        for p in pairs:
            # 표 두 개가 나란히 붙어 있거나 대상별로 열이 나뉘면 전환 조건이 아니라 서로 다른 주택이다
            size_col = max((c for c in size_cols if c < p["dep"]), default=None)
            option = _option(row, p)
            if option:
                groups.setdefault((size_col, p["kind"] or kind), []).append(option)
        for (size_col, k), options in groups.items():
            if any(w in k for w in OTHERS) and not any(w in k for w in MINE):
                continue
            out.append({"name": name, "kind": k, "options": options,
                        "size": sizes.get(size_col, "")})
    return out


def _size(cell, head):
    m = re.search(r"\d{2,3}(?:\.\d+)?(?=\s*(?:㎡|m2))|\d{2,3}\.\d+", cell or "")
    if not m and "㎡" in head:
        m = re.match(r"\d{2,3}", cell or "")
    return m.group() if m else ""


def _money_columns(head_rows, width):
    """(보증금 열, 월세 열) 짝. '최대 전환 시' 같은 가정 조건은 뺀다."""
    own, above = [], []
    for c in range(width):
        cells = [_squash(row[c]) for row in head_rows]
        # 위 칸 "기준 임대료"가 두 열을 묶고 있어도 맨 아래 제목이 그 열의 진짜 이름이다
        own.append(next((x for x in reversed(cells) if re.search("보증금|임대료|월세", x)), ""))
        above.append("".join(_squash(_merged(row, c)) for row in head_rows))
    dep = [c for c in range(width) if "보증금" in own[c] and not re.search("임대료|계약금|잔금", own[c])
           and not re.search("전환|최대", above[c])]
    rent = [c for c in range(width) if re.search("임대료|월세", own[c]) and "보증금" not in own[c]
            and not re.search("전환|최대", above[c])]
    pairs = []
    for i, d in enumerate(dep):
        nxt = dep[i + 1] if i + 1 < len(dep) else width
        m = next((c for c in rent if d < c < nxt), None)
        if m is None:
            continue
        who = _column_kind([_squash(_merged(row, d)) for row in head_rows])
        rank = re.search(r"\d(?:[~∼]\d)?순위", above[d])
        pairs.append({"dep": d, "rent": m, "dep_head": own[d], "rent_head": own[m],
                      "kind": " ".join(([rank.group()] if rank else []) + who) if who else ""})
    return pairs


def _column_kind(cells):
    """열 제목 중 대상이 적힌 가장 아래 칸. 맨 위 칸은 표 이름("청년 매입임대주택 …")이라 뺀다."""
    return next(([w for w in MINE if w in x] for x in reversed(cells[1:]) if any(w in x for w in MINE)), [])


def _merged(row, c):
    """합쳐진 칸(None)이면 왼쪽 제목을 따른다."""
    while c > 0 and row[c] is None:
        c -= 1
    return row[c]


def _kind(text):
    words = [w for w in MINE + OTHERS if w in text]
    words += [w for w in ("특별", "일반", "소득있음", "소득없음") if w in text]
    return " ".join(words)


def _merge(old, new):
    keep = [w for w in old.split() if w in MINE + OTHERS]
    return " ".join(keep + new.split())


def _option(row, p):
    dep, rent = row[p["dep"]] or "", row[p["rent"]] or ""
    if not (MONEY.match(dep) and MONEY.match(rent)):
        return None
    dep, dep_won = _manwon(dep, p["dep_head"], 100_000)
    rent, rent_won = _manwon(rent, p["rent_head"], 10_000)
    # 단위가 제목에 없으면 크기로 추정하는데, 두 값의 추정이 어긋나면 믿지 않는다
    if dep_won is not None and rent_won is not None and dep_won != rent_won:
        return None
    if not (50 <= dep <= 60_000 and 1 <= rent <= 400):
        return None
    return [round(dep), round(rent, 1)]


def _manwon(cell, head, won_from):
    """(만원 단위 값, 크기로 추정했으면 '원 단위였나' 아니면 None)."""
    v = float(cell.replace(",", ""))
    if "천원" in head:
        return v / 10, None
    if "만원" in head:
        return v, None
    if "원)" in head:
        return v / 10_000, None
    won = v >= won_from
    return (v / 10_000 if won else v), won


# --- 화면용 요약 ------------------------------------------------------------------
MAX_ROWS = 12  # 이보다 많으면 단지·대상별 범위로 묶는다


def rent_view(rents):
    """rents → {"summary": 한 줄 범위, "count": 종류 수, "rows": [[이름표, 금액], ...]}. 없으면 None."""
    if not rents:
        return None
    unique = list({(r["name"], r["kind"], r["size"], str(r["options"])): r for r in rents}.values())
    if len(unique) <= MAX_ROWS:
        rows = [[_label(r["name"], r["kind"], r["size"]),
                 " → ".join(f"{d:,}만/{m:g}만" for d, m in r["options"])] for r in unique]
    else:
        groups = {}
        for r in unique:
            groups.setdefault((r["name"], r["kind"]), []).append(r)
        rows = [[_label(name, kind, _range([float(r["size"]) for r in g if r["size"]])), _rent_range(g)]
                for (name, kind), g in groups.items()]
    return {"summary": _rent_range(unique), "count": len(unique), "rows": rows}


def _label(name, kind, size):
    return " · ".join(x for x in (name, kind, f"{size}㎡" if size else "") if x) or "공급 주택"


def _range(values):
    if not values:
        return ""
    lo, hi = min(values), max(values)
    return f"{lo:,g}" if lo == hi else f"{lo:,g}~{hi:,g}"


def _rent_range(rents):
    base = [r["options"][0] for r in rents]
    return f"보증금 {_range([d for d, _ in base])}만 · 월세 {_range([m for _, m in base])}만"
