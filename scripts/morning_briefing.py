import os
import json
import requests

from security import (
    safe_exception,
    user_data,
    notification_token,
    valid_watchlist,
    load_users,
    aggregate_watchlists,
    MAX_SUMMARIES_PER_RUN as MAX_PAID_SUMMARIES,
    WorkBudget,
)
import firebase_admin
from firebase_admin import credentials, firestore, messaging
from anthropic import Anthropic
from datetime import UTC, datetime, timedelta

import i18n
import news_sources

FINNHUB_KEY = ""


def get_quote(symbol):
    r = requests.get(
        "https://finnhub.io/api/v1/quote",
        params={"symbol": symbol, "token": FINNHUB_KEY},
        timeout=10,
    )
    d = r.json()
    price = d.get("c") or 0
    # **値が取れない銘柄は落とす。** Finnhubは現行プランで米国株しか返さず、
    # 米国以外は 200 のまま全項目0で返ってくる。そのまま通すと
    # 「7203.T +0.00%」のような中身の無い通知を送ることになる
    if not price:
        return None
    return {"price": price, "change_pct": d.get("dp", 0) or 0}


def get_news(symbol):
    today = datetime.now(UTC).date()
    r = requests.get(
        "https://finnhub.io/api/v1/company-news",
        params={
            "symbol": symbol,
            "from": str(today - timedelta(days=3)),
            "to": str(today),
            "token": FINNHUB_KEY,
        },
        timeout=10,
    )
    data = r.json()
    if not isinstance(data, list):
        return []
    eligible = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("headline", "url")):
            continue
        related_symbols = item.get("related") or ""
        if not isinstance(related_symbols, str):
            continue
        related = {s.strip().upper() for s in related_symbols.split(",") if s.strip()}
        if related and symbol.upper() not in related:
            continue
        eligible.append(item)
    if not eligible:
        return []
    preferred = [item for item in eligible if news_sources.is_allowed(item.get("source"))]
    # The notification opens exactly one article. Give the writer only that source.
    item = (preferred or eligible)[0]
    excerpt = item.get("summary")
    return [{"headline": item["headline"], "url": item["url"], "source": item.get("source") or "",
             "excerpt": excerpt[:350] if isinstance(excerpt, str) else ""}]


def summarize(symbol, quote, article, language_name):
    """通知のリンク先1件と株価から、指定された言語で一文を書く。"""
    news_text = json.dumps({k: article.get(k, "") for k in ("headline", "source", "excerpt")}, ensure_ascii=False)
    if language_name == "Japanese":
        prompt = f"""あなたは株式市場の朝ブリーフィングを書くアナリストです。

銘柄: {symbol}
株価: ${quote['price']}（前日比 {quote['change_pct']:+.2f}%）
リンク先の記事（見出し、配信元、抜粋）:
{news_text}

上記をもとに、日本語で60字以内の一文を書いてください。
対象企業について記事が確認した事実を主体と範囲が分かるように書く。
顧客や自治体による試行・導入を提供企業の売上、利益、需要増減に読み替えない。
具体的な受取企業と金額が明記されても、企業規模との比較や会社開示なしに重要度を断定しない。
見出しと騰落率を組み合わせて値動きの理由を作らない。対象との関係が薄ければ価格の事実だけを書く。本文のみ。"""
    else:
        prompt = f"""You are an analyst writing a one-line morning briefing.

Ticker: {symbol}
Price: ${quote['price']} ({quote['change_pct']:+.2f}% from the previous close)
Linked article (headline, publisher, excerpt):
{news_text}

Write a single sentence in {language_name}, no more than 100 characters.
Report one supported fact and identify the affected party and scope. Customer trials or
adoption do not establish vendor demand, revenue or earnings. Do not infer company-wide
significance without a comparable denominator or issuer disclosure. A quote alongside a
headline does not establish why the shares moved. If the link to the issuer is weak,
report only the price fact. Output the sentence only."""

    res = claude.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=200,
        messages=[{"role": "user", "content": prompt}],
    )
    # 先頭が必ずテキストとは限らないので、テキストのブロックを探して取る。
    # ここで落ちると全員ぶんのブリーフィングが止まる
    for block in res.content:
        if getattr(block, "type", None) == "text":
            return block.text.strip()
    return ""


def main():
    users = load_users(db)
    print(f"ユーザー数: {len(users)}")

    all_symbols = aggregate_watchlists(users, us_only=True)
    print(f"対象銘柄数: {len(all_symbols)}")

    # 株価とニュースは言語に依らないので、銘柄ごとに1回だけ取る
    market = {}
    for sym in all_symbols:
        try:
            q = get_quote(sym)
            if q is None:
                # 米国以外の銘柄。Finnhubが値を返さないため、この銘柄は載せない
                continue
            market[sym] = {"quote": q, "news": get_news(sym)}
        except Exception as e:
            print(f"銘柄データの取得に失敗: {safe_exception(e)}")

    # 要約は (銘柄, 言語) ごとに作る。
    # **使われている言語のぶんだけ作る。** 利用者の大半が日本語なら、
    # 呼び出し回数はこれまでと変わらない
    summaries = {}
    summary_budget = WorkBudget(MAX_PAID_SUMMARIES)
    sent = failed = skipped = 0

    def summary_for(symbol, language_name):
        key = (symbol, language_name)
        if key in summaries:
            return summaries[key]
        entry = market[symbol]
        if not entry["news"] or not summary_budget.take():
            summaries[key] = ""
            return ""
        try:
            text = summarize(
                symbol,
                entry["quote"],
                entry["news"][0],
                language_name,
            )
        except Exception as e:
            print(f"要約に失敗: {safe_exception(e)}")
            text = ""
        summaries[key] = text
        return text

    for u in users:
        data = user_data(u)
        token = notification_token(data)
        watchlist = valid_watchlist(data.get("watchlist"), us_only=True)
        if not token or not watchlist:
            skipped += 1
            continue
        # アプリの通知設定。値が無い利用者は既定でオンとして扱う
        if data.get("notifyMorning", True) is False:
            skipped += 1
            continue

        valid = [s for s in watchlist if s in market]
        if not valid:
            skipped += 1
            continue

        # AIの出力言語。指定が無い利用者は表示言語、それも無ければ日本語
        language_name = i18n.ai_language_name(data)

        lead = max(valid, key=lambda s: abs(market[s]["quote"]["change_pct"]))
        lq = market[lead]["quote"]
        # 件名は銘柄コードと変化率だけなので、言語によらず同じ
        title = f"{lead} {lq['change_pct']:+.1f}%"
        body = summary_for(lead, language_name)
        lead_news = market[lead].get("news") or []
        article_url = lead_news[0]["url"] if body and lead_news else ""
        if not body:
            # 要約が作れなかったときは、事実だけの一文に落とす。
            # 本文が空の通知を送るより、値動きだけでも伝わるほうがよい
            body = i18n.t(
                data,
                f"{lead} は {lq['price']:,.2f} ドル（前日比 {lq['change_pct']:+.2f}%）です。",
                f"{lead} is at ${lq['price']:,.2f} ({lq['change_pct']:+.2f}% from the previous close).",
            )

        try:
            db.collection("briefings").document(u.id).set({
                "createdAt": firestore.SERVER_TIMESTAMP,
                "items": [
                    {
                        "symbol": s,
                        "price": market[s]["quote"]["price"],
                        "changePct": market[s]["quote"]["change_pct"],
                        "summary": summary_for(s, language_name),
                    }
                    for s in valid
                ],
            })
        except Exception as e:
            failed += 1
            print(f"ブリーフィング保存に失敗: {safe_exception(e)}")
            continue

        msg = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            # アプリはこの2つを見てニュースタブと記事を開く。
            # キー名はアプリ側のNotificationRouterと合わせる
            data={"symbol": lead, "url": article_url},
            token=token,
        )
        try:
            messaging.send(msg)
            sent += 1
        except Exception as e:
            failed += 1
            print(f"通知送信失敗: {safe_exception(e)}")

    print(f"送信 {sent} 件 / 失敗 {failed} 件 / スキップ {skipped} 件 / 要約コール {MAX_PAID_SUMMARIES - summary_budget.remaining} 件")


if __name__ == "__main__":
    try:
        FINNHUB_KEY = os.environ["FINNHUB_API_KEY"].strip()
        firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])))
        db = firestore.client()
        claude = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"].strip())
        main()
    except Exception as error:
        print(f"実行に失敗: {safe_exception(error)}")
        raise SystemExit(1) from None
