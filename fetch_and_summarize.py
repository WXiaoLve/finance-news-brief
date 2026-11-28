import os
import json
import sqlite3
import hashlib
import urllib.request
from datetime import datetime, timezone
import feedparser
from google import genai

RSS_FEEDS = {
    "Federal Reserve": "https://www.federalreserve.gov/feeds/press_all.xml",
    "CNBC Top News": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
    "CNBC Tech": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910",
    "Yahoo Finance": "https://feeds.marketwatch.com/marketwatch/topstories/",
    "Apple Newsroom": "https://www.apple.com/newsroom/rss-feed.rss",
}

DB_PATH = "news.db"
BRIEF_OUTPUT_PATH = "latest_brief.json"


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS seen_articles (
            url_hash TEXT PRIMARY KEY,
            title TEXT,
            source TEXT,
            created_at TEXT
        )
    """)
    conn.commit()
    return conn


def fetch_new_articles(conn, max_per_feed=8):
    new_items = []
    cursor = conn.cursor()
    headers = {"User-Agent": "Mozilla/5.0 (FinanceBriefBot/1.0)"}

    for source, url in RSS_FEEDS.items():
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw_xml = resp.read()
            feed = feedparser.parse(raw_xml)
        except Exception as e:
            print(f"[警告] 抓取 {source} 失败: {e}")
            continue

        for entry in feed.entries[:max_per_feed]:
            link = entry.get("link", "").strip()
            title = entry.get("title", "").strip()
            summary = entry.get("summary", "").strip()[:400]
            if not link or not title:
                continue

            url_hash = hashlib.sha256(link.encode("utf-8")).hexdigest()
            cursor.execute("SELECT 1 FROM seen_articles WHERE url_hash = ?", (url_hash,))
            if cursor.fetchone() is None:
                new_items.append({
                    "hash": url_hash,
                    "source": source,
                    "title": title,
                    "summary": summary,
                    "link": link
                })
    return new_items


def mark_as_seen(conn, articles):
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    for item in articles:
        cursor.execute(
            "INSERT OR IGNORE INTO seen_articles (url_hash, title, source, created_at) VALUES (?, ?, ?, ?)",
            (item["hash"], item["title"], item["source"], now)
        )
    conn.commit()


def summarize_with_ai(articles):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    selected = articles[:35]
    raw_text = "\n\n".join([
        f"[{i+1}] 来源: {a['source']}\n标题: {a['title']}\n摘要: {a['summary']}\n链接: {a['link']}"
        for i, a in enumerate(selected)
    ])

    prompt = f"""
你是一名冷静、客观的买方投研助理。请阅读以下最新抓取的权威财经新闻，提炼一份【每日投研事实简报】。
规则：
1. 剔除无实质原因的日常股价涨跌播报、分析师主观喊单、情绪化标题党。
2. 重点保留：美联储政策与宏观数据（通胀/就业/利率）、核心科技与权重股（AAPL、英伟达、微软及纳指成分股）的实质性业务、财报与监管动态。
3. 使用简体中文，排版清爽，不要用复杂的 Markdown 星号符号（因为要直接显示在桌面弹窗里），用【】和数字序号分三部分输出：
   【一、宏观与流动性核心动态】
   【二、科技与重点公司实质进展】
   【三、今日潜在风险或变量】
4. 每条要点保持客观陈述，末尾附上来源名称。

新闻数据：
{raw_text}
"""
    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
    )
    return response.text


def main():
    conn = init_db()
    articles = fetch_new_articles(conn)
    if not articles:
        print("暂无新增新闻。")
        conn.close()
        return

    print(f"抓取到 {len(articles)} 条新资讯，正在生成 AI 简报...")
    brief_text = summarize_with_ai(articles)

    payload = {
        "brief_id": datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S"),
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "article_count": len(articles),
        "content": brief_text
    }
    with open(BRIEF_OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    mark_as_seen(conn, articles)
    conn.close()
    print("已更新 latest_brief.json。")


if __name__ == "__main__":
    main()
