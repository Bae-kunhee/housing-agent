"""공고 출처별 수집기. 각 함수는 같은 모양의 dict 목록을 돌려준다.

Notice = {
    "id": 출처 안에서 고유한 문자열 (출처 접두사 포함),
    "source": "LH" | "SH" | "청년안심주택" | "청약홈",
    "title": 공고 제목,
    "type": 공급 유형 (행복주택, 매입임대, 민간임대 ...),
    "region": 지역 (시/도 또는 단지명에서 알 수 있는 만큼),
    "address": 공급 위치 주소 (청약홈만. 시 단위 판별에 씀),
    "posted": 게시일 YYYY-MM-DD,
    "deadline": 접수 마감일 YYYY-MM-DD 또는 None(출처가 알려 주지 않음),
    "apply_date": 청약신청일 (청년안심주택만). 접수 마감일이 아니다 — 마감은 공고문 PDF에만 있다,
    "status": 상태 문구 또는 None,
    "url": 공고 상세 페이지,
    "track": "임대" | "분양"  — 분양은 당첨·계약 시 무주택 자격이 사라져 임대와 따로 본다,
}
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

UA = {"User-Agent": "Mozilla/5.0 (housing-notice-agent)"}
TIMEOUT = (10, 30)  # (연결, 응답)
# 해외에 있는 GitHub 서버에서는 연결이 가끔 끊긴다 → 간격을 늘려 가며 다시 시도하고 연결을 재사용한다
SESSION = requests.Session()
SESSION.mount("https://", HTTPAdapter(max_retries=Retry(
    total=3, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504), raise_on_status=False)))
KST = timezone(timedelta(hours=9))  # GitHub Actions 서버는 UTC


def _days_ago(days):
    return (datetime.now(KST) - timedelta(days=days)).date().isoformat()


def _get(url, **kw):
    r = SESSION.get(url, headers=UA, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def _date(text):
    """'2026.12.04', '2026-12-04', '20261204' -> '2026-12-04'. 못 읽으면 None."""
    if not text:
        return None
    digits = re.sub(r"\D", "", str(text))[:8]
    if len(digits) != 8:
        return None
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


# --- LH 청약플러스: 임대주택 공고 목록 ---------------------------------------
LH_LIST = "https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancList.do"
LH_VIEW = "https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancInfo.do"


def fetch_lh():
    html = _get(LH_LIST, params={"mi": "1026"}).text
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for tr in soup.select("table tbody tr"):
        a = tr.select_one("a.wrtancInfoBtn")
        tds = tr.find_all("td", recursive=False)
        if not a or len(tds) < 8:
            continue
        span = a.find("span")
        for em in span.find_all("em"):  # "1일전" 같은 꼬리표 제거
            em.decompose()
        pan_id, sys_cd, upp, ais = (a.get(f"data-id{i}") for i in range(1, 5))
        out.append({
            "id": f"LH-{pan_id}",
            "source": "LH",
            "title": span.get_text(" ", strip=True),
            "type": tds[1].get_text(strip=True),
            "region": tds[3].get_text(strip=True),
            "posted": _date(tds[5].get_text()),
            "deadline": _date(tds[6].get_text()),
            "status": tds[7].get_text(strip=True),
            "track": "임대",
            "url": f"{LH_VIEW}?panId={pan_id}&ccrCnntSysDsCd={sys_cd}"
                   f"&uppAisTpCd={upp}&aisTpCd={ais}&mi=1026",
        })
    return out


# 상세 페이지 주택형 표의 한 줄: "16형(청년) 16.19 30 공고문 확인 ..." → (계층, 세대수)
# 주택형 안내 이미지 목록에도 "16형(청년)"이 나오지만 면적·세대수가 없어 걸리지 않는다.
LH_UNIT_ROW = re.compile(r"\d+[A-Z]?형?\((청년|대학생)[^)]*\)\s+[\d.]+\s+(\d+)")


def lh_youth_units(notice):
    """LH 상세 페이지에서 청년·대학생 공급 세대수를 센다.

    {"청년": 30, "대학생": 100} / 없으면 {} / 확인할 수 없으면 None(LH가 아니거나 요청 실패).
    """
    if notice["source"] != "LH":
        return None
    try:
        page = BeautifulSoup(_get(notice["url"]).text, "html.parser")
    except requests.RequestException:
        return None
    for tag in page.select("script, style"):
        tag.decompose()
    units = {}
    for kind, count in LH_UNIT_ROW.findall(page.get_text(" ", strip=True)):
        units[kind] = units.get(kind, 0) + int(count)
    return units


# --- SH 서울주택도시개발공사: 주택임대 게시판 --------------------------------
SH_BASE = "https://www.i-sh.co.kr/main/lay2/program/S1T294C297/www/brd/m_247/"


SH_DAYS = 21        # 목록에 마감일이 없어 게시 후 이 기간까지만 보여 준다
SH_MAX_PAGES = 15


def fetch_sh():
    """한 쪽에 10건뿐이고 채용·결과 글이 많아, 최근 SH_DAYS 일치가 나올 때까지 넘긴다."""
    since, found = _days_ago(SH_DAYS), {}
    for page in range(1, SH_MAX_PAGES + 1):
        rows = _sh_page(page)
        found.update((n["id"], n) for n in rows if (n["posted"] or since) >= since)
        # 글 번호순이라 게시일이 조금 섞여 있다 → 한 쪽이 전부 오래됐을 때만 멈춘다
        if all(n["posted"] and n["posted"] < since for n in rows):
            break
    return list(found.values())


def _sh_page(page):
    soup = BeautifulSoup(_get(SH_BASE + "list.do", params={"page": page}).text, "html.parser")
    out = []
    for tr in soup.select("table tbody tr"):
        a = tr.select_one("a[onclick*=getDetailView]")
        if not a:
            continue
        seq = re.search(r"getDetailView\('(\d+)'\)", a["onclick"]).group(1)
        for s in a.select(".icoNew"):
            s.decompose()
        tds = tr.find_all("td", recursive=False)
        title = a.get_text(" ", strip=True)
        out.append({
            "id": f"SH-{seq}",
            "source": "SH",
            "title": title,
            "type": _type_from_title(title),
            "track": "분양" if "분양" in title else "임대",
            "region": "서울",
            "posted": _date(tds[3].get_text()) if len(tds) > 3 else None,
            "deadline": None,
            "status": None,
            "url": f"{SH_BASE}view.do?seq={seq}",
        })
    return out


# --- 서울시 청년안심주택 모집공고 --------------------------------------------
SOCO_LIST = "https://soco.seoul.go.kr/youth/pgm/home/yohome/bbsListJson.json"
SOCO_VIEW = "https://soco.seoul.go.kr/youth/bbs/BMSR00015/view.do"


def fetch_soco(pages=3):
    out = []
    for page in range(1, pages + 1):
        r = requests.post(SOCO_LIST, headers=UA, timeout=TIMEOUT,
                          data={"bbsId": "BMSR00015", "pageIndex": page})
        r.raise_for_status()
        for row in r.json()["resultList"]:
            title = row["nttSj"]
            out.append({
                "id": f"SOCO-{row['boardId']}",
                "source": "청년안심주택",
                "title": title,
                "type": {"1": "공공임대", "2": "민간임대"}.get(row.get("optn2"), "청년안심주택"),
                "region": "서울",
                "posted": _date(row.get("optn1")),
                "deadline": None,
                "apply_date": _date(row.get("optn4")),  # 사이트 표의 "청약신청일"
                "status": {"1": "최초모집", "2": "추가모집"}.get(row.get("optn5")),
                "track": "임대",
                "url": f"{SOCO_VIEW}?boardId={row['boardId']}&menuNo=400008",
            })
    return out


# --- 청약홈 (한국부동산원, 공공데이터포털 API) --------------------------------
# 키가 없으면 건너뛴다. data.go.kr 에서 "한국부동산원_청약홈 분양정보 조회 서비스" 활용신청.
APPLYHOME = "https://api.odcloud.kr/api/ApplyhomeInfoDetailSvc/v1/"
APPLYHOME_KINDS = {
    "getAPTLttotPblancDetail": "APT 분양",
    "getUrbtyOfctlLttotPblancDetail": "오피스텔·도시형·민간임대",
    "getPblPvtRentLttotPblancDetail": "공공지원 민간임대",
    "getRemndrLttotPblancDetail": "무순위·잔여세대",
}


def _applyhome_rows(op, key, since, per_page=100):
    page = 1
    while True:
        data = _get(APPLYHOME + op, params={
            "serviceKey": key, "page": page, "perPage": per_page,
            "cond[RCRIT_PBLANC_DE::GTE]": since,
        }).json().get("data", [])
        yield from data
        if len(data) < per_page:
            return
        page += 1


def fetch_applyhome():
    key = _clean_key(os.environ.get("DATA_GO_KR_KEY"))
    if not key:
        print("  청약홈: DATA_GO_KR_KEY 없음 → 건너뜀")
        return []
    # 키 값은 남기지 않고 모양만 로그에 남긴다 (401 원인 찾기용)
    print(f"  청약홈 키: 길이 {len(key)}")
    since = _days_ago(45)  # 공고 후 접수까지 한 달 넘게 걸리는 단지도 있다
    out = []
    for op, kind in APPLYHOME_KINDS.items():
        for row in _applyhome_rows(op, key, since):
            title = row.get("HOUSE_NM", "")
            # 오피스텔·도시형 묶음 안에도 민간임대가 섞여 있어 세부 구분명으로 가른다
            detail = f"{row.get('HOUSE_DTL_SECD_NM') or ''} {title}"
            is_rent = op == "getPblPvtRentLttotPblancDetail" or (
                op == "getUrbtyOfctlLttotPblancDetail" and "임대" in detail)
            out.append({
                "id": f"AH-{row.get('PBLANC_NO') or row.get('HOUSE_MANAGE_NO')}",
                "source": "청약홈",
                "title": title,
                "type": row.get("HOUSE_SECD_NM") or kind,
                "region": row.get("SUBSCRPT_AREA_CODE_NM") or "",
                "address": row.get("HSSPLY_ADRES") or "",
                "posted": _date(row.get("RCRIT_PBLANC_DE")),
                "deadline": _date(row.get("RCEPT_ENDDE") or row.get("SUBSCRPT_RCEPT_ENDDE")),
                "status": None,
                "track": "임대" if is_rent else "분양",
                # HOUSE_DTL_SECD_NM: 민영 / 국민(=공공)
                "public_sale": "공공분양" in title or "국민" in (row.get("HOUSE_DTL_SECD_NM") or ""),
                "url": row.get("PBLANC_URL") or "https://www.applyhome.co.kr",
            })
    return out


# --- 공고문 PDF -----------------------------------------------------------------
PDF_MAX_BYTES = 30_000_000


def notice_pdfs(notice):
    """공고문 PDF(와 SH의 주택목록 PDF)를 bytes 로. 청약홈은 API가 마감일을 주므로 읽지 않는다."""
    if notice["source"] not in ("LH", "SH", "청년안심주택"):
        return []
    html = _get(notice["url"]).text
    if notice["source"] == "SH":
        m = re.search(r"initParam\.downList\s*=\s*(\[.*?\])\s*;", html, re.S)
        files = [(f["oriFileNm"], f"/main/com/file/innoFD.do?brdId={f['brdId']}&seq={f['seq']}"
                                  f"&fileTp={f['fileTp']}&fileSeq={f['fileSeq']}")
                 for f in (json.loads(m.group(1)) if m else [])]
    else:
        soup = BeautifulSoup(html, "html.parser")
        files = []
        for a in soup.select("a[href]"):
            lh = re.search(r"fileDownLoad\('(\d+)'\)", a["href"])
            if lh:
                files.append((a.get_text(strip=True), f"/lhapply/lhFile.do?fileid={lh.group(1)}"))
            elif a["href"].startswith("/coHouse/cmmn/file/fileDown.do"):
                files.append((a.get_text(strip=True), a["href"]))
    files = [f for f in files if f[0].lower().endswith(".pdf")]
    # 공고문 하나 + 금액이 따로 실린 주택목록
    main = next((f for f in files if "공고" in f[0] and "목록" not in f[0]), files[0] if files else None)
    wanted = ([main] if main else []) + [f for f in files if "목록" in f[0] and f != main][:1]
    return [_pdf(urljoin(notice["url"], path)) for _, path in wanted]


def _pdf(url):
    with _get(url, stream=True) as r:
        data = b""
        for chunk in r.iter_content(1 << 16):
            data += chunk
            if len(data) > PDF_MAX_BYTES:
                raise ValueError("PDF가 너무 큼")
    if not data.startswith(b"%PDF"):
        raise ValueError("PDF가 아님")
    return data


def _clean_key(raw):
    """Secret 붙여넣기 실수 보정: 앞뒤 공백·줄바꿈·따옴표 제거, Encoding 키(%2B 등)는 Decoding 키로."""
    if not raw:
        return None
    key = raw.strip().strip("'\"").strip()
    return unquote(key) if "%" in key else key


def _type_from_title(title):
    for t in ["행복주택", "청년안심주택", "매입임대", "전세임대", "국민임대",
              "장기전세", "영구임대", "공공임대", "분양"]:
        if t in title:
            return t
    return "기타"


SOURCES = {"LH": fetch_lh, "SH": fetch_sh, "청년안심주택": fetch_soco, "청약홈": fetch_applyhome}
