# seoul-city-agent

서울 도시 데이터 에이전트를 위한 저장소다. **지금은 데이터 수집기만 있다.**

GitHub Actions가 15분마다 `collector/collect.py`를 실행해 외부 Postgres에 저장한다.

| 데이터 | 주기 | 고유 키 |
|---|---|---|
| 따릉이 대여소별 자전거 수 | 15분 | 15분 단위 회차 |
| 시영주차장 주차 대수 (서울시 API) | 15분 | 주차장, API 기준 시각 |
| 구영 등 그 밖의 서울 주차장 주차 대수 (한국교통안전공단 API) | 15분 | 주차장, 15분 단위 회차 |
| 기상청 단기예보 (격자 60, 127) | 새 발표마다 (하루 8회) | 격자, 발표 시각, 대상 시각 |

## 설계 선택
- **따릉이는 한 회차를 배열 한 행으로 저장한다.** 대여소마다 한 행이면 8개월에 약 6,300만 행이라 무료 DB에 들어가지 않는다. 조회는 `bike_status` 뷰를 쓰거나, 대여소 하나면 `bikes[4]`(ST-4)처럼 바로 읽는다.
- **두 주차 API에 같은 주차장이 다른 이름으로 들어 있다.** 면수가 비슷하고 이름이나 지번까지 같을 때만 뺀다. 잘못 빼면 다시 받을 수 없지만 중복은 나중에 지울 수 있어, 일부 중복은 남긴다. `parking_lot.source`로 출처를 구분한다.
- **예보는 매번 "최신 발표분이 있는지"를 확인하고 없을 때만 받는다.** 예약 실행이 늦거나 빠져도 다음 실행이 채운다.
- **연속 3회 실패할 때 한 번만 메일을 보낸다.** 한두 번의 실패는 `collection_run`에만 남는다. DB에 접속하지 못하면 매번 실패한다.
- `health.yml`이 매일 용량(70%), 수집 중단, 마지막 커밋 날짜(35일)를 확인한다.

## 실행
```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env        # 값 채우기
psql "접속주소" -f sql/schema.sql   # 또는 DB 웹 콘솔의 SQL 편집기에 붙여넣기
.venv\Scripts\python collector\collect.py
.venv\Scripts\python -m unittest discover tests
```
`TEST_DATABASE_URL`을 지정하면 DB 테스트도 돌린다.

Actions에는 Secrets `SEOUL_API_KEY`, `KMA_API_KEY`, `PARKING_API_KEY`, `DATABASE_URL`이 필요하다.
