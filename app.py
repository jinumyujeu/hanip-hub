# -*- coding: utf-8 -*-
"""
부동산 한입 — 서울 아파트 실거래·내집마련 계산기 : 피클 미니앱 백엔드 (v17)

피클 미니앱 샌드박스에서는 페이지가 `data/*.json` 을 직접 fetch 할 수 없다.
그래서 페이지가 부르는 백엔드가 공개 부동산 데이터(국토부 실거래·K-apt 단지 요약)를
대신 읽어서 돌려준다. 읽는 대상은 공개 실거래 JSON 뿐이며, 개인 계정·파일은 건드리지 않는다.

라우트
  GET /api/load      — app 이 페이지에 넘겨주는 고정 최소 JSON (window.initialData)
  GET /api/trades    — 구/시별 실거래 데이터 (필터·정렬·페이지네이션 + compact1 압축)
  GET /api/apt-index — 지도 탭 단지 요약·검색용 경량 인덱스 (gu / q / limit / offset)
                       v15: q 검색에 초성 일치(ㅈㅅㅇㅅ→잠실엘스)와 관련도 정렬 추가

모든 응답은 192KB(하드 리밋) 이하, 평소 150KB 이내로 맞춘다.
데이터 출처 우선순위 (v17 · 100% 오프라인):
  ① HANIP_HUB_DATA 환경변수(로컬 확인용) → ② 같은 폴더 data/*.json (개발·저장소)
  → ③ 오프라인 데이터 번들 `hanip-offline-data.js` (xz+base64 · 미니앱과 함께 배포).
외부 인터넷 요청(requests)이나 워크스페이스 절대경로는 쓰지 않는다.
"""
import datetime
import json
import os
import re
from pathlib import Path

from flask import Flask, Response, request

app = Flask(__name__)

# ── 제한값 ────────────────────────────────────────────────────────────────
HARD_LIMIT = 192 * 1024          # 백엔드 응답 하드 리밋 (백엔드 규격)
SAFE_LIMIT = 150 * 1024          # 안전 목표 (초과 시 서버가 deals/rows 를 잘라 offset 안내)

# ── 데이터 위치 (공개 실거래 JSON 전용 · 100% 오프라인) ──────────────────
ASOF_DEFAULT = "2026-12-18"
GU_RE = re.compile(r"^(seoul|gyeonggi|incheon)/[a-z0-9][a-z0-9-]{0,40}$")
OFFLINE_BUNDLE_NAME = "hanip-offline-data.js"
OFFLINE_BUNDLE_MARK = 'HANIP_OFFLINE_BUNDLE_V1 = "'

_HERE = Path(__file__).resolve().parent
_OFFLINE_CACHE = {"loaded": False, "data": None}


def _data_roots():
    """로컬 JSON(data/*.json) 후보 디렉터리 — 개발 폴더·저장소 클론용.
    미니앱(스토어·공유 사본)에는 data/*.json 이 실리지 않으므로 비어 있고,
    그때는 같은 폴더의 오프라인 번들(hanip-offline-data.js)을 읽는다."""
    roots = []
    env = os.environ.get("HANIP_HUB_DATA")
    if env:
        roots.append(Path(env))
    roots.append(_HERE / "data")
    return roots


def _load_offline_bundle():
    """미니앱과 함께 배포되는 오프라인 데이터 번들(xz+base64)을 읽어 dict 로 돌려준다.
    인터넷·워크스페이스 없이 동작하는 스토어 사본의 데이터 원본이다."""
    if _OFFLINE_CACHE["loaded"]:
        return _OFFLINE_CACHE["data"]
    _OFFLINE_CACHE["loaded"] = True
    data = None
    try:
        import base64
        import lzma
        candidates = [
            _HERE / OFFLINE_BUNDLE_NAME,
            _HERE / "assets" / OFFLINE_BUNDLE_NAME,
            _HERE / "static" / OFFLINE_BUNDLE_NAME,
        ]
        for p in candidates:
            try:
                if not p.is_file():
                    continue
                txt = p.read_text(encoding="utf-8")
                i = txt.find(OFFLINE_BUNDLE_MARK)
                if i < 0:
                    continue
                b64 = txt[i + len(OFFLINE_BUNDLE_MARK):]
                j = b64.find('"')
                if j >= 0:
                    b64 = b64[:j]
                packed = lzma.decompress(base64.b64decode("".join(b64.split())))
                obj = json.loads(packed.decode("utf-8"))
                if isinstance(obj, dict):
                    data = obj
                    break
            except Exception:
                continue
    except Exception:
        data = None
    _OFFLINE_CACHE["data"] = data
    return data


def _read_json(relpath, max_age_sec=3600):
    """공개 데이터 JSON 읽기 — ① 로컬 data/ (개발·저장소) → ② 오프라인 번들(.js).
    외부 네트워크 요청은 하지 않는다(미니앱 스토어 사본은 인터넷 차단)."""
    relpath = relpath.lstrip("/").replace("\\", "/")
    for root in _data_roots():
        try:
            p = root / relpath
            if p.is_file():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
    bundle = _load_offline_bundle()
    if isinstance(bundle, dict):
        v = bundle.get(relpath)
        if v is not None:
            return v
    return None


# ── 응답 헬퍼 ────────────────────────────────────────────────────────────
def _dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _json_response(obj, status=200):
    return Response(_dumps(obj), status=status, mimetype="application/json; charset=utf-8")


def _int_arg(raw, default=None):
    if raw is None or raw == "":
        return default
    try:
        v = int(str(raw).strip())
    except Exception:
        return default
    return v


def _days_in_month(y, m):
    if m == 12:
        return 31
    return (datetime.date(y, m + 1, 1) - datetime.date(y, m, 1)).days


# ── 날짜·기간 ────────────────────────────────────────────────────────────
def _asof_date(data):
    s = str((data or {}).get("asOf") or ASOF_DEFAULT)
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except Exception:
            pass
    return datetime.date(2026, 12, 18)


def _period_range(pid, asof):
    """index.html tradePeriodInfo 와 같은 규칙. (from_ymd, to_ymd) 또는 None(전체)."""
    pid = str(pid or "ytd").strip().lower()
    if pid in ("", "ytd", "all"):
        return None
    if pid in ("m6", "m3", "m1"):
        months = {"m6": 6, "m3": 3, "m1": 1}[pid]
        y, mo = asof.year, asof.month - months
        while mo <= 0:
            mo += 12
            y -= 1
        d = min(asof.day, _days_in_month(y, mo))
        start = datetime.date(y, mo, d)
        return (start.strftime("%Y%m%d"), asof.strftime("%Y%m%d"))
    m = re.match(r"^(\d{4})-(\d{2})$", pid)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            end = datetime.date(y, mo, _days_in_month(y, mo))
            if end > asof:
                end = asof
            return ("%04d%02d01" % (y, mo), end.strftime("%Y%m%d"))
    return None


# ── /api/load ────────────────────────────────────────────────────────────
@app.get("/api/load")
def load():
    # 매번 같아야 하는 고정 최소 JSON (타임스탬프·랜덤 없음 — 화면 새로고침 유발 방지)
    return _json_response({"ok": True, "mode": "miniapp"})


# ── /api/trades ──────────────────────────────────────────────────────────
def _hh_of(c):
    try:
        return int(c[4]) if (len(c) > 4 and c[4]) else 0
    except Exception:
        return 0


def _encode_compact(meta, gu, mode, window, complexes, page, total, offset):
    """compact1 — deals [ci,area,floor,price,ymd] 를 열 압축으로 줄인다.
    · areas 사전 + 인덱스(ar)   · price = pr*100 + ex(예외)   · ymd = 2026-01-01 기준 일수(yd; 최신순이면 차분 ydend='d')
    """
    areas = []
    aidx = {}
    ar = []
    ci = []
    fl = []
    pr = []
    ex = []
    days = []
    asof = str(meta.get("asOf") or ASOF_DEFAULT)
    try:
        base = datetime.date(int(asof[:4]), 1, 1)
    except Exception:
        base = datetime.date(2026, 1, 1)
    prev = None
    non_inc = True
    for i, x in enumerate(page):
        a = x[1]
        k = aidx.get(a)
        if k is None:
            k = len(areas)
            aidx[a] = k
            areas.append(a)
        ar.append(k)
        ci.append(x[0])
        fl.append(x[2])
        p = x[3]
        q, r = divmod(p, 100)
        pr.append(q)
        if r:
            ex.append([i, r])
        ymd = str(x[4])
        try:
            day = (datetime.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8])) - base).days
        except Exception:
            day = 0
        if prev is not None and day > prev:
            non_inc = False
        prev = day
        days.append(day)
    yenc = "a"
    if non_inc and days:
        yenc = "d"
        yd = [days[0]] + [days[i - 1] - days[i] for i in range(1, len(days))]
    else:
        yd = days
    n = len(page)
    nxt = (offset + n) if (offset + n) < total else None
    return {
        "ok": True,
        "format": "compact1",
        "gu": gu,
        "mode": mode,
        "window": window,
        "meta": meta,
        "complexes": complexes,
        "areas": areas,
        "ci": ci,
        "ar": ar,
        "fl": fl,
        "pr": pr,
        "ex": ex,
        "yd": yd,
        "ydenc": yenc,
        "total": total,
        "offset": offset,
        "count": n,
        "next": nxt,
    }


def _encode_raw(meta, complexes, page, total, offset):
    n = len(page)
    obj = {
        "ok": True,
        "v": meta.get("v", 1),
        "asOf": meta.get("asOf"),
        "group": meta.get("group"),
        "district": meta.get("district"),
        "src": meta.get("src"),
        "complexes": complexes,
        "deals": page,
        "total": total,
        "offset": offset,
        "count": n,
        "next": (offset + n) if (offset + n) < total else None,
    }
    return obj


def _fit_response(build_fn, page, limit_offset, limit):
    """SAFE_LIMIT(150KB) 안에 들어가게 page 를 이분 탐색으로 잘라 응답 bytes 를 만든다."""
    body = _dumps(build_fn(page))
    if len(body) <= SAFE_LIMIT:
        return body, len(page)
    lo, hi = 0, len(page) - 1
    best_body = _dumps(build_fn([]))
    best_n = 0
    if len(best_body) > SAFE_LIMIT:
        # 복합체 목록만으로 150KB 를 넘는 경우는 현재 데이터에 없음 — 빈 page 그대로 반환
        return best_body, 0
    while lo <= hi:
        mid = (lo + hi) // 2
        b = _dumps(build_fn(page[:mid]))
        if len(b) <= SAFE_LIMIT:
            best_body = b
            best_n = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return best_body, best_n


@app.get("/api/trades")
def trades():
    gu = (request.args.get("gu") or "").strip().strip("/")
    if not gu or not GU_RE.match(gu):
        return _json_response({"ok": False, "error": "bad_gu"}, 400)
    mode = (request.args.get("mode") or "deals").strip().lower()
    if mode not in ("deals", "complexes"):
        mode = "deals"
    window = (request.args.get("window") or "full").strip().lower()
    if window not in ("full", "r3"):
        window = "full"
    size = (request.args.get("size") or ("500" if mode == "complexes" else "all")).strip().lower()
    if size not in ("all", "500", "1000"):
        size = "all"
    area = (request.args.get("area") or request.args.get("band") or "all").strip().lower()
    if area not in ("all", "59", "84"):
        area = "all"
    price = (request.args.get("price") or "all").strip().lower()
    if price not in ("all", "under9", "mid", "over20"):
        price = "all"
    sort = (request.args.get("sort") or "recent").strip().lower()
    if sort not in ("recent", "priceasc", "pricedesc"):
        sort = "recent"
    compact = str(request.args.get("compact") or "1").strip().lower() not in ("0", "false", "no")
    offset = _int_arg(request.args.get("offset"), 0) or 0
    if offset < 0:
        offset = 0
    limit = _int_arg(request.args.get("limit"), None)
    if limit is not None and limit < 0:
        limit = None

    relpath = "trades/" + gu + ("-r3.json" if window == "r3" else ".json")
    data = _read_json(relpath)
    if not isinstance(data, dict) or "complexes" not in data or "deals" not in data:
        return _json_response({"ok": False, "error": "not_found"}, 404)

    cs = data.get("complexes") or []
    ds = data.get("deals") or []
    asof = _asof_date(data)
    period = _period_range(request.args.get("period"), asof)

    # 1) 단지(complexes) 필터 — 세대수
    keep = []
    for i, c in enumerate(cs):
        hh = _hh_of(c)
        if size == "500" and hh < 500:
            continue
        if size == "1000" and hh < 1000:
            continue
        keep.append(i)
    remap = {old: new for new, old in enumerate(keep)}
    kcs = [cs[i] for i in keep]

    # 2) 거래(deals) 필터 — 기간·평형·가격대
    rows = []
    p_from = period[0] if period else None
    p_to = period[1] if period else None
    for x in ds:
        ci0 = x[0]
        ni = remap.get(ci0)
        if ni is None:
            continue
        a = x[1]
        pr = x[3]
        ymd = str(x[4])
        if p_from and not (p_from <= ymd <= p_to):
            continue
        if area == "59" and not (55 <= a <= 62):
            continue
        if area == "84" and not (80 <= a <= 88):
            continue
        if price == "under9" and not (pr <= 90000):
            continue
        if price == "mid" and not (90000 < pr <= 200000):
            continue
        if price == "over20" and not (pr > 200000):
            continue
        rows.append([ni, a, x[2], pr, ymd])

    # 3) 정렬 (recent 는 원본 순서 = 최신 계약순 유지)
    if sort == "priceasc":
        rows.sort(key=lambda r: (r[3], r[4]))
    elif sort == "pricedesc":
        rows.sort(key=lambda r: (-r[3], r[4]))

    total = len(rows)
    page = rows[offset:offset + limit] if limit is not None else rows[offset:]
    meta = {
        "v": data.get("v", 1),
        "asOf": data.get("asOf"),
        "group": data.get("group"),
        "district": data.get("district"),
        "src": data.get("src"),
    }

    if compact:
        def build(pg):
            return _encode_compact(meta, gu, mode, window, kcs, pg, total, offset)
    else:
        def build(pg):
            return _encode_raw(meta, kcs, pg, total, offset)

    # 4) 150KB 안전 가드 — 넘치면 deals 를 잘라 next/offset 로 이어 받게 한다
    body, used = _fit_response(build, page, offset, limit)
    if used < len(page):
        # next 는 잘린 페이지 기준으로 다시 계산
        obj = build(page[:used])
        body = _dumps(obj)

    if len(body) > HARD_LIMIT:  # pragma: no cover — 위 가드로 도달하지 않음
        return _json_response({"ok": False, "error": "too_large"}, 500)
    return Response(body, status=200, mimetype="application/json; charset=utf-8")


# ── /api/apt-index ───────────────────────────────────────────────────────
def _norm(s):
    return re.sub(r"\s+", "", str(s or "").lower())


def _cho(s):
    """한글 음절을 초성으로 바꾼 검색 보조 문자열 (v15: ㅈㅅㅇㅅ → 잠실엘스). 길이 보존."""
    table = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
    out = []
    for ch in str(s or ""):
        c = ord(ch)
        if 0xAC00 <= c <= 0xD7A3:
            out.append(table[(c - 0xAC00) // 588])
        else:
            out.append(ch)
    return "".join(out)


_CHO_ONLY = re.compile(r"^[\u3131-\u314e]+$")


def _apt_rank(r, districts, tokens):
    """v15 검색 관련도: 단지명 정확(100)·앞부분(82)·부분(62) + 초성 일치 → 동·구·도로(48) → 세대수 → 최근 계약일."""
    names = []
    for x in (r[1] if len(r) > 1 else "", r[2] if len(r) > 2 else "", r[23] if len(r) > 23 else ""):
        nx = _norm(x)
        if nx and nx not in names:
            names.append(nx)
    chos = [_cho(n) for n in names]
    gi = r[0] if r else 0
    d = districts[gi] if (isinstance(gi, int) and 0 <= gi < len(districts)) else ["", "", ""]
    area = _norm(" ".join([str(r[3] or ""), str(r[4] or ""), str(d[1] or ""), str(d[2] or "")]))
    area_cho = _cho(area)
    total = 0
    for w in tokens:
        best = 0
        for n in names:
            if w == n:
                best = max(best, 100)
            elif n.startswith(w):
                best = max(best, 82)
            elif w in n:
                best = max(best, 62)
        for c in chos:
            if w == c:
                best = max(best, 100)
            elif c.startswith(w):
                best = max(best, 82)
            elif len(w) >= 2 and w in c:
                best = max(best, 62)
        if not best and (w in area or w in area_cho):
            best = 48
        total += best
    if total >= 100:
        total += 200
    return (total, r[5] or 0 if len(r) > 5 else 0, str(r[22] or "") if len(r) > 22 else "")


@app.get("/api/apt-index")
def apt_index():
    idx = _read_json("apt_index.json")
    if not isinstance(idx, dict) or "rows" not in idx:
        return _json_response({"ok": False, "error": "not_found"}, 404)
    districts = idx.get("districts") or []
    rows = idx.get("rows") or []
    dindex = {}
    for i, d in enumerate(districts):
        if d:
            dindex[d[0]] = i

    gu = (request.args.get("gu") or "").strip().strip("/")
    q = (request.args.get("q") or "").strip()
    if gu and not GU_RE.match(gu):
        return _json_response({"ok": False, "error": "bad_gu"}, 400)

    out = rows
    if gu:
        di = dindex.get(gu)
        if di is None:
            out = []
        else:
            out = [r for r in out if r and r[0] == di]
    if q:
        tokens = [t for t in (_norm(w) for w in q.split()) if t]
        if tokens:
            def hay(r):
                gi = r[0]
                d = districts[gi] if 0 <= gi < len(districts) else ["", "", ""]
                return _norm(" ".join([str(r[1] or ""), str(r[2] or ""), str(r[23] or ""),
                                       str(r[3] or ""), str(r[4] or ""), str(d[1] or ""), str(d[2] or "")]))

            def _all_hit(ts, mode):
                res = []
                for r in out:
                    h = hay(r)
                    hc = _cho(h)
                    if mode == "all":
                        if all((t in h or t in hc) for t in ts):
                            res.append(r)
                    else:
                        if any((t in h or t in hc) for t in ts):
                            res.append(r)
                return res

            hit = _all_hit(tokens, "all")
            if not hit:
                # '아파트'·끝 '차' 등을 뗀 토큰으로 한 번 더 관대하게
                alt = [t.replace("아파트", "").replace("단지", "") for t in tokens]
                alt = [t[:-1] if (len(t) > 1 and t.endswith("차")) else t for t in alt]
                alt = [t for t in alt if t]
                if alt:
                    hit = _all_hit(alt, "any")
            if hit:
                # v15: 관련도 순 정렬 — limit 로 잘려도 가장 맞는 단지가 먼저 오도록
                hit.sort(key=lambda r: _apt_rank(r, districts, tokens), reverse=True)
            out = hit

    if not q:
        # gu 요약은 최근 계약순 → 세대수 많은 순 (없으면 원본 순서 유지)
        if gu:
            out = sorted(out, key=lambda r: (str(r[22] or ""), r[5] or 0), reverse=True)

    total = len(out)
    offset = _int_arg(request.args.get("offset"), 0) or 0
    if offset < 0:
        offset = 0
    default_limit = 0 if (gu and not q) else 40
    raw_limit = _int_arg(request.args.get("limit"), None)
    limit = raw_limit if raw_limit is not None else default_limit
    if limit is not None and limit < 0:
        limit = None
    page = out[offset:offset + limit] if limit else out[offset:]

    def build(pg):
        n = len(pg)
        return {
            "ok": True,
            "asOf": idx.get("asOf"),
            "updatedLabel": idx.get("updatedLabel"),
            "districts": districts,
            "rows": pg,
            "total": total,
            "offset": offset,
            "count": n,
            "next": (offset + n) if (offset + n) < total else None,
        }

    body, used = _fit_response(build, page, offset, limit)
    if used < len(page):
        body = _dumps(build(page[:used]))
    if len(body) > HARD_LIMIT:  # pragma: no cover
        return _json_response({"ok": False, "error": "too_large"}, 500)
    return Response(body, status=200, mimetype="application/json; charset=utf-8")


if __name__ == "__main__":  # 로컬 확인용
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5055")), debug=False)
