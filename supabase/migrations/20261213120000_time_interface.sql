-- Talio Time Interface: tables that receive data from fingerprint / face scanners.
-- Scans land in device_punch; a trigger matches each to an employee (employee.employee_no =
-- the user ID on the scanner, or device_user_map) and writes it to clock_event.

-- 1. Scanners --------------------------------------------------------------
create table if not exists public.time_device (
  id                  text primary key,
  name                text not null,
  brand               text not null check (brand in ('zkteco','hikvision','suprema','anviz','demo')),
  hotel_id            smallint references public.hotel(id),
  host                text,
  port                integer,
  agent_host          text,                 -- computer running the interface
  last_seen_at        timestamptz,
  last_status         text,
  last_error          text,
  users_count         integer,
  fingerprints_count  integer,
  faces_count         integer,
  records_count       integer,
  double_scan_seconds integer not null default 60 check (double_scan_seconds between 0 and 3600),
  updated_at          timestamptz not null default now()
);

-- 2. Manual links for scanner user IDs that differ from employee_no ---------
create table if not exists public.device_user_map (
  hotel_id       smallint not null references public.hotel(id),
  device_user_id text not null,
  employee_id    text not null references public.employee(id) on delete cascade,
  primary key (hotel_id, device_user_id)
);

-- 3. Every scan from every scanner ------------------------------------------
create table if not exists public.device_punch (
  id             bigint generated always as identity primary key,
  device_id      text not null references public.time_device(id),
  device_user_id text not null,
  punched_at     timestamptz not null,
  direction      text check (direction in ('in','out')),
  verify_mode    text,
  raw            jsonb not null default '{}'::jsonb,
  employee_id    text references public.employee(id) on delete set null,
  clock_event_id bigint references public.clock_event(id) on delete set null,
  status         text not null default 'new' check (status in ('new','posted','unmatched','duplicate')),
  received_at    timestamptz not null default now(),
  unique (device_id, device_user_id, punched_at)
);
create index if not exists device_punch_unmatched on public.device_punch (device_user_id) where status = 'unmatched';
create index if not exists device_punch_employee_at on public.device_punch (employee_id, punched_at);
create index if not exists device_punch_device_at on public.device_punch (device_id, punched_at);

-- 4. Who is enrolled on each scanner ----------------------------------------
create table if not exists public.device_user (
  device_id      text not null references public.time_device(id) on delete cascade,
  device_user_id text not null,
  name           text,
  privilege      smallint,
  fingerprints   smallint,
  has_face       boolean,
  updated_at     timestamptz not null default now(),
  primary key (device_id, device_user_id)
);

-- 5. Fingerprint / face template backups (sensitive biometric data) ---------
create table if not exists public.biometric_template (
  id               bigint generated always as identity primary key,
  hotel_id         smallint not null references public.hotel(id),
  device_user_id   text not null,
  kind             text not null check (kind in ('finger','face')),
  finger_index     smallint not null default 0,
  device_brand     text not null,           -- templates only work on the same brand
  template         text not null,           -- base64
  valid            smallint not null default 1,
  size             integer,
  source_device_id text references public.time_device(id) on delete set null,
  updated_at       timestamptz not null default now(),
  unique (hotel_id, device_user_id, kind, finger_index, device_brand)
);

-- 6. Row level security: admins can read; only the interface's secret key writes.
alter table public.time_device        enable row level security;
alter table public.device_user_map    enable row level security;
alter table public.device_punch       enable row level security;
alter table public.device_user        enable row level security;
alter table public.biometric_template enable row level security;

drop policy if exists time_device_admin_read on public.time_device;
create policy time_device_admin_read on public.time_device for select using ((select talio.is_admin()));
drop policy if exists device_user_map_admin on public.device_user_map;
create policy device_user_map_admin on public.device_user_map for all
  using ((select talio.is_admin())) with check ((select talio.is_admin()));
drop policy if exists device_punch_read on public.device_punch;
create policy device_punch_read on public.device_punch for select
  using ((select talio.is_admin()) or employee_id = (select talio.my_employee()));
drop policy if exists device_user_admin_read on public.device_user;
create policy device_user_admin_read on public.device_user for select using ((select talio.is_admin()));
drop policy if exists biometric_template_admin_read on public.biometric_template;
create policy biometric_template_admin_read on public.biometric_template for select using ((select talio.is_admin()));

-- 7. Matching a scan to an employee and writing clock_event -----------------
create or replace function talio.device_punch_post(p_id bigint) returns text
language plpgsql security definer set search_path = '' as $$
declare
  p        public.device_punch%rowtype;
  d        public.time_device%rowtype;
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

  select e.id into emp from public.employee e
   where e.employee_no = p.device_user_id
     and (d.hotel_id is null or e.hotel_id = d.hotel_id)
   order by e.active desc, e.hired_on desc nulls last
   limit 1;
  if emp is null and d.hotel_id is not null then
    select m.employee_id into emp from public.device_user_map m
     where m.hotel_id = d.hotel_id and m.device_user_id = p.device_user_id;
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
  if dir is null then          -- alternate: after an 'in' within 16 hours comes an 'out'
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

create or replace function talio.device_punch_after_insert() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  perform talio.device_punch_post(new.id);
  return null;
end $$;

drop trigger if exists device_punch_post on public.device_punch;
create trigger device_punch_post after insert on public.device_punch
  for each row execute function talio.device_punch_after_insert();

-- Re-try unmatched scans (run after fixing employee numbers): select talio.repost_unmatched_device_punches();
create or replace function talio.repost_unmatched_device_punches(p_device_user_id text default null) returns integer
language plpgsql security definer set search_path = '' as $$
declare r record; n integer := 0;
begin
  for r in select id from public.device_punch
            where status = 'unmatched' and (p_device_user_id is null or device_user_id = p_device_user_id)
            order by punched_at loop
    if talio.device_punch_post(r.id) = 'posted' then n := n + 1; end if;
  end loop;
  return n;
end $$;

-- When an employee number is set or changed, waiting scans with that number are matched.
create or replace function talio.employee_no_repost() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if new.employee_no is not null and new.employee_no is distinct from old.employee_no then
    perform talio.repost_unmatched_device_punches(new.employee_no);
  end if;
  return null;
end $$;
drop trigger if exists employee_no_repost on public.employee;
create trigger employee_no_repost after update of employee_no on public.employee
  for each row execute function talio.employee_no_repost();

create or replace function talio.device_user_map_repost() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  perform talio.repost_unmatched_device_punches(new.device_user_id);
  return null;
end $$;
drop trigger if exists device_user_map_repost on public.device_user_map;
create trigger device_user_map_repost after insert or update on public.device_user_map
  for each row execute function talio.device_user_map_repost();

revoke all on function talio.device_punch_post(bigint) from public, anon, authenticated;
revoke all on function talio.device_punch_after_insert() from public, anon, authenticated;
revoke all on function talio.repost_unmatched_device_punches(text) from public, anon, authenticated;
revoke all on function talio.employee_no_repost() from public, anon, authenticated;
revoke all on function talio.device_user_map_repost() from public, anon, authenticated;
