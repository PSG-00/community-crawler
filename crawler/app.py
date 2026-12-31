import os
import sqlite3
import time
import html
import re
import json
import hashlib
import threading
import urllib.request
import urllib.parse
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Optional
from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from database import get_db, init_db
from analyzer import TopicAnalyzer
from notifier import validate_webhook_url, send_test_webhook

try:
    init_db()
except Exception as _db_err:
    print(f"⚠️ DB 스키마 초기화 건너뜀: {_db_err}")

app = FastAPI(title="DC Inside Community 90-Day Archive Search")
templates = Jinja2Templates(directory="templates")

UA_PC = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
UA_M = 'Mozilla/5.0 (Linux; Android 13; SM-G981B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
ADMIN_TOKEN = hashlib.sha256(f"rescene_admin_{ADMIN_PASSWORD}".encode()).hexdigest() if ADMIN_PASSWORD else ""


def verify_admin(request: Request) -> bool:
    if not ADMIN_PASSWORD or not ADMIN_TOKEN:
        return False
    cookie_token = request.cookies.get("admin_auth", "")
    header_pw = request.headers.get("X-Admin-Password", "")
    return cookie_token == ADMIN_TOKEN or header_pw == ADMIN_PASSWORD


BOT_UA_RE = re.compile(
    r"(bot|crawl|spider|slurp|uptime|headless|python-urllib|python-requests|curl/|wget/|"
    r"scan|probe|zgrab|zmap|compatible;|infrawatch|criminalip|palo alto|censys|shodan|"
    r"nuclei|masscan|http_get|go-http-client|okhttp|aiohttp|scrapy)",
    re.I
)
SPOOF_BOT_UA_RE = re.compile(r"(Android [1-4]\.|iPhone OS 13_2_3)", re.I)
_IP_COUNTRY_CACHE = {}


def resolve_ip_countries_batch(ips: list) -> dict:
    """ip-api.com batch를 이용해 미확인 IP의 국가 코드를 일괄 조회 (메모리 캐시 포함)"""
    missing = [ip for ip in dict.fromkeys(ips) if ip and ip not in _IP_COUNTRY_CACHE and ip != "unknown" and not ip.startswith(("127.", "10.", "192.168."))]
    if missing:
        try:
            payload = json.dumps([{"query": ip, "fields": "query,countryCode"} for ip in missing[:80]]).encode("utf-8")
            req = urllib.request.Request(
                "http://ip-api.com/batch",
                data=payload,
                headers={"Content-Type": "application/json", "User-Agent": UA_PC},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                items = json.loads(resp.read().decode("utf-8"))
                for it in items:
                    q_ip = it.get("query")
                    cc = (it.get("countryCode") or "").upper()
                    if q_ip and cc:
                        _IP_COUNTRY_CACHE[q_ip] = cc
        except Exception:
            pass
    return {ip: _IP_COUNTRY_CACHE.get(ip, "") for ip in ips}


def _extract_client_ip(request: Request) -> tuple[str, str]:
    """프록시/Cloudflare 헤더를 고려해 클라이언트 IP와 국가코드 추출"""
    ip = (
        request.headers.get("cf-connecting-ip")
        or (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        or request.headers.get("x-real-ip")
        or (request.client.host if request.client else "unknown")
    ).strip()[:64]
    cf_country = (request.headers.get("cf-ipcountry") or "").strip().upper()
    if cf_country in ("", "XX", "T1"):
        cf_country = _IP_COUNTRY_CACHE.get(ip, "")
    else:
        _IP_COUNTRY_CACHE[ip] = cf_country
    return ip, cf_country


def record_admin_access(request: Request, event_type: str, is_authed: bool):
    """관리자 페이지 열람 및 로그인 시도(성공/실패) IP·기기 로그 기록"""
    try:
        ip, cf_country = _extract_client_ip(request)
        ua = (request.headers.get("user-agent") or "").strip()[:400]
        path = str(request.url.path)[:120]
        now_naive = datetime.now(KST).replace(tzinfo=None)
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO admin_access_logs (ip_address, country_code, user_agent, path, event_type, is_authed, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                """, (ip, cf_country, ua, path, event_type, is_authed, now_naive))
            conn.commit()
    except Exception:
        pass


def record_site_metric(request: Request, is_page_view: bool = False, is_search: bool = False, is_content_view: bool = False):
    """일반 사용자 접속·검색·본문 열람 시 일별 조회수 및 접속 IP/국가 통계 기록"""
    try:
        ua = (request.headers.get("user-agent") or "").strip()
        if not ua or BOT_UA_RE.search(ua):
            return
        if is_page_view and not is_search and not is_content_view and SPOOF_BOT_UA_RE.search(ua):
            return

        ip, cf_country = _extract_client_ip(request)

        now_kst = datetime.now(KST)
        today_kst = now_kst.date()
        now_naive = now_kst.replace(tzinfo=None)

        pv_inc = 1 if is_page_view else 0
        sv_inc = 1 if is_search else 0
        cv_inc = 1 if is_content_view else 0
        if pv_inc == 0 and sv_inc == 0 and cv_inc == 0:
            return

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO site_daily_visitors
                        (stat_date, visitor_hash, ip_address, user_agent, country, hit_count, search_count, content_count, created_at, last_seen_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (stat_date, visitor_hash) DO UPDATE SET
                        hit_count = site_daily_visitors.hit_count + EXCLUDED.hit_count,
                        search_count = site_daily_visitors.search_count + EXCLUDED.search_count,
                        content_count = site_daily_visitors.content_count + EXCLUDED.content_count,
                        last_seen_at = EXCLUDED.last_seen_at,
                        country = COALESCE(NULLIF(EXCLUDED.country, ''), site_daily_visitors.country),
                        user_agent = COALESCE(NULLIF(EXCLUDED.user_agent, ''), site_daily_visitors.user_agent)
                    RETURNING (xmax = 0)
                """, (today_kst, ip, ip, ua[:300], cf_country[:16], pv_inc, sv_inc, cv_inc, now_naive, now_naive))
                row = cur.fetchone()
                uv_inc = 1 if (row and row[0]) else 0

                cur.execute("""
                    INSERT INTO site_daily_stats (stat_date, page_views, unique_visitors, search_views, content_views, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (stat_date) DO UPDATE SET
                        page_views = site_daily_stats.page_views + EXCLUDED.page_views,
                        unique_visitors = site_daily_stats.unique_visitors + EXCLUDED.unique_visitors,
                        search_views = site_daily_stats.search_views + EXCLUDED.search_views,
                        content_views = site_daily_stats.content_views + EXCLUDED.content_views,
                        updated_at = EXCLUDED.updated_at
                """, (today_kst, pv_inc, uv_inc, sv_inc, cv_inc, now_naive))
            conn.commit()
    except Exception:
        pass


def check_dc_post_deleted(gallery_id: str, post_id: int, timeout: int = 4) -> Optional[bool]:
    """
    디시인사이드 원본 게시글이 현재 삭제되었는지 실시간 확인:
    - True: 디시인사이드에서 삭제됨 (404 / 410 / 에러 리다이렉트 / 삭제 안내 문구)
    - False: 디시인사이드에 정상 존재함
    - None: 일시적 네트워크 타임아웃 또는 판단 불가 (오탐 방지)
    """
    url = f"https://gall.dcinside.com/mgallery/board/view/?id={gallery_id}&no={post_id}"
    req = urllib.request.Request(url, headers={
        'User-Agent': UA_PC,
        'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7'
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl() or ""
            if "error" in final_url or "/board/lists" in final_url:
                return True
            chunk = resp.read(16384).decode("utf-8", "ignore")
            if (
                "해당 글은 삭제되었습니다" in chunk
                or "존재하지 않는 게시물입니다" in chunk
                or "삭제된 게시물입니다" in chunk
                or " 정상적인 접근이 아닙니다" in chunk
                or "derror/deleted" in chunk
            ):
                return True
            return False
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return True
        return None
    except Exception:
        return None


def fetch_dc_post_content_live(gallery_id: str, post_id: int, timeout: int = 5) -> str:
    """DB에 본문이 아직 비어있는 과거 백필 글 열람 시 모바일 페이지에서 실시간 본문 보충"""
    url = f"https://m.dcinside.com/board/{gallery_id}/{post_id}"
    req = urllib.request.Request(url, headers={
        'User-Agent': UA_M,
        'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7'
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            h = resp.read().decode("utf-8", "ignore")
        body_m = re.search(
            r'<div class="thum-txtin"[^>]*>(.*?)(?:<div class="reco-search"|<div class="comment|<div class="gallview-btn|<div class="user-info|$)',
            h, re.DOTALL
        )
        if not body_m:
            body_m = re.search(r'<div class="writing_view_box"[^>]*>(.*?)</div>', h, re.DOTALL)
        if not body_m:
            return ""
        raw_html = body_m.group(1)
        clean = re.sub(r'<script.*?</script>', '', raw_html, flags=re.DOTALL)
        clean = re.sub(r'<style.*?</style>', '', clean, flags=re.DOTALL)
        clean = re.sub(r'<br\s*/?>', '\n', clean, flags=re.IGNORECASE)
        clean = re.sub(r'</?(p|div)[^>]*>', '\n', clean, flags=re.IGNORECASE)
        text = html.unescape(re.sub(r'<[^>]+>', ' ', clean))
        text = re.sub(r'[ \t]+', ' ', text)
        text = re.sub(r'\n\s*\n+', '\n\n', text)
        return text.strip()
    except Exception:
        return ""


def build_dot_tolerant_regex(term: str) -> str:
    """글자 사이에 점/기호를 넣어 우회한 단어(예: 우.리.은.행, 서.수)까지 매칭하는 정규식"""
    chars = [re.escape(ch) for ch in term.strip() if ch.strip()]
    if len(chars) <= 1:
        return re.escape(term.strip())
    return r"[.,/·•_~\-\s]{0,2}".join(chars)

def highlight_keywords_in_text(text: str, keywords: list) -> str:
    """텍스트 내 모든 키워드에 <mark> 하이라이팅 적용 (줄바꿈 보존, 점 우회 표기 포함)"""
    if not text:
        return ""
    escaped = html.escape(text)
    valid_kws = [k.strip() for k in keywords if k and len(k.strip()) >= 2]
    for kw in valid_kws:
        pattern = re.compile(build_dot_tolerant_regex(html.escape(kw)), re.IGNORECASE)
        escaped = pattern.sub(r'<mark class="bg-amber-300 text-black px-1 rounded font-bold">\g<0></mark>', escaped)
    # 줄바꿈 태그 변환
    return escaped.replace("\n", "<br>")

def generate_snippet(text: str, keywords: list) -> str:
    """검색어 주변 150자 내외 발췌 스니펫 추출"""
    if not text:
        return ""
    # 연속 줄바꿈 제거 후 단일 라인으로 스니펫 생성
    single_line = re.sub(r'\s+', ' ', text).strip()
    escaped_text = html.escape(single_line)
    valid_kws = [k.strip() for k in keywords if k and len(k.strip()) >= 2]

    if not valid_kws:
        return escaped_text[:160] + ("..." if len(escaped_text) > 160 else "")

    first_pos = len(escaped_text)
    for kw in valid_kws:
        m = re.search(build_dot_tolerant_regex(html.escape(kw)), escaped_text, re.IGNORECASE)
        if m and m.start() < first_pos:
            first_pos = m.start()

    if first_pos != len(escaped_text):
        start = max(0, first_pos - 40)
        end = min(len(escaped_text), first_pos + 120)
        snippet = ("..." if start > 0 else "") + escaped_text[start:end] + ("..." if end < len(escaped_text) else "")
    else:
        snippet = escaped_text[:160] + ("..." if len(escaped_text) > 160 else "")

    for kw in valid_kws:
        pattern = re.compile(build_dot_tolerant_regex(html.escape(kw)), re.IGNORECASE)
        snippet = pattern.sub(r'<mark class="bg-amber-300 text-black px-1 rounded font-bold">\g<0></mark>', snippet)

    return snippet

def parse_search_terms(query_str: str, exact: bool = False):
    """
    검색어 문자열을 분석하여 (terms, operator) 반환
    예:
      exact=True         -> ([원문 그대로], 'AND') (띄어쓰기·쉼표·따옴표 미분리)
      '우리은행 OR 카드' -> (['우리은행', '카드'], 'OR')
      '우리은행, 카드'   -> (['우리은행', '카드'], 'OR')
      '우리은행 카드'    -> (['우리은행', '카드'], 'AND')
      '"우리은행 카드"'   -> (['우리은행 카드'], 'AND')
    """
    q = (query_str or "").strip()
    if not q:
        return [], "AND"
    if exact:
        return [q], "AND"
    if re.search(r"\s+OR\s+|,", q, flags=re.IGNORECASE):
        tokens = re.split(r"\s+OR\s+|,", q, flags=re.IGNORECASE)
        op = "OR"
        terms = [t.strip().strip('"\'') for t in tokens if t.strip()]
    else:
        op = "AND"
        raw_tokens = re.findall(r'"([^"]+)"|(\S+)', q)
        terms = []
        for t1, t2 in raw_tokens:
            val = (t1 or t2).strip(', \t')
            if val:
                terms.append(val)
    return terms, op


_SEARCH_COUNT_CACHE = {}
_DB_TOTAL_CACHE = {"ts": 0.0, "val": 0}
_TOPICS_CACHE = {}

def build_search_filter(terms: list, op: str, target: str, dot_tolerant: bool = False):
    """
    다중 키워드 조건절 및 바인딩 파라미터 생성 (pg_bigm GIN 인덱스 완벽 호환, 시간대 검색 시 점 우회 단어 포함)
    """
    sub_clauses = []
    params = []

    for term in terms:
        pattern = f"%{term}%"
        if target == "title":
            if dot_tolerant:
                sub_clauses.append("(title ILIKE %s OR regexp_replace(title, '[.,/·•_~-]', '', 'g') ILIKE %s)")
                params.extend([pattern, pattern])
            else:
                sub_clauses.append("title ILIKE %s")
                params.append(pattern)
        elif target == "content":
            if dot_tolerant:
                sub_clauses.append("(content ILIKE %s OR regexp_replace(content, '[.,/·•_~-]', '', 'g') ILIKE %s)")
                params.extend([pattern, pattern])
            else:
                sub_clauses.append("content ILIKE %s")
                params.append(pattern)
        elif target == "nickname":
            sub_clauses.append("nickname ILIKE %s")
            params.append(pattern)
        elif target == "code":
            sub_clauses.append("author_code ILIKE %s")
            params.append(pattern)
        else: # all: 제목 또는 본문
            if dot_tolerant:
                sub_clauses.append(
                    "(title ILIKE %s OR content ILIKE %s "
                    "OR regexp_replace(title, '[.,/·•_~-]', '', 'g') ILIKE %s "
                    "OR regexp_replace(content, '[.,/·•_~-]', '', 'g') ILIKE %s)"
                )
                params.extend([pattern, pattern, pattern, pattern])
            else:
                sub_clauses.append("(title ILIKE %s OR content ILIKE %s)")
                params.extend([pattern, pattern])

    if not sub_clauses:
        return "", []

    if len(sub_clauses) == 1:
        return sub_clauses[0], params

    combined = f"({f' {op} '.join(sub_clauses)})"
    return combined, params

def execute_search(
    q: Optional[str] = None,
    target: str = "all",
    sub_q: Optional[str] = None,
    sub_target: str = "all",
    period: str = "all",
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    page: int = 1,
    page_size: int = 30,
    exact: bool = False,
    cursor_id: Optional[int] = None
):
    keyword = (q or "").strip()
    sub_keyword = (sub_q or "").strip()
    results = []
    error_msg = None
    elapsed_ms = 0.0
    total_count = 0
    offset = (page - 1) * page_size

    # 1. 다중 키워드 파싱
    terms, op = parse_search_terms(keyword, exact=exact) if keyword else ([], "AND")
    sub_terms, sub_op = parse_search_terms(sub_keyword, exact=exact) if sub_keyword else ([], "AND")

    valid_terms = [t for t in terms if len(t) >= 2]
    valid_sub_terms = [t for t in sub_terms if len(t) >= 2]

    if keyword and not valid_terms:
        error_msg = "기본 검색어는 최소 2글자 이상 입력해야 합니다."
    elif sub_keyword and not valid_sub_terms:
        error_msg = "결과 내 검색어는 최소 2글자 이상 입력해야 합니다."
    elif valid_terms or valid_sub_terms or period != "all":
        start_time = time.perf_counter()
        # 일반 공개 검색에서는 삭제 처리된 게시글(is_deleted = TRUE)을 원천 제외
        where_clauses = ["is_deleted = FALSE"]
        params = []

        # 시간대 지정 검색(분 단위 범위)이나 오늘(1d) 검색은 스캔 행 수가 적으므로 점 우회 표기(우.리.은.행 등)도 함께 매칭
        is_time_scoped = (
            period == "1d"
            or (period == "custom" and bool(start_date or end_date))
        )

        # 1. 1차 기본 검색 조건 (다중 키워드 지원)
        if valid_terms:
            cond, p = build_search_filter(valid_terms, op, target, dot_tolerant=is_time_scoped)
            if cond:
                where_clauses.append(cond)
                params.extend(p)

        # 2. 2차 결과 내 재검색 조건 (AND 연산 결합)
        if valid_sub_terms:
            sub_cond, sub_p = build_search_filter(valid_sub_terms, sub_op, sub_target, dot_tolerant=is_time_scoped)
            if sub_cond:
                where_clauses.append(sub_cond)
                params.extend(sub_p)

        # 3. 날짜 및 시간대 필터링 조건
        if period == "1d":
            where_clauses.append("created_at >= NOW() - INTERVAL '1 day'")
        elif period == "7d":
            where_clauses.append("created_at >= NOW() - INTERVAL '7 days'")
        elif period == "30d":
            where_clauses.append("created_at >= NOW() - INTERVAL '30 days'")
        elif period == "90d":
            where_clauses.append("created_at >= NOW() - INTERVAL '90 days'")
        elif period == "custom":
            if start_date:
                s_clean = start_date.strip().replace("T", " ")
                where_clauses.append("created_at >= %s::timestamp")
                params.append(s_clean)
            if end_date:
                e_clean = end_date.strip().replace("T", " ")
                if ":" in e_clean:
                    where_clauses.append("created_at <= (%s::timestamp + INTERVAL '59 seconds')")
                    params.append(e_clean)
                else:
                    where_clauses.append("created_at < (%s::date + INTERVAL '1 day')")
                    params.append(e_clean)

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        has_next = False
        next_cursor = None
        with get_db() as conn:
            with conn.cursor() as cur:
                # 커서 기반(cursor_id) 조회 시 OFFSET 없이 post_id < cursor_id 조건으로 일정한 속도 유지
                if cursor_id is not None and cursor_id > 0:
                    fetch_where_sql = f"{where_sql} AND post_id < %s" if where_sql else "WHERE post_id < %s"
                    query = f"""
                        SELECT post_id, gallery_id, title, nickname, author_code, created_at
                        FROM dc_posts
                        {fetch_where_sql}
                        ORDER BY post_id DESC
                        LIMIT %s
                    """
                    cur.execute(query, params + [cursor_id, page_size + 1])
                else:
                    query = f"""
                        SELECT post_id, gallery_id, title, nickname, author_code, created_at
                        FROM dc_posts
                        {where_sql}
                        ORDER BY post_id DESC
                        LIMIT %s OFFSET %s
                    """
                    cur.execute(query, params + [page_size + 1, offset])

                fetched = cur.fetchall()
                has_next = len(fetched) > page_size
                rows = fetched[:page_size]
                if has_next and rows:
                    next_cursor = rows[-1][0]

                if page == 1 and cursor_id is None:
                    if not has_next:
                        total_count = len(rows)
                    else:
                        cache_key = (where_sql, tuple(params))
                        now_ts = time.time()
                        cached = _SEARCH_COUNT_CACHE.get(cache_key)
                        if cached and (now_ts - cached[0]) < 60:
                            total_count = cached[1]
                        else:
                            cur.execute(f"SELECT COUNT(*) FROM dc_posts {where_sql}", params)
                            total_count = cur.fetchone()[0]
                            if len(_SEARCH_COUNT_CACHE) > 500:
                                _SEARCH_COUNT_CACHE.clear()
                            _SEARCH_COUNT_CACHE[cache_key] = (now_ts, total_count)

        elapsed_ms = round((time.perf_counter() - start_time) * 1000, 2)

        # 하이라이트할 모든 유효 단어 수집
        highlight_list = []
        if target in ("all", "title", "content"):
            highlight_list.extend(valid_terms)
        if sub_target in ("all", "title", "content"):
            highlight_list.extend(valid_sub_terms)

        for r in rows:
            p_id, gall, title, nick, code, dt = r
            results.append({
                "post_id": p_id,
                "url": f"https://gall.dcinside.com/mgallery/board/view/?id={gall}&no={p_id}",
                "title": highlight_keywords_in_text(title, highlight_list),
                "nickname": highlight_keywords_in_text(nick, valid_terms if target == "nickname" else []),
                "author_code": code,
                "created_at": dt.strftime("%Y-%m-%d %H:%M")
            })

        return {
            "results": results,
            "total_count": total_count,
            "elapsed_ms": elapsed_ms,
            "error_msg": error_msg,
            "page": page,
            "has_next": has_next,
            "next_cursor": next_cursor
        }

    return {
        "results": results,
        "total_count": total_count,
        "elapsed_ms": elapsed_ms,
        "error_msg": error_msg,
        "page": page,
        "has_next": False,
        "next_cursor": None
    }

KST = timezone(timedelta(hours=9))

def get_recent_topics(limit: int = 16):
    """실시간 토픽 타임라인 이벤트 조회"""
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT event_id, gallery_id, window_start, window_end,
                           topic_title, topic_summary, mood_tag, keywords,
                           post_count, sample_post_ids, created_at
                    FROM gallery_events
                    WHERE post_count >= 5
                    ORDER BY window_end DESC, window_start DESC
                    LIMIT %s
                """, (limit,))
                rows = cur.fetchall()

        topics = []
        now_kst = datetime.now(KST).replace(tzinfo=None)
        now_date = now_kst.date()
        for r in rows:
            kws = r[7]
            if isinstance(kws, str):
                try:
                    kws = json.loads(kws)
                except Exception:
                    kws = []
            
            w_start = r[2]
            w_end = r[3]
            is_ongoing = (now_kst - w_end).total_seconds() <= 15 * 60
            end_label = "진행 중" if is_ongoing else w_end.strftime('%H:%M')
            if w_start.date() == now_date:
                time_display = f"오늘 {w_start.strftime('%H:%M')} ~ {end_label}"
            else:
                time_display = f"{w_start.strftime('%m/%d %H:%M')} ~ {end_label}"

            # 주요 키워드 리스트
            keyword_list = [k["word"] if isinstance(k, dict) else str(k) for k in kws]

            # 토픽 시간대 검색용 시작/종료 시각 (앞뒤 5분 여유 포함, datetime-local 포맷)
            search_start = (w_start - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
            search_end_dt = now_kst if is_ongoing else w_end
            search_end = (search_end_dt + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")

            topics.append({
                "event_id": r[0],
                "gallery_id": r[1],
                "window_start": str(r[2]),
                "window_end": str(r[3]),
                "is_ongoing": is_ongoing,
                "search_start": search_start,
                "search_end": search_end,
                "time_display": time_display,
                "title": r[4],
                "summary": r[5],
                "mood": r[6] or "",
                "keywords": kws,
                "keyword_list": keyword_list,
                "post_count": r[8],
                "sample_post_ids": r[9] or []
            })
        return topics
    except Exception as e:
        return []

@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    q: Optional[str] = Query(None),
    target: str = Query("all"),
    sub_q: Optional[str] = Query(None),
    sub_target: str = Query("all"),
    period: str = Query("all"),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    tab: str = Query("search"),
    exact: Optional[str] = Query(None)
):
    is_exact = str(exact or "").lower() in ("1", "true", "on", "yes")
    search_data = execute_search(
        q=q, target=target, sub_q=sub_q, sub_target=sub_target,
        period=period, start_date=start_date, end_date=end_date, page=1, exact=is_exact
    )
    record_site_metric(
        request,
        is_page_view=True,
        is_search=bool((q or "").strip() or (sub_q or "").strip() or period != "all")
    )

    now_ts = time.time()
    if (now_ts - _DB_TOTAL_CACHE["ts"]) < 30 and _DB_TOTAL_CACHE["val"] > 0:
        db_total_posts = _DB_TOTAL_CACHE["val"]
    else:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM dc_posts WHERE is_deleted = FALSE")
                db_total_posts = cur.fetchone()[0]
        _DB_TOTAL_CACHE["ts"] = now_ts
        _DB_TOTAL_CACHE["val"] = db_total_posts

    cached_topics = _TOPICS_CACHE.get(24)
    if cached_topics and (now_ts - cached_topics[0]) < 20:
        recent_topics = cached_topics[1]
    else:
        recent_topics = get_recent_topics(limit=24)
        _TOPICS_CACHE[24] = (now_ts, recent_topics)

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "q": (q or "").strip(),
            "target": target,
            "sub_q": (sub_q or "").strip(),
            "sub_target": sub_target,
            "period": period,
            "start_date": start_date or "",
            "end_date": end_date or "",
            "exact": is_exact,
            "active_tab": tab if tab in ("search", "topics", "si") else "search",
            "results": search_data["results"],
            "total_count": search_data["total_count"],
            "elapsed_ms": search_data["elapsed_ms"],
            "error_msg": search_data["error_msg"],
            "db_total_posts": db_total_posts,
            "recent_topics": recent_topics,
            "page": 1,
            "has_next": search_data["has_next"],
            "next_cursor": search_data["next_cursor"]
        }
    )

@app.get("/api/topics")
def api_topics(limit: int = Query(24, ge=1, le=60)):
    """실시간 토픽 타임라인 API"""
    return {"topics": get_recent_topics(limit)}


MEMBER_SI_SLOTS = [
    {"key": "debut", "name": "데뷔시", "am": (3, 26), "pm": (15, 26)},
    {"key": "woni", "name": "원이시", "am": (5, 25), "pm": (17, 25)},
    {"key": "may", "name": "메이시", "am": (8, 19), "pm": (20, 19)},
    {"key": "liv", "name": "리브시", "am": (10, 11), "pm": (22, 11)},
    {"key": "zena", "name": "제나시", "am": (11, 27), "pm": (23, 27)},
    {"key": "minami", "name": "미나미시", "am": (11, 29), "pm": (23, 29)},
]


@app.get("/api/member-si")
def api_member_si(days: int = Query(7, ge=1, le=14)):
    """최근 N일간 멤버시·데뷔시 오전/오후 정시 글 개수(제목 내 '시' 포함 기준) 및 참여 인원 집계"""
    now_kst = datetime.now(KST).replace(tzinfo=None)
    today_date = now_kst.date()
    start_date = today_date - timedelta(days=days - 1)
    start_dt = datetime.combine(start_date, datetime.min.time())

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    DATE(created_at) AS d,
                    EXTRACT(HOUR FROM created_at)::int AS hh,
                    EXTRACT(MINUTE FROM created_at)::int AS mm,
                    COUNT(*) AS raw_count,
                    COUNT(*) FILTER (WHERE title ~ '(시|ㅅ\\s*ㅣ)') AS si_count,
                    COUNT(DISTINCT COALESCE(NULLIF(author_code, ''), nickname)) FILTER (WHERE title ~ '(시|ㅅ\\s*ㅣ)') AS unique_authors
                FROM dc_posts
                WHERE is_deleted = FALSE
                  AND created_at >= %s
                  AND (
                      (EXTRACT(HOUR FROM created_at) IN (3, 15) AND EXTRACT(MINUTE FROM created_at) = 26) OR
                      (EXTRACT(HOUR FROM created_at) IN (5, 17) AND EXTRACT(MINUTE FROM created_at) = 25) OR
                      (EXTRACT(HOUR FROM created_at) IN (8, 20) AND EXTRACT(MINUTE FROM created_at) = 19) OR
                      (EXTRACT(HOUR FROM created_at) IN (10, 22) AND EXTRACT(MINUTE FROM created_at) = 11) OR
                      (EXTRACT(HOUR FROM created_at) IN (11, 23) AND EXTRACT(MINUTE FROM created_at) IN (27, 29))
                  )
                GROUP BY 1, 2, 3
            """, (start_dt,))
            rows = cur.fetchall()

    grid = {(r[0], r[1], r[2]): (r[3], r[4], r[5]) for r in rows}
    weekdays = ["월", "화", "수", "목", "금", "토", "일"]

    daily_list = []
    for i in range(days):
        d = today_date - timedelta(days=i)
        d_str = d.strftime("%Y-%m-%d")
        d_label = f"{d.strftime('%m/%d')} ({weekdays[d.weekday()]})"
        slots_data = []
        day_si_total = 0

        for slot in MEMBER_SI_SLOTS:
            entry = {"key": slot["key"], "name": slot["name"]}
            for period_key in ("am", "pm"):
                hh, mm = slot[period_key]
                raw_cnt, si_cnt, uniq_cnt = grid.get((d, hh, mm), (0, 0, 0))
                slot_dt = datetime(d.year, d.month, d.day, hh, mm)
                is_future = slot_dt > now_kst
                day_si_total += si_cnt
                entry[period_key] = {
                    "time": f"{hh:02d}:{mm:02d}",
                    "si_count": si_cnt,
                    "unique_authors": uniq_cnt,
                    "raw_count": raw_cnt,
                    "search_dt": f"{d_str}T{hh:02d}:{mm:02d}",
                    "is_future": is_future,
                }
            slots_data.append(entry)

        daily_list.append({
            "date": d_str,
            "label": d_label,
            "is_today": (d == today_date),
            "day_si_total": day_si_total,
            "slots": slots_data,
        })

    return {
        "days": days,
        "updated_at": now_kst.strftime("%m/%d %H:%M"),
        "slots": [{"key": s["key"], "name": s["name"], "am": f"{s['am'][0]:02d}:{s['am'][1]:02d}", "pm": f"{s['pm'][0]:02d}:{s['pm'][1]:02d}"} for s in MEMBER_SI_SLOTS],
        "daily": daily_list,
    }


@app.get("/api/member-si/participants")
def api_member_si_participants(
    slot_key: str = Query(...),
    date: Optional[str] = Query(None),
):
    """특정 멤버시/데뷔시 날짜의 참여자 목록 및 참여 횟수 조회"""
    slot = next((s for s in MEMBER_SI_SLOTS if s["key"] == slot_key), None)
    if not slot:
        raise HTTPException(status_code=400, detail="유효하지 않은 slot_key입니다.")

    now_kst = datetime.now(KST).replace(tzinfo=None)
    if date:
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="날짜 형식이 올바르지 않습니다. (YYYY-MM-DD)")
    else:
        target_date = now_kst.date()

    start_dt = datetime.combine(target_date, datetime.min.time())
    end_dt = start_dt + timedelta(days=1)
    am_h, am_m = slot["am"]
    pm_h, pm_m = slot["pm"]

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    COALESCE(NULLIF(author_code, ''), '') AS acode,
                    COALESCE((ARRAY_AGG(nickname ORDER BY created_at DESC, post_id DESC))[1], 'ㅇㅇ') AS nick,
                    COUNT(*) AS total_cnt,
                    COUNT(*) FILTER (WHERE EXTRACT(HOUR FROM created_at)::int = %s) AS am_cnt,
                    COUNT(*) FILTER (WHERE EXTRACT(HOUR FROM created_at)::int = %s) AS pm_cnt
                FROM dc_posts
                WHERE is_deleted = FALSE
                  AND created_at >= %s
                  AND created_at < %s
                  AND title ~ '(시|ㅅ\\s*ㅣ)'
                  AND (
                      (EXTRACT(HOUR FROM created_at)::int = %s AND EXTRACT(MINUTE FROM created_at)::int = %s) OR
                      (EXTRACT(HOUR FROM created_at)::int = %s AND EXTRACT(MINUTE FROM created_at)::int = %s)
                  )
                GROUP BY COALESCE(NULLIF(author_code, ''), ''),
                         CASE WHEN COALESCE(NULLIF(author_code, ''), '') = '' THEN nickname ELSE '' END
                ORDER BY total_cnt DESC, nick ASC
            """, (am_h, pm_h, start_dt, end_dt, am_h, am_m, pm_h, pm_m))
            rows = cur.fetchall()

    participants = []
    for acode, nick, total_cnt, am_cnt, pm_cnt in rows:
        is_ip = (not acode) or bool(re.match(r"^\d+\.\d+", acode))
        participants.append({
            "author_code": acode,
            "nickname": nick or "ㅇㅇ",
            "is_ip": is_ip,
            "total_count": total_cnt,
            "am_count": am_cnt,
            "pm_count": pm_cnt,
        })

    return {
        "slot_key": slot["key"],
        "slot_name": slot["name"],
        "date": target_date.strftime("%Y-%m-%d"),
        "am_time": f"{am_h:02d}:{am_m:02d}",
        "pm_time": f"{pm_h:02d}:{pm_m:02d}",
        "total_posts": sum(p["total_count"] for p in participants),
        "unique_authors": len(participants),
        "participants": participants,
    }


@app.get("/api/chat/config")
def api_chat_config(request: Request):
    from chatbot import SERVER_GEMINI_KEY, SERVER_GROQ_KEY, FREE_DAILY_LIMIT, _history_db_exists
    return {
        "has_server_gemini": bool(SERVER_GEMINI_KEY),
        "has_server_groq": bool(SERVER_GROQ_KEY),
        "free_daily_limit": FREE_DAILY_LIMIT,
        "has_history_db": _history_db_exists(),
        "is_admin": verify_admin(request),
    }


@app.post("/api/chat")
async def api_chat(request: Request):
    from chatbot import run_chatbot
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "잘못된 요청 형식입니다."}, status_code=400)
        question = (body.get("question") or "").strip()
        provider = (body.get("provider") or "gemini").strip().lower()
        user_api_key = (body.get("api_key") or "").strip()
        history = body.get("history") if isinstance(body.get("history"), list) else []
        ip, _ = _extract_client_ip(request)
        is_admin = verify_admin(request)
        result = await run_in_threadpool(
            run_chatbot,
            question=question,
            provider=provider,
            user_api_key=user_api_key,
            client_ip=ip,
            history=history,
            is_admin=is_admin,
        )
        status_code = 200 if result.get("ok") else 400
        return JSONResponse(result, status_code=status_code)
    except Exception as e:
        print(f"[api_chat][error] {e}", flush=True)
        return JSONResponse({"ok": False, "error": "일시적인 서버 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."}, status_code=500)


_ARCHIVE_STATS_CACHE = {}


@app.get("/api/stats")
def api_archive_stats(days: int = Query(30, ge=7, le=90), refresh: int = Query(0)):
    """아카이브 일별 작성 글 수·참여 작성자 추이 및 오늘의 멤버시 요약 통계 (60초 캐시)"""
    now_ts = time.time()
    cached = _ARCHIVE_STATS_CACHE.get(days)
    if cached and not refresh and (now_ts - cached["ts"]) < 60:
        return cached["data"]

    now_kst = datetime.now(KST).replace(tzinfo=None)
    today_date = now_kst.date()
    start_date = today_date - timedelta(days=days - 1)
    start_dt = datetime.combine(start_date, datetime.min.time())
    weekdays = ["월", "화", "수", "목", "금", "토", "일"]

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    DATE(created_at) AS d,
                    COUNT(*) AS post_count,
                    COUNT(DISTINCT COALESCE(NULLIF(author_code, ''), nickname)) AS unique_authors
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND is_deleted = FALSE
                  AND created_at >= %s
                GROUP BY 1
                ORDER BY 1 ASC
            """, (start_dt,))
            day_rows = cur.fetchall()

            cur.execute("""
                SELECT
                    EXTRACT(HOUR FROM created_at)::int AS hh,
                    COUNT(*) AS cnt
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND is_deleted = FALSE
                  AND created_at >= %s
                GROUP BY 1
                ORDER BY 1 ASC
            """, (start_dt,))
            hour_map = {r[0]: r[1] for r in cur.fetchall()}

            dt_60m = now_kst - timedelta(minutes=60)
            dt_30m = now_kst - timedelta(minutes=30)
            dt_10m = now_kst - timedelta(minutes=10)
            cur.execute("""
                SELECT
                    COUNT(DISTINCT COALESCE(NULLIF(author_code, ''), nickname)) FILTER (WHERE created_at >= %s) AS u10,
                    COUNT(*) FILTER (WHERE created_at >= %s) AS p10,
                    COUNT(DISTINCT COALESCE(NULLIF(author_code, ''), nickname)) FILTER (WHERE created_at >= %s) AS u30,
                    COUNT(*) FILTER (WHERE created_at >= %s) AS p30,
                    COUNT(DISTINCT COALESCE(NULLIF(author_code, ''), nickname)) AS u60,
                    COUNT(*) AS p60
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND is_deleted = FALSE
                  AND created_at >= %s
            """, (dt_10m, dt_10m, dt_30m, dt_30m, dt_60m))
            u10, p10, u30, p30, u60, p60 = cur.fetchone()

            cur.execute("""
                SELECT
                    LEAST(11, GREATEST(0, FLOOR(EXTRACT(EPOCH FROM (%s - created_at)) / 300)::int)) AS b,
                    COUNT(*) AS cnt,
                    COUNT(DISTINCT COALESCE(NULLIF(author_code, ''), nickname)) AS uniq
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND is_deleted = FALSE
                  AND created_at >= %s
                GROUP BY 1
            """, (now_kst, dt_60m))
            pulse_map = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

            yest_start = datetime.combine(today_date - timedelta(days=1), datetime.min.time())
            today_start = datetime.combine(today_date, datetime.min.time())
            cur.execute("""
                SELECT
                    EXTRACT(HOUR FROM created_at)::int AS hh,
                    COUNT(*) FILTER (WHERE created_at >= %s) AS today_cnt,
                    COUNT(*) FILTER (WHERE created_at < %s) AS yest_cnt
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND is_deleted = FALSE
                  AND created_at >= %s
                GROUP BY 1
            """, (today_start, today_start, yest_start))
            comp_map = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    day_map = {r[0]: (r[1], r[2]) for r in day_rows}
    daily = []
    weekday_sums = {w: [0, 0] for w in weekdays}
    for i in range(days - 1, -1, -1):
        d = today_date - timedelta(days=i)
        cnt, uniq = day_map.get(d, (0, 0))
        wd = weekdays[d.weekday()]
        if d != today_date:
            weekday_sums[wd][0] += cnt
            weekday_sums[wd][1] += 1
        daily.append({
            "date": d.strftime("%Y-%m-%d"),
            "short_date": d.strftime("%m/%d"),
            "weekday": wd,
            "is_today": (d == today_date),
            "post_count": cnt,
            "unique_authors": uniq,
        })

    hourly = [{"hour": h, "label": f"{h:02d}", "count": hour_map.get(h, 0)} for h in range(24)]
    peak_hour = max(hourly, key=lambda x: x["count"]) if hourly else {"hour": 0, "label": "00", "count": 0}
    weekday_avg = [
        {
            "weekday": w,
            "avg_count": round(weekday_sums[w][0] / weekday_sums[w][1]) if weekday_sums[w][1] > 0 else 0,
        }
        for w in weekdays
    ]

    today_count = daily[-1]["post_count"] if daily else 0
    yesterday_count = daily[-2]["post_count"] if len(daily) >= 2 else 0
    total_period = sum(d["post_count"] for d in daily)
    avg_daily = round(total_period / max(len(daily), 1))
    max_day = max(daily, key=lambda d: d["post_count"]) if daily else {"date": "", "short_date": "", "post_count": 0}

    # 오늘의 멤버시 현황 재사용
    today_si_resp = api_member_si(days=1)
    today_si_day = today_si_resp["daily"][0] if today_si_resp.get("daily") else {"day_si_total": 0, "slots": []}

    # 최근 1시간 5분 단위 맥박 (왼쪽: 60분 전 -> 오른쪽: 지금)
    pulse = []
    for b in range(11, -1, -1):
        cnt, uniq = pulse_map.get(b, (0, 0))
        mins_ago = (b + 1) * 5
        label = "지금" if b == 0 else f"-{b * 5}m"
        pulse.append({
            "label": label,
            "range_label": f"최근 {mins_ago}분" if b == 0 else f"{mins_ago}~{b*5}분 전",
            "posts": cnt,
            "authors": uniq,
        })

    today_hourly = [comp_map.get(h, (0, 0))[0] for h in range(24)]
    yesterday_hourly = [comp_map.get(h, (0, 0))[1] for h in range(24)]
    past_hour_total = max(0, hour_map.get(now_kst.hour, 0) - today_hourly[now_kst.hour])
    avg_this_hour = past_hour_total / max(days - 1, 1)
    heat_ratio = round((p60 or 0) / avg_this_hour, 2) if avg_this_hour >= 1 else 1.0

    payload = {
        "days": days,
        "updated_at": now_kst.strftime("%m/%d %H:%M"),
        "current_hour": now_kst.hour,
        "summary": {
            "today_count": today_count,
            "yesterday_count": yesterday_count,
            "avg_daily_count": avg_daily,
            "total_period_count": total_period,
            "max_day": max_day,
            "peak_hour": peak_hour,
        },
        "live_presence": {
            "u10": u10 or 0,
            "p10": p10 or 0,
            "u30": u30 or 0,
            "p30": p30 or 0,
            "u60": u60 or 0,
            "p60": p60 or 0,
            "heat_ratio": heat_ratio,
            "avg_hour_posts": round(avg_this_hour),
            "search_1h_start": dt_60m.strftime("%Y-%m-%dT%H:%M"),
            "search_1h_end": now_kst.strftime("%Y-%m-%dT%H:%M"),
            "pulse": pulse,
        },
        "daily": daily,
        "today_hourly": today_hourly,
        "yesterday_hourly": yesterday_hourly,
        "hourly": hourly,
        "weekday_avg": weekday_avg,
        "today_member_si": {
            "total": today_si_day.get("day_si_total", 0),
            "slots": today_si_day.get("slots", []),
        },
    }
    _ARCHIVE_STATS_CACHE[days] = {"ts": now_ts, "data": payload}
    return payload

@app.get("/api/search")
def api_search(
    q: Optional[str] = Query(None),
    target: str = Query("all"),
    sub_q: Optional[str] = Query(None),
    sub_target: str = Query("all"),
    period: str = Query("all"),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    exact: Optional[str] = Query(None),
    cursor_id: Optional[int] = Query(None)
):
    """무한 스크롤 및 API용 검색 엔드포인트 (커서 기반 지원)"""
    is_exact = str(exact or "").lower() in ("1", "true", "on", "yes")
    return execute_search(
        q=q, target=target, sub_q=sub_q, sub_target=sub_target,
        period=period, start_date=start_date, end_date=end_date, page=page, exact=is_exact, cursor_id=cursor_id
    )


@app.get("/api/post/{post_id}/content")
def api_get_post_content(
    request: Request,
    post_id: int,
    q: Optional[str] = Query(None),
    sub_q: Optional[str] = Query(None),
    exact: Optional[str] = Query(None)
):
    """
    본문 보기 요청 시 온디맨드로 디시인사이드 원본 삭제 여부를 실시간 검증:
    - 디시인사이드에서 삭제된 글이면 is_deleted=TRUE로 마킹하고 일반 뷰에서 즉시 삭제/차단(관리자 보관소로 이동)
    - 정상 존재하는 글이면 본문(검색어 하이라이트 포함)을 반환
    """
    record_site_metric(request, is_content_view=True)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT post_id, gallery_id, title, content, is_deleted, last_checked_at
                FROM dc_posts
                WHERE post_id = %s
            """, (post_id,))
            row = cur.fetchone()

    if not row or row[4]:
        return {
            "status": "deleted",
            "post_id": post_id,
            "message": "디시인사이드에서 삭제된 게시글입니다."
        }

    p_id, gall, title, content, is_del, last_checked = row
    now_naive = datetime.now(KST).replace(tzinfo=None)

    # 최근 3분 이내에 이미 생존 확인된 글이 아니라면 디시인사이드에 실시간 확인
    need_live_check = True
    if last_checked and abs((now_naive - last_checked).total_seconds()) < 180:
        need_live_check = False

    if need_live_check:
        dc_deleted = check_dc_post_deleted(gall, p_id)
        if dc_deleted is True:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE dc_posts
                        SET is_deleted = TRUE,
                            deleted_at = %s,
                            last_checked_at = %s
                        WHERE post_id = %s
                    """, (now_naive, now_naive, p_id))
                conn.commit()
            return {
                "status": "deleted",
                "post_id": p_id,
                "message": "디시인사이드에서 삭제된 게시글입니다. (목록에서 제외 처리됩니다)"
            }
        elif dc_deleted is False:
            # 원문이 살아있는데 DB에 본문이 비어있는 과거 백필 글이라면 즉시 보충
            if not content or content.strip() in ("", "__EMPTY__"):
                fetched_body = fetch_dc_post_content_live(gall, p_id)
                if fetched_body:
                    content = fetched_body
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE dc_posts
                        SET content = %s,
                            last_checked_at = %s
                        WHERE post_id = %s
                    """, (content, now_naive, p_id))
                conn.commit()

    is_exact = str(exact or "").lower() in ("1", "true", "on", "yes")
    raw_content = "" if (not content or content.strip() == "__EMPTY__") else content
    terms1, _ = parse_search_terms(q or "", exact=is_exact)
    terms2, _ = parse_search_terms(sub_q or "", exact=is_exact)
    highlight_kws = [t for t in (terms1 + terms2) if len(t) >= 2]

    return {
        "status": "ok",
        "post_id": p_id,
        "url": f"https://gall.dcinside.com/mgallery/board/view/?id={gall}&no={p_id}",
        "has_content": bool(raw_content.strip()),
        "full_content": highlight_keywords_in_text(raw_content, highlight_kws)
    }


# ================= 관리자 페이지 & 학습 노트(Learning Note) API =================

@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    is_authed = verify_admin(request)
    record_admin_access(request, event_type="page_view", is_authed=is_authed)
    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={"is_authed": is_authed}
    )


@app.post("/api/admin/login")
async def admin_login(request: Request):
    body = await request.json()
    pw = (body.get("password") or "").strip()
    if not ADMIN_PASSWORD or pw != ADMIN_PASSWORD:
        record_admin_access(request, event_type="login_failed", is_authed=False)
        return JSONResponse({"success": False, "message": "비밀번호가 일치하지 않습니다."}, status_code=401)
    record_admin_access(request, event_type="login_success", is_authed=True)
    resp = JSONResponse({"success": True})
    resp.set_cookie(
        key="admin_auth",
        value=ADMIN_TOKEN,
        max_age=60 * 60 * 24 * 30,
        httponly=True,
        samesite="lax",
    )
    return resp


@app.post("/api/admin/logout")
def admin_logout():
    resp = JSONResponse({"success": True})
    resp.delete_cookie("admin_auth")
    return resp


@app.get("/api/admin/access-logs")
def admin_get_access_logs(request: Request, limit: int = Query(100, ge=1, le=500)):
    """관리자 전용: 최근 관리자 영역 접근 및 로그인 시도 IP·기기 로그 조회"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    current_ip, current_country = _extract_client_ip(request)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT log_id, ip_address, country_code, user_agent, path, event_type, is_authed, created_at
                FROM admin_access_logs
                ORDER BY created_at DESC, log_id DESC
                LIMIT %s
            """, (limit,))
            rows = cur.fetchall()

    logs = [{
        "log_id": r[0],
        "ip": r[1],
        "country": r[2] or "",
        "user_agent": r[3] or "",
        "path": r[4],
        "event_type": r[5],
        "is_authed": bool(r[6]),
        "is_other_ip": (r[1] != current_ip),
        "created_at": r[7].strftime("%Y-%m-%d %H:%M:%S") if r[7] else "",
    } for r in rows]

    return {
        "current_ip": current_ip,
        "current_country": current_country,
        "logs": logs,
    }


@app.get("/api/admin/notes")
def admin_get_notes(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    notes = []
    counts = {
        "total": 0,
        "active": 0,
        "protected": 0,
        "disabled": 0,
        "routine_word": 0,
        "signature_phrase": 0,
        "ritual_word": 0,
        "manual_stop": 0,
    }
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT note_id, pattern_type, target_text, status,
                       hit_count, hour_spread, author_count, max_lift,
                       reason, sample_text, is_manual, updated_at
                FROM learning_notes
                WHERE gallery_id = 'rescene1'
                ORDER BY
                    CASE status WHEN 'protected' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
                    is_manual DESC,
                    hit_count DESC,
                    updated_at DESC
            """)
            for r in cur.fetchall():
                p_type = r[1]
                st = r[3]
                counts["total"] += 1
                if st in counts:
                    counts[st] += 1
                if p_type in counts and st == "active":
                    counts[p_type] += 1
                notes.append({
                    "note_id": r[0],
                    "pattern_type": p_type,
                    "target_text": r[2],
                    "status": st,
                    "hit_count": r[4],
                    "hour_spread": r[5],
                    "author_count": r[6],
                    "max_lift": r[7],
                    "reason": r[8] or "",
                    "sample_text": r[9] or "",
                    "is_manual": bool(r[10]),
                    "updated_at": r[11].strftime("%m/%d %H:%M") if r[11] else "",
                })
            cur.execute("SELECT COUNT(*) FROM dc_posts WHERE is_deleted = TRUE")
            counts["deleted_posts"] = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE is_active = TRUE) FROM discord_webhooks WHERE gallery_id = 'rescene1'")
            wh_total, wh_active = cur.fetchone()
            counts["webhooks_total"] = wh_total
            counts["webhooks_active"] = wh_active
    return {"notes": notes, "counts": counts, "recent_topics": get_recent_topics(25)}


@app.post("/api/admin/notes/add")
async def admin_add_note(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    p_type = (body.get("pattern_type") or "manual_stop").strip()
    raw_text = (body.get("target_text") or "").strip()
    target_text = raw_text.lstrip("#").strip()
    reason = (body.get("reason") or "").strip()

    if not target_text:
        return JSONResponse({"success": False, "message": "단어나 문구를 입력해 주세요."}, status_code=400)

    if p_type == "protected":
        actual_type = "routine_word"
        status = "protected"
        default_reason = "관리자 지정 보호 단어 (화이트리스트 · 자동 학습 제외 방지)"
    else:
        actual_type = p_type if p_type in ("manual_stop", "signature_phrase", "routine_word", "ritual_word") else "manual_stop"
        status = "active"
        default_reason = "관리자 수동 등록 제외 규칙"

    with get_db() as conn:
        with conn.cursor() as cur:
            # 1. 이미 동일 단어/문구가 학습 노트에 존재하는지 확인
            cur.execute("""
                SELECT note_id, pattern_type, status, reason, target_text
                FROM learning_notes
                WHERE gallery_id = 'rescene1' AND LOWER(target_text) = LOWER(%s)
            """, (target_text,))
            existing = cur.fetchone()

            if existing:
                e_id, e_type, e_status, e_reason, e_orig_text = existing
                # 이미 동일한 상태(active 또는 protected)로 적용 중인 경우
                if e_status == status:
                    if reason and reason != e_reason:
                        cur.execute("""
                            UPDATE learning_notes
                            SET reason = %s, updated_at = NOW()
                            WHERE note_id = %s
                        """, (reason, e_id))
                        conn.commit()

                    if status == "protected":
                        msg = f"'{e_orig_text}'은(는) 이미 영구 보호 단어로 처리되어 있습니다."
                    elif actual_type == "signature_phrase":
                        msg = f"'{e_orig_text}'은(는) 이미 등록된 서명 문구입니다."
                    else:
                        msg = f"'{e_orig_text}'은(는) 이미 처리된 단어입니다."

                    return {
                        "success": True,
                        "already_exists": True,
                        "note_id": e_id,
                        "message": msg
                    }

                # 비활성화(disabled) 상태였던 단어를 다시 등록하여 재활성화하는 경우
                cur.execute("""
                    UPDATE learning_notes
                    SET status = %s,
                        pattern_type = %s,
                        reason = %s,
                        is_manual = TRUE,
                        updated_at = NOW()
                    WHERE note_id = %s
                """, (status, actual_type, reason or default_reason, e_id))
                conn.commit()
                return {
                    "success": True,
                    "already_exists": False,
                    "reactivated": True,
                    "note_id": e_id,
                    "message": f"'{target_text}' 규칙을 다시 활성화했습니다."
                }

            # 2. 엔진 내장 기본 불용어(_GENERIC)에 이미 포함되어 있는지 확인
            from topic_engine import _GENERIC
            if actual_type == "manual_stop" and (target_text in _GENERIC or target_text.lower() in _GENERIC):
                cur.execute("""
                    INSERT INTO learning_notes (
                        gallery_id, pattern_type, target_text, status,
                        hit_count, hour_spread, author_count, max_lift,
                        reason, sample_text, is_manual, updated_at
                    )
                    VALUES ('rescene1', %s, %s, %s, 0, 0, 0, 0.0, %s, '관리자 직접 입력', TRUE, NOW())
                    ON CONFLICT (gallery_id, pattern_type, target_text) DO NOTHING
                    RETURNING note_id;
                """, (actual_type, target_text, status, reason or default_reason))
                row = cur.fetchone()
                nid = row[0] if row else 0
                conn.commit()
                return {
                    "success": True,
                    "already_exists": True,
                    "built_in": True,
                    "note_id": nid,
                    "message": f"'{target_text}'은(는) 이미 처리된 단어입니다. (엔진 기본 불용어 내장)"
                }

            # 3. 신규 단어 정상 등록
            cur.execute("""
                INSERT INTO learning_notes (
                    gallery_id, pattern_type, target_text, status,
                    hit_count, hour_spread, author_count, max_lift,
                    reason, sample_text, is_manual, updated_at
                )
                VALUES ('rescene1', %s, %s, %s, 0, 0, 0, 0.0, %s, '관리자 직접 입력', TRUE, NOW())
                ON CONFLICT (gallery_id, pattern_type, target_text)
                DO UPDATE SET
                    status = EXCLUDED.status,
                    reason = EXCLUDED.reason,
                    is_manual = TRUE,
                    updated_at = NOW()
                RETURNING note_id;
            """, (actual_type, target_text, status, reason or default_reason))
            nid = cur.fetchone()[0]
        conn.commit()
    return {
        "success": True,
        "already_exists": False,
        "note_id": nid,
        "message": f"'{target_text}' 규칙을 등록했습니다."
    }


@app.post("/api/admin/notes/status")
async def admin_update_note_status(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    note_id = body.get("note_id")
    new_status = (body.get("status") or "").strip()
    if not note_id or new_status not in ("active", "protected", "disabled"):
        return JSONResponse({"success": False, "message": "잘못된 요청입니다."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE learning_notes
                SET status = %s,
                    updated_at = NOW()
                WHERE note_id = %s
            """, (new_status, int(note_id)))
        conn.commit()
    return {"success": True}


@app.post("/api/admin/notes/delete")
async def admin_delete_note(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    note_id = body.get("note_id")
    if not note_id:
        return JSONResponse({"success": False, "message": "note_id가 필요합니다."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM learning_notes WHERE note_id = %s", (int(note_id),))
        conn.commit()
    return {"success": True}


@app.post("/api/admin/rebuild")
def admin_rebuild_topics(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    analyzer = TopicAnalyzer(gallery_id="rescene1")
    rebuilt_cnt = analyzer.reset_and_regenerate_24h()
    return {"success": True, "rebuilt_topics": rebuilt_cnt}


@app.post("/api/admin/deep-audit/start")
def admin_start_deep_audit(request: Request, days: int = Query(7, ge=1, le=30)):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    from crawler import run_deep_audit
    state = run_deep_audit(days=days)
    return {"success": True, "state": state}


@app.get("/api/admin/deep-audit/status")
def admin_get_deep_audit_status(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    from crawler import get_deep_audit_state
    return {"success": True, "state": get_deep_audit_state()}


@app.post("/api/admin/reconcile")
def admin_reconcile_posts(request: Request, pages: int = Query(30, ge=5, le=100)):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    from crawler import reconcile_recent_posts
    res = reconcile_recent_posts(max_pages=pages)
    return {"success": True, **res}


@app.post("/api/admin/topic/delete")
async def admin_delete_topic(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    event_id = body.get("event_id")
    if not event_id:
        return JSONResponse({"success": False, "message": "event_id가 필요합니다."}, status_code=400)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM gallery_events WHERE event_id = %s", (int(event_id),))
        conn.commit()
    return {"success": True}


@app.get("/api/admin/top-authors")
def admin_top_authors(
    request: Request,
    days: int = Query(0, ge=0, le=90),
    period: Optional[str] = Query(None),
):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    where_clause = "gallery_id = 'rescene1' AND author_code IS NOT NULL AND author_code != ''"
    params = []
    now_kst = datetime.now(KST).replace(tzinfo=None)
    today_start = datetime.combine(now_kst.date(), datetime.min.time())
    yesterday_start = today_start - timedelta(days=1)

    if period == "today":
        where_clause += " AND created_at >= %s"
        params.append(today_start)
    elif period == "yesterday":
        where_clause += " AND created_at >= %s AND created_at < %s"
        params.extend([yesterday_start, today_start])
    elif days > 0:
        where_clause += " AND created_at >= %s - (%s * INTERVAL '1 day')"
        params.extend([now_kst, days])

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT 
                    author_code,
                    COALESCE(MODE() WITHIN GROUP (ORDER BY nickname), 'ㅇㅇ') as main_nickname,
                    COUNT(*) as post_count,
                    MAX(created_at) as last_active,
                    MIN(created_at) as first_active
                FROM dc_posts
                WHERE {where_clause}
                GROUP BY author_code
                ORDER BY post_count DESC
                LIMIT 100;
            """, tuple(params))
            rows = cur.fetchall()

            top_authors = []
            max_cnt = rows[0][2] if rows else 1
            for rank, r in enumerate(rows, 1):
                acode = r[0]
                is_ip = bool(re.match(r'^\d+\.\d+', acode))
                top_authors.append({
                    "rank": rank,
                    "author_code": acode,
                    "is_ip": is_ip,
                    "nickname": r[1] or "ㅇㅇ",
                    "post_count": r[2],
                    "ratio": round((r[2] / max_cnt) * 100, 1),
                    "last_active": r[3].strftime("%m/%d %H:%M") if r[3] else "",
                    "first_active": r[4].strftime("%m/%d %H:%M") if r[4] else "",
                })
    return {"top_authors": top_authors, "days": days}


_ACTIVITY_BASE_CACHE = {}


def _get_activity_base_rows(days: int = 0, force_refresh: bool = False):
    """식별코드 활동 맵 집계 (days=0이면 영구 author_profiles 전 기간, days>0이면 최근 N일 dc_posts) 90초 메모리 캐싱"""
    now_ts = time.time()
    cached = _ACTIVITY_BASE_CACHE.get(days)
    if cached and not force_refresh and (now_ts - cached["ts"]) < 90:
        return cached["rows"]

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT author_code, ARRAY_AGG(DISTINCT nickname)
                FROM author_nickname_sessions
                WHERE nickname IS NOT NULL AND nickname != ''
                GROUP BY author_code
            """)
            nick_history_map = {row[0]: (row[1] or []) for row in cur.fetchall()}

            if days == 0:
                cur.execute("""
                    SELECT
                        author_code,
                        latest_nickname,
                        total_posts_seen,
                        last_post_at,
                        first_post_at
                    FROM author_profiles
                    WHERE author_code IS NOT NULL
                      AND author_code != ''
                """)
            else:
                now_naive = datetime.now(KST).replace(tzinfo=None)
                cutoff_dt = now_naive - timedelta(days=days)
                cur.execute("""
                    SELECT
                        author_code,
                        COALESCE((ARRAY_AGG(nickname ORDER BY created_at DESC))[1], 'ㅇㅇ') AS main_nickname,
                        COUNT(*) AS post_count,
                        MAX(created_at) AS last_active,
                        MIN(created_at) AS first_active
                    FROM dc_posts
                    WHERE gallery_id = 'rescene1'
                      AND is_deleted = FALSE
                      AND author_code IS NOT NULL
                      AND author_code != ''
                      AND created_at >= %s
                    GROUP BY author_code
                """, (cutoff_dt,))
            raw_rows = cur.fetchall()

    parsed = []
    for acode, nick, cnt, last_dt, first_dt in raw_rows:
        is_ip = bool(re.match(r"^\d+\.\d+", acode))
        main_nick = nick or "ㅇㅇ"
        hist_nicks = [n for n in nick_history_map.get(acode, []) if n and n != main_nick]
        all_nicks = [main_nick] + hist_nicks
        parsed.append({
            "author_code": acode,
            "acode_l": acode.lower(),
            "nickname": main_nick,
            "nick_l": main_nick.lower(),
            "hist_nicks": hist_nicks,
            "all_nicks_l": [n.lower() for n in all_nicks],
            "is_ip": is_ip,
            "post_count": cnt,
            "last_dt": last_dt,
            "first_dt": first_dt,
        })

    _ACTIVITY_BASE_CACHE[days] = {"ts": now_ts, "rows": parsed}
    return parsed


@app.get("/api/admin/author-activity")
def admin_author_activity(
    request: Request,
    q: Optional[str] = Query(None),
    status: str = Query("all"),
    kind: str = Query("fixed"),
    min_posts: int = Query(1, ge=1, le=500),
    sort: str = Query("posts_desc"),
    days: int = Query(0, ge=0, le=365),
    page: int = Query(1, ge=1),
    page_size: int = Query(60, ge=12, le=120),
    refresh: int = Query(0),
):
    """관리자 전용: 90일 식별코드별 활동 맵 (90초 캐시 기반 즉시 검색/필터 + 쉼표 OR 검색 지원)"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    t0 = time.perf_counter()
    base_rows = _get_activity_base_rows(days, force_refresh=bool(refresh))
    now_naive = datetime.now(KST).replace(tzinfo=None)
    keyword = (q or "").strip()
    terms, op = parse_search_terms(keyword) if keyword else ([], "AND")
    terms_l = [t.lower() for t in terms if t]
    allowed_statuses = {s.strip() for s in (status or "all").split(",") if s.strip()}
    filter_by_status = bool(allowed_statuses) and ("all" not in allowed_statuses)

    filtered_base = []
    s_active = s_warn3 = s_danger7 = s_dormant30 = 0

    for r in base_rows:
        if r["post_count"] < min_posts:
            continue
        if kind == "fixed" and r["is_ip"]:
            continue
        if kind == "ip" and not r["is_ip"]:
            continue
        if terms_l:
            if op == "OR":
                if not any(t in r["acode_l"] or any(t in n for n in r["all_nicks_l"]) for t in terms_l):
                    continue
            else:
                if not all(t in r["acode_l"] or any(t in n for n in r["all_nicks_l"]) for t in terms_l):
                    continue

        d_val = max(0.0, (now_naive - r["last_dt"]).total_seconds() / 86400.0) if r["last_dt"] else 999.0
        if d_val < 3:
            st = "active"
            s_active += 1
        elif d_val < 7:
            st = "warn3"
            s_warn3 += 1
        elif d_val < 30:
            st = "danger7"
            s_danger7 += 1
        else:
            st = "dormant30"
            s_dormant30 += 1

        if filter_by_status and st not in allowed_statuses:
            continue

        raw_span = max(1.0, (now_naive - r["first_dt"]).total_seconds() / 86400.0) if r["first_dt"] else 1.0
        span_days = min(raw_span, float(days)) if days > 0 else raw_span
        posts_per_day = round(r["post_count"] / max(1.0, span_days), 2)
        active_days = max(1, int(span_days))

        filtered_base.append((r, d_val, st, posts_per_day, active_days))

    if sort == "per_day_desc":
        filtered_base.sort(key=lambda x: (x[3], x[0]["post_count"]), reverse=True)
    elif sort == "per_day_asc":
        filtered_base.sort(key=lambda x: (x[3], x[0]["post_count"]))
    elif sort == "recent_desc":
        filtered_base.sort(key=lambda x: (x[0]["last_dt"] or datetime.min, x[0]["post_count"]), reverse=True)
    elif sort == "inactive_desc":
        filtered_base.sort(key=lambda x: (x[0]["last_dt"] or datetime.max, -x[0]["post_count"]))
    elif sort == "first_asc":
        filtered_base.sort(key=lambda x: (x[0]["first_dt"] or datetime.max, -x[0]["post_count"]))
    elif sort == "first_desc":
        filtered_base.sort(key=lambda x: (x[0]["first_dt"] or datetime.min, x[0]["post_count"]), reverse=True)
    else:
        filtered_base.sort(key=lambda x: (x[0]["post_count"], x[0]["last_dt"] or datetime.min), reverse=True)

    filtered_total = len(filtered_base)
    offset = (page - 1) * page_size
    page_slice = filtered_base[offset:offset + page_size]

    items = []
    for r, d_val, st, posts_per_day, active_days in page_slice:
        d_int = int(d_val)
        if d_int == 0:
            hrs = int(d_val * 24)
            inact_label = f"{hrs}시간 전" if hrs > 0 else "방금 전"
        else:
            inact_label = f"{d_int}일 미작성"

        matched_prev = ""
        if terms_l and not any(t in r["acode_l"] or t in r["nick_l"] for t in terms_l):
            for hn in r.get("hist_nicks", []):
                hn_l = hn.lower()
                if any(t in hn_l for t in terms_l):
                    matched_prev = hn
                    break

        items.append({
            "author_code": r["author_code"],
            "nickname": r["nickname"],
            "matched_prev_nick": matched_prev,
            "is_ip": r["is_ip"],
            "post_count": r["post_count"],
            "posts_per_day": posts_per_day,
            "active_days": active_days,
            "last_active": last_dt.strftime("%Y-%m-%d %H:%M") if (last_dt := r["last_dt"]) else "",
            "first_active": r["first_dt"].strftime("%Y-%m-%d") if r["first_dt"] else "",
            "inactive_days": round(d_val, 1),
            "inactive_label": inact_label,
            "status": st,
        })

    return {
        "days": days,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        "summary": {
            "total": s_active + s_warn3 + s_danger7 + s_dormant30,
            "active": s_active,
            "warn3": s_warn3,
            "danger7": s_danger7,
            "dormant30": s_dormant30,
        },
        "items": items,
        "total_count": filtered_total,
        "page": page,
        "has_next": (offset + page_size) < filtered_total,
    }


@app.get("/api/admin/author-profile/{author_code}")
def admin_author_profile(request: Request, author_code: str):
    """관리자 전용: 영구 보존 작성자 프로필(최초/최근 작성일, 역대 닉네임 이력, 최근 글) 조회"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    acode = (author_code or "").strip()
    if not acode:
        raise HTTPException(status_code=400, detail="author_code가 필요합니다.")

    now_naive = datetime.now(KST).replace(tzinfo=None)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT latest_nickname, first_post_at, last_post_at, total_posts_seen, first_post_id, first_post_title
                FROM author_profiles
                WHERE author_code = %s
            """, (acode,))
            prof = cur.fetchone()

            # 현재 90일 내 dc_posts 통계 및 최근 글 5건 조회
            today_start = datetime.combine(now_naive.date(), datetime.min.time())
            yesterday_start = today_start - timedelta(days=1)
            month_start = today_start - timedelta(days=29)

            cur.execute("""
                SELECT
                    COUNT(*),
                    MIN(created_at),
                    MAX(created_at),
                    COUNT(*) FILTER (WHERE created_at >= %s),
                    COUNT(*) FILTER (WHERE created_at >= %s AND created_at < %s)
                FROM dc_posts
                WHERE gallery_id = 'rescene1' AND author_code = %s AND is_deleted = FALSE
            """, (today_start, yesterday_start, today_start, acode))
            cnt_90d, min_90d, max_90d, today_posts, yesterday_posts = cur.fetchone()

            cur.execute("""
                SELECT DATE(created_at) AS d, COUNT(*)
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND author_code = %s
                  AND is_deleted = FALSE
                  AND created_at >= %s
                GROUP BY 1
                ORDER BY 1 ASC
            """, (acode, month_start))
            daily_map = {r[0]: r[1] for r in cur.fetchall()}
            daily_counts = []
            for i in range(29, -1, -1):
                d = now_naive.date() - timedelta(days=i)
                daily_counts.append({
                    "date": d.strftime("%Y-%m-%d"),
                    "label": d.strftime("%m/%d"),
                    "count": daily_map.get(d, 0),
                })

            cur.execute("""
                SELECT
                    EXTRACT(HOUR FROM created_at)::int AS hh,
                    EXTRACT(MINUTE FROM created_at)::int AS mm,
                    COUNT(*)
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND author_code = %s
                  AND is_deleted = FALSE
                  AND created_at >= %s
                  AND title ~ '(시|ㅅ\\s*ㅣ)'
                  AND (
                      (EXTRACT(HOUR FROM created_at) IN (3, 15) AND EXTRACT(MINUTE FROM created_at) = 26) OR
                      (EXTRACT(HOUR FROM created_at) IN (5, 17) AND EXTRACT(MINUTE FROM created_at) = 25) OR
                      (EXTRACT(HOUR FROM created_at) IN (8, 20) AND EXTRACT(MINUTE FROM created_at) = 19) OR
                      (EXTRACT(HOUR FROM created_at) IN (10, 22) AND EXTRACT(MINUTE FROM created_at) = 11) OR
                      (EXTRACT(HOUR FROM created_at) IN (11, 23) AND EXTRACT(MINUTE FROM created_at) IN (27, 29))
                  )
                GROUP BY 1, 2
            """, (acode, today_start))
            si_today_map = {(r[0], r[1]): r[2] for r in cur.fetchall()}

            today_member_si = []
            for sl in MEMBER_SI_SLOTS:
                am_h, am_m = sl["am"]
                pm_h, pm_m = sl["pm"]
                am_cnt = si_today_map.get((am_h, am_m), 0)
                pm_cnt = si_today_map.get((pm_h, pm_m), 0)
                am_dt = datetime.combine(now_naive.date(), datetime.min.time()).replace(hour=am_h, minute=am_m)
                pm_dt = datetime.combine(now_naive.date(), datetime.min.time()).replace(hour=pm_h, minute=pm_m)
                today_member_si.append({
                    "key": sl["key"],
                    "name": sl["name"],
                    "am_count": am_cnt,
                    "pm_count": pm_cnt,
                    "am_future": am_dt > now_naive,
                    "pm_future": pm_dt > now_naive,
                    "checked": (am_cnt + pm_cnt) > 0,
                })

            cur.execute("""
                SELECT post_id, title, nickname, created_at
                FROM dc_posts
                WHERE gallery_id = 'rescene1' AND author_code = %s AND is_deleted = FALSE
                ORDER BY created_at DESC
                LIMIT 5
            """, (acode,))
            recent_rows = cur.fetchall()

            cur.execute("""
                SELECT nickname, first_seen_at, last_seen_at, post_count
                FROM author_nickname_sessions
                WHERE author_code = %s
                ORDER BY last_seen_at DESC, session_id DESC
            """, (acode,))
            nick_rows = cur.fetchall()

            # 혹시 프로필/닉네임 이력이 아직 없으면 dc_posts에서 즉시 보충
            if not prof and cnt_90d > 0:
                latest_nick = recent_rows[0][2] if recent_rows else "ㅇㅇ"
                cur.execute("""
                    INSERT INTO author_profiles (author_code, latest_nickname, first_post_at, last_post_at, total_posts_seen, updated_at)
                    VALUES (%s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (author_code) DO NOTHING
                """, (acode, latest_nick, min_90d, max_90d, cnt_90d))
                cur.execute("""
                    WITH ordered AS (
                        SELECT
                            author_code,
                            nickname,
                            created_at,
                            post_id,
                            CASE WHEN LAG(nickname) OVER (PARTITION BY author_code ORDER BY created_at ASC, post_id ASC) = nickname THEN 0 ELSE 1 END AS is_new
                        FROM dc_posts
                        WHERE gallery_id = 'rescene1' AND author_code = %s AND nickname IS NOT NULL AND nickname != ''
                    ),
                    grouped AS (
                        SELECT
                            author_code,
                            nickname,
                            created_at,
                            SUM(is_new) OVER (PARTITION BY author_code ORDER BY created_at ASC, post_id ASC) AS grp
                        FROM ordered
                    )
                    INSERT INTO author_nickname_sessions (author_code, nickname, first_seen_at, last_seen_at, post_count)
                    SELECT author_code, nickname, MIN(created_at), MAX(created_at), COUNT(*)
                    FROM grouped
                    GROUP BY author_code, grp, nickname
                """, (acode,))
                conn.commit()
                prof = (latest_nick, min_90d, max_90d, cnt_90d)
                cur.execute("""
                    SELECT nickname, first_seen_at, last_seen_at, post_count
                    FROM author_nickname_sessions
                    WHERE author_code = %s
                    ORDER BY last_seen_at DESC, session_id DESC
                """, (acode,))
                nick_rows = cur.fetchall()

    if not prof and cnt_90d == 0:
        raise HTTPException(status_code=404, detail="해당 식별코드의 기록을 찾을 수 없습니다.")

    latest_nick = (prof[0] if prof else None) or (recent_rows[0][2] if recent_rows else "ㅇㅇ")
    first_at = prof[1] if prof else min_90d
    last_at = max(d for d in [prof[2] if prof else None, max_90d] if d is not None) if ((prof and prof[2]) or max_90d) else None
    total_seen = max(prof[3] if prof else 0, cnt_90d or 0)

    d_val = max(0.0, (now_naive - last_at).total_seconds() / 86400.0) if last_at else 999.0
    d_int = int(d_val)
    if d_val < 3:
        st = "active"
    elif d_val < 7:
        st = "warn3"
    elif d_val < 30:
        st = "danger7"
    else:
        st = "dormant30"

    if d_int == 0:
        hrs = int(d_val * 24)
        inact_label = f"{hrs}시간 전" if hrs > 0 else "방금 전"
    else:
        inact_label = f"{d_int}일 미작성"

    nicknames = []
    for idx, (nk, f_dt, l_dt, n_cnt) in enumerate(nick_rows):
        nicknames.append({
            "nickname": nk,
            "is_current": (idx == 0),
            "first_seen": f_dt.strftime("%Y-%m-%d %H:%M") if f_dt else "",
            "last_seen": l_dt.strftime("%Y-%m-%d %H:%M") if l_dt else "",
            "post_count": n_cnt,
        })

    recent_posts = [{
        "post_id": r[0],
        "title": r[1],
        "nickname": r[2] or "ㅇㅇ",
        "created_at": r[3].strftime("%m/%d %H:%M") if r[3] else "",
    } for r in recent_rows]

    first_post_id = prof[4] if (prof and len(prof) > 4) else None
    first_post_title = (prof[5] if (prof and len(prof) > 5) else "") or ""

    prof_span_days = max(1.0, (now_naive - first_at).total_seconds() / 86400.0) if first_at else 1.0
    prof_posts_per_day = round(total_seen / prof_span_days, 2)
    prof_active_days = max(1, int(prof_span_days))

    return {
        "author_code": acode,
        "latest_nickname": latest_nick,
        "is_ip": bool(re.match(r"^\d+\.\d+", acode)),
        "first_post_at": first_at.strftime("%Y-%m-%d %H:%M") if first_at else "-",
        "first_post_id": first_post_id,
        "first_post_title": first_post_title,
        "first_post_url": f"https://gall.dcinside.com/mgallery/board/view/?id=rescene1&no={first_post_id}" if first_post_id else "",
        "last_post_at": last_at.strftime("%Y-%m-%d %H:%M") if last_at else "-",
        "inactive_label": inact_label,
        "status": st,
        "total_posts_90d": cnt_90d or 0,
        "total_posts_seen": total_seen,
        "posts_per_day": prof_posts_per_day,
        "active_days": prof_active_days,
        "today_posts": today_posts or 0,
        "yesterday_posts": yesterday_posts or 0,
        "daily_counts": daily_counts,
        "today_member_si": today_member_si,
        "nicknames": nicknames,
        "recent_posts": recent_posts,
    }


PROFILE_BACKFILL_STATE = {
    "running": False,
    "done": False,
    "current_page": 0,
    "scanned_posts": 0,
    "updated_profiles": 0,
    "current_date": "",
    "min_post_id": 0,
    "error": "",
    "started_at": "",
    "finished_at": "",
}


def _profile_backfill_worker(resume_page: int = 0, resume_cutoff: int = 0):
    """목록 페이지만 고속 스캔(본문 미수집)하여 갤러리 개설~90일 전까지의 author_profiles & author_nickname_history 백필"""
    import threading
    from psycopg2.extras import execute_values
    from crawler import parse_list_page

    PROFILE_BACKFILL_STATE.update({
        "running": True,
        "done": False,
        "current_page": resume_page,
        "scanned_posts": 0,
        "updated_profiles": 0,
        "current_date": "",
        "min_post_id": 0,
        "error": "",
        "started_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
        "finished_at": "",
    })

    try:
        if resume_page > 0 and resume_cutoff > 0:
            page = resume_page
            cutoff_post_id = resume_cutoff
        else:
            # 1. 현재 dc_posts 기준으로 프로필/닉네임 이력 초기화 후 9월 이후 최소 post_id 확인
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("TRUNCATE author_profiles, author_nickname_sessions")
                    cur.execute("""
                        INSERT INTO author_profiles (author_code, latest_nickname, first_post_at, first_post_id, first_post_title, last_post_at, total_posts_seen, updated_at)
                        SELECT
                            author_code,
                            COALESCE((ARRAY_AGG(nickname ORDER BY created_at DESC))[1], 'ㅇㅇ'),
                            MIN(created_at),
                            (ARRAY_AGG(post_id ORDER BY created_at ASC, post_id ASC))[1],
                            COALESCE((ARRAY_AGG(title ORDER BY created_at ASC, post_id ASC))[1], ''),
                            MAX(created_at),
                            COUNT(*),
                            NOW()
                        FROM dc_posts
                        WHERE gallery_id = 'rescene1'
                          AND author_code IS NOT NULL
                          AND author_code != ''
                        GROUP BY author_code
                    """)
                    cur.execute("""
                        WITH ordered AS (
                            SELECT
                                author_code,
                                nickname,
                                created_at,
                                post_id,
                                CASE WHEN LAG(nickname) OVER (PARTITION BY author_code ORDER BY created_at ASC, post_id ASC) = nickname THEN 0 ELSE 1 END AS is_new
                            FROM dc_posts
                            WHERE gallery_id = 'rescene1'
                              AND author_code IS NOT NULL
                              AND author_code != ''
                              AND nickname IS NOT NULL
                              AND nickname != ''
                        ),
                        grouped AS (
                            SELECT
                                author_code,
                                nickname,
                                created_at,
                                SUM(is_new) OVER (PARTITION BY author_code ORDER BY created_at ASC, post_id ASC) AS grp
                            FROM ordered
                        )
                        INSERT INTO author_nickname_sessions (author_code, nickname, first_seen_at, last_seen_at, post_count)
                        SELECT author_code, nickname, MIN(created_at), MAX(created_at), COUNT(*)
                        FROM grouped
                        GROUP BY author_code, grp, nickname
                    """)
                    cur.execute("SELECT MIN(post_id) FROM dc_posts WHERE gallery_id = 'rescene1' AND created_at >= '2026-09-01'")
                    row = cur.fetchone()
                    cutoff_post_id = row[0] if (row and row[0]) else 999999999
                conn.commit()

            # 2. cutoff_post_id 근처 시작 페이지를 이진 탐색으로 빠르게 찾기
            lo, hi = 1, 15000
            start_page = 1
            while lo <= hi:
                mid = (lo + hi) // 2
                pts = parse_list_page("rescene1", page=mid)
                if not pts:
                    hi = mid - 1
                    continue
                top_id = pts[0][0]
                if top_id > cutoff_post_id:
                    start_page = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
                time.sleep(0.06)

            page = max(1, start_page - 2)
        seen_ids = set()
        prev_page_last_id = None
        consecutive_empty = 0
        consecutive_same = 0

        prof_buf = {}
        hist_events = []

        def flush_buffers():
            if not prof_buf and not hist_events:
                return
            with get_db() as conn:
                with conn.cursor() as cur:
                    if prof_buf:
                        p_rows = [(ac, v[0], v[1], v[4], v[5], v[2], v[3]) for ac, v in prof_buf.items()]
                        execute_values(cur, """
                            INSERT INTO author_profiles (author_code, latest_nickname, first_post_at, first_post_id, first_post_title, last_post_at, total_posts_seen, updated_at)
                            VALUES %s
                            ON CONFLICT (author_code) DO UPDATE SET
                                latest_nickname = CASE WHEN EXCLUDED.last_post_at >= COALESCE(author_profiles.last_post_at, EXCLUDED.last_post_at)
                                                       THEN EXCLUDED.latest_nickname ELSE author_profiles.latest_nickname END,
                                first_post_id = CASE WHEN author_profiles.first_post_at IS NULL OR EXCLUDED.first_post_at < author_profiles.first_post_at
                                                     THEN EXCLUDED.first_post_id ELSE COALESCE(author_profiles.first_post_id, EXCLUDED.first_post_id) END,
                                first_post_title = CASE WHEN author_profiles.first_post_at IS NULL OR EXCLUDED.first_post_at < author_profiles.first_post_at
                                                        THEN EXCLUDED.first_post_title ELSE COALESCE(NULLIF(author_profiles.first_post_title, ''), EXCLUDED.first_post_title) END,
                                first_post_at = LEAST(COALESCE(author_profiles.first_post_at, EXCLUDED.first_post_at), EXCLUDED.first_post_at),
                                last_post_at = GREATEST(COALESCE(author_profiles.last_post_at, EXCLUDED.last_post_at), EXCLUDED.last_post_at),
                                total_posts_seen = author_profiles.total_posts_seen + EXCLUDED.total_posts_seen,
                                updated_at = NOW();
                        """, p_rows, template="(%s, %s, %s, %s, %s, %s, %s, NOW())")
                        PROFILE_BACKFILL_STATE["updated_profiles"] += len(p_rows)
                    if hist_events:
                        acodes = list({ev[0] for ev in hist_events})
                        cur.execute("""
                            SELECT DISTINCT ON (author_code) session_id, author_code, nickname, first_seen_at, last_seen_at
                            FROM author_nickname_sessions
                            WHERE author_code = ANY(%s)
                            ORDER BY author_code, first_seen_at ASC, session_id ASC
                        """, (acodes,))
                        earliest_sess = {r[1]: {"sid": r[0], "nick": r[2], "first": r[3], "last": r[4]} for r in cur.fetchall()}

                        # 시간 역순(최신 -> 과거)으로 정렬하며 이전 닉네임 세션과 연속성 판별
                        hist_events.sort(key=lambda x: (x[2], x[3]), reverse=True)
                        updates = {}
                        inserts = []
                        for ac, nk, dt, _ in hist_events:
                            es = earliest_sess.get(ac)
                            if es and es["nick"] == nk:
                                if dt < es["first"]:
                                    es["first"] = dt
                                if es["sid"] is not None:
                                    prev_u = updates.get(es["sid"])
                                    if prev_u:
                                        prev_u[0] = min(prev_u[0], es["first"])
                                        prev_u[1] += 1
                                    else:
                                        updates[es["sid"]] = [es["first"], 1]
                                else:
                                    ins = inserts[es["idx"]]
                                    ins[2] = min(ins[2], dt)
                                    ins[4] += 1
                            else:
                                idx = len(inserts)
                                inserts.append([ac, nk, dt, dt, 1])
                                earliest_sess[ac] = {"sid": None, "nick": nk, "first": dt, "last": dt, "idx": idx}

                        for sid, (first_dt, cnt_inc) in updates.items():
                            cur.execute(
                                "UPDATE author_nickname_sessions SET first_seen_at = LEAST(first_seen_at, %s), post_count = post_count + %s WHERE session_id = %s",
                                (first_dt, cnt_inc, sid)
                            )
                        if inserts:
                            execute_values(
                                cur,
                                "INSERT INTO author_nickname_sessions (author_code, nickname, first_seen_at, last_seen_at, post_count) VALUES %s",
                                [tuple(x) for x in inserts]
                            )
                conn.commit()
            prof_buf.clear()
            hist_events.clear()

        while True:
            posts = parse_list_page("rescene1", page=page)
            if not posts:
                consecutive_empty += 1
                if consecutive_empty >= 5:
                    break
                page += 1
                time.sleep(0.3)
                continue

            page_last_id = posts[-1][0]
            if prev_page_last_id is not None and page_last_id == prev_page_last_id:
                consecutive_same += 1
                if consecutive_same >= 3:
                    break
                page += 1
                time.sleep(0.12)
                continue
            consecutive_same = 0
            prev_page_last_id = page_last_id

            fresh_posts = [p for p in posts if p[0] < cutoff_post_id and p[0] not in seen_ids]
            if not fresh_posts:
                page += 1
                time.sleep(0.05)
                continue

            consecutive_empty = 0
            for p in fresh_posts:
                seen_ids.add(p[0])
            PROFILE_BACKFILL_STATE["current_page"] = page
            PROFILE_BACKFILL_STATE["min_post_id"] = posts[-1][0]
            PROFILE_BACKFILL_STATE["current_date"] = fresh_posts[-1][6].strftime("%Y-%m-%d %H:%M")

            for p in fresh_posts:
                pid, _, tit, _, nick, acode, dt = p
                PROFILE_BACKFILL_STATE["scanned_posts"] += 1
                if not acode or not dt:
                    continue
                nick_clean = (nick or "ㅇㅇ").replace("\x00", "").strip()[:100]
                tit_clean = (tit or "").replace("\x00", "").strip()[:300]
                cur_p = prof_buf.get(acode)
                if not cur_p:
                    prof_buf[acode] = [nick_clean, dt, dt, 1, pid, tit_clean]
                else:
                    if dt < cur_p[1]:
                        cur_p[1] = dt
                        cur_p[4] = pid
                        cur_p[5] = tit_clean
                    if dt >= cur_p[2]:
                        cur_p[2] = dt
                        cur_p[0] = nick_clean
                    cur_p[3] += 1

                if nick_clean:
                    hist_events.append((acode, nick_clean, dt, pid))

            if page % 15 == 0:
                flush_buffers()

            page += 1
            time.sleep(0.05)

        flush_buffers()
        PROFILE_BACKFILL_STATE["done"] = True
    except Exception as e:
        PROFILE_BACKFILL_STATE["error"] = str(e)
    finally:
        PROFILE_BACKFILL_STATE["running"] = False
        PROFILE_BACKFILL_STATE["finished_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


@app.post("/api/admin/profile-backfill/start")
def admin_start_profile_backfill(
    request: Request,
    resume_page: int = Query(0, ge=0),
    resume_cutoff: int = Query(0, ge=0),
):
    """관리자 전용: 전 기간 작성자 프로필 목록 고속 백필 시작"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    if PROFILE_BACKFILL_STATE["running"]:
        return {"success": True, "already_running": True, "state": PROFILE_BACKFILL_STATE}
    import threading
    t = threading.Thread(target=_profile_backfill_worker, args=(resume_page, resume_cutoff), daemon=True)
    t.start()
    return {"success": True, "started": True, "state": PROFILE_BACKFILL_STATE}


@app.get("/api/admin/profile-backfill/status")
def admin_profile_backfill_status(request: Request):
    """관리자 전용: 전 기간 작성자 프로필 고속 백필 진행 상태 조회"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    return PROFILE_BACKFILL_STATE


@app.post("/api/admin/sessions/merge-duplicates")
def admin_merge_duplicate_sessions(request: Request):
    """관리자 전용: 중첩되거나 연속된 동일 닉네임 세션을 재스캔 없이 병합 정리"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    merged_deleted = 0
    affected_authors = 0

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT author_code
                FROM author_nickname_sessions
                GROUP BY author_code, nickname
                HAVING COUNT(*) > 1
            """)
            cand_codes = list({r[0] for r in cur.fetchall()})

            if cand_codes:
                cur.execute("""
                    SELECT session_id, author_code, nickname, first_seen_at, last_seen_at, post_count
                    FROM author_nickname_sessions
                    WHERE author_code = ANY(%s)
                    ORDER BY author_code, first_seen_at ASC, last_seen_at ASC, session_id ASC
                """, (cand_codes,))
                by_code = {}
                for sid, ac, nk, f_dt, l_dt, cnt in cur.fetchall():
                    by_code.setdefault(ac, []).append({
                        "sid": sid, "nick": nk, "first": f_dt, "last": l_dt, "cnt": cnt
                    })

                delete_ids = []
                update_rows = []

                for ac, slist in by_code.items():
                    # 1. 다른 큰 동일 닉네임 구간 안에 완전히 포함된(백필 타이밍 충돌로 생긴) 1~2건 조각 흡수
                    absorbed = set()
                    for i, outer in enumerate(slist):
                        if outer["sid"] in absorbed:
                            continue
                        for j, inner in enumerate(slist):
                            if i == j or inner["sid"] in absorbed:
                                continue
                            if outer["nick"] == inner["nick"] and outer["first"] <= inner["first"] and inner["last"] <= outer["last"]:
                                outer["cnt"] += inner["cnt"]
                                absorbed.add(inner["sid"])
                                delete_ids.append(inner["sid"])

                    rem = [s for s in slist if s["sid"] not in absorbed]
                    # 2. 시간순 인접한 동일 닉네임 세션 병합
                    merged = []
                    for s in rem:
                        if merged and merged[-1]["nick"] == s["nick"]:
                            merged[-1]["first"] = min(merged[-1]["first"], s["first"])
                            merged[-1]["last"] = max(merged[-1]["last"], s["last"])
                            merged[-1]["cnt"] += s["cnt"]
                            delete_ids.append(s["sid"])
                        else:
                            merged.append(s)

                    if len(merged) < len(slist):
                        affected_authors += 1
                        for m in merged:
                            update_rows.append((m["first"], m["last"], m["cnt"], m["sid"]))

                for f_dt, l_dt, cnt, sid in update_rows:
                    cur.execute(
                        "UPDATE author_nickname_sessions SET first_seen_at = %s, last_seen_at = %s, post_count = %s WHERE session_id = %s",
                        (f_dt, l_dt, cnt, sid)
                    )
                if delete_ids:
                    cur.execute("DELETE FROM author_nickname_sessions WHERE session_id = ANY(%s)", (delete_ids,))
                    merged_deleted = len(delete_ids)
        conn.commit()

    return {
        "success": True,
        "affected_authors": affected_authors,
        "merged_deleted_sessions": merged_deleted,
    }


@app.get("/api/admin/author-code-words")
def admin_author_code_words(request: Request):
    """관리자 전용: 저장된 식별코드 중 '영문 단어 + 숫자 4자리' 형식에서 영문 단어 부분만 집계(삭제글 포함)"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT lower(substring(author_code from '^([A-Za-z]+)[0-9]{4}$')) AS word,
                       COUNT(DISTINCT author_code) AS code_count
                FROM dc_posts
                WHERE author_code ~ '^[A-Za-z]+[0-9]{4}$'
                GROUP BY 1
                ORDER BY 1
            """)
            rows = cur.fetchall()
    return {"words": [{"word": r[0], "code_count": r[1]} for r in rows], "total": len(rows)}


# ==================== Discord Webhook Endpoints ====================

@app.post("/api/discord/subscribe")
async def discord_subscribe(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "잘못된 요청 형식입니다."}, status_code=400)

    url = (body.get("webhook_url") or "").strip()
    channel_name = (body.get("channel_name") or "").strip()

    if not url:
        return JSONResponse({"success": False, "message": "디스코드 웹훅 URL을 입력해주세요."}, status_code=400)

    if not validate_webhook_url(url):
        return JSONResponse({
            "success": False,
            "message": "올바른 디스코드 웹훅 URL 형식이 아닙니다.\n(https://discord.com/api/webhooks/...)"
        }, status_code=400)

    # 1. 즉시 디스코드로 연결 테스트 전송
    ok, test_msg = send_test_webhook(url, channel_name)
    if not ok:
        return JSONResponse({
            "success": False,
            "message": f"웹훅 전송에 실패했습니다: {test_msg}\nURL이 올바른지 확인해주세요."
        }, status_code=400)

    # 2. DB 저장 (이미 등록된 URL이면 활성화 및 채널명 업데이트)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO discord_webhooks (gallery_id, webhook_url, channel_name, is_active, created_at, last_sent_at)
                VALUES ('rescene1', %s, %s, TRUE, NOW(), NOW())
                ON CONFLICT (webhook_url)
                DO UPDATE SET
                    is_active = TRUE,
                    channel_name = COALESCE(NULLIF(EXCLUDED.channel_name, ''), discord_webhooks.channel_name),
                    last_sent_at = NOW()
                RETURNING webhook_id;
            """, (url, channel_name))
            wh_id = cur.fetchone()[0]
        conn.commit()

    return {
        "success": True,
        "message": "디스코드 웹훅이 성공적으로 등록되었습니다! 디스코드 채널에서 환영 메시지를 확인해보세요."
    }


@app.post("/api/discord/unsubscribe")
async def discord_unsubscribe(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"success": False, "message": "잘못된 요청 형식입니다."}, status_code=400)

    url = (body.get("webhook_url") or "").strip()
    if not url:
        return JSONResponse({"success": False, "message": "해제할 디스코드 웹훅 URL을 입력해주세요."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM discord_webhooks WHERE webhook_url = %s", (url,))
            deleted = cur.rowcount
        conn.commit()

    if deleted > 0:
        return {"success": True, "message": "디스코드 웹훅 알림 연동이 성공적으로 해제(삭제)되었습니다."}
    return JSONResponse({"success": False, "message": "등록 내역에 존재하지 않는 웹훅 URL입니다."}, status_code=404)



@app.get("/api/admin/webhooks")
def admin_get_webhooks(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT webhook_id, webhook_url, channel_name, is_active, created_at, last_sent_at
                FROM discord_webhooks
                WHERE gallery_id = 'rescene1'
                ORDER BY created_at DESC;
            """)
            rows = cur.fetchall()

    webhooks = []
    for r in rows:
        wh_url = r[1]
        parts = wh_url.split("/")
        masked_url = "/".join(parts[:-1]) + "/••••••••" if len(parts) >= 6 else wh_url

        webhooks.append({
            "webhook_id": r[0],
            "masked_url": masked_url,
            "channel_name": r[2] or "이름 없음",
            "is_active": bool(r[3]),
            "created_at": r[4].strftime("%m/%d %H:%M") if r[4] else "",
            "last_sent_at": r[5].strftime("%m/%d %H:%M") if r[5] else "전송 기록 없음",
        })

    active_count = sum(1 for w in webhooks if w["is_active"])
    return {"webhooks": webhooks, "total_count": len(webhooks), "active_count": active_count}


@app.get("/api/admin/traffic")
def admin_get_traffic(request: Request, days: int = Query(14, ge=1, le=90)):
    """관리자 전용: 일별 사이트 조회수, 고유 방문자(IP), 접속 IP 상세 내역 조회"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    today_kst = datetime.now(KST).date()
    yesterday_kst = today_kst - timedelta(days=1)
    start_date = today_kst - timedelta(days=days - 1)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT stat_date, page_views, unique_visitors, search_views, content_views
                FROM site_daily_stats
                WHERE stat_date >= %s
                ORDER BY stat_date ASC
            """, (start_date,))
            rows = cur.fetchall()

            cur.execute("""
                SELECT
                    COALESCE(SUM(page_views), 0),
                    COALESCE(SUM(unique_visitors), 0),
                    COALESCE(SUM(search_views), 0),
                    COALESCE(SUM(content_views), 0)
                FROM site_daily_stats
            """)
            tot_pv, tot_uv, tot_sv, tot_cv = cur.fetchone()

            cur.execute("""
                SELECT COUNT(DISTINCT ip_address)
                FROM site_daily_visitors
                WHERE stat_date >= %s AND ip_address != ''
            """, (start_date,))
            period_unique_ips = cur.fetchone()[0]

            cur.execute("""
                SELECT stat_date, ip_address, hit_count, search_count, content_count, user_agent, country, created_at, last_seen_at
                FROM site_daily_visitors
                WHERE stat_date >= %s
                ORDER BY last_seen_at DESC
                LIMIT 150
            """, (start_date,))
            ip_rows = cur.fetchall()

            # 국가 코드가 비어있는 기존 IP들은 배치로 한 번만 조회 후 DB에 캐싱
            unresolved_ips = [r[1] for r in ip_rows if not (r[6] or "").strip() and r[1]]
            resolved_map = resolve_ip_countries_batch(unresolved_ips) if unresolved_ips else {}
            if resolved_map:
                for ip_addr, cc in resolved_map.items():
                    if cc:
                        cur.execute(
                            "UPDATE site_daily_visitors SET country = %s WHERE ip_address = %s AND country = ''",
                            (cc, ip_addr)
                        )
                conn.commit()

    row_map = {
        r[0]: {
            "page_views": r[1],
            "unique_visitors": r[2],
            "search_views": r[3],
            "content_views": r[4],
        }
        for r in rows
    }

    daily = []
    period_pv = 0
    for i in range(days):
        d = start_date + timedelta(days=i)
        info = row_map.get(d, {"page_views": 0, "unique_visitors": 0, "search_views": 0, "content_views": 0})
        period_pv += info["page_views"]
        daily.append({
            "date": d.strftime("%Y-%m-%d"),
            "label": d.strftime("%m/%d"),
            "page_views": info["page_views"],
            "unique_visitors": info["unique_visitors"],
            "search_views": info["search_views"],
            "content_views": info["content_views"],
        })

    visitors = []
    real_today_views = 0
    real_today_ips = set()
    real_period_ips = set()
    for vr in ip_rows:
        s_date, ip_addr, hits, searches, contents, ua_str, country_code, first_dt, last_dt = vr
        cc = (country_code or resolved_map.get(ip_addr, "")).strip().upper()
        ua_l = (ua_str or "").lower()
        if "mobile" in ua_l or "android" in ua_l or "iphone" in ua_l:
            device = "모바일"
        elif ua_str:
            device = "PC"
        else:
            device = "-"

        is_bot_ua = bool(BOT_UA_RE.search(ua_str or "")) or (
            bool(SPOOF_BOT_UA_RE.search(ua_str or "")) and searches == 0 and contents == 0
        )
        is_real = (not is_bot_ua) and (cc == "KR" or searches > 0 or contents > 0)

        if is_real:
            real_period_ips.add(ip_addr)
            if s_date == today_kst:
                real_today_views += hits
                real_today_ips.add(ip_addr)

        visitors.append({
            "date": s_date.strftime("%m/%d"),
            "ip": ip_addr,
            "country": cc or "-",
            "is_real": is_real,
            "hit_count": hits,
            "search_count": searches,
            "content_count": contents,
            "device": device,
            "user_agent": (ua_str or "")[:90],
            "first_seen": first_dt.strftime("%m/%d %H:%M") if first_dt else "",
            "last_seen": last_dt.strftime("%m/%d %H:%M:%S") if last_dt else "",
        })

    today_info = row_map.get(today_kst, {"page_views": 0, "unique_visitors": 0, "search_views": 0, "content_views": 0})
    yest_info = row_map.get(yesterday_kst, {"page_views": 0, "unique_visitors": 0, "search_views": 0, "content_views": 0})

    return {
        "days": days,
        "summary": {
            "today_views": today_info["page_views"],
            "today_visitors": today_info["unique_visitors"],
            "real_today_views": real_today_views,
            "real_today_visitors": len(real_today_ips),
            "yesterday_views": yest_info["page_views"],
            "yesterday_visitors": yest_info["unique_visitors"],
            "total_views": tot_pv,
            "total_searches": tot_sv,
            "total_content_views": tot_cv,
            "period_unique_ips": period_unique_ips,
            "real_period_unique_ips": len(real_period_ips),
            "avg_daily_views": round(period_pv / days, 1),
        },
        "daily": daily,
        "visitors": visitors,
    }


@app.post("/api/admin/webhooks/status")
async def admin_update_webhook_status(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    wh_id = body.get("webhook_id")
    is_active = body.get("is_active")
    if wh_id is None or is_active is None:
        return JSONResponse({"success": False, "message": "잘못된 요청입니다."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE discord_webhooks SET is_active = %s WHERE webhook_id = %s", (bool(is_active), int(wh_id)))
        conn.commit()
    return {"success": True}


@app.post("/api/admin/webhooks/delete")
async def admin_delete_webhook(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    wh_id = body.get("webhook_id")
    if not wh_id:
        return JSONResponse({"success": False, "message": "webhook_id가 필요합니다."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM discord_webhooks WHERE webhook_id = %s", (int(wh_id),))
        conn.commit()
    return {"success": True}


@app.post("/api/admin/webhooks/test")
async def admin_test_webhook(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    wh_id = body.get("webhook_id")
    if not wh_id:
        return JSONResponse({"success": False, "message": "webhook_id가 필요합니다."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT webhook_url, channel_name FROM discord_webhooks WHERE webhook_id = %s", (int(wh_id),))
            row = cur.fetchone()

    if not row:
        return JSONResponse({"success": False, "message": "해당 웹훅을 찾을 수 없습니다."}, status_code=404)

    ok, msg = send_test_webhook(row[0], row[1])
    if ok:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE discord_webhooks SET last_sent_at = NOW() WHERE webhook_id = %s", (int(wh_id),))
            conn.commit()
        return {"success": True, "message": "테스트 알림을 성공적으로 발송했습니다."}
    return JSONResponse({"success": False, "message": msg}, status_code=400)


# ==================== 관리자 삭제글 증거 보관함 (Deleted Posts Archive) ====================

@app.get("/api/admin/deleted-posts")
def admin_get_deleted_posts(
    request: Request,
    q: Optional[str] = Query(None),
    target: str = Query("all"),
    sort: str = Query("deleted_desc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100)
):
    """관리자 전용: 디시인사이드에서 삭제 감지되거나 숨김 처리된 게시글 원문 증거 보관함 조회"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")

    keyword = (q or "").strip()
    offset = (page - 1) * page_size
    where_clauses = ["is_deleted = TRUE"]
    params = []

    if keyword:
        terms, op = parse_search_terms(keyword)
        valid_terms = [t for t in terms if len(t) >= 1]
        if valid_terms:
            if target == "all":
                sub_clauses = []
                for term in valid_terms:
                    pattern = f"%{term}%"
                    term_parts = [
                        "title ILIKE %s",
                        "content ILIKE %s",
                        "regexp_replace(title, '[.,/·•_~-]', '', 'g') ILIKE %s",
                        "regexp_replace(content, '[.,/·•_~-]', '', 'g') ILIKE %s",
                        "nickname ILIKE %s",
                        "author_code ILIKE %s",
                    ]
                    params.extend([pattern, pattern, pattern, pattern, pattern, pattern])
                    if term.isdigit():
                        term_parts.append("post_id = %s")
                        params.append(int(term))
                    sub_clauses.append(f"({' OR '.join(term_parts)})")
                if len(sub_clauses) == 1:
                    where_clauses.append(sub_clauses[0])
                else:
                    where_clauses.append(f"({f' {op} '.join(sub_clauses)})")
            elif target == "post_id" and keyword.isdigit():
                where_clauses.append("post_id = %s")
                params.append(int(keyword))
            else:
                cond, p = build_search_filter(valid_terms, op, target, dot_tolerant=True)
                if cond:
                    where_clauses.append(cond)
                    params.extend(p)

    where_sql = "WHERE " + " AND ".join(where_clauses)

    order_map = {
        "deleted_desc": "COALESCE(deleted_at, created_at) DESC, post_id DESC",
        "deleted_asc": "COALESCE(deleted_at, created_at) ASC, post_id ASC",
        "created_desc": "created_at DESC, post_id DESC",
        "created_asc": "created_at ASC, post_id ASC",
    }
    order_sql = order_map.get(sort, order_map["deleted_desc"])

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM dc_posts {where_sql}", params)
            total_count = cur.fetchone()[0]

            cur.execute(f"""
                SELECT post_id, gallery_id, title, content, nickname, author_code, created_at, deleted_at
                FROM dc_posts
                {where_sql}
                ORDER BY {order_sql}
                LIMIT %s OFFSET %s
            """, params + [page_size, offset])
            rows = cur.fetchall()

    terms, _ = parse_search_terms(keyword) if keyword else ([], "AND")
    highlight_kws = [t for t in terms if len(t) >= 2]

    items = []
    for r in rows:
        p_id, gall, title, content, nick, code, created_dt, deleted_dt = r
        raw_content = "" if (not content or content.strip() == "__EMPTY__") else content
        items.append({
            "post_id": p_id,
            "url": f"https://gall.dcinside.com/mgallery/board/view/?id={gall}&no={p_id}",
            "title": highlight_keywords_in_text(title, highlight_kws),
            "raw_title": title,
            "full_content": highlight_keywords_in_text(raw_content, highlight_kws),
            "has_content": bool(raw_content.strip()),
            "nickname": nick or "ㅇㅇ",
            "author_code": code or "",
            "created_at": created_dt.strftime("%Y-%m-%d %H:%M:%S") if created_dt else "",
            "deleted_at": deleted_dt.strftime("%Y-%m-%d %H:%M:%S") if deleted_dt else "수동/감지됨",
        })

    return {
        "results": items,
        "posts": items,
        "total_count": total_count,
        "page": page,
        "has_next": (offset + page_size) < total_count
    }


@app.post("/api/admin/deleted-posts/mark")
async def admin_mark_post_deleted(request: Request):
    """관리자 전용: 특정 글 번호(post_id)를 즉시 삭제 보관함으로 이동(블라인드)하거나 디시 삭제 여부 실시간 점검"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    raw_id = str(body.get("post_id") or "").strip()
    mode = (body.get("mode") or "force").strip()  # 'force' (즉시 보관함 이동) or 'check' (디시 확인 후 삭제시 이동)

    if not raw_id.isdigit():
        return JSONResponse({"success": False, "message": "올바른 게시글 번호(숫자)를 입력해 주세요."}, status_code=400)

    pid = int(raw_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT post_id, gallery_id, title, is_deleted FROM dc_posts WHERE post_id = %s", (pid,))
            row = cur.fetchone()
            if not row:
                return JSONResponse({"success": False, "message": f"DB에 #{pid}번 게시글이 존재하지 않습니다."}, status_code=404)

            _, gall, title, already_del = row
            if already_del:
                return {"success": True, "already_deleted": True, "message": f"#{pid}번 글은 이미 삭제글 보관함에 있습니다."}

            if mode == "check":
                dc_del = check_dc_post_deleted(gall, pid)
                if dc_del is False:
                    return {"success": False, "alive": True, "message": f"#{pid}번 글은 현재 디시인사이드에 정상 존재합니다."}
                elif dc_del is None:
                    return {"success": False, "message": "디시인사이드 서버 응답 지연으로 확인하지 못했습니다."}

            now_naive = datetime.now(KST).replace(tzinfo=None)
            cur.execute("""
                UPDATE dc_posts
                SET is_deleted = TRUE,
                    deleted_at = %s,
                    last_checked_at = %s
                WHERE post_id = %s
            """, (now_naive, now_naive, pid))
        conn.commit()

    return {
        "success": True,
        "is_deleted": True,
        "post_id": pid,
        "message": f"#{pid} ('{title[:20]}') 게시글을 일반 뷰에서 숨기고 삭제글 보관함으로 이동했습니다."
    }


@app.post("/api/admin/deleted-posts/restore")
async def admin_restore_deleted_post(request: Request):
    """관리자 전용: 삭제글 보관함에 있는 게시글을 일반 검색 목록으로 복구"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = await request.json()
    pid = body.get("post_id")
    if not pid:
        return JSONResponse({"success": False, "message": "post_id가 필요합니다."}, status_code=400)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE dc_posts
                SET is_deleted = FALSE,
                    deleted_at = NULL
                WHERE post_id = %s
            """, (int(pid),))
        conn.commit()
    return {"success": True, "message": f"#{pid}번 게시글을 일반 검색 목록으로 복구했습니다."}


# ==================== 최근 N만 건 삭제글 일괄 고속 스캔 ====================
DELETED_SCAN_STATE = {
    "is_running": False,
    "stop_requested": False,
    "phase": "idle",
    "target_count": 100000,
    "min_post_id": 0,
    "max_post_id": 0,
    "scanned_pages": 0,
    "live_ids_found": 0,
    "candidates_found": 0,
    "verified_checked": 0,
    "verified_deleted": 0,
    "verified_alive": 0,
    "verified_unknown": 0,
    "started_at": None,
    "finished_at": None,
    "message": "",
}
_DELETED_SCAN_LOCK = threading.Lock()


def _fetch_dc_list_ids(gallery_id: str, page: int) -> list[int]:
    url = f"https://gall.dcinside.com/mgallery/board/lists/?id={gallery_id}&list_num=100&page={page}"
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": UA_PC, "Accept-Language": "ko-KR,ko;q=0.9"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                h = resp.read().decode("utf-8", errors="ignore")
            rows = re.findall(r'<tr class="ub-content us-post[^"]*" data-no="(\d+)"(.*?)</tr>', h, re.DOTALL)
            ids = []
            for no, body in rows:
                if "icon_notice" in body:
                    continue
                ids.append(int(no))
            if ids:
                return ids
        except Exception:
            pass
        if attempt == 0:
            time.sleep(1.2)
    return []


def _run_deleted_scan_worker(limit: int = 100000):
    global DELETED_SCAN_STATE
    gallery_id = "rescene1"
    try:
        DELETED_SCAN_STATE["phase"] = "loading_db"
        DELETED_SCAN_STATE["message"] = f"최근 {limit:,}개 미삭제 게시글 번호를 DB에서 불러오는 중..."

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT post_id
                    FROM dc_posts
                    WHERE gallery_id = %s AND is_deleted = FALSE
                    ORDER BY post_id DESC
                    LIMIT %s
                    """,
                    (gallery_id, limit),
                )
                db_ids = [int(r[0]) for r in cur.fetchall()]

        if not db_ids:
            DELETED_SCAN_STATE["phase"] = "done"
            DELETED_SCAN_STATE["message"] = "스캔할 미삭제 게시글이 없습니다."
            return

        db_id_set = set(db_ids)
        min_pid = min(db_ids)
        max_pid = max(db_ids)
        DELETED_SCAN_STATE["min_post_id"] = min_pid
        DELETED_SCAN_STATE["max_post_id"] = max_pid
        DELETED_SCAN_STATE["phase"] = "scanning_list"
        DELETED_SCAN_STATE["message"] = f"1단계: 디시 목록 대조 중 (#{min_pid:,} ~ #{max_pid:,})..."

        live_ids = set()
        page = 1
        max_pages = max(1200, (limit // 80) + 150)
        consecutive_empty = 0

        # 1단계: 디시 일시 차단을 피하기 위해 crawler.py와 동일한 순차(1요청씩) 안전 페이징 사용
        while page <= max_pages and not DELETED_SCAN_STATE["stop_requested"]:
            ids = _fetch_dc_list_ids(gallery_id, page)
            DELETED_SCAN_STATE["scanned_pages"] = page

            if not ids:
                consecutive_empty += 1
                DELETED_SCAN_STATE["message"] = f"1단계: {page}p 응답 지연/일시 차단 감지 — 5초 대기 후 재시도 ({consecutive_empty}/3)..."
                time.sleep(5.0)
                ids = _fetch_dc_list_ids(gallery_id, page)
                if not ids:
                    if consecutive_empty >= 3:
                        DELETED_SCAN_STATE["phase"] = "error"
                        DELETED_SCAN_STATE["message"] = (
                            f"디시 목록 응답이 일시 차단되어 {page}p에서 스캔을 안전 중단했습니다. "
                            f"(생존 확인 {len(live_ids):,}건) — 1~2분 뒤 다시 시도해 주세요."
                        )
                        return
                    page += 1
                    continue

            consecutive_empty = 0
            live_ids.update(ids)
            DELETED_SCAN_STATE["live_ids_found"] = len(live_ids)
            DELETED_SCAN_STATE["message"] = (
                f"1단계: 디시 목록 대조 중 ({page:,}p · 생존 확인 {len(live_ids):,}건)"
            )

            # 단발성 과거 글번호(#688624 등)에 낚이지 않도록 페이지 내 80% 이상이 min_pid 미만일 때만 종료
            below_ratio = sum(1 for x in ids if x < min_pid) / len(ids)
            if below_ratio >= 0.8:
                break

            page += 1
            time.sleep(0.18)

        if DELETED_SCAN_STATE["stop_requested"]:
            DELETED_SCAN_STATE["phase"] = "done"
            DELETED_SCAN_STATE["message"] = "관리자 요청으로 스캔이 중단되었습니다."
            return

        # 안전장치: 1단계 목록 수집이 비정상적으로 적으면(30% 미만) 2단계 폭주 방지
        if len(live_ids) < int(len(db_ids) * 0.3):
            DELETED_SCAN_STATE["phase"] = "error"
            DELETED_SCAN_STATE["message"] = (
                f"1단계 목록 수집량이 비정상적으로 적어(생존 확인 {len(live_ids):,}건 / 대상 {len(db_ids):,}건) "
                "오작동 방지를 위해 2단계를 중단했습니다. 1~2분 뒤 다시 시도해 주세요."
            )
            return

        candidates = sorted(db_id_set - live_ids, reverse=True)
        DELETED_SCAN_STATE["candidates_found"] = len(candidates)
        DELETED_SCAN_STATE["phase"] = "verifying"
        DELETED_SCAN_STATE["message"] = f"2단계: 삭제 후보 {len(candidates):,}건 원문 정밀 검증 중..."

        if candidates:
            chunk_size = 20
            for i in range(0, len(candidates), chunk_size):
                if DELETED_SCAN_STATE["stop_requested"]:
                    break
                chunk = candidates[i : i + chunk_size]
                checks = []
                for pid in chunk:
                    if DELETED_SCAN_STATE["stop_requested"]:
                        break
                    res = check_dc_post_deleted(gallery_id, pid, timeout=5)
                    if res is None:
                        time.sleep(2.0)
                        res = check_dc_post_deleted(gallery_id, pid, timeout=6)
                    checks.append((pid, res))
                    time.sleep(0.22)

                confirmed_deleted = [pid for pid, res in checks if res is True]
                confirmed_alive = [pid for pid, res in checks if res is False]
                still_unknown = sum(1 for _, res in checks if res is None)
                now_naive = datetime.now(KST).replace(tzinfo=None)

                if confirmed_deleted or confirmed_alive:
                    with get_db() as conn:
                        with conn.cursor() as cur:
                            if confirmed_deleted:
                                cur.execute(
                                    """
                                    UPDATE dc_posts
                                    SET is_deleted = TRUE,
                                        deleted_at = %s,
                                        last_checked_at = %s
                                    WHERE post_id = ANY(%s) AND is_deleted = FALSE
                                    """,
                                    (now_naive, now_naive, confirmed_deleted),
                                )
                            if confirmed_alive:
                                cur.execute(
                                    """
                                    UPDATE dc_posts
                                    SET last_checked_at = %s
                                    WHERE post_id = ANY(%s)
                                    """,
                                    (now_naive, confirmed_alive),
                                )
                        conn.commit()

                DELETED_SCAN_STATE["verified_checked"] += len(checks)
                DELETED_SCAN_STATE["verified_deleted"] += len(confirmed_deleted)
                DELETED_SCAN_STATE["verified_alive"] += len(confirmed_alive)
                DELETED_SCAN_STATE["verified_unknown"] += still_unknown
                DELETED_SCAN_STATE["message"] = (
                    f"2단계: 검증 {DELETED_SCAN_STATE['verified_checked']:,}/{len(candidates):,}건 · "
                    f"삭제 확정 {DELETED_SCAN_STATE['verified_deleted']:,}건 "
                    f"(생존 {DELETED_SCAN_STATE['verified_alive']:,} / 보류 {DELETED_SCAN_STATE['verified_unknown']:,})"
                )

        DELETED_SCAN_STATE["phase"] = "done"
        if DELETED_SCAN_STATE["stop_requested"]:
            DELETED_SCAN_STATE["message"] = (
                f"스캔 중단됨 (검증 {DELETED_SCAN_STATE['verified_checked']:,}건 중 "
                f"삭제 확정 {DELETED_SCAN_STATE['verified_deleted']:,}건 보관함 이동 완료)"
            )
        else:
            DELETED_SCAN_STATE["message"] = (
                f"스캔 완료! 최근 {len(db_ids):,}건 중 삭제 확정 "
                f"{DELETED_SCAN_STATE['verified_deleted']:,}건을 삭제글 보관함으로 이동했습니다."
            )
    except Exception as e:
        DELETED_SCAN_STATE["phase"] = "error"
        DELETED_SCAN_STATE["message"] = f"스캔 중 오류 발생: {e}"
    finally:
        DELETED_SCAN_STATE["is_running"] = False
        DELETED_SCAN_STATE["finished_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


def _fetch_gallog_rescene_ids(author_code: str, page: int) -> tuple[str, list[int]]:
    """
    갤로그 공개 게시글 목록 1페이지에서 rescene1 글번호 추출.
    returns (status, ids) where status in ('ok', 'private', 'empty', 'error')
    """
    url = f"https://gallog.dcinside.com/{urllib.parse.quote(author_code)}/posting?p={page}"
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": UA_PC, "Accept-Language": "ko-KR,ko;q=0.9"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                h = resp.read().decode("utf-8", errors="ignore")
            if "비공개" in h and "cont_box" not in h:
                return ("private", [])
            if "cont_box" not in h and "gallog_cont" not in h:
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                return ("error", [])
            all_links = re.findall(r'board/view/?\?id=([^&"\']+)(?:&amp;|&)no=(\d+)', h)
            if not all_links:
                return ("empty", [])
            rescene_ids = [int(no) for gid, no in all_links if gid == "rescene1"]
            return ("ok", rescene_ids)
        except Exception:
            if attempt == 0:
                time.sleep(1.5)
    return ("error", [])


def _run_author_deleted_scan_worker(author_code: str, direct: bool = False):
    """특정 식별코드(author_code)의 90일 미삭제 글 전체를 전수조사 (direct=True면 갤로그 생략·완장삭제 포함 100% 직접 검증)"""
    global DELETED_SCAN_STATE
    gallery_id = "rescene1"
    acode = author_code.strip()
    try:
        DELETED_SCAN_STATE["phase"] = "loading_db"
        DELETED_SCAN_STATE["message"] = f"[{acode}] DB에서 미삭제 게시글 목록을 불러오는 중..."

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT post_id
                    FROM dc_posts
                    WHERE gallery_id = %s AND author_code = %s AND is_deleted = FALSE
                    ORDER BY post_id DESC
                    """,
                    (gallery_id, acode),
                )
                db_ids = [int(r[0]) for r in cur.fetchall()]

        if not db_ids:
            DELETED_SCAN_STATE["phase"] = "done"
            DELETED_SCAN_STATE["message"] = f"[{acode}] 스캔할 미삭제 게시글이 없습니다."
            return

        db_id_set = set(db_ids)
        min_pid = min(db_ids)
        max_pid = max(db_ids)
        DELETED_SCAN_STATE["target_count"] = len(db_ids)
        DELETED_SCAN_STATE["min_post_id"] = min_pid
        DELETED_SCAN_STATE["max_post_id"] = max_pid

        is_ip = bool(re.match(r"^\d+\.\d+", acode))
        live_ids = set()
        use_gallog = (not is_ip) and (not direct)

        if use_gallog:
            DELETED_SCAN_STATE["phase"] = "scanning_list"
            DELETED_SCAN_STATE["message"] = f"[{acode}] 1단계: 갤로그 생존 목록 스캔 중 (대상 {len(db_ids):,}건)..."
            page = 1
            max_pages = 1500
            consecutive_err = 0
            past_min_pages = 0

            while page <= max_pages and not DELETED_SCAN_STATE["stop_requested"]:
                status, ids = _fetch_gallog_rescene_ids(acode, page)
                DELETED_SCAN_STATE["scanned_pages"] = page
                if status == "private":
                    use_gallog = False
                    DELETED_SCAN_STATE["message"] = f"[{acode}] 비공개 갤로그 감지 — 개별 원문 검증 모드로 전환합니다..."
                    break
                if status == "empty":
                    break
                if status == "error":
                    consecutive_err += 1
                    if consecutive_err >= 3:
                        DELETED_SCAN_STATE["phase"] = "error"
                        DELETED_SCAN_STATE["message"] = f"[{acode}] 갤로그 응답 지연/차단으로 {page}p에서 안전 중단했습니다."
                        return
                    time.sleep(5.0)
                    continue

                consecutive_err = 0
                if ids:
                    live_ids.update(ids)
                    DELETED_SCAN_STATE["live_ids_found"] = len(live_ids)
                    if max(ids) < min_pid:
                        past_min_pages += 1
                        if past_min_pages >= 2:
                            break
                DELETED_SCAN_STATE["message"] = (
                    f"[{acode}] 1단계: 갤로그 스캔 중 ({page:,}p · 생존 확인 {len(live_ids):,}건 / 대상 {len(db_ids):,}건)"
                )
                page += 1
                time.sleep(1.1)

        if DELETED_SCAN_STATE["stop_requested"]:
            DELETED_SCAN_STATE["phase"] = "done"
            DELETED_SCAN_STATE["message"] = f"[{acode}] 관리자 요청으로 전수조사가 중단되었습니다."
            return

        candidates = sorted(db_id_set - live_ids, reverse=True) if use_gallog else sorted(db_id_set, reverse=True)
        DELETED_SCAN_STATE["candidates_found"] = len(candidates)
        DELETED_SCAN_STATE["phase"] = "verifying"
        DELETED_SCAN_STATE["message"] = f"[{acode}] 2단계: 삭제 후보 {len(candidates):,}건 원문 정밀 검증 중..."

        if candidates:
            chunk_size = 10
            consec_unk_chunks = 0
            for i in range(0, len(candidates), chunk_size):
                if DELETED_SCAN_STATE["stop_requested"]:
                    break
                chunk = candidates[i : i + chunk_size]
                checks = []
                for pid in chunk:
                    if DELETED_SCAN_STATE["stop_requested"]:
                        break
                    res = check_dc_post_deleted(gallery_id, pid, timeout=4)
                    if res is None:
                        time.sleep(1.0)
                        res = check_dc_post_deleted(gallery_id, pid, timeout=5)
                    checks.append((pid, res))
                    time.sleep(0.35)

                confirmed_deleted = [pid for pid, res in checks if res is True]
                confirmed_alive = [pid for pid, res in checks if res is False]
                still_unknown = sum(1 for _, res in checks if res is None)
                now_naive = datetime.now(KST).replace(tzinfo=None)

                if confirmed_deleted or confirmed_alive:
                    with get_db() as conn:
                        with conn.cursor() as cur:
                            if confirmed_deleted:
                                cur.execute(
                                    """
                                    UPDATE dc_posts
                                    SET is_deleted = TRUE,
                                        deleted_at = %s,
                                        last_checked_at = %s
                                    WHERE post_id = ANY(%s) AND is_deleted = FALSE
                                    """,
                                    (now_naive, now_naive, confirmed_deleted),
                                )
                            if confirmed_alive:
                                cur.execute(
                                    """
                                    UPDATE dc_posts
                                    SET last_checked_at = %s
                                    WHERE post_id = ANY(%s)
                                    """,
                                    (now_naive, confirmed_alive),
                                )
                        conn.commit()

                DELETED_SCAN_STATE["verified_checked"] += len(checks)
                DELETED_SCAN_STATE["verified_deleted"] += len(confirmed_deleted)
                DELETED_SCAN_STATE["verified_alive"] += len(confirmed_alive)
                DELETED_SCAN_STATE["verified_unknown"] += still_unknown
                DELETED_SCAN_STATE["message"] = (
                    f"[{acode}] 2단계: 검증 {DELETED_SCAN_STATE['verified_checked']:,}/{len(candidates):,}건 · "
                    f"삭제 확정 {DELETED_SCAN_STATE['verified_deleted']:,}건 "
                    f"(생존 {DELETED_SCAN_STATE['verified_alive']:,} / 보류 {DELETED_SCAN_STATE['verified_unknown']:,})"
                )

                if still_unknown >= len(chunk) * 0.8:
                    consec_unk_chunks += 1
                    if consec_unk_chunks >= 2:
                        DELETED_SCAN_STATE["phase"] = "error"
                        DELETED_SCAN_STATE["message"] = (
                            f"[{acode}] 디시 일시 차단(403/429)으로 보류가 연속 발생해 안전 중단했습니다. "
                            f"(지금까지 삭제 확정 {DELETED_SCAN_STATE['verified_deleted']:,}건 보관함 이동 완료 · 잠시 후 다시 시도해 주세요)"
                        )
                        return
                else:
                    consec_unk_chunks = 0

        DELETED_SCAN_STATE["phase"] = "done"
        DELETED_SCAN_STATE["message"] = (
            f"[{acode}] 전수조사 완료! 미삭제 글 {len(db_ids):,}건 중 "
            f"삭제 확정 {DELETED_SCAN_STATE['verified_deleted']:,}건을 삭제글 보관함으로 이동했습니다."
        )
    except Exception as e:
        DELETED_SCAN_STATE["phase"] = "error"
        DELETED_SCAN_STATE["message"] = f"[{acode}] 전수조사 중 오류 발생: {e}"
    finally:
        DELETED_SCAN_STATE["is_running"] = False
        DELETED_SCAN_STATE["finished_at"] = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")


@app.post("/api/admin/deleted-scan/start")
async def admin_start_deleted_scan(request: Request):
    """관리자 전용: 최근 N개 게시글 또는 특정 식별코드(author_code) 삭제 여부 일괄 고속 스캔 시작"""
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    author_code = (body.get("author_code") or "").strip()
    direct = bool(body.get("direct", False))
    limit = max(1000, min(int(body.get("limit") or 100000), 200000))

    with _DELETED_SCAN_LOCK:
        if DELETED_SCAN_STATE["is_running"]:
            return JSONResponse({"success": False, "message": "이미 삭제글 스캔이 진행 중입니다.", "state": DELETED_SCAN_STATE}, status_code=409)
        DELETED_SCAN_STATE.update({
            "is_running": True,
            "stop_requested": False,
            "phase": "loading_db",
            "target_count": 0 if author_code else limit,
            "min_post_id": 0,
            "max_post_id": 0,
            "scanned_pages": 0,
            "live_ids_found": 0,
            "candidates_found": 0,
            "verified_checked": 0,
            "verified_deleted": 0,
            "verified_alive": 0,
            "verified_unknown": 0,
            "started_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "message": f"[{author_code}] 삭제글 전수조사를 시작합니다..." if author_code else f"최근 {limit:,}건 삭제글 스캔을 시작합니다...",
        })
        if author_code:
            t = threading.Thread(target=_run_author_deleted_scan_worker, args=(author_code, direct), daemon=True)
        else:
            t = threading.Thread(target=_run_deleted_scan_worker, args=(limit,), daemon=True)
        t.start()
    msg = f"[{author_code}] 삭제글 전수조사를 시작했습니다." if author_code else f"최근 {limit:,}건 삭제글 스캔을 시작했습니다."
    return {"success": True, "message": msg, "state": DELETED_SCAN_STATE}


@app.post("/api/admin/deleted-scan/stop")
def admin_stop_deleted_scan(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    DELETED_SCAN_STATE["stop_requested"] = True
    return {"success": True, "message": "스캔 중단 요청을 보냈습니다."}


@app.get("/api/admin/deleted-scan/status")
def admin_deleted_scan_status(request: Request):
    if not verify_admin(request):
        raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다.")
    return DELETED_SCAN_STATE


# ==================== 센갤 타임머신 (#1 ~ 2026-03-26 데뷔 2주년) ====================
TIMEMACHINE_CUTOFF = "2026-03-26 23:59:59"
_APP_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TM_FULL_CANDIDATES = [
    os.getenv("TIMEMACHINE_DB_PATH", "").strip(),
    "/home/ubuntu/timemachine_20260326.db",
    os.path.join(_APP_BASE_DIR, "scratch", "timemachine_20260326.db"),
]
_TM_FALLBACK_CANDIDATES = [
    os.getenv("HISTORY_DB_PATH", "").strip(),
    "/home/ubuntu/rescene1_history.db",
    os.path.join(_APP_BASE_DIR, "scratch", "rescene1_history.db"),
]

TIMEMACHINE_MILESTONES = [
    {"label": "개설 첫날", "date": "2024-03-05", "desc": "#1 첫 글"},
    {"label": "정식 데뷔일", "date": "2024-03-26", "desc": "RESCENE 데뷔"},
    {"label": "미니1집", "date": "2024-08-27", "desc": "SCENEDROME"},
    {"label": "미니2집", "date": "2025-02-05", "desc": "Glow Up"},
    {"label": "데뷔 1주년", "date": "2025-03-26", "desc": "1주년 축하"},
    {"label": "미니3집", "date": "2025-11-25", "desc": "lip bomb"},
    {"label": "데뷔 2주년", "date": "2026-03-26", "desc": "2주년 마감"},
]


_TM_DELETED_CACHE = {"ts": 0.0, "ids": set()}


def _get_tm_deleted_ids() -> set[int]:
    """PostgreSQL timemachine_deleted_posts에서 삭제 확정된 타임머신 글 번호 집합 로드 (30초 캐시)"""
    now_ts = time.time()
    if (now_ts - _TM_DELETED_CACHE["ts"]) < 30:
        return _TM_DELETED_CACHE["ids"]
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS timemachine_deleted_posts (
                        post_id BIGINT PRIMARY KEY,
                        deleted_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
                    )
                """)
                conn.commit()
                cur.execute("SELECT post_id FROM timemachine_deleted_posts")
                ids = {int(r[0]) for r in cur.fetchall()}
        _TM_DELETED_CACHE["ts"] = now_ts
        _TM_DELETED_CACHE["ids"] = ids
        return ids
    except Exception:
        return _TM_DELETED_CACHE["ids"]


def _mark_tm_post_deleted(post_id: int):
    """디시 원본 삭제가 확인된 타임머신 글을 PostgreSQL + 전용 SQLite 양쪽에 영구 숨김 기록"""
    pid = int(post_id)
    now_naive = datetime.now(KST).replace(tzinfo=None)
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS timemachine_deleted_posts (
                        post_id BIGINT PRIMARY KEY,
                        deleted_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
                    )
                """)
                cur.execute(
                    "INSERT INTO timemachine_deleted_posts (post_id, deleted_at) VALUES (%s, %s) ON CONFLICT (post_id) DO NOTHING",
                    (pid, now_naive),
                )
            conn.commit()
        _TM_DELETED_CACHE["ids"].add(pid)
    except Exception:
        pass

    full_path = next((p for p in _TM_FULL_CANDIDATES if p and os.path.exists(p)), "")
    if full_path:
        try:
            wconn = sqlite3.connect(full_path, timeout=5.0)
            wconn.execute("UPDATE posts SET is_deleted = 1 WHERE post_id = ?", (pid,))
            wconn.commit()
            wconn.close()
        except Exception:
            pass


def _open_timemachine_db():
    """(conn, has_full_archive) 반환. 전용 timemachine DB 우선, 없으면 history DB 폴백."""
    full_path = next((p for p in _TM_FULL_CANDIDATES if p and os.path.exists(p)), "")
    if full_path:
        conn = sqlite3.connect(f"file:{full_path}?mode=ro", uri=True, timeout=3.0)
        conn.execute("PRAGMA query_only = ON;")
        return conn, True
    fb_path = next((p for p in _TM_FALLBACK_CANDIDATES if p and os.path.exists(p)), "")
    if fb_path:
        conn = sqlite3.connect(f"file:{fb_path}?mode=ro", uri=True, timeout=3.0)
        conn.execute("PRAGMA query_only = ON;")
        return conn, False
    return None, False


def _fetch_mobile_post_and_comments(post_id: int) -> tuple[str, list]:
    """타임머신 DB에 본문/댓글이 아직 없는 경우 m.dcinside.com에서 실시간 1건 로드"""
    url = f"https://m.dcinside.com/board/rescene1/{post_id}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA_M,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
            "Referer": "https://m.dcinside.com/board/rescene1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=7) as resp:
            h = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return "", []

    body = ""
    body_m = re.search(
        r'<div class="thum-txtin"[^>]*>(.*?)(?:<div class="reco-search"|<div class="comment|<div class="gallview-btn|<div class="user-info|$)',
        h,
        re.DOTALL,
    )
    if not body_m:
        body_m = re.search(r'<div class="writing_view_box"[^>]*>(.*?)</div>', h, re.DOTALL)
    if body_m:
        clean = re.sub(r"<script.*?</script>", "", body_m.group(1), flags=re.DOTALL | re.I)
        clean = re.sub(r"<style.*?</style>", "", clean, flags=re.DOTALL | re.I)
        clean = re.sub(r"<br\s*/?>", "\n", clean, flags=re.I)
        clean = re.sub(r"</?(p|div)[^>]*>", "\n", clean, flags=re.I)
        txt = html.unescape(re.sub(r"<[^>]+>", " ", clean))
        txt = re.sub(r"[ \t]+", " ", txt)
        body = re.sub(r"\n\s*\n+", "\n\n", txt).strip()

    comments = []
    for m in re.finditer(r'<li[^>]*class="([^"]*comment[^"]*)"([^>]*)>(.*?)</li>', h, re.DOTALL):
        cls, attrs, inner = m.group(1), m.group(2), m.group(3)
        no_m = re.search(r'\bno="(\d+)"', attrs)
        if not no_m:
            continue
        nick_m = re.search(r'class="nick"[^>]*>(.*?)</(?:button|span|a)>', inner, re.DOTALL)
        nick = html.unescape(re.sub(r"<[^>]+>", "", nick_m.group(1))).strip() if nick_m else "ㅇㅇ"
        acode = ""
        info_m = re.search(r'data-info=([^\s"\'>]+)', inner)
        if info_m:
            acode = info_m.group(1).strip()
        if not acode:
            gal_m = re.search(r'/gallog/([A-Za-z0-9_.-]+)', inner)
            if gal_m:
                acode = gal_m.group(1).strip()
        if not acode:
            ip_m = re.search(r'class="ip"[^>]*>\(?([0-9]+\.[0-9]+)\)?', inner)
            if ip_m:
                acode = ip_m.group(1).strip()
        txt_m = re.search(r'<p class="txt"[^>]*>(.*?)</p>', inner, re.DOTALL)
        if txt_m:
            raw_t = re.sub(r"<br\s*/?>", "\n", txt_m.group(1), flags=re.I)
            ctxt = re.sub(r"[ \t]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw_t))).strip()
        elif "dccon" in inner or "img" in inner:
            ctxt = "[디시콘/이미지]"
        else:
            ctxt = ""
        dt_m = re.search(r'<span class="date"[^>]*>(.*?)</span>', inner, re.DOTALL)
        comments.append({
            "comment_id": int(no_m.group(1)),
            "nickname": nick,
            "author_code": acode,
            "content": ctxt,
            "created_at": dt_m.group(1).strip() if dt_m else "",
            "is_reply": "comment-add" in cls,
        })
    return body, comments


@app.get("/api/timemachine/search")
def api_timemachine_search(
    q: str = Query(""),
    target: str = Query("all"),
    date: str = Query(""),
    start_date: str = Query(""),
    end_date: str = Query(""),
    sort: str = Query("oldest"),
    cursor: str = Query(""),
    page_size: int = Query(30, ge=1, le=50),
):
    """센갤 타임머신(#1 ~ 2026-03-26 데뷔 2주년) 커서 기반 독립 검색 및 날짜 점프 API"""
    conn, has_full = _open_timemachine_db()
    if conn is None:
        return JSONResponse({"ok": False, "error": "타임머신 DB가 연결되어 있지 않습니다."}, status_code=503)

    kw = (q or "").strip()
    date_s = (date or "").strip()
    s_date = (start_date or "").strip()
    e_date = (end_date or "").strip()
    cursor_s = (cursor or "").strip()

    base_wheres = ["created_at <= ?"]
    base_params: list = [TIMEMACHINE_CUTOFF]
    if has_full:
        base_wheres.append("is_deleted = 0")
    tm_del_ids = _get_tm_deleted_ids()
    if tm_del_ids:
        # 최대 500개까지 SQL IN 제외 (초과 시 후처리)
        del_list = sorted(tm_del_ids)[:500]
        base_wheres.append(f"post_id NOT IN ({','.join(['?'] * len(del_list))})")
        base_params.extend(del_list)

    if date_s and re.match(r"^\d{4}-\d{2}-\d{2}$", date_s):
        base_wheres.append("created_at >= ? AND created_at <= ?")
        base_params.extend([f"{date_s} 00:00:00", f"{date_s} 23:59:59"])
    else:
        if s_date and re.match(r"^\d{4}-\d{2}-\d{2}$", s_date):
            base_wheres.append("created_at >= ?")
            base_params.append(f"{s_date} 00:00:00")
        if e_date and re.match(r"^\d{4}-\d{2}-\d{2}$", e_date):
            base_wheres.append("created_at <= ?")
            base_params.append(f"{e_date} 23:59:59")

    if kw:
        if target in ("content", "comment", "comment_author") and not has_full:
            conn.close()
            return JSONResponse({"ok": False, "error": "본문·댓글 검색은 전용 타임머신 DB 연결 시 지원됩니다."}, status_code=400)
        terms = [t.strip() for t in re.split(r"\s+", kw) if t.strip()][:4]
        if target == "comment":
            # 댓글 내용만 정밀 검색 (다중 단어는 같은 댓글 내 AND)
            c_wheres = ["content LIKE ?" for _ in terms]
            c_params = [f"%{t}%" for t in terms]
            base_wheres.append(f"post_id IN (SELECT post_id FROM comments WHERE {' AND '.join(c_wheres)})")
            base_params.extend(c_params)
        elif target == "comment_author":
            # 댓글 작성자(닉네임 또는 식별코드)만 정밀 검색
            c_wheres = ["(nickname LIKE ? OR author_code LIKE ?)" for _ in terms]
            c_params = []
            for t in terms:
                c_params.extend([f"%{t}%", f"%{t}%"])
            base_wheres.append(f"post_id IN (SELECT post_id FROM comments WHERE {' AND '.join(c_wheres)})")
            base_params.extend(c_params)
        else:
            for t in terms:
                pat = f"%{t}%"
                if target == "title":
                    base_wheres.append("title LIKE ?")
                    base_params.append(pat)
                elif target == "content":
                    base_wheres.append("content LIKE ?")
                    base_params.append(pat)
                elif target == "nick":
                    base_wheres.append("nickname LIKE ?")
                    base_params.append(pat)
                elif target == "code":
                    base_wheres.append("author_code LIKE ?")
                    base_params.append(pat)
                else:
                    # 제목+본문 (닉네임 혼입 제거)
                    if has_full:
                        base_wheres.append("(title LIKE ? OR content LIKE ?)")
                        base_params.extend([pat, pat])
                    else:
                        base_wheres.append("title LIKE ?")
                        base_params.append(pat)

    order_map = {
        "oldest": "post_id ASC",
        "recent": "post_id DESC",
        "recommends": "recommend_count DESC, reply_count DESC, post_id ASC",
        "replies": "reply_count DESC, recommend_count DESC, post_id ASC",
        "views": "view_count DESC, post_id ASC",
    }
    sort_key = sort if sort in order_map else "oldest"
    order_sql = order_map[sort_key]

    query_wheres = list(base_wheres)
    query_params = list(base_params)

    # 커서(Keyset) 조건 적용 — OFFSET 없이 O(log N) 페이징
    if cursor_s:
        parts = cursor_s.split(":")
        try:
            if sort_key == "oldest" and len(parts) == 1:
                query_wheres.append("post_id > ?")
                query_params.append(int(parts[0]))
            elif sort_key == "recent" and len(parts) == 1:
                query_wheres.append("post_id < ?")
                query_params.append(int(parts[0]))
            elif sort_key == "recommends" and len(parts) == 3:
                c_rec, c_rep, c_pid = int(parts[0]), int(parts[1]), int(parts[2])
                query_wheres.append(
                    "(recommend_count < ? OR (recommend_count = ? AND reply_count < ?) OR (recommend_count = ? AND reply_count = ? AND post_id > ?))"
                )
                query_params.extend([c_rec, c_rec, c_rep, c_rec, c_rep, c_pid])
            elif sort_key == "replies" and len(parts) == 3:
                c_rep, c_rec, c_pid = int(parts[0]), int(parts[1]), int(parts[2])
                query_wheres.append(
                    "(reply_count < ? OR (reply_count = ? AND recommend_count < ?) OR (reply_count = ? AND recommend_count = ? AND post_id > ?))"
                )
                query_params.extend([c_rep, c_rep, c_rec, c_rep, c_rec, c_pid])
            elif sort_key == "views" and len(parts) == 2:
                c_vw, c_pid = int(parts[0]), int(parts[1])
                query_wheres.append("(view_count < ? OR (view_count = ? AND post_id > ?))")
                query_params.extend([c_vw, c_vw, c_pid])
        except ValueError:
            pass

    base_where_sql = " AND ".join(base_wheres)
    query_where_sql = " AND ".join(query_wheres)

    try:
        total_archive = None
        total_count = None
        if not cursor_s:
            total_archive = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE created_at <= ?" + (" AND is_deleted = 0" if has_full else ""),
                (TIMEMACHINE_CUTOFF,),
            ).fetchone()[0]
            total_count = conn.execute(f"SELECT COUNT(*) FROM posts WHERE {base_where_sql}", tuple(base_params)).fetchone()[0]

        if has_full:
            rows = conn.execute(
                f"""
                SELECT post_id, title, content, nickname, author_code, created_at, reply_count, view_count, recommend_count, fetched
                FROM posts
                WHERE {query_where_sql}
                ORDER BY {order_sql}
                LIMIT ?
                """,
                tuple(query_params + [page_size + 1]),
            ).fetchall()
        else:
            rows = conn.execute(
                f"""
                SELECT post_id, title, '' AS content, nickname, author_code, created_at, reply_count, view_count, recommend_count, 0 AS fetched
                FROM posts
                WHERE {query_where_sql}
                ORDER BY {order_sql}
                LIMIT ?
                """,
                tuple(query_params + [page_size + 1]),
            ).fetchall()
    finally:
        conn.close()

    has_next = len(rows) > page_size
    rows = rows[:page_size]

    # 댓글/댓글 작성자 검색 시 해당 글에서 매칭된 댓글 1건 미리보기 첨부
    matched_comments = {}
    if kw and has_full and target in ("comment", "comment_author") and rows:
        pids = [r[0] for r in rows]
        terms = [t.strip() for t in re.split(r"\s+", kw) if t.strip()][:4]
        ph = ",".join(["?"] * len(pids))
        if target == "comment":
            mc_wheres = [f"post_id IN ({ph})"] + ["content LIKE ?" for _ in terms]
            mc_params = pids + [f"%{t}%" for t in terms]
        else:
            mc_wheres = [f"post_id IN ({ph})"] + ["(nickname LIKE ? OR author_code LIKE ?)" for _ in terms]
            mc_params = list(pids)
            for t in terms:
                mc_params.extend([f"%{t}%", f"%{t}%"])
        c2, _ = _open_timemachine_db()
        if c2 is not None:
            try:
                for mr in c2.execute(
                    f"SELECT post_id, nickname, author_code, content, created_at FROM comments WHERE {' AND '.join(mc_wheres)} ORDER BY comment_id ASC",
                    tuple(mc_params),
                ).fetchall():
                    if mr[0] not in matched_comments:
                        matched_comments[mr[0]] = {
                            "nickname": mr[1] or "ㅇㅇ",
                            "author_code": mr[2] or "",
                            "content": (mr[3] or "").replace("\n", " ").strip()[:100],
                            "created_at": mr[4] or "",
                        }
            finally:
                c2.close()

    next_cursor = ""
    if has_next and rows:
        last = rows[-1]
        if sort_key in ("oldest", "recent"):
            next_cursor = str(last[0])
        elif sort_key == "recommends":
            next_cursor = f"{last[8]}:{last[6]}:{last[0]}"
        elif sort_key == "replies":
            next_cursor = f"{last[6]}:{last[8]}:{last[0]}"
        elif sort_key == "views":
            next_cursor = f"{last[7]}:{last[0]}"

    posts = []
    for r in rows:
        preview = (r[2] or "").replace("\n", " ").strip()[:120]
        posts.append({
            "post_id": r[0],
            "title": r[1],
            "preview": preview,
            "matched_comment": matched_comments.get(r[0]),
            "nickname": r[3] or "ㅇㅇ",
            "author_code": r[4] or "",
            "created_at": r[5],
            "reply_count": r[6],
            "view_count": r[7],
            "recommend_count": r[8],
            "has_local_body": bool(r[9]),
            "url": f"https://gall.dcinside.com/mgallery/board/view/?id=rescene1&no={r[0]}",
        })

    return {
        "ok": True,
        "has_full_archive": has_full,
        "cutoff_date": "2026-03-26",
        "total_archive": total_archive,
        "total_count": total_count,
        "has_next": has_next,
        "next_cursor": next_cursor,
        "milestones": TIMEMACHINE_MILESTONES if not cursor_s else None,
        "posts": posts,
    }


@app.get("/api/timemachine/post/{post_id}")
def api_timemachine_post(post_id: int):
    """센갤 타임머신 게시글 본문 + 댓글 조회 (클릭 시 디시 원본 삭제 여부 실시간 검증 및 자동 숨김)"""
    if post_id in _get_tm_deleted_ids():
        return JSONResponse(
            {"ok": False, "deleted": True, "error": "디시인사이드 원본에서 삭제되어 타임머신에서 숨김 처리된 게시글입니다."},
            status_code=410,
        )

    conn, has_full = _open_timemachine_db()
    if conn is None:
        return JSONResponse({"ok": False, "error": "타임머신 DB가 연결되어 있지 않습니다."}, status_code=503)

    try:
        if has_full:
            row = conn.execute(
                """
                SELECT post_id, title, content, nickname, author_code, created_at, reply_count, view_count, recommend_count, fetched, is_deleted
                FROM posts
                WHERE post_id = ? AND created_at <= ?
                """,
                (post_id, TIMEMACHINE_CUTOFF),
            ).fetchone()
            if row and row[10]:
                return JSONResponse(
                    {"ok": False, "deleted": True, "error": "디시인사이드 원본에서 삭제되어 타임머신에서 숨김 처리된 게시글입니다."},
                    status_code=410,
                )
        else:
            row = conn.execute(
                """
                SELECT post_id, title, '', nickname, author_code, created_at, reply_count, view_count, recommend_count, 0, 0
                FROM posts
                WHERE post_id = ? AND created_at <= ?
                """,
                (post_id, TIMEMACHINE_CUTOFF),
            ).fetchone()
        if not row:
            return JSONResponse({"ok": False, "error": "타임머신 구간(#1 ~ 2026-03-26)에 없는 게시글입니다."}, status_code=404)

        # 메인 아카이브와 동일하게 클릭 시 디시 원본 삭제 여부 실시간 확인 (잊힐 권리 보호)
        dc_deleted = check_dc_post_deleted("rescene1", post_id, timeout=4)
        if dc_deleted is True:
            _mark_tm_post_deleted(post_id)
            return JSONResponse(
                {"ok": False, "deleted": True, "error": "디시인사이드 원본에서 삭제된 게시글입니다. 타임머신 목록에서도 즉시 숨김 처리했습니다."},
                status_code=410,
            )

        body = row[2] or ""
        fetched_flag = bool(row[9])
        comments = []
        if has_full and fetched_flag:
            crows = conn.execute(
                """
                SELECT comment_id, nickname, author_code, content, created_at, is_reply
                FROM comments
                WHERE post_id = ?
                ORDER BY comment_id ASC
                """,
                (post_id,),
            ).fetchall()
            comments = [
                {
                    "comment_id": cr[0],
                    "nickname": cr[1] or "ㅇㅇ",
                    "author_code": cr[2] or "",
                    "content": cr[3] or "",
                    "created_at": cr[4] or "",
                    "is_reply": bool(cr[5]),
                }
                for cr in crows
            ]
    finally:
        conn.close()

    source = "timemachine_db"
    if not fetched_flag:
        body, comments = _fetch_mobile_post_and_comments(post_id)
        source = "dcinside_live"

    return {
        "ok": True,
        "source": source,
        "post_id": row[0],
        "title": row[1],
        "content": body,
        "nickname": row[3] or "ㅇㅇ",
        "author_code": row[4] or "",
        "created_at": row[5],
        "reply_count": row[6],
        "view_count": row[7],
        "recommend_count": row[8],
        "url": f"https://gall.dcinside.com/mgallery/board/view/?id=rescene1&no={row[0]}",
        "comments": comments,
    }




