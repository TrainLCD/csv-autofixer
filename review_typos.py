#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
review_typos.py

Reads the output from the detect phase (JSON list of {"original", "suggestion", ...}),
applies review criteria to automatically filter out inappropriate suggestions,
and outputs a finalized JSON file.

Main features:
- Filters:
  - Remove entries with only macron differences
  - Remove entries with only ALL CAPS differences
  - Remove entries with only letter case differences
- Rule application based on railway company and prefecture
  (e.g., allow ALL CAPS differences for Aichi × Meitetsu)
- Can load stations/lines/companies/prefectures CSV files to attach
  contextual information (from station_cd) to each record
- Outputs:
  - --output: Finalized JSON after filtering (same {"original","suggestion"} format as detect)
  - --export-csv: CSV list for manual review (includes contextual columns)
- Prints statistics (total count, accepted, filtered-out counts)

Example usage:
    # Full context review
    python review_typos.py \
      --input data/typos_raw.json \
      --output data/typos_reviewed.json \
      --export-csv data/typos_reviewed.csv \
      --stations data/stations.csv \
      --lines data/lines.csv \
      --companies data/companies.csv \
      --prefectures data/prefectures.csv \
      --column station_name_r \
      --drop-macron-only \
      --drop-allcaps-only \
      --drop-case-only \
      --log review.log

    # Minimal review (without context files)
    python review_typos.py \
      --input data/typos_raw.json \
      --output data/typos_reviewed.json \
      --no-drop-macron-only \
      --log review.log
"""

import argparse
import csv
import json
import logging
from typing import Dict, List, Any, Optional, Tuple
from collections import Counter

# ----------------
# 文字処理ユーティリティ
# ----------------
_MACRON_TABLE = str.maketrans({
    "ō": "o", "Ō": "O",
    "ū": "u", "Ū": "U",
    "ā": "a", "Ā": "A",
    "ī": "i", "Ī": "I",
    "ē": "e", "Ē": "E",
})

def normalize_macrons(s: str) -> str:
    return (s or "").translate(_MACRON_TABLE)

def is_all_caps(s: str) -> bool:
    letters = [ch for ch in (s or "") if ch.isalpha()]
    return bool(letters) and all(ch.isupper() for ch in letters)

def macron_only_diff(a: str, b: str) -> bool:
    return normalize_macrons(a) == normalize_macrons(b) and a != b

def allcaps_only_diff(a: str, b: str) -> bool:
    # ALL CAPS vs 非ALLCAPS だが文字は同一（ハイフン等含めて同一）かを判定
    return a.upper() == b.upper() and (is_all_caps(a) or is_all_caps(b)) and a != b

def case_only_diff(a: str, b: str) -> bool:
    return a.lower() == b.lower() and a != b

# ----------------
# CSV ロード
# ----------------
def load_csv(path: Optional[str]) -> List[Dict[str, str]]:
    if not path:
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))

# ----------------
# 会社・地域ルール
# ----------------
# ここでは「除外を許す」条件を定義（＝この条件に合う場合、ALL CAPSのみ差は落とす等）
# key: (pref_name_ja, company_name_ja, company_name_en のいずれかでマッチ)
RULES = [
    {
        "match": {"pref_contains": "愛知県", "company_en_contains": "Meitetsu"},
        "allow_allcaps_diff": True,   # ALL CAPSのみ差はtypo扱いしない
    },
    {
        "match": {"pref_contains": "北海道", "company_ja_contains": "JR北海道"},
        "be_cautious": True,          # レビューポリシー上の備考（現状の自動判定には未使用）
    },
    # 必要に応じて追加
]

def match_rule(pref_name: str, company_name_ja: str, company_name_en: str) -> Dict[str, bool]:
    pref_name = pref_name or ""
    company_name_ja = company_name_ja or ""
    company_name_en = company_name_en or ""
    for rule in RULES:
        m = rule.get("match", {})
        ok = True
        if "pref_contains" in m and m["pref_contains"] not in pref_name:
            ok = False
        if "company_ja_contains" in m and m["company_ja_contains"] not in company_name_ja:
            ok = False
        if "company_en_contains" in m and m["company_en_contains"] not in company_name_en:
            ok = False
        if ok:
            return {
                "allow_allcaps_diff": rule.get("allow_allcaps_diff", False),
                "be_cautious": rule.get("be_cautious", False),
            }
    return {"allow_allcaps_diff": False, "be_cautious": False}

# ----------------
# コンテキスト結合
# ----------------
def build_context_indexes(
    stations: List[Dict[str, str]],
    lines: List[Dict[str, str]],
    companies: List[Dict[str, str]],
    prefectures: List[Dict[str, str]],
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, Dict[str, str]], Dict[str, str]]:
    line_cd_to_row = {row.get("line_cd", ""): row for row in lines}
    company_cd_to_row = {row.get("company_cd", ""): row for row in companies}
    pref_cd_to_name = {row.get("pref_cd", ""): row.get("pref_name", "") for row in prefectures}
    # station_cd -> row
    station_cd_to_row = {row.get("station_cd", ""): row for row in stations}
    return station_cd_to_row, line_cd_to_row, company_cd_to_row, pref_cd_to_name

def enrich_with_context(
    item: Dict[str, Any],
    station_cd_to_row: Dict[str, Dict[str, str]],
    line_cd_to_row: Dict[str, Dict[str, str]],
    company_cd_to_row: Dict[str, Dict[str, str]],
    pref_cd_to_name: Dict[str, str],
    column_name: Optional[str],
) -> Dict[str, Any]:
    """
    detect の出力 item（{"original","suggestion", "station_cd"?}）に
    可能なら駅・会社・路線・都道府県を付与して返す。
    """
    out = dict(item)
    station_cd = item.get("station_cd", "")
    if station_cd and station_cd in station_cd_to_row:
        st = station_cd_to_row[station_cd]
        line_cd = st.get("line_cd", "")
        pref_cd = st.get("pref_cd", "")
        line_row = line_cd_to_row.get(line_cd, {})
        company_row = company_cd_to_row.get(line_row.get("company_cd", ""), {})
        out.update({
            "station_cd": station_cd,
            "pref_name": pref_cd_to_name.get(pref_cd, ""),
            "company_name": company_row.get("company_name", ""),
            "company_name_en": company_row.get("company_name_en", ""),
            "line_name": line_row.get("line_name", ""),
            "line_name_en": line_row.get("line_name_r", "") or line_row.get("line_name_rn", "") or "",
            "original_value_in_csv": st.get(column_name or "", ""),
        })
    return out

# ----------------
# レビューロジック
# ----------------
def should_drop(
    original: str,
    suggestion: str,
    *,
    drop_macron_only: bool,
    drop_allcaps_only: bool,
    drop_case_only: bool,
    rule_flags: Dict[str, bool],
) -> Optional[str]:
    """
    除外すべきなら理由文字列を返す。採用するなら None。
    """
    if drop_macron_only and macron_only_diff(original, suggestion):
        return "macron_only_diff"
    if drop_case_only and case_only_diff(original, suggestion):
        return "case_only_diff"
    # ALL CAPSだけの差: 規定により許容
    if drop_allcaps_only and allcaps_only_diff(original, suggestion):
        # ただし会社・地域ルールが ALL CAPS許容なら落とす（＝提案を却下）
        if rule_flags.get("allow_allcaps_diff", False):
            return "allcaps_only_diff_rule_allowed"
        else:
            return "allcaps_only_diff"
    return None

# ----------------
# メイン
# ----------------
def main():
    ap = argparse.ArgumentParser(description="Review and filter typo suggestions before applying fixes.")
    ap.add_argument("--input", required=True, help="Path to raw suggestions JSON (from detect_typos.py)")
    ap.add_argument("--output", required=True, help="Path to save reviewed JSON")
    ap.add_argument("--export-csv", help="Optional path to export a human-friendly CSV list")
    ap.add_argument("--stations", help="stations.csv for context join")
    ap.add_argument("--lines", help="lines.csv for context join")
    ap.add_argument("--companies", help="companies.csv for context join")
    ap.add_argument("--prefectures", help="prefectures.csv for context join")
    ap.add_argument("--column", help="Column name that will be fixed (used for context preview)")
    ap.add_argument("--drop-macron-only", action="store_true", default=True, help="Drop suggestions that differ only by macrons (default ON)")
    ap.add_argument("--no-drop-macron-only", dest="drop_macron_only", action="store_false")
    ap.add_argument("--drop-allcaps-only", action="store_true", default=True, help="Drop suggestions that differ only by ALL CAPS (default ON)")
    ap.add_argument("--no-drop-allcaps-only", dest="drop_allcaps_only", action="store_false")
    ap.add_argument("--drop-case-only", action="store_true", default=True, help="Drop suggestions that differ only by letter case (default ON)")
    ap.add_argument("--no-drop-case-only", dest="drop_case_only", action="store_false")
    ap.add_argument("--log", help="Log file path")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        filename=args.log if args.log else None,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    # 入力JSONを読み込み
    with open(args.input, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, list):
        raise ValueError("Input JSON must be a list of objects.")

    # コンテキストを読み込み（任意）
    stations = load_csv(args.stations)
    lines = load_csv(args.lines)
    companies = load_csv(args.companies)
    prefectures = load_csv(args.prefectures)
    station_cd_to_row, line_cd_to_row, company_cd_to_row, pref_cd_to_name = build_context_indexes(
        stations, lines, companies, prefectures
    )

    kept: List[Dict[str, Any]] = []
    dropped: List[Dict[str, Any]] = []

    drop_reasons = Counter()

    for item in raw:
        if not isinstance(item, dict):
            continue
        original = (item.get("original") or "").strip()
        suggestion = (item.get("suggestion") or "").strip()
        if not original or not suggestion or original == suggestion:
            # 情報不足 or 変化なし
            item2 = enrich_with_context(item, station_cd_to_row, line_cd_to_row, company_cd_to_row, pref_cd_to_name, args.column)
            dropped.append({**item2, "drop_reason": "empty_or_same"})
            drop_reasons["empty_or_same"] += 1
            continue

        # コンテキスト付与
        item2 = enrich_with_context(item, station_cd_to_row, line_cd_to_row, company_cd_to_row, pref_cd_to_name, args.column)

        # 会社・都道府県 ルール
        rule_flags = match_rule(
            pref_name=item2.get("pref_name", ""),
            company_name_ja=item2.get("company_name", ""),
            company_name_en=item2.get("company_name_en", ""),
        )

        # フィルタ判定
        reason = should_drop(
            original, suggestion,
            drop_macron_only=args.drop_macron_only,
            drop_allcaps_only=args.drop_allcaps_only,
            drop_case_only=args.drop_case_only,
            rule_flags=rule_flags,
        )
        if reason:
            dropped.append({**item2, "drop_reason": reason})
            drop_reasons[reason] += 1
        else:
            kept.append({"original": original, "suggestion": suggestion})

    # 確定JSONの保存
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(kept, f, ensure_ascii=False, indent=2)

    # 任意のCSVエクスポート（人手確認用）
    if args.export_csv:
        # 出力列
        cols = [
            "station_cd", "pref_name", "company_name", "company_name_en",
            "line_name", "line_name_en",
            "original", "suggestion",
            "drop_reason", "original_value_in_csv"
        ]
        # dropped + kept（kept側は drop_reason 空）
        rows_for_csv: List[Dict[str, Any]] = []
        for d in dropped:
            rows_for_csv.append({c: d.get(c, "") for c in cols})
        for k in kept:
            r = {c: "" for c in cols}
            r.update({k2: k.get(k2, "") for k2 in ("original", "suggestion")})
            rows_for_csv.append(r)

        # 書き出し
        with open(args.export_csv, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows_for_csv)

    # 統計
    total = len(raw)
    kept_n = len(kept)
    dropped_n = len(dropped)
    logging.info(f"reviewed total={total}, kept={kept_n}, dropped={dropped_n}")
    print(f"Reviewed suggestions: total={total}, kept={kept_n}, dropped={dropped_n}")
    if drop_reasons:
        print("Drop breakdown:")
        for k, v in drop_reasons.most_common():
            print(f"  {k}: {v}")

if __name__ == "__main__":
    main()