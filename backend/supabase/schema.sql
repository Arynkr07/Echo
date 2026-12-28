-- ============================================================================
-- Echo AI Meeting Assistant — Supabase PostgreSQL Schema
-- ============================================================================

-- Enable pgvector in the dedicated `extensions` schema (avoids public clutter)
create extension if not exists vector with schema extensions;

-- ── 1. Meetings ─────────────────────────────────────────────────────────────
create table if not exists public.meetings (
    id              text primary key,
    user_id         text not null default 'anonymous',
    status          text not null default 'active' check (status in ('active', 'ended')),
    started_at      timestamptz not null default now(),
    ended_at        timestamptz,
    tab_url         text not null default '',
    title           text,
    summary         text,
    decisions       jsonb not null default '[]'::jsonb,
    screen_notes    jsonb not null default '[]'::jsonb,
    sentiment_score integer,
    created_at      timestamptz not null default now()
);

create index if not exists idx_meetings_user_started
    on public.meetings (user_id, started_at desc);

-- ── 2. Transcript Segments ──────────────────────────────────────────────────
create table if not exists public.transcript_segments (
    id                   bigint generated always as identity primary key,
    meeting_id           text not null references public.meetings(id) on delete cascade,
    speaker              text not null default 'unknown',
    start_sec            double precision not null default 0,
    end_sec              double precision not null default 0,
    text                 text not null default '',
    language             text,
    language_probability double precision,
    created_at           timestamptz not null default now()
);

create index if not exists idx_transcript_segments_meeting_order
    on public.transcript_segments (meeting_id, start_sec, id);

-- ── 3. Action Items (persisted completion state) ────────────────────────────
create table if not exists public.action_items (
    id          bigint generated always as identity primary key,
    meeting_id  text not null references public.meetings(id) on delete cascade,
    position    integer not null,
    task        text not null,
    owner       text not null default '',
    deadline    text,
    done        boolean not null default false,
    created_at  timestamptz not null default now(),
    unique (meeting_id, position)
);

create index if not exists idx_action_items_meeting_pos
    on public.action_items (meeting_id, position);

-- ── 4. RAG Vector Chunks (for Step 2: Cross-Meeting Search) ─────────────────
create table if not exists public.meeting_chunks (
    id          bigint generated always as identity primary key,
    meeting_id  text not null references public.meetings(id) on delete cascade,
    user_id     text not null default 'anonymous',
    speaker     text not null default 'unknown',
    start_sec   double precision not null default 0,
    content     text not null,
    embedding   extensions.vector(768),
    created_at  timestamptz not null default now()
);

create index if not exists idx_meeting_chunks_meeting
    on public.meeting_chunks (meeting_id);

create index if not exists idx_meeting_chunks_user
    on public.meeting_chunks (user_id, meeting_id);

create index if not exists idx_meeting_chunks_embedding
    on public.meeting_chunks using hnsw (embedding extensions.vector_cosine_ops);

-- Semantic similarity RPC scoped by tenant (fixed search_path for security)
create or replace function public.match_meeting_chunks (
    query_embedding extensions.vector(768),
    match_user_id text,
    match_count integer default 5
)
returns table (
    id bigint,
    meeting_id text,
    speaker text,
    start_sec double precision,
    content text,
    similarity double precision
)
language sql
stable
set search_path = ''
as $$
    select
        mc.id,
        mc.meeting_id,
        mc.speaker,
        mc.start_sec,
        mc.content,
        1 - (mc.embedding operator(extensions.<=>) query_embedding) as similarity
    from public.meeting_chunks mc
    where mc.embedding is not null
      and (
          match_user_id is null
          or match_user_id = 'anonymous'
          or mc.user_id = match_user_id
          or mc.user_id = 'anonymous'
      )
    order by mc.embedding operator(extensions.<=>) query_embedding asc
    limit least(greatest(match_count, 1), 200);
$$;

-- ── 5. OAuth Integrations (for Step 4: Google Calendar Sync) ────────────────
create table if not exists public.user_integrations (
    user_id       text not null,
    provider      text not null,
    access_token  text,
    refresh_token text,
    expires_at    timestamptz,
    updated_at    timestamptz not null default now(),
    primary key (user_id, provider)
);

-- Backend-only tables: RLS enabled with no public anon/authenticated policies.
-- Grant explicit table/sequence/function privileges only to `service_role` (never `anon` or `authenticated`).
alter table public.meetings            enable row level security;
alter table public.transcript_segments enable row level security;
alter table public.action_items        enable row level security;
alter table public.meeting_chunks      enable row level security;
alter table public.user_integrations   enable row level security;

revoke all on table
    public.meetings,
    public.transcript_segments,
    public.action_items,
    public.meeting_chunks,
    public.user_integrations
    from anon, authenticated;

grant select, insert, update, delete on table
    public.meetings,
    public.transcript_segments,
    public.action_items,
    public.meeting_chunks,
    public.user_integrations
    to service_role;

grant usage, select on all sequences in schema public to service_role;

revoke execute on function public.match_meeting_chunks(extensions.vector, text, integer)
    from public, anon, authenticated;
grant execute on function public.match_meeting_chunks(extensions.vector, text, integer)
    to service_role;
