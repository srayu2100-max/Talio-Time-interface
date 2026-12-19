-- Talio Time: match scanner scans to Talio's live HR staff (talio.doc "staff" + "emp"), not only to the
-- older public.employee table. Additive: a new column device_punch.staff_id; public.employee is not changed.
--
-- A scan is "posted" when its scanner user ID equals a staff member's employee no. in the scanner's hotel
-- (or a hotel sharing the scanner). Same rules as before: own hotel wins, the same number in two hotels is
-- "ambiguous" (never guessed), double scans within the scanner's window are "duplicate", in/out alternate
-- within 16 hours. A clock_event is still written for staff who are also in public.employee.

alter table public.device_punch add column if not exists staff_id text;
create index if not exists device_punch_staff_at on public.device_punch (staff_id, punched_at) where status = 'posted';
update public.device_punch set staff_id = employee_id where staff_id is null and employee_id is not null;

create or replace function talio.device_punch_post(p_id bigint)
returns text language plpgsql security definer set search_path = ''
as $$
declare
  p        public.device_punch%rowtype;
  d        public.time_device%rowtype;
  hotels   smallint[];
  n        integer;
  staff    text;
  emp      text;
  last_dir text;
  dir      text;
  ev       bigint;
  win      interval;
begin
  select * into p from public.device_punch where id = p_id for update;
  if not found then return null; end if;
  if p.status in ('posted', 'duplicate') then return p.status; end if;
  select * into d from public.time_device where id = p.device_id;
  hotels := case when d.hotel_id is null then '{}'::smallint[]
                 else array[d.hotel_id] || coalesce(d.shared_hotel_ids, '{}') end;

  select count(*) into n from public.time_interface_staff(hotels) s where s.employee_no = p.device_user_id;
  if n > 1 then                                   -- same number in two hotels: only the scanner's own hotel may win
    select s.id into staff from public.time_interface_staff(hotels) s
     where s.employee_no = p.device_user_id and s.hotel_id = d.hotel_id and s.active
     limit 1;
    if staff is null then
      update public.device_punch set status = 'ambiguous' where id = p_id;
      return 'ambiguous';
    end if;
  elsif n = 1 then
    select s.id into staff from public.time_interface_staff(hotels) s where s.employee_no = p.device_user_id;
  end if;
  if staff is null and cardinality(hotels) > 0 then
    select m.employee_id into staff from public.device_user_map m
     where m.hotel_id = any(hotels) and m.device_user_id = p.device_user_id
     order by (m.hotel_id = d.hotel_id) desc limit 1;
  end if;
  if staff is null then
    update public.device_punch set status = 'unmatched' where id = p_id;
    return 'unmatched';
  end if;
  select e.id into emp from public.employee e where e.id = staff;     -- null for staff only in Talio HR

  win := make_interval(secs => coalesce(d.double_scan_seconds, 60));
  if win > interval '0' and exists (
       select 1 from public.device_punch q
        where q.staff_id = staff and q.status = 'posted' and q.id <> p_id
          and q.punched_at between p.punched_at - win and p.punched_at + win) then
    update public.device_punch set status = 'duplicate', staff_id = staff, employee_id = emp where id = p_id;
    return 'duplicate';
  end if;

  dir := p.direction;
  if dir is null then
    select q.direction into last_dir from public.device_punch q
     where q.staff_id = staff and q.status = 'posted' and q.id <> p_id
       and q.punched_at < p.punched_at and q.punched_at > p.punched_at - interval '16 hours'
     order by q.punched_at desc limit 1;
    dir := case when last_dir = 'in' then 'out' else 'in' end;
  end if;

  if emp is not null then
    insert into public.clock_event (employee_id, at, direction, source)
    values (emp, p.punched_at, dir, 'device:' || p.device_id)
    returning id into ev;
  end if;

  update public.device_punch
     set status = 'posted', staff_id = staff, employee_id = emp, clock_event_id = ev, direction = dir
   where id = p_id;
  return 'posted';
end $$;

-- When staff are added or changed in Talio HR, try that person's waiting scans again.
-- Never blocks a save in Talio: any problem here is only a warning.
create or replace function talio.doc_staff_repost()
returns trigger language plpgsql security definer set search_path = ''
as $$
declare no text;
begin
  begin
    if new.col = 'emp' then
      no := nullif(trim(new.data->>'empNo'), '');
    else
      select nullif(trim(e.data->>'empNo'), '') into no from talio.doc e
       where e.col = 'emp' and e.data->>'staffId' = new.id order by e.updated_at desc limit 1;
    end if;
    if no is not null then
      perform talio.repost_unmatched_device_punches(no);
    end if;
  exception when others then
    raise warning 'Talio Time: re-matching scans skipped: %', sqlerrm;
  end;
  return null;
end $$;

drop trigger if exists doc_staff_repost on talio.doc;
create trigger doc_staff_repost after insert or update on talio.doc
  for each row when (new.col in ('staff', 'emp')) execute function talio.doc_staff_repost();

revoke all on function talio.doc_staff_repost() from public, anon, authenticated;
