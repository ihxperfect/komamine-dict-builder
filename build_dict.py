#!/usr/bin/env python3
"""
KomaMine 离线词库预编译脚本 (Tools/build_dict.py)

职责：
1. 定义 KomaMine 只读 SQLite Schema（entries, kanji_forms, kana_forms, furigana_map, kanji_dict）
   及日语精确/前缀 B-Tree 索引（不建 FTS5 虚表）。
2. 执行严格法务清洗（遵循 PLAN.md 红线 4）：
   - JMdict：仅保留英语释义（xml:lang="eng" 或缺省），剔除所有非英语释义。
   - KANJIDIC2：显式剥离 SKIP、四角号码（four_corner）、诸桥（moro）、
     Spahn/Hadamitzky（sh_desc）、拼音（pinyin）、韩语（korean_r/korean_h）、
     越南语（vietnam）、De Roo（deroo）及所有第三方专有字典编号。
   - 严禁混入 Wadoku、JPDB、NINJAL BCCWJ、Innocent Corpus、Kanjium。
3. 构建末尾执行 ANALYZE / PRAGMA optimize / VACUUM，并输出 LZMA (.xz) 压缩包供
   iOS 端 Apple Compression (COMPRESSION_LZMA) 首次启动流式解压。
4. 提供 --generate-test-fixture 模式：无需下载大文件，秒级生成约 50 个高频测试词条的
   微型 test_dict.sqlite（及压缩版 test_dict.sqlite.xz），供 KomaCoreTests 使用。
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import lzma
import os
import re
import shutil
import sqlite3
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "4"

# ==============================================================================
# 词性位掩码定义（必须与 KomaCore/Sources/KomaCore/Models/POSBitmask.swift 1:1 一致）
# ==============================================================================
POS_V1       = 1 << 0   # 一段动词 (ichidan)
POS_V5U      = 1 << 1   # 五段 う
POS_V5K      = 1 << 2   # 五段 く
POS_V5K_S    = 1 << 3   # 五段 行く/ゆく (特殊音便)
POS_V5G      = 1 << 4   # 五段 ぐ
POS_V5S      = 1 << 5   # 五段 す
POS_V5T      = 1 << 6   # 五段 つ
POS_V5N      = 1 << 7   # 五段 ぬ
POS_V5B      = 1 << 8   # 五段 ぶ
POS_V5M      = 1 << 9   # 五段 む
POS_V5R      = 1 << 10  # 五段 る
POS_V5R_I    = 1 << 11  # 五段 る 不规则 (ある / くださる 等)
POS_V5ARU    = 1 << 12  # くださる/いらっしゃる 等 -aru 敬语五段
POS_VK       = 1 << 13  # カ变动词 (来る)
POS_VS       = 1 << 14  # サ变动词 (する / 名词+する)
POS_ADJ_I    = 1 << 15  # い形容词
POS_ADJ_IX   = 1 << 16  # いい/よい 特殊い形容词
POS_ADJ_NA   = 1 << 17  # な形容词
POS_NOUN     = 1 << 18  # 名词
POS_ADV      = 1 << 19  # 副词
POS_EXPR     = 1 << 20  # 惯用表达
POS_PRT      = 1 << 21  # 助词
POS_INT      = 1 << 22  # 感叹词
POS_PRON     = 1 << 23  # 代词
POS_CONJ     = 1 << 24  # 接续词
POS_AUX      = 1 << 25  # 助动词
POS_V1_S     = 1 << 26  # くれる (特殊一段命令形 くれ)

JMDICT_POS_MAP: dict[str, int] = {
    "v1": POS_V1,
    "v1-s": POS_V1 | POS_V1_S,
    "v5u": POS_V5U,
    "v5u-s": POS_V5U,
    "v5k": POS_V5K,
    "v5k-s": POS_V5K_S,
    "v5g": POS_V5G,
    "v5s": POS_V5S,
    "v5t": POS_V5T,
    "v5n": POS_V5N,
    "v5b": POS_V5B,
    "v5m": POS_V5M,
    "v5r": POS_V5R,
    "v5r-i": POS_V5R_I,
    "v5aru": POS_V5ARU,
    "vk": POS_VK,
    "vs": POS_VS,
    "vs-i": POS_VS,
    "vs-s": POS_VS,
    "adj-i": POS_ADJ_I,
    "adj-ix": POS_ADJ_I | POS_ADJ_IX,
    "adj-na": POS_ADJ_NA,
    "n": POS_NOUN,
    "n-adv": POS_NOUN | POS_ADV,
    "n-t": POS_NOUN,
    "adv": POS_ADV,
    "adv-to": POS_ADV,
    "exp": POS_EXPR,
    "prt": POS_PRT,
    "int": POS_INT,
    "pn": POS_PRON,
    "conj": POS_CONJ,
    "aux": POS_AUX,
    "aux-v": POS_AUX,
}

# KANJIDIC2 法务清洗白名单/黑名单（红线 4）
FORBIDDEN_KANJI_READING_TYPES = frozenset({
    "pinyin",
    "korean_r",
    "korean_h",
    "vietnam",
})
FORBIDDEN_KANJI_QUERY_CODES = frozenset({
    "skip",
    "sh_desc",
    "four_corner",
    "deroo",
    "misclass",
})

SCHEMA_SQL = """
PRAGMA page_size = 4096;
PRAGMA journal_mode = OFF;
PRAGMA synchronous = OFF;
PRAGMA temp_store = MEMORY;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS entries (
    id              INTEGER PRIMARY KEY NOT NULL,
    primary_kanji   TEXT,
    primary_kana    TEXT NOT NULL,
    pos_mask        INTEGER NOT NULL DEFAULT 0,
    pos_tags_json   TEXT NOT NULL DEFAULT '[]',
    glosses_json    TEXT NOT NULL DEFAULT '[]',
    glosses_zh_json TEXT NOT NULL DEFAULT '[]',
    pitch_json      TEXT NOT NULL DEFAULT '[]',
    freq_rank       INTEGER NOT NULL DEFAULT 999999,
    jlpt            INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS kanji_forms (
    form        TEXT NOT NULL,
    entry_id    INTEGER NOT NULL,
    is_common   INTEGER NOT NULL DEFAULT 0,
    priority    INTEGER NOT NULL DEFAULT 100,
    FOREIGN KEY (entry_id) REFERENCES entries(id)
);

CREATE TABLE IF NOT EXISTS kana_forms (
    form             TEXT NOT NULL,
    entry_id         INTEGER NOT NULL,
    is_common        INTEGER NOT NULL DEFAULT 0,
    priority         INTEGER NOT NULL DEFAULT 100,
    applies_to_kanji TEXT
);

CREATE TABLE IF NOT EXISTS furigana_map (
    kanji_form    TEXT NOT NULL,
    kana_form     TEXT NOT NULL,
    segments_json TEXT NOT NULL,
    PRIMARY KEY (kanji_form, kana_form)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS kanji_dict (
    literal       TEXT PRIMARY KEY NOT NULL,
    meanings_json TEXT NOT NULL DEFAULT '[]',
    onyomi_json   TEXT NOT NULL DEFAULT '[]',
    kunyomi_json  TEXT NOT NULL DEFAULT '[]',
    stroke_count  INTEGER NOT NULL DEFAULT 0,
    grade         INTEGER NOT NULL DEFAULT 0,
    jlpt          INTEGER NOT NULL DEFAULT 0,
    freq          INTEGER NOT NULL DEFAULT 999999
) WITHOUT ROWID;

-- 仅建日语 Kanji/Kana B-Tree 精确与前缀索引，严禁创建 FTS5 虚表
CREATE INDEX IF NOT EXISTS idx_kanji_forms_form ON kanji_forms(form COLLATE BINARY);
CREATE INDEX IF NOT EXISTS idx_kanji_forms_entry ON kanji_forms(entry_id);
CREATE INDEX IF NOT EXISTS idx_kana_forms_form ON kana_forms(form COLLATE BINARY);
CREATE INDEX IF NOT EXISTS idx_kana_forms_entry ON kana_forms(entry_id);
CREATE INDEX IF NOT EXISTS idx_entries_freq ON entries(freq_rank);
"""


def init_db(db_path: Path) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL)
    return conn


def finalize_db(
    conn: sqlite3.Connection,
    db_path: Path,
    compress_xz: bool = True,
    enforce_quality_gate: bool = False,
) -> Path | None:
    if enforce_quality_gate:
        pitch_count = conn.execute(
            "SELECT count(*) FROM entries WHERE pitch_json != '[]'"
        ).fetchone()[0]
        jlpt_count = conn.execute(
            "SELECT count(*) FROM entries WHERE jlpt > 0"
        ).fetchone()[0]
        if pitch_count <= 0 or jlpt_count <= 0:
            conn.close()
            raise RuntimeError(
                f"构建门禁失败：生产词库缺少必要标注（pitch_count={pitch_count}, jlpt_count={jlpt_count}）。"
                "请传入合规的 --pitch（UniDic BSD / Wiktionary）与 --jlpt（Waller CC BY）数据源，"
                "或显式使用 --allow-incomplete 跳过门禁。"
            )

    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('license', 'EDRDG CC BY-SA 4.0 / UniDic BSD / Jiten CC BY-SA 4.0 / Waller CC BY')")
    conn.commit()
    conn.execute("ANALYZE;")
    conn.execute("PRAGMA optimize;")
    conn.execute("VACUUM;")
    conn.close()

    if not compress_xz:
        return None

    xz_path = db_path.with_suffix(db_path.suffix + ".xz")
    raw_bytes = db_path.read_bytes()
    compressed = lzma.compress(raw_bytes, format=lzma.FORMAT_XZ, preset=6)
    xz_path.write_bytes(compressed)
    return xz_path


# ==============================================================================
# 合规辅助数据源解析：Jiten.moe 词频 / Waller JLPT / UniDic BSD & Wiktionary 音调
# ==============================================================================

def kata_to_hira(text: str) -> str:
    """将全角片假名归一化为平假名，便于统一比对读音。"""
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0x30A1 <= code <= 0x30F6:
            out.append(chr(code - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def parse_pitch_numbers(raw: str) -> list[int]:
    """解析逗号/分号/斜杠分隔的音调核编号（如 '0,2' -> [0, 2]），保持原顺序去重。"""
    result: list[int] = []
    if not raw:
        return result
    cleaned = raw.strip()
    if not cleaned or cleaned in ("*", "-", "[]"):
        return result
    for token in re.split(r"[,;/|\s]+", cleaned):
        tok = token.strip().strip("[]()")
        if tok.isdigit():
            val = int(tok)
            if 0 <= val <= 20 and val not in result:
                result.append(val)
    return result


def load_freq_sources(paths: list[Path]) -> tuple[dict[tuple[str, str], int], dict[str, int]]:
    """
    解析 Jiten.moe 词频数据源（CC BY-SA 4.0）：
    支持 CSV（Word,Form,Rank）及 Yomitan ZIP（term_meta_bank_*.json）。
    返回 (pair_map[(word, hira_reading) -> rank], word_map[word -> best_rank])。
    """
    pair_map: dict[tuple[str, str], int] = {}
    word_map: dict[str, int] = {}

    def record(word: str, reading: str, rank: int) -> None:
        w = word.strip()
        r = kata_to_hira(reading.strip())
        if not w or rank <= 0:
            return
        if r:
            key = (w, r)
            if key not in pair_map or rank < pair_map[key]:
                pair_map[key] = rank
        if w not in word_map or rank < word_map[w]:
            word_map[w] = rank

    for path in paths:
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as zf:
                for name in zf.namelist():
                    lower = name.lower()
                    if lower.endswith(".json") and "term_meta_bank" in lower:
                        data = json.loads(zf.read(name).decode("utf-8-sig"))
                        for item in data:
                            if not isinstance(item, list) or len(item) < 3 or item[1] != "freq":
                                continue
                            word = str(item[0])
                            meta = item[2]
                            reading = ""
                            rank = 0
                            if isinstance(meta, int):
                                rank = meta
                            elif isinstance(meta, dict):
                                reading = str(meta.get("reading") or "")
                                freq_val = meta.get("frequency")
                                if isinstance(freq_val, int):
                                    rank = freq_val
                                elif isinstance(freq_val, dict):
                                    rank = int(freq_val.get("value") or 0)
                                elif isinstance(meta.get("value"), int):
                                    rank = int(meta["value"])
                            record(word, reading, rank)
                    elif lower.endswith((".csv", ".tsv")):
                        delim = "\t" if lower.endswith(".tsv") else ","
                        text = zf.read(name).decode("utf-8-sig", errors="replace")
                        _parse_freq_csv(io.StringIO(text), delim, record)
        else:
            delim = "\t" if path.suffix.lower() == ".tsv" else ","
            with path.open("r", encoding="utf-8-sig", errors="replace") as f:
                _parse_freq_csv(f, delim, record)

    return pair_map, word_map


def _parse_freq_csv(handle: io.TextIOBase, delimiter: str, record_fn: Any) -> None:
    reader = csv.DictReader(handle, delimiter=delimiter)
    if not reader.fieldnames:
        return
    fields = {name.strip().lower(): name for name in reader.fieldnames if name}
    word_col = fields.get("word") or fields.get("term") or fields.get("expression") or fields.get("kanji")
    form_col = fields.get("form") or fields.get("reading") or fields.get("kana")
    rank_col = fields.get("rank") or fields.get("frequency") or fields.get("freq")
    if not word_col or not rank_col:
        return
    for row in reader:
        raw_rank = (row.get(rank_col) or "").strip()
        if not raw_rank.isdigit():
            continue
        word = (row.get(word_col) or "").strip()
        reading = (row.get(form_col) or "").strip() if form_col else ""
        record_fn(word, reading, int(raw_rank))


def load_jlpt_sources(paths: list[Path]) -> tuple[dict[tuple[str, str], int], dict[str, int]]:
    """
    解析 Jonathan Waller JLPT 词表（CC BY）：
    支持单文件 CSV/TSV/JSON（如 JLPT_vocab_ALL.csv）、目录或 ZIP 归档（含 JLPT_vocab_ALL.csv 或 n1..n5 CSV）。
    返回 (pair_map[(word, hira_reading) -> level], kana_only_map[hira_reading -> level])，
    同词跨级时取最高数字（N5=5 > N4=4 > ... > N1=1）。
    """
    pair_map: dict[tuple[str, str], int] = {}
    kana_only_map: dict[str, int] = {}

    def record(kanji: str, reading: str, level: int) -> None:
        if not (1 <= level <= 5):
            return
        k = kanji.strip()
        r = reading.strip()
        r_hira = kata_to_hira(r)
        if k and r_hira:
            key = (k, r_hira)
            pair_map[key] = max(pair_map.get(key, 0), level)
            if kata_to_hira(k) == r_hira:
                kana_only_map[r_hira] = max(kana_only_map.get(r_hira, 0), level)
        elif r_hira:
            kana_only_map[r_hira] = max(kana_only_map.get(r_hira, 0), level)
        elif k:
            pair_map[(k, kata_to_hira(k))] = max(pair_map.get((k, kata_to_hira(k)), 0), level)

    def parse_level(raw: str | int | None, fallback_filename: str = "") -> int:
        if isinstance(raw, int):
            return raw
        s = str(raw or "").strip().upper().lstrip("N")
        if s.isdigit():
            return int(s)
        m = re.search(r"\bN?([1-5])\b", fallback_filename.upper())
        return int(m.group(1)) if m else 0

    def parse_csv_stream(stream: io.TextIOBase, delimiter: str, source_name: str) -> None:
        reader = csv.DictReader(stream, delimiter=delimiter)
        if not reader.fieldnames:
            return
        fields = {name.strip().lower(): name for name in reader.fieldnames if name}
        k_col = fields.get("kanji") or fields.get("expression") or fields.get("word") or fields.get("vocab")
        r_col = fields.get("reading") or fields.get("kana") or fields.get("furigana")
        l_col = fields.get("level") or fields.get("jlpt")
        for row in reader:
            k = (row.get(k_col) or "").strip() if k_col else ""
            r = (row.get(r_col) or "").strip() if r_col else ""
            lvl = parse_level(row.get(l_col) if l_col else None, source_name)
            record(k, r, lvl)

    def process_file(file_path: Path) -> None:
        lower = file_path.name.lower()
        if lower.endswith(".zip"):
            with zipfile.ZipFile(file_path) as zf:
                names = zf.namelist()
                # 优先读取聚合 vocab CSV（忽略 kanji 列表避免干扰词条匹配）
                all_vocab = [n for n in names if n.lower().endswith("jlpt_vocab_all.csv")]
                targets = all_vocab or [
                    n for n in names
                    if "vocab" in n.lower() and n.lower().endswith((".csv", ".tsv"))
                ]
                for target in targets:
                    delim = "\t" if target.lower().endswith(".tsv") else ","
                    text = zf.read(target).decode("utf-8-sig", errors="replace")
                    parse_csv_stream(io.StringIO(text), delim, Path(target).name)
        elif lower.endswith(".json"):
            data = json.loads(file_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        k = str(item.get("kanji") or item.get("expression") or item.get("word") or "")
                        r = str(item.get("reading") or item.get("kana") or "")
                        lvl = parse_level(item.get("level") or item.get("jlpt"), file_path.name)
                        record(k, r, lvl)
        elif lower.endswith((".csv", ".tsv")):
            delim = "\t" if lower.endswith(".tsv") else ","
            with file_path.open("r", encoding="utf-8-sig", errors="replace") as f:
                parse_csv_stream(f, delim, file_path.name)

    for p in paths:
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in (".csv", ".tsv", ".json"):
                    process_file(child)
        else:
            process_file(p)

    return pair_map, kana_only_map


def load_pitch_sources(paths: list[Path]) -> tuple[dict[tuple[str, str], list[int]], dict[str, list[int]]]:
    """
    解析合规高低音调数据源：
    - NINJAL UniDic 2.1.2+ kana-accent `lex.csv`（或含 `lex.csv` 的 ZIP，BSD 许可）
    - 日文 Wiktionary 等标准 TSV/CSV/JSON 补缺表（CC BY-SA 4.0）
    返回 (pair_map[(orth, hira_reading) -> [nuclei]], kana_map[hira_reading -> [nuclei]])。
    """
    pair_map: dict[tuple[str, str], list[int]] = {}
    kana_map: dict[str, list[int]] = {}

    def merge_pitches(dst: dict[Any, list[int]], key: Any, pitches: list[int]) -> None:
        if not pitches:
            return
        existing = dst.get(key)
        if not existing:
            dst[key] = list(pitches)
        else:
            for p in pitches:
                if p not in existing:
                    existing.append(p)

    def parse_unidic_lex(stream: io.TextIOBase) -> None:
        reader = csv.reader(stream)
        for row in reader:
            # UniDic kana-accent lex.csv: 4 core MeCab fields + 26 features = 30 columns
            # row[0]=surface, row[4]=pos1, row[9]=cForm, row[11]=lemma, row[14]=orthBase,
            # row[21]=kana, row[22]=kanaBase, row[27]=aType
            if len(row) < 28:
                continue
            cform = row[9].strip()
            orth_base = row[14].strip()
            surface = row[0].strip()
            # 仅提取词典终止形 / 无活用词（跳过活用中间形以免引入变调干扰）
            if cform not in ("*", "終止形-一般") and surface != orth_base:
                continue
            a_type = row[27].strip()
            pitches = parse_pitch_numbers(a_type)
            if not pitches:
                continue

            kana_base = row[22].strip() or row[21].strip()
            if not kana_base or kana_base == "*":
                continue
            hira = kata_to_hira(kana_base)
            if not hira:
                continue

            if orth_base and orth_base != "*":
                merge_pitches(pair_map, (orth_base, hira), pitches)
                if kata_to_hira(orth_base) == hira:
                    merge_pitches(kana_map, hira, pitches)
            if surface and surface != orth_base and surface != "*":
                merge_pitches(pair_map, (surface, hira), pitches)

    def parse_generic_pitch_table(stream: io.TextIOBase, delimiter: str) -> None:
        reader = csv.reader(stream, delimiter=delimiter)
        first = next(reader, None)
        if not first:
            return
        lower_header = [c.strip().lower() for c in first]
        has_header = any(h in ("kanji", "word", "orth", "reading", "kana", "pitch", "accent", "atype") for h in lower_header)

        def handle_row(cols: list[str], k_idx: int, r_idx: int, p_idx: int) -> None:
            if max(k_idx, r_idx, p_idx) >= len(cols):
                return
            k = cols[k_idx].strip()
            r = kata_to_hira(cols[r_idx].strip())
            pitches = parse_pitch_numbers(cols[p_idx])
            if not pitches or not r:
                return
            if k:
                merge_pitches(pair_map, (k, r), pitches)
            if not k or kata_to_hira(k) == r:
                merge_pitches(kana_map, r, pitches)

        if has_header:
            idx_map = {name: idx for idx, name in enumerate(lower_header)}
            k_idx = next((idx_map[k] for k in ("kanji", "word", "orth", "expression") if k in idx_map), 0)
            r_idx = next((idx_map[k] for k in ("reading", "kana") if k in idx_map), 1)
            p_idx = next((idx_map[k] for k in ("pitch", "accent", "atype", "accents") if k in idx_map), 2)
            for row in reader:
                handle_row(row, k_idx, r_idx, p_idx)
        else:
            # 无表头默认 3 列：kanji, kana, pitch
            handle_row(first, 0, 1, 2)
            for row in reader:
                handle_row(row, 0, 1, 2)

    for path in paths:
        lower = path.name.lower()
        if lower.endswith(".zip"):
            with zipfile.ZipFile(path) as zf:
                lex_members = [n for n in zf.namelist() if n.lower().endswith("lex.csv")]
                if lex_members:
                    for member in lex_members:
                        with zf.open(member) as raw:
                            parse_unidic_lex(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace"))
                else:
                    for member in zf.namelist():
                        ml = member.lower()
                        if ml.endswith((".tsv", ".csv")):
                            delim = "\t" if ml.endswith(".tsv") else ","
                            with zf.open(member) as raw:
                                parse_generic_pitch_table(io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace"), delim)
        elif lower.endswith("lex.csv"):
            with path.open("r", encoding="utf-8-sig", errors="replace") as f:
                parse_unidic_lex(f)
        elif lower.endswith(".json"):
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, list):
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    k = str(item.get("kanji") or item.get("word") or item.get("expression") or "").strip()
                    r = kata_to_hira(str(item.get("reading") or item.get("kana") or "").strip())
                    raw_p = item.get("pitch") if "pitch" in item else item.get("accents")
                    if isinstance(raw_p, list):
                        pitches = [int(x) for x in raw_p if isinstance(x, int) and 0 <= x <= 20]
                    else:
                        pitches = parse_pitch_numbers(str(raw_p or ""))
                    if r and pitches:
                        if k:
                            merge_pitches(pair_map, (k, r), pitches)
                        if not k or kata_to_hira(k) == r:
                            merge_pitches(kana_map, r, pitches)
        elif lower.endswith((".tsv", ".csv")):
            delim = "\t" if lower.endswith(".tsv") else ","
            with path.open("r", encoding="utf-8-sig", errors="replace") as f:
                parse_generic_pitch_table(f, delim)

    return pair_map, kana_map


def lookup_entry_annotations(
    kanji_forms: list[str],
    kana_forms: list[str],
    any_kanji_common: bool,
    any_kana_common: bool,
    default_freq: int,
    freq_pair_map: dict[tuple[str, str], int],
    freq_word_map: dict[str, int],
    jlpt_pair_map: dict[tuple[str, str], int],
    jlpt_kana_map: dict[str, int],
    pitch_pair_map: dict[tuple[str, str], list[int]],
    pitch_kana_map: dict[str, list[int]],
) -> tuple[int, int, list[int]]:
    """
    按 (汉字形, 归一化假名读音) 精确优先策略匹配词频、JLPT 与高低音调：
    - 仅当词条为纯假名词或通常假名书写词（`kanji_forms` 无常用标记但 `kana_forms` 有常用标记，如 呉れる/為る）
      时才允许回落匹配纯假名表，彻底杜绝 飯(いい)/宵(よい)/刷る(する)/暮れる(くれる) 抢占高频同音词排名。
    """
    norm_kanas = [kata_to_hira(k) for k in kana_forms]
    is_kana_preferred = (len(kanji_forms) == 0) or (not any_kanji_common and any_kana_common)

    # 1. 词频：优先精确 (kanji, kana)；仅对纯假名/通常假名词补充匹配 (kana, kana)
    matched_freq: int | None = None
    for kf in kanji_forms:
        for nk in norm_kanas:
            rank = freq_pair_map.get((kf, nk))
            if rank is not None:
                matched_freq = rank if matched_freq is None else min(matched_freq, rank)
    if is_kana_preferred:
        for rf, nk in zip(kana_forms, norm_kanas):
            for key in ((rf, nk), (nk, nk)):
                rank = freq_pair_map.get(key)
                if rank is not None:
                    matched_freq = rank if matched_freq is None else min(matched_freq, rank)
    if matched_freq is None and kanji_forms:
        for kf in kanji_forms:
            rank = freq_word_map.get(kf)
            if rank is not None:
                matched_freq = rank if matched_freq is None else min(matched_freq, rank)
    if matched_freq is None and is_kana_preferred:
        for rf in kana_forms:
            rank = freq_word_map.get(rf)
            if rank is not None:
                matched_freq = rank if matched_freq is None else min(matched_freq, rank)
    best_freq = matched_freq if matched_freq is not None else default_freq

    # 2. JLPT（N5=5 .. N1=1）：优先精确 (kanji, kana)；仅纯假名/通常假名词回落 kana_only_map
    best_jlpt = 0
    for kf in kanji_forms:
        for nk in norm_kanas:
            lvl = jlpt_pair_map.get((kf, nk), 0)
            if lvl > best_jlpt:
                best_jlpt = lvl
    if is_kana_preferred:
        for rf, nk in zip(kana_forms, norm_kanas):
            lvl = max(
                jlpt_pair_map.get((rf, nk), 0),
                jlpt_pair_map.get((nk, nk), 0),
                jlpt_kana_map.get(nk, 0),
            )
            if lvl > best_jlpt:
                best_jlpt = lvl

    # 3. 高低音调：严格按 (词形, 归一化读音) 匹配；仅纯假名/通常假名词回落 kana_map
    matched_pitch: list[int] = []
    for kf in kanji_forms:
        for nk in norm_kanas:
            p = pitch_pair_map.get((kf, nk))
            if p:
                matched_pitch = p
                break
        if matched_pitch:
            break
    if not matched_pitch and is_kana_preferred:
        for rf, nk in zip(kana_forms, norm_kanas):
            p = pitch_pair_map.get((rf, nk)) or pitch_pair_map.get((nk, nk)) or pitch_kana_map.get(nk)
            if p:
                matched_pitch = p
                break

    return best_freq, best_jlpt, matched_pitch


# ==============================================================================
# 全量构建模式：解析合规开源文件（严格执行法务清洗）
# ==============================================================================
ENTITY_RE = re.compile(r'<!ENTITY\s+([A-Za-z0-9_-]+)\s+"([^"]+)"\s*>')


def extract_jmdict_entity_map(jmdict_path: Path) -> dict[str, str]:
    """从 JMdict_e.xml 头部 DTD 提取 `展开后的英文描述 -> 短代码` 反查表（如 'Ichidan verb' -> 'v1'）。"""
    desc_to_code: dict[str, str] = {}
    with jmdict_path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if "<JMdict>" in line:
                break
            m = ENTITY_RE.search(line)
            if m:
                code, desc = m.group(1), m.group(2)
                desc_to_code[desc] = code
    return desc_to_code


def compute_jmdict_freq_rank(priorities: list[str]) -> int:
    """将 JMdict 内置频度标记（nf01..nf48, ichi1, news1, spec1 等）折算为词频排序值。"""
    best = 999999
    for p in priorities:
        if p.startswith("nf") and len(p) == 4 and p[2:].isdigit():
            best = min(best, int(p[2:]) * 500)
        elif p in ("ichi1", "spec1", "news1"):
            best = min(best, 12000)
        elif p in ("ichi2", "spec2", "news2", "gai1"):
            best = min(best, 25000)
        elif p == "gai2":
            best = min(best, 40000)
    return best


def load_jmdict_english_only(
    conn: sqlite3.Connection,
    jmdict_path: Path,
    freq_pair_map: dict[tuple[str, str], int],
    freq_word_map: dict[str, int],
    jlpt_pair_map: dict[tuple[str, str], int],
    jlpt_kana_map: dict[str, int],
    pitch_pair_map: dict[tuple[str, str], list[int]],
    pitch_kana_map: dict[str, list[int]],
) -> int:
    """解析 JMdict_e.xml，严格仅保留英语释义，并按精确词形+读音合并词频、JLPT 与高低音调。"""
    entity_desc_to_code = extract_jmdict_entity_map(jmdict_path)

    count = 0
    # iterparse 节省内存
    context = ET.iterparse(str(jmdict_path), events=("end",))
    for _, elem in context:
        if elem.tag != "entry":
            continue
        ent_seq_text = elem.findtext("ent_seq")
        if not ent_seq_text:
            elem.clear()
            continue
        entry_id = int(ent_seq_text)

        all_pris: list[str] = []
        kanji_list: list[tuple[str, int, int]] = []
        for idx, k_ele in enumerate(elem.findall("k_ele")):
            keb = k_ele.findtext("keb")
            if keb:
                pris = [p.text or "" for p in k_ele.findall("ke_pri")]
                all_pris.extend(pris)
                is_common = 1 if any(p.startswith(("news1", "ichi1", "spec1", "gai1", "nf")) for p in pris) else 0
                kanji_list.append((keb, is_common, idx if is_common else 50 + idx))

        kana_list: list[tuple[str, int, int, str | None]] = []
        for idx, r_ele in enumerate(elem.findall("r_ele")):
            reb = r_ele.findtext("reb")
            if reb:
                pris = [p.text or "" for p in r_ele.findall("re_pri")]
                all_pris.extend(pris)
                is_common = 1 if any(p.startswith(("news1", "ichi1", "spec1", "gai1", "nf")) for p in pris) else 0
                restrs = [r.text for r in r_ele.findall("re_restr") if r.text]
                applies = ",".join(restrs) if restrs else None
                kana_list.append((reb, is_common, idx if is_common else 50 + idx, applies))

        if not kana_list:
            elem.clear()
            continue

        pos_mask = 0
        pos_tags: list[str] = []
        glosses: list[str] = []

        for sense in elem.findall("sense"):
            for pos_el in sense.findall("pos"):
                raw_pos = (pos_el.text or "").strip()
                code = entity_desc_to_code.get(raw_pos, raw_pos)
                if code in JMDICT_POS_MAP:
                    pos_mask |= JMDICT_POS_MAP[code]
                    if code not in pos_tags:
                        pos_tags.append(code)

            # 法务红线 4：严格仅保留英语释义
            for gloss_el in sense.findall("gloss"):
                lang = gloss_el.attrib.get("{http://www.w3.org/XML/1998/namespace}lang", "eng")
                if lang != "eng":
                    continue
                if gloss_el.text:
                    text = gloss_el.text.strip()
                    if text and text not in glosses:
                        glosses.append(text)

        if not glosses:
            elem.clear()
            continue

        primary_kanji = kanji_list[0][0] if kanji_list else None
        primary_kana = kana_list[0][0]
        jmdict_freq = compute_jmdict_freq_rank(all_pris)
        freq_rank, jlpt, pitch = lookup_entry_annotations(
            kanji_forms=[k[0] for k in kanji_list],
            kana_forms=[r[0] for r in kana_list],
            any_kanji_common=any(k[1] == 1 for k in kanji_list),
            any_kana_common=any(r[1] == 1 for r in kana_list),
            default_freq=jmdict_freq,
            freq_pair_map=freq_pair_map,
            freq_word_map=freq_word_map,
            jlpt_pair_map=jlpt_pair_map,
            jlpt_kana_map=jlpt_kana_map,
            pitch_pair_map=pitch_pair_map,
            pitch_kana_map=pitch_kana_map,
        )
        # 全量构建严禁混入测试夹具的中文释义，避免无汉字同音词错配
        glosses_zh: list[str] = []

        conn.execute(
            """
            INSERT OR REPLACE INTO entries
                (id, primary_kanji, primary_kana, pos_mask, pos_tags_json, glosses_json, glosses_zh_json, pitch_json, freq_rank, jlpt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                primary_kanji,
                primary_kana,
                pos_mask,
                json.dumps(pos_tags, ensure_ascii=False),
                json.dumps(glosses[:12], ensure_ascii=False),
                json.dumps(glosses_zh, ensure_ascii=False),
                json.dumps(pitch),
                freq_rank,
                jlpt,
            ),
        )

        for form, is_common, priority in kanji_list:
            conn.execute(
                "INSERT INTO kanji_forms (form, entry_id, is_common, priority) VALUES (?, ?, ?, ?)",
                (form, entry_id, is_common, priority),
            )
        for form, is_common, priority, applies in kana_list:
            conn.execute(
                "INSERT INTO kana_forms (form, entry_id, is_common, priority, applies_to_kanji) VALUES (?, ?, ?, ?, ?)",
                (form, entry_id, is_common, priority, applies),
            )

        count += 1
        elem.clear()
    return count


def load_kanjidic2_sanitized(conn: sqlite3.Connection, kanjidic_path: Path) -> int:
    """
    解析 KANJIDIC2 XML，严格剥离全部第三方专有编码与非合规字段（红线 4）：
    - 忽略 <dic_number>（诸桥大汉和、Halpern、Nelson 等）
    - 忽略 <query_code>（SKIP、四角号码 four_corner、Spahn/Hadamitzky sh_desc、De Roo）
    - 忽略 pinyin / korean_r / korean_h / vietnam 读音
    - 仅保留英语 <meaning>（无 m_lang 或 m_lang="en"）
    """
    count = 0
    context = ET.iterparse(str(kanjidic_path), events=("end",))
    for _, elem in context:
        if elem.tag != "character":
            continue
        literal = elem.findtext("literal")
        if not literal:
            elem.clear()
            continue

        misc = elem.find("misc")
        stroke_count = 0
        grade = 0
        jlpt = 0
        freq = 999999
        if misc is not None:
            sc = misc.findtext("stroke_count")
            if sc and sc.isdigit():
                stroke_count = int(sc)
            gr = misc.findtext("grade")
            if gr and gr.isdigit():
                grade = int(gr)
            jl = misc.findtext("jlpt")
            if jl and jl.isdigit():
                jlpt = int(jl)
            fr = misc.findtext("freq")
            if fr and fr.isdigit():
                freq = int(fr)

        # 显式忽略 dic_number 与 query_code（不读取、不入库）
        meanings: list[str] = []
        onyomi: list[str] = []
        kunyomi: list[str] = []

        rm = elem.find("reading_meaning")
        if rm is not None:
            for rmgroup in rm.findall("rmgroup"):
                for reading in rmgroup.findall("reading"):
                    r_type = reading.attrib.get("r_type", "")
                    if r_type in FORBIDDEN_KANJI_READING_TYPES:
                        continue
                    if r_type == "ja_on" and reading.text:
                        onyomi.append(reading.text)
                    elif r_type == "ja_kun" and reading.text:
                        kunyomi.append(reading.text)
                for meaning in rmgroup.findall("meaning"):
                    m_lang = meaning.attrib.get("m_lang")
                    if m_lang is not None and m_lang != "en":
                        continue
                    if meaning.text:
                        meanings.append(meaning.text.strip())

        conn.execute(
            """
            INSERT OR REPLACE INTO kanji_dict
                (literal, meanings_json, onyomi_json, kunyomi_json, stroke_count, grade, jlpt, freq)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                literal,
                json.dumps(meanings, ensure_ascii=False),
                json.dumps(onyomi, ensure_ascii=False),
                json.dumps(kunyomi, ensure_ascii=False),
                stroke_count,
                grade,
                jlpt,
                freq,
            ),
        )
        count += 1
        elem.clear()
    return count


def load_furigana_json(conn: sqlite3.Connection, furigana_path: Path) -> int:
    """导入 precise-furigana / JmdictFurigana.json。"""
    data = json.loads(furigana_path.read_text(encoding="utf-8-sig"))
    count = 0
    for item in data:
        text = item.get("text")
        reading = item.get("reading")
        furigana = item.get("furigana")
        if not text or not reading or not furigana:
            continue
        segments = [[seg.get("ruby", ""), seg.get("rt", "")] for seg in furigana]
        conn.execute(
            "INSERT OR REPLACE INTO furigana_map (kanji_form, kana_form, segments_json) VALUES (?, ?, ?)",
            (text, reading, json.dumps(segments, ensure_ascii=False)),
        )
        count += 1
    return count


# ==============================================================================
# 微型测试词库生成器 (--generate-test-fixture)：约 52 个高频词条 + 汉字词条
# ==============================================================================
FixtureEntry = tuple[
    int,                      # id
    str | None,               # primary_kanji
    str,                      # primary_kana
    int,                      # pos_mask
    list[str],                # pos_tags
    list[str],                # glosses (English only)
    list[int],                # pitch accent nuclei
    int,                      # freq_rank
    int,                      # jlpt (5=N5 .. 1=N1, 0=none)
    list[list[str]],          # furigana segments: [[surface, reading], ...]
    list[str],                # extra kanji forms
    list[str],                # extra kana forms
]

TEST_FIXTURE_ENTRIES: list[FixtureEntry] = [
    # --- 核心动词（覆盖一段、五段各行、不规则、サ变、カ变）---
    (1001, "食べる", "たべる", POS_V1, ["v1"], ["to eat"], [2], 120, 5, [["食", "た"], ["べる", ""]], [], []),
    (1002, "行く", "いく", POS_V5K_S, ["v5k-s"], ["to go", "to move"], [0], 45, 5, [["行", "い"], ["く", ""]], [], ["ゆく"]),
    (1003, "見る", "みる", POS_V1, ["v1"], ["to see", "to look", "to watch"], [1], 55, 5, [["見", "み"], ["る", ""]], [], []),
    (1004, "来る", "くる", POS_VK, ["vk"], ["to come", "to arrive"], [1], 65, 5, [["来", "く"], ["る", ""]], [], []),
    (1005, "する", "する", POS_VS, ["vs-i"], ["to do", "to carry out"], [0], 10, 5, [["する", ""]], ["為る"], []),
    (1006, "ある", "ある", POS_V5R_I, ["v5r-i"], ["to be", "to exist", "to have"], [1], 15, 5, [["ある", ""]], ["有る", "在る"], []),
    (1007, "くださる", "くださる", POS_V5ARU | POS_V5R_I, ["v5aru"], ["to give (honorific)", "to bestow"], [3], 420, 4, [["くださる", ""]], ["下さる"], []),
    (1008, "くれる", "くれる", POS_V1 | POS_V1_S, ["v1-s"], ["to give (to me/us)"], [0], 210, 5, [["くれる", ""]], ["呉れる"], []),
    (1009, "飲む", "のむ", POS_V5M, ["v5m"], ["to drink", "to swallow"], [1], 310, 5, [["飲", "の"], ["む", ""]], [], []),
    (1010, "書く", "かく", POS_V5K, ["v5k"], ["to write", "to draw"], [1], 240, 5, [["書", "か"], ["く", ""]], [], []),
    (1011, "話す", "はなす", POS_V5S, ["v5s"], ["to talk", "to speak"], [2], 190, 5, [["話", "はな"], ["す", ""]], [], []),
    (1012, "待つ", "まつ", POS_V5T, ["v5t"], ["to wait"], [1], 260, 5, [["待", "ま"], ["つ", ""]], [], []),
    (1013, "死ぬ", "しぬ", POS_V5N, ["v5n"], ["to die"], [0], 540, 5, [["死", "し"], ["ぬ", ""]], [], []),
    (1014, "遊ぶ", "あそぶ", POS_V5B, ["v5b"], ["to play", "to hang out"], [0], 480, 5, [["遊", "あそ"], ["ぶ", ""]], [], []),
    (1015, "買う", "かう", POS_V5U, ["v5u"], ["to buy", "to purchase"], [0], 270, 5, [["買", "か"], ["う", ""]], [], []),
    (1016, "泳ぐ", "およぐ", POS_V5G, ["v5g"], ["to swim"], [2], 890, 5, [["泳", "およ"], ["ぐ", ""]], [], []),
    (1017, "走る", "はしる", POS_V5R, ["v5r"], ["to run"], [2], 410, 5, [["走", "はし"], ["る", ""]], [], []),
    (1018, "読む", "よむ", POS_V5M, ["v5m"], ["to read"], [1], 230, 5, [["読", "よ"], ["む", ""]], [], []),
    (1019, "聞く", "きく", POS_V5K, ["v5k"], ["to hear", "to listen", "to ask"], [0], 175, 5, [["聞", "き"], ["く", ""]], [], []),
    (1020, "言う", "いう", POS_V5U, ["v5u"], ["to say", "to utter"], [0], 25, 5, [["言", "い"], ["う", ""]], [], ["ゆう"]),
    (1021, "思う", "おもう", POS_V5U, ["v5u"], ["to think", "to feel"], [2], 40, 5, [["思", "おも"], ["う", ""]], [], []),
    (1022, "知る", "しる", POS_V5R, ["v5r"], ["to know", "to be aware of"], [0], 130, 5, [["知", "し"], ["る", ""]], [], []),
    (1023, "作る", "つくる", POS_V5R, ["v5r"], ["to make", "to create"], [2], 140, 5, [["作", "つく"], ["る", ""]], [], []),
    (1024, "使う", "つかう", POS_V5U, ["v5u"], ["to use", "to make use of"], [0], 160, 5, [["使", "つか"], ["う", ""]], [], []),
    (1025, "分かる", "わかる", POS_V5R, ["v5r"], ["to understand", "to comprehend"], [2], 95, 5, [["分", "わ"], ["かる", ""]], ["解る"], []),
    (1026, "寝る", "ねる", POS_V1, ["v1"], ["to sleep", "to lie down"], [0], 390, 5, [["寝", "ね"], ["る", ""]], [], []),
    (1027, "起きる", "おきる", POS_V1, ["v1"], ["to get up", "to wake up", "to happen"], [2], 350, 5, [["起", "お"], ["きる", ""]], [], []),
    (1028, "出る", "でる", POS_V1, ["v1"], ["to leave", "to exit", "to appear"], [1], 80, 5, [["出", "で"], ["る", ""]], [], []),
    (1029, "入る", "はいる", POS_V5R, ["v5r"], ["to enter", "to go into"], [1], 110, 5, [["入", "はい"], ["る", ""]], [], []),
    (1030, "始める", "はじめる", POS_V1, ["v1"], ["to start", "to begin"], [0], 290, 4, [["始", "はじ"], ["める", ""]], [], []),
    (1031, "終わる", "おわる", POS_V5R, ["v5r"], ["to end", "to finish"], [0], 300, 5, [["終", "お"], ["わる", ""]], [], []),
    (1032, "勉強", "べんきょう", POS_NOUN | POS_VS, ["n", "vs"], ["study", "learning"], [0], 450, 5, [["勉", "べん"], ["強", "きょう"]], [], []),

    # --- 形容词（含漫画片假名+平假名混合词 スゴい 与不规则 いい）---
    (2001, "スゴい", "すごい", POS_ADJ_I, ["adj-i"], ["amazing", "terrible", "awesome"], [2], 340, 4, [["スゴ", "すご"], ["い", ""]], ["凄い", "すごい"], ["スゴイ"]),
    (2002, "いい", "いい", POS_ADJ_I | POS_ADJ_IX, ["adj-ix"], ["good", "excellent", "fine"], [1], 20, 5, [["いい", ""]], ["良い", "好い"], ["よい"]),
    (2003, "高い", "たかい", POS_ADJ_I, ["adj-i"], ["high", "tall", "expensive"], [2], 200, 5, [["高", "たか"], ["い", ""]], [], []),
    (2004, "面白い", "おもしろい", POS_ADJ_I, ["adj-i"], ["interesting", "funny", "amusing"], [4], 380, 5, [["面", "おも"], ["白", "しろ"], ["い", ""]], [], []),
    (2005, "美しい", "うつくしい", POS_ADJ_I, ["adj-i"], ["beautiful", "lovely"], [4], 520, 4, [["美", "うつく"], ["しい", ""]], [], []),
    (2006, "静か", "しずか", POS_ADJ_NA, ["adj-na"], ["quiet", "silent", "peaceful"], [1], 610, 5, [["静", "しず"], ["か", ""]], [], []),

    # --- 高频名词 / 代词 / 副词 / 助词 ---
    (3001, "日本", "にほん", POS_NOUN, ["n"], ["Japan"], [2], 30, 5, [["日", "に"], ["本", "ほん"]], [], ["にっぽん"]),
    (3002, "今日", "きょう", POS_NOUN, ["n"], ["today", "this day"], [1], 85, 5, [["今日", "きょう"]], [], []),
    (3003, "学校", "がっこう", POS_NOUN, ["n"], ["school"], [0], 220, 5, [["学", "がっ"], ["校", "こう"]], [], []),
    (3004, "漢字", "かんじ", POS_NOUN, ["n"], ["kanji", "Chinese character"], [0], 490, 5, [["漢", "かん"], ["字", "じ"]], [], []),
    (3005, "漫画", "まんが", POS_NOUN, ["n"], ["manga", "comic book"], [0], 640, 4, [["漫", "まん"], ["画", "が"]], ["マンガ"], ["マンガ"]),
    (3006, "世界", "せかい", POS_NOUN, ["n"], ["the world", "society"], [1], 115, 4, [["世", "せ"], ["界", "かい"]], [], []),
    (3007, "時間", "じかん", POS_NOUN, ["n"], ["time", "hour"], [0], 90, 5, [["時", "じ"], ["間", "かん"]], [], []),
    (3008, "友達", "ともだち", POS_NOUN, ["n"], ["friend", "companion"], [0], 330, 5, [["友", "とも"], ["達", "だち"]], [], []),
    (3009, "先生", "せんせい", POS_NOUN, ["n"], ["teacher", "master", "doctor"], [3], 185, 5, [["先", "せん"], ["生", "せい"]], [], []),
    (3010, "日本語", "にほんご", POS_NOUN, ["n"], ["Japanese language"], [0], 280, 5, [["日", "に"], ["本", "ほん"], ["語", "ご"]], [], []),
    (3011, "私", "わたし", POS_PRON | POS_NOUN, ["pn"], ["I", "me"], [0], 35, 5, [["私", "わたし"]], [], ["わたくし"]),
    (3012, "俺", "おれ", POS_PRON | POS_NOUN, ["pn"], ["I", "me (masculine)"], [0], 150, 3, [["俺", "おれ"]], [], []),
    (3013, "本当", "ほんとう", POS_NOUN | POS_ADJ_NA, ["n", "adj-na"], ["truth", "reality", "really"], [0], 170, 5, [["本", "ほん"], ["当", "とう"]], [], []),
    # 故意加入一个同形名词假阳性测试词（比如 "食べ" 作为纯名词，不含 v1 掩码，验证位掩码过滤）
    (3014, "食べ", "たべ", POS_NOUN, ["n"], ["eating (noun stem test)"], [0], 9000, 0, [["食", "た"], ["べ", ""]], [], []),
    # 常见助词，方便整句分词测试
    (4001, None, "は", POS_PRT, ["prt"], ["topic marker particle"], [0], 5, 5, [["は", ""]], [], []),
    (4002, None, "が", POS_PRT, ["prt"], ["subject marker particle"], [0], 6, 5, [["が", ""]], [], []),
    (4003, None, "を", POS_PRT, ["prt"], ["direct object marker particle"], [0], 7, 5, [["を", ""]], [], []),
    (4004, None, "に", POS_PRT, ["prt"], ["at", "in", "to (particle)"], [0], 8, 5, [["に", ""]], [], []),
    (4005, None, "で", POS_PRT, ["prt"], ["at", "by", "with (particle)"], [0], 9, 5, [["で", ""]], [], []),
    (4006, None, "の", POS_PRT, ["prt"], ["possessive particle"], [0], 4, 5, [["の", ""]], [], []),
]

TEST_FIXTURE_KANJI: list[tuple[str, list[str], list[str], list[str], int, int, int, int]] = [
    ("食", ["eat", "food"], ["ショク", "ジキ"], ["く.う", "た.べる"], 9, 2, 4, 328),
    ("行", ["going", "journey", "carry out"], ["コウ", "ギョウ"], ["い.く", "ゆ.く", "おこな.う"], 6, 2, 4, 20),
    ("見", ["see", "hopes", "chances"], ["ケン"], ["み.る", "み.える", "み.せる"], 7, 1, 4, 22),
    ("日", ["day", "sun", "Japan"], ["ニチ", "ジツ"], ["ひ", "-び", "-か"], 4, 1, 4, 1),
    ("本", ["book", "present", "true", "origin"], ["ホン"], ["もと"], 5, 1, 4, 10),
    ("学", ["study", "learning", "science"], ["ガク"], ["まな.ぶ"], 8, 1, 4, 63),
    ("校", ["exam", "school", "printing"], ["コウ"], [], 10, 1, 4, 294),
    ("漢", ["Sino-", "China"], ["カン"], [], 13, 3, 2, 1344),
    ("字", ["character", "letter", "word"], ["ジ"], ["あざ"], 6, 1, 3, 485),
    ("今", ["now"], ["コン", "キン"], ["いま"], 4, 2, 4, 49),
]


TEST_FIXTURE_GLOSSES_ZH: dict[int, list[str]] = {
    1001: ["吃"],
    1002: ["去", "前往"],
    1003: ["看", "看见", "观看"],
    1004: ["来", "到达"],
    1005: ["做", "干", "进行"],
    1006: ["有", "存在", "在"],
    1007: ["给（敬语）", "赐予"],
    1008: ["给（我/我方）"],
    1009: ["喝", "吞咽"],
    1010: ["写", "画"],
    1011: ["说", "讲话", "交谈"],
    1012: ["等", "等待"],
    1013: ["死", "去世"],
    1014: ["玩", "游玩"],
    1015: ["买", "购买"],
    1016: ["游泳"],
    1017: ["跑", "奔跑"],
    1018: ["读", "阅读"],
    1019: ["听", "询问"],
    1020: ["说", "讲"],
    1021: ["想", "认为", "觉得"],
    1022: ["知道", "了解"],
    1023: ["做", "制作", "创造"],
    1024: ["使用", "利用"],
    1025: ["明白", "理解", "知道"],
    1026: ["睡觉", "躺下"],
    1027: ["起床", "醒来", "发生"],
    1028: ["出去", "离开", "出现"],
    1029: ["进入", "进去"],
    1030: ["开始", "着手"],
    1031: ["结束", "完成"],
    1032: ["学习", "用功"],
    2001: ["厉害", "惊人", "太棒了"],
    2002: ["好", "优秀", "不错"],
    2003: ["高", "昂贵"],
    2004: ["有趣", "好玩", "有意思"],
    2005: ["美丽", "优美"],
    2006: ["安静", "宁静"],
    3001: ["日本"],
    3002: ["今天", "今日"],
    3003: ["学校"],
    3004: ["汉字"],
    3005: ["漫画"],
    3006: ["世界", "社会"],
    3007: ["时间", "小时"],
    3008: ["朋友", "伙伴"],
    3009: ["老师", "先生", "医生"],
    3010: ["日语", "日本语"],
    3011: ["我"],
    3012: ["我（男性口语）"],
    3013: ["真的", "真实", "事实"],
    3014: ["吃（名词词干测试）"],
    4001: ["提示主题助词"],
    4002: ["主语助词"],
    4003: ["宾语助词"],
    4004: ["在、向、对（助词）"],
    4005: ["在、用、以（助词）"],
    4006: ["的（所属助词）"],
}


def generate_test_fixture(output_path: Path, compress_xz: bool = True) -> tuple[Path, Path | None]:
    conn = init_db(output_path)

    for (
        entry_id,
        primary_kanji,
        primary_kana,
        pos_mask,
        pos_tags,
        glosses,
        pitch,
        freq_rank,
        jlpt,
        segments,
        extra_kanji,
        extra_kana,
    ) in TEST_FIXTURE_ENTRIES:
        glosses_zh = TEST_FIXTURE_GLOSSES_ZH.get(entry_id, [])
        conn.execute(
            """
            INSERT INTO entries
                (id, primary_kanji, primary_kana, pos_mask, pos_tags_json, glosses_json, glosses_zh_json, pitch_json, freq_rank, jlpt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                primary_kanji,
                primary_kana,
                pos_mask,
                json.dumps(pos_tags, ensure_ascii=False),
                json.dumps(glosses, ensure_ascii=False),
                json.dumps(glosses_zh, ensure_ascii=False),
                json.dumps(pitch),
                freq_rank,
                jlpt,
            ),
        )

        all_kanji = ([primary_kanji] if primary_kanji else []) + extra_kanji
        for idx, kform in enumerate(all_kanji):
            conn.execute(
                "INSERT INTO kanji_forms (form, entry_id, is_common, priority) VALUES (?, ?, ?, ?)",
                (kform, entry_id, 1 if idx == 0 else 0, idx),
            )

        all_kana = [primary_kana] + extra_kana
        for idx, rform in enumerate(all_kana):
            conn.execute(
                "INSERT INTO kana_forms (form, entry_id, is_common, priority, applies_to_kanji) VALUES (?, ?, ?, ?, ?)",
                (rform, entry_id, 1 if idx == 0 else 0, idx, None),
            )

        if primary_kanji and segments:
            conn.execute(
                "INSERT OR REPLACE INTO furigana_map (kanji_form, kana_form, segments_json) VALUES (?, ?, ?)",
                (primary_kanji, primary_kana, json.dumps(segments, ensure_ascii=False)),
            )

    for literal, meanings, onyomi, kunyomi, strokes, grade, jlpt, freq in TEST_FIXTURE_KANJI:
        conn.execute(
            """
            INSERT INTO kanji_dict
                (literal, meanings_json, onyomi_json, kunyomi_json, stroke_count, grade, jlpt, freq)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                literal,
                json.dumps(meanings, ensure_ascii=False),
                json.dumps(onyomi, ensure_ascii=False),
                json.dumps(kunyomi, ensure_ascii=False),
                strokes,
                grade,
                jlpt,
                freq,
            ),
        )

    xz_path = finalize_db(conn, output_path, compress_xz=compress_xz)
    return output_path, xz_path


def enrich_existing_database(
    source_path: Path,
    output_path: Path,
    freq_pair_map: dict[tuple[str, str], int],
    freq_word_map: dict[str, int],
    jlpt_pair_map: dict[tuple[str, str], int],
    jlpt_kana_map: dict[str, int],
    pitch_pair_map: dict[tuple[str, str], list[int]],
    pitch_kana_map: dict[str, list[int]],
) -> tuple[sqlite3.Connection, dict[str, int]]:
    """
    基于已有已清洗的 dict.sqlite / dict.sqlite.xz 补全合规音调、JLPT 与词频，
    同时清除历史遗留的测试夹具错配中文释义（Bug #3 & #17）。
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if source_path.suffix.lower() == ".xz":
        output_path.write_bytes(lzma.decompress(source_path.read_bytes()))
    elif source_path.resolve() != output_path.resolve():
        shutil.copy2(source_path, output_path)

    conn = sqlite3.connect(str(output_path))
    conn.execute("PRAGMA journal_mode = OFF;")
    conn.execute("PRAGMA synchronous = OFF;")
    conn.execute("PRAGMA temp_store = MEMORY;")

    # 聚合全部词条的 kanji_forms / kana_forms 及 is_common 标记
    kanji_by_entry: dict[int, list[tuple[str, int]]] = {}
    for eid, form, is_common in conn.execute("SELECT entry_id, form, is_common FROM kanji_forms ORDER BY priority ASC"):
        kanji_by_entry.setdefault(eid, []).append((form, is_common))

    kana_by_entry: dict[int, list[tuple[str, int]]] = {}
    for eid, form, is_common in conn.execute("SELECT entry_id, form, is_common FROM kana_forms ORDER BY priority ASC"):
        kana_by_entry.setdefault(eid, []).append((form, is_common))

    rows = conn.execute("SELECT id, primary_kanji, primary_kana, freq_rank FROM entries").fetchall()
    updates: list[tuple[str, str, int, int, int]] = []
    stats = {"total": len(rows), "pitch": 0, "jlpt": 0, "freq_updated": 0}

    for eid, pkanji, pkana, existing_freq in rows:
        k_items = kanji_by_entry.get(eid) or ([(pkanji, 0)] if pkanji else [])
        r_items = kana_by_entry.get(eid) or ([(pkana, 0)] if pkana else [])
        any_kanji_common = any(c == 1 for _, c in k_items)
        any_kana_common = any(c == 1 for _, c in r_items)
        # 无 Jiten 词频命中时使用干净的 is_common 兜底，避免继承历史错配值
        clean_default_freq = 25000 if (any_kanji_common or any_kana_common) else 999999
        new_freq, new_jlpt, new_pitch = lookup_entry_annotations(
            kanji_forms=[f for f, _ in k_items],
            kana_forms=[f for f, _ in r_items],
            any_kanji_common=any_kanji_common,
            any_kana_common=any_kana_common,
            default_freq=clean_default_freq,
            freq_pair_map=freq_pair_map,
            freq_word_map=freq_word_map,
            jlpt_pair_map=jlpt_pair_map,
            jlpt_kana_map=jlpt_kana_map,
            pitch_pair_map=pitch_pair_map,
            pitch_kana_map=pitch_kana_map,
        )
        if new_pitch:
            stats["pitch"] += 1
        if new_jlpt > 0:
            stats["jlpt"] += 1
        if new_freq != existing_freq:
            stats["freq_updated"] += 1
        updates.append(("[]", json.dumps(new_pitch), new_freq, new_jlpt, eid))

    conn.executemany(
        """
        UPDATE entries
        SET glosses_zh_json = ?, pitch_json = ?, freq_rank = ?, jlpt = ?
        WHERE id = ?
        """,
        updates,
    )
    conn.commit()
    return conn, stats


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="KomaMine 离线词库预编译工具（合规清洗 + 只读 SQLite + LZMA 压缩）"
    )
    parser.add_argument(
        "--generate-test-fixture",
        action="store_true",
        help="生成约 50 个高频词条的微型 test_dict.sqlite 供 KomaCoreTests 使用",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="输出 SQLite 文件路径（测试模式默认为 KomaCore/Tests/KomaCoreTests/Fixtures/test_dict.sqlite）",
    )
    parser.add_argument(
        "--no-compress",
        action="store_true",
        help="跳过 .xz 压缩输出",
    )
    parser.add_argument("--jmdict", type=Path, help="JMdict_e.xml 路径（全量构建模式）")
    parser.add_argument("--kanjidic", type=Path, help="kanjidic2.xml 路径（全量构建模式）")
    parser.add_argument("--furigana", type=Path, help="JmdictFurigana.json 路径（全量构建模式）")
    parser.add_argument(
        "--enrich-existing",
        type=Path,
        help="基于已清洗的 dict.sqlite / dict.sqlite.xz 补全音调/JLPT/词频并清除错配中文释义",
    )
    parser.add_argument(
        "--freq",
        type=Path,
        action="append",
        default=[],
        help="Jiten.moe 词频数据源（CSV/TSV/Yomitan ZIP，CC BY-SA 4.0，可重复指定）",
    )
    parser.add_argument(
        "--jlpt",
        type=Path,
        action="append",
        default=[],
        help="Jonathan Waller JLPT 词表（CSV/TSV/JSON/ZIP/目录，CC BY，可重复指定）",
    )
    parser.add_argument(
        "--pitch",
        type=Path,
        action="append",
        default=[],
        help="高低音调数据源（UniDic kana-accent lex.csv/ZIP [BSD] 或 Wiktionary 表 [CC BY-SA 4.0]，可重复指定）",
    )
    parser.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="跳过全量构建门禁检查（仅限开发调试，默认强制要求 pitch > 0 且 jlpt > 0）",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent

    if args.generate_test_fixture:
        out = args.output or (
            repo_root / "KomaCore" / "Tests" / "KomaCoreTests" / "Fixtures" / "test_dict.sqlite"
        )
        db_path, xz_path = generate_test_fixture(out, compress_xz=not args.no_compress)
        print(f"[build_dict] 已生成微型测试词库: {db_path} ({db_path.stat().st_size} bytes)")
        if xz_path:
            print(f"[build_dict] 已生成 LZMA 压缩包: {xz_path} ({xz_path.stat().st_size} bytes)")
        return 0

    if not args.jmdict and not args.enrich_existing:
        print(
            "错误：全量构建请指定 --jmdict <JMdict_e.xml>，增量补全请指定 --enrich-existing <dict.sqlite(.xz)>，或使用 --generate-test-fixture。",
            file=sys.stderr,
        )
        return 2

    freq_pair_map, freq_word_map = load_freq_sources(args.freq) if args.freq else ({}, {})
    jlpt_pair_map, jlpt_kana_map = load_jlpt_sources(args.jlpt) if args.jlpt else ({}, {})
    pitch_pair_map, pitch_kana_map = load_pitch_sources(args.pitch) if args.pitch else ({}, {})

    if args.freq:
        print(f"[build_dict] 加载 Jiten 词频: {len(freq_pair_map)} 词形对 / {len(freq_word_map)} 词头")
    if args.jlpt:
        print(f"[build_dict] 加载 Waller JLPT: {len(jlpt_pair_map)} 词形对 / {len(jlpt_kana_map)} 纯假名词")
    if args.pitch:
        print(f"[build_dict] 加载 UniDic/Wiktionary 音调: {len(pitch_pair_map)} 词形对 / {len(pitch_kana_map)} 纯假名词")

    out = args.output or (repo_root / "build" / "dict.sqlite")

    if args.enrich_existing:
        conn, stats = enrich_existing_database(
            source_path=args.enrich_existing,
            output_path=out,
            freq_pair_map=freq_pair_map,
            freq_word_map=freq_word_map,
            jlpt_pair_map=jlpt_pair_map,
            jlpt_kana_map=jlpt_kana_map,
            pitch_pair_map=pitch_pair_map,
            pitch_kana_map=pitch_kana_map,
        )
        print(
            f"[build_dict] 增量补全完成: 总计 {stats['total']} 词条，"
            f"音调命中 {stats['pitch']}，JLPT 命中 {stats['jlpt']}，词频更新 {stats['freq_updated']}"
        )
    else:
        conn = init_db(out)
        entry_count = load_jmdict_english_only(
            conn,
            args.jmdict,
            freq_pair_map,
            freq_word_map,
            jlpt_pair_map,
            jlpt_kana_map,
            pitch_pair_map,
            pitch_kana_map,
        )
        print(f"[build_dict] 导入 JMdict 英语词条: {entry_count}")

        if args.kanjidic:
            kanji_count = load_kanjidic2_sanitized(conn, args.kanjidic)
            print(f"[build_dict] 导入已清洗 KANJIDIC2 汉字: {kanji_count}")

        if args.furigana:
            furi_count = load_furigana_json(conn, args.furigana)
            print(f"[build_dict] 导入精确假名切分: {furi_count}")

    xz_path = finalize_db(
        conn,
        out,
        compress_xz=not args.no_compress,
        enforce_quality_gate=not args.allow_incomplete,
    )
    print(f"[build_dict] 构建完成: {out} ({out.stat().st_size} bytes)")
    if xz_path:
        print(f"[build_dict] LZMA 压缩完成: {xz_path} ({xz_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
