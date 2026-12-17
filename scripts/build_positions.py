#!/usr/bin/env python3
"""Preenche public.gm_position_moves (explorador de posições do Estúdio Stockfish).

Lê os lances de public.games pela API do Supabase, reproduz os 20 primeiros lances
(40 meios-lances) de cada partida e grava, por (posição, lance):
  * todo par jogado em 2 ou mais partidas;
  * em cada partida, só o primeiro par que nenhuma outra partida jogou (ponto em que
    ela saiu da teoria). O site reproduz a própria partida a partir daí.

A chave da posição é FNV-1a 64 bits (com sinal) de "peças lado roque" do FEN, igual
a gmPositionKey() no index.html.

Uso (recria a tabela do zero):
  export SUPABASE_URL='https://<ref>.supabase.co'
  export SUPABASE_SERVICE_KEY='<chave secreta>'   # opcional se um proxy já injeta o header apikey
  python scripts/build_positions.py --truncate-first
"""
import argparse
import io
import os
import time
from multiprocessing import Pool

import chess
import requests

MAX_PLY = 40
U64 = (1 << 64) - 1
RESULT_INDEX = {"1-0": 0, "1/2-1/2": 1, "0-1": 2}


def position_key(board: chess.Board) -> int:
    s = " ".join(board.fen().split(" ")[:3]).encode()
    h = 0xCBF29CE484222325
    for c in s:
        h = ((h ^ c) * 0x100000001B3) & U64
    return h - (1 << 64) if h >= 1 << 63 else h


def game_pairs(item):
    gid, result, moves = item
    board = chess.Board()
    out = []
    for san in moves.split()[:MAX_PLY]:
        key = position_key(board)
        try:
            mv = board.parse_san(san)
        except ValueError:
            break
        out.append((key, san))
        board.push(mv)
    return gid, RESULT_INDEX.get(result, -1), out


def headers():
    key = os.environ.get("SUPABASE_SERVICE_KEY", "x")
    h = {"apikey": key}
    if key.startswith("eyJ"):
        h["Authorization"] = f"Bearer {key}"
    return h


def fetch_games(base):
    last = 0
    while True:
        r = requests.get(f"{base}/rest/v1/games",
                         params={"select": "id,result,moves", "id": f"gt.{last}", "order": "id", "limit": 1000},
                         headers=headers(), timeout=300)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            return
        for row in rows:
            yield row["id"], row["result"], row["moves"]
        last = rows[-1]["id"]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--truncate-first", action="store_true", help="apaga as linhas atuais antes de enviar")
    ap.add_argument("--batch", type=int, default=5000)
    a = ap.parse_args()
    base = os.environ["SUPABASE_URL"].rstrip("/")

    games = list(fetch_games(base))
    print(f"{len(games)} partidas lidas")

    with Pool() as pool:
        results = pool.map(game_pairs, games, chunksize=500)

    agg = {}
    for gid, res, pairs in results:
        for pair in pairs:
            a_ = agg.get(pair)
            if a_ is None:
                agg[pair] = a_ = [0, 0, 0, gid]
            if res >= 0:
                a_[res] += 1
            a_[3] = max(a_[3], gid)

    rows = {p: v for p, v in agg.items() if sum(v[:3]) > 1}
    for gid, res, pairs in results:
        if res < 0:
            continue
        for pair in pairs:
            if pair not in rows and sum(agg[pair][:3]) <= 1:
                rows[pair] = agg[pair]
                break
    print(f"{len(rows)} linhas a enviar")

    if a.truncate_first:
        r = requests.delete(f"{base}/rest/v1/gm_position_moves", params={"pos_key": "not.is.null"},
                            headers=headers(), timeout=600)
        r.raise_for_status()

    items = list(rows.items())
    for i in range(0, len(items), a.batch):
        buf = io.StringIO()
        buf.write("pos_key,move_san,white_wins,draws,black_wins,game_id\n")
        for (k, san), (w, d, b, g) in items[i:i + a.batch]:
            buf.write(f'{k},"{san}",{w},{d},{b},{g}\n')
        for attempt in range(5):
            r = requests.post(f"{base}/rest/v1/gm_position_moves", data=buf.getvalue().encode(),
                              headers={**headers(), "Content-Type": "text/csv", "Prefer": "return=minimal"},
                              timeout=300)
            if r.ok:
                break
            time.sleep(5 * (attempt + 1))
        else:
            r.raise_for_status()
        print(f"{min(i + a.batch, len(items))}/{len(items)}", flush=True)


if __name__ == "__main__":
    main()
