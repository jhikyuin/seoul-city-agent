-- 여러 번 실행해도 안전하다. 모든 시각은 timestamptz(내부 UTC)로 저장한다.

create table if not exists collection_run (
    id          bigint generated always as identity primary key,
    source      text        not null,
    started_at  timestamptz not null,
    finished_at timestamptz not null default clock_timestamp(), -- now()는 트랜잭션 시작 시각이라 쓰지 않는다
    ok          boolean     not null,
    row_count   integer     not null default 0,
    error       text
);
create index if not exists collection_run_source_time on collection_run (source, started_at);

create table if not exists bike_station (
    station_id text primary key,
    name       text not null,
    lat        double precision,
    lon        double precision,
    rack_count integer
);

-- 한 회차가 한 행이다. bikes[N]은 대여소 'ST-N'의 자전거 수이고, 응답에 없던 대여소는 NULL이다.
-- 대여소마다 한 행으로 두면 8개월에 약 6,300만 행이라 무료 DB에 들어가지 않는다.
create table if not exists bike_snapshot (
    slot_at      timestamptz primary key,  -- 수집 시각을 15분 단위로 내림 (API에 기준 시각이 없음)
    collected_at timestamptz not null,
    bikes        smallint[]  not null
);

-- (대여소, 회차)별 한 행으로 펼쳐 보는 뷰
create or replace view bike_status with (security_invoker = true) as
select 'ST-' || u.n as station_id, s.slot_at, u.bikes
from bike_snapshot s, unnest(s.bikes) with ordinality as u(bikes, n)
where u.bikes is not null;

create table if not exists parking_lot (
    lot_id   text primary key,
    name     text not null,
    address  text,
    capacity integer,
    source   text not null default 'seoul'  -- seoul: 서울시 API(시영), kotsa: 한국교통안전공단 API(구영 등)
);
alter table parking_lot add column if not exists source text not null default 'seoul';  -- 이미 만든 DB용

create table if not exists parking_status (
    lot_id      text        not null references parking_lot,
    measured_at timestamptz not null,  -- API가 알려준 기준 시각. source가 kotsa면 받은 시각을 15분 단위로 내림
    parked      integer     not null,
    primary key (lot_id, measured_at)
);

create table if not exists forecast (
    nx        smallint    not null,
    ny        smallint    not null,
    issued_at timestamptz not null,  -- 발표 시각
    target_at timestamptz not null,  -- 예보 대상 시각
    tmp       real,      -- 기온(℃)
    pop       smallint,  -- 강수확률(%)
    pty       smallint,  -- 강수형태 코드
    sky       smallint,  -- 하늘상태 코드
    reh       smallint,  -- 습도(%)
    wsd       real,      -- 풍속(m/s). 3시간 간격으로 바뀌는 먼 예보에서는 등급 코드다 (pcp, sno도 같음)
    pcp       text,      -- 1시간 강수량. "강수없음", "1mm 미만" 같은 문자열이라 원문 그대로 둔다
    sno       text,      -- 1시간 적설. 위와 같음
    primary key (nx, ny, issued_at, target_at)
);

-- Supabase의 공개 REST API로 읽거나 쓰지 못하게 막는다. 테이블 소유자 접속에는 영향이 없다.
alter table collection_run enable row level security;
alter table bike_station   enable row level security;
alter table bike_snapshot  enable row level security;
alter table parking_lot    enable row level security;
alter table parking_status enable row level security;
alter table forecast       enable row level security;
