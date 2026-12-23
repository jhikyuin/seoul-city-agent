"""하루 한 번 용량과 수집 중단을 확인한다. 문제가 있으면 실패로 끝나 GitHub 메일이 온다."""
import os
import sys

import psycopg

from collect import ApiError, env, load_env

WARN_RATIO = 0.7
MAX_AGE_HOURS = {"bike": 2, "parking": 2, "parking_gu": 2, "forecast": 8}


def find_problems(conn, limit_mb):
    problems = []
    size_mb = conn.execute("select pg_database_size(current_database())").fetchone()[0] / 1024 / 1024
    print(f"DB 용량: {size_mb:.0f}MB / {limit_mb}MB")
    if size_mb > limit_mb * WARN_RATIO:
        problems.append(f"DB 용량이 {WARN_RATIO:.0%}를 넘음")
    ages = dict(conn.execute(
        """select source, extract(epoch from now() - max(started_at))::float / 3600
           from collection_run where ok group by source""").fetchall())
    for source, max_age in MAX_AGE_HOURS.items():
        age = ages.get(source)
        print(f"{source}: 마지막 성공 " + ("없음" if age is None else f"{age:.1f}시간 전"))
        if age is None or age > max_age:
            problems.append(f"{source} 수집이 {max_age}시간 넘게 멈춤")
    return problems


def main():
    load_env()
    try:
        with psycopg.connect(env("DATABASE_URL"), connect_timeout=15, prepare_threshold=None) as conn:
            problems = find_problems(conn, int(os.environ.get("DB_LIMIT_MB") or 500))
    except psycopg.Error as e:
        sys.exit(f"DB 오류: {type(e).__name__}")
    except ApiError as e:
        sys.exit(str(e))
    if problems:
        sys.exit("\n".join(problems))


if __name__ == "__main__":
    main()
