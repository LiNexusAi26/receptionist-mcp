-- receptionist-mcp schema for Supabase / Postgres.
-- Apply with: supabase db push   (or paste into the SQL editor)

create extension if not exists btree_gist;

create table if not exists public.callers (
    phone       text primary key check (phone ~ '^\+[0-9]{11,15}$'),
    name        text,
    email       text,
    notes       text,
    created_at  timestamptz not null default now(),
    last_seen   timestamptz not null default now()
);

create table if not exists public.appointments (
    id          text primary key,
    phone       text not null references public.callers(phone),
    service_id  text not null,
    starts_at   timestamptz not null,
    ends_at     timestamptz not null,
    status      text not null check (status in ('booked', 'cancelled')),
    notes       text,
    created_at  timestamptz not null default now(),
    updated_at  timestamptz not null default now(),
    check (ends_at > starts_at),
    -- The database itself refuses overlapping bookings, even under concurrent calls
    -- or writes from other apps. The server maps the violation (SQLSTATE 23P01)
    -- to "That slot was just taken."
    constraint appointments_no_overlap
        exclude using gist (tstzrange(starts_at, ends_at) with &&)
        where (status = 'booked')
);

create index if not exists appointments_phone_starts_idx on public.appointments (phone, starts_at);

create table if not exists public.messages (
    id          text primary key,
    phone       text not null,
    name        text,
    reason      text not null,
    urgency     text not null check (urgency in ('low', 'normal', 'high', 'emergency')),
    kind        text not null check (kind in ('message', 'escalation')),
    created_at  timestamptz not null default now()
);

create index if not exists messages_created_idx on public.messages (created_at desc);

-- Lock the tables down: RLS on, no policies. Only the service-role key used by the
-- MCP server (which bypasses RLS) can read or write caller data.
alter table public.callers      enable row level security;
alter table public.appointments enable row level security;
alter table public.messages     enable row level security;
