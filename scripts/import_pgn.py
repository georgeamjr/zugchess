#!/usr/bin/env python3
"""
Importa partidas PGN de mestres para o Supabase (Postgres).

Fontes:
  twic       The Week in Chess (partidas OTB recentes, com Elo FIDE e FIDE ID)
  pgnmentor  Arquivos por jogador do PGN Mentor (GMs clássicos e atuais)
  file       Um ou mais arquivos .pgn/.zip locais
  jsonl      Lotes já validados (.jsonl ou .jsonl.gz, uma linha por partida no
             formato de games_staging), só envia para o banco

Regras de filtro (padrão):
  * só xadrez clássico padrão (sem variantes, sem FEN inicial);
  * todos os lances são validados com python-chess (partida com lance ilegal é descartada);
  * mantém a partida se os DOIS jogadores tiverem Elo >= --min-elo (1700),
    ou se algum dos dois for GM;
  * na fonte pgnmentor (coleções de GMs), partidas antigas sem Elo também entram;
  * duplicatas são removidas por hash de (brancas, negras, data, lances).

Exemplos:
  # só contar o que entraria, sem gravar nada
  python scripts/import_pgn.py twic --from 1660 --to 1675 --dry-run

  # gravar pela API do Supabase (função import_games; chave secreta/service_role)
  export SUPABASE_URL='https://<ref>.supabase.co'
  export SUPABASE_SERVICE_KEY='<chave secreta>'   # opcional se um proxy já injeta o header apikey
  python scripts/import_pgn.py twic --from 1624 --to 1675 --rest

  # ou gravar direto no Postgres (connection string do Supabase: Project Settings > Database)
  export DATABASE_URL='postgresql://postgres.<ref>:<senha>@aws-0-<regiao>.pooler.supabase.com:5432/postgres'
  python scripts/import_pgn.py twic --from 1500 --to 1675
  python scripts/import_pgn.py pgnmentor --players Carlsen Kasparov Fischer
  python scripts/import_pgn.py pgnmentor --all-players

Dependências: pip install chess psycopg[binary] requests
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import os
import re
import sys
import unicodedata
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date

import chess
import chess.pgn
import requests

UA = {"User-Agent": "zugchess-importer/1.0"}
TWIC_URL = "https://theweekinchess.com/zips/twic{n}g.zip"
PGNMENTOR_INDEX = "https://www.pgnmentor.com/files.html"
PGNMENTOR_URL = "https://www.pgnmentor.com/players/{name}.zip"

VALID_TITLES = {"GM", "IM", "FM", "CM", "WGM", "WIM", "WFM", "WCM", "NM"}
RESULTS = {"1-0", "0-1", "1/2-1/2", "*"}

STAGING_COLS = [
    "white", "white_fide_id", "white_title", "white_elo", "white_fed",
    "black", "black_fide_id", "black_title", "black_elo", "black_fed",
    "event", "site", "event_date", "event_type",
    "round", "played_on", "date_raw", "year",
    "result", "eco", "opening", "variation",
    "time_control", "time_class", "ply_count", "moves",
    "source", "source_ref", "content_hash",
]


# ---------------------------------------------------------------------------
# Normalização
# ---------------------------------------------------------------------------
def name_key(name: str) -> str:
    """Mesmo resultado de public.normalize_player_name() no banco."""
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "", s)


def to_int(v, lo=None, hi=None):
    try:
        x = int(str(v).strip())
    except (TypeError, ValueError):
        return None
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        return None
    return x


def parse_pgn_date(raw: str | None):
    """'2026.12.08' -> (date, 2026); '1995.??.??' -> (None, 1995)."""
    if not raw:
        return None, None
    m = re.match(r"^(\d{4})[.\-/](\d{2}|\?\?)[.\-/](\d{2}|\?\?)$", raw.strip())
    if not m:
        y = to_int(raw[:4], 1400, 2100)
        return None, y
    y = to_int(m.group(1), 1400, 2100)
    if y is None:
        return None, None
    try:
        return date(y, int(m.group(2)), int(m.group(3))), y
    except ValueError:
        return None, y


def time_class_of(tc: str | None, event: str) -> str:
    ev = (event or "").lower()
    for word, cls in (("bullet", "bullet"), ("blitz", "blitz"), ("rapid", "rapid"),
                      ("corr", "correspondence"), ("iccf", "correspondence")):
        if word in ev:
            return cls
    if not tc or tc in ("-", "?"):
        return "unknown"
    # Ex.: "40/7200:1800+30", "5400+30", "180+2"
    first = tc.split(":")[0]
    m = re.match(r"^(?:(\d+)/)?(\d+)(?:\+(\d+))?$", first)
    if not m:
        return "unknown"
    base, inc = int(m.group(2)), int(m.group(3) or 0)
    if m.group(1):  # "40/7200" = ritmo clássico por número de lances
        return "classical"
    est = base + 40 * inc
    if est < 180:
        return "bullet"
    if est < 600:
        return "blitz"
    if est < 3600:
        return "rapid"
    return "classical"


# ---------------------------------------------------------------------------
# Parsing / validação
# ---------------------------------------------------------------------------
@dataclass
class Stats:
    total: int = 0
    kept: int = 0
    illegal: int = 0
    variant: int = 0
    low_elo: int = 0
    empty: int = 0
    reasons: dict = field(default_factory=dict)

    def add(self, other: "Stats"):
        for k in ("total", "kept", "illegal", "variant", "low_elo", "empty"):
            setattr(self, k, getattr(self, k) + getattr(other, k))


def game_to_row(game: chess.pgn.Game, source: str, source_ref: str,
                min_elo: int, keep_without_elo: bool, st: Stats):
    h = game.headers
    st.total += 1

    if h.get("Variant", "Standard").lower() not in ("standard", "chess", "") or h.get("FEN") or h.get("SetUp") == "1":
        st.variant += 1
        return None
    if game.errors:
        st.illegal += 1
        return None

    board = game.board()
    sans = []
    try:
        for mv in game.mainline_moves():
            sans.append(board.san(mv))
            board.push(mv)
    except Exception:
        st.illegal += 1
        return None
    if not sans:
        st.empty += 1
        return None

    white, black = h.get("White", "").strip(), h.get("Black", "").strip()
    if not white or not black or white == "?" or black == "?":
        st.empty += 1
        return None

    we, be = to_int(h.get("WhiteElo"), 100, 3500), to_int(h.get("BlackElo"), 100, 3500)
    wt = (h.get("WhiteTitle") or "").upper() or None
    bt = (h.get("BlackTitle") or "").upper() or None
    wt = wt if wt in VALID_TITLES else None
    bt = bt if bt in VALID_TITLES else None

    keep = (we is not None and be is not None and we >= min_elo and be >= min_elo) \
        or "GM" in (wt, bt) \
        or (keep_without_elo and (we is None or be is None)
            and (we is None or we >= min_elo) and (be is None or be >= min_elo))
    if not keep:
        st.low_elo += 1
        return None

    played_on, year = parse_pgn_date(h.get("Date"))
    event_date, _ = parse_pgn_date(h.get("EventDate"))
    result = h.get("Result", "*")
    result = result if result in RESULTS else "*"
    eco = (h.get("ECO") or "").upper()
    eco = eco if re.match(r"^[A-E]\d\d$", eco) else None
    moves = " ".join(sans)
    event = (h.get("Event") or "").strip() or "?"
    site = (h.get("Site") or "").strip()

    digest = hashlib.md5(
        f"{name_key(white)}|{name_key(black)}|{h.get('Date', '')}|{moves}".encode()
    ).hexdigest()

    st.kept += 1
    return {
        "white": white, "white_fide_id": to_int(h.get("WhiteFideId"), 1), "white_title": wt,
        "white_elo": we, "white_fed": (h.get("WhiteTeam") or "")[:3].upper() or None,
        "black": black, "black_fide_id": to_int(h.get("BlackFideId"), 1), "black_title": bt,
        "black_elo": be, "black_fed": (h.get("BlackTeam") or "")[:3].upper() or None,
        "event": event, "site": site, "event_date": event_date, "event_type": h.get("EventType") or None,
        "round": h.get("Round") or None, "played_on": played_on, "date_raw": h.get("Date") or None,
        "year": year, "result": result, "eco": eco,
        "opening": h.get("Opening") or None, "variation": h.get("Variation") or None,
        "time_control": h.get("TimeControl") or None,
        "time_class": time_class_of(h.get("TimeControl"), event),
        "ply_count": len(sans), "moves": moves,
        "source": source, "source_ref": source_ref, "content_hash": "\\x" + digest,
    }


def parse_pgn_text(text: str, source: str, source_ref: str, min_elo: int, keep_without_elo: bool):
    import logging
    logging.getLogger("chess.pgn").setLevel(logging.CRITICAL)
    st = Stats()
    rows, seen = [], set()
    f = io.StringIO(text)
    while True:
        try:
            game = chess.pgn.read_game(f)
        except Exception:
            st.total += 1
            st.illegal += 1
            continue
        if game is None:
            break
        row = game_to_row(game, source, source_ref, min_elo, keep_without_elo, st)
        if row and row["content_hash"] not in seen:
            seen.add(row["content_hash"])
            rows.append(row)
    return rows, st


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------
def fetch_pgn_texts(url: str):
    r = requests.get(url, headers=UA, timeout=120)
    r.raise_for_status()
    if url.endswith(".zip") or r.content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(r.content)) as z:
            for n in z.namelist():
                if n.lower().endswith(".pgn"):
                    yield z.read(n).decode("latin-1")
    else:
        yield r.content.decode("latin-1")


def read_local(path: str):
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.lower().endswith(".pgn"):
                    yield z.read(n).decode("latin-1")
    else:
        with open(path, encoding="latin-1") as fh:
            yield fh.read()


def pgnmentor_players():
    html = requests.get(PGNMENTOR_INDEX, headers=UA, timeout=60).text
    return sorted(set(re.findall(r"players/([A-Za-z]+)\.zip", html)))


def job(task):
    """Executado em processo separado: baixa (ou lê) e valida um arquivo."""
    kind, ref, source, min_elo, keep_without_elo = task
    rows, st = [], Stats()
    try:
        texts = read_local(ref) if kind == "file" else fetch_pgn_texts(ref)
        for t in texts:
            r, s = parse_pgn_text(t, source, os.path.basename(ref).split(".")[0], min_elo, keep_without_elo)
            rows.extend(r)
            st.add(s)
    except requests.HTTPError as e:
        return ref, [], st, f"HTTP {e.response.status_code}"
    except Exception as e:  # noqa: BLE001
        return ref, [], st, repr(e)
    return ref, rows, st, None


# ---------------------------------------------------------------------------
# Banco
# ---------------------------------------------------------------------------
MERGE_SQL = """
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

truncate public.games_staging;
"""


def write_rows_db(conn, rows):
    with conn.cursor() as cur:
        cur.execute("truncate public.games_staging")
        with cur.copy(f"copy public.games_staging ({', '.join(STAGING_COLS)}) from stdin") as cp:
            for r in rows:
                cp.write_row([r[c] for c in STAGING_COLS])
        cur.execute("select count(*) from public.games")
        before = cur.fetchone()[0]
        cur.execute(MERGE_SQL)
        cur.execute("select count(*) from public.games")
        after = cur.fetchone()[0]
    conn.commit()
    return after - before


def write_rows_rest(base_url, rows, batch=2000):
    """Envia lotes para POST /rest/v1/rpc/import_games (merge feito no banco)."""
    import json
    import time
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    headers = {"Content-Type": "application/json", **UA}
    if key:
        headers["apikey"] = key
        if key.count(".") == 2:  # chave legada em JWT também precisa do Bearer
            headers["Authorization"] = f"Bearer {key}"
    url = base_url.rstrip("/") + "/rest/v1/rpc/import_games"
    inserted = 0
    for i in range(0, len(rows), batch):
        chunk = rows[i:i + batch]
        payload = json.dumps({"p_rows": chunk}, default=str)
        for attempt in range(5):
            try:
                r = requests.post(url, data=payload, headers=headers, timeout=300)
            except requests.RequestException:
                r = None
            if r is not None and r.ok:
                inserted += int(r.json() or 0)
                break
            if r is not None and r.status_code < 500 and r.status_code != 429:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
            time.sleep(2 ** attempt)
        else:
            raise RuntimeError("falhou após 5 tentativas")
    return inserted


def write_rows_csv(out_dir, ref, rows):
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, os.path.basename(ref).split(".")[0] + ".csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=STAGING_COLS)
        w.writeheader()
        w.writerows(rows)
    return path


def upload_jsonl(a):
    import gzip
    import json
    if not (a.rest or a.db):
        sys.exit("jsonl precisa de --rest ou DATABASE_URL")
    conn = None
    if not a.rest:
        import psycopg
        conn = psycopg.connect(a.db)
    sent = inserted = 0
    batch = []

    def flush():
        nonlocal inserted
        if batch:
            n = write_rows_rest(os.environ["SUPABASE_URL"], batch) if a.rest else write_rows_db(conn, batch)
            inserted += n
            print(f"{sent} enviadas, {inserted} novas", flush=True)
            batch.clear()

    for path in a.paths or []:
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                if a.limit and sent >= a.limit:
                    break
                batch.append(json.loads(line))
                sent += 1
                if len(batch) >= 10000:
                    flush()
    flush()
    print(f"TOTAL: {sent} enviadas, {inserted} inseridas")
    if conn is not None:
        conn.close()


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", choices=["twic", "pgnmentor", "file", "jsonl"])
    ap.add_argument("--from", dest="frm", type=int, help="TWIC: primeira edição (ex.: 920)")
    ap.add_argument("--to", type=int, help="TWIC: última edição")
    ap.add_argument("--players", nargs="*", help="pgnmentor: nomes dos arquivos (ex.: Carlsen Kasparov)")
    ap.add_argument("--all-players", action="store_true", help="pgnmentor: todos os jogadores do site")
    ap.add_argument("--paths", nargs="*", help="file: arquivos .pgn ou .zip")
    ap.add_argument("--min-elo", type=int, default=1700)
    ap.add_argument("--limit", type=int, help="jsonl: para depois de N partidas")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--dry-run", action="store_true", help="só valida e conta, não grava")
    ap.add_argument("--csv-dir", help="grava CSVs (formato da games_staging) em vez do banco")
    ap.add_argument("--db", default=os.environ.get("DATABASE_URL"), help="connection string Postgres")
    ap.add_argument("--rest", action="store_true", help="grava pela API do Supabase (SUPABASE_URL)")
    a = ap.parse_args()

    if a.source == "jsonl":
        return upload_jsonl(a)
    if a.source == "twic":
        if not (a.frm and a.to):
            ap.error("twic precisa de --from e --to")
        tasks = [("url", TWIC_URL.format(n=n), "twic", a.min_elo, False) for n in range(a.frm, a.to + 1)]
    elif a.source == "pgnmentor":
        names = pgnmentor_players() if a.all_players else (a.players or [])
        if not names:
            ap.error("pgnmentor precisa de --players ou --all-players")
        tasks = [("url", PGNMENTOR_URL.format(name=n), "pgnmentor", a.min_elo, True) for n in names]
    else:
        tasks = [("file", p, "file", a.min_elo, False) for p in (a.paths or [])]

    conn = None
    if a.rest and not os.environ.get("SUPABASE_URL"):
        ap.error("--rest precisa de SUPABASE_URL")
    if not a.dry_run and not a.csv_dir and not a.rest:
        if not a.db:
            ap.error("defina DATABASE_URL (ou use --dry-run / --csv-dir)")
        import psycopg
        conn = psycopg.connect(a.db)

    total, inserted = Stats(), 0
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        for ref, rows, st, err in ex.map(job, tasks):
            total.add(st)
            tag = os.path.basename(ref)
            if err:
                print(f"[erro] {tag}: {err}", file=sys.stderr)
                continue
            msg = f"{tag}: {st.total} lidas, {st.kept} válidas (ilegais {st.illegal}, variantes {st.variant}, Elo baixo {st.low_elo})"
            if conn is not None and rows:
                n = write_rows_db(conn, rows)
                inserted += n
                msg += f", {n} novas no banco"
            elif a.rest and not a.dry_run and rows:
                n = write_rows_rest(os.environ["SUPABASE_URL"], rows)
                inserted += n
                msg += f", {n} novas no banco"
            elif a.csv_dir and rows:
                msg += f" -> {write_rows_csv(a.csv_dir, ref, rows)}"
            print(msg, flush=True)

    print(f"\nTOTAL: {total.total} lidas, {total.kept} válidas, {total.illegal} com lance ilegal/erro, "
          f"{total.variant} variantes, {total.low_elo} abaixo do Elo mínimo"
          + (f", {inserted} inseridas" if (conn is not None or a.rest) else ""))
    if conn is not None:
        conn.close()


if __name__ == "__main__":
    main()
