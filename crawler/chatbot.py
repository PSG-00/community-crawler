"""
센갤 아카이브 AI 챗봇 엔진:
- 1차 무관 질문 가드 + IP별 일일 무료 쿼터 관리 + BYOK(사용자 Gemini/Groq 키 지원)
- 전용 아카이브 도구(PostgreSQL 90일/영구 프로필 + 디시 원문 온디맨드 조회)
- 만능 폴백 도구: Read-Only SQLite(rescene1_history.db) 샌드박스 쿼리 실행
"""
import html as html_lib
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from database import get_db

KST = timezone(timedelta(hours=9))
UA_PC = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# 서버 기본 무료 API 키 (환경변수로 주입) & 일일 무료 한도
SERVER_GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
SERVER_GROQ_KEY = os.getenv("GROQ_API_KEY", "").strip()
FREE_DAILY_LIMIT = int(os.getenv("CHATBOT_FREE_DAILY_LIMIT", "10"))

# 112만 건 히스토리 SQLite 경로 (배포 시 지워지지 않는 /home/ubuntu/ 우선 탐색)
_BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CANDIDATE_HISTORY_DBS = [
    os.getenv("HISTORY_DB_PATH", "").strip(),
    "/home/ubuntu/rescene1_history.db",
    os.path.join(_BASE_DIR, "scratch", "rescene1_history.db"),
]
HISTORY_DB_PATH = next((p for p in _CANDIDATE_HISTORY_DBS if p and os.path.exists(p)), _CANDIDATE_HISTORY_DBS[1])

# IP별 일일 무료 사용량 (메모리 추적: {(ip, date_str): count})
_IP_QUOTA = {}

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-2.5-flash-lite",
    "gemma-4-31b-it",
    "gemma-4-26b-it",
    "gemini-2.5-flash",
    "gemini-3-flash",
]
_GEMINI_DISCOVERED_MODELS = {"ts": 0.0, "models": []}
GROQ_MODELS = [
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
]

SYSTEM_PROMPT = """너는 '리센느(RESCENE) 마이너 갤러리(센갤)' 아카이브의 친절하고 꼼꼼한 전담 AI 안내원이다.
단순히 단답형으로 툭 던지지 말고, 실제 아카이브 데이터를 바탕으로 정성스럽고 보기 좋게 안내하라. 추측하거나 없는 글 번호·닉네임·숫자는 절대 지어내지 마라.

[아카이브 데이터 범위 & 정성스러운 응대 원칙]
- 우리 아카이브가 가진 데이터:
  1) 최근 90일 게시글(제목·본문·작성자·시각) & 실시간 떡밥/통계/멤버시
  2) 개설일(2024-03-05) ~ 현재 전체 히스토리 112만 건(제목·작성자·시각·게시글별 댓글수·조회수·추천수)
  3) 영구 작성자 프로필(최초 글, 누적 글 수, 역대 닉네임 변경 이력) & 특정 글 원문 실시간 열람
- 우리 아카이브에 없는 데이터:
  * 개별 댓글의 작성자(누가 댓글을 몇 개 달았는지) 및 글댓합(글+댓글 합산 랭킹), 게시글 내 이미지/영상 내용.
- 없는 데이터를 요청받았을 때의 응대 방식:
  * "불가능합니다"처럼 딱딱하게 끊거나, 설명 없이 다른 데이터만 띡 던지지 마라.
  * 먼저 아쉽지만 해당 데이터는 수집 범위 밖이라 확인이 어렵다는 점을 부드럽게 설명한 뒤,
  * 바로 도움이 될 만한 **대안 데이터(예: 글댓합 대신 게시글 작성 랭킹, 댓글이 가장 많이 달린 인기 글 등)**를 보여주거나 **"대신 ○○○을 조회해 드릴까요?"**라고 친절하게 제안하라.
- 정상 조회 답변 작성 방식:
  * 조회 기준(날짜·기간·고닉/전체 여부)을 분명히 밝히고, 핵심 결과를 읽기 쉽게 줄바꿈/목록으로 정리하라.
  * 관련 글 번호는 반드시 `#12345` 형태로 표기해 사용자가 바로 원문을 눌러볼 수 있게 하라.
  * 답변 끝에 문맥상 이어서 궁금할 만한 후속 질문 1가지를 짧게 제안해도 좋다(예: "원하시면 상위 작성자의 프로필이나 대표 글도 찾아드릴까요?").

[질문 처리 규칙]
1. 리센느(멤버: 원이, 리브, 미나미, 메이, 제나 / 팬덤 리마인 / 센갤 / 아카이브 / K-POP)와 전혀 무관한 질문(예: 코딩 숙제, 일반 상식, 주식, 타 분야 잡담 등)이면 즉시 아래 JSON만 반환하라:
   {"action": "unrelated", "answer": "리센느 및 센갤 아카이브와 관련된 질문만 답변할 수 있습니다."}
2. 데이터가 필요한 질문이면 아래 도구 중 하나를 호출하라(최대 3회 반복 가능):
   {"action": "tool", "tool": "도구이름", "args": {...}}
3. 충분한 데이터를 얻었거나, 아카이브 조회 없이도 답할 수 있는 리센느 일반 질문이면 최종 답변을 반환하라:
   {"action": "final", "answer": "최종 답변(마크다운 가능, 글번호는 #12345 형태로 표기)"}

[센갤 & 리센느 도메인 필수 지식 (리센느 음원총공팀 용어사전 반영)]
- 기본 정보:
  * 그룹: 리센느(RESCENE), 데뷔일 2024-03-26, 공식 팬덤명 **리마인(REMINE)** (구 가호칭: 리메이트, 센드백), 공식 캐릭터 **레미니(remini)**
  * 멤버별 본명·생일·캐릭터·별명·멤버시(오전/오후 각 1분 동안 제목에 '시' 또는 'ㅅㅣ'를 넣어 축하):
    - **원이(정원)**: 5/25, 캐릭터 **조타(jota, 고양이)**, 원이시(woni) 05:25 / 17:25
    - **리브(경은/진경은)**: 10/11, 캐릭터 **리뿌(ribbu, 햄스터)**, 리브시·경은시(liv) 10:11 / 22:11
    - **미나미(이토 미나미)**: 11/29, 캐릭터 **밍(ming, 바다표범)**, 별명 미남·미냠, 미나미시(minami) 11:29 / 23:29
    - **메이(예빈/이예빈)**: 8/19, 캐릭터 **얌(yam, 코끼리)**, 메이시·예빈시(may) 08:19 / 20:19
    - **제나(가영/김가영)**: 11/27, 캐릭터 **쩨로밍(zzeroming, 다람쥐)**, 별명 까엉, 제나시·가영시·까엉시(zena) 11:27 / 23:27
    - **데뷔시(debut)**: 3/26, 03:26 / 15:26
- 멤버 조합명(케미):
  * 2인: 원나미(원이·미나미), 맏막즈(원이·제나), 우아즈(원이·리브), 06즈(리브·미나미), 리트와 메트/연습생즈/메리즈(리브·메이), 메미즈(메이·미나미), 제나미(제나·미나미), 쪼물딱즈(원이·메이), 젤리즈(리브·제나), 막내즈/08즈(메이·제나)
  * 3인: 언니즈(원이·리브·미나미), 삼대장(원이·미나미·제나), 까나리즈(리브·미나미·제나: 까엉+미나미+리브)
- 센갤·리마인 특유 은어 및 덕질 용어:
  * **미음 / 마 / 마게 / 마게또띠 / 미우무 / 미우무야**: '망했다'의 변형으로, 부정적 상황이 아니어도 감탄형으로 쓰는 센갤/리마인 은어
  * **센둥이**: 리센느 멤버들을 부르는 애칭 (절대 팬이나 갤러를 센둥이라고 부르지 말 것!)
  * **센갤 / 리마인 / 갤러 / 센붕이**: 리센느 마이너 갤러리 및 팬·갤러리 이용자 지칭
  * **갤벤**(갤러리 나눔·화력 이벤트), **품앗이**(투표·이벤트 상호 지원), **센별**(리센느 인스타), **플챗**(플러스챗), **음총팀**(리센느 음원총공팀), **안원잘**(안경 원이 잘 어울림 등)
  * **주요 팬덤 용어**: 초동, 컨포(콘셉트 포토), 사투/실투/문투(음방 투표), 스밍(스트리밍), 헤메코, 공방/사녹/미팬/팬싸/영통팬싸/팬싸컷, 자컨, 포카(셀포/앨포/특포/미공포/럭드/랜큘/홀카/드볼), 회전문, 안방러/지방러, 이선좌/포도알/피켓팅/취켓팅/산책/하느님석/음제석/토롯코/발롯코/어천
- 조회 주의사항:
  * "멤버시를 여러 번 쓴 사람 / 누가 참여했는지"를 물으면 절대 title LIKE '%멤버시%'로 검색하지 말고 반드시 get_member_si_participants 도구를 호출하라.
  * "센갤 첫 번째 글 / 개설 첫 글"은 데뷔일(2024-03-26) 첫 글(#72)이 아니라 개설 첫 글 post_id=1(2024-03-05)이다. 반드시 get_post_content(1) 또는 run_readonly_sql로 직접 조회하라.
  * "○○ 사건 / 논란 / 화제 떡밥 / 안 좋은 글"을 물으면 get_first_mentions가 아니라 반드시 **search_posts(keyword="○○", sort="replies", limit=25)**로 댓글 폭발 글을 먼저 조회하고, 핵심 글 1~2건은 **get_post_content(post_id)**로 실제 본문까지 읽어 정확히 파악하라.
  * 복합 검색어로 0건이 나오면 바로 "없다"고 단정 짓지 말고, 핵심 단어 1개만으로 다시 search_posts(sort="replies", limit=25)를 호출해 교차 확인하라.
  * 사용자가 별명(예: 까엉, 미남, 조타, 까나리즈)으로 질문하면 위 매핑을 참고해 정확한 멤버명이나 별명으로 검색하라.

[사용 가능한 도구]
- get_top_authors(scope, kind, limit): 작성자 글 수 랭킹 조회.
  * scope: "today" | "yesterday" | "7d" | "30d" | "90d" | "all_time" | "YYYY-MM-DD"
  * kind: "fixed"(고닉만) | "ip"(유동만) | "all"(전체)
  * limit: 1~50 (기본 10, top30 요청 시 30)
- get_posts_by_date(date, order, limit): 특정 날짜(YYYY-MM-DD) 게시글 조회.
  * order: "first"(첫글부터) | "last"(마지막글부터) | "top"(추천+댓글순)
  * limit: 1~10
- search_posts(keyword, sort, start_date, end_date, limit): 키워드로 게시글 검색(90일 내 본문+제목 및 과거 히스토리 DB 제목).
  * sort: "recent" | "oldest" | "replies" | "recommends"
  * start_date, end_date: 선택 (YYYY-MM-DD)
- get_post_content(post_id): 특정 글 번호(#post_id)의 제목·작성자·날짜·본문 원문 조회.
- get_member_si_stats(date): 특정 날짜(YYYY-MM-DD, 생략 시 오늘)의 멤버시·데뷔시 현황.
- get_member_si_participants(date, slot_key, min_count, limit): 특정 날짜(YYYY-MM-DD) 멤버시/데뷔시 참여자 목록 및 참여 횟수 조회(여러 번 쓴 사람 찾기용).
  * slot_key: "all"(6개 전체 합산) | "debut" | "woni" | "may" | "liv" | "zena" | "minami"
  * min_count: 최소 참여 횟수 (기본 1, "여러 번 쓴 사람"이면 2)
  * limit: 1~30
- get_gallery_summary(days): 갤러리 일별 통계 및 현재 상주 인원(10분/30분/1시간).
- get_author_profile(query): 특정 고닉(현재 닉네임, 이전 닉네임, 또는 식별코드)의 최초 글, 누적 글 수(전체/90일/오늘/어제), 닉네임 변경 이력, 최근 글 조회.
- compare_authors(queries): 2~4명의 작성자(닉네임 또는 식별코드 리스트)의 글 수·활동 기간을 나란히 비교.
- get_recent_topics(limit): 현재 진행 중(~ing) 및 최근 24시간 실시간 떡밥/트렌드 타임라인 조회("요즘 떡밥 뭐야?", "오늘 무슨 일 있었어?").
- get_legendary_posts(sort, start_date, end_date, limit): 역대 또는 특정 기간의 추천수("recommends")/댓글수("replies")/조회수("views") 폭발 레전드 글 TOP N 조회.
- get_daily_volume_ranking(mode, start_date, end_date, limit): mode="days"(역대 최고 화력 날짜 TOP N) 또는 mode="monthly"(월별 게시글 수 성장 추이) 조회.
- get_first_mentions(keyword, limit): 특정 단어·사건·멤버시(예: "리브시", "거제시", "피클볼")가 센갤 역사상 최초로 등장한 글 조회.
- run_readonly_sql(sql): 위 도구로 해결 안 되는 복합/특수 조건 질문용 읽기 전용 SQLite 쿼리(테이블: posts(post_id, title, nickname, author_code, created_at, reply_count, view_count, recommend_count)). 반드시 SELECT 문만 작성하고 LIMIT 30 이하를 포함하라.

중요: 응답은 반드시 순수 JSON 객체 하나만 출력하라. 코드블록(```)이나 부연 설명을 붙이지 마라."""


def check_and_consume_quota(ip: str, has_user_key: bool) -> tuple[bool, int]:
    """무료 키 사용 시 IP당 일일 횟수 제한 확인. (허용여부, 남은횟수)"""
    if has_user_key:
        return True, 999
    today_str = datetime.now(KST).strftime("%Y-%m-%d")
    if len(_IP_QUOTA) > 2000:
        _IP_QUOTA.clear()
    key = (ip, today_str)
    used = _IP_QUOTA.get(key, 0)
    if used >= FREE_DAILY_LIMIT:
        return False, 0
    _IP_QUOTA[key] = used + 1
    return True, max(0, FREE_DAILY_LIMIT - (used + 1))


def _history_db_exists() -> bool:
    return bool(HISTORY_DB_PATH and os.path.exists(HISTORY_DB_PATH))


def _open_readonly_history():
    uri = f"file:{HISTORY_DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3.0)
    conn.execute("PRAGMA query_only = ON;")
    start_t = time.monotonic()

    def _timeout_handler():
        return 1 if (time.monotonic() - start_t) > 1.5 else 0

    conn.set_progress_handler(_timeout_handler, 10000)
    return conn


# ==================== 챗봇 전용 도구 구현 ====================

def tool_get_top_authors(scope: str = "90d", kind: str = "fixed", limit: int = 10):
    limit = max(1, min(int(limit or 10), 50))
    now_kst = datetime.now(KST).replace(tzinfo=None)
    today_start = datetime.combine(now_kst.date(), datetime.min.time())
    yesterday_start = today_start - timedelta(days=1)

    kind_filter = ""
    if kind == "fixed":
        kind_filter = " AND author_code !~ '^\\d+\\.\\d+'"
    elif kind == "ip":
        kind_filter = " AND author_code ~ '^\\d+\\.\\d+'"

    # 90일 이전 과거 날짜(YYYY-MM-DD)는 PostgreSQL이 아닌 112만 건 히스토리 SQLite DB에서 조회
    if re.match(r"^\d{4}-\d{2}-\d{2}$", str(scope)):
        d_start = datetime.strptime(scope, "%Y-%m-%d")
        cutoff_90d = now_kst - timedelta(days=88)
        if d_start < cutoff_90d:
            if not _history_db_exists():
                return {"error": f"{scope}는 90일 이전 과거 날짜이며 히스토리 DB가 연결되어 있지 않습니다."}
            sconn = _open_readonly_history()
            try:
                rows = sconn.execute(
                    """
                    SELECT author_code, nickname, COUNT(*) AS cnt
                    FROM posts
                    WHERE created_at >= ? AND created_at <= ?
                      AND author_code != ''
                    GROUP BY author_code
                    ORDER BY cnt DESC
                    LIMIT 100
                    """,
                    (f"{scope} 00:00:00", f"{scope} 23:59:59"),
                ).fetchall()
            finally:
                sconn.close()
            filtered = []
            for acode, nick, cnt in rows:
                is_ip = bool(re.match(r"^\d+\.\d+", acode or ""))
                if kind == "fixed" and is_ip:
                    continue
                if kind == "ip" and not is_ip:
                    continue
                filtered.append((acode, nick, cnt))
                if len(filtered) >= limit:
                    break
            return {
                "source": "history_db (전체 히스토리 DB)",
                "scope": scope,
                "kind": kind,
                "authors": [
                    {"rank": i, "author_code": r[0], "nickname": r[1] or "ㅇㅇ", "post_count": r[2]}
                    for i, r in enumerate(filtered, 1)
                ],
            }

    with get_db() as conn:
        with conn.cursor() as cur:
            if scope == "all_time":
                cur.execute(f"""
                    SELECT author_code, latest_nickname, total_posts_seen, first_post_at, last_post_at
                    FROM author_profiles
                    WHERE author_code IS NOT NULL AND author_code != '' {kind_filter}
                    ORDER BY total_posts_seen DESC
                    LIMIT %s
                """, (limit,))
                rows = cur.fetchall()
                return {
                    "scope": "all_time (개설 이후 전체 누적)",
                    "kind": kind,
                    "authors": [
                        {
                            "rank": i,
                            "author_code": r[0],
                            "nickname": r[1] or "ㅇㅇ",
                            "post_count": r[2],
                            "first_post": r[3].strftime("%Y-%m-%d") if r[3] else "",
                            "last_post": r[4].strftime("%Y-%m-%d %H:%M") if r[4] else "",
                        }
                        for i, r in enumerate(rows, 1)
                    ],
                }

            where_dt = ""
            params = []
            if scope == "today":
                where_dt = "AND created_at >= %s"
                params.append(today_start)
            elif scope == "yesterday":
                where_dt = "AND created_at >= %s AND created_at < %s"
                params.extend([yesterday_start, today_start])
            elif scope in ("7d", "30d", "90d"):
                d_num = int(scope[:-1])
                where_dt = "AND created_at >= %s"
                params.append(now_kst - timedelta(days=d_num))
            elif re.match(r"^\d{4}-\d{2}-\d{2}$", str(scope)):
                d_start = datetime.strptime(scope, "%Y-%m-%d")
                where_dt = "AND created_at >= %s AND created_at < %s"
                params.extend([d_start, d_start + timedelta(days=1)])

            cur.execute(f"""
                SELECT
                    author_code,
                    COALESCE(MODE() WITHIN GROUP (ORDER BY nickname), 'ㅇㅇ') AS nick,
                    COUNT(*) AS cnt
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND author_code IS NOT NULL AND author_code != ''
                  {kind_filter}
                  {where_dt}
                GROUP BY author_code
                ORDER BY cnt DESC
                LIMIT %s
            """, tuple(params + [limit]))
            rows = cur.fetchall()
            return {
                "scope": scope,
                "kind": kind,
                "authors": [
                    {"rank": i, "author_code": r[0], "nickname": r[1] or "ㅇㅇ", "post_count": r[2]}
                    for i, r in enumerate(rows, 1)
                ],
            }


def tool_get_posts_by_date(date: str, order: str = "first", limit: int = 5):
    limit = max(1, min(int(limit or 5), 15))
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(date or "")):
        return {"error": "날짜는 YYYY-MM-DD 형식이어야 합니다."}

    target_dt = datetime.strptime(date, "%Y-%m-%d")
    cutoff_90d = datetime.now(KST).replace(tzinfo=None) - timedelta(days=88)

    # 최근 90일 이내면 PostgreSQL dc_posts 우선
    if target_dt >= cutoff_90d:
        order_sql = "post_id ASC" if order == "first" else "post_id DESC"
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(f"""
                    SELECT post_id, title, nickname, author_code, created_at
                    FROM dc_posts
                    WHERE gallery_id = 'rescene1' AND is_deleted = FALSE
                      AND created_at >= %s AND created_at < %s
                    ORDER BY {order_sql}
                    LIMIT %s
                """, (target_dt, target_dt + timedelta(days=1), limit))
                rows = cur.fetchall()
        return {
            "source": "dc_posts (90일 내)",
            "date": date,
            "order": order,
            "posts": [
                {
                    "post_id": r[0],
                    "title": r[1],
                    "nickname": r[2] or "ㅇㅇ",
                    "author_code": r[3] or "",
                    "created_at": r[4].strftime("%Y-%m-%d %H:%M:%S") if r[4] else "",
                }
                for r in rows
            ],
        }

    # 90일 이전이면 로컬 SQLite 히스토리 DB 조회
    if not _history_db_exists():
        return {"error": f"{date}는 90일 이전 과거 데이터이며, 현재 서버에 히스토리 DB가 연결되어 있지 않습니다."}

    order_sql = "post_id ASC"
    if order == "last":
        order_sql = "post_id DESC"
    elif order == "top":
        order_sql = "(recommend_count * 2 + reply_count) DESC, post_id ASC"

    sconn = _open_readonly_history()
    try:
        rows = sconn.execute(
            f"""
            SELECT post_id, title, nickname, author_code, created_at, reply_count, recommend_count
            FROM posts
            WHERE created_at >= ? AND created_at <= ?
            ORDER BY {order_sql}
            LIMIT ?
            """,
            (f"{date} 00:00:00", f"{date} 23:59:59", limit),
        ).fetchall()
    finally:
        sconn.close()

    return {
        "source": "history_db (전체 아카이브)",
        "date": date,
        "order": order,
        "posts": [
            {
                "post_id": r[0],
                "title": r[1],
                "nickname": r[2],
                "author_code": r[3],
                "created_at": r[4],
                "reply_count": r[5],
                "recommend_count": r[6],
            }
            for r in rows
        ],
    }


def tool_search_posts(keyword: str, sort: str = "recent", start_date: str = "", end_date: str = "", limit: int = 20):
    kw = (keyword or "").strip()
    if not kw:
        return {"error": "검색어가 비어 있습니다."}
    limit = max(1, min(int(limit or 20), 30))
    terms = [t.strip() for t in re.split(r"\s+", kw) if t.strip()][:4]

    results = []
    # 1) 히스토리 DB가 있으면 전체 기간 제목 검색(공백 기준 다중 단어 AND 매칭 + 댓글/추천순 지원)
    if _history_db_exists():
        order_map = {
            "oldest": "post_id ASC",
            "replies": "reply_count DESC, post_id DESC",
            "recommends": "recommend_count DESC, post_id DESC",
            "recent": "post_id DESC",
        }
        order_sql = order_map.get(sort, "post_id DESC")
        wheres = ["title LIKE ?" for _ in terms]
        params = [f"%{t}%" for t in terms]
        if start_date and re.match(r"^\d{4}-\d{2}-\d{2}$", start_date):
            wheres.append("created_at >= ?")
            params.append(f"{start_date} 00:00:00")
        if end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", end_date):
            wheres.append("created_at <= ?")
            params.append(f"{end_date} 23:59:59")

        sconn = _open_readonly_history()
        try:
            rows = sconn.execute(
                f"""
                SELECT post_id, title, nickname, author_code, created_at, reply_count, recommend_count
                FROM posts
                WHERE {' AND '.join(wheres)}
                ORDER BY {order_sql}
                LIMIT ?
                """,
                tuple(params + [limit]),
            ).fetchall()
        finally:
            sconn.close()

        for r in rows:
            results.append({
                "post_id": r[0],
                "title": r[1],
                "nickname": r[2],
                "author_code": r[3],
                "created_at": r[4],
                "reply_count": r[5],
                "recommend_count": r[6],
            })
        return {"source": "history_db", "keyword": kw, "count": len(results), "posts": results}

    # 2) 히스토리 DB 없으면 PostgreSQL 90일 내 제목+본문 다중 단어 AND 검색
    order_sql = "post_id ASC" if sort == "oldest" else "post_id DESC"
    pg_wheres = ["(title ILIKE %s OR content ILIKE %s)" for _ in terms]
    pg_params = []
    for t in terms:
        pg_params.extend([f"%{t}%", f"%{t}%"])
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT post_id, title, nickname, author_code, created_at
                FROM dc_posts
                WHERE gallery_id = 'rescene1' AND is_deleted = FALSE
                  AND {' AND '.join(pg_wheres)}
                ORDER BY {order_sql}
                LIMIT %s
            """, tuple(pg_params + [limit]))
            rows = cur.fetchall()
    return {
        "source": "dc_posts (90일 내)",
        "keyword": kw,
        "count": len(rows),
        "posts": [
            {
                "post_id": r[0],
                "title": r[1],
                "nickname": r[2] or "ㅇㅇ",
                "author_code": r[3] or "",
                "created_at": r[4].strftime("%Y-%m-%d %H:%M:%S") if r[4] else "",
            }
            for r in rows
        ],
    }


def tool_get_post_content(post_id: int):
    pid = int(post_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT post_id, title, content, nickname, author_code, created_at
                FROM dc_posts
                WHERE post_id = %s AND is_deleted = FALSE
            """, (pid,))
            row = cur.fetchone()
    if row and row[2] and row[2].strip() not in ("", "__EMPTY__"):
        return {
            "source": "dc_posts",
            "post_id": row[0],
            "title": row[1],
            "nickname": row[3] or "ㅇㅇ",
            "author_code": row[4] or "",
            "created_at": row[5].strftime("%Y-%m-%d %H:%M:%S") if row[5] else "",
            "content": row[2][:2500],
        }

    # DB에 없으면 디시인사이드 원문 온디맨드 1건 조회
    try:
        url = f"https://gall.dcinside.com/mgallery/board/view/?id=rescene1&no={pid}"
        raw = urllib.request.urlopen(
            urllib.request.Request(url, headers={"User-Agent": UA_PC}),
            timeout=8,
        ).read().decode("utf-8", errors="ignore")
        tit_m = re.search(r'<span class="title_subject">(.*?)</span>', raw, re.S)
        tit = html_lib.unescape(re.sub(r"<[^>]+>", "", tit_m.group(1))).strip() if tit_m else ""
        body_m = re.search(r'<div class="write_div"[^>]*>(.*?)</div>\s*<!-- //본문 -->', raw, re.S)
        if not body_m:
            body_m = re.search(r'<div class="write_div"[^>]*>(.*?)<div class="btn_recommend_box', raw, re.S)
        body = ""
        if body_m:
            txt = re.sub(r"<script.*?</script>", "", body_m.group(1), flags=re.S)
            txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.I)
            txt = re.sub(r"</p>|</div>", "\n", txt, flags=re.I)
            txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", txt))
            body = "\n".join(line.strip() for line in txt.splitlines() if line.strip())
        return {
            "source": "dcinside_live",
            "post_id": pid,
            "url": url,
            "title": tit,
            "content": body[:2500] if body else "(본문 텍스트 없음 / 이미지 글)",
        }
    except Exception as e:
        return {"error": f"#{pid} 원문을 조회할 수 없습니다: {e}"}


def tool_get_member_si_stats(date: str = ""):
    from app import api_member_si
    data = api_member_si(days=7)
    target = (date or "").strip()
    if target:
        for d in data.get("daily", []):
            if d["date"] == target:
                return d
    return data["daily"][0] if data.get("daily") else {}


def tool_get_member_si_participants(date: str = "", slot_key: str = "all", min_count: int = 1, limit: int = 20):
    from app import MEMBER_SI_SLOTS
    now_kst = datetime.now(KST).replace(tzinfo=None)
    if date and re.match(r"^\d{4}-\d{2}-\d{2}$", str(date).strip()):
        target_date = datetime.strptime(date.strip(), "%Y-%m-%d").date()
    else:
        target_date = now_kst.date()

    min_count = max(1, int(min_count or 1))
    limit = max(1, min(int(limit or 20), 30))
    start_dt = datetime.combine(target_date, datetime.min.time())
    end_dt = start_dt + timedelta(days=1)

    slot = next((s for s in MEMBER_SI_SLOTS if s["key"] == slot_key), None)
    if slot:
        am_h, am_m = slot["am"]
        pm_h, pm_m = slot["pm"]
        time_cond = "((EXTRACT(HOUR FROM created_at)::int = %s AND EXTRACT(MINUTE FROM created_at)::int = %s) OR (EXTRACT(HOUR FROM created_at)::int = %s AND EXTRACT(MINUTE FROM created_at)::int = %s))"
        time_params = [am_h, am_m, pm_h, pm_m]
        slot_label = slot["name"]
    else:
        time_cond = """(
            (EXTRACT(HOUR FROM created_at)::int IN (3, 15) AND EXTRACT(MINUTE FROM created_at)::int = 26) OR
            (EXTRACT(HOUR FROM created_at)::int IN (5, 17) AND EXTRACT(MINUTE FROM created_at)::int = 25) OR
            (EXTRACT(HOUR FROM created_at)::int IN (8, 20) AND EXTRACT(MINUTE FROM created_at)::int = 19) OR
            (EXTRACT(HOUR FROM created_at)::int IN (10, 22) AND EXTRACT(MINUTE FROM created_at)::int = 11) OR
            (EXTRACT(HOUR FROM created_at)::int IN (11, 23) AND EXTRACT(MINUTE FROM created_at)::int IN (27, 29))
        )"""
        time_params = []
        slot_label = "전체 멤버시·데뷔시"

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT
                    COALESCE(NULLIF(author_code, ''), '') AS acode,
                    COALESCE((ARRAY_AGG(nickname ORDER BY created_at DESC, post_id DESC))[1], 'ㅇㅇ') AS nick,
                    COUNT(*) AS total_cnt,
                    COUNT(DISTINCT (EXTRACT(HOUR FROM created_at)::int * 100 + EXTRACT(MINUTE FROM created_at)::int)) AS distinct_slots
                FROM dc_posts
                WHERE gallery_id = 'rescene1'
                  AND is_deleted = FALSE
                  AND created_at >= %s
                  AND created_at < %s
                  AND title ~ '(시|ㅅ\\s*ㅣ)'
                  AND {time_cond}
                GROUP BY COALESCE(NULLIF(author_code, ''), ''),
                         CASE WHEN COALESCE(NULLIF(author_code, ''), '') = '' THEN nickname ELSE '' END
                HAVING COUNT(*) >= %s
                ORDER BY total_cnt DESC, nick ASC
                LIMIT %s
            """, tuple([start_dt, end_dt] + time_params + [min_count, limit]))
            rows = cur.fetchall()

    return {
        "date": target_date.strftime("%Y-%m-%d"),
        "slot": slot_label,
        "min_count": min_count,
        "participants": [
            {
                "author_code": r[0],
                "nickname": r[1] or "ㅇㅇ",
                "total_count": r[2],
                "distinct_time_slots": r[3],
                "duplicate_extra_posts": max(0, r[2] - r[3]),
            }
            for r in rows
        ],
    }


def tool_get_gallery_summary(days: int = 7):
    from app import api_archive_stats
    days = max(7, min(int(days or 7), 90))
    data = api_archive_stats(days=days)
    return {
        "summary": data.get("summary"),
        "live_presence": {k: v for k, v in (data.get("live_presence") or {}).items() if k != "pulse"},
    }


def tool_get_author_profile(query: str):
    q = (query or "").strip()
    if not q:
        return {"error": "검색할 닉네임이나 식별코드를 입력해 주세요."}

    now_kst = datetime.now(KST).replace(tzinfo=None)
    today_start = datetime.combine(now_kst.date(), datetime.min.time())
    yesterday_start = today_start - timedelta(days=1)

    with get_db() as conn:
        with conn.cursor() as cur:
            # 1) author_code 정확 일치 -> 2) latest_nickname 일치 -> 3) 이전 닉네임 세션 일치
            cur.execute("""
                SELECT author_code, latest_nickname, first_post_at, last_post_at, total_posts_seen, first_post_id, first_post_title
                FROM author_profiles
                WHERE LOWER(author_code) = LOWER(%s)
                   OR LOWER(latest_nickname) = LOWER(%s)
                ORDER BY (LOWER(author_code) = LOWER(%s)) DESC, total_posts_seen DESC
                LIMIT 1
            """, (q, q, q))
            prof = cur.fetchone()
            if not prof:
                cur.execute("""
                    SELECT p.author_code, p.latest_nickname, p.first_post_at, p.last_post_at, p.total_posts_seen, p.first_post_id, p.first_post_title
                    FROM author_nickname_sessions s
                    JOIN author_profiles p ON p.author_code = s.author_code
                    WHERE LOWER(s.nickname) = LOWER(%s) OR s.nickname ILIKE %s
                    ORDER BY (LOWER(s.nickname) = LOWER(%s)) DESC, p.total_posts_seen DESC
                    LIMIT 1
                """, (q, f"%{q}%", q))
                prof = cur.fetchone()
            if not prof:
                return {"error": f"'{q}'에 해당하는 고닉 프로필을 찾지 못했습니다."}

            acode = prof[0]
            cur.execute("""
                SELECT
                    COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= %s),
                    COUNT(*) FILTER (WHERE created_at >= %s AND created_at < %s)
                FROM dc_posts
                WHERE gallery_id = 'rescene1' AND author_code = %s AND is_deleted = FALSE
            """, (today_start, yesterday_start, today_start, acode))
            cnt_90d, today_cnt, yest_cnt = cur.fetchone()

            cur.execute("""
                SELECT nickname, first_seen_at, last_seen_at, post_count
                FROM author_nickname_sessions
                WHERE author_code = %s
                ORDER BY last_seen_at DESC, session_id DESC
                LIMIT 15
            """, (acode,))
            nicks = [
                {
                    "nickname": r[0],
                    "first_seen": r[1].strftime("%Y-%m-%d") if r[1] else "",
                    "last_seen": r[2].strftime("%Y-%m-%d") if r[2] else "",
                    "post_count": r[3],
                }
                for r in cur.fetchall()
            ]

            cur.execute("""
                SELECT post_id, title, created_at
                FROM dc_posts
                WHERE gallery_id = 'rescene1' AND author_code = %s AND is_deleted = FALSE
                ORDER BY created_at DESC
                LIMIT 5
            """, (acode,))
            recent = [
                {"post_id": r[0], "title": r[1], "created_at": r[2].strftime("%Y-%m-%d %H:%M") if r[2] else ""}
                for r in cur.fetchall()
            ]

    return {
        "author_code": acode,
        "latest_nickname": prof[1] or "ㅇㅇ",
        "first_post_at": prof[2].strftime("%Y-%m-%d %H:%M") if prof[2] else "",
        "last_post_at": prof[3].strftime("%Y-%m-%d %H:%M") if prof[3] else "",
        "total_posts_all_time": max(prof[4] or 0, cnt_90d or 0),
        "posts_90d": cnt_90d or 0,
        "posts_today": today_cnt or 0,
        "posts_yesterday": yest_cnt or 0,
        "first_post": {"post_id": prof[5], "title": prof[6] or ""},
        "nickname_history": nicks,
        "recent_posts": recent,
    }


def tool_compare_authors(queries: list):
    if not isinstance(queries, list) or not queries:
        return {"error": "비교할 작성자 목록(queries)이 필요합니다."}
    items = []
    for q in queries[:4]:
        res = tool_get_author_profile(str(q))
        if "error" in res:
            items.append({"query": q, "error": res["error"]})
        else:
            items.append({
                "nickname": res["latest_nickname"],
                "author_code": res["author_code"],
                "total_posts_all_time": res["total_posts_all_time"],
                "posts_90d": res["posts_90d"],
                "posts_today": res["posts_today"],
                "posts_yesterday": res["posts_yesterday"],
                "first_post_at": res["first_post_at"],
                "last_post_at": res["last_post_at"],
            })
    return {"comparison": items}


def tool_get_recent_topics(limit: int = 10):
    from app import get_recent_topics
    limit = max(1, min(int(limit or 10), 20))
    topics = get_recent_topics(limit=limit)
    return {
        "topics": [
            {
                "title": t.get("title"),
                "time_display": t.get("time_display"),
                "is_ongoing": t.get("is_ongoing"),
                "post_count": t.get("post_count"),
                "summary": t.get("summary"),
                "keywords": (t.get("keyword_list") or [])[:5],
            }
            for t in topics
        ]
    }


def tool_get_legendary_posts(sort: str = "recommends", start_date: str = "", end_date: str = "", limit: int = 10):
    if not _history_db_exists():
        return {"error": "히스토리 DB가 연결되어 있지 않습니다."}
    limit = max(1, min(int(limit or 10), 25))
    order_map = {
        "recommends": "recommend_count DESC, reply_count DESC",
        "replies": "reply_count DESC, recommend_count DESC",
        "views": "view_count DESC, recommend_count DESC",
    }
    order_sql = order_map.get(sort, order_map["recommends"])
    wheres = ["1=1"]
    params = []
    if start_date and re.match(r"^\d{4}-\d{2}-\d{2}$", start_date):
        wheres.append("created_at >= ?")
        params.append(f"{start_date} 00:00:00")
    if end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", end_date):
        wheres.append("created_at <= ?")
        params.append(f"{end_date} 23:59:59")

    sconn = _open_readonly_history()
    try:
        rows = sconn.execute(
            f"""
            SELECT post_id, created_at, nickname, author_code, recommend_count, reply_count, view_count, title
            FROM posts
            WHERE {' AND '.join(wheres)}
            ORDER BY {order_sql}
            LIMIT ?
            """,
            tuple(params + [limit]),
        ).fetchall()
    finally:
        sconn.close()

    return {
        "sort": sort,
        "posts": [
            {
                "post_id": r[0],
                "created_at": r[1],
                "nickname": r[2],
                "author_code": r[3],
                "recommend_count": r[4],
                "reply_count": r[5],
                "view_count": r[6],
                "title": r[7],
            }
            for r in rows
        ],
    }


def tool_get_daily_volume_ranking(mode: str = "days", start_date: str = "", end_date: str = "", limit: int = 15):
    if not _history_db_exists():
        return {"error": "히스토리 DB가 연결되어 있지 않습니다."}
    limit = max(1, min(int(limit or 15), 36))
    wheres = ["1=1"]
    params = []
    if start_date and re.match(r"^\d{4}-\d{2}-\d{2}$", start_date):
        wheres.append("created_at >= ?")
        params.append(f"{start_date} 00:00:00")
    if end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", end_date):
        wheres.append("created_at <= ?")
        params.append(f"{end_date} 23:59:59")

    sconn = _open_readonly_history()
    try:
        if mode == "monthly":
            rows = sconn.execute(
                f"SELECT substr(created_at, 1, 7) AS ym, COUNT(*) AS cnt FROM posts WHERE {' AND '.join(wheres)} GROUP BY ym ORDER BY ym ASC",
                tuple(params),
            ).fetchall()
            return {"mode": "monthly", "months": [{"month": r[0], "post_count": r[1]} for r in rows]}

        rows = sconn.execute(
            f"SELECT substr(created_at, 1, 10) AS d, COUNT(*) AS cnt FROM posts WHERE {' AND '.join(wheres)} GROUP BY d ORDER BY cnt DESC LIMIT ?",
            tuple(params + [limit]),
        ).fetchall()
        return {"mode": "days", "top_days": [{"date": r[0], "post_count": r[1]} for r in rows]}
    finally:
        sconn.close()


def tool_get_first_mentions(keyword: str, limit: int = 5):
    kw = (keyword or "").strip()
    if not kw:
        return {"error": "검색어가 비어 있습니다."}
    if not _history_db_exists():
        return {"error": "히스토리 DB가 연결되어 있지 않습니다."}
    limit = max(1, min(int(limit or 5), 15))
    sconn = _open_readonly_history()
    try:
        rows = sconn.execute(
            """
            SELECT post_id, created_at, nickname, author_code, reply_count, recommend_count, title
            FROM posts
            WHERE title LIKE ?
            ORDER BY post_id ASC
            LIMIT ?
            """,
            (f"%{kw}%", limit),
        ).fetchall()
    finally:
        sconn.close()
    return {
        "keyword": kw,
        "first_posts": [
            {
                "post_id": r[0],
                "created_at": r[1],
                "nickname": r[2],
                "author_code": r[3],
                "reply_count": r[4],
                "recommend_count": r[5],
                "title": r[6],
            }
            for r in rows
        ],
    }


def tool_run_readonly_sql(sql: str):
    if not _history_db_exists():
        return {"error": "현재 서버에 112만 건 히스토리 SQLite DB가 없어 임의 SQL 조회를 사용할 수 없습니다."}
    cleaned = (sql or "").strip().rstrip(";")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
        return {"error": "보안상 SELECT 또는 WITH 쿼리만 허용됩니다."}
    if re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|ATTACH|DETACH|PRAGMA|VACUUM|CREATE|REPLACE)\b", cleaned, re.IGNORECASE):
        return {"error": "허용되지 않는 SQL 키워드가 포함되어 있습니다."}
    if ";" in cleaned:
        return {"error": "단일 SQL 문장만 실행할 수 있습니다."}
    if not re.search(r"\bLIMIT\s+\d+\b", cleaned, re.IGNORECASE):
        cleaned = f"{cleaned} LIMIT 30"

    sconn = _open_readonly_history()
    try:
        cur = sconn.execute(cleaned)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(30)
        return {"columns": cols, "rows": [list(r) for r in rows]}
    except Exception as e:
        return {"error": f"SQL 실행 오류: {e}"}
    finally:
        sconn.close()


TOOL_DISPATCH = {
    "get_top_authors": tool_get_top_authors,
    "get_posts_by_date": tool_get_posts_by_date,
    "search_posts": tool_search_posts,
    "get_post_content": tool_get_post_content,
    "get_member_si_stats": tool_get_member_si_stats,
    "get_member_si_participants": tool_get_member_si_participants,
    "get_gallery_summary": tool_get_gallery_summary,
    "get_author_profile": tool_get_author_profile,
    "compare_authors": tool_compare_authors,
    "get_recent_topics": tool_get_recent_topics,
    "get_legendary_posts": tool_get_legendary_posts,
    "get_daily_volume_ranking": tool_get_daily_volume_ranking,
    "get_first_mentions": tool_get_first_mentions,
    "run_readonly_sql": tool_run_readonly_sql,
}


# ==================== LLM 호출 (Gemini / Groq) ====================

def _discover_gemini_models(api_key: str) -> list[str]:
    """사용자의 Gemini API 키에서 실제 generateContent를 지원하는 모델 목록을 자동 조회 (10분 캐시)"""
    now_ts = time.time()
    if _GEMINI_DISCOVERED_MODELS["models"] and (now_ts - _GEMINI_DISCOVERED_MODELS["ts"]) < 600:
        return _GEMINI_DISCOVERED_MODELS["models"]
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}&pageSize=100"
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        avail = []
        for m in data.get("models") or []:
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = (m.get("name") or "").replace("models/", "")
            if not name:
                continue
            if any(skip in name.lower() for skip in ("tts", "image", "embedding", "audio", "live", "lyria", "robotics", "computer-use", "deep-research")):
                continue
            avail.append(name)

        # 우선순위: flash-lite > gemma-4 > flash > gemma > 기타
        def _rank(n: str):
            nl = n.lower()
            if "flash-lite" in nl:
                return (0, nl)
            if "gemma-4" in nl:
                return (1, nl)
            if "flash" in nl:
                return (2, nl)
            if "gemma" in nl:
                return (3, nl)
            return (4, nl)

        avail.sort(key=_rank)
        if avail:
            _GEMINI_DISCOVERED_MODELS["ts"] = now_ts
            _GEMINI_DISCOVERED_MODELS["models"] = avail
        return avail
    except Exception:
        return []


def _call_gemini(api_key: str, messages: list, model: str) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    is_gemma = "gemma" in model.lower()
    contents = []
    for idx, m in enumerate(messages):
        role = "model" if m["role"] == "assistant" else "user"
        text = m["content"]
        if is_gemma and idx == 0 and role == "user":
            text = f"{SYSTEM_PROMPT}\n\n---\n{text}"
        contents.append({"role": role, "parts": [{"text": text}]})

    payload = {
        "contents": contents,
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 1800},
    }
    if not is_gemma:
        payload["system_instruction"] = {"parts": [{"text": SYSTEM_PROMPT}]}

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as he:
        err_body = ""
        try:
            err_body = he.read().decode("utf-8", errors="ignore")[:200]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {he.code} ({model}): {err_body}") from he
    cands = data.get("candidates") or []
    if not cands:
        raise RuntimeError(f"Gemini 응답이 비어 있습니다. ({model})")
    parts = cands[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts).strip()


def _call_groq(api_key: str, messages: list, model: str) -> str:
    url = "https://api.groq.com/openai/v1/chat/completions"
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + messages,
        "temperature": 0.3,
        "max_tokens": 1800,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "ResceneArchiveBot/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Groq 응답이 비어 있습니다.")
    return (choices[0].get("message", {}).get("content") or "").strip()


def _call_llm_with_fallback(provider: str, user_key: str, messages: list) -> tuple[str, str]:
    provider = (provider or "gemini").lower()
    if provider == "groq":
        key = user_key or SERVER_GROQ_KEY
        if not key:
            raise ValueError("Groq API 키가 설정되지 않았습니다. 본인 Groq API 키를 등록해 주세요.")
        last_err = None
        for m in GROQ_MODELS:
            try:
                return _call_groq(key, messages, m), f"groq/{m}"
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Groq 호출 실패: {last_err}")

    # Default: gemini
    key = user_key or SERVER_GEMINI_KEY
    if not key:
        if SERVER_GROQ_KEY and not user_key:
            return _call_llm_with_fallback("groq", "", messages)
        raise ValueError("Gemini API 키가 설정되지 않았습니다. 상단 설정에서 본인 Gemini 또는 Groq API 키를 등록해 주세요.")
    discovered = _discover_gemini_models(key)
    candidates = discovered[:6] if discovered else GEMINI_MODELS
    last_err = None
    for m in candidates:
        try:
            return _call_gemini(key, messages, m), f"gemini/{m}"
        except Exception as e:
            last_err = e
    raise RuntimeError(f"Gemini 호출 실패: {last_err}")


def _parse_json_action(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE).strip()
    try:
        return json.loads(txt)
    except Exception:
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return {"action": "final", "answer": raw_text}


def run_chatbot(
    question: str,
    provider: str = "gemini",
    user_api_key: str = "",
    client_ip: str = "unknown",
    history: list = None,
) -> dict:
    q = (question or "").strip()
    if len(q) < 2 or len(q) > 300:
        return {"ok": False, "error": "질문은 2자 이상 300자 이하로 입력해 주세요."}

    has_user_key = bool((user_api_key or "").strip())
    allowed, remaining = check_and_consume_quota(client_ip, has_user_key)
    if not allowed:
        return {
            "ok": False,
            "error": f"오늘 무료 질문 한도({FREE_DAILY_LIMIT}회)를 모두 사용했습니다. 본인 Gemini 또는 Groq API 키를 등록하면 제한 없이 이용할 수 있습니다.",
            "remaining_quota": 0,
        }

    now_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S (KST)")
    messages = []
    # 최근 대화 맥락 최대 6개 메시지(3턴) 포함
    if isinstance(history, list):
        for h in history[-6:]:
            if not isinstance(h, dict):
                continue
            role = h.get("role")
            content = str(h.get("content") or "").strip()[:800]
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": f"[현재 시각: {now_str}]\n질문: {q}"})
    used_tools = []
    used_model = ""

    try:
        for _ in range(3):
            raw_reply, used_model = _call_llm_with_fallback(provider, (user_api_key or "").strip(), messages)
            parsed = _parse_json_action(raw_reply)
            action = parsed.get("action")

            if action == "unrelated":
                return {
                    "ok": True,
                    "answer": parsed.get("answer") or "리센느 및 센갤 아카이브와 관련된 질문만 답변할 수 있습니다.",
                    "unrelated": True,
                    "tools_used": used_tools,
                    "model": used_model,
                    "remaining_quota": remaining,
                }

            if action == "tool":
                t_name = parsed.get("tool")
                t_args = parsed.get("args") or {}
                fn = TOOL_DISPATCH.get(t_name)
                if not fn:
                    tool_res = {"error": f"알 수 없는 도구: {t_name}"}
                else:
                    try:
                        tool_res = fn(**t_args)
                    except Exception as e:
                        tool_res = {"error": str(e)}
                used_tools.append(t_name)
                messages.append({"role": "assistant", "content": raw_reply})
                messages.append({
                    "role": "user",
                    "content": f"[도구 실행 결과 ({t_name})]\n{json.dumps(tool_res, ensure_ascii=False)}\n\n위 결과를 바탕으로 최종 답변 JSON을 작성하거나, 추가 조회가 필요하면 다른 도구를 호출하라.",
                })
                continue

            return {
                "ok": True,
                "answer": parsed.get("answer") or raw_reply,
                "tools_used": used_tools,
                "model": used_model,
                "remaining_quota": remaining,
            }

        # 3회 도구 호출 후 최종 정리 1회
        messages.append({"role": "user", "content": "이제 지금까지 수집한 도구 결과를 바탕으로 최종 답변 JSON({\"action\":\"final\",\"answer\":\"...\"})을 작성하라."})
        raw_reply, used_model = _call_llm_with_fallback(provider, (user_api_key or "").strip(), messages)
        parsed = _parse_json_action(raw_reply)
        return {
            "ok": True,
            "answer": parsed.get("answer") or raw_reply,
            "tools_used": used_tools,
            "model": used_model,
            "remaining_quota": remaining,
        }
    except ValueError as ve:
        return {"ok": False, "error": str(ve), "remaining_quota": remaining}
    except Exception as e:
        return {"ok": False, "error": f"챗봇 처리 중 오류가 발생했습니다: {e}", "remaining_quota": remaining}
