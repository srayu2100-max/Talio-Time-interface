-- Talio Time Interface: cluster support (several hotels, several computers).
-- 1. Each scanner row belongs to one installation (agent_id); another computer can't take it over.
-- 2. A scanner can be shared by staff of other hotels in the cluster (shared_hotel_ids).
-- 3. A scan whose user ID is an employee number in two of those hotels is 'ambiguous', never guessed.

alter table public.time_device add column if not exists agent_id text;
alter table public.time_device add column if not exists shared_hotel_ids smallint[] not null default '{}';

alter table public.device_punch drop constraint if exists device_punch_status_check;
alter table public.device_punch add constraint device_punch_status_check
  check (status in ('new','posted','unmatched','duplicate','ambiguous'));

-- A scanner row can only be changed by the computer that created it.
create or replace function talio.time_device_guard() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if old.agent_id is not null and new.agent_id is distinct from old.agent_id then
    raise exception 'Scanner % belongs to another Talio Time installation (%). Add it again on this computer instead.',
      old.id, old.agent_id using errcode = '42501';
  end if;
  return new;
end $$;
drop trigger if exists time_device_guard on public.time_device;
create trigger time_device_guard before update on public.time_device
  for each row execute function talio.time_device_guard();

create or replace function talio.device_punch_post(p_id bigint) returns text
language plpgsql security definer set search_path = '' as $$
declare
  p        public.device_punch%rowtype;
  d        public.time_device%rowtype;
  hotels   smallint[];
  emp      text;
  n        integer;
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

  -- employee number on the scanner = employee.employee_no in the scanner's hotel(s)
  select count(*) into n from public.employee e
   where e.employee_no = p.device_user_id
     and (cardinality(hotels) = 0 or e.hotel_id = any(hotels));
  if n > 1 then
    -- same number in two hotels of the cluster: prefer the active one in the scanner's own hotel
    select e.id into emp from public.employee e
     where e.employee_no = p.device_user_id and e.hotel_id = d.hotel_id and e.active
     limit 1;
    if emp is null then
      update public.device_punch set status = 'ambiguous' where id = p_id;
      return 'ambiguous';
    end if;
  elsif n = 1 then
    select e.id into emp from public.employee e
     where e.employee_no = p.device_user_id
       and (cardinality(hotels) = 0 or e.hotel_id = any(hotels));
  end if;
  if emp is null and cardinality(hotels) > 0 then
    select m.employee_id into emp from public.device_user_map m
     where m.hotel_id = any(hotels) and m.device_user_id = p.device_user_id
     order by (m.hotel_id = d.hotel_id) desc limit 1;
  end if;
  if emp is null then
    update public.device_punch set status = 'unmatched' where id = p_id;
    return 'unmatched';
  end if;

  win := make_interval(secs => coalesce(d.double_scan_seconds, 60));
  if win > interval '0' and exists (
       select 1 from public.clock_event c
        where c.employee_id = emp and c.at between p.punched_at - win and p.punched_at + win) then
    update public.device_punch set status = 'duplicate', employee_id = emp where id = p_id;
    return 'duplicate';
  end if;

  dir := p.direction;
  if dir is null then
    select c.direction into last_dir from public.clock_event c
     where c.employee_id = emp and c.at < p.punched_at and c.at > p.punched_at - interval '16 hours'
     order by c.at desc limit 1;
    dir := case when last_dir = 'in' then 'out' else 'in' end;
  end if;

  insert into public.clock_event (employee_id, at, direction, source)
  values (emp, p.punched_at, dir, 'device:' || p.device_id)
  returning id into ev;

  update public.device_punch
     set status = 'posted', employee_id = emp, clock_event_id = ev, direction = dir
   where id = p_id;
  return 'posted';
end $$;

-- Re-try scans that were unmatched or ambiguous (after fixing employee numbers).
create or replace function talio.repost_unmatched_device_punches(p_device_user_id text default null) returns integer
language plpgsql security definer set search_path = '' as $$
declare r record; n integer := 0;
begin
  for r in select id from public.device_punch
            where status in ('unmatched', 'ambiguous')
              and (p_device_user_id is null or device_user_id = p_device_user_id)
            order by punched_at loop
    if talio.device_punch_post(r.id) = 'posted' then n := n + 1; end if;
  end loop;
  return n;
end $$;

create index if not exists device_punch_waiting on public.device_punch (device_user_id)
  where status in ('unmatched', 'ambiguous');

revoke all on function talio.time_device_guard() from public, anon, authenticated;
revoke all on function talio.device_punch_post(bigint) from public, anon, authenticated;
revoke all on function talio.repost_unmatched_device_punches(text) from public, anon, authenticated;
