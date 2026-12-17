-- Importação em lote pela API do Supabase (PostgREST), sem precisar da senha do banco.
-- O importador chama POST /rest/v1/rpc/import_games com um array JSON de linhas no
-- formato de public.games_staging. Só a service_role pode executar.

create or replace function public.import_games(p_rows jsonb)
returns integer
language plpgsql
security definer
set search_path = ''
set statement_timeout = '5min'
as $fn$
declare
  v_inserted integer := 0;
begin
  -- uma importação por vez (a staging é compartilhada)
  lock table public.games_staging in exclusive mode;
  truncate public.games_staging;

  insert into public.games_staging
  select * from jsonb_populate_recordset(null::public.games_staging, p_rows);

  -- 1. jogadores com FIDE ID
  insert into public.players (name, name_key, fide_id, title, federation, peak_elo)
  select distinct on (fide_id) name, public.normalize_player_name(name), fide_id, title, fed, elo
  from (
    select white as name, white_fide_id as fide_id, white_title as title, white_fed as fed, white_elo as elo
    from public.games_staging where white_fide_id is not null
    union all
    select black, black_fide_id, black_title, black_fed, black_elo
    from public.games_staging where black_fide_id is not null
  ) s
  order by fide_id, elo desc nulls last
  on conflict (fide_id) do update
    set peak_elo = greatest(public.players.peak_elo, excluded.peak_elo),
        title    = coalesce(excluded.title, public.players.title),
        federation = coalesce(public.players.federation, excluded.federation);

  -- 2. jogadores sem FIDE ID que ainda não existem pelo nome normalizado
  insert into public.players (name, name_key, title, peak_elo)
  select distinct on (k) name, k, title, elo
  from (
    select white as name, public.normalize_player_name(white) as k, white_title as title, white_elo as elo
    from public.games_staging where white_fide_id is null
    union all
    select black, public.normalize_player_name(black), black_title, black_elo
    from public.games_staging where black_fide_id is null
  ) s
  where not exists (select 1 from public.players p where p.name_key = s.k)
  order by k, elo desc nulls last
  on conflict (name_key) where fide_id is null do nothing;

  -- 3. eventos
  insert into public.events (name, site, start_date, event_type)
  select distinct on (event, coalesce(site, ''), event_date) event, coalesce(site, ''), event_date, event_type
  from public.games_staging
  order by event, coalesce(site, ''), event_date
  on conflict (name, site, start_date) do nothing;

  -- 4. partidas
  insert into public.games (
    event_id, round, played_on, date_raw, year, white_id, black_id, white_elo, black_elo,
    white_title, black_title, result, eco, opening, variation, time_control, time_class,
    ply_count, moves, source, source_ref, content_hash)
  select event_id, round, played_on, date_raw, year, white_id, black_id, white_elo, black_elo,
    white_title, black_title, result, eco, opening, variation, time_control, time_class,
    ply_count, moves, source, source_ref, content_hash
  from (
  select distinct on (s.content_hash)
    e.id as event_id, s.round, s.played_on, s.date_raw, s.year,
    coalesce((select id from public.players where fide_id = s.white_fide_id),
             (select id from public.players where name_key = public.normalize_player_name(s.white) order by id limit 1)) as white_id,
    coalesce((select id from public.players where fide_id = s.black_fide_id),
             (select id from public.players where name_key = public.normalize_player_name(s.black) order by id limit 1)) as black_id,
    s.white_elo, s.black_elo, s.white_title, s.black_title,
    s.result::public.game_result as result, s.eco, s.opening, s.variation, s.time_control,
    s.time_class::public.time_class as time_class, s.ply_count, s.moves, s.source, s.source_ref, s.content_hash
  from public.games_staging s
  left join public.events e
    on e.name = s.event and e.site = coalesce(s.site, '') and e.start_date is not distinct from s.event_date
  ) q
  where white_id <> black_id
  on conflict (content_hash) do nothing;
  get diagnostics v_inserted = row_count;

  truncate public.games_staging;
  return v_inserted;
end;
$fn$;

revoke all on function public.import_games(jsonb) from public, anon, authenticated;
grant execute on function public.import_games(jsonb) to service_role;
