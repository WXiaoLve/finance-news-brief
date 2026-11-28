import os
import re
import time
import sqlite3
import hashlib
import smtplib
import urllib.request
from email.mime.text import MIMEText
from email.header import Header
from datetime import datetime, timezone
import feedparser
from google import genai

RSS_FEEDS = {
    # 宏观与央行
    "Federal Reserve": "https://www.federalreserve.gov/feeds/press_all.xml",
    "CNBC Economy": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
    # 综合国际与地缘政治
    "BBC World": "https://feeds.bbci.co.uk/news/world/rss.xml",
    "BBC Business": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "NYTimes World": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
    "NPR News": "https://feeds.npr.org/1001/rss.xml",
    # 华尔街市场要闻
    "CNBC Top News": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
    "MarketWatch Top": "https://feeds.marketwatch.com/marketwatch/topstories/",
    # 科技与核心权重股
    "CNBC Tech": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910",
    "BBC Tech": "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "Apple Newsroom": "https://www.apple.com/newsroom/rss-feed.rss",
    "NVIDIA Blog": "https://blogs.nvidia.com/feed/",
}

DB_PATH = "news.db"
MAX_PER_FEED = 25
MAX_AI_ARTICLES = 250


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


def fetch_new_articles(conn, max_per_feed=MAX_PER_FEED):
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
            summary = entry.get("summary", "").strip()[:600]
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


def get_latest_flash_models(client):
    """动态从 Google API 获取当前可用且按版本号降序排列的 Flash 模型列表"""
    excluded_keywords = ("lite", "image", "audio", "tts", "exp", "preview", "001", "8b")
    candidates = []

    try:
        for m in client.models.list():
            name = getattr(m, "name", "") or ""
            short_name = name.replace("models/", "")
            methods = getattr(m, "supported_generation_methods", None) or []

            if "gemini-" not in short_name or "flash" not in short_name:
                continue
            if methods and "generateContent" not in methods:
                continue
            if any(k in short_name for k in excluded_keywords):
                continue

            match = re.search(r"gemini-(\d+(?:\.\d+)?)", short_name)
            version = float(match.group(1)) if match else 0.0
            candidates.append((version, short_name))
    except Exception as e:
        print(f"[警告] 自动获取模型列表失败，使用内置兜底列表: {e}")

    # 按版本号从高到低排序去重
    candidates.sort(key=lambda x: x[0], reverse=True)
    ordered = []
    for _, model_name in candidates:
        if model_name not in ordered:
            ordered.append(model_name)

    # 追加通用别名和已知稳定版本作为最后兜底
    for fallback in ["gemini-flash-latest", "gemini-2.5-flash", "gemini-2.5-flash-lite"]:
        if fallback not in ordered:
            ordered.append(fallback)

    return ordered[:5]


def summarize_with_ai(articles):
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    raw_text = "\n\n".join([
        f"[{i+1}] 来源: {a['source']}\n标题: {a['title']}\n摘要: {a['summary']}\n链接: {a['link']}"
        for i, a in enumerate(articles)
    ])

    prompt = f"""
你是一名冷静、客观的全球宏观与科技投研助理。请阅读以下最新抓取的 {len(articles)} 条国际与财经新闻（包含 BBC、NYT、NPR、美联储、CNBC 等），提炼一份高密度的【每日全球政经与投研简报】。
规则：
1. 自动过滤纯娱乐、体育、地方琐事及无实质原因的日常股价涨跌播报。
2. 对同一事件的多家媒体报道进行合并去重，保留最核心的事实细节与多方视角。
3. 重点保留并按以下四个板块输出（简体中文，排版清爽易读）：
   【一、全球地缘与重大国际动态】（重大国际冲突、外交/关税制裁、关键航道与能源供应链变化）
   【二、美联储与宏观经济风向】（利率决议、通胀/就业数据、央行表态与财政政策）
   【三、科技、AI与核心权重股进展】（苹果、英伟达、微软及大型科技/半导体公司的实质业务、产品与监管动态）
   【四、跨市场联动与潜在风险提示】（上述国际或政策事件可能对美股、大宗商品或汇率带来的传导影响）
4. 每条要点保持客观事实陈述，末尾附上来源名称与原始链接。

新闻数据：
{raw_text}
"""
    models_to_try = get_latest_flash_models(client)
    print(f"自动匹配到的候选模型队列: {models_to_try}")

    last_err = None
    for model_name in models_to_try:
        for attempt in range(2):
            try:
                print(f"正在调用模型 {model_name} (第 {attempt + 1} 次尝试)...")
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                return response.text
            except Exception as e:
                last_err = e
                print(f"[警告] {model_name} 暂不可用 ({e})，等待 5 秒后重试或切换下一个模型...")
                time.sleep(5)
    raise last_err


def send_email(subject, body_text):
    sender = os.environ["GMAIL_ADDRESS"]
    app_password = os.environ["GMAIL_APP_PASSWORD"]
    receiver = os.environ.get("RECEIVER_EMAIL", sender)

    msg = MIMEText(body_text, "plain", "utf-8")
    msg["From"] = f"Global Brief Bot <{sender}>"
    msg["To"] = receiver
    msg["Subject"] = Header(subject, "utf-8")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, app_password)
        server.sendmail(sender, [receiver], msg.as_string())


def main():
    conn = init_db()
    articles = fetch_new_articles(conn)
    if not articles:
        print("暂无新增新闻，跳过发送。")
        conn.close()
        return

    selected = articles[:MAX_AI_ARTICLES]
    print(f"抓取到 {len(articles)} 条新资讯，正在全量分析前 {len(selected)} 条...")
    brief_text = summarize_with_ai(selected)

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    subject = f"🌍 每日全球政经与投研简报 ({today_str} | {len(selected)}条增量)"
    send_email(subject, brief_text)

    mark_as_seen(conn, selected)
    conn.close()
    print("邮件发送成功，去重库已更新。")


if __name__ == "__main__":
    main()
