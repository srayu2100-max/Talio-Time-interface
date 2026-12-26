-- The app is now called Chrono (owner, 26 Dec 2026: "Change name to Chrono").
-- Talio Support tickets from it say Chrono (app, role, e-mail); a scanner owned by another computer says so.
-- Function names (time_interface_*) and the product key "time" stay: they are not shown to anyone.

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
  who     text := left(coalesce(nullif(trim(p->>'name'), ''), 'Chrono'), 120);
  rec     jsonb;
  diag    text := coalesce(p->>'diagnostics', '');
  b64     text;
  fid     text;
  n       integer;
  mailcfg jsonb;
  mailed  boolean := false;
  hotel   text := left(coalesce(p->>'hotel', ''), 120);
begin
  if tid !~ '^tt-[a-z0-9-]{4,60}$' then raise exception 'Chrono: not a valid ticket id' using errcode = '22023'; end if;
  if tno !~ '^DEV-[0-9]{6}-[0-9A-Z]{4}$' then raise exception 'Chrono: not a valid ticket number' using errcode = '22023'; end if;
  if length(msg) < 5 then raise exception 'Describe the problem in a few words.' using errcode = '22023'; end if;
  if exists (select 1 from talio.doc t where t.path = doc and t.data->'devTicket' ? tid) then
    raise exception 'Chrono: this ticket was already sent' using errcode = '23505';
  end if;

  rec := jsonb_build_object(
    'app', 'Chrono', 'topic', left(coalesce(nullif(p->>'topic', ''), 'Something else'), 80), 'priority', prio,
    'where', left(coalesce(p->>'where', ''), 100), 'message', left(msg, 1000), 'status', 'Open', 'at', talio.tt_iso(t0),
    'username', left(coalesce(nullif(p->>'username', ''), 'chrono'), 60), 'name', who, 'hotel', hotel, 'dept', '',
    'role', 'Chrono app',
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
    rec := rec || jsonb_build_object('photo', jsonb_build_object('fid', fid, 'name', 'chrono-diagnostics.txt',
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
      left('[' || tno || '] ' || prio || ' · Chrono · ' || (rec->>'topic'), 250),
      'Ticket ' || tno || E'\nFrom: ' || who || coalesce(nullif(' · ' || hotel, ' · '), '') ||
      E'\nRole: Chrono app' || E'\nApplication: Chrono ' || (rec->>'version') ||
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

create or replace function public.time_interface_ticket_reply(p_install text, p_id text, p_note text, p_name text default 'Chrono')
returns jsonb language plpgsql security definer set search_path = ''
as $$
declare doc text := talio.tt_doc(p_install); r jsonb; note text := left(trim(coalesce(p_note, '')), 500); who text := left(coalesce(nullif(trim(p_name), ''), 'Chrono'), 120);
        reopen boolean; t0 text := talio.tt_iso(now());
begin
  if length(note) = 0 then raise exception 'Type a message first.' using errcode = '22023'; end if;
  select t.data->'devTicket'->p_id into r from talio.doc t where t.path = doc for update;
  if r is null or coalesce((r->>'deleted')::boolean, false) then raise exception 'That ticket was not found.' using errcode = 'P0002'; end if;
  reopen := r->>'status' in ('Resolved', 'Closed', 'Pending');
  r := r || jsonb_build_object('thread', (coalesce(r->'thread', '[]'::jsonb)
            || jsonb_build_array(jsonb_build_object('at', t0, 'by', who, 'role', 'Chrono app', 'note', note, 'public', true))));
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

create or replace function talio.time_device_guard()
returns trigger language plpgsql security definer set search_path = ''
as $$
begin
  if old.agent_id is not null and new.agent_id is distinct from old.agent_id then
    raise exception 'Scanner % belongs to another Chrono installation (%). Add it again on this computer instead.',
      old.id, old.agent_id using errcode = '42501';
  end if;
  return new;
end $$;
