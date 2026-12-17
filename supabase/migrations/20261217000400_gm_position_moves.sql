-- Explorador de posições das partidas de GMs (primeiros 20 lances = 40 meios-lances).
--
-- Uma linha por (posição, lance jogado a partir dela). pos_key é um hash FNV-1a de
-- 64 bits (com sinal) dos três primeiros campos do FEN: peças, lado a jogar e roque
-- (sem en passant e contadores), o mesmo cálculo feito no site (index.html).
--
-- Para caber no plano grátis guardamos:
--   * todo (posição, lance) jogado em 2 ou mais partidas;
--   * em cada partida, só o primeiro (posição, lance) que nenhuma outra partida jogou
--     (o ponto em que ela saiu da teoria). Daí em diante as posições dessa partida são
--     únicas; o site as reconhece reproduzindo a própria partida game_id.
-- game_id aponta para uma partida (a de maior id) que jogou esse lance nessa posição.
-- Preenchida por scripts/build_positions.py.

create table if not exists public.gm_position_moves (
  pos_key    bigint  not null,
  move_san   text    not null,
  white_wins integer not null default 0 check (white_wins >= 0),
  draws      integer not null default 0 check (draws >= 0),
  black_wins integer not null default 0 check (black_wins >= 0),
  game_id    bigint  not null references public.games (id) on delete cascade
);

create index if not exists gm_position_moves_pos_idx on public.gm_position_moves (pos_key);

alter table public.gm_position_moves enable row level security;
drop policy if exists "leitura publica" on public.gm_position_moves;
create policy "leitura publica" on public.gm_position_moves
  for select to anon, authenticated using (true);

grant select on public.gm_position_moves to anon, authenticated;
grant select, insert, update, delete on public.gm_position_moves to service_role;
