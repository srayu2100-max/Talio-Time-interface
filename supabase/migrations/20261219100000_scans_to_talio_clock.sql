-- Talio Time: every matched scan becomes a Talio clock-in / clock-out, the same record Talio's own phone
-- clock-in writes (attempts/<doc>.clock["username@YYYY-MM-DD"] = {in, inAt, out, outAt, ...}).
-- Talio's timesheet screen then shows it and works out hours, late and overtime by itself.
--
-- Rules (agreed with the owner, 19 Dec 2026):
-- - A day HR typed in the timesheet is never changed: Talio already prefers HR's times over clock records.
-- - A month that is Approved, whose salary run is Paid, or that HR locked for payroll is never changed:
--   the scan stays in Talio Time and device_punch.clock_note says why it was not added.
-- - Talio's own rule for scanner logs (Time > Clock import): the first scan of the day is the clock-in and the
--   last is the clock-out; a phone clock-in that day counts too.
-- - A night shift: a scan within 16 hours of an open clock-in from the day before that started at 14:00 or
--   later goes on that day (an earlier start is a day shift whose clock-out was forgotten).
-- - Written at once, when the scan reaches Talio. Never blocks the scan itself.

alter table public.device_punch add column if not exists clock_note text;

create or replace function talio.device_punch_to_clock(p_id bigint)
returns text language plpgsql security definer set search_path = ''
as $$
declare
  p      public.device_punch%rowtype;
  s      jsonb;
  uname  text;
  v_hotel text;
  hi     smallint;
  loc    timestamp;
  d      date;
  hm     text;
  k      text;
  doc    text;
  rec    jsonb;
  y      jsonb;
  per    text;
  why    text;
  src    text;
  iso    text;
  side   text;
begin
  select * into p from public.device_punch where id = p_id;
  if not found or p.status <> 'posted' or p.staff_id is null then return null; end if;
  select t.data into s from talio.doc t where t.col = 'staff' and t.id = p.staff_id;
  if s is null then
    update public.device_punch set clock_note = 'Not in Talio HR staff: no clock record' where id = p_id;
    return 'not in Talio HR';
  end if;
  uname := nullif(trim(s->>'username'), '');
  if uname is null then
    select nullif(trim(e.data->>'username'), '') into uname from talio.doc e
     where e.col = 'emp' and e.data->>'staffId' = p.staff_id order by e.updated_at desc limit 1;
  end if;
  if uname is null then
    update public.device_punch set clock_note = 'This person has no Talio login name: no clock record' where id = p_id;
    return 'no username';
  end if;
  v_hotel := coalesce(s->>'hotel', '');
  select h.id into hi from public.hotel h where lower(trim(h.name)) = lower(trim(v_hotel)) order by h.id limit 1;

  loc := p.punched_at at time zone 'Asia/Bangkok';           -- the hotels' clock (Laos, Thailand, Cambodia: +7)
  d := loc::date;
  hm := to_char(loc, 'HH24:MI');
  k := uname || '@' || d::text;
  src := 'scanner:' || p.device_id;
  iso := to_char(p.punched_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"');

  select t.data->'clock'->k into rec from talio.doc t           -- night shift: an open evening clock-in the day before
   where t.col = 'attempts' and t.data->'clock' ? k order by t.updated_at desc limit 1;
  if rec is null or coalesce(rec->>'in', '') = '' then
    select t.data->'clock'->(uname || '@' || (d - 1)::text) into y from talio.doc t
     where t.col = 'attempts' and t.data->'clock' ? (uname || '@' || (d - 1)::text)
     order by t.updated_at desc limit 1;
    if y is not null and coalesce(y->>'in', '') <> '' and coalesce(y->>'out', '') = '' and coalesce(y->>'inAt', '') <> ''
       and p.punched_at > (y->>'inAt')::timestamptz
       and p.punched_at - (y->>'inAt')::timestamptz <= interval '16 hours'
       and extract(hour from ((y->>'inAt')::timestamptz at time zone 'Asia/Bangkok')) >= 14 then
      d := d - 1;
      k := uname || '@' || d::text;
    end if;
  end if;

  per := to_char(d, 'YYYY-MM');
  if exists (select 1 from talio.doc t where t.path = 'timesheets/' || per || '_' || p.staff_id
              and t.data->>'status' = 'Approved') then
    why := 'the ' || per || ' timesheet is approved';
  elsif exists (select 1 from talio.doc t where t.col = 'payruns' and t.data->>'status' = 'Paid'
                  and t.data->>'period' = per and coalesce(t.data->>'kind', 'salary') = 'salary'
                  and (t.data->>'hotel' = v_hotel or (hi is not null and t.data->>'hotelIdx' = hi::text))) then
    why := 'the ' || per || ' payroll is paid';
  elsif hi is not null and exists (select 1 from talio.doc t where t.path = 'wflock/' || per || '_h' || hi
                                     and coalesce((t.data->>'locked')::boolean, false)) then
    why := 'the ' || per || ' month is locked for payroll';
  end if;
  if why is not null then
    update public.device_punch set clock_note = 'Not added to the Talio timesheet: ' || why where id = p_id;
    return why;
  end if;

  select t.path, t.data->'clock'->k into doc, rec from talio.doc t
   where t.col = 'attempts' and t.data->'clock' ? k order by t.updated_at desc limit 1;
  if doc is null then
    doc := 'attempts/app_' || regexp_replace(lower(uname), '[^a-z0-9]', '_', 'g');    -- Talio's own fallback
    rec := '{}'::jsonb;
  end if;
  rec := coalesce(rec, '{}'::jsonb) || jsonb_build_object('username', uname, 'name', coalesce(s->>'name', uname),
                                                         'hotel', v_hotel, 'date', d::text);
  if coalesce(rec->>'in', '') = '' or coalesce(rec->>'inAt', '') = '' then          -- first scan of the day
    rec := (rec - 'inPlace') || jsonb_build_object('in', hm, 'inAt', iso, 'inSrc', src);
    side := 'in';
  elsif p.punched_at < (rec->>'inAt')::timestamptz then                              -- earlier than the clock-in
    if coalesce(rec->>'out', '') = '' then                                         -- the old in becomes the out
      rec := (rec - 'outPlace') || jsonb_build_object('out', rec->>'in', 'outAt', rec->>'inAt',
               'outSrc', coalesce(rec->>'inSrc', 'phone'))
             || case when rec ? 'inPlace' then jsonb_build_object('outPlace', rec->'inPlace') else '{}'::jsonb end;
    end if;
    rec := (rec - 'inPlace') || jsonb_build_object('in', hm, 'inAt', iso, 'inSrc', src);
    side := 'in';
  elsif p.punched_at > (rec->>'inAt')::timestamptz
        and (coalesce(rec->>'out', '') = '' or coalesce(rec->>'outAt', '') = '' or p.punched_at > (rec->>'outAt')::timestamptz) then
    rec := (rec - 'outPlace') || jsonb_build_object('out', hm, 'outAt', iso, 'outSrc', src);   -- last scan of the day
    side := 'out';
  else
    update public.device_punch set clock_note = 'Between the clock-in and clock-out already in Talio: nothing to change' where id = p_id;
    return 'inside';
  end if;

  insert into talio.doc as t (path, col, id, data, run)
  values (doc, 'attempts', split_part(doc, '/', 2), jsonb_build_object('clock', jsonb_build_object(k, rec)), 'live')
  on conflict (path) do update
     set data = jsonb_set(t.data, '{clock}', coalesce(t.data->'clock', '{}'::jsonb) || jsonb_build_object(k, rec)),
         updated_at = now();
  update public.device_punch set clock_note = 'In Talio: clock-' || side || ' ' || hm || ' on ' || d::text where id = p_id;
  return 'ok';
end $$;

-- Never let the clock step stop a scan from being saved.
create or replace function talio.device_punch_to_clock_safe(p_id bigint)
returns void language plpgsql security definer set search_path = ''
as $$
begin
  begin
    perform talio.device_punch_to_clock(p_id);
  exception when others then
    raise warning 'Talio Time: clock record skipped for scan %: %', p_id, sqlerrm;
    update public.device_punch set clock_note = 'Not added to the Talio timesheet: ' || left(sqlerrm, 200) where id = p_id;
  end;
end $$;

create or replace function talio.device_punch_after_insert()
returns trigger language plpgsql security definer set search_path = ''
as $$
begin
  if talio.device_punch_post(new.id) = 'posted' then
    perform talio.device_punch_to_clock_safe(new.id);
  end if;
  return null;
end $$;

-- waiting scans that become matched later (staff added in Talio) also go to the timesheet
create or replace function talio.repost_unmatched_device_punches(p_device_user_id text default null)
returns integer language plpgsql security definer set search_path = ''
as $$
declare r record; n integer := 0;
begin
  for r in select id from public.device_punch
            where status in ('unmatched', 'ambiguous')
              and (p_device_user_id is null or device_user_id = p_device_user_id)
            order by punched_at loop
    if talio.device_punch_post(r.id) = 'posted' then
      perform talio.device_punch_to_clock_safe(r.id);
      n := n + 1;
    end if;
  end loop;
  return n;
end $$;

revoke all on function talio.device_punch_to_clock(bigint) from public, anon, authenticated;
revoke all on function talio.device_punch_to_clock_safe(bigint) from public, anon, authenticated;
