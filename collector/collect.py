# -*- coding: utf-8 -*-
"""혼잡공방 자료 수집기 — 매일 한 번 실행 (GitHub Actions 또는 PC).

만드는 파일 (docs/data/):
  meta.json    : 각 자료의 버전·날짜
  crowd.json   : 서울교통공사 30분 단위 열차 혼잡도 (collector/input/ 의 최신 파일을 변환)
  month.json   : 수도권 전 노선 역별·시간대별 승하차 (서울 열린데이터광장, 월 단위)
  recent.json  : 서울교통공사 역별·시간대별 승하차 (공공데이터포털, 매일) — 평소 vs 최근, 어제 값
  daily/YYYYMMDD.json : 매일 받은 원자료 요약 (공공데이터포털은 최근 7일만 주므로 여기 쌓아 둠)

환경변수
  DATA_GO_KR_KEY : 공공데이터포털 인증키 (일반 인증키 Decoding)
  PSGR_URL       : 공공데이터포털 「서울교통공사_역별승하차인원」 상세기능 요청주소 전체
  SEOUL_KEY      : 서울 열린데이터광장 일반 인증키
실행
  python collect.py            보통 실행
  python collect.py --sample   공공데이터포털 응답 앞부분과 필드 판별 결과만 보여 줌 (처음 한 번 확인용)
"""
import csv
import datetime
import glob
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.environ.get("OUT_DIR") or os.path.join(ROOT, "docs", "data")
DAILY = os.path.join(OUT, "daily")
INPUT = os.path.join(HERE, "input")
KST = datetime.timezone(datetime.timedelta(hours=9))
SEOUL_BASE = os.environ.get("SEOUL_API_BASE") or "http://openapi.seoul.go.kr:8088"
KEEP_DAYS = 120       # 일별 원자료 보관 기간
USUAL_DAYS = 90       # '평소' 계산 기간
RECENT = {"평일": 5, "토요일": 1, "일요일": 1}   # '최근' = 같은 요일종류 최근 N일


def log(*a):
    print(*a, flush=True)


# ---------------- 실행 기록 + 오류코드 ----------------
# 오류코드 모양: C-단계-원인   예) C-DAILY-HTTP403, C-MONTH-TIMEOUT, C-CROWD-FORMAT
#   단계: CROWD(혼잡도 파일) MONTH(월별 승하차) PLACES(장소표) DAILY(매일 승하차) RECENT(최근 보정표)
#   원인: HTTP###(서버가 거절), TIMEOUT(응답 없음), NET(연결 실패), API##(공공데이터포털 결과코드),
#         NOKEY(키 없음), FORMAT(파일·응답 형식), NODATA(아직 자료 없음), ERR(기타)
RUN = {"items": [], "critical": False}


def classify(e):
    s = str(e)
    m = re.search(r"HTTP (?:Error )?(\d{3})", s)
    if m:
        return "HTTP" + m.group(1)
    if "timed out" in s or "timeout" in s.lower():
        return "TIMEOUT"
    m = re.search(r"공공데이터포털 오류 (\w+)", s)
    if m:
        return "API" + m.group(1)
    if "[FORMAT]" in s or "JSON이 아닌" in s or "알아보지 못했" in s:
        return "FORMAT"
    if "urlopen error" in s or "onnection" in s or "Name or service" in s or "closed" in s or "Remote" in s:
        return "NET"
    return "ERR"


def rec(step, status, msg, cause=None, critical=False):
    """status: ok / skip / warn / fail"""
    code = "C-%s-%s" % (step, cause) if cause else None
    RUN["items"].append({"step": step, "status": status, "code": code, "msg": str(msg)[:400]})
    if critical:
        RUN["critical"] = True
    if status in ("fail", "warn"):
        log("!! [%s] %s" % (code or status, msg))


# ---------------- 이름 정리 (앱과 똑같은 규칙) ----------------
LINE_ALIAS = {
    "경부선": "1호선", "경인선": "1호선", "경원선": "1호선", "장항선": "1호선", "일산선": "3호선",
    "안산선": "4호선", "과천선": "4호선", "진접선": "4호선", "분당선": "수인분당선", "수인선": "수인분당선",
    "경의선": "경의중앙선", "중앙선": "경의중앙선", "공항철도1호선": "공항철도",
    "9호선2단계": "9호선", "9호선2~3단계": "9호선", "9호선3단계": "9호선", "9호선2-3단계": "9호선",
}


def norm_line(s):
    s = re.sub(r"\s+", "", str(s if s is not None else ""))
    if re.fullmatch(r"\d+", s):
        s = "%d호선" % int(s)
    s = re.sub(r"^0(\d호선)$", r"\1", s)
    return LINE_ALIAS.get(s, s)


def norm_st(s):
    s = re.sub(r"\(.*?\)", "", str(s if s is not None else ""))
    s = re.sub(r"\s+", "", s).strip()
    if len(s) > 2 and s.endswith("역"):
        s = s[:-1]
    return s


def norm_day(s):
    s = str(s or "")
    if "평" in s:
        return "평일"
    if "토" in s:
        return "토요일"
    if "일" in s or "공휴" in s:
        return "일요일"
    return "평일"


def norm_dir(s):
    s = str(s or "")
    if "내" in s:
        return "내선"
    if "외" in s:
        return "외선"
    if "하" in s:
        return "하선"
    return "상선"


def day_type(d):
    w = d.weekday()
    return "토요일" if w == 5 else "일요일" if w == 6 else "평일"


def to_ord(m):
    return m + 1440 if m < 240 else m


# ---------------- 공통 ----------------
def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "HonjapGongbang-Collector/1.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        safe = re.sub(r"((?:serviceKey|token)=)[^&]+", r"\1***", url)
        safe = re.sub(r"(:8088/)[^/]+", r"\1***", safe)
        raise RuntimeError("HTTP %d | 주소: %s | 서버 답: %s" % (e.code, safe, re.sub(r"\s+", " ", body)[:300]))
    try:
        return json.loads(raw)
    except ValueError:
        raise RuntimeError("JSON이 아닌 응답: " + raw[:300])


def save(name, obj):
    path = os.path.join(OUT, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def load(name, default=None):
    try:
        with open(os.path.join(OUT, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ---------------- ① 열차 혼잡도 파일 변환 ----------------
def read_tables(path):
    """[(시트이름, 행 목록), ...] — CSV는 시트 하나로 취급"""
    if path.lower().endswith(".xlsx"):
        import openpyxl  # GitHub Actions에서 설치됨
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        out = []
        for ws in wb.worksheets:
            out.append((ws.title, [["" if v is None else v for v in r] for r in ws.iter_rows(values_only=True)]))
        return out
    raw = open(path, "rb").read()
    text = raw.decode("cp949", "replace")
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    return [("", list(csv.reader(io.StringIO(text))))]


def time_cell(c):
    if isinstance(c, datetime.time):
        return to_ord(c.hour * 60 + c.minute)
    if isinstance(c, float) and 0 <= c < 1:
        return to_ord(round(c * 1440))
    c = str(c).strip()
    # 예: '5시30분', '05:30', '05:30~06:00' (앞 시각 사용)
    m = re.match(r"^(\d{1,2})\s*(?:시|:)\s*(\d{1,2})\s*분?(?::00)?\s*(?:[~\-–]\s*\d{1,2}\s*(?:시|:)\s*\d{1,2}\s*분?)?$", c)
    if m:
        return to_ord((int(m.group(1)) % 24) * 60 + int(m.group(2)))
    return None


def parse_crowd_table(tab, sheet_day):
    """한 표에서 (slots, rows) 추출. 요일 칸이 없으면 시트 이름(평일/토요일/일요일)을 씀."""
    for hi in range(min(15, len(tab))):
        H = [str(x).strip() for x in tab[hi]]
        slots = [(i, time_cell(tab[hi][i])) for i in range(len(H))]
        slots = [(i, o) for i, o in slots if o is not None]
        has_day = any("요일" in c for c in H)
        if len(slots) < 10 or not (has_day or sheet_day):
            continue

        def find(f):
            for i, c in enumerate(H):
                if f(c):
                    return i
            return -1
        i_day = find(lambda c: "요일" in c)
        i_line, i_no = find(lambda c: "호선" in c), find(lambda c: "역번호" in c)
        i_st = find(lambda c: "출발역" in c or c in ("역명", "역"))
        i_dir = find(lambda c: "상하" in c or "방향" in c)
        if i_line < 0 or i_st < 0:
            return None
        slots.sort(key=lambda x: x[1])
        rows = []
        for R in tab[hi + 1:]:
            if len(R) <= max(i_st, i_line):
                continue
            st, line = norm_st(R[i_st]), norm_line(R[i_line])
            if not st or not line or line == "호선":
                continue
            vals = []
            for i, _ in slots:
                try:
                    vals.append(round(float(str(R[i]).replace(",", "").replace("%", "").strip()), 1))
                except (ValueError, IndexError):
                    vals.append(None)
            if all(v is None for v in vals):
                continue
            try:
                no = int(float(R[i_no])) if i_no >= 0 else None
            except (ValueError, TypeError):
                no = None
            day = norm_day(R[i_day]) if i_day >= 0 else sheet_day
            rows.append([day, line, no, st, norm_dir(R[i_dir]) if i_dir >= 0 else "상선", vals])
        return [o for _, o in slots], rows
    return None


def build_crowd(meta):
    files = sorted(glob.glob(os.path.join(INPUT, "*.csv")) + glob.glob(os.path.join(INPUT, "*.xlsx")))
    if not files:
        log("① 혼잡도: input 폴더에 파일 없음 — 건너뜀")
        rec("CROWD", "warn", "collector/input 폴더에 혼잡도 파일이 없어요", "NOFILE")
        return
    path = max(files, key=lambda p: os.path.basename(p))  # 파일 이름의 날짜가 가장 늦은 것
    name = os.path.basename(path)
    if meta.get("crowd", {}).get("file") == name and load("crowd.json"):
        log("① 혼잡도: 바뀐 것 없음 (%s)" % name)
        rec("CROWD", "ok", "바뀐 것 없음 " + name)
        return
    slots, rows = None, []
    for sheet, tab in read_tables(path):
        sd = sheet.strip()
        sheet_day = norm_day(sd) if any(k in sd for k in ("평일", "토", "일요", "휴일")) else None
        r = parse_crowd_table(tab, sheet_day)
        if not r:
            continue
        s2, rs = r
        if slots is None:
            slots = s2
        elif s2 != slots:
            log("① 혼잡도: 시트 %s 의 시간 칸이 달라 건너뜀" % sheet)
            continue
        rows += rs
    if not rows:
        raise RuntimeError("[FORMAT] 혼잡도 파일 형식을 알아보지 못했어요: " + name)
    save("crowd.json", {"file": name, "slots": slots, "rows": rows})
    meta["crowd"] = {"file": name, "rows": len(rows), "v": name}
    log("① 혼잡도: %s → %d줄 (시간칸 %d개)" % (name, len(rows), len(slots)))
    rec("CROWD", "ok", "%s → %d줄" % (name, len(rows)))


# ---------------- ② 월별 승하차 (서울 열린데이터광장) ----------------
NUMW = {"MIDNIGHT": 0, "ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5, "SIX": 6, "SEVEN": 7, "EIGHT": 8,
        "NINE": 9, "TEN": 10, "ELEVEN": 11, "TWELVE": 12, "THIRTEEN": 13, "FOURTEEN": 14, "FIFTEEN": 15,
        "SIXTEEN": 16, "SEVENTEEN": 17, "EIGHTEEN": 18, "NINETEEN": 19, "TWENTY": 20, "TWENTY_ONE": 21,
        "TWENTY_TWO": 22, "TWENTY_THREE": 23}


def month_row(r):
    on, off = [0] * 24, [0] * 24
    for k, v in r.items():
        m = re.match(r"^HR_(\d+)_GET_(ON|OFF)", k)
        if m:
            h, t = int(m.group(1)) % 24, m.group(2)
        else:
            m = re.match(r"^([A-Z_]+?)_(RIDE|ALIGHT)_NUM$", k)
            if not m or m.group(1) not in NUMW:
                continue
            h, t = NUMW[m.group(1)], "ON" if m.group(2) == "RIDE" else "OFF"
        try:
            n = int(float(v or 0))
        except ValueError:
            n = 0
        (on if t == "ON" else off)[h] += n
    line = next((r[k] for k in ("SBWY_ROUT_LN_NM", "LINE_NUM", "SBWY_ROUT_LN") if r.get(k)), "")
    st = next((r[k] for k in ("STTN", "SUB_STA_NM", "STTN_NM") if r.get(k)), "")
    return line, st, on, off


def build_month(meta):
    key = os.environ.get("SEOUL_KEY", "").strip()
    if not key:
        log("② 월별 승하차: SEOUL_KEY 없음 — 건너뜀")
        rec("MONTH", "fail", "GitHub 비밀 변수 SEOUL_KEY 가 없어요", "NOKEY", critical=True)
        return
    now = datetime.datetime.now(KST).date().replace(day=1)
    last_err = None
    for back in (1, 2, 3):
        y, m = now.year, now.month - back
        while m <= 0:
            y, m = y - 1, m + 12
        ym = "%04d%02d" % (y, m)
        if meta.get("month", {}).get("v") == ym and load("month.json"):
            log("② 월별 승하차: 최신 그대로 (%s)" % ym)
            rec("MONTH", "ok", "최신 그대로 " + ym)
            return
        rows, start, total = [], 1, 1
        try:
            while start <= total and start < 8000:
                url = "%s/%s/json/CardSubwayTime/%d/%d/%s/" % (SEOUL_BASE, urllib.parse.quote(key), start, start + 999, ym)
                j = http_json(url)
                b = j.get("CardSubwayTime")
                if not b:
                    raise RuntimeError(json.dumps(j.get("RESULT", j), ensure_ascii=False)[:200])
                total = int(b.get("list_total_count") or 0)
                rows += b.get("row") or []
                start += 1000
        except Exception as e:
            log("② 월별 승하차 %s 실패: %s" % (ym, e))
            last_err = e
            continue
        agg = {}
        for r in rows:
            line, st, on, off = month_row(r)
            line, st = norm_line(line), norm_st(st)
            if not line or not st:
                continue
            a = agg.setdefault(line + "|" + st, [line, st, [0] * 24, [0] * 24])
            for h in range(24):
                a[2][h] += on[h]
                a[3][h] += off[h]
        if not agg:
            continue
        days = (datetime.date(y + (m == 12), m % 12 + 1, 1) - datetime.timedelta(days=1)).day
        save("month.json", {"month": ym, "days": days, "rows": list(agg.values())})
        meta["month"] = {"v": ym, "stations": len(agg)}
        log("② 월별 승하차: %s → %d곳" % (ym, len(agg)))
        rec("MONTH", "ok", "%s → %d곳" % (ym, len(agg)))
        return
    if load("month.json"):   # 새 달 자료가 아직 안 올라온 것 — 예전 자료로 계속
        rec("MONTH", "warn", "새 달 자료를 못 받아 예전 자료 유지: %s" % last_err, classify(last_err) if last_err else "NODATA")
    else:
        rec("MONTH", "fail", "월별 승하차를 하나도 못 받았어요: %s" % last_err, classify(last_err) if last_err else "NODATA", critical=True)


# ---------------- ③ 일별 승하차 (공공데이터포털) ----------------
def psgr_key():
    k = os.environ.get("DATA_GO_KR_KEY", "").strip()
    return k if "%" in k else urllib.parse.quote(k, safe="")


def find_items(j):
    """응답 안에서 item 목록과 totalCount를 찾음 (구조가 조금 달라도 동작)."""
    total = None
    stack = [j]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if "totalCount" in o:
                try:
                    total = int(o["totalCount"])
                except (TypeError, ValueError):
                    pass
            for k, v in o.items():
                if k in ("item", "items", "row") and isinstance(v, list):
                    return v, total
                if k == "item" and isinstance(v, dict):
                    return [v], total
                stack.append(v)
        elif isinstance(o, list):
            stack.extend(o)
    return [], total


def check_header(j):
    s = json.dumps(j, ensure_ascii=False)
    m = re.search(r'"resultCode"\s*:\s*"(\d+)".*?"resultMsg"\s*:\s*"([^"]*)"', s)
    if m and m.group(1) not in ("00", "0", "000"):
        raise RuntimeError("공공데이터포털 오류 %s: %s" % (m.group(1), m.group(2)))


def detect_fields(item):
    keys = list(item.keys())

    def k_of(*pats):
        for p in pats:
            for k in keys:
                if re.search(p, k, re.I):
                    return k
        return None
    f = {
        "st": k_of(r"^stnNm$", r"stn.*nm", r"sta.*nm", r"station.*n"),
        "line": k_of(r"^lineNm$", r"line.*nm", r"ln.*nm"),
        "hr": k_of(r"^pasngHr$", r"hr$", r"hour"),
        "se": None, "on": None, "off": None, "cnt": [],
    }
    for k in keys:
        v = str(item.get(k, ""))
        if v in ("승차", "하차") or re.search(r"(ride|gton|gff|psgr).*se", k, re.I):
            f["se"] = k
    num_keys = [k for k in keys if k not in (f["st"], f["line"], f["hr"], f["se"])
                and not re.search(r"(cd|ymd|no|seq|dt|yr|mm)$", k, re.I)
                and re.fullmatch(r"-?\d+(\.\d+)?", str(item.get(k, "")).strip() or "x")]
    for k in num_keys:
        if re.search(r"(ride|gton|geton|boar|in)", k, re.I) and not f["on"]:
            f["on"] = k
        elif re.search(r"(gff|alght|alight|getoff|out)", k, re.I) and not f["off"]:
            f["off"] = k
    f["cnt"] = [k for k in num_keys if re.search(r"(nope|cnt|num|psgr|nmpr|pcnt)", k, re.I)] or num_keys
    return f


def fetch_day(ymd, sample=False):
    base = os.environ.get("PSGR_URL", "").strip()
    if not base:
        raise RuntimeError("PSGR_URL 이 비어 있어요 (공공데이터포털 요청주소)")
    page, rows, total, size = 1, [], None, 1000
    proxy = urllib.parse.urlparse(base).path.rstrip("/").endswith("/psgr") and "apis.data.go.kr" not in base
    if not proxy:
        base = base.split("?")[0].rstrip("/")
    while True:
        if proxy:   # Cloudflare 중계 서버 경유 (PSGR_URL = https://…workers.dev/psgr?token=…)
            url = "%s%symd=%s&page=%d&rows=%d" % (base, "&" if "?" in base else "?", ymd, page, size)
        else:
            url = "%s?serviceKey=%s&pageNo=%d&numOfRows=%d&dataType=JSON&pasngYmd=%s" % (
                base, psgr_key(), page, size, ymd)
        try:
            j = http_json(url)
        except RuntimeError as e:
            if "HTTP 400" in str(e) and size > 100:   # 한 번에 받는 줄 수 제한일 수 있어 줄여서 다시
                size = 100
                continue
            raise
        check_header(j)
        items, t = find_items(j)
        if total is None:
            total = t
        if sample:
            return j, items
        rows += items
        if not items or (total is not None and len(rows) >= total) or page > 200:
            break
        page += 1
    return rows


def summarize_day(items):
    """item 목록 → {'호선|역': [24시간 승+하차 합계]}"""
    if not items:
        return {}
    f = detect_fields(items[0])
    log("   필드 판별:", json.dumps(f, ensure_ascii=False), "| 첫 줄:", json.dumps(items[0], ensure_ascii=False)[:300])
    if not f["st"] or not f["hr"]:
        raise RuntimeError("필드를 알아보지 못했어요: %s" % list(items[0].keys()))
    out = {}
    for it in items:
        st = norm_st(it.get(f["st"]))
        if not st:
            continue
        line = norm_line(it.get(f["line"])) if f["line"] else "*"
        try:
            h = int(str(it.get(f["hr"])).strip()[:2]) % 24
        except ValueError:
            continue
        if f["on"] or f["off"]:
            n = sum(float(it.get(k) or 0) for k in (f["on"], f["off"]) if k)
        else:
            n = sum(float(it.get(k) or 0) for k in f["cnt"])
        a = out.setdefault((line or "*") + "|" + st, [0] * 24)
        a[h] += n
    return {k: [int(round(x)) for x in v] for k, v in out.items()}


def build_daily(meta):
    pu = os.environ.get("PSGR_URL", "")
    if not pu or (not os.environ.get("DATA_GO_KR_KEY") and "/psgr" not in pu.split("?")[0][-6:]):
        log("③ 일별 승하차: DATA_GO_KR_KEY / PSGR_URL 없음 — 건너뜀")
        rec("DAILY", "fail", "GitHub 비밀 변수 PSGR_URL(또는 DATA_GO_KR_KEY)이 없어요", "NOKEY", critical=True)
        return False
    os.makedirs(DAILY, exist_ok=True)
    today = datetime.datetime.now(KST).date()
    got, tried, fails = 0, 0, 0
    for back in range(1, 8):  # 최근 7일 중 아직 없는 날
        d = today - datetime.timedelta(days=back)
        ymd = d.strftime("%Y%m%d")
        if os.path.exists(os.path.join(DAILY, ymd + ".json")):
            continue
        tried += 1
        try:
            items = fetch_day(ymd)
            s = summarize_day(items)
        except Exception as e:
            fails += 1
            rec("DAILY", "fail", "%s: %s" % (ymd, e), classify(e))
            continue
        if not s:
            log("③ %s 아직 자료 없음" % ymd)
            rec("DAILY", "warn", "%s 아직 자료 없음" % ymd, "NODATA")
            continue
        save("daily/%s.json" % ymd, {"date": ymd, "type": day_type(d), "st": s})
        got += 1
        log("③ %s → %d곳" % (ymd, len(s)))
        rec("DAILY", "ok", "%s → %d곳" % (ymd, len(s)))
    for p in glob.glob(os.path.join(DAILY, "*.json")):  # 오래된 것 정리
        try:
            if (today - datetime.datetime.strptime(os.path.basename(p)[:8], "%Y%m%d").date()).days > KEEP_DAYS:
                os.remove(p)
        except ValueError:
            pass
    if tried == 0:
        rec("DAILY", "ok", "받을 날짜 없음 (이미 모두 받음)")
    if tried and fails == tried:   # 한 날짜도 못 받음 → 빨간 X 로 알림
        RUN["critical"] = True
    return got > 0 or not load("recent.json")


def build_recent(meta):
    files = sorted(glob.glob(os.path.join(DAILY, "*.json")), reverse=True)
    days = []
    for p in files[:USUAL_DAYS]:
        with open(p, encoding="utf-8") as f:
            days.append(json.load(f))
    if not days:
        return
    res = {}
    for dt in ("평일", "토요일", "일요일"):
        same = [d for d in days if d["type"] == dt]
        if not same:
            continue
        latest = same[:RECENT[dt]]
        keys = set()
        for d in same:
            keys.update(d["st"].keys())
        for k in keys:
            def avg(group):
                vals = [d["st"][k] for d in group if k in d["st"]]
                if not vals:
                    return None
                return [int(round(sum(v[h] for v in vals) / len(vals))) for h in range(24)]
            u, r = avg(same), avg(latest)
            if u and r:
                e = res.setdefault(k, {"u": {}, "r": {}})
                e["u"][dt], e["r"][dt] = u, r
    last = days[0]
    out = {"updated": last["date"], "ndays": len(days), "last": last, "st": res}
    save("recent.json", out)
    meta["recent"] = {"v": last["date"], "ndays": len(days)}
    log("④ 최근 보정표: 최신 %s, %d일치, %d곳" % (last["date"], len(days), len(res)))
    rec("RECENT", "ok", "최신 %s, %d일치, %d곳" % (last["date"], len(days), len(res)))


# ---------------- ⑤ 실시간 도시데이터 장소 ↔ 지하철역 연결표 (일주일에 한 번) ----------------
# 서울시 주요 장소(POI001~)마다 그 안에 들어 있는 지하철역 이름을 모아 「역 → 장소」 표를 만듦.
# 앱은 이 표로 역 화면에서 어느 장소의 실시간 인구·승하차를 불러올지 정함.
def walk(o, fn):
    st = [o]
    while st:
        x = st.pop()
        if isinstance(x, list):
            st.extend(x)
        elif isinstance(x, dict):
            fn(x)
            st.extend(x.values())


def build_places(meta):
    key = os.environ.get("SEOUL_KEY", "").strip()
    if not key:
        log("⑤ 장소표: SEOUL_KEY 없음 — 건너뜀")
        rec("PLACES", "fail", "GitHub 비밀 변수 SEOUL_KEY 가 없어요", "NOKEY")
        return
    today = datetime.datetime.now(KST).strftime("%Y%m%d")
    last_err, nerr = None, 0
    old = meta.get("places", {}).get("v", "")
    if old and load("places.json") and (datetime.datetime.strptime(today, "%Y%m%d") - datetime.datetime.strptime(old, "%Y%m%d")).days < 7:
        log("⑤ 장소표: 최근에 만듦 (%s)" % old)
        rec("PLACES", "ok", "최근에 만듦 " + old)
        return
    places, st_map, miss = [], {}, 0
    for i in range(1, 200):
        cd = "POI%03d" % i
        try:
            j = http_json("%s/%s/json/citydata/1/5/%s" % (SEOUL_BASE, urllib.parse.quote(key), cd))
        except Exception as e:
            log("⑤ %s 실패: %s" % (cd, e))
            last_err, nerr = e, nerr + 1
            miss += 1
            if miss >= 15 and i > 120:
                break
            continue
        info = {"nm": None, "subs": set()}

        def visit(o):
            if not info["nm"] and o.get("AREA_NM"):
                info["nm"] = str(o["AREA_NM"])
            for k, v in o.items():
                if re.search(r"SUB_STN_NM$", k) and v:
                    info["subs"].add(norm_st(v))
        walk(j, visit)
        if not info["nm"]:
            miss += 1
            if miss >= 15 and i > 120:
                break
            continue
        miss = 0
        subs = sorted(s for s in info["subs"] if s)
        places.append({"cd": cd, "nm": info["nm"], "st": subs})
        for s in subs:
            st_map.setdefault(s, []).append(info["nm"])
    if not places:
        log("⑤ 장소표: 받은 장소 없음")
        rec("PLACES", "warn" if load("places.json") else "fail", "장소를 하나도 못 받았어요: %s" % last_err, classify(last_err) if last_err else "NODATA")
        return
    # 이름이 '…역'인 장소를 먼저 (그 역 바로 앞의 인구라서 더 정확)
    for s, arr in st_map.items():
        arr.sort(key=lambda nm: (0 if norm_st(nm) == s else 1 if "역" in nm else 2, nm))
    save("places.json", {"v": today, "places": places, "st": st_map})
    meta["places"] = {"v": today, "places": len(places), "stations": len(st_map)}
    log("⑤ 장소표: 장소 %d곳, 역 %d곳 연결" % (len(places), len(st_map)))
    rec("PLACES", "ok", "장소 %d곳, 역 %d곳" % (len(places), len(st_map)))


def sample():
    d = (datetime.datetime.now(KST).date() - datetime.timedelta(days=2)).strftime("%Y%m%d")
    j, items = fetch_day(d, sample=True)
    log("=== 응답 앞부분 (%s) ===" % d)
    log(json.dumps(j, ensure_ascii=False, indent=1)[:2500])
    if items:
        log("=== 필드 판별 ===")
        log(json.dumps(detect_fields(items[0]), ensure_ascii=False))
        log("=== 이 페이지 요약 앞 5곳 ===")
        for k, v in list(summarize_day(items).items())[:5]:
            log(k, v)


STEP_CODE = {"build_crowd": "CROWD", "build_month": "MONTH", "build_places": "PLACES"}


def main():
    if "--sample" in sys.argv:
        return sample()
    os.makedirs(OUT, exist_ok=True)
    meta = load("meta.json", {}) or {}
    for step in (build_crowd, build_month, build_places):
        try:
            step(meta)
        except Exception as e:
            rec(STEP_CODE[step.__name__], "fail", e, classify(e), critical=step is not build_places)
    try:
        if build_daily(meta):
            build_recent(meta)
    except Exception as e:
        rec("RECENT", "fail", e, classify(e), critical=True)
    now = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    bad = [x for x in RUN["items"] if x["status"] == "fail"]
    warn = [x for x in RUN["items"] if x["status"] == "warn"]
    meta["updated"] = now
    meta["errors"] = ["[%s] %s" % (x["code"], x["msg"]) for x in bad][:30]
    meta["warnings"] = ["[%s] %s" % (x["code"], x["msg"]) for x in warn][:30]
    save("meta.json", meta)
    # 실행 기록: 최근 30회 (docs/data/log.json)
    hist = load("log.json", {}) or {}
    runs = hist.get("runs", [])
    runs.insert(0, {"time": now, "ok": not RUN["critical"], "fails": len(bad), "warns": len(warn), "items": RUN["items"]})
    save("log.json", {"runs": runs[:30]})
    log("────────────────────────────")
    for x in RUN["items"]:
        if x["status"] != "ok":
            log("  %-4s %-20s %s" % (x["status"], x["code"] or "", x["msg"][:150]))
    log("완료 %s  실패 %d건 · 주의 %d건 %s" % (now, len(bad), len(warn), "→ 중요한 자료 실패 (빨간 X)" if RUN["critical"] else ""))
    if RUN["critical"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
