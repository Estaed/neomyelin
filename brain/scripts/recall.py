#!/usr/bin/env python3
"""Recall over the vault's notes: "where did we talk about this before?"

Two engines behind one interface:

    bm25    pure Python, always there
    ollama  bge-m3 embeddings through Ollama's local HTTP API (urllib, no package); used when
            Ollama answers and has the model, never required

`NEOMYELIN_RECALL=bm25|ollama` forces one. Unset, ollama is used when it is ready, else bm25;
if ollama fails mid-query the answer comes from bm25 with a note on stderr.

What it searches: the vault's notes, receipts and open tasks (the scope comment below), never a
dot folder, with one exception: each skill's SKILL.md in the vault's skills hub
(`.brain/skills/<name>/SKILL.md`; not its references/ or anything else in `.brain/`), so a
question about a skill finds what the skill says. A note's `symptoms: ["...", "..."]` frontmatter
line (when the note is needed, in the user's own words) is searched as more chunks of it, all the
lines together and each line alone, so a question asked with any one symptom finds a note titled
after the fix.

WHY BOTH (measured on a 120-note vault, 20 queries, blind run):

    BM25 (index + grep)                   recall@5 0.90   hit@1 0.70
    LLM fact extraction (mem0)            recall@5 0.25   hit@1 0.15   43 min
    plain chunks + nomic-embed-text       recall@5 0.85   hit@1 0.70   18 s
    plain chunks + bge-m3                 recall@5 1.00   hit@1 0.85   26 s   <- ollama engine
    mem0 infer=False + bge-m3             recall@5 1.00   hit@1 0.85   89 s

Same embedder with and without fact extraction gave 0.25 vs 0.85, so the loss was the
extraction step: rewriting a note into ~5 short facts throws away the original words,
identifiers and context that make it findable, and a vault already has a distilled knowledge
layer, so extraction summarised a summary. With it off, mem0 matched plain chunking three
times slower. Hence no LLM on the write path, only an embedder (1.2 GB of VRAM, released when
Ollama idles), and BM25 for everyone else: Ollama-only would make every user install 1.2 GB
and leave recall dead without it.

The index is derived data. Delete `.brain/scripts/.state/recall-*.json` and the next query
rebuilds it; if deleting it could lose a line, the scope has drifted.

Usage:
    python .brain/scripts/recall.py "query text"          # search (refreshes a stale index)
    python .brain/scripts/recall.py "query" --k 8 --json
    python .brain/scripts/recall.py "query" --min-score 0.3
    python .brain/scripts/recall.py "query" --stale       # search without refreshing
    python .brain/scripts/recall.py --update              # incremental index refresh
    python .brain/scripts/recall.py --rebuild             # rebuild from scratch
    python .brain/scripts/recall.py --warm                # session start: refresh, load the model
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
import unicodedata
import urllib.error
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import config  # noqa: E402
import skills_hub  # noqa: E402  (where the hub is and what counts as a skill in it)

STATE_DIR = SCRIPT_DIR / '.state'
ENGINES = ('bm25', 'ollama')
ENGINE_ENV = 'NEOMYELIN_RECALL'

EMBEDDER = os.environ.get('NEOMYELIN_RECALL_EMBEDDER', 'bge-m3')
# Not `localhost`: on Windows it resolves to IPv6 first and falls back to IPv4, and the first
# embedding of a process took 2.1-4.4 s instead of 0.08 s (measured, model warm).
OLLAMA_URL = os.environ.get('NEOMYELIN_OLLAMA_URL', 'http://127.0.0.1:11434').rstrip('/')
# A cold model load measured 5.1 s; Ollama's own default unloads after 5 minutes. Keeping it
# for a working session costs 1.2 GB of VRAM.
KEEP_ALIVE = os.environ.get('NEOMYELIN_RECALL_KEEP_ALIVE', '30m')
EMBED_BATCH = 16

# Measured with bge-m3: a nonsense query's best cosine was 0.4565, real hits 0.49-0.63. Its
# cosine floor is high, so 0.43-0.46 means "unrelated"; the threshold sits between the two so
# an unknown query abstains. BM25 scores are unbounded, so any match counts there.
MIN_SCORE = {'ollama': 0.48, 'bm25': 0.0}

# Chunk size fits the embedder's context (whole notes overflowed: `input length exceeds the
# context length`). BM25 uses the same chunks, so both engines rank the same passages.
CHUNK = 700
OVERLAP = 150
PREVIEW_CHARS = 200
# A safety net, not a budget. A first cap of 12 silently left ~87% of long logs unsearchable;
# hitting this one is reported at the end of the build, never passed over in silence.
MAX_CHUNKS = 600

BM25_K1 = 1.2
BM25_B = 0.75
# Words are also indexed by their first five letters, so "sleeping" finds "sleep" and an
# agglutinative suffix (Turkish "kayıtları") still finds the stem ("kayıt"). An exact match
# scores on both forms, a stem-only match on one.
PREFIX = 5

# Scope: what the original indexes, on any vault. That is the numbered folders, the companion
# folder, knowledge notes, receipts and open tasks; an existing vault's other note folders count
# too, so its notes are found from the first query. Never indexed:
#   - private folders (`700-Private`, any folder named private; config.PRIVATE): official
#     papers stay out of every session.
#   - archives (`900-Archive`, any folder named archive; config.ARCHIVE): old logs and versions
#     outranked the live notes in the original's measurements. The original's one exception,
#     video transcript titles under the archive, is dropped: no archive is ever indexed here.
#   - `daily/`: brain.py fills it with generated views of the receipts indexed from `receipts/`.
#   - knowledge/index.md and knowledge/log.md (tables of the notes themselves; the original
#     indexed knowledge/concepts/ only).
#   - harness instructions at the root, dot folders (.brain, .claude, .git, .obsidian), closed
#     tasks and files marked `"generated": true`.
# The one exception to the dot folders: each skill's SKILL.md in the skills hub
# (`.brain/skills/<name>/SKILL.md`, skills_hub.hub_skills), and nothing else of the skill: its
# references/ stay out, as in the original. Without it the original described a skill from memory
# and proposed a mode its SKILL.md already had.
INSTRUCTION_FILES = {'agents.md', 'claude.md', 'gemini.md'}
SKIP_DIRS = {'node_modules', '__pycache__'}
ROOT_SKIP_DIRS = {'daily'}
SKIP_KEYS = {'knowledge/index.md', 'knowledge/log.md'}
ARCHIVE = config.ARCHIVE
PRIVATE = config.PRIVATE
CLOSED_TASK = {'done', 'cancelled'}
# A note's frontmatter `symptoms: ["...", "..."]` (same rules as `aliases`): when it is needed, in
# the user's own words. Indexed as extra chunks of the note: the lines joined, then each line alone
# (symptom_pieces).
SYMPTOMS = 'symptoms'
SYMPTOM_CHUNK = 'When needed: '
# The chunk layout every index record is written in, kept per note so an update re-chunks only the
# notes whose chunks change, without --rebuild: 2 adds a chunk per symptom line. A record without
# it was written by an earlier release; its chunks are layout 2's unless the note has symptom lines.
SCHEME = 2
# A note about a retired mechanism says so in its first 20 lines; its preview says so too.
HISTORICAL = {'status: historical'}
HISTORY_LINE = ('> History',)


class RecallError(RuntimeError):
    """Recall could not answer; the message says why in one line."""


def _vault() -> Path:
    return config.vault_path(config.load())


def _index_path(engine: str) -> Path:
    return STATE_DIR / f'recall-{engine}.json'


def _engine_id(engine: str) -> str:
    # Vectors from another embedder live in another space: mixing them fails without an error.
    return f'ollama:{EMBEDDER}' if engine == 'ollama' else 'bm25:1'


# ---------------------------------------------------------------------------------------------
# Documents

def _meta(raw: str) -> dict | None:
    """JSON metadata: one object between `---` lines (tasks, receipts, generated views)."""
    if not raw.startswith('---'):
        return None
    end = raw.find('\n---', 3)
    if end == -1:
        return None
    try:
        meta = json.loads(raw[3:end])
    except ValueError:
        return None
    return meta if isinstance(meta, dict) else None


def scope_key(key: str) -> str:
    """Match Windows vault names case-insensitively, keeping the actual spelling for display."""
    return key.lower() if os.name == 'nt' else key


def is_task(key: str) -> bool:
    return scope_key(key).startswith('tasks/')


def _closed(meta: dict | None) -> bool:
    return bool(meta) and str(meta.get('status', '')).casefold() in CLOSED_TASK


def _task_closed(path: Path) -> bool:
    try:
        meta = _meta(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError):
        return False  # an unreadable task counts as open; the build reports it unreadable
    return _closed(meta)


def _skip_dir(name: str, at_root: bool) -> bool:
    key = scope_key(name)
    return (name.startswith('.') or key in SKIP_DIRS or bool(ARCHIVE.search(name))
            or bool(PRIVATE.search(name)) or (at_root and key in ROOT_SKIP_DIRS))


def _linked(info: os.stat_result) -> bool:
    # On Windows a junction can look like an ordinary directory even to os.walk.
    attributes = getattr(info, 'st_file_attributes', 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def linked_path(vault: Path, key: str | Path) -> bool:
    """Check each component from the vault out, before looking beneath it."""
    path = vault
    try:
        for part in Path(key).parts:
            path = path / part
            if _linked(path.lstat()):
                return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def skill_names(vault: Path) -> list[str]:
    """Use the hub's normal discovery only when its file checks cannot follow links."""
    hub = skills_hub.hub(vault)
    if linked_path(vault, hub.relative_to(vault)) or not hub.is_dir():
        return []
    folders = [path for path in hub.iterdir() if not path.name.startswith('.')]
    safe = [path for path in folders if not linked_path(hub, path.name + '/SKILL.md')]
    if len(safe) != len(folders):
        return sorted(path.name for path in safe if (path / 'SKILL.md').is_file())
    return skills_hub.hub_skills(vault)


def documents(vault: Path) -> dict[str, Path]:
    """Every note recall covers, by vault-relative key (scope above). Open tasks only: a closed
    task's result lives in its receipt, and indexed it would come back as open work. Dot folders
    are skipped except for each skill's SKILL.md in the hub (`.brain/skills/<name>/SKILL.md`)."""
    docs: dict[str, Path] = {}
    pending = [vault]
    while pending:
        root = pending.pop()
        at_root = root == vault
        if not at_root and linked_path(vault, root.relative_to(vault)):
            continue
        try:
            with os.scandir(root) as entries:
                children = sorted(entries, key=lambda entry: entry.name)
        except OSError:
            continue
        dirs = []
        for entry in children:
            name = entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if _linked(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                if not _skip_dir(name, at_root):
                    dirs.append(root / name)
                continue
            if not stat.S_ISREG(info.st_mode) or not name.casefold().endswith('.md'):
                continue
            if at_root and name.casefold() in INSTRUCTION_FILES:
                continue
            path = root / name
            key = path.relative_to(vault).as_posix()
            if scope_key(key) in SKIP_KEYS:
                continue
            if is_task(key) and (linked_path(vault, key) or _task_closed(path)):
                continue
            docs[key] = path
        pending.extend(reversed(dirs))
    try:
        skills = skill_names(vault)
    except OSError:
        skills = []  # an unreadable hub is skipped like any unreadable folder above
    for name in skills:
        path = skills_hub.hub(vault) / name / 'SKILL.md'
        docs[path.relative_to(vault).as_posix()] = path
    return docs


def _strip_frontmatter(text: str) -> str:
    if text.startswith('---'):
        end = text.find('\n---', 3)
        if end != -1:
            return text[end + 4:].strip()
    return text.strip()


def _body(key: str, raw: str) -> str:
    """Searchable body. A task's title and next step sit in its metadata; without them the
    task could not be found by its own name, so they lead the body."""
    body = _strip_frontmatter(raw)
    meta = _meta(raw) if is_task(key) else None
    if meta:
        head = ' — '.join(str(meta[k]) for k in ('title', 'next_action') if meta.get(k))
        body = f'{head}\n\n{body}'.strip()
    return body


def _aliases(raw: str, field: str = 'aliases') -> list[str]:
    """Frontmatter `aliases: ["a", "b"]` (or another `field`, such as SYMPTOMS), a one-line
    JSON-style list only."""
    for line in raw.splitlines()[:20]:
        if line.startswith(f'{field}:'):
            value = line.split(':', 1)[1].strip()
            if value.startswith('[') and value.endswith(']'):
                try:
                    items = json.loads(value)
                except ValueError:
                    return []
                return [str(a).strip() for a in items if str(a).strip()][:8]
            return []
    return []


def symptom_lines(raw: str) -> list[str]:
    """The note's `symptoms:` lines as recall reads them."""
    return _aliases(raw, SYMPTOMS)


def symptom_pieces(symptoms: list[str]) -> list[str]:
    """The chunks a note's symptom lines add: all of them joined, then each one alone; none
    without lines."""
    if not symptoms:
        return []
    return [SYMPTOM_CHUNK + ' / '.join(symptoms)] + [SYMPTOM_CHUNK + line for line in symptoms]


def _label(key: str, raw: str) -> str:
    """Document identity prefixed to every chunk: `title:`, else the first `# ` heading, else
    the file name; plus the folder, since one topic can sit in several folders and which one
    is canonical matters. Aliases ride along: frontmatter is not embedded, so without them a
    note was never found by its short or older name."""
    title = str((_meta(raw) or {}).get('title') or '') if is_task(key) else ''
    for line in ([] if title else raw.splitlines()[:20]):
        if line.startswith('title:'):
            title = line.split(':', 1)[1].strip().strip('"').strip("'")
            break
        if line.startswith('# '):
            title = line[2:].strip()
            break
    if not title:
        title = Path(key).stem.replace('-', ' ')
    folder = Path(key).parent.as_posix()
    label = title if folder == '.' else f'{folder} — {title}'
    aliases = _aliases(raw)
    return f"{label} ({', '.join(aliases)})" if aliases else label


def _split(text: str) -> tuple[list[str], bool]:
    """Chunks and whether they were CUT. The flag is returned so the caller cannot lose it."""
    out, index = [], 0
    step = CHUNK - OVERLAP
    while index < len(text):
        out.append(text[index:index + CHUNK])
        index += step
    if len(out) > MAX_CHUNKS:
        return out[:MAX_CHUNKS], True
    return (out or [text]), False


def _historical(raw: str) -> bool:
    """Frontmatter `status: historical` in the first 20 lines: the note describes something
    retired, and a hit on it must not read as how things work today."""
    return any(line.strip() in HISTORICAL for line in raw.splitlines()[:20])


def _verified_text(vault: Path, key: str, digest: str | None) -> str | None:
    """Recheck one discovered document without walking the vault again. Its key fixes its
    folder scope, and its bytes must still be the ones we scored."""
    if linked_path(vault, key):
        return None
    try:
        path = vault / key
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        data = path.read_bytes()
        if digest is not None and digest != hashlib.sha256(data).hexdigest():
            return None
        raw = data.decode('utf-8-sig').replace('\r\n', '\n').replace('\r', '\n')
    except (OSError, UnicodeError):
        return None
    meta = _meta(raw) or {}
    if meta.get('generated') is True or (is_task(key) and _closed(meta)):
        return None
    return raw


def _summary(vault: Path, key: str, record: dict | None = None, text: str = '') -> str | None:
    """First paragraph of the note, as the preview a reader needs to judge a hit. A leading
    `> History` line (the note recalling a retired mechanism) is not the summary."""
    raw = _verified_text(vault, key, record['hash'] if record is not None else None)
    if raw is None:
        return None
    lines = _body(key, raw).splitlines()
    start = 0
    while start < len(lines) and (not lines[start].strip()
                                  or lines[start].lstrip().startswith(('#', *HISTORY_LINE))):
        start += 1
    paragraph = []
    for line in lines[start:]:
        if not line.strip() or line.lstrip().startswith('#'):
            break
        paragraph.append(line.strip())
    summary = re.sub(r'\s+', ' ', ' '.join(paragraph)).strip()[:400]
    if summary and _historical(raw):
        return f'(historical) {summary}'
    return summary or (_content_preview(record, text) if record is not None else None)


# ---------------------------------------------------------------------------------------------
# Engines

def terms(text: str) -> list[str]:
    """Folded words plus five-letter stems (`sleep*`). Folding drops accents and maps the
    dotless ı to i, so "kayit" finds "kayıt" and "cafe" finds "café"."""
    folded = unicodedata.normalize('NFKD', text.casefold().replace('ı', 'i'))
    folded = ''.join(char for char in folded if not unicodedata.combining(char))
    out = []
    for word in re.findall(r'\w+', folded):
        if len(word) < 2:
            continue
        out.append(word)
        if len(word) >= PREFIX:
            out.append(word[:PREFIX] + '*')
    return out


def _http(path: str, payload: dict | None = None, timeout: float = 120.0) -> dict:
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(OLLAMA_URL + path, data=data,
                                     headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode('utf-8'))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RecallError(f'Ollama at {OLLAMA_URL} did not answer {path}: {exc}') from None


def ollama_ready(timeout: float = 0.5) -> bool:
    """Ollama answers and has the embedder pulled."""
    try:
        models = _http('/api/tags', timeout=timeout).get('models') or []
    except RecallError:
        return False
    names = {str(model.get('name') or model.get('model') or '') for model in models if isinstance(model, dict)}
    wanted = {EMBEDDER} if ':' in EMBEDDER else {EMBEDDER, f'{EMBEDDER}:latest'}
    return bool(names & wanted)


def _embed(texts: list[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for start in range(0, len(texts), EMBED_BATCH):
        batch = texts[start:start + EMBED_BATCH]
        answer = _http('/api/embed', {'model': EMBEDDER, 'input': batch, 'keep_alive': KEEP_ALIVE})
        got = answer.get('embeddings')
        if not isinstance(got, list) or len(got) != len(batch):
            raise RecallError(f'Ollama returned no embeddings for {EMBEDDER}: {str(answer)[:200]}')
        vectors.extend(got)
    return vectors


def _chunks(engine: str, label: str, pieces: list[str]) -> list[dict]:
    texts = [f'{label}\n\n{piece}' for piece in pieces]
    if engine == 'ollama':
        return [{'text': piece[:PREVIEW_CHARS], 'v': [round(x, 6) for x in vector]}
                for piece, vector in zip(pieces, _embed(texts))]
    out = []
    for piece, text in zip(pieces, texts):
        words = terms(text)
        out.append({'text': piece[:PREVIEW_CHARS], 'tf': dict(Counter(words)), 'len': len(words)})
    return out


def _bm25(query: str, stored: dict) -> list[tuple[float, str, str]]:
    """(best chunk score, key, chunk preview), one row per document."""
    wanted = set(terms(query))
    chunks = [(key, chunk) for key, record in stored.items() for chunk in record.get('chunks') or []]
    if not wanted or not chunks:
        return []
    count = len(chunks)
    average = sum(chunk['len'] for _, chunk in chunks) / count or 1.0
    frequency = Counter(term for _, chunk in chunks for term in wanted if term in chunk['tf'])
    idf = {term: math.log(1 + (count - n + 0.5) / (n + 0.5)) for term, n in frequency.items()}
    best: dict[str, tuple[float, str]] = {}
    for key, chunk in chunks:
        tf = chunk['tf']
        norm = BM25_K1 * (1 - BM25_B + BM25_B * chunk['len'] / average)
        score = sum(weight * tf[term] * (BM25_K1 + 1) / (tf[term] + norm)
                    for term, weight in idf.items() if term in tf)
        if score > 0 and score > best.get(key, (0.0, ''))[0]:
            best[key] = (score, chunk['text'])
    return [(score, key, text) for key, (score, text) in best.items()]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _semantic(query: str, stored: dict) -> list[tuple[float, str, str]]:
    vector = _embed([query])[0]
    scored = []
    for key, record in stored.items():
        pieces = record.get('chunks') or []
        if pieces:
            score, text = max(((_cosine(vector, p['v']), p['text']) for p in pieces), key=lambda row: row[0])
            scored.append((score, key, text))
    return scored


# ---------------------------------------------------------------------------------------------
# Index

def _load_index(engine: str) -> dict:
    try:
        index = json.loads(_index_path(engine).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        index = {}
    if not isinstance(index, dict) or index.get('engine') != _engine_id(engine) \
            or not isinstance(index.get('docs'), dict):
        return {'engine': _engine_id(engine), 'docs': {}}
    return index


def _save_index(engine: str, index: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = _index_path(engine)
    # One temporary file per process: a hook and a manual query refreshing at once once
    # collided on a shared .tmp and one died with WinError 2.
    temporary = path.with_suffix(f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(index, ensure_ascii=False), encoding='utf-8')
    os.replace(temporary, path)


def _rechunk_due(key: str, record: dict, data: bytes) -> bool:
    """Older chunks may lack individual symptom lines or a Windows task's searchable metadata."""
    # Earlier Windows builds indexed Tasks/ as plain notes, omitting the title and next step.
    plain_task = is_task(key) and key.partition('/')[0] != 'tasks' and 'task_hash' not in record
    if not plain_task and record.get('scheme') == SCHEME:
        return False
    try:
        raw = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return False
    if plain_task and _body(key, raw) and (_meta(raw) or {}).get('generated') is not True:
        return True
    return record.get('scheme') != SCHEME and bool(symptom_lines(raw))


def _task_hash(key: str, raw: str) -> str:
    """Cover all searchable text, including everything past a chunk's cached preview."""
    content = [_label(key, raw), _body(key, raw), symptom_lines(raw)]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False).encode('utf-8')).hexdigest()


def _needs_task_hash(key: str, record: dict) -> bool:
    return is_task(key) and bool(record.get('chunks')) and 'task_hash' not in record


def _same_task_content(key: str, record: dict, data: bytes) -> bool:
    """An open task's status or due date can change without changing its searchable text."""
    try:
        raw = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        return False
    meta = _meta(raw)
    if not meta or meta.get('generated') is True or _closed(meta):
        return False
    if 'task_hash' in record:
        return record['task_hash'] == _task_hash(key, raw)
    # Older indexes can only prove identity when every piece fits in full.
    pieces = [_body(key, raw)] + symptom_pieces(symptom_lines(raw))
    return (all(len(piece) < PREVIEW_CHARS for piece in pieces)
            and record.get('label') == _label(key, raw)
            and [chunk['text'] for chunk in record.get('chunks', [])] == pieces)


def _checked_records(stored: dict, docs: dict[str, Path]) -> tuple[dict, int, int]:
    """Check scope and content in the same pass that counts stale records. An older chunk
    layout is still usable while a refresh runs, as long as the file itself is unchanged."""
    eligible = {}
    changed = 0
    for key, path in docs.items():
        # Keys use vault-relative POSIX paths. Recheck from their root in case a directory
        # was swapped after discovery, without resolving the path through the new link.
        if linked_path(path.parents[key.count('/')], key):
            changed += key in stored
            continue
        try:
            data = path.read_bytes()
        except OSError:
            changed += key in stored
            continue
        record = stored.get(key)
        digest = hashlib.sha256(data).hexdigest()
        if record and record.get('hash') == digest:
            eligible[key] = record
            changed += _rechunk_due(key, record, data) or _needs_task_hash(key, record)
        else:
            changed += 1
            if record and is_task(key) and _same_task_content(key, record, data):
                eligible[key] = {**record, 'hash': digest}
    removed = sum(1 for key in stored if key not in docs)
    return eligible, changed, removed


def staleness(stored: dict, docs: dict[str, Path]) -> tuple[int, int]:
    """(changed, new or due a re-chunk; removed) documents."""
    _, changed, removed = _checked_records(stored, docs)
    return changed, removed


def build(engine: str, full: bool = False, log=lambda line: None) -> dict:
    """Incremental build keyed by content hash, not mtime: a checkout, a sync or an editor save
    moves mtime without a change and would re-embed the whole vault for nothing. `log` gets a
    progress line every 20 notes (a first embedding run can take minutes)."""
    vault = _vault()
    index = {'engine': _engine_id(engine), 'docs': {}} if full else _load_index(engine)
    stored = index['docs']
    docs = documents(vault)
    for key in list(stored):
        if key not in docs:
            del stored[key]
    started = time.monotonic()
    changed = written = rechunked = 0
    truncated: list[str] = []
    unreadable: list[str] = []
    try:
        for order, (key, path) in enumerate(docs.items(), start=1):
            # Embedding earlier notes can take minutes after documents() ran.
            if linked_path(vault, key):
                stored.pop(key, None)
                continue
            try:
                data = path.read_bytes()
            except OSError:
                stored.pop(key, None)
                unreadable.append(key)
                continue
            # Hash the RAW bytes, as staleness() does. Hashing decoded text here would never match
            # for a CRLF or BOM file: it would count as changed and be re-indexed on every run.
            digest = hashlib.sha256(data).hexdigest()
            record = stored.get(key)
            unchanged = bool(record) and record.get('hash') == digest
            if unchanged and not _rechunk_due(key, record, data):
                # Its chunks are SCHEME's: an earlier release's record of a note without symptom
                # lines is only marked, never re-embedded.
                record['scheme'] = SCHEME
                if _needs_task_hash(key, record):
                    record['task_hash'] = _task_hash(key, data.decode('utf-8-sig'))
                continue
            # New, changed, or unchanged but written before SCHEME with symptom lines (re-chunked).
            # Until this run saves, queries can still use the old chunks of unchanged files.
            try:
                raw = data.decode('utf-8-sig')
            except UnicodeDecodeError:
                # No silent skip: the hash is kept (so the file stops counting as stale) and the
                # run says its content is not searchable.
                stored[key] = {'hash': digest, 'label': key, 'chunks': [], 'scheme': SCHEME}
                unreadable.append(key)
                continue
            meta = _meta(raw) or {}
            if is_task(key) and _closed(meta):
                stored.pop(key, None)
                continue
            body = _body(key, raw)
            if not body or meta.get('generated') is True:
                stored[key] = {'hash': digest, 'label': key, 'chunks': [], 'scheme': SCHEME}
                continue
            pieces, clipped = _split(body)
            if clipped:
                truncated.append(key)
            # Notes are titled after the fix, while the question comes with the symptom ("why does
            # the grain not show on the other screen" vs "CSS variable url() resolves against the
            # stylesheet"); in the original's blind sets most misses were that. The `symptoms:`
            # line, in the user's own words for the moment the note is needed, gets chunks of its
            # own: they do not dilute the content chunks, and a note scores by its best chunk anyway.
            # Measured in the original: the prompt hook showed the target 26 -> 29 of 30 on the
            # first prompt, 24 -> 28 later, hit@1 20 -> 24, noise unchanged. Joined in one chunk,
            # unrelated lines averaged out in one vector, and a note could miss even when asked
            # with its own line; so each line is a chunk too (the original measured each line
            # alone, without the joined chunk, as worse on its hard set). Measured on a 30-note
            # fixture with bge-m3: reworded symptom lines hit@1 19 -> 21 of 26, the hook's later
            # prompt showed the target 19 -> 22, and 3 more other notes crossed its 0.52 bar
            # (7 -> 10); bm25 hit@1 8 -> 9, hook unchanged. On a 1883-note vault the hook's slots
            # are full, so a newly matching note takes another's place: target 17 -> 19 of 34,
            # other notes above the bar 235 -> 234. The extra rows show only while a vault is small.
            pieces = pieces + symptom_pieces(symptom_lines(raw))
            label = _label(key, raw)
            # Every chunk carries the document identity ("contextual chunking"): a chunk from
            # the middle of a long note does not say what it belongs to, and without the prefix
            # it matched queries on surface words. The preview stays the raw text.
            stored[key] = {'hash': digest, 'label': label, 'chunks': _chunks(engine, label, pieces),
                           'scheme': SCHEME}
            if is_task(key):
                stored[key]['task_hash'] = _task_hash(key, raw)
            changed += 1
            rechunked += unchanged
            written += len(pieces)
            if changed % 20 == 0:
                log(f'  [{order}/{len(docs)}] {changed} notes, {written} chunks')
    finally:
        _save_index(engine, index)
    return {'engine': engine, 'docs': len(stored), 'changed': changed, 'rechunked': rechunked,
            'chunks': written, 'seconds': round(time.monotonic() - started, 1), 'truncated': truncated,
            'unreadable': unreadable}


def build_report(summary: dict) -> list[str]:
    rechunked = (f" ({summary['rechunked']} unchanged, re-chunked for their symptom lines)"
                 if summary.get('rechunked') else '')
    lines = [f"index ({summary['engine']}): {summary['docs']} notes | {summary['changed']} changed{rechunked}, "
             f"{summary['chunks']} chunks this run | {summary['seconds']} s"]
    if summary['truncated']:
        lines.append(f"WARNING: {len(summary['truncated'])} notes CUT at {MAX_CHUNKS} chunks, their end is "
                     f"not searchable: {', '.join(summary['truncated'][:5])}")
    if summary['unreadable']:
        lines.append(f"WARNING: {len(summary['unreadable'])} files are not UTF-8, their content is NOT "
                     f"searchable: {', '.join(summary['unreadable'][:5])}")
    return lines


# ---------------------------------------------------------------------------------------------
# Search

def forced_engine() -> str | None:
    value = os.environ.get(ENGINE_ENV, '').strip().lower()
    if value in ('', 'auto'):
        return None
    if value not in ENGINES:
        raise RecallError(f'{ENGINE_ENV} must be bm25 or ollama, not {value!r}')
    return value


def choose_engine() -> tuple[str, str]:
    """(engine, why)."""
    forced = forced_engine()
    if forced:
        return forced, f'forced by {ENGINE_ENV}'
    if ollama_ready():
        return 'ollama', f'Ollama answers with {EMBEDDER}'
    return 'bm25', f'Ollama with {EMBEDDER} not reachable at {OLLAMA_URL}'


class _Hit(dict):
    """Carry the verified hash through prompt formatting without adding it to the JSON."""

    def __init__(self, score: float, key: str, preview: str, digest: str):
        super().__init__(score=round(score, 4), path=key, preview=preview)
        self.digest = digest


def current_hit(vault: Path, hit: dict) -> bool:
    if not isinstance(hit, _Hit):  # caller-supplied display rows have no indexed content
        return not linked_path(vault, hit['path'])
    return _verified_text(vault, hit['path'], hit.digest) is not None


def _search_with(engine: str, query: str, k: int, min_score: float | None, refresh: bool,
                 log, bm25_filter=None) -> list[dict]:
    vault = _vault()
    stored = _load_index(engine)['docs']
    eligible, changed, removed = _checked_records(stored, documents(vault))
    if changed or removed or not stored:
        if refresh:
            summary = build(engine, log=log)
            if summary['truncated'] or summary['unreadable']:
                for line in build_report(summary)[1:]:
                    log(line)
            eligible, _, _ = _checked_records(_load_index(engine)['docs'], documents(vault))
        elif not stored:
            raise RecallError('index empty: run `python .brain/scripts/recall.py --update`')
        else:
            log(f'[stale index] {changed} notes changed or new, {removed} removed — these results are OLD. '
                'Refresh: python .brain/scripts/recall.py --update')
    scored = _semantic(query, eligible) if engine == 'ollama' else _bm25(query, eligible)
    floor = MIN_SCORE[engine] if min_score is None else min_score
    scored = [row for row in scored if row[0] > 0 and row[0] >= floor]
    scored.sort(key=lambda row: (-row[0], row[1]))
    remaining = iter(scored)
    candidates = []
    while True:
        while len(candidates) < k:
            try:
                score, key, text = next(remaining)
            except StopIteration:
                break
            preview = _summary(vault, key, eligible[key], text)
            if preview is None:
                del eligible[key]
                continue
            candidates.append(_Hit(score, key, preview, eligible[key]['hash']))
        results = candidates
        if engine == 'bm25' and bm25_filter is not None:
            results = bm25_filter(query, candidates, eligible)
        # Later previews and filtering take time. Check even candidates the filter dropped:
        # their words may have affected strict BM25. Refill from the existing ranking.
        revoked = {hit['path'] for hit in candidates if not current_hit(vault, hit)}
        if not revoked:
            return results
        for key in revoked:
            del eligible[key]
        candidates = [hit for hit in candidates if hit['path'] not in revoked]


def _content_preview(record: dict, text: str) -> str:
    """Preview of a note without a first paragraph: the best chunk's text, unless that is a
    symptom chunk (the line a note was found by is not what it says); then the note's first
    content chunk, which comes before its symptom chunks in every SCHEME, else its label."""
    if not text.startswith(SYMPTOM_CHUNK):
        return text
    return next((chunk['text'] for chunk in record.get('chunks') or []
                 if not chunk['text'].startswith(SYMPTOM_CHUNK)), record.get('label') or '')


def search(query: str, k: int = 5, min_score: float | None = None, refresh: bool = True,
           log=lambda line: None, bm25_filter=None) -> tuple[str, list[dict]]:
    """(engine used, results). An optional BM25 filter receives the query, top candidates and
    the same verified records used for scoring. Raises RecallError; prints nothing itself."""
    engine, why = choose_engine()
    log(f'[recall] engine: {engine} ({why})')
    try:
        return engine, _search_with(engine, query, k, min_score, refresh, log, bm25_filter)
    except RecallError as exc:
        if engine != 'ollama' or forced_engine():
            raise
        log(f'[recall] ollama failed ({exc}); answering with bm25')
        return 'bm25', _search_with('bm25', query, k, min_score, refresh, log, bm25_filter)


def warm() -> int:
    """Session start, in the background: bring the index up to date and, for ollama, load the
    model (a cold load once pushed the first prompt hook past its time limit). The original
    only loaded the model; a new vault has no embedding index yet, and building it inside the
    first query could take minutes."""
    try:
        engine, _ = choose_engine()
        build(engine)
        if engine == 'ollama':
            _embed(['warm'])
    except (RecallError, config.ConfigError, OSError):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    config.force_utf8()
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('query', nargs='?', help='Text to search for.')
    parser.add_argument('--k', type=int, default=5, help='How many results (default 5).')
    parser.add_argument('--json', action='store_true', help='JSON output.')
    parser.add_argument('--min-score', type=float, default=None,
                        help=f'Score floor (default: ollama {MIN_SCORE["ollama"]}, bm25 any match).')
    parser.add_argument('--stale', action='store_true', help='Search without refreshing a stale index.')
    parser.add_argument('--update', action='store_true', help='Refresh the index incrementally.')
    parser.add_argument('--rebuild', action='store_true', help='Rebuild the index from scratch.')
    parser.add_argument('--warm', action='store_true', help='Refresh the index and load the model, quietly.')
    args = parser.parse_args(argv)

    def log(line: str) -> None:
        print(line, file=sys.stderr)

    if args.warm:
        return warm()
    try:
        if args.update or args.rebuild:
            engine, why = choose_engine()
            log(f'[recall] engine: {engine} ({why})')
            for line in build_report(build(engine, full=args.rebuild, log=log)):
                print(line)
            return 0
        if not args.query:
            parser.print_help()
            return 1
        engine, results = search(args.query, args.k, args.min_score, refresh=not args.stale, log=log)
    except (RecallError, config.ConfigError) as exc:
        log(str(exc))
        return 1

    if not results:
        if args.json:
            print('[]')
        floor = MIN_SCORE[engine] if args.min_score is None else args.min_score
        log(f'not found: no result above {floor} ({engine})')
        return 0
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    for row in results:
        print(f"[{row['score']:.3f}] {row['path']}")
        print(f"        {row['preview'].replace(chr(10), ' ')}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
