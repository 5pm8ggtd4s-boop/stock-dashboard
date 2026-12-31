#!/usr/bin/env python3
"""
companies.csv から監視銘柄を読み込み、株価・財務指標・移動平均線乖離率を取得して
dashboard.html 内の JSON データを最新化するスクリプト。

使い方:
  1. 事前準備（初回のみ）:
     pip install yfinance
  2. 実行:
     python3 generate_dashboard.py
"""

import csv
import json
import random
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

# パス定義
BASE_DIR = Path(__file__).resolve().parent
CSV_PATH = BASE_DIR / "companies.csv"
HTML_PATH = BASE_DIR / "dashboard.html"

START_MARKER = '<script id="dashboard-data" type="application/json">'
END_MARKER = "</script>"
JST = timezone(timedelta(hours=9))


def load_companies(csv_path: Path) -> List[Dict[str, str]]:
    """companies.csv を読み込み、銘柄リストを返す。"""
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def detect_ma_cross(
    prev_close: float, curr_close: float, prev_ma: float, curr_ma: float, label: str
) -> Optional[str]:
    """移動平均線の上抜け・下抜けを判定してシグナル文字列を返す。"""
    if prev_close <= prev_ma and curr_close > curr_ma:
        return f"{label}上抜け"
    if prev_close >= prev_ma and curr_close < curr_ma:
        return f"{label}下抜け"
    return None


def fetch_stock_metrics(company: Dict[str, str], yf_module: Any) -> Dict[str, Any]:
    """yfinance を用いて1銘柄分の最新株価・指標・移動平均線乖離率を取得する。"""
    ticker_symbol = company["ticker"]
    ticker = yf_module.Ticker(ticker_symbol)

    # 75日移動平均線および前日クロス判定のため、約6ヶ月分の日足を取得
    hist = ticker.history(period="6mo", interval="1d")
    if hist.empty or len(hist) < 2:
        raise ValueError(f"株価履歴が取得できませんでした: {ticker_symbol}")

    closes = hist["Close"].dropna()
    curr_close = float(closes.iloc[-1])
    prev_close = float(closes.iloc[-2])
    change_pct = ((curr_close - prev_close) / prev_close) * 100.0

    # 25日・75日移動平均線と乖離率の算出
    ma25_series = closes.rolling(window=25).mean()
    ma75_series = closes.rolling(window=75).mean()

    ma25_curr = float(ma25_series.iloc[-1]) if len(closes) >= 25 else None
    ma25_prev = float(ma25_series.iloc[-2]) if len(closes) >= 26 else None
    ma75_curr = float(ma75_series.iloc[-1]) if len(closes) >= 75 else None
    ma75_prev = float(ma75_series.iloc[-2]) if len(closes) >= 76 else None

    ma25_dev = ((curr_close - ma25_curr) / ma25_curr) * 100.0 if ma25_curr else None
    ma75_dev = ((curr_close - ma75_curr) / ma75_curr) * 100.0 if ma75_curr else None

    # 注目シグナル判定
    signals: List[str] = []
    if change_pct >= 3.0:
        signals.append("前日比 +3%以上")
    elif change_pct <= -3.0:
        signals.append("前日比 -3%以上")

    if ma25_curr and ma25_prev:
        sig25 = detect_ma_cross(prev_close, curr_close, ma25_prev, ma25_curr, "25日線")
        if sig25:
            signals.append(sig25)

    if ma75_curr and ma75_prev:
        sig75 = detect_ma_cross(prev_close, curr_close, ma75_prev, ma75_curr, "75日線")
        if sig75:
            signals.append(sig75)

    # 財務指標（PER / PBR / ROE）の取得
    info = ticker.info or {}
    per = info.get("trailingPE") or info.get("forwardPE")
    pbr = info.get("priceToBook")
    roe_raw = info.get("returnOnEquity")
    roe = float(roe_raw) * 100.0 if roe_raw is not None else None

    return {
        "category": company["category"],
        "name": company["name"],
        "ticker": ticker_symbol,
        "market": company["market"],
        "currency": company["currency"],
        "role": company.get("role") or "main",
        "memo": company.get("memo") or "",
        "price": round(curr_close, 2),
        "changePct": round(change_pct, 2),
        "per": round(float(per), 1) if per is not None else None,
        "pbr": round(float(pbr), 1) if pbr is not None else None,
        "roe": round(roe, 1) if roe is not None else None,
        "ma25Dev": round(ma25_dev, 2) if ma25_dev is not None else None,
        "ma75Dev": round(ma75_dev, 2) if ma75_dev is not None else None,
        "signals": signals,
    }


def fetch_fear_and_greed() -> Optional[Dict[str, Any]]:
    """CNN Fear & Greed Index の最新スコアとステータスを取得する。"""
    rating_map = {
        "extreme fear": "極度の恐怖",
        "fear": "恐怖",
        "neutral": "中立",
        "greed": "強欲",
        "extreme greed": "極度の強欲",
    }
    try:
        from curl_cffi import requests as creq

        res = creq.get(
            "https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
            impersonate="chrome",
            timeout=10,
        )
        res.raise_for_status()
        fg = res.json().get("fear_and_greed", {})
        score = fg.get("score")
        prev = fg.get("previous_close")
        rating = str(fg.get("rating", "")).lower()
        if score is None:
            return None
        score_val = round(float(score), 1)
        diff_val = round(score_val - float(prev), 1) if prev is not None else None
        return {
            "score": score_val,
            "diff": diff_val,
            "rating": rating,
            "ratingJa": rating_map.get(rating, rating or "-"),
        }
    except Exception as exc:
        print(f"警告: Fear & Greed Index の取得に失敗しました ({exc})")
        return None


def fetch_nikkei_vi() -> Optional[Dict[str, Any]]:
    """日経公式サイトから日経平均ボラティリティ・インデックス（日経VI）を取得する。"""
    try:
        from bs4 import BeautifulSoup
        from curl_cffi import requests as creq

        res = creq.get(
            "https://indexes.nikkei.co.jp/nkave/index/profile?idx=nk225vi",
            impersonate="chrome",
            timeout=10,
        )
        res.raise_for_status()
        soup = BeautifulSoup(res.text, "html.parser")
        val_box = soup.select_one(".individual-value")
        curr_el = soup.select_one(".individual-value .current")
        if not val_box or not curr_el:
            return None

        value = float(curr_el.get_text(strip=True).replace(",", ""))
        box_text = val_box.get_text(" ", strip=True)
        pct_match = re.search(r"([+-]?\d+(?:\.\d+)?)%", box_text)
        diff_match = re.search(r"%\s*([+-]?\d+(?:\.\d+)?)", box_text)

        return {
            "value": round(value, 2),
            "changePct": float(pct_match.group(1)) if pct_match else None,
            "diff": float(diff_match.group(1)) if diff_match else None,
        }
    except Exception as exc:
        print(f"警告: 日経平均VI の取得に失敗しました ({exc})")
        return None


def update_dashboard_html(html_path: Path, payload: Dict[str, Any]) -> None:
    """dashboard.html 内の JSON データブロックを新しいデータで置き換える。"""
    html_text = html_path.read_text(encoding="utf-8")
    start_idx = html_text.find(START_MARKER)
    if start_idx == -1:
        raise ValueError("dashboard.html 内にデータ埋め込みマーカーが見つかりません。")

    json_start = start_idx + len(START_MARKER)
    end_idx = html_text.find(END_MARKER, json_start)
    if end_idx == -1:
        raise ValueError("dashboard.html 内の終了タグが見つかりません。")

    json_str = json.dumps(payload, ensure_ascii=False, indent=2)
    updated_html = f"{html_text[:json_start]}\n  {json_str}\n  {html_text[end_idx:]}"
    html_path.write_text(updated_html, encoding="utf-8")


def select_daily_topics(
    topic_companies: List[Dict[str, str]],
    yf_module: Any,
    top_n: int = 3,
    random_n: int = 2,
) -> List[Dict[str, str]]:
    """大型関連銘柄プールから、当日の値動きが大きい上位社＋ランダム抽出社を選ぶ。"""
    if len(topic_companies) <= top_n + random_n:
        return topic_companies

    tickers = [c["ticker"] for c in topic_companies]
    movers: List[tuple] = []
    try:
        data = yf_module.download(
            tickers, period="5d", interval="1d", progress=False, threads=True
        )
        closes = data["Close"] if "Close" in data else None
        if closes is not None:
            for c in topic_companies:
                t = c["ticker"]
                if t in closes:
                    series = closes[t].dropna()
                    if len(series) >= 2:
                        curr_v = float(series.iloc[-1])
                        prev_v = float(series.iloc[-2])
                        if prev_v > 0:
                            abs_chg = abs((curr_v - prev_v) / prev_v) * 100.0
                            movers.append((abs_chg, c))
    except Exception as exc:
        print(f"警告: トピックス候補の一括変動判定に失敗したためランダム抽出します ({exc})")

    movers.sort(key=lambda x: x[0], reverse=True)
    selected: List[Dict[str, str]] = []
    used_tickers = set()

    for _, comp in movers[:top_n]:
        copy_c = dict(comp)
        copy_c["memo"] = f"【本日変動注目】{copy_c.get('memo', '')}"
        selected.append(copy_c)
        used_tickers.add(copy_c["ticker"])

    remaining = [c for c in topic_companies if c["ticker"] not in used_tickers]
    pick_k = min(random_n + max(0, top_n - len(selected)), len(remaining))
    for comp in random.sample(remaining, k=pick_k):
        copy_c = dict(comp)
        copy_c["memo"] = f"【日替わり抽出】{copy_c.get('memo', '')}"
        selected.append(copy_c)

    return selected


def main() -> None:
    try:
        import yfinance as yf
    except ImportError:
        print("エラー: yfinance がインストールされていません。`pip install yfinance` を実行してください。")
        raise SystemExit(1)

    all_companies = load_companies(CSV_PATH)
    main_companies = [c for c in all_companies if (c.get("role") or "main") == "main"]
    topic_pool = [c for c in all_companies if c.get("role") == "topic"]

    print(f"大型関連銘柄プール（{len(topic_pool)}社）から本日の注目＋ランダム5社を抽出中...")
    selected_topics = select_daily_topics(topic_pool, yf, top_n=3, random_n=2)
    target_companies = main_companies + selected_topics

    stocks: List[Dict[str, Any]] = []

    for company in target_companies:
        try:
            print(f"取得中: {company['name']} ({company['ticker']})")
            stocks.append(fetch_stock_metrics(company, yf))
        except Exception as exc:
            print(f"警告: {company['name']} の取得に失敗しました ({exc})")
            stocks.append(
                {
                    "category": company["category"],
                    "name": company["name"],
                    "ticker": company["ticker"],
                    "market": company["market"],
                    "currency": company["currency"],
                    "role": company.get("role") or "main",
                    "memo": company.get("memo") or "",
                    "price": None,
                    "changePct": None,
                    "per": None,
                    "pbr": None,
                    "roe": None,
                    "ma25Dev": None,
                    "ma75Dev": None,
                    "signals": [],
                }
            )

    print("市場センチメント指標を取得中: Fear & Greed Index / 日経平均VI")
    sentiment = {
        "fearAndGreed": fetch_fear_and_greed(),
        "nikkeiVi": fetch_nikkei_vi(),
    }

    payload = {
        "isSample": False,
        "updatedAt": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "sentiment": sentiment,
        "stocks": stocks,
    }
    update_dashboard_html(HTML_PATH, payload)
    print(f"完了: {HTML_PATH} を更新しました（{len(stocks)}社）。")


if __name__ == "__main__":
    main()
