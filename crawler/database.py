import os
import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from contextlib import contextmanager

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_NAME = os.getenv("DB_NAME", "dc_db")
DB_USER = os.getenv("DB_USER", "dc_user")
DB_PASS = os.getenv("DB_PASS", "dc_pass1234")

# Multi-threaded Connection Pool (Min 2, Max 30 connections)
db_pool = ThreadedConnectionPool(
    2, 30,
    host=DB_HOST,
    port=DB_PORT,
    dbname=DB_NAME,
    user=DB_USER,
    password=DB_PASS
)

@contextmanager
def get_db():
    conn = db_pool.getconn()
    try:
        yield conn
    finally:
        db_pool.putconn(conn)

def init_db():
    """테이블 및 pg_bigm 인덱스 초기화"""
    create_table_query = """
    CREATE TABLE IF NOT EXISTS dc_posts (
        post_id BIGINT PRIMARY KEY,
        gallery_id VARCHAR(50) NOT NULL,
        title VARCHAR(300) NOT NULL,
        content TEXT,
        nickname VARCHAR(100),
        author_code VARCHAR(50),
        created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        crawled_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
    );

    -- 2글자 이상 초고속 부분 일치 검색용 pg_bigm GIN 인덱스
    CREATE INDEX IF NOT EXISTS idx_posts_title_bigm ON dc_posts USING gin (title gin_bigm_ops);
    CREATE INDEX IF NOT EXISTS idx_posts_content_bigm ON dc_posts USING gin (content gin_bigm_ops);
    CREATE INDEX IF NOT EXISTS idx_posts_nickname_bigm ON dc_posts USING gin (nickname gin_bigm_ops);
    
    -- 식별코드(ID/IP) 완전 일치 고속 검색용 B-Tree 인덱스
    CREATE INDEX IF NOT EXISTS idx_posts_author_code ON dc_posts (author_code);
    CREATE INDEX IF NOT EXISTS idx_posts_author_code_bigm ON dc_posts USING gin (author_code gin_bigm_ops);
    
    -- 날짜 정렬 및 60일 롤링 삭제용 B-Tree 인덱스
    CREATE INDEX IF NOT EXISTS idx_posts_created_at ON dc_posts (created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_posts_gallery ON dc_posts (gallery_id);

    -- 잊힐 권리 보호 및 삭제된 게시글 아카이브 분리용 컬럼/인덱스
    ALTER TABLE dc_posts ADD COLUMN IF NOT EXISTS is_deleted BOOLEAN NOT NULL DEFAULT FALSE;
    ALTER TABLE dc_posts ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITHOUT TIME ZONE;
    ALTER TABLE dc_posts ADD COLUMN IF NOT EXISTS last_checked_at TIMESTAMP WITHOUT TIME ZONE;
    CREATE INDEX IF NOT EXISTS idx_posts_is_deleted ON dc_posts (is_deleted);
    CREATE INDEX IF NOT EXISTS idx_posts_deleted_at ON dc_posts (deleted_at DESC) WHERE is_deleted = TRUE;

    -- 실시간 갤러리 토픽 타임라인 테이블
    CREATE TABLE IF NOT EXISTS gallery_events (
        event_id SERIAL PRIMARY KEY,
        gallery_id VARCHAR(50) NOT NULL,
        window_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        window_end TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        cluster_id INT NOT NULL DEFAULT 1,
        topic_title VARCHAR(200) NOT NULL,
        topic_summary TEXT NOT NULL,
        mood_tag VARCHAR(100),
        keywords JSONB NOT NULL,
        post_count INT NOT NULL DEFAULT 0,
        sample_post_ids BIGINT[] DEFAULT '{}',
        created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_gallery_events_start ON gallery_events (window_start DESC);
    CREATE INDEX IF NOT EXISTS idx_gallery_events_gallery ON gallery_events (gallery_id);

    -- 기준 미달(8건 미만) 소규모 잡담 이벤트 정리
    DELETE FROM gallery_events WHERE post_count < 8;

    -- 실시간 토픽 분석기 자동/수동 학습 노트 테이블
    CREATE TABLE IF NOT EXISTS learning_notes (
        note_id SERIAL PRIMARY KEY,
        gallery_id VARCHAR(50) NOT NULL DEFAULT 'rescene1',
        pattern_type VARCHAR(30) NOT NULL,
        target_text TEXT NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'active',
        hit_count INT NOT NULL DEFAULT 0,
        hour_spread INT NOT NULL DEFAULT 0,
        author_count INT NOT NULL DEFAULT 0,
        max_lift FLOAT NOT NULL DEFAULT 0.0,
        reason TEXT,
        sample_text TEXT,
        is_manual BOOLEAN NOT NULL DEFAULT FALSE,
        updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
        created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
        UNIQUE(gallery_id, pattern_type, target_text)
    );
    CREATE INDEX IF NOT EXISTS idx_learning_notes_gallery_status ON learning_notes (gallery_id, status);

    -- 디스코드 실시간 토픽 알림 웹훅 테이블
    CREATE TABLE IF NOT EXISTS discord_webhooks (
        webhook_id SERIAL PRIMARY KEY,
        gallery_id VARCHAR(50) NOT NULL DEFAULT 'rescene1',
        webhook_url TEXT NOT NULL UNIQUE,
        channel_name VARCHAR(100) DEFAULT '',
        is_active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
        last_sent_at TIMESTAMP WITHOUT TIME ZONE
    );
    CREATE INDEX IF NOT EXISTS idx_discord_webhooks_gallery_active ON discord_webhooks (gallery_id, is_active);

    -- 이전 배포 시 반복 실행된 +9시간 보정으로 미래 시각이 된 deleted_at 복구 (멱등)
    UPDATE dc_posts
    SET deleted_at = deleted_at - INTERVAL '9 hours'
    WHERE is_deleted = TRUE
      AND deleted_at > (NOW() AT TIME ZONE 'Asia/Seoul');

    -- 일별 사이트 조회수 및 방문자 통계 테이블
    CREATE TABLE IF NOT EXISTS site_daily_stats (
        stat_date DATE PRIMARY KEY,
        page_views INTEGER NOT NULL DEFAULT 0,
        unique_visitors INTEGER NOT NULL DEFAULT 0,
        search_views INTEGER NOT NULL DEFAULT 0,
        content_views INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
    );

    -- 일별 고유 방문자(UV) 및 접속 IP 통계 테이블
    CREATE TABLE IF NOT EXISTS site_daily_visitors (
        stat_date DATE NOT NULL,
        visitor_hash VARCHAR(64) NOT NULL,
        ip_address VARCHAR(64) NOT NULL DEFAULT '',
        user_agent TEXT DEFAULT '',
        country VARCHAR(16) NOT NULL DEFAULT '',
        hit_count INTEGER NOT NULL DEFAULT 1,
        search_count INTEGER NOT NULL DEFAULT 0,
        content_count INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
        last_seen_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW(),
        PRIMARY KEY (stat_date, visitor_hash)
    );
    ALTER TABLE site_daily_visitors ADD COLUMN IF NOT EXISTS country VARCHAR(16) NOT NULL DEFAULT '';
    CREATE INDEX IF NOT EXISTS idx_site_daily_visitors_date_seen ON site_daily_visitors (stat_date DESC, last_seen_at DESC);

    -- 90일 보관 정책과 분리된 영구 작성자(식별코드) 프로필 & 닉네임 이력 테이블
    CREATE TABLE IF NOT EXISTS author_profiles (
        author_code VARCHAR(50) PRIMARY KEY,
        latest_nickname VARCHAR(100) NOT NULL DEFAULT 'ㅇㅇ',
        first_post_at TIMESTAMP WITHOUT TIME ZONE,
        first_post_id BIGINT,
        first_post_title TEXT DEFAULT '',
        last_post_at TIMESTAMP WITHOUT TIME ZONE,
        total_posts_seen INTEGER NOT NULL DEFAULT 0,
        updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT NOW()
    );
    ALTER TABLE author_profiles ADD COLUMN IF NOT EXISTS first_post_id BIGINT;
    ALTER TABLE author_profiles ADD COLUMN IF NOT EXISTS first_post_title TEXT DEFAULT '';

    CREATE TABLE IF NOT EXISTS author_nickname_sessions (
        session_id SERIAL PRIMARY KEY,
        author_code VARCHAR(50) NOT NULL,
        nickname VARCHAR(100) NOT NULL,
        first_seen_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        last_seen_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
        post_count INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX IF NOT EXISTS idx_author_nick_sess_code ON author_nickname_sessions (author_code, last_seen_at DESC, session_id DESC);
    CREATE INDEX IF NOT EXISTS idx_author_nick_sess_first ON author_nickname_sessions (author_code, first_seen_at ASC, session_id ASC);
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(91827364)")
            cur.execute(create_table_query)
            cur.execute("SELECT 1 FROM author_nickname_sessions LIMIT 1")
            if cur.fetchone() is None:
                cur.execute("TRUNCATE author_profiles, author_nickname_sessions")
                print("⏳ author_profiles 초기 백필 진행 중...")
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
                    ON CONFLICT (author_code) DO NOTHING
                """)
            else:
                cur.execute("""
                    UPDATE author_profiles ap
                    SET first_post_id = sub.pid,
                        first_post_title = sub.tit
                    FROM (
                        SELECT DISTINCT ON (author_code) author_code, post_id AS pid, title AS tit
                        FROM dc_posts
                        WHERE gallery_id = 'rescene1' AND author_code IS NOT NULL AND author_code != ''
                        ORDER BY author_code, created_at ASC, post_id ASC
                    ) sub
                    WHERE ap.author_code = sub.author_code
                      AND ap.first_post_id IS NULL;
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
                print("✅ author_profiles 초기 백필 완료!")
        conn.commit()
    print("✅ DB 테이블 및 pg_bigm 인덱스 초기화 완료!")

if __name__ == "__main__":
    init_db()
