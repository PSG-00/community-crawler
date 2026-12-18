import os
import sqlite3
import urllib.request
import re
import html
import time
import threading
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from psycopg2.extras import execute_values
from database import get_db, init_db
from analyzer import run_analyzer_loop

KST = timezone(timedelta(hours=9))
UA_PC = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
UA_M = 'Mozilla/5.0 (Linux; Android 13; SM-G981B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36'

GALLERY_ID = "rescene1"
DAYS_RETENTION = 90

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CANDIDATE_HISTORY_DBS = [
    os.getenv("HISTORY_DB_PATH", "").strip(),
    "/home/ubuntu/rescene1_history.db",
    os.path.join(_BASE_DIR, "scratch", "rescene1_history.db"),
]
HISTORY_DB_PATH = next((p for p in _CANDIDATE_HISTORY_DBS if p and os.path.exists(p)), _CANDIDATE_HISTORY_DBS[1])
_HISTORY_DB_LOCK = threading.Lock()
_HISTORY_WAL_INIT = False


def _open_history_db_rw():
    global _HISTORY_WAL_INIT
    if not HISTORY_DB_PATH or not os.path.exists(HISTORY_DB_PATH):
        return None
    conn = sqlite3.connect(HISTORY_DB_PATH, timeout=10.0)
    conn.execute("PRAGMA busy_timeout = 5000;")
    if not _HISTORY_WAL_INIT:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        _HISTORY_WAL_INIT = True
    return conn


def sync_records_to_history_db(rows) -> tuple[bool, int]:
    """(post_id, title, nickname, author_code, created_at) 목록을 히스토리 SQLite DB에 INSERT OR IGNORE"""
    if not rows:
        return True, 0
    with _HISTORY_DB_LOCK:
        sconn = None
        try:
            sconn = _open_history_db_rw()
            if sconn is None:
                return True, 0
            payload = []
            for pid, title, nick, acode, created_at in rows:
                dt_str = created_at.strftime("%Y-%m-%d %H:%M:%S") if hasattr(created_at, "strftime") else str(created_at or "")
                payload.append((int(pid), str(title or ""), str(nick or ""), str(acode or ""), dt_str))
            before = sconn.total_changes
            sconn.executemany(
                """
                INSERT OR IGNORE INTO posts
                    (post_id, title, nickname, author_code, created_at, reply_count, view_count, recommend_count)
                VALUES (?, ?, ?, ?, ?, 0, 0, 0)
                """,
                payload,
            )
            sconn.commit()
            return True, max(0, sconn.total_changes - before)
        except Exception as e:
            log("히스토리", f"⚠️ SQLite 동기화 실패: {e}")
            return False, 0
        finally:
            if sconn is not None:
                sconn.close()


def sync_history_db_gap_from_pg():
    """크롤러 시작 시 히스토리 SQLite DB 마지막 글 이후부터 현재 dc_posts까지의 공백을 일괄 동기화"""
    if not HISTORY_DB_PATH or not os.path.exists(HISTORY_DB_PATH):
        return
    try:
        with _HISTORY_DB_LOCK:
            sconn = _open_history_db_rw()
            if sconn is None:
                return
            try:
                max_hist_id = int(sconn.execute("SELECT COALESCE(MAX(post_id), 0) FROM posts").fetchone()[0] or 0)
            finally:
                sconn.close()

        total_synced = 0
        cursor_id = max_hist_id
        while True:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT post_id, title, nickname, author_code, created_at
                        FROM dc_posts
                        WHERE gallery_id = %s AND is_deleted = FALSE AND post_id > %s
                        ORDER BY post_id ASC
                        LIMIT 5000
                        """,
                        (GALLERY_ID, cursor_id),
                    )
                    batch = cur.fetchall()
            if not batch:
                break
            ok, added = sync_records_to_history_db(batch)
            if not ok:
                break
            total_synced += added
            cursor_id = int(batch[-1][0])
            if len(batch) < 5000:
                break

        if total_synced > 0:
            log("히스토리", f"📚 히스토리 DB 초기 갭 동기화 완료: +{total_synced}건 (최신 #{cursor_id})")
    except Exception as e:
        log("히스토리", f"⚠️ 초기 갭 동기화 오류: {e}")

def log(tag, msg):
    now_str = datetime.now(KST).strftime('%H:%M:%S')
    print(f"[{now_str}][{tag}] {msg}", flush=True)

def fetch_html(url, ua=UA_PC, timeout=8):
    req = urllib.request.Request(url, headers={
        'User-Agent': ua,
        'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7'
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode('utf-8', 'ignore')
    except Exception:
        return ""

def parse_list_page(gallery_id, page=1):
    """목록 페이지 파싱 (list_num=100으로 1회 요청당 100건 수집)"""
    url = f"https://gall.dcinside.com/mgallery/board/lists/?id={gallery_id}&list_num=100&page={page}"
    h = fetch_html(url, ua=UA_PC)
    if not h:
        return []

    posts = []
    rows = re.findall(r'<tr class="ub-content us-post[^"]*" data-no="(\d+)"(.*?)</tr>', h, re.DOTALL)
    for no, row in rows:
        if 'icon_notice' in row:
            continue
        tit_m = re.search(r'<td class="gall_tit[^"]*".*?<a[^>]*>(.*?)</a>', row, re.DOTALL)
        if not tit_m:
            continue
        title = html.unescape(re.sub(r'<[^>]+>', '', tit_m.group(1))).strip()

        date_m = re.search(r'class="gall_date"[^>]*title="([^"]*)"', row)
        if not date_m:
            continue
        try:
            created_at = datetime.strptime(date_m.group(1).strip(), "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue

        writer_m = re.search(r'class="gall_writer[^"]*"(.*?)</td>', row, re.DOTALL)
        writer_raw = writer_m.group(1) if writer_m else ''
        nick_m = re.search(r'data-nick="([^"]*)"', writer_raw)
        uid_m = re.search(r'data-uid="([^"]*)"', writer_raw)
        ip_m = re.search(r'data-ip="([^"]*)"', writer_raw)

        nickname = nick_m.group(1) if nick_m else ''
        uid = uid_m.group(1) if uid_m else ''
        ip = ip_m.group(1) if ip_m else ''
        author_code = uid if uid else ip

        posts.append((int(no), gallery_id, title, "", nickname, author_code, created_at))
    return posts

def fetch_post_content(gallery_id, post_id):
    """모바일 상세 페이지 본문 텍스트 추출 (이미지 뒤 본문 누락 방지 & 줄바꿈 보존)"""
    url = f"https://m.dcinside.com/board/{gallery_id}/{post_id}"
    h = fetch_html(url, ua=UA_M, timeout=6)
    if not h:
        return ""

    # 중요: thum-txtin 안의 중첩 <div>(이미지/광고)에 낚여 본문이 잘리지 않도록, 다음 섹션 직전까지 전체 블록 추출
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

def save_metadata_batch(records):
    """100건 단위 초고속 배치 저장 + 영구 작성자 프로필/닉네임 이력 갱신"""
    if not records:
        return 0
    query = """
        INSERT INTO dc_posts (post_id, gallery_id, title, content, nickname, author_code, created_at)
        VALUES %s
        ON CONFLICT (post_id) DO NOTHING;
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            execute_values(cur, query, records)
            count = cur.rowcount

            if count > 0:
                prof_map = {}
                post_events = []
                for r in records:
                    pid, _, tit, _, nick, acode, dt = r
                    if not acode or not dt:
                        continue
                    nick_clean = (nick or "ㅇㅇ").replace("\x00", "").strip()[:100]
                    tit_clean = (tit or "").replace("\x00", "").strip()[:300]
                    cur_p = prof_map.get(acode)
                    if not cur_p:
                        prof_map[acode] = [nick_clean, dt, dt, 1, pid, tit_clean]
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
                        post_events.append((acode, nick_clean, dt, pid))

                if prof_map:
                    prof_rows = [(ac, v[0], v[1], v[4], v[5], v[2], v[3]) for ac, v in prof_map.items()]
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
                    """, prof_rows, template="(%s, %s, %s, %s, %s, %s, %s, NOW())")

                if post_events:
                    acodes = list({ev[0] for ev in post_events})
                    cur.execute("""
                        SELECT session_id, author_code, nickname, first_seen_at, last_seen_at
                        FROM author_nickname_sessions
                        WHERE author_code = ANY(%s)
                        ORDER BY author_code, first_seen_at ASC, session_id ASC
                    """, (acodes,))
                    sess_by_code = {}
                    for sid, ac_r, nk_r, f_dt, l_dt in cur.fetchall():
                        sess_by_code.setdefault(ac_r, []).append({
                            "sid": sid, "nick": nk_r, "first": f_dt, "last": l_dt, "idx": None
                        })

                    post_events.sort(key=lambda x: (x[2], x[3]))
                    updates = {}
                    inserts = []

                    def bump_sess(s, dt):
                        if dt < s["first"]:
                            s["first"] = dt
                        if dt > s["last"]:
                            s["last"] = dt
                        if s["sid"] is not None:
                            u = updates.get(s["sid"])
                            if u:
                                u[0] = min(u[0], s["first"])
                                u[1] = max(u[1], s["last"])
                                u[2] += 1
                            else:
                                updates[s["sid"]] = [s["first"], s["last"], 1]
                        else:
                            ins = inserts[s["idx"]]
                            ins[2] = min(ins[2], dt)
                            ins[3] = max(ins[3], dt)
                            ins[4] += 1

                    for ac, nk, dt, _ in post_events:
                        slist = sess_by_code.setdefault(ac, [])
                        if not slist:
                            idx = len(inserts)
                            inserts.append([ac, nk, dt, dt, 1])
                            slist.append({"sid": None, "nick": nk, "first": dt, "last": dt, "idx": idx})
                            continue

                        latest = slist[-1]
                        if dt >= latest["last"]:
                            if latest["nick"] == nk:
                                bump_sess(latest, dt)
                            else:
                                idx = len(inserts)
                                inserts.append([ac, nk, dt, dt, 1])
                                slist.append({"sid": None, "nick": nk, "first": dt, "last": dt, "idx": idx})
                        else:
                            # 과거(백필/누락보충) 글은 이미 존재하는 동일 닉네임 구간에 병합
                            matched = None
                            for s in slist:
                                if s["nick"] == nk and s["first"] <= dt <= s["last"]:
                                    matched = s
                                    break
                            if not matched:
                                for s in slist:
                                    if s["nick"] == nk:
                                        matched = s
                                        break
                            if matched:
                                bump_sess(matched, dt)
                            else:
                                idx = len(inserts)
                                inserts.append([ac, nk, dt, dt, 1])
                                slist.append({"sid": None, "nick": nk, "first": dt, "last": dt, "idx": idx})
                                slist.sort(key=lambda x: x["first"])

                    for sid, (f_dt, l_dt, cnt_inc) in updates.items():
                        cur.execute(
                            "UPDATE author_nickname_sessions SET first_seen_at = LEAST(first_seen_at, %s), last_seen_at = GREATEST(last_seen_at, %s), post_count = post_count + %s WHERE session_id = %s",
                            (f_dt, l_dt, cnt_inc, sid)
                        )
                    if inserts:
                        execute_values(
                            cur,
                            "INSERT INTO author_nickname_sessions (author_code, nickname, first_seen_at, last_seen_at, post_count) VALUES %s",
                            [tuple(x) for x in inserts]
                        )
        conn.commit()
    return count

# ================= 1. 초고속 백필 스레드 (과거 90일치 목록 57만 건 수집) =================
def metadata_backfill_worker():
    log("백필", "🚀 과거 90일치 메타데이터(제목/작성자/IP) 초고속 수집 시작!")
    target_cutoff = datetime.now(KST).replace(tzinfo=None) - timedelta(days=DAYS_RETENTION)

    # 이미 수집된 건수가 있으면 그 지점부터 스마트 이어받기
    start_page = 1
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM dc_posts")
                cnt = cur.fetchone()[0]
                if cnt > 1000:
                    start_page = max(1, (cnt // 100) - 15)
                    log("백필", f"📍 기존 수집량({cnt}건) 확인. Page {start_page}부터 바로 이어받기 시작합니다!")
    except Exception:
        start_page = 1

    page = start_page
    consecutive_empty = 0
    total_saved = 0

    # 시작 시 히스토리 SQLite DB와 dc_posts 간 공백 일괄 동기화
    sync_history_db_gap_from_pg()

    while True:
        try:
            posts = parse_list_page(GALLERY_ID, page=page)
            if not posts:
                consecutive_empty += 1
                if consecutive_empty >= 5:
                    log("백필", f"페이지 {page}에서 연속 5회 빈 응답. 백필 정상 종료.")
                    break
                time.sleep(1)
                continue
            consecutive_empty = 0

            # 저장
            saved = save_metadata_batch(posts)
            total_saved += saved

            # 끌올 글 방지: 해당 페이지의 "가장 최신 글(Top post)"이 60일 전으로 내려갔는지로 완벽 판정
            top_dt = posts[0][6]
            oldest_dt = min(p[6] for p in posts)

            if page % 10 == 0 or page == start_page:
                log("백필", f"📄 [Page {page}] {len(posts)}건 중 {saved}건 신규 저장 (페이지 상단: {top_dt} / 최저: {oldest_dt})")

            # 페이지 최상단 글까지 60일 기준일보다 오래되었을 때만 진짜 종료!
            if top_dt < target_cutoff:
                log("백필", f"🎯 60일 기준일 도달! (페이지 최신글: {top_dt}) 총 {total_saved}건 추가 색인 완료.")
                break

            page += 1
            time.sleep(0.08) # 방화벽 차단 방지용 안전 딜레이

        except Exception as e:
            log("백필", f"⚠️ Page {page} 처리 중 일시적 오류: {e} (재시도 중...)")
            time.sleep(1)

# ================= 2. 백그라운드 본문 수집 워커 (멀티스레드) =================
def content_fill_worker():
    log("본문워커", "🛠️ 본문(Content) 고속 멀티스레드 보충 워커 시작 (워커 수: 10개)")
    total_filled = 0

    # 시작 시 히스토리 SQLite DB와 dc_posts 간 공백 일괄 동기화
    sync_history_db_gap_from_pg()

    while True:
        try:
            # 본문이 비어있거나 기존 파서 오류로 공백(' ') 처리된 최근 60일 글 100건 가져오기
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT post_id FROM dc_posts
                        WHERE (content IS NULL OR content = '' OR content = ' ')
                          AND created_at >= NOW() - INTERVAL '90 days'
                        ORDER BY post_id DESC
                        LIMIT 100
                    """)
                    target_ids = [row[0] for row in cur.fetchall()]

            if not target_ids:
                time.sleep(10)
                continue

            # 10개 멀티스레드로 동시 본문 수집
            def fetch_single(pid):
                cnt = fetch_post_content(GALLERY_ID, pid)
                # 빈 텍스트면 다음 번에 중복 시도 방지를 위해 특별 마커 "__EMPTY__" 저장
                return pid, (cnt if cnt else "__EMPTY__")

            with ThreadPoolExecutor(max_workers=10) as executor:
                results = list(executor.map(fetch_single, target_ids))

            # DB 일괄 업데이트
            with get_db() as conn:
                with conn.cursor() as cur:
                    for pid, text in results:
                        cur.execute("UPDATE dc_posts SET content = %s WHERE post_id = %s", (text, pid))
                conn.commit()

            total_filled += len(results)
            if total_filled % 500 == 0 or total_filled <= 100:
                log("본문워커", f"📥 본문 보충 진행 중: 누적 {total_filled}건 완료")

            time.sleep(0.3)

        except Exception as e:
            time.sleep(5)

# ================= 3. 실시간 모니터링 루프 (최신 글 즉시 수집) =================
def realtime_worker():
    log("실시간", "👀 실시간 5초 모니터링 가동 (갭 감지 동적 페이징 탑재)")
    last_cleanup = None
    consecutive_empty = 0

    # DB에 보관된 가장 최신 post_id 로드
    last_seen_id = None
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT MAX(post_id) FROM dc_posts WHERE gallery_id = %s", (GALLERY_ID,))
                row = cur.fetchone()
                if row and row[0]:
                    last_seen_id = int(row[0])
                    log("실시간", f"📍 최근 기준 글 번호(post_id): {last_seen_id}")
    except Exception as e:
        log("실시간", f"초기 글 번호 조회 실패: {e}")
        last_seen_id = None

    # 시작 시 히스토리 SQLite DB와 dc_posts 간 공백 일괄 동기화
    sync_history_db_gap_from_pg()

    while True:
        try:
            # 기본 1페이지부터 시작하되, 직전 수집 시점 글 번호(last_seen_id)와 갭이 생기면 2, 3페이지로 동적 확장
            recent_posts = []
            page = 1
            max_pages = 5  # 도배 폭발 시 최대 500건까지 한 번에 추적

            while page <= max_pages:
                page_posts = parse_list_page(GALLERY_ID, page=page)
                if not page_posts:
                    break
                recent_posts.extend(page_posts)

                # 만약 이미 알고 있는 최신 글 번호(last_seen_id) 이하의 글이 현재 페이지에 포함되어 있다면,
                # 직전 수집 시점과 완벽하게 연결된 것이므로 다음 페이지를 볼 필요 없이 즉시 완료!
                oldest_in_page = min(p[0] for p in page_posts)
                if last_seen_id is not None and oldest_in_page <= last_seen_id:
                    break

                # 최초 실행이거나 화력이 폭발하여 1페이지 100건이 모두 신규 글인 경우 다음 페이지 추가 확인
                page += 1
                time.sleep(0.1)

            if not recent_posts:
                consecutive_empty += 1
                if consecutive_empty >= 3:
                    log("실시간", "⚠️ 디시인사이드 응답 지연/차단 징후 감지: 45초 쿨다운 대기")
                    time.sleep(45)
                    consecutive_empty = 0
                    continue
                time.sleep(5)
                continue

            consecutive_empty = 0

            # 이번 루프에서 확인한 가장 최신 글 번호 갱신
            current_max_id = max(p[0] for p in recent_posts)
            if last_seen_id is None or current_max_id > last_seen_id:
                last_seen_id = current_max_id

            # 신규 글만 필터링
            post_ids = [p[0] for p in recent_posts]
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT post_id FROM dc_posts WHERE post_id = ANY(%s)", (post_ids,))
                    existing = {row[0] for row in cur.fetchall()}

            new_posts = [p for p in recent_posts if p[0] not in existing]
            if new_posts:
                # 신규 글은 병렬로 본문까지 즉시 긁어서 저장 (삭제 전 포착률 극대화)
                with ThreadPoolExecutor(max_workers=5) as ex:
                    bodies = list(ex.map(lambda p: fetch_post_content(p[1], p[0]), new_posts))
                records_to_insert = [
                    (p[0], p[1], p[2], body, p[4], p[5], p[6])
                    for p, body in zip(new_posts, bodies)
                ]

                saved = save_metadata_batch(records_to_insert)
                if saved > 0:
                    log("실시간", f"⚡ 최신 글 {saved}건 즉시 본문 포함 색인 완료!")
                # 히스토리 SQLite DB에도 메타데이터 실시간 미러링 (공백 방지)
                sync_records_to_history_db([(p[0], p[2], p[4], p[5], p[6]) for p in new_posts])

            # 매일 새벽 90일 롤링 삭제 (삭제 전 히스토리 DB 누락분 안전 백업)
            today = datetime.now(KST).date()
            if last_cleanup != today:
                sync_ok = True
                archived_before_del = 0
                with get_db() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT post_id, title, nickname, author_code, created_at
                            FROM dc_posts
                            WHERE gallery_id = %s AND is_deleted = FALSE
                              AND created_at < NOW() - INTERVAL '90 days'
                            """,
                            (GALLERY_ID,),
                        )
                        expiring_rows = cur.fetchall()
                if expiring_rows:
                    sync_ok, archived_before_del = sync_records_to_history_db(expiring_rows)
                    if archived_before_del > 0:
                        log("히스토리", f"📦 90일 경과 글 삭제 전 히스토리 DB 이관 완료: +{archived_before_del}건")

                if sync_ok:
                    with get_db() as conn:
                        with conn.cursor() as cur:
                            cur.execute("DELETE FROM dc_posts WHERE created_at < NOW() - INTERVAL '90 days'")
                            deleted = cur.rowcount
                        conn.commit()
                    if deleted > 0:
                        log("청소", f"🧹 90일 지난 글 {deleted}건 삭제 완료")
                    last_cleanup = today
                else:
                    log("청소", "⚠️ 히스토리 DB 이관 실패로 오늘 90일 삭제를 보류합니다 (데이터 유실 방지)")

        except Exception as e:
            log("실시간", f"에러: {e}")
            time.sleep(5)

        time.sleep(5)

# ================= 4. 크롤러 가동 이후 전수 재검증 (딥 오딧) =================
DEEP_AUDIT_STATE = {
    "is_running": False,
    "current_page": 0,
    "scanned_posts": 0,
    "recovered_posts": 0,
    "started_at": None,
    "finished_at": None,
    "status_msg": "대기 중"
}

def get_deep_audit_state():
    return DEEP_AUDIT_STATE

def run_deep_audit(days=7):
    """
    크롤러 가동 이후(최근 N일치, 약 500페이지/5만 건)를 1페이지부터 순차적으로
    디시인사이드와 DB를 전수 대조하여, 그 사이에 2페이지 밖으로 밀려 누락된 글이 있는지
    모두 찾아내어 즉시 DB에 보충하는 전수 재검증기
    """
    global DEEP_AUDIT_STATE
    if DEEP_AUDIT_STATE["is_running"]:
        return DEEP_AUDIT_STATE

    cutoff_dt = datetime.now(KST).replace(tzinfo=None) - timedelta(days=days)
    DEEP_AUDIT_STATE["is_running"] = True
    DEEP_AUDIT_STATE["current_page"] = 0
    DEEP_AUDIT_STATE["scanned_posts"] = 0
    DEEP_AUDIT_STATE["recovered_posts"] = 0
    DEEP_AUDIT_STATE["started_at"] = datetime.now(KST).strftime("%H:%M:%S")
    DEEP_AUDIT_STATE["finished_at"] = None
    DEEP_AUDIT_STATE["status_msg"] = f"최근 {days}일치 전수 재검증 시작..."

    log("전수재검증", f"🚀 크롤러 가동 이후(최근 {days}일치, 기준: {cutoff_dt.strftime('%Y-%m-%d %H:%M')}) 전수 재검증 시작!")

    def worker():
        global DEEP_AUDIT_STATE
        page = 1
        consecutive_empty = 0
        total_recovered = 0
        total_scanned = 0

        try:
            # 시작 시 히스토리 SQLite DB와 dc_posts 간 공백 일괄 동기화
    sync_history_db_gap_from_pg()

    while True:
                posts = parse_list_page(GALLERY_ID, page=page)
                if not posts:
                    consecutive_empty += 1
                    if consecutive_empty >= 5:
                        log("전수재검증", f"Page {page}에서 연속 5회 빈 응답. 재검증 종료.")
                        break
                    time.sleep(2)
                    continue
                consecutive_empty = 0

                total_scanned += len(posts)
                DEEP_AUDIT_STATE["current_page"] = page
                DEEP_AUDIT_STATE["scanned_posts"] = total_scanned

                # DB 대조
                post_ids = [p[0] for p in posts]
                with get_db() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT post_id FROM dc_posts WHERE post_id = ANY(%s)", (post_ids,))
                        existing = {row[0] for row in cur.fetchall()}

                missing = [p for p in posts if p[0] not in existing]
                if missing:
                    records = []
                    for p in missing:
                        body = fetch_post_content(p[1], p[0])
                        records.append((p[0], p[1], p[2], body, p[4], p[5], p[6]))
                        time.sleep(0.05)
                    saved = save_metadata_batch(records)
                    total_recovered += saved
                    DEEP_AUDIT_STATE["recovered_posts"] = total_recovered
                    log("전수재검증", f"📥 [Page {page}] 누락 글 {saved}건 발견 및 즉시 본문 포함 보충 완료!")

                top_dt = posts[0][6]
                if page % 10 == 0 or page == 1:
                    log("전수재검증", f"🔍 [Page {page}] {total_scanned}건 검사 완료 (현재 페이지 시각: {top_dt}, 누락 보충: {total_recovered}건)")
                    DEEP_AUDIT_STATE["status_msg"] = f"Page {page} 검사 중 ({top_dt.strftime('%m/%d %H:%M')})"

                # 해당 페이지의 최상단 글까지 기준일보다 과거이면 종료
                if top_dt < cutoff_dt:
                    log("전수재검증", f"🎯 최근 {days}일 기준일({cutoff_dt}) 도달! 전수 재검증 완료.")
                    break

                page += 1
                time.sleep(0.12) # 디시 방화벽 방어 안전 딜레이

        except Exception as e:
            log("전수재검증", f"⚠️ 전수 재검증 중 오류 발생: {e}")
            DEEP_AUDIT_STATE["status_msg"] = f"오류 발생: {e}"
        finally:
            DEEP_AUDIT_STATE["is_running"] = False
            DEEP_AUDIT_STATE["finished_at"] = datetime.now(KST).strftime("%H:%M:%S")
            DEEP_AUDIT_STATE["status_msg"] = f"완료 ({total_scanned:,}건 검사 / {total_recovered:,}건 보충)"
            log("전수재검증", f"🎉 최근 {days}일치 전수 재검증 완료! 총 {total_scanned:,}건 스캔, 누락본 {total_recovered:,}건 보충됨.")

    threading.Thread(target=worker, daemon=True).start()
    return DEEP_AUDIT_STATE

# 하위 호환용 래퍼
def reconcile_recent_posts(gallery_id=GALLERY_ID, max_pages=50):
    res = run_deep_audit(days=max(3, max_pages // 60))
    return {"scanned_count": res["scanned_posts"], "missing_count": res["recovered_posts"]}

if __name__ == "__main__":
    init_db()

    # 1. 과거 데이터 백필 스레드 시작
    t_backfill = threading.Thread(target=metadata_backfill_worker, daemon=True)
    t_backfill.start()

    # 2. 본문 보충 워커 스레드 시작
    t_content = threading.Thread(target=content_fill_worker, daemon=True)
    t_content.start()

    # 3. 실시간 토픽 타임라인 감지 및 AI 요약 워커 시작
    t_analyzer = threading.Thread(target=run_analyzer_loop, daemon=True)
    t_analyzer.start()

    # 4. 시작 시 크롤러 가동 이후(최근 7일치/약 5만건) 전수 재검증 백그라운드 자동 실행
    t_deep_audit = threading.Thread(target=run_deep_audit, kwargs={"days": 7}, daemon=True)
    t_deep_audit.start()

    # 5. 메인 스레드에서 실시간 모니터링 실행
    realtime_worker()
