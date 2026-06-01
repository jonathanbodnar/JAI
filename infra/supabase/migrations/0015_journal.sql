-- Journal — long-form, Google-Docs-style entries that feed the identity
-- graph + memory. Unlike notes (quick, Keep-style cards), journal entries
-- are reflective writing: beliefs, goals, processing. Each entry is
-- chunked into Qdrant, mined for identity facts (Mem0) and entities/
-- relations (Neo4j) so what the user writes here shapes JAI's model of
-- them over time.

create table if not exists public.journal_entries (
  id            uuid primary key default gen_random_uuid(),
  user_id       uuid not null references public.users(id) on delete cascade,
  title         text,
  body          text not null default '',
  tags          text[] not null default '{}',
  mood          text,
  word_count    int not null default 0,
  -- 'idle'      → has unsynced edits (or never synced)
  -- 'indexing'  → background sync in flight
  -- 'indexed'   → contents reflected in memory/graph
  -- 'failed'    → last sync errored (see index_error)
  index_status  text not null default 'idle',
  index_error   text,
  indexed_at    timestamptz,
  metadata      jsonb not null default '{}'::jsonb,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);

create index if not exists journal_entries_user on public.journal_entries(user_id, updated_at desc);

alter table public.journal_entries enable row level security;

drop policy if exists journal_entries_owner on public.journal_entries;
create policy journal_entries_owner on public.journal_entries
  for all using (auth.uid() = user_id) with check (auth.uid() = user_id);

-- keep updated_at fresh on every write
create or replace function public.touch_journal_updated_at()
returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end
$$;

drop trigger if exists trg_journal_touch on public.journal_entries;
create trigger trg_journal_touch
  before update on public.journal_entries
  for each row execute function public.touch_journal_updated_at();

-- Realtime so entries + sync-status changes appear instantly across tabs.
do $$
begin
  if not exists (
    select 1 from pg_publication_tables
    where pubname = 'supabase_realtime'
      and schemaname = 'public'
      and tablename = 'journal_entries'
  ) then
    alter publication supabase_realtime add table public.journal_entries;
  end if;
end
$$;
