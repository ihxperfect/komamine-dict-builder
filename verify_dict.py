#!/usr/bin/env python3
"""
KomaMine 离线词库回归与质量核查脚本 (Tools/verify_dict.py)

每次更新或重建 KomaMineApp/Resources/dict.sqlite.xz 后必须执行本脚本，
防止历史 P0/P1/P2 词库缺陷复发：
  1. Bug #3  — 音调或 JLPT 全为空（上游格式变动或漏传参数）
  2. Bug #17 — 测试夹具中文误写入生产库（如 2844355 で 错配中文）
  3. 同音串频 — 冷门汉字词抢占纯假名高频词排名/JLPT（飯/いい、宵/よい、刷る/する、暮れる/くれる）
  4. 版本同步 — SQLite meta.schema_version 与 DictionaryStore.expectedSchemaVersion 不一致
  5. 包体超标 — dict.sqlite.xz 体积失控超出 App 25–35 MB 预算
"""

from __future__ import annotations

import argparse
import lzma
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

MAX_XZ_BYTES = 25 * 1024 * 1024  # 25 MB 警戒线（保障完整 .ipa 控制在 25–35 MB）
MIN_TOTAL_ENTRIES = 200_000
MIN_PITCH_ENTRIES = 50_000
MIN_JLPT_ENTRIES = 5_000
MIN_FREQ_ENTRIES = 100_000
MIN_FURIGANA_ROWS = 200_000
MIN_KANJI_ROWS = 10_000


def read_swift_expected_schema_version(repo_root: Path) -> str | None:
    store_swift = repo_root / "KomaCore" / "Sources" / "KomaCore" / "Engines" / "DictionaryStore.swift"
    if not store_swift.exists():
        return None
    text = store_swift.read_text(encoding="utf-8")
    m = re.search(r'expectedSchemaVersion\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def read_builder_schema_version(repo_root: Path) -> str | None:
    builder_py = repo_root / "Tools" / "build_dict.py"
    if not builder_py.exists():
        return None
    text = builder_py.read_text(encoding="utf-8")
    m = re.search(r'^SCHEMA_VERSION\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    return m.group(1) if m else None


def verify_database(db_path: Path, repo_root: Path, xz_size_bytes: int | None) -> list[str]:
    failures: list[str] = []

    if xz_size_bytes is not None and xz_size_bytes > MAX_XZ_BYTES:
        failures.append(
            f"[包体超标] dict.sqlite.xz 体积 {xz_size_bytes / (1024 * 1024):.2f} MB 超过上限 {MAX_XZ_BYTES / (1024 * 1024):.0f} MB"
        )

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        db_version = meta.get("schema_version")
        swift_version = read_swift_expected_schema_version(repo_root)
        builder_version = read_builder_schema_version(repo_root)

        if not db_version:
            failures.append("[版本缺失] meta.schema_version 为空")
        if swift_version and db_version != swift_version:
            failures.append(
                f"[版本不同步] dict.sqlite schema_version={db_version!r} != DictionaryStore.expectedSchemaVersion={swift_version!r}"
            )
        if builder_version and db_version != builder_version:
            failures.append(
                f"[版本不同步] dict.sqlite schema_version={db_version!r} != build_dict.py SCHEMA_VERSION={builder_version!r}"
            )

        total_entries = conn.execute("SELECT count(*) FROM entries").fetchone()[0]
        pitch_count = conn.execute("SELECT count(*) FROM entries WHERE pitch_json != '[]'").fetchone()[0]
        jlpt_count = conn.execute("SELECT count(*) FROM entries WHERE jlpt > 0").fetchone()[0]
        freq_count = conn.execute("SELECT count(*) FROM entries WHERE freq_rank < 999999").fetchone()[0]
        zh_count = conn.execute("SELECT count(*) FROM entries WHERE glosses_zh_json != '[]'").fetchone()[0]
        furi_count = conn.execute("SELECT count(*) FROM furigana_map").fetchone()[0]
        kanji_count = conn.execute("SELECT count(*) FROM kanji_dict").fetchone()[0]

        print(
            f"[verify_dict] schema=v{db_version} | entries={total_entries} | pitch={pitch_count} | "
            f"jlpt={jlpt_count} | freq={freq_count} | furigana={furi_count} | kanji={kanji_count} | zh={zh_count}"
        )

        # 1. 覆盖率硬门槛（防止 Bug #3 或上游格式变更导致解析归零/骤降）
        if total_entries < MIN_TOTAL_ENTRIES:
            failures.append(f"[词条过少] entries={total_entries} < {MIN_TOTAL_ENTRIES}")
        if pitch_count < MIN_PITCH_ENTRIES:
            failures.append(f"[音调异常] pitch_count={pitch_count} < {MIN_PITCH_ENTRIES}（检查 UniDic lex.csv 列索引）")
        if jlpt_count < MIN_JLPT_ENTRIES:
            failures.append(f"[JLPT 异常] jlpt_count={jlpt_count} < {MIN_JLPT_ENTRIES}（检查 Waller CSV 表头）")
        if freq_count < MIN_FREQ_ENTRIES:
            failures.append(f"[词频异常] freq_count={freq_count} < {MIN_FREQ_ENTRIES}（检查 Jiten CSV 表头）")
        if furi_count < MIN_FURIGANA_ROWS:
            failures.append(f"[振假名异常] furigana_map={furi_count} < {MIN_FURIGANA_ROWS}")
        if kanji_count < MIN_KANJI_ROWS:
            failures.append(f"[汉字库异常] kanji_dict={kanji_count} < {MIN_KANJI_ROWS}")

        # 校验 JLPT N5..N1 五个级别均有合理分布
        jlpt_levels = dict(
            conn.execute("SELECT jlpt, count(*) FROM entries WHERE jlpt > 0 GROUP BY jlpt").fetchall()
        )
        for lvl in (5, 4, 3, 2, 1):
            if jlpt_levels.get(lvl, 0) < 300:
                failures.append(f"[JLPT 分级异常] N{lvl} 词条仅 {jlpt_levels.get(lvl, 0)} 条")

        # 2. 防止 Bug #17：生产库严禁混入测试夹具中文错配
        if zh_count > 0:
            failures.append(f"[Bug #17 复发] 生产词库包含 {zh_count} 条未授权/测试夹具中文释义（glosses_zh_json != '[]'）")
        row_de = conn.execute("SELECT glosses_zh_json FROM entries WHERE id = 2844355").fetchone()
        if row_de and row_de[0] != "[]":
            failures.append(f"[Bug #17 复发] 词条 2844355 (で) glosses_zh_json={row_de[0]}，应为 '[]'")

        # 3. 样本核心词条音调 + JLPT 验收
        spot_expectations = [
            ("食べる", "たべる", "[2]", 5),
            ("学校", "がっこう", "[0]", 5),
            ("今日", "きょう", "[1]", 5),
            ("行く", "いく", "[0]", 5),
            ("漫画", "まんが", "[0]", 4),
        ]
        for kanji, kana, expected_pitch, expected_jlpt in spot_expectations:
            row = conn.execute(
                "SELECT pitch_json, jlpt, freq_rank FROM entries WHERE primary_kanji = ? AND primary_kana = ? LIMIT 1",
                (kanji, kana),
            ).fetchone()
            if not row:
                failures.append(f"[样本缺失] 未找到 {kanji}({kana})")
            else:
                if row[0] != expected_pitch:
                    failures.append(f"[音调不符] {kanji}({kana}) pitch={row[0]}，预期 {expected_pitch}")
                if row[1] != expected_jlpt:
                    failures.append(f"[JLPT 不符] {kanji}({kana}) jlpt=N{row[1]}，预期 N{expected_jlpt}")

        # 4. 同音异字防串频 / 防错标 JLPT 回归验收
        def top_by_kana(kana: str) -> list[tuple]:
            return conn.execute(
                """
                SELECT e.id, e.primary_kanji, e.primary_kana, e.freq_rank, e.jlpt
                FROM entries e
                JOIN kana_forms kf ON kf.entry_id = e.id
                WHERE kf.form = ?
                GROUP BY e.id
                ORDER BY e.freq_rank ASC, e.id ASC
                LIMIT 3
                """,
                (kana,),
            ).fetchall()

        top_ii = top_by_kana("いい")
        if not top_ii or top_ii[0][1] is not None or top_ii[0][2] != "いい":
            failures.append(f"[同音串频] 查「いい」首位应为纯假名 いい，实际为 {top_ii[:2]}")
        meshi = conn.execute("SELECT freq_rank, jlpt FROM entries WHERE id = 2672310").fetchone()
        if meshi and (meshi[0] < 500 or meshi[1] > 0):
            failures.append(f"[同音串频] 飯(2672310) 抢占了 いい 的高频/JLPT: freq={meshi[0]}, jlpt={meshi[1]}")

        top_yoi = top_by_kana("よい")
        if not top_yoi or top_yoi[0][1] != "良い":
            failures.append(f"[同音串频] 查「よい」首位应为 良い，实际为 {top_yoi[:2]}")

        top_suru = top_by_kana("する")
        if not top_suru or top_suru[0][1] != "為る":
            failures.append(f"[同音串频] 查「する」首位应为 為る(する)，实际为 {top_suru[:2]}")

        top_kureru = top_by_kana("くれる")
        if not top_kureru or top_kureru[0][1] != "呉れる":
            failures.append(f"[同音串频] 查「くれる」首位应为 呉れる(くれる)，实际为 {top_kureru[:2]}")

        # 5. 法务清洗检查：确认不存在 FTS5 虚表（红线 5）
        fts_tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE sql LIKE '%fts5%' OR sql LIKE '%FTS5%'"
        ).fetchall()
        if fts_tables:
            failures.append(f"[红线 5 违规] 检测到禁止的 FTS5 虚表: {fts_tables}")

    finally:
        conn.close()

    return failures


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="KomaMine 生产词库质量与防回归核查脚本")
    parser.add_argument(
        "target",
        nargs="?",
        type=Path,
        default=None,
        help="待核查的 dict.sqlite.xz 或 dict.sqlite 路径（默认 KomaMineApp/Resources/dict.sqlite.xz）",
    )
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parent.parent
    target = args.target or (repo_root / "KomaMineApp" / "Resources" / "dict.sqlite.xz")

    if not target.exists():
        print(f"[verify_dict] FAIL: 文件不存在 {target}", file=sys.stderr)
        return 2

    if target.suffix.lower() == ".xz":
        xz_size = target.stat().st_size
        with tempfile.NamedTemporaryFile(suffix=".sqlite") as tf:
            tf.write(lzma.decompress(target.read_bytes()))
            tf.flush()
            failures = verify_database(Path(tf.name), repo_root, xz_size_bytes=xz_size)
    else:
        failures = verify_database(target, repo_root, xz_size_bytes=None)

    if failures:
        print("[verify_dict] ❌ 词库核查未通过：", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("[verify_dict] ✅ 全部词库质量、同音隔离、版本同步与合规检查通过！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
