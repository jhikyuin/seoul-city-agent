-- 1) 수집 공백: 성공한 실행 사이가 따릉이·주차 25분, 예보 7시간을 넘는 구간 (마지막 성공부터 지금까지 포함)
with ok as (
    select source, started_at from collection_run where ok
    union all
    select distinct source, now() from collection_run
), pairs as (
    select source, started_at as gap_end,
           lag(started_at) over (partition by source order by started_at) as gap_start
    from ok
)
select source,
       gap_start at time zone 'Asia/Seoul' as gap_start_kst,
       gap_end   at time zone 'Asia/Seoul' as gap_end_kst,
       gap_end - gap_start as gap
from pairs
where gap_end - gap_start > case source when 'forecast' then interval '7 hours' else interval '25 minutes' end
order by gap_start;

-- 2) (서울시 API만) 수집은 되는데 기준 시각이 3시간 넘게 멈춘 주차장 (센서나 연계 문제)
select l.lot_id, l.name, max(s.measured_at) at time zone 'Asia/Seoul' as last_measured_kst
from parking_lot l join parking_status s using (lot_id)
where l.source = 'seoul'
group by l.lot_id, l.name
having max(s.measured_at) < now() - interval '3 hours'
order by 3;
