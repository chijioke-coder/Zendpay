-- instantPay features: notifications, identity verification (simulation), saved recipients, logo/favicon storage.
-- Safe to run more than once. Run AFTER the two earlier migrations.

alter table public.users add column if not exists kyc_status text not null default 'none';
do $$ begin
  alter table public.users add constraint users_kyc_status_chk check (kyc_status in ('none','pending','verified','declined'));
exception when duplicate_object then null; end $$;

create table if not exists public.notifications (
  id         bigint generated always as identity primary key,
  user_id    bigint not null references public.users(id) on delete cascade,
  title      text not null,
  body       text not null default '',
  is_read    integer not null default 0,
  created_at text collate "C" not null
);
create index if not exists notifications_user_idx on public.notifications(user_id, is_read);

create table if not exists public.kyc_requests (
  id          bigint generated always as identity primary key,
  user_id     bigint not null references public.users(id) on delete cascade,
  ref         text not null unique,
  doc_type    text not null,
  note        text not null default '',
  status      text not null default 'pending' check (status in ('pending','approved','declined')),
  review_note text not null default '',
  created_at  text collate "C" not null,
  decided_at  text collate "C"
);
create index if not exists kyc_requests_user_idx on public.kyc_requests(user_id);

create table if not exists public.saved_recipients (
  id             bigint generated always as identity primary key,
  user_id        bigint not null references public.users(id) on delete cascade,
  kind           text not null,
  name           text not null,
  account_number text not null,
  bank_name      text not null default '',
  created_at     text collate "C" not null,
  unique (user_id, kind, account_number, bank_name)
);

create table if not exists public.site_assets (
  id           bigint generated always as identity primary key,
  name         text not null unique,
  content_type text not null,
  data_b64     text not null,
  updated_at   text collate "C" not null
);

-- Note: public.deposit_requests is no longer used by the app; it is left in place (harmless, nothing reads it).

alter table public.notifications     enable row level security;
alter table public.kyc_requests      enable row level security;
alter table public.saved_recipients  enable row level security;
alter table public.site_assets       enable row level security;
revoke all on public.notifications, public.kyc_requests, public.saved_recipients, public.site_assets from anon, authenticated;
