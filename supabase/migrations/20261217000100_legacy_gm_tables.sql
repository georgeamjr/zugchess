-- ZugChess: ajuste das tabelas que já existiam no projeto Supabase antes desta migração.
--
-- gm_games     -> substituída por players / events / games (migração 20261217000000).
--                 Estava vazia; só é removida se continuar vazia.
-- gm_positions -> mantida como "explorador de aberturas" (estatística por posição + lance),
--                 mas a função de escrita deixa de ser executável pela API pública.

-- ---------------------------------------------------------------------------
-- gm_games: remover se vazia
-- ---------------------------------------------------------------------------
do $$
begin
  if to_regclass('public.gm_games') is not null then
    if exists (select 1 from public.gm_games limit 1) then
      raise notice 'gm_games tem dados; mantida. Migre-a para public.games antes de remover.';
    else
      drop table public.gm_games;
    end if;
  end if;
end $$;

-- ---------------------------------------------------------------------------
-- gm_positions: criar se não existir, depois endurecer
-- ---------------------------------------------------------------------------
create table if not exists public.gm_positions (
  id          bigint generated always as identity primary key,
  fen_key     text    not null,
  move_san    text    not null,
  games_count integer not null default 0,
  white_wins  integer not null default 0,
  draws       integer not null default 0,
  black_wins  integer not null default 0,
  unique (fen_key, move_san)
);
alter table public.gm_positions enable row level security;

drop policy if exists "Leitura publica gm_positions" on public.gm_positions;
create policy "Leitura publica gm_positions" on public.gm_positions
  for select to anon, authenticated using (true);

-- O índice único (fen_key, move_san) já cobre buscas só por fen_key.
drop index if exists public.idx_gm_positions_fen;

alter table public.gm_positions drop constraint if exists gm_positions_counts_chk;
alter table public.gm_positions
  add constraint gm_positions_counts_chk
  check (white_wins >= 0 and draws >= 0 and black_wins >= 0
         and games_count = white_wins + draws + black_wins);

-- A função era SECURITY DEFINER e executável por anon: qualquer visitante com a
-- chave pública podia inflar as estatísticas. Agora só a service role executa,
-- e o search_path fica fixo.
create or replace function public.upsert_gm_position_stats(p_rows jsonb)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
  insert into public.gm_positions (fen_key, move_san, games_count, white_wins, draws, black_wins)
  select r->>'fen_key', r->>'move_san',
         (r->>'games_count')::int, (r->>'white_wins')::int,
         (r->>'draws')::int, (r->>'black_wins')::int
  from jsonb_array_elements(p_rows) as r
  on conflict (fen_key, move_san) do update set
    games_count = public.gm_positions.games_count + excluded.games_count,
    white_wins  = public.gm_positions.white_wins  + excluded.white_wins,
    draws       = public.gm_positions.draws       + excluded.draws,
    black_wins  = public.gm_positions.black_wins  + excluded.black_wins;
end;
$$;

revoke all on function public.upsert_gm_position_stats(jsonb) from public, anon, authenticated;
grant execute on function public.upsert_gm_position_stats(jsonb) to service_role;

-- normalize_player_name (migração anterior) só usa nomes qualificados; fixar o
-- search_path atende ao alerta function_search_path_mutable do Supabase.
alter function public.normalize_player_name(text) set search_path = '';
