"""매일 아침 실행: 공고 수집 → 점수 → docs/index.html 대시보드 생성.

    python agent.py
"""
import html
import json
import time
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from score import CHECK_DETAIL, annotate
from sources import KST, SOURCES, lh_youth_units, notice_pdfs
from terms import VERSION, parse_terms, rent_view

ROOT = Path(__file__).parent
SEEN_FILE = ROOT / "data" / "seen.json"  # {공고 id: 처음 본 날짜} — '새 공고' 표시용
TERMS_FILE = ROOT / "data" / "terms.json"  # {공고 id: 공고문 PDF에서 읽은 접수 기간·금액}
OUT_FILE = ROOT / "docs" / "index.html"
PDF_BUDGET = 600  # 초. 공고문 읽기가 길어져도 대시보드는 제때 만든다. 남은 것은 다음 실행이 이어서 읽는다
APPLY_GRACE_DAYS = 7  # 신청일만 알고 마감일은 모르는 공고를 신청일 뒤 며칠까지 보여 줄지


def collect():
    notices, errors = [], []
    for name, fetch in SOURCES.items():
        try:
            got = fetch()
            print(f"{name}: {len(got)}건")
            notices += got
        except Exception as e:  # 한 곳이 막혀도 나머지는 보여 준다
            # 요청 URL에 API 키가 들어가므로 예외 메시지 대신 종류와 상태 코드만 남긴다
            status = getattr(getattr(e, "response", None), "status_code", None)
            msg = f"{name} 수집 실패: {type(e).__name__}" + (f" {status}" if status else "")
            print(msg)
            errors.append(msg)
    return notices, errors


def _shift(day, days):
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def is_closed(n, today):
    if n["deadline"]:
        return n["deadline"] < today
    return bool(n.get("apply_date")) and _shift(n["apply_date"], APPLY_GRACE_DAYS) < today


def _date_order(n, today):
    """마감·신청일이 가까운 순. 신청일이 이미 지난 공고와 날짜를 모르는 공고는 뒤로."""
    day = n["deadline"] or n.get("apply_date")
    return (day is None or day < today, day or "")


def mark_new(notices, today):
    seen = json.loads(SEEN_FILE.read_text(encoding="utf-8")) if SEEN_FILE.exists() else {}
    for n in notices:
        n["first_seen"] = seen.setdefault(n["id"], today)
        # 저녁에 갱신돼도 다음 날 아침에 NEW 로 보이도록 어제 것까지 포함
        n["new"] = n["first_seen"] >= _shift(today, -1)
    cutoff = _shift(today, -120)
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    SEEN_FILE.parent.mkdir(exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=0), encoding="utf-8")


def add_terms(rental, today):
    """공고문 PDF에서 접수 기간·금액을 읽어 붙인다. 정정공고를 반영하려고 하루에 한 번 다시 읽는다."""
    cache = json.loads(TERMS_FILE.read_text(encoding="utf-8")) if TERMS_FILE.exists() else {}
    kept, failed, began = {}, Counter(), time.monotonic()
    for n in rental:
        t = cache.get(n["id"])
        if not t or t["read"] != today or t["version"] != VERSION:
            try:
                if time.monotonic() - began > PDF_BUDGET:
                    raise TimeoutError
                t = read_terms(n, today)
            except Exception as e:  # 깨진 PDF 하나 때문에 전체가 멈추면 안 된다. 예전에 읽은 값이 있으면 쓴다
                failed[f"{n['source']} {type(e).__name__}"] += 1
                print(f"  공고문 읽기 실패 {n['id']}: {type(e).__name__}")
        if not t:
            continue
        kept[n["id"]] = t
        n["rent"] = t["rent"]
        # 사이트가 준 날짜가 우선. 청년안심주택은 사이트의 신청일과 시작일이 같을 때만 믿는다
        if t["end"] and not n["deadline"] and n.get("apply_date") in (None, t["start"]):
            n["apply_date"], n["deadline"], n["end_time"] = t["start"], t["end"], t["end_time"]
    TERMS_FILE.write_text(json.dumps(kept, ensure_ascii=False, indent=0), encoding="utf-8")
    print(f"공고문: {len(rental)}건 중 금액 {sum(bool(n.get('rent')) for n in rental)}건, "
          f"마감일 {sum(bool(n['deadline']) for n in rental)}건, 실패 {sum(failed.values())}건")
    return [f"공고문 {k}건을 읽지 못함 ({why}) · 다음 갱신 때 다시 시도" for why, k in failed.items()]


def read_terms(n, today):
    parsed = [parse_terms(data, n["posted"] or today) for data in notice_pdfs(n)]
    main = parsed[0] if parsed else {}
    return {"read": today, "version": VERSION, "start": main.get("apply_start"), "end": main.get("apply_end"),
            "end_time": main.get("apply_end_time"),
            "rent": rent_view([r for p in parsed for r in p["rents"]])}


def rank(notices, today, errors):
    """임대는 점수순, 분양은 점수 없이 마감순. 둘 다 마감 지난 공고는 뺀다."""
    rental, sale, dropped = [], [], []  # dropped: [(사유, 공고)]
    for n in notices:
        if is_closed(n, today):
            continue
        if any(w in n["title"] for w in CHECK_DETAIL):  # 제목만으론 대상이 불확실 → 상세 확인
            n["youth_units"] = lh_youth_units(n)
        why = annotate(n, today)
        if why:
            dropped.append((why, n))
            continue
        (sale if n["track"] == "분양" else rental).append(n)
    errors += add_terms(rental, today)
    dropped += [("접수 마감(공고문 기준)", n) for n in rental if is_closed(n, today)]
    rental = [n for n in rental if not is_closed(n, today)]
    rental.sort(key=lambda n: (-n["score"], _date_order(n, today)))
    sale.sort(key=lambda n: _date_order(n, today))
    return rental, sale, dropped


def dday(n, today):
    """마감일을 알면 '마감 D-3', 신청일만 알면 '신청일 D-3'."""
    label, day = ("마감", n["deadline"]) if n["deadline"] else ("신청일", n.get("apply_date"))
    if not day:
        return "마감일은 공고문 확인"
    if n["deadline"] and (n.get("apply_date") or "") > today:
        label, day = "접수 시작", n["apply_date"]
    d = (date.fromisoformat(day) - date.fromisoformat(today)).days
    if d < 0:
        return "신청일 지남 · 접수 중인지 확인"
    return f"오늘 {label}" if d == 0 else f"{label} D-{d}"


def period(n):
    if not n["deadline"]:
        return f"신청일 {n['apply_date']}" if n.get("apply_date") else ""
    end = f"{n['deadline']} {n.get('end_time') or ''}".strip()
    return f"접수 {n['apply_date']} ~ {end}" if n.get("apply_date") else f"마감 {end}"


def rent_html(n):
    e, rent = html.escape, n.get("rent")
    if not rent:
        return '<div class="rent none">금액을 자동으로 읽지 못함 · 공고문 확인</div>'
    rows = "".join(f"<tr><td>{e(label)}</td><td>{e(money)}</td></tr>" for label, money in rent["rows"])
    return f"""<details class="rent"><summary>{e(rent["summary"])} <span>({rent["count"]}종)</span></summary>
<table>{rows}</table></details>"""


def card(n, today):
    e = html.escape
    scored = "score" in n
    tier = "sale" if not scored else "top" if n["score"] >= 5 else "mid" if n["score"] >= 1 else "low"
    return f"""
<article class="card {tier}" data-src="{e(n['source'])}" data-new="{int(n['new'])}" data-score="{n['score'] if scored else ''}">
  <div class="tags">{" ".join(f'<span class="ht">{e(t)}</span>' for t in n["tags"])}
    {f'<span class="gj">내 가점 {n["gajeom"][0]}/84</span>' if "gajeom" in n else ''}</div>
  <div class="row">{f'<span class="score" title="관련도">{n["score"]:+d}</span>' if scored else ''}
    <span class="tag">{e(n['source'])}</span><span class="tag">{e(n['type'] or '')}</span>
    {'<span class="new">NEW</span>' if n['new'] else ''}
    <span class="dday">{dday(n, today)}</span></div>
  <a href="{e(n['url'])}" target="_blank" rel="noopener">{e(n['title'])}</a>
  <div class="meta">📍 {e(n.get('address') or n['region'] or '-')} · 게시 {n['posted'] or '-'}
    {f"· {period(n)}" if period(n) else ''}{f" · {e(n['status'])}" if n['status'] else ''}</div>
  {rent_html(n) if n["track"] == "임대" else ''}
  {"".join(f'<div class="warn">⚠ {e(w)}</div>' for w in n["warnings"])}
  {f'<div class="why">관련도: {e(" / ".join(n["reasons"]) or "해당 규칙 없음")}</div>' if scored else ''}
</article>"""


def render(rental, sale, dropped, errors, now):
    e = html.escape
    today = now.date().isoformat()
    counts = Counter(why for why, _ in dropped)
    # 제목만 보고 뺀 공고는 잘못 뺐는지 확인할 수 있게 목록으로 남긴다 (수도권 밖은 건수만)
    drop_items = "".join(f'<li>{e(why)} — <a href="{e(n["url"])}" target="_blank" rel="noopener">{e(n["title"])}</a></li>'
                         for why, n in sorted(dropped, key=lambda d: d[0]) if why != "수도권 밖")
    ranked = rental + sale
    cards = [card(n, today) for n in rental]
    sale_cards = [card(n, today) for n in sale]
    sources = sorted({n["source"] for n in ranked})
    src_btns = "".join(f'<label><input type="checkbox" class="src" value="{e(s)}" checked> {e(s)}</label>'
                       for s in sources)
    err_html = "".join(f'<p class="err">⚠️ {e(x)}</p>' for x in errors)
    n_new = sum(n["new"] for n in ranked)
    page = f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>청약·임대 공고 {today}</title>
<style>
 body{{font-family:system-ui,-apple-system,"Malgun Gothic",sans-serif;margin:0;background:#f6f7f9;color:#1d2433}}
 main{{max-width:760px;margin:auto;padding:16px}}
 h1{{font-size:1.3rem;margin:8px 0 4px}} .sub{{color:#5b6475;font-size:.9rem;margin:0 0 12px}}
 .filters{{display:flex;flex-wrap:wrap;gap:10px;font-size:.9rem;margin-bottom:12px}}
 .card{{background:#fff;border-radius:10px;padding:12px 14px;margin-bottom:10px;border-left:5px solid #c8ced8}}
 .card.top{{border-left-color:#1f8a5b}} .card.mid{{border-left-color:#d79b1d}} .card.low{{opacity:.6}} .card.sale{{border-left-color:#8a94a6}}
 details{{margin-top:20px}} summary{{cursor:pointer;font-weight:600}} .note{{font-size:.85rem;color:#5b6475}}
 .row{{display:flex;gap:6px;align-items:center;font-size:.8rem;margin-bottom:4px}}
 .score{{font-weight:700;font-size:.95rem;min-width:2.2em}}
 .tag{{background:#eef1f5;border-radius:4px;padding:1px 6px}}
 .new{{background:#d93a3a;color:#fff;border-radius:4px;padding:1px 6px;font-weight:700}}
 .dday{{margin-left:auto;font-weight:600;color:#b23b3b}}
 a{{color:#1d2433;font-weight:600;text-decoration:none}} a:hover{{text-decoration:underline}}
 .meta{{font-size:.85rem;color:#5b6475;margin-top:4px}} .why{{font-size:.78rem;color:#7a8396;margin-top:4px}}
 .tags{{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:6px;font-size:.8rem}}
 .ht{{color:#2457c5;font-weight:600}} .gj{{margin-left:auto;background:#2457c5;color:#fff;border-radius:4px;padding:1px 7px;font-weight:700}}
 .warn{{font-size:.8rem;color:#9a5b00;margin-top:4px}}
 .rent{{margin:6px 0 0;font-size:.88rem}} .rent summary{{color:#1f6b48}} .rent summary span{{font-weight:400;color:#5b6475}}
 .rent.none{{color:#7a8396}} .rent table{{width:100%;border-collapse:collapse;font-size:.82rem;margin-top:6px}}
 .rent td{{border-top:1px solid #eef1f5;padding:4px 6px 4px 0;vertical-align:top}} .rent td+td{{text-align:right}}
 .err{{background:#fff4e5;padding:8px;border-radius:6px;font-size:.9rem}}
</style></head><body><main>
<h1>오늘의 청약·임대 공고</h1>
<p class="sub">{now:%Y-%m-%d %H:%M} 갱신 · 임대 {len(rental)}건 · 분양 {len(sale)}건 · 새 공고 {n_new}건 ·
 제외 {len(dropped)}건({e(", ".join(f"{k} {v}" for k, v in counts.most_common()))}) ·
 금액·접수 기간은 공고문 PDF에서 자동으로 읽은 값이라 신청 전 원문 확인 ·
 #가점제·#추첨제는 공급 유형으로 추정한 선정 방식 · 숫자는 정렬용 관련도</p>
{err_html}
<div class="filters">{src_btns}
 <label><input type="checkbox" id="onlyNew"> 새 공고만</label>
 <label><input type="checkbox" id="hideLow" checked> 0점 이하 숨기기</label></div>
<section id="list">{''.join(cards) or '<p>임대 공고가 없습니다.</p>'}</section>
<details><summary>분양 공고 {len(sale)}건 (점수 제외 · 마감순)</summary>
<p class="note">분양은 당첨·계약 시 분양권이 주택 소유로 잡혀 임대 자격과 예비자 지위를 잃을 수 있고,
 계약 안 해도 당첨 기록·통장 소진이 남는다. 그래서 순위에 섞지 않는다.</p>
{''.join(sale_cards) or '<p>분양 공고가 없습니다.</p>'}</details>
<details><summary>제외한 글 {drop_items.count("<li>")}건 (잘못 빠진 공고가 있는지 확인용)</summary>
<ul class="note">{drop_items}</ul></details>
</main>
<script>
function apply(){{
  const srcs=[...document.querySelectorAll('.src:checked')].map(x=>x.value);
  const onlyNew=document.getElementById('onlyNew').checked, hideLow=document.getElementById('hideLow').checked;
  document.querySelectorAll('.card').forEach(c=>{{
    c.hidden=!srcs.includes(c.dataset.src)||(onlyNew&&c.dataset.new!=='1')||(hideLow&&c.dataset.score!==''&&+c.dataset.score<=0);
  }});
}}
document.querySelectorAll('input').forEach(i=>i.addEventListener('change',apply)); apply();
</script></body></html>"""
    OUT_FILE.parent.mkdir(exist_ok=True)
    OUT_FILE.write_text(page, encoding="utf-8")


def main():
    now = datetime.now(KST)
    today = now.date().isoformat()
    notices, errors = collect()
    mark_new(notices, today)
    rental, sale, dropped = rank(notices, today, errors)
    render(rental, sale, dropped, errors, now)
    print("제외:", dict(Counter(why for why, _ in dropped)))
    print(f"→ {OUT_FILE} (임대 {len(rental)}건, 분양 {len(sale)}건)")
    if not notices:
        raise SystemExit("모든 출처에서 수집 실패")


if __name__ == "__main__":
    main()
