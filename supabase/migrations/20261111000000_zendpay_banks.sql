-- Zendpay: owner-managed list of banks (names only). Run once in Supabase > SQL Editor.
-- Account details stay in public.bank_accounts; this table feeds the "Bank name" dropdown.

create table if not exists public.banks (
  id          bigint generated always as identity primary key,
  name        text not null,
  active      integer not null default 1,
  created_at  text collate "C" not null
);
create unique index if not exists banks_name_lower on public.banks (lower(name));

-- keep any banks that already have accounts
insert into public.banks (name, active, created_at)
select distinct on (lower(bank_name)) bank_name, 1, to_char(now() at time zone 'utc', 'YYYY-MM-DD"T"HH24:MI:SS')
from public.bank_accounts
where lower(bank_name) not in (select lower(name) from public.banks)
order by lower(bank_name), bank_name;

-- lock it away from Supabase's public API, like the other tables
alter table public.banks enable row level security;
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on public.banks from %I', r);
    end if;
  end loop;
end $$;
