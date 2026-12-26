#!/usr/bin/env python3
"""
KomaMine 离线词库上游更新状态检查脚本 (Tools/check_dict_updates.py)

只读检查 5 个合规上游数据源是否有新版本，与 Tools/dict_sources_state.json 基线对比并输出中文摘要。
绝不自动修改词库文件；仅在人工确认完成词库更新后，通过 `--save-baseline` 刷新基线。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

USER_AGENT = "KomaMine-DictUpdateChecker/1.0"
TIMEOUT_SEC = 15


def http_json(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_head(url: str) -> dict[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="HEAD")
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return {k.lower(): v for k, v in resp.headers.items()}


def http_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return resp.read().decode("utf-8", errors="replace")


def probe_sources() -> dict[str, dict[str, Any]]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result: dict[str, dict[str, Any]] = {}

    # 1. EDRDG JMdict_e.gz
    try:
        h = http_head("http://ftp.edrdg.org/pub/Nihongo/JMdict_e.gz")
        result["jmdict_e"] = {
            "url": "http://ftp.edrdg.org/pub/Nihongo/JMdict_e.gz",
            "version_token": h.get("last-modified") or h.get("etag") or "unknown",
            "content_length": h.get("content-length", ""),
            "checked_at": now_iso,
        }
    except Exception as exc:
        result["jmdict_e"] = {"error": str(exc), "checked_at": now_iso}

    # 2. EDRDG kanjidic2.xml.gz
    try:
        h = http_head("http://ftp.edrdg.org/pub/Nihongo/kanjidic2.xml.gz")
        result["kanjidic2"] = {
            "url": "http://ftp.edrdg.org/pub/Nihongo/kanjidic2.xml.gz",
            "version_token": h.get("last-modified") or h.get("etag") or "unknown",
            "content_length": h.get("content-length", ""),
            "checked_at": now_iso,
        }
    except Exception as exc:
        result["kanjidic2"] = {"error": str(exc), "checked_at": now_iso}

    # 3. Doublevil/JmdictFurigana latest release
    try:
        rel = http_json("https://api.github.com/repos/Doublevil/JmdictFurigana/releases/latest")
        result["jmdict_furigana"] = {
            "url": rel.get("html_url", "https://github.com/Doublevil/JmdictFurigana/releases"),
            "version_token": rel.get("tag_name") or rel.get("published_at") or "unknown",
            "published_at": rel.get("published_at", ""),
            "checked_at": now_iso,
        }
    except Exception as exc:
        result["jmdict_furigana"] = {"error": str(exc), "checked_at": now_iso}

    # 4. Bluskyo/JLPT_Vocabulary (Jonathan Waller CC BY)
    try:
        commit = http_json("https://api.github.com/repos/Bluskyo/JLPT_Vocabulary/commits/main")
        sha = (commit.get("sha") or "")[:12]
        date = ((commit.get("commit") or {}).get("committer") or {}).get("date", "")
        result["waller_jlpt"] = {
            "url": "https://github.com/Bluskyo/JLPT_Vocabulary",
            "version_token": f"{sha} ({date})" if sha else "unknown",
            "checked_at": now_iso,
        }
    except Exception as exc:
        result["waller_jlpt"] = {"error": str(exc), "checked_at": now_iso}

    # 5. Jiten.moe Global Frequency CSV (CC BY-SA 4.0) — 端点不支持 HEAD，使用 GET 仅读响应头立即断开
    try:
        req = urllib.request.Request(
            "https://api.jiten.moe/api/frequency-list/download?downloadType=csv",
            headers={"User-Agent": USER_AGENT, "Range": "bytes=0-255"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
            h = {k.lower(): v for k, v in resp.headers.items()}
            head_chunk = resp.read(256)
        token = (
            h.get("etag")
            or h.get("last-modified")
            or h.get("content-range")
            or h.get("content-length")
            or f"bytes={len(head_chunk)}"
        )
        result["jiten_freq"] = {
            "url": "https://api.jiten.moe/api/frequency-list/download?downloadType=csv",
            "version_token": token,
            "content_length": h.get("content-length", ""),
            "checked_at": now_iso,
        }
    except Exception as exc:
        result["jiten_freq"] = {"error": str(exc), "checked_at": now_iso}

    # 6. NINJAL UniDic CWJ archive versions (BSD)
    try:
        html = http_text("https://clrd.ninjal.ac.jp/unidic_archive/cwj/")
        versions = sorted(set(re.findall(r'href="([0-9]+\.[0-9]+(?:\.[0-9]+)?)/"', html)))
        latest = versions[-1] if versions else "2.1.2"
        result["unidic_cwj"] = {
            "url": "https://clrd.ninjal.ac.jp/unidic_archive/cwj/",
            "version_token": f"active=2.1.2 | archive_latest={latest}",
            "checked_at": now_iso,
        }
    except Exception as exc:
        result["unidic_cwj"] = {"error": str(exc), "checked_at": now_iso}

    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="检查 KomaMine 离线词库上游更新状态")
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="基线状态 JSON 文件路径（默认 Tools/dict_sources_state.json）",
    )
    parser.add_argument(
        "--save-baseline",
        action="store_true",
        help="将当前探测结果写入基线文件（仅在完成一次词库更新并核查通过后使用）",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    state_path = args.state_file or (repo_root / "Tools" / "dict_sources_state.json")

    current = probe_sources()

    if args.save_baseline:
        payload = {
            "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sources": current,
        }
        state_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"[check_dict_updates] 已保存基线状态到 {state_path}")
        return 0

    baseline_sources: dict[str, dict[str, Any]] = {}
    if state_path.exists():
        baseline_sources = json.loads(state_path.read_text(encoding="utf-8")).get("sources", {})

    updates: list[str] = []
    errors: list[str] = []

    print("=== KomaMine 离线词库上游更新体检 ===")
    for name, info in current.items():
        if "error" in info:
            msg = f"- {name}: 检查失败 ({info['error']})"
            errors.append(msg)
            print(msg)
            continue
        cur_tok = info.get("version_token", "")
        old_tok = (baseline_sources.get(name) or {}).get("version_token", "")
        if not old_tok:
            msg = f"- {name}: 无历史基线 -> 当前 {cur_tok}"
            updates.append(msg)
            print(msg)
        elif cur_tok != old_tok:
            msg = f"- {name}: [有更新] {old_tok} -> {cur_tok}"
            updates.append(msg)
            print(msg)
        else:
            print(f"- {name}: [无变化] {cur_tok}")

    print()
    if updates:
        print(f"结论：发现 {len(updates)} 项上游词库更新（请向 star 汇报并等待确认后再执行更新与核查）。")
        return 10
    if errors:
        print(f"结论：未确认新更新，但有 {len(errors)} 项检查失败。")
        return 2
    print("结论：全部上游词库均无变化，无需更新。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
