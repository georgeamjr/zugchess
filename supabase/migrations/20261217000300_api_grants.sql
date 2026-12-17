-- Permissões da API (PostgREST) para as tabelas de partidas.
--
-- Neste projeto as tabelas novas não recebem GRANT automático para os papéis da API,
-- então a policy "leitura publica" sozinha não basta: sem GRANT SELECT o PostgREST
-- responde 42501 (permission denied). O RLS continua limitando o acesso a leitura.

grant usage on schema public to anon, authenticated, service_role;

grant select on public.players, public.events, public.games, public.games_view, public.gm_positions
  to anon, authenticated;

grant select, insert, update, delete on public.players, public.events, public.games, public.gm_positions
  to service_role;
grant select on public.games_view to service_role;
grant usage, select on all sequences in schema public to service_role;

-- games_staging continua fora da API.
revoke all on public.games_staging from anon, authenticated, service_role;
