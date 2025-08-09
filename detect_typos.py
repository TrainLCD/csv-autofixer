#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
detect_typos.py

Detect potential typos in a specified column of a CSV file using OpenAI's GPT models.
Results are saved to a JSON file for later review.
Supports caching, batching, throttling, and automatic retry on API rate limits.

Typical usage:
    # Basic detection (most common)
    python detect_typos.py \
        --input data/stations.csv \
        --lines data/lines.csv \
        --companies data/companies.csv \
        --prefectures data/prefectures.csv \
        --column station_name_r \
        --json-output data/typos_raw.json \
        --batch-size 80 \
        --throttle-ms 200 \
        --retry-attempts 8 \
        --retry-base-wait 0.8 \
        --retry-max-wait 20 \
        --cache .typos_cache.json \
        --log detect.log

    # With additional options
    python detect_typos.py \
        --input data/stations.csv \
        --lines data/lines.csv \
        --companies data/companies.csv \
        --prefectures data/prefectures.csv \
        --column station_name_r \
        --json-output data/typos_raw.json \
        --model gpt-4o \
        --output data/typos_not_reviewed.csv \
        --verbose \
        --dry-run

    # Direct overwrite with backup
    python detect_typos.py \
        --input data/stations.csv \
        --lines data/lines.csv \
        --companies data/companies.csv \
        --prefectures data/prefectures.csv \
        --column station_name_r \
        --overwrite \
        --backup \
        --log detect.log
"""

import argparse
import csv
import json
import logging
import os
import re
import ast
import time
import random
import shutil
from datetime import datetime
from collections import defaultdict
from typing import List, Dict, Any, Tuple

from tqdm import tqdm
from openai import OpenAI

# =====================
# プロンプト（共通ルール）
# =====================
BASE_PROMPT = """
以下は日本の鉄道駅に関する情報（駅名・会社・都道府県・路線）のリストです。
不自然または綴りミスの可能性がある「英語の駅名」があれば、次の形式の **Pythonリスト（JSON互換）** で返答してください。

形式: [{"original": "元の表記", "suggestion": "修正候補"}]

厳守事項:
- 出力は **JSON互換のPythonリスト** のみ。文章・説明文・補足文は一切含めないでください。
- 配列以外のテキストが混ざるとエラーになります。**必ずリストのみ**で返してください。
- **macron（長音記号、例: "ō", "ū", "ā", "ī", "ē"）の有無は表記揺れ**です。macron有無だけの違いはtypoとして扱わないでください。
- macron を "ou"/"oo" 等に置き換える提案は不要です。
- **ALL CAPS（全て大文字）かどうかだけの違い**はtypoではありません。大文字・小文字の違いのみで提案しないでください。
- 鉄道会社によって正規表記が異なる場合があります（例: JRと地下鉄でハイフンやmacronの扱いが異なるなど）。**会社差による表記違いは原則typoではありません**。

入力として `contexts` というリストを与えます。各要素は以下の形です:
{
  "name": "<英語駅名>",
  "company_name": "<会社名（日本語）>",
  "company_name_en": "<会社名（英語）>",
  "pref_name": "<都道府県名（日本語）>",
  "line_name": "<路線名（日本語）>",
  "line_name_en": "<路線名（英語）>"
}

返答は、typoの可能性がある駅名についてのみ
[{"original": "...", "suggestion": "..."}]
の配列で返してください（該当がなければ空配列 [] だけを返す）。
"""

# 会社×都道府県で追加の注意文（必要に応じて拡張）
PROMPT_RULES: Dict[str, str] = {
    # キーは "pref_name|company_name" または "pref_name|company_name_en" のどちらでもマッチできるよう後段で評価
    "北海道|JR北海道": "北海道ではアイヌ語由来の地名が多く、一般的な英語表記に従わない場合があるため、安易にtypoと断定しないでください。",
    "愛知県|名古屋鉄道": "名古屋鉄道ではCIとして英語表記がALL CAPSで用いられる場合があります。ALL CAPSはtypoではありません。",
    "Aichi|Meitetsu": "For Meitetsu in Aichi, ALL CAPS can be intentional; do not flag ALL CAPS as a typo.",
}

# ==============
# ユーティリティ
# ==============
def load_csv(path: str) -> List[Dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))

def save_csv(path: str, rows: List[Dict[str, Any]], fieldnames: List[str]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)

def normalize_macrons(s: str) -> str:
    if s is None:
        return ""
    table = str.maketrans({
        "ō": "o", "Ō": "O",
        "ū": "u", "Ū": "U",
        "ā": "a", "Ā": "A",
        "ī": "i", "Ī": "I",
        "ē": "e", "Ē": "E",
    })
    return s.translate(table)

def is_macron_only_difference(a: str, b: str) -> bool:
    return normalize_macrons(a) == normalize_macrons(b)

def is_all_caps(s: str) -> bool:
    # 英字が1文字以上存在し、かつ英字部分が全て大文字なら ALL CAPS とみなす
    letters = [ch for ch in (s or "") if ch.isalpha()]
    return bool(letters) and all(ch.isupper() for ch in letters)

def build_prompt(contexts: List[Dict[str, str]], extra_note: str = "") -> str:
    prompt = BASE_PROMPT
    if extra_note:
        prompt += "\n補足:\n" + extra_note.strip() + "\n"
    payload = {"contexts": contexts}
    prompt += "\n入力:\n" + json.dumps(payload, ensure_ascii=False, indent=2)
    return prompt

def extract_dicts_loose(text: str) -> List[Dict[str, str]]:
    """
    念のためのゆるいパーサ：
    - 返答に文章が混ざっても、{"original": "...", "suggestion": "..."} の辞書を全て拾う
    - JSON失敗時のフォールバック
    """
    dicts = []
    for m in re.findall(r'\{[^{}]*"original"\s*:\s*".*?"[^{}]*"suggestion"\s*:\s*".*?"[^{}]*\}', text, flags=re.DOTALL):
        try:
            d = ast.literal_eval(m)
            if isinstance(d, dict) and "original" in d and "suggestion" in d:
                dicts.append({"original": d["original"], "suggestion": d["suggestion"]})
        except Exception:
            continue
    return dicts

def dedupe_suggestions(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    seen = set()
    out = []
    for it in items:
        key = (it.get("original", ""), it.get("suggestion", ""))
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out

def match_prompt_extra(pref_name: str, company_name: str, company_name_en: str) -> str:
    keys = [
        f"{pref_name}|{company_name}",
        f"{pref_name}|{company_name_en}",
        f"{pref_name}|{company_name_en.split()[0] if company_name_en else ''}",
    ]
    for k in keys:
        if k in PROMPT_RULES:
            return PROMPT_RULES[k]
    return ""

# =========
# キャッシュ
# =========
def load_cache(path: str) -> Dict[str, str]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_cache(path: str, cache: Dict[str, str]) -> None:
    if not path:
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def make_cache_key(name: str, company_name_en: str, pref_name: str, line_name_en: str) -> str:
    return f"{name}||{company_name_en}||{pref_name}||{line_name_en}"

# =====================
# レートリミット対応
# =====================
def parse_retry_after_ms(err_text: str) -> float:
    """
    エラーメッセージから 'Please try again in 568ms' のような表現を拾って待機秒を返す
    """
    m = re.search(r"try again in\s+(\d+)\s*ms", err_text, flags=re.IGNORECASE)
    if m:
        return int(m.group(1)) / 1000.0
    return 0.0

def call_llm_with_retry(client: OpenAI, messages: List[Dict[str, str]], *,
                        model: str,
                        max_attempts: int = 8,
                        base_wait: float = 0.8,
                        max_wait: float = 20.0,
                        logger: logging.Logger = None) -> str:
    """
    429（TPM）や一時的エラーに対して指数バックオフで再試行。
    うまくいけば content を返す。失敗時は空文字列。
    """
    for attempt in range(1, max_attempts + 1):
        try:
            resp = client.chat.completions.create(
                model=model,
                temperature=0,
                messages=messages,
            )
            return (resp.choices[0].message.content or "").strip()
        except Exception as e:
            text = str(e)
            # 429やトークン系を検知
            is_rate = ("rate limit" in text.lower()) or ("429" in text) or ("tpm" in text.lower())
            wait = parse_retry_after_ms(text)
            if wait <= 0:
                # 指数バックオフ + 少しジッター
                wait = min(max_wait, base_wait * (2 ** (attempt - 1))) * (1 + random.uniform(0, 0.25))
            if logger:
                level = logging.WARNING if attempt < max_attempts else logging.ERROR
                logger.log(level, f"LLM call failed (attempt {attempt}/{max_attempts}): {e} -> sleep {wait:.2f}s")
            time.sleep(wait)
            if (not is_rate) and attempt >= max_attempts:
                break
    return ""

# =====================
# メイン処理
# =====================
def main():
    parser = argparse.ArgumentParser(description="Detect typos in English station names with company/pref context (rate-limit tolerant).")
    parser.add_argument("--input", required=True, help="Path to stations.csv")
    parser.add_argument("--lines", required=True, help="Path to lines.csv")
    parser.add_argument("--companies", required=True, help="Path to companies.csv")
    parser.add_argument("--prefectures", required=True, help="Path to prefectures.csv")
    parser.add_argument("--column", required=True, help="Column in stations.csv to check/overwrite (e.g., station_name_r)")
    parser.add_argument("--batch-size", type=int, default=80, help="Batch size for LLM requests")
    parser.add_argument("--json-output", help="Path to save raw suggestions as JSON (for review pipeline)")
    parser.add_argument("--output", help="If set without --overwrite, write a CSV of (station_cd, original, suggestion)")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite the --column in the input CSV with suggestions")
    parser.add_argument("--backup", action="store_true", help="When --overwrite, create .bak backup of --input")
    parser.add_argument("--dry-run", action="store_true", help="Do not modify CSV even if --overwrite is set")
    parser.add_argument("--verbose", action="store_true", help="Verbose logs to stdout")
    parser.add_argument("--log", help="Path to save logs")
    parser.add_argument("--model", default="gpt-4o", help="LLM model name (default: gpt-4o)")
    parser.add_argument("--throttle-ms", type=int, default=200, help="Sleep milliseconds between LLM requests")
    parser.add_argument("--retry-attempts", type=int, default=8, help="Max retry attempts on rate limit")
    parser.add_argument("--retry-base-wait", type=float, default=0.8, help="Base wait seconds for backoff")
    parser.add_argument("--retry-max-wait", type=float, default=20.0, help="Max wait seconds for backoff")
    parser.add_argument("--cache", help="Path to cache JSON (skips already-evaluated contexts)")
    args = parser.parse_args()

    # --------------- ログ設定（日時つき） ---------------
    handlers = [logging.StreamHandler()]
    if args.log:
        handlers.append(logging.FileHandler(args.log, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )
    log = logging.getLogger("detect_typos")

    # CSV読み込み
    stations = load_csv(args.input)
    lines = load_csv(args.lines)
    companies = load_csv(args.companies)
    prefectures = load_csv(args.prefectures)

    # マッピング作成
    line_cd_to_row = {row["line_cd"]: row for row in lines}
    company_cd_to_row = {row["company_cd"]: row for row in companies}
    pref_cd_to_name = {row["pref_cd"]: row.get("pref_name", "") for row in prefectures}

    # 行ごとの company/pref を解決してコンテキストを作る準備
    # 同じ (company_cd, pref_cd) ごとにバッチング（プロンプト補足が変えられる）
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)

    col = args.column
    for row in stations:
        name = row.get(col, "")
        if not name:
            continue
        line_cd = row.get("line_cd", "")
        pref_cd = row.get("pref_cd", "")

        line_row = line_cd_to_row.get(line_cd, {})
        company_cd = line_row.get("company_cd", "")
        company_row = company_cd_to_row.get(company_cd, {})

        pref_name = pref_cd_to_name.get(pref_cd, "")

        context = {
            "station_cd": row.get("station_cd", ""),
            "name": name,
            "company_name": company_row.get("company_name", ""),
            "company_name_en": company_row.get("company_name_en", ""),
            "pref_name": pref_name,
            "line_name": line_row.get("line_name", ""),
            "line_name_en": line_row.get("line_name_r", "") or line_row.get("line_name_rn", "") or "",
        }
        key = (company_cd, pref_cd)
        groups[key].append(context)

    client = OpenAI()
    cache: Dict[str, str] = load_cache(args.cache)

    all_suggestions: List[Dict[str, str]] = []

    # ----------- 進捗バー（tqdm）についての説明 -----------
    # 例:  LLM batches:  6%|█▎                  | 17/279 [02:39<1:08:11, 15.62s/it]
    # 左から順に：
    # - "LLM batches:" … 処理説明（desc）
    # - "6%" … 全体の進捗率（完了割合）
    # - "17/279" … 完了したイテレーション数 / 総イテレーション数（今回はLLMへ投げるバッチ数）
    # - "[02:39<1:08:11" … 経過時間 / 推定残り時間（ETA）
    # - ", 15.62s/it]" … 1イテレーションあたりの平均所要時間（1バッチの平均秒数）
    # ----------------------------------------------------

    # バッチ処理（同一 company/pref の塊ごとに更に分割）
    for (company_cd, pref_cd), items in tqdm(groups.items(), desc="LLM batches"):
        company_row = company_cd_to_row.get(company_cd, {})
        pref_name = pref_cd_to_name.get(pref_cd, "")
        extra_note = match_prompt_extra(pref_name, company_row.get("company_name", ""), company_row.get("company_name_en", ""))

        # ---- キャッシュ判定：未評価のコンテキストのみをサブバッチに積む
        def not_cached(it: Dict[str, Any]) -> bool:
            key = make_cache_key(it["name"], it["company_name_en"], it["pref_name"], it["line_name_en"])
            return key not in cache

        pending_items = [it for it in items if not_cached(it)]

        # 同一グループ内で更にバッチ分割
        for i in range(0, len(pending_items), args.batch_size):
            sub = pending_items[i:i + args.batch_size]
            # contexts (LLMへ渡す)
            contexts = [
                {
                    "name": it["name"],
                    "company_name": it["company_name"],
                    "company_name_en": it["company_name_en"],
                    "pref_name": it["pref_name"],
                    "line_name": it["line_name"],
                    "line_name_en": it["line_name_en"],
                }
                for it in sub
            ]
            prompt = build_prompt(contexts, extra_note=extra_note)

            # ---- 呼び出し（429対応の自動リトライ）
            content = call_llm_with_retry(
                client,
                messages=[{"role": "user", "content": prompt}],
                model=args.model,
                max_attempts=args.retry_attempts,
                base_wait=args.retry_base_wait,
                max_wait=args.retry_max_wait,
                logger=log,
            )

            # まずJSONとして読み取り、失敗したらゆるい抽出
            suggestions: List[Dict[str, str]] = []
            if content:
                try:
                    parsed = json.loads(content)
                    if isinstance(parsed, list):
                        suggestions = [
                            {"original": s.get("original", ""), "suggestion": s.get("suggestion", "")}
                            for s in parsed if isinstance(s, dict)
                        ]
                    else:
                        suggestions = extract_dicts_loose(content)
                except Exception:
                    suggestions = extract_dicts_loose(content)

            # 重複排除
            suggestions = dedupe_suggestions(suggestions)
            # macronのみの違い & ALL CAPSのみの違いは弾く（安全弁）
            filtered = []
            for s in suggestions:
                orig = s.get("original", "")
                sug = s.get("suggestion", "")
                if not orig or not sug:
                    continue
                if is_macron_only_difference(orig, sug):
                    continue
                # ALL CAPS のみの違いなら除外（例: "SHIN-OSAKA" → "Shin-Osaka"）
                if orig.upper() == sug.upper() and (is_all_caps(orig) or is_all_caps(sug)):
                    continue
                filtered.append(s)

            # station_cd を解決して添付（後段のfixやレビューに便利）
            if filtered:
                name_to_station_cd = {it["name"]: it["station_cd"] for it in sub}
                for s in filtered:
                    s["station_cd"] = name_to_station_cd.get(s["original"], "")
                all_suggestions.extend(filtered)
                for s in filtered:
                    log.info(f"detected: {s.get('original')} → {s.get('suggestion')} (station_cd={s.get('station_cd')})")

            # ---- キャッシュ更新：提案があったもの/なかったもの双方を記録
            suggested_set = {s["original"] for s in filtered}
            for it in sub:
                key = make_cache_key(it["name"], it["company_name_en"], it["pref_name"], it["line_name_en"])
                if it["name"] in suggested_set:
                    # 該当 suggestion を記録（後でJSON出すのは all_suggestions 側）
                    # ここでは「提案があった」フラグとして original→非空を保存
                    # 実際の文字列は使わないので "1" を入れておく（軽量）
                    cache[key] = "1"
                else:
                    cache[key] = ""  # 提案なし
            save_cache(args.cache, cache)

            # ---- バッチ間スロットリング
            time.sleep(max(0, args.throttle_ms / 1000.0))

        # 既にキャッシュ済みだった分を all_suggestions に復元する必要はない（検出ゼロ扱い）
        # ただし、キャッシュに「提案ありフラグ（1）」があるだけでは suggestion 内容がわからないため、
        # 実際の再利用は review/fix のフローでは使わず、detect の再実行短縮としてのみ利用する設計。

    # JSON 出力（レビュー用）
    if args.json_output:
        with open(args.json_output, "w", encoding="utf-8") as jf:
            json.dump(all_suggestions, jf, ensure_ascii=False, indent=2)
        logging.info(f"JSON saved: {args.json_output}")

    # CSV 出力（検出結果の一覧）
    if (not args.overwrite) and args.output:
        fieldnames = ["station_cd", "original", "suggestion"]
        save_csv(args.output, all_suggestions, fieldnames)
        logging.info(f"CSV saved: {args.output}")

    # 上書き（指定列を直接修正）
    if args.overwrite:
        if args.dry_run:
            logging.info("dry-run: 上書きは行いません（検出内容のみ）")
        else:
            # バックアップオプション
            if args.backup:
                backup_name = f"{args.input}.bak_{datetime.now().strftime('%Y%m%d%H%M%S')}"
                shutil.copy2(args.input, backup_name)
                logging.info(f"Backup created: {backup_name}")

            # station_cd -> suggestion（最後の提案を優先）
            cd_to_suggestion: Dict[str, str] = {}
            for s in all_suggestions:
                if s.get("station_cd") and s.get("suggestion"):
                    cd_to_suggestion[s["station_cd"]] = s["suggestion"]

            rows = load_csv(args.input)
            modified = 0
            for r in rows:
                cd = r.get("station_cd", "")
                if cd in cd_to_suggestion:
                    r[args.column] = cd_to_suggestion[cd]
                    modified += 1

            save_csv(args.input, rows, fieldnames=list(rows[0].keys()) if rows else [])
            logging.info(f"Overwritten {args.input} (column={args.column}, modified={modified})")

    if not args.json_output and not args.output and not args.overwrite:
        logging.warning("出力先が指定されていません（--json-output か --output か --overwrite のいずれかを指定してください）")

if __name__ == "__main__":
    main()