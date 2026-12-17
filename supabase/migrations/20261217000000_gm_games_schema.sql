-- ZugChess: base de partidas de mestres (GMs e jogadores com Elo >= 1700)
--
-- Modelo:
--   players  - um registro por jogador (FIDE ID quando existir, senão nome normalizado)
--   events   - torneio / match
--   games    - uma partida, com lances em SAN validados e cabeçalhos principais
--   games_staging - tabela temporária (UNLOGGED) usada só pelo script de importação
--
-- Leitura pública (anon) via RLS; escrita só com a service role / conexão direta.

create schema if not exists extensions;
create extension if not exists pg_trgm  with schema extensions;
create extension if not exists unaccent with schema extensions;

-- ---------------------------------------------------------------------------
-- Tipos
-- ---------------------------------------------------------------------------
do $$ begin
  create type game_result as enum ('1-0', '0-1', '1/2-1/2', '*');
exception when duplicate_object then null; end $$;

do $$ begin
  create type time_class as enum ('classical', 'rapid', 'blitz', 'bullet', 'correspondence', 'unknown');
exception when duplicate_object then null; end $$;

-- Nome normalizado para casar "Carlsen, Magnus" / "Carlsen,M" sem acento e sem caixa.
create or replace function public.normalize_player_name(n text)
returns text language sql immutable parallel safe set search_path = '' as $$
  select regexp_replace(lower(extensions.unaccent('extensions.unaccent'::regdictionary, coalesce(n, ''))), '[^a-z0-9]+', '', 'g')
$$;

-- ---------------------------------------------------------------------------
-- Jogadores
-- ---------------------------------------------------------------------------
create table if not exists public.players (
  id          bigint generated always as identity primary key,
  name        text        not null,
  name_key    text        not null,
  fide_id     integer     unique,
  title       text        check (title in ('GM','IM','FM','CM','WGM','WIM','WFM','WCM','NM')),
  federation  char(3),
  peak_elo    smallint    check (peak_elo between 0 and 3500),
  created_at  timestamptz not null default now()
);

-- Sem FIDE ID, o nome normalizado identifica o jogador.
create unique index if not exists players_name_key_no_fide_uidx
  on public.players (name_key) where fide_id is null;
create index if not exists players_name_key_idx  on public.players (name_key);
create index if not exists players_name_trgm_idx on public.players using gin (name extensions.gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- Eventos
-- ---------------------------------------------------------------------------
create table if not exists public.events (
  id          bigint generated always as identity primary key,
  name        text not null,
  site        text not null default '',
  start_date  date,
  event_type  text,
  unique nulls not distinct (name, site, start_date)
);
create index if not exists events_name_trgm_idx on public.events using gin (name extensions.gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- Partidas
-- ---------------------------------------------------------------------------
create table if not exists public.games (
  id            bigint generated always as identity primary key,
  event_id      bigint      references public.events (id) on delete set null,
  round         text,
  played_on     date,                       -- data completa quando conhecida
  date_raw      text,                       -- data original do PGN (ex.: 1995.??.??)
  year          smallint,
  white_id      bigint      not null references public.players (id),
  black_id      bigint      not null references public.players (id),
  white_elo     smallint    check (white_elo between 0 and 3500),
  black_elo     smallint    check (black_elo between 0 and 3500),
  white_title   text,
  black_title   text,
  result        game_result not null,
  eco           char(3)     check (eco ~ '^[A-E][0-9]{2}$'),
  opening       text,
  variation     text,
  time_control  text,
  time_class    time_class  not null default 'unknown',
  ply_count     smallint    not null check (ply_count >= 0),
  moves         text        not null,       -- lances SAN separados por espaço, já validados
  source        text        not null,       -- twic, pgnmentor, lichess_elite, curated...
  source_ref    text,                       -- ex.: twic1675
  content_hash  bytea       not null unique,-- md5(brancas|negras|data|lances) p/ deduplicar
  created_at    timestamptz not null default now(),
  check (white_id <> black_id)
);

create index if not exists games_eco_idx        on public.games (eco);
create index if not exists games_white_idx      on public.games (white_id, played_on desc);
create index if not exists games_black_idx      on public.games (black_id, played_on desc);
create index if not exists games_event_idx      on public.games (event_id);
create index if not exists games_year_idx       on public.games (year);
create index if not exists games_opening_trgm_idx on public.games using gin (opening extensions.gin_trgm_ops);

-- ---------------------------------------------------------------------------
-- View usada pelo site (nomes já resolvidos + PGN reconstruído)
-- ---------------------------------------------------------------------------
create or replace view public.games_view
with (security_invoker = true) as
select
  g.id, g.played_on, g.date_raw, g.year, g.round,
  e.name as event, e.site,
  w.name as white, w.fide_id as white_fide_id, g.white_elo, g.white_title,
  b.name as black, b.fide_id as black_fide_id, g.black_elo, g.black_title,
  g.result, g.eco, g.opening, g.variation, g.time_class, g.ply_count,
  g.moves, g.source
from public.games g
join public.players w on w.id = g.white_id
join public.players b on b.id = g.black_id
left join public.events e on e.id = g.event_id;

-- ---------------------------------------------------------------------------
-- RLS: leitura pública, escrita só por service role
-- ---------------------------------------------------------------------------
alter table public.players enable row level security;
alter table public.events  enable row level security;
alter table public.games   enable row level security;

drop policy if exists "leitura publica" on public.players;
drop policy if exists "leitura publica" on public.events;
drop policy if exists "leitura publica" on public.games;
create policy "leitura publica" on public.players for select to anon, authenticated using (true);
create policy "leitura publica" on public.events  for select to anon, authenticated using (true);
create policy "leitura publica" on public.games   for select to anon, authenticated using (true);

-- ---------------------------------------------------------------------------
-- Staging da importação (não exposta pela API)
-- ---------------------------------------------------------------------------
create unlogged table if not exists public.games_staging (
  white text, white_fide_id integer, white_title text, white_elo smallint, white_fed text,
  black text, black_fide_id integer, black_title text, black_elo smallint, black_fed text,
  event text, site text, event_date date, event_type text,
  round text, played_on date, date_raw text, year smallint,
  result text, eco text, opening text, variation text,
  time_control text, time_class text, ply_count smallint, moves text,
  source text, source_ref text, content_hash bytea
);
alter table public.games_staging enable row level security;  -- sem policy = sem acesso via API
revoke all on public.games_staging from anon, authenticated;
