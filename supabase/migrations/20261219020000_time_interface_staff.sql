-- Talio Time: one staff list for the fingerprint scanners.
-- Talio's HR screens keep staff in talio.doc (collections "staff" + "emp"; hotel by name, employee no. in emp.empNo).
-- Older staff are in public.employee. This function returns both, the Talio HR record winning when both exist.
-- Only the service role (Talio Time's secret key) may call it.

create or replace function public.time_interface_staff(p_hotel_ids smallint[] default null)
returns table (id text, employee_no text, full_name text, hotel_id smallint, "position" text,
               department text, active boolean, left_on date, source text)
language sql stable security definer set search_path = ''
as $$
  with live as (
    select s.id,
           nullif(trim(e.data->>'empNo'), '')                    as employee_no,
           coalesce(nullif(trim(s.data->>'name'), ''), s.id)     as full_name,
           h.id                                                  as hotel_id,
           coalesce(s.data->>'position', '')                     as "position",
           coalesce(s.data->>'dept', '')                         as department,
           coalesce(nullif(s.data->>'active', '')::boolean, true) as active,
           null::date                                            as left_on,
           'talio'::text                                         as source
    from talio.doc s
    left join lateral (select d.data from talio.doc d
                       where d.col = 'emp' and d.data->>'staffId' = s.id
                       order by d.updated_at desc limit 1) e on true
    left join lateral (select x.id from public.hotel x
                       where lower(trim(x.name)) = lower(trim(s.data->>'hotel'))
                          or lower(trim(x.short_name)) = lower(trim(s.data->>'hotel'))
                       order by x.id limit 1) h on true
    where s.col = 'staff'
  ),
  old as (
    select x.id, nullif(trim(x.employee_no), ''), x.full_name, x.hotel_id, coalesce(x."position", ''),
           coalesce(d.name, ''), coalesce(x.active, true) and x.left_on is null, x.left_on, 'employee'::text
    from public.employee x
    left join public.department d on d.id = x.department_id
    where not exists (select 1 from live l
                      where l.id = x.id or (l.employee_no is not null and l.employee_no = trim(x.employee_no)))
  ),
  allrows as (select * from live union all select * from old)
  select * from allrows a
  where p_hotel_ids is null or cardinality(p_hotel_ids) = 0 or a.hotel_id = any (p_hotel_ids)
  order by a.hotel_id nulls last, a.employee_no nulls last, a.id;
$$;

revoke all on function public.time_interface_staff(smallint[]) from public, anon, authenticated;
grant execute on function public.time_interface_staff(smallint[]) to service_role;
