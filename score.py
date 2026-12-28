"""공고 분류와 '나에게 유리한가' 판단.

1) 선정 방식 태그: #가점제 / #추첨제 / #확인필요  (공급 유형으로 추정 — 최종은 공고문)
2) 가점제 공고에는 PROFILE 로 계산한 내 가점(민영 APT 84점 만점 기준)을 붙인다.
3) 지역: 서울 > 수도권 주요 도시 > 그 밖의 수도권만 본다. 수도권 밖은 제외.
4) 관련도 = 지역 등급 점수 + RULES. 정렬용.
분양 공고는 점수 순위에 섞지 않고 대시보드에서 따로 보여 준다(agent.py).
"""
import json
import os
from datetime import date
from pathlib import Path

# --- 내 조건 -----------------------------------------------------------------
# 개인정보라 코드에 두지 않는다. GitHub Actions 에서는 Secret PROFILE_JSON, 내 PC 에서는 profile.json
# (.gitignore 대상). 형식은 profile.example.json 참고.
#   birth: 생년월일(통장 가입기간의 만 19세 전 인정 한도 계산)
#   same_household_as_parents / parents_houses: 세대 유주택 판단 (오피스텔은 청약에서 주택 수 제외)
#   dependents: 부양가족 수 (주택 소유 직계존속은 못 넣음)
#   kosaf_decile: 한국장학재단 소득분위 (대시보드에는 표시하지 않는다)


def _load_profile():
    raw = os.environ.get("PROFILE_JSON")
    if raw:
        return json.loads(raw)
    path = Path(__file__).parent / "profile.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


PROFILE = _load_profile()


def _years(since, today):
    a, b = date.fromisoformat(since), date.fromisoformat(today)
    return (b - a).days / 365.25


def my_gajeom(p=PROFILE, today=None):
    """민영주택 가점(84점) = 무주택기간 32 + 부양가족 35 + 통장 가입기간 17.

    (점수, [항목 설명]) 반환. 근거: 주택공급에 관한 규칙 별표1 (요약, Claude 정리 — 원문 확인 권장).
    """
    today = today or date.today().isoformat()
    parts = []

    # 무주택기간: 세대원 중 주택 소유자가 있으면 유주택(0점).
    # 무주택이면 만 30세(또는 혼인) 이후부터 셈 → 30세 미만 미혼은 '1년 미만' 2점.
    household_owns = p["same_household_as_parents"] and p["parents_houses"] > 0
    if household_owns:
        homeless = 0
        parts.append("무주택 0 (같은 세대 부모 주택 → 유주택 세대)")
    else:
        age = _years(p["birth"], today)
        start_years = 0 if (age < 30 and not p["married"]) else max(0, age - 30)
        homeless = min(32, 2 + 2 * int(start_years))
        parts.append(f"무주택 {homeless}")

    # 부양가족: 0명 5점, 1명당 +5, 최대 35
    dep = min(35, 5 + 5 * p["dependents"])
    parts.append(f"부양가족 {dep}")

    # 통장 가입기간: 만 19세 전 기간은 최대 5년만 인정(2024 개정). n년 이상 n+1년 미만 = n+2점, 15년 이상 17점
    adult_from = date.fromisoformat(p["birth"]).replace(year=date.fromisoformat(p["birth"]).year + 19)
    total = _years(p["account_opened"], today)
    minor = max(0.0, min(total, (adult_from - date.fromisoformat(p["account_opened"])).days / 365.25))
    counted = total - minor + min(minor, 5)
    acct = 17 if counted >= 15 else (1 if counted < 0.5 else 2 if counted < 1 else int(counted) + 2)
    parts.append(f"통장 {acct} (인정 {counted:.1f}년)")

    return homeless + dep + acct, parts


# --- 선정 방식 분류 ------------------------------------------------------------
# 앞에서부터 처음 맞는 규칙을 쓴다. (키워드, 태그들)
METHOD_RULES = [
    (("무순위", "불법행위", "오피스텔", "도시형", "생활숙박", "잔여세대"), ["#추첨제"]),
    (("APT",), ["#가점제", "#추첨제"]),          # 민영: 면적·지역별로 가점/추첨 비율이 섞임. 공공분양은 순차제
    (("국민임대", "영구임대", "장기전세"), ["#가점제"]),  # 순위 안에서 공고별 배점표
    (("행복주택", "청년안심", "매입임대", "기숙사", "전세임대", "민간임대", "공공임대분"), ["#추첨제"]),
]


def method_tags(n):
    if n.get("public_sale"):  # 공공분양 일반공급: 납입 인정금액·횟수 순 + 일부 추첨. 민영 가점은 안 쓴다
        return ["#순차제", "#추첨제"]
    text = f"{n['type'] or ''} {n['title']} {n['source']}"
    for words, tags in METHOD_RULES:
        if any(w in text for w in words):
            return tags
    return ["#확인필요"]


# --- 지역 등급 ----------------------------------------------------------------
# 서울 > 수도권 주요 도시(교통·인프라) > 그 밖의 수도권. 수도권 밖은 대시보드에서 뺀다.
# 주요 도시 목록은 내 판단으로 고칠 것. 공고 제목·주소에 이 이름이 있으면 주요 도시로 본다.
MAJOR_CITIES = [
    "성남", "분당", "판교", "위례", "수원", "광교", "용인", "수지", "기흥", "고양", "일산", "삼송",
    "과천", "하남", "미사", "감일", "광명", "안양", "평촌", "부천", "의왕", "구리", "동탄",
    "송도", "청라", "부평",
]
TIER_POINTS = {"서울": 3, "수도권 주요": 2, "수도권 기타": 1}


def region_tier(n):
    """'서울' | '수도권 주요' | '수도권 기타' | None(수도권 밖)."""
    where = n["region"] or ""
    text = f"{n['title']} {n.get('address') or ''}"
    if where.startswith("서울"):
        return "서울"
    if where.startswith(("경기", "인천")):
        return "수도권 주요" if any(c in text for c in MAJOR_CITIES) else "수도권 기타"
    return None


def region_tags(n, tier, p=PROFILE):
    """지역 등급 + 해당지역 우선 여부(가점제·추첨제 모두에 붙는다)."""
    tags = [f"#{tier}"]
    if p and any(w in f"{n['title']} {n.get('address') or ''}" for w in (p["residence"], "위례", "분당", "판교")):
        tags.append("#해당지역")
    return tags


# --- 대상이 내가 아닌 공고: 대시보드에서 뺀다 ---------------------------------------
# (제외 사유, 제목·유형에 들어가는 키워드). 청년·대학생 1인 무주택자 기준.
NOT_FOR_ME = [
    ("신혼부부·다자녀", ("신혼", "다자녀", "한부모", "미리내집", "장기전세주택2")),
    ("고령자", ("고령자", "공공실버", "실버", "노인")),
    ("수급자·취약계층", ("영구임대", "주거취약", "지원주택", "장애인", "국가유공자", "보훈")),
    ("주택 아님(운영자·상가·채용)", ("어린이집", "운영예정자", "운영자 모집", "상가", "채용", "일자리")),
]


# 입주자를 모집하는 글이 아닌 것. SH 게시판에는 결과·안내·용역 글이 섞여 올라온다.
NOT_RECRUITING = ("발표", "결과", "경쟁률", "입주안내", "계약안내", "당첨자", "철거민")


def is_recruiting(n):
    if any(w in n["title"] for w in NOT_RECRUITING):
        return False
    return n["source"] != "SH" or "모집" in n["title"] or "공급" in n["title"]


# 제목에 이 키워드가 있어도 한 공고 안에 청년 물량이 섞일 수 있다 → 상세 페이지로 확인(agent.py).
CHECK_DETAIL = ("신혼",)


def not_for_me(n):
    text = f"{n['title']} {n['type'] or ''}"
    for why, words in NOT_FOR_ME:
        if any(w in text for w in words):
            if any(w in n["title"] for w in CHECK_DETAIL):
                units = n.get("youth_units")
                if units is None or sum(units.values()):  # 확인 못 했거나 청년 물량 있음 → 남긴다
                    return None
            return why
    return None


def detail_tags(n):
    units = n.get("youth_units")
    if units is None:
        return ["#공고문 확인필요"] if any(w in n["title"] for w in CHECK_DETAIL) else []
    return [f"#{k} {v}세대" for k, v in units.items()]


def warnings(n):
    """공개 페이지에 나가므로 내 조건(소득·주택)에 따라 달라지지 않는 일반 안내만 쓴다."""
    out = []
    if "행복주택" in n["title"]:
        out.append("대학생 계층은 부모 소득 합산, 청년 계층은 본인 소득 — 계층 선택 전 소득 기준 확인")
    if n.get("public_sale"):
        out.append("공공분양 일반공급은 통장 납입 인정금액·횟수 순이 중심 (민영 가점과 무관)")
    if n.get("public_sale") or "#가점제" in method_tags(n):
        out.append("무주택세대구성원 요건: 같은 세대 전원이 무주택이어야 함")
    return out


# --- 관련도(정렬용, 임시) ---------------------------------------------------------
def _has(*words):
    return lambda n: any(w in n["title"] or w in (n["type"] or "") for w in words)


RULES = [
    ("청년·대학생 대상", _has("청년", "대학생"), 3),
    ("행복주택", _has("행복주택"), 2),
    ("청년안심주택", lambda n: n["source"] == "청년안심주택", 1),
    ("자격 해당 낮음(국민임대: 무주택세대·소득 70%)", _has("국민임대"), -4),
]


def score(notice, tier):
    """(관련도, [이유...]). 지역 등급 점수 + RULES."""
    total, reasons = TIER_POINTS[tier], [f"{tier} {TIER_POINTS[tier]:+d}"]
    for why, cond, pts in RULES:
        if cond(notice):
            total += pts
            reasons.append(f"{why} {pts:+d}")
    return total, reasons


def annotate(n, today):
    """대시보드에 필요한 판단을 공고 dict 에 붙인다.

    보여 줄 공고면 None, 뺄 공고면 제외 사유 문자열을 돌려준다.
    """
    tier = region_tier(n)
    if tier is None:
        return "수도권 밖"
    if not is_recruiting(n):
        return "모집공고 아님"
    why = not_for_me(n)
    if why:
        return f"대상 아님: {why}"
    n["tags"] = method_tags(n) + region_tags(n, tier) + detail_tags(n)
    n["warnings"] = warnings(n)
    # 84점 가점은 민영 APT 분양에만 쓴다. 국민임대·장기전세는 배점표가 따로 있다
    if "#가점제" in n["tags"] and n["track"] == "분양" and PROFILE:
        n["gajeom"] = my_gajeom(today=today)
    if n["track"] != "분양":
        n["score"], n["reasons"] = score(n, tier)
    return None
