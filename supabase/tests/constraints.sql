-- Run after the migration: psql -v ON_ERROR_STOP=1 -f supabase/tests/constraints.sql
-- Any failed expectation raises and fails the run.

begin;

insert into callers (phone, name) values ('+14045550123', 'Dana');
insert into appointments (id, phone, service_id, starts_at, ends_at, status) values
    ('t1', '+14045550123', 'diagnostic', '2026-12-08 14:00Z', '2026-12-08 15:00Z', 'booked'),
    ('t2', '+14045550123', 'diagnostic', '2026-12-08 15:00Z', '2026-12-08 16:00Z', 'booked'),    -- back-to-back OK
    ('t3', '+14045550123', 'diagnostic', '2026-12-08 16:00Z', '2026-12-08 17:00Z', 'cancelled'),
    ('t4', '+14045550123', 'diagnostic', '2026-12-08 16:30Z', '2026-12-08 17:30Z', 'booked');    -- over a cancelled one OK

do $$
begin
    begin
        insert into appointments (id, phone, service_id, starts_at, ends_at, status)
        values ('t5', '+14045550123', 'tuneup', '2026-12-08 14:30Z', '2026-12-08 16:00Z', 'booked');
        raise exception 'FAIL: overlapping booking was accepted';
    exception when exclusion_violation then
        raise notice 'ok: overlapping insert rejected (23P01)';
    end;

    begin
        update appointments set starts_at = '2026-12-08 15:30Z', ends_at = '2026-12-08 16:30Z' where id = 't1';
        raise exception 'FAIL: overlapping reschedule was accepted';
    exception when exclusion_violation then
        raise notice 'ok: overlapping reschedule rejected (23P01)';
    end;

    begin
        insert into callers (phone) values ('555-0123');
        raise exception 'FAIL: non-E.164 phone was accepted';
    exception when check_violation then
        raise notice 'ok: invalid phone rejected';
    end;
end $$;

rollback;
