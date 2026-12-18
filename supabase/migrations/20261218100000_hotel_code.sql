-- Hotel code (owner, 18 Dec 2026): a short letter code for each hotel or business, set in Talio › Hotel Setup and
-- typed in the Talio Time app to connect a computer and its scanners. Additive: the numeric id stays the key.
-- Applied to the live project on 18 Dec 2026 (migration "hotel_code").
alter table public.hotel add column if not exists code text;
do $$ begin
  if not exists (select 1 from pg_constraint where conname = 'hotel_code_format') then
    alter table public.hotel add constraint hotel_code_format check (code is null or code ~ '^[A-Z0-9]{2,10}$');
  end if;
end $$;
create unique index if not exists hotel_code_unique on public.hotel (code) where code is not null;
comment on column public.hotel.code is 'Hotel code: 2–10 capital letters or digits, set in Hotel Setup; Talio Time finds the hotel by it.';
