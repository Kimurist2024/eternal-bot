import os
import re
import logging
import base64
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import anthropic
from dotenv import load_dotenv
from notion_client import Client as NotionClient
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

from google_auth import get_gmail_service, get_calendar_service

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# --- 環境変数 ---
SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")

NOTION_DIARY_DB_ID = os.environ.get("NOTION_DIARY_DB_ID", "28cf9f16-4635-814f-b649-000b96f8e431")
NOTION_TASK_DB_ID = os.environ.get("NOTION_TASK_DB_ID", "246f9f16-4635-802b-8136-000bd7530682")

NOTION_CHANNEL = os.environ.get("NOTION_CHANNEL", "")

JST = timezone(timedelta(hours=9))

# --- クライアント初期化 ---
app = App(token=SLACK_BOT_TOKEN)
claude = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
notion = NotionClient(auth=NOTION_TOKEN) if NOTION_TOKEN else None

conversations: dict[str, list[dict]] = {}


# ============================================================
# Claude 応答
# ============================================================

def get_claude_response(channel: str, user_message: str) -> str:
    if channel not in conversations:
        conversations[channel] = []

    conversations[channel].append({"role": "user", "content": user_message})
    history = conversations[channel][-20:]

    response = claude.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1024,
        system="あなたはSlack上で動作するAIアシスタントです。簡潔で親しみやすい日本語で回答してください。",
        messages=history,
    )

    assistant_message = response.content[0].text
    conversations[channel].append({"role": "assistant", "content": assistant_message})
    return assistant_message


# ============================================================
# Notion ヘルパー
# ============================================================

def fetch_diary_entries(limit: int = 10) -> list[dict]:
    if not notion:
        return []
    results = notion.data_sources.query(
        data_source_id=NOTION_DIARY_DB_ID,
        sorts=[{"property": "日付", "direction": "descending"}],
        page_size=limit,
    )
    entries = []
    for page in results.get("results", []):
        props = page.get("properties", {})
        title_parts = props.get("タイトル", {}).get("title", [])
        title = title_parts[0]["plain_text"] if title_parts else "(無題)"
        date_prop = props.get("日付", {}).get("date")
        date_str = date_prop["start"] if date_prop else "-"
        mood_prop = props.get("mood", {}).get("select")
        mood = mood_prop["name"] if mood_prop else "-"
        entries.append({"title": title, "date": date_str, "mood": mood, "id": page["id"]})
    return entries


def fetch_tasks(status_filter: str | None = None) -> list[dict]:
    if not notion:
        return []
    query_params: dict = {"data_source_id": NOTION_TASK_DB_ID, "page_size": 20}
    if status_filter:
        query_params["filter"] = {"property": "ステータス", "status": {"equals": status_filter}}
    results = notion.data_sources.query(**query_params)
    tasks = []
    for page in results.get("results", []):
        props = page.get("properties", {})
        title_parts = props.get("タスク名", {}).get("title", [])
        title = title_parts[0]["plain_text"] if title_parts else "(無題)"
        status_prop = props.get("ステータス", {}).get("status")
        status = status_prop["name"] if status_prop else "-"
        priority_prop = props.get("優先度", {}).get("select")
        priority = priority_prop["name"] if priority_prop else "-"
        date_prop = props.get("期日", {}).get("date")
        due = date_prop["start"] if date_prop else "-"
        tasks.append({"title": title, "status": status, "priority": priority, "due": due})
    return tasks


def fetch_diary_content(page_id: str) -> str:
    if not notion:
        return ""
    blocks = notion.blocks.children.list(block_id=page_id)
    texts = []
    for block in blocks.get("results", []):
        block_type = block.get("type", "")
        block_data = block.get(block_type, {})
        rich_texts = block_data.get("rich_text", [])
        for rt in rich_texts:
            texts.append(rt.get("plain_text", ""))
    return "\n".join(texts) if texts else "(本文なし)"


def format_diary_for_slack(entries: list[dict]) -> str:
    lines = ["📖 *10年日記 — 最新エントリ*\n"]
    for e in entries:
        mood_display = f" ({e['mood']})" if e["mood"] != "-" else ""
        lines.append(f"• *{e['date']}* — {e['title']}{mood_display}")
    return "\n".join(lines)


def format_tasks_for_slack(tasks: list[dict]) -> str:
    status_emoji = {"未着手": "⬜", "進行中": "🔵", "完了": "✅"}
    lines = ["📋 *タスク一覧*\n"]
    for t in tasks:
        emoji = status_emoji.get(t["status"], "▪️")
        lines.append(f"{emoji} *{t['title']}* | 優先度: {t['priority']} | 期日: {t['due']}")
    return "\n".join(lines)


# ============================================================
# Gmail ヘルパー
# ============================================================

def fetch_emails(query: str = "is:unread", max_results: int = 10) -> list[dict]:
    """Gmailからメールを取得"""
    gmail = get_gmail_service()
    if not gmail:
        return []

    results = gmail.users().messages().list(
        userId="me", q=query, maxResults=max_results
    ).execute()

    messages = results.get("messages", [])
    emails = []

    for msg_info in messages:
        msg = gmail.users().messages().get(
            userId="me", id=msg_info["id"], format="metadata",
            metadataHeaders=["From", "Subject", "Date"],
        ).execute()

        headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
        snippet = msg.get("snippet", "")

        emails.append({
            "id": msg_info["id"],
            "from": headers.get("From", "-"),
            "subject": headers.get("Subject", "(件名なし)"),
            "date": headers.get("Date", "-"),
            "snippet": snippet[:100],
        })

    return emails


def format_emails_for_slack(emails: list[dict], title: str = "📧 *Gmail*") -> str:
    lines = [f"{title}\n"]
    for e in emails:
        sender = e["from"].split("<")[0].strip() if "<" in e["from"] else e["from"]
        lines.append(f"• *{e['subject']}*\n   {sender} — {e['snippet']}...")
    return "\n".join(lines) if emails else f"{title}\n新しいメールはありません。"


# ============================================================
# Google Calendar ヘルパー
# ============================================================

def fetch_calendar_events(days_offset: int = 0, days_range: int = 1) -> list[dict]:
    """Google Calendarからイベントを取得"""
    cal = get_calendar_service()
    if not cal:
        return []

    now = datetime.now(JST)
    start = (now + timedelta(days=days_offset)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days_range)

    events_result = cal.events().list(
        calendarId="primary",
        timeMin=start.isoformat(),
        timeMax=end.isoformat(),
        singleEvents=True,
        orderBy="startTime",
        maxResults=20,
    ).execute()

    events = []
    for event in events_result.get("items", []):
        start_raw = event.get("start", {})
        start_str = start_raw.get("dateTime", start_raw.get("date", "-"))
        # 時刻だけ抽出
        if "T" in start_str:
            try:
                start_dt = datetime.fromisoformat(start_str)
                time_str = start_dt.strftime("%H:%M")
            except ValueError:
                time_str = start_str
        else:
            time_str = "終日"

        events.append({
            "summary": event.get("summary", "(無題)"),
            "time": time_str,
            "location": event.get("location", ""),
        })

    return events


def format_events_for_slack(events: list[dict], date_label: str = "今日") -> str:
    lines = [f"📅 *Google Calendar — {date_label}の予定*\n"]
    if not events:
        lines.append("予定はありません。")
        return "\n".join(lines)
    for e in events:
        location = f" 📍 {e['location']}" if e["location"] else ""
        lines.append(f"• *{e['time']}* — {e['summary']}{location}")
    return "\n".join(lines)


# ============================================================
# /notion コマンド
# ============================================================

@app.command("/notion")
def handle_notion_command(ack, respond, command):
    ack()
    if not notion:
        respond("⚠️ Notion連携が設定されていません。")
        return

    text = (command.get("text") or "").replace("\u3000", " ").strip()
    parts = text.split()

    if not parts:
        respond(
            "使い方:\n"
            "• `/notion 日記` — 最新の日記エントリ\n"
            "• `/notion 日記 5` — 直近5件\n"
            "• `/notion 日記 詳細 1` — 指定番号の本文を表示\n"
            "• `/notion タスク` — タスク一覧\n"
            "• `/notion タスク 未着手` — ステータスで絞り込み"
        )
        return

    try:
        subcommand = parts[0]

        if subcommand == "日記":
            if len(parts) >= 2 and parts[1] == "詳細":
                idx = int(parts[2]) - 1 if len(parts) >= 3 and parts[2].isdigit() else 0
                entries = fetch_diary_entries(limit=idx + 1)
                if idx < len(entries):
                    entry = entries[idx]
                    content = fetch_diary_content(entry["id"])
                    respond(f"📖 *{entry['date']} — {entry['title']}*\n\n{content}")
                else:
                    respond("⚠️ 指定した番号のエントリが見つかりません。")
            else:
                limit = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 10
                entries = fetch_diary_entries(limit=limit)
                if entries:
                    respond(format_diary_for_slack(entries))
                else:
                    respond("日記エントリが見つかりませんでした。")

        elif subcommand == "タスク":
            status_filter = parts[1] if len(parts) >= 2 else None
            tasks = fetch_tasks(status_filter=status_filter)
            if tasks:
                respond(format_tasks_for_slack(tasks))
            else:
                respond("タスクが見つかりませんでした。")

        else:
            respond(f"⚠️ 不明なサブコマンド: `{subcommand}`\n`/notion` でヘルプを表示します。")

    except Exception as e:
        logger.exception("Notionコマンドエラー")
        respond(f"⚠️ エラー: {e}")


# ============================================================
# /bot コマンド — Claude が自然言語で応答
# ============================================================

def gather_context() -> str:
    """Gmail, Calendar, Notion のデータを収集してテキスト化"""
    sections = []

    now = datetime.now(JST)
    sections.append(f"現在: {now.strftime('%Y-%m-%d %H:%M %A')}")

    try:
        emails = fetch_emails("is:unread", max_results=10)
        if emails:
            lines = ["[未読メール]"]
            for e in emails:
                lines.append(f"- 件名: {e['subject']} / 差出人: {e['from']} / 日時: {e['date']} / 冒頭: {e['snippet']}")
            sections.append("\n".join(lines))
        else:
            sections.append("[未読メール] なし")
    except Exception as e:
        sections.append(f"[未読メール] 取得エラー: {e}")

    try:
        events = fetch_calendar_events(days_offset=0, days_range=7)
        if events:
            lines = ["[今週の予定]"]
            for e in events:
                loc = f" (場所: {e['location']})" if e["location"] else ""
                lines.append(f"- {e['time']} {e['summary']}{loc}")
            sections.append("\n".join(lines))
        else:
            sections.append("[今週の予定] なし")
    except Exception as e:
        sections.append(f"[今週の予定] 取得エラー: {e}")

    try:
        open_tasks = fetch_tasks(status_filter="未着手") + fetch_tasks(status_filter="進行中")
        if open_tasks:
            lines = ["[Notionタスク]"]
            for t in open_tasks:
                lines.append(f"- {t['title']} / ステータス: {t['status']} / 優先度: {t['priority']} / 期日: {t['due']}")
            sections.append("\n".join(lines))
        else:
            sections.append("[Notionタスク] 未完了タスクなし")
    except Exception as e:
        sections.append(f"[Notionタスク] 取得エラー: {e}")

    try:
        diary = fetch_diary_entries(limit=3)
        if diary:
            lines = ["[最近の日記]"]
            for d in diary:
                lines.append(f"- {d['date']} {d['title']} (mood: {d['mood']})")
            sections.append("\n".join(lines))
    except Exception:
        pass

    return "\n\n".join(sections)


@app.command("/bot")
def handle_bot_command(ack, respond, command):
    ack()

    text = (command.get("text") or "").replace("\u3000", " ").strip()

    if not text:
        respond(
            "何でも聞いてください！例:\n"
            "• `/bot メールを要約して`\n"
            "• `/bot 今日の予定は？`\n"
            "• `/bot 今週やるべきことを整理して`\n"
            "• `/bot 未読メールで急ぎのものある？`\n"
            "• `/bot 朝のブリーフィングお願い`"
        )
        return

    try:
        context = gather_context()

        response = claude.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=2048,
            system=(
                "あなたはSlack上で動作するパーソナルアシスタントです。\n"
                "ユーザーのGmail、Google Calendar、Notionタスク、日記のデータが以下に提供されます。\n"
                "ユーザーの質問や依頼に対して、このデータをもとに簡潔で親しみやすい日本語で回答してください。\n"
                "Slack向けのフォーマット（*太字*、箇条書き等）を使って読みやすくしてください。\n"
                "データにない情報を聞かれた場合は正直に「その情報はありません」と伝えてください。\n\n"
                f"--- ユーザーのデータ ---\n{context}"
            ),
            messages=[{"role": "user", "content": text}],
        )

        respond(response.content[0].text)

    except Exception as e:
        logger.exception("Botコマンドエラー")
        respond(f"⚠️ エラー: {e}")


# ============================================================
# 定期自動投稿
# ============================================================

def post_daily_summary():
    """毎朝 Gmail + Calendar + Notion をSlackに自動投稿"""
    channel = NOTION_CHANNEL
    if not channel:
        logger.warning("定期投稿スキップ: NOTION_CHANNEL 未設定")
        return

    now = datetime.now(JST)
    sections = [f"🌅 *おはようございます！ — {now.strftime('%Y-%m-%d %A')}*\n"]

    # Calendar
    try:
        events = fetch_calendar_events(days_offset=0, days_range=1)
        sections.append(format_events_for_slack(events, "今日"))
    except Exception:
        logger.exception("定期投稿: Calendar取得エラー")
        sections.append("📅 Calendarの取得に失敗しました。")

    # Gmail
    try:
        emails = fetch_emails("is:unread", max_results=5)
        sections.append(format_emails_for_slack(emails, "📧 *未読メール（最新5件）*"))
    except Exception:
        logger.exception("定期投稿: Gmail取得エラー")
        sections.append("📧 Gmailの取得に失敗しました。")

    # Notion
    try:
        open_tasks = fetch_tasks(status_filter="未着手") + fetch_tasks(status_filter="進行中")
        if open_tasks:
            sections.append(format_tasks_for_slack(open_tasks))
    except Exception:
        logger.exception("定期投稿: Notion取得エラー")

    message = "\n\n".join(sections)

    try:
        app.client.chat_postMessage(channel=channel, text=message)
        logger.info("定期投稿完了: %s", channel)
    except Exception:
        logger.exception("定期投稿に失敗しました")


# ============================================================
# /notion-schedule コマンド
# ============================================================

@app.command("/notion-schedule")
def handle_schedule_command(ack, respond, command):
    ack()
    global NOTION_CHANNEL

    text = (command.get("text") or "").replace("\u3000", " ").strip()
    parts = text.split()

    if not parts:
        respond(
            "使い方:\n"
            "• `/notion-schedule #channel 09:00` — 毎日指定時刻にサマリー投稿\n"
            "• `/notion-schedule stop` — 停止\n"
            "• `/notion-schedule status` — 現在の設定"
        )
        return

    if parts[0] == "status":
        if scheduler.running and scheduler.get_job("daily_summary"):
            job = scheduler.get_job("daily_summary")
            respond(f"✅ 定期投稿 ON\nチャンネル: {NOTION_CHANNEL}\n次回: {job.next_run_time}")
        else:
            respond("⬜ 定期投稿は設定されていません。")
        return

    if parts[0] == "stop":
        if scheduler.get_job("daily_summary"):
            scheduler.remove_job("daily_summary")
            respond("⏹ 定期投稿を停止しました。")
        else:
            respond("定期投稿は設定されていません。")
        return

    channel_match = re.search(r"<#([A-Z0-9]+)\|", parts[0])
    if channel_match:
        NOTION_CHANNEL = channel_match.group(1)
    else:
        NOTION_CHANNEL = parts[0].lstrip("#")

    hour, minute = 9, 0
    if len(parts) >= 2:
        time_match = re.match(r"(\d{1,2}):(\d{2})", parts[1])
        if time_match:
            hour, minute = int(time_match.group(1)), int(time_match.group(2))

    if scheduler.get_job("daily_summary"):
        scheduler.remove_job("daily_summary")

    scheduler.add_job(
        post_daily_summary,
        "cron",
        hour=hour,
        minute=minute,
        timezone=JST,
        id="daily_summary",
    )

    if not scheduler.running:
        scheduler.start()

    respond(f"✅ 毎日 {hour:02d}:{minute:02d} (JST) に <#{NOTION_CHANNEL}> へサマリー投稿します。\n内容: Calendar + Gmail + Notion タスク")


# ============================================================
# メンション & DM ハンドラ
# ============================================================

@app.event("app_mention")
def handle_mention(event, say):
    text = event.get("text", "")
    text = re.sub(r"<@[A-Z0-9]+>", "", text).strip()
    if not text:
        say("何かメッセージを入力してください！")
        return
    response = get_claude_response(event["channel"], text)
    say(response)


@app.event("message")
def handle_dm(event, say):
    if event.get("bot_id"):
        return
    text = event.get("text", "")
    if not text:
        return
    response = get_claude_response(event["channel"], text)
    say(response)


# ============================================================
# 起動
# ============================================================

from apscheduler.schedulers.background import BackgroundScheduler

scheduler = BackgroundScheduler()

if __name__ == "__main__":
    if NOTION_CHANNEL:
        scheduler.add_job(
            post_daily_summary,
            "cron",
            hour=9,
            minute=0,
            timezone=JST,
            id="daily_summary",
        )
        scheduler.start()
        logger.info("定期投稿スケジュール済み: 毎朝 09:00 JST → %s", NOTION_CHANNEL)

    logger.info("⚡ Claude Bot is running!")
    handler = SocketModeHandler(app, SLACK_APP_TOKEN)
    handler.start()
