-- Talio Time → Talio Support (owner, 24 Dec 2026: "Talio Support opens ticket to Developers").
-- A ticket opened in Talio Time is the same record as one opened in Talio › Talio Support (src/lib/devtickets.ts):
-- attempts/<doc>.devTicket[id], ticket number DEV-YYMMDD-XXXX, the same fields, status, SLA due time and history,
-- so it is listed in Talio Support › All tickets and answered there. Each installation of Talio Time has its own
-- record, attempts/tt_<install>, the way each person has their own. It is e-mailed to support@talio.io at once through
-- Talio's mail queue (esign.mail_outbox, kind talio_support), unless Mail Service › Email configuration has that off.
-- A diagnostics file can go with it (attempts/tt_<install>/devfiles/<fid>-<n>, the same pieces Talio Support downloads).
-- Only Talio Time's secret key (service role) may call these.

create or replace function talio.tt_doc(p_install text) returns text
language plpgsql immutable set search_path = '' as $$
begin
  if p_install is null or p_install !~ '^[A-Za-z0-9-]{8,64}$' then
    raise exception 'Talio Time: not a valid install number' using errcode = '22023';
  end if;
  return 'attempts/tt_' || lower(replace(p_install, '-', '_'));
end $$;

create or replace function talio.tt_iso(t timestamptz) returns text
language sql immutable set search_path = '' as $$ select to_char(t at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"') $$;

create or replace function public.time_interface_ticket_open(p jsonb)
returns jsonb language plpgsql security definer set search_path = ''
as $$
declare
  doc     text := talio.tt_doc(p->>'install');
  tid     text := coalesce(p->>'id', '');
  tno     text := coalesce(p->>'ticket', '');
  msg     text := trim(coalesce(p->>'message', ''));
  prio    text := case when p->>'priority' in ('Low', 'Medium', 'High', 'Urgent') then p->>'priority' else 'Medium' end;
  t0      timestamptz := now();
  who     text := left(coalesce(nullif(trim(p->>'name'), ''), 'Talio Time'), 120);
  rec     jsonb;
  diag    text := coalesce(p->>'diagnostics', '');
  b64     text;
  fid     text;
  n       integer;
  mailcfg jsonb;
  mailed  boolean := false;
  hotel   text := left(coalesce(p->>'hotel', ''), 120);
begin
  if tid !~ '^tt-[a-z0-9-]{4,60}$' then raise exception 'Talio Time: not a valid ticket id' using errcode = '22023'; end if;
  if tno !~ '^DEV-[0-9]{6}-[0-9A-Z]{4}$' then raise exception 'Talio Time: not a valid ticket number' using errcode = '22023'; end if;
  if length(msg) < 5 then raise exception 'Describe the problem in a few words.' using errcode = '22023'; end if;
  if exists (select 1 from talio.doc t where t.path = doc and t.data->'devTicket' ? tid) then
    raise exception 'Talio Time: this ticket was already sent' using errcode = '23505';
  end if;

  rec := jsonb_build_object(
    'app', 'Talio Time', 'topic', left(coalesce(nullif(p->>'topic', ''), 'Something else'), 80), 'priority', prio,
    'where', left(coalesce(p->>'where', ''), 100), 'message', left(msg, 1000), 'status', 'Open', 'at', talio.tt_iso(t0),
    'username', left(coalesce(nullif(p->>'username', ''), 'taliotime'), 60), 'name', who, 'hotel', hotel, 'dept', '',
    'role', 'Talio Time app',
    'due', talio.tt_iso(t0 + case prio when 'Urgent' then interval '4 hours' when 'High' then interval '24 hours'
                                       when 'Low' then interval '168 hours' else interval '72 hours' end),
    'assignedTo', null, 'thread', '[]'::jsonb, 'rating', null, 'ticket', tno,
    'history', jsonb_build_array(jsonb_build_object('at', talio.tt_iso(t0), 'ev', 'Submitted', 'by', who)),
    'source', 'talio-time', 'install', p->>'install', 'version', left(coalesce(p->>'version', ''), 30),
    'device', left(coalesce(p->>'device', ''), 80), 'contact', left(coalesce(p->>'contact', ''), 160));

  if length(diag) > 0 then                                   -- the diagnostics file, in Talio Support's own pieces
    diag := left(diag, 2000000);
    b64 := replace(encode(convert_to(diag, 'UTF8'), 'base64'), E'\n', '');
    fid := 'f' || to_hex((extract(epoch from t0) * 1000)::bigint) || substr(md5(tid), 1, 4);
    n := greatest(1, ceil(length(b64) / 180000.0)::integer);
    for i in 0 .. n - 1 loop
      insert into talio.doc (path, col, id, data, run)
      values (doc || '/devfiles/' || fid || '-' || i, doc || '/devfiles', fid || '-' || i,
              jsonb_build_object('i', i, 'n', n, 'data', substr(b64, i * 180000 + 1, 180000)), 'live');
    end loop;
    rec := rec || jsonb_build_object('photo', jsonb_build_object('fid', fid, 'name', 'talio-time-diagnostics.txt',
             'type', 'text/plain', 'size', octet_length(convert_to(diag, 'UTF8')), 'n', n));
  end if;

  insert into talio.doc as t (path, col, id, data, run)
  values (doc, 'attempts', split_part(doc, '/', 2), jsonb_build_object('devTicket', jsonb_build_object(tid, rec)), 'live')
  on conflict (path) do update
     set data = jsonb_set(t.data, '{devTicket}', coalesce(t.data->'devTicket', '{}'::jsonb) || jsonb_build_object(tid, rec)),
         updated_at = now();

  select t.data into mailcfg from talio.doc t where t.path = 'config/mail';
  if coalesce(mailcfg->>'delivery', '') not in ('', 'off') and coalesce(mailcfg->'events'->>'talio_support', 'true') <> 'false' then
    insert into esign.mail_outbox (to_addr, to_name, subject, body_text, kind, sender)
    values ('support@talio.io', 'Talio Support',
      left('[' || tno || '] ' || prio || ' · Talio Time · ' || (rec->>'topic'), 250),
      'Ticket ' || tno || E'\nFrom: ' || who || coalesce(nullif(' · ' || hotel, ' · '), '') ||
      E'\nRole: Talio Time app' || E'\nApplication: Talio Time ' || (rec->>'version') ||
      E'\nComputer: ' || (rec->>'device') || E'\nInstall: ' || (p->>'install') ||
      E'\nPriority: ' || prio || E'\nIssue category: ' || (rec->>'topic') ||
      coalesce(nullif(E'\nWhere: ' || (rec->>'where'), E'\nWhere: '), '') ||
      coalesce(nullif(E'\nContact: ' || (rec->>'contact'), E'\nContact: '), '') ||
      E'\n\n' || (rec->>'message') ||
      case when rec ? 'photo' then E'\n\n(A diagnostics file is attached to this ticket: view it in Talio Support.)' else '' end,
      'talio_support', coalesce(mailcfg->'senders'->>'talio_support', 'support'));
    mailed := true;
  end if;
  return jsonb_build_object('ok', true, 'ticket', tno, 'id', tid, 'mailed', mailed);
end $$;

-- This installation's tickets, as the requester sees them (Talio Support's internal notes are left out).
create or replace function public.time_interface_tickets(p_install text)
returns jsonb language sql stable security definer set search_path = ''
as $$
  select coalesce(jsonb_agg(r order by r->>'at' desc), '[]'::jsonb) from (
    select (v.value - 'thread') || jsonb_build_object('id', v.key,
             'thread', coalesce((select jsonb_agg(x) from jsonb_array_elements(coalesce(v.value->'thread', '[]'::jsonb)) x
                                 where coalesce((x->>'public')::boolean, true)), '[]'::jsonb)) as r
    from talio.doc t, jsonb_each(coalesce(t.data->'devTicket', '{}'::jsonb)) v
    where t.path = talio.tt_doc(p_install) and not coalesce((v.value->>'deleted')::boolean, false)
  ) z;
$$;

-- A reply from Talio Time to its own ticket. A reply to a Resolved, Closed or Pending ticket reopens it (devtickets.ts).
create or replace function public.time_interface_ticket_reply(p_install text, p_id text, p_note text, p_name text default 'Talio Time')
returns jsonb language plpgsql security definer set search_path = ''
as $$
declare doc text := talio.tt_doc(p_install); r jsonb; note text := left(trim(coalesce(p_note, '')), 500); who text := left(coalesce(nullif(trim(p_name), ''), 'Talio Time'), 120);
        reopen boolean; t0 text := talio.tt_iso(now());
begin
  if length(note) = 0 then raise exception 'Type a message first.' using errcode = '22023'; end if;
  select t.data->'devTicket'->p_id into r from talio.doc t where t.path = doc for update;
  if r is null or coalesce((r->>'deleted')::boolean, false) then raise exception 'That ticket was not found.' using errcode = 'P0002'; end if;
  reopen := r->>'status' in ('Resolved', 'Closed', 'Pending');
  r := r || jsonb_build_object('thread', (coalesce(r->'thread', '[]'::jsonb)
            || jsonb_build_array(jsonb_build_object('at', t0, 'by', who, 'role', 'Talio Time app', 'note', note, 'public', true))));
  if jsonb_array_length(r->'thread') > 50 then
    r := jsonb_set(r, '{thread}', (select jsonb_agg(q.x order by q.o) from (select a.x, a.o from jsonb_array_elements(r->'thread')
                                    with ordinality a(x, o) order by a.o desc limit 50) q));
  end if;
  if reopen then
    r := r || jsonb_build_object('status', 'Open', 'history', coalesce(r->'history', '[]'::jsonb)
              || jsonb_build_array(jsonb_build_object('at', t0, 'ev', 'Reopened', 'by', who, 'note', 'Replied')));
  end if;
  update talio.doc t set data = jsonb_set(t.data, array['devTicket', p_id], r), updated_at = now() where t.path = doc;
  return jsonb_build_object('ok', true, 'reopened', reopen);
end $$;

revoke all on function talio.tt_doc(text), talio.tt_iso(timestamptz) from public, anon, authenticated;
revoke all on function public.time_interface_ticket_open(jsonb), public.time_interface_tickets(text),
                       public.time_interface_ticket_reply(text, text, text, text) from public, anon, authenticated;
grant execute on function public.time_interface_ticket_open(jsonb), public.time_interface_tickets(text),
                          public.time_interface_ticket_reply(text, text, text, text) to service_role;
