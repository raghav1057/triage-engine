import os
import sys
import json
import base64
import re
import email.mime.text as mime_text
from email.errors import HeaderParseError
from email.header import decode_header
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from dotenv import load_dotenv
import gspread
from google.oauth2.service_account import Credentials
from google.oauth2.credentials import Credentials as OAuthCredentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from groq import Groq

load_dotenv()
groq_api_key = os.getenv("GROQ_API_KEY")
groq_client = Groq(api_key=groq_api_key)

WATERMARK_OVERLAP = timedelta(minutes=5)
STATUS_COLUMN = 8
MESSAGE_ID_COLUMN = 9

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]
READ_SCOPES = {
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://mail.google.com/",
}
LABEL_SCOPES = {
    "https://www.googleapis.com/auth/gmail.labels",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://mail.google.com/",
}
SEND_SCOPES = {
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://mail.google.com/",
}

# ---- Groq LLM call ----
ALLOWED_CATEGORIES = {"bug", "praise", "complaint", "other"}
ALLOWED_SENTIMENTS = {"angry", "frustrated", "worried", "neutral", "happy"}
MAX_SUMMARY_LENGTH = 500


def _strip_code_fences(text):
    text = str(text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def normalize_triage_result(result):
    if not isinstance(result, dict):
        result = {}
    category = str(result.get("category", "")).strip().lower()
    if category not in ALLOWED_CATEGORIES:
        category = "other"
    sentiment = str(result.get("sentiment", "")).strip().lower()
    if sentiment not in ALLOWED_SENTIMENTS:
        sentiment = "neutral"
    summary = result.get("summary")
    summary = str(summary).strip() if summary is not None else ""
    if not summary:
        summary = "No summary available."
    summary = summary[:MAX_SUMMARY_LENGTH]
    return {"category": category, "sentiment": sentiment, "summary": summary}


def call_grok(prompt):
    system_instructions = (
        "You are a support ticket triage assistant. "
        "Given a piece of raw customer text, respond with ONLY a JSON object "
        "in this exact format: {\"summary\": \"...\", \"category\": \"bug|praise|complaint|other\", "
        "\"sentiment\": \"angry|frustrated|worried|neutral|happy\"}. "
        "The summary should be one short sentence. "
        "Sentiment reflects the customer's actual emotional tone: "
        "angry for hostile or demanding language, frustrated for annoyed or impatient tone, "
        "worried for anxious or concerned tone, neutral for calm or factual tone, "
        "happy for pleased or appreciative tone. "
        "Do not include any text outside the JSON."
    )
    response = groq_client.chat.completions.create(
        model="openai/gpt-oss-20b",
        messages=[
            {"role": "system", "content": system_instructions},
            {"role": "user", "content": prompt}
        ]
    )
    raw_output = response.choices[0].message.content
    try:
        result = json.loads(_strip_code_fences(raw_output))
        if not isinstance(result, dict):
            raise ValueError("response is not a JSON object")
    except (ValueError, TypeError):
        print(f"WARNING: Groq returned invalid JSON: {raw_output!r}", file=sys.stderr)
        result = {
            "summary": str(raw_output)[:100] if raw_output else "No summary available.",
            "category": "other",
            "sentiment": "neutral",
        }
    return normalize_triage_result(result)

# ---- Gmail auth ----
def _load_gmail_token_data():
    token_env = os.getenv("GMAIL_TOKEN")
    if token_env:
        return json.loads(token_env)
    with open("token.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _validate_gmail_scopes(token_data):
    scopes = token_data.get("scopes") or []
    if isinstance(scopes, str):
        scopes = [scopes]
    granted = set(scopes)
    if not granted:
        return
    missing = []
    if not granted & READ_SCOPES:
        missing.append("read")
    if not granted & LABEL_SCOPES:
        missing.append("modify labels")
    if not granted & SEND_SCOPES:
        missing.append("send")
    if missing:
        raise RuntimeError(
            "GMAIL_TOKEN is missing scopes for " + ", ".join(missing) +
            ". Re-run authorize.py and update the token."
        )


def get_gmail_service():
    token_data = _load_gmail_token_data()
    _validate_gmail_scopes(token_data)
    creds = OAuthCredentials.from_authorized_user_info(token_data, GMAIL_SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        if not os.getenv("GMAIL_TOKEN"):
            with open("token.json", "w", encoding="utf-8") as f:
                f.write(creds.to_json())
    return build("gmail", "v1", credentials=creds)

# ---- Clean email body ----
SIGNOFF_RE = re.compile(
    r"(?i)^(?:(?:--|__+|\*\*+)\s*|"
    r"(?:best\s+)?(?:regards|thanks|thank\s+you|sincerely|cheers)[,.!]?\s*|"
    r"sent\s+from\s+(?:my|mail|outlook|gmail|yahoo|aol|windows)\b.*)\s*$"
)


def clean_email_body(text):
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?m)^\s*>.*\n?", "", text)
    text = re.split(r"(?m)^--\s*$", text, maxsplit=1)[0]
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    signature_start = None
    search_start = max(0, len(lines) - 10)
    for index in range(search_start, len(lines)):
        if SIGNOFF_RE.match(lines[index].strip()):
            signature_start = index
            break
    if signature_start is not None:
        lines = lines[:signature_start]
    while lines and not lines[-1].strip():
        lines.pop()
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    words = text.split()
    if len(words) > 300:
        text = " ".join(words[:300]) + "..."
    return text


class _HTMLTextExtractor(HTMLParser):
    SKIP_TAGS = {"script", "style", "head"}
    BLOCK_TAGS = {
        "br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
        "blockquote", "section", "article", "header", "footer",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
        elif tag in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self.BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data):
        if not self._skip_depth:
            self._parts.append(data)

    def get_text(self):
        return "".join(self._parts)


def html_to_text(html):
    parser = _HTMLTextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return re.sub(r"<[^>]+>", " ", html)
    return parser.get_text()


def decode_mime_header(value):
    if value is None:
        return ""
    text = str(value)
    if "=?" not in text:
        return text
    try:
        parts = decode_header(text)
    except (HeaderParseError, TypeError, ValueError, LookupError):
        return text
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded.append(_decode_bytes(part, charset))
        else:
            decoded.append(part)
    return "".join(decoded)


def _part_charset(part):
    for header in part.get("headers", []) or []:
        if (header.get("name") or "").lower() != "content-type":
            continue
        match = re.search(
            r"charset\s*=\s*[\"']?([^;\"'\s]+)",
            header.get("value") or "",
            re.IGNORECASE,
        )
        if match:
            return match.group(1)
    return None


def _decode_bytes(data, charset=None):
    encodings = [charset] if charset else []
    encodings.extend(["utf-8", "windows-1252", "latin-1"])
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _decode_part(part):
    data = part.get("body", {}).get("data")
    if not data:
        return ""
    try:
        raw = base64.urlsafe_b64decode(data)
    except (TypeError, ValueError):
        return ""
    return _decode_bytes(raw, _part_charset(part))


def extract_body(payload):
    plain_parts = []
    html_parts = []

    def walk(part):
        if not isinstance(part, dict):
            return
        if part.get("filename"):
            return
        mime_type = (part.get("mimeType") or "").lower()
        if mime_type == "text/plain":
            text = _decode_part(part)
            if text.strip():
                plain_parts.append(text)
        elif mime_type == "text/html":
            text = _decode_part(part)
            if text.strip():
                html_parts.append(text)
        for child in part.get("parts", []) or []:
            walk(child)

    walk(payload)
    if plain_parts:
        return "\n\n".join(plain_parts)
    if html_parts:
        return html_to_text("\n\n".join(html_parts))
    return ""

# ---- Fetch new emails since last run ----
def get_new_emails(service, since_timestamp):
    after = max(0, int((since_timestamp - WATERMARK_OVERLAP).timestamp()))
    query = f"after:{after} -label:triaged -from:me"  # Add "-from:me" to exclude emails we sent
    messages = []
    seen_ids = set()
    page_token = None
    while True:
        params = {"userId": "me", "q": query, "maxResults": 500}
        if page_token:
            params["pageToken"] = page_token
        results = service.users().messages().list(**params).execute()
        for msg in results.get("messages", []) or []:
            message_id = msg.get("id")
            if message_id and message_id not in seen_ids:
                seen_ids.add(message_id)
                messages.append(msg)
        page_token = results.get("nextPageToken")
        if not page_token:
            break
    emails = []
    for msg in messages:
        try:
            full = service.users().messages().get(userId="me", id=msg["id"], format="full").execute()
        except HttpError as exc:
            if getattr(exc.resp, "status", None) == 404:
                print(f"WARNING: message {msg['id']} disappeared; skipping.", file=sys.stderr)
                continue
            raise
        payload = full.get("payload", {}) or {}
        headers = {
            header.get("name"): header.get("value")
            for header in payload.get("headers", []) or []
            if header.get("name")
        }
        subject = decode_mime_header(headers.get("Subject")) or "(no subject)"
        sender = decode_mime_header(headers.get("From")) or "(unknown)"
        try:
            body = extract_body(payload)
        except Exception as exc:
            print(f"WARNING: could not extract body for message {msg['id']}: {exc}", file=sys.stderr)
            body = ""
        internal_date_raw = full.get("internalDate")
        internal_date = None
        if internal_date_raw:
            try:
                internal_date = datetime.fromtimestamp(int(internal_date_raw) / 1000, tz=timezone.utc)
            except (TypeError, ValueError, OSError):
                internal_date = None
        emails.append({
            "id": msg["id"],
            "subject": subject,
            "sender": sender,
            "body": clean_email_body(body),
            "internal_date": internal_date,
        })
    return emails

# ---- Compute priority score (lower number = higher priority) ----
PRIORITY_MAP = {
    ("bug", "angry"): 1,
    ("bug", "frustrated"): 2,
    ("bug", "worried"): 3,
    ("complaint", "angry"): 4,
    ("bug", "neutral"): 5,
    ("complaint", "frustrated"): 6,
    ("complaint", "worried"): 7,
    ("complaint", "neutral"): 8,
    ("other", "angry"): 9,
    ("other", "frustrated"): 9,
    ("other", "worried"): 9,
    ("other", "neutral"): 9,
    ("praise", "happy"): 10,
    ("praise", "neutral"): 10,
}

def get_priority(category, sentiment):
    return PRIORITY_MAP.get((category, sentiment), 9)


def _row_number_from_append(response):
    try:
        updated_range = response["updates"]["updatedRange"]
        match = re.search(r"![A-Z]+(\d+)(?::|$)", updated_range)
        return int(match.group(1)) if match else None
    except (KeyError, TypeError, AttributeError, ValueError):
        return None


def append_sheet_row(sheet, email, result):
    priority = get_priority(result["category"], result["sentiment"])
    values = [
        email["sender"],
        email["subject"],
        email["body"][:200],
        result["category"],
        result["sentiment"],
        result["summary"],
        priority,
        "classified",
        email["id"],
        "",
    ]
    response = sheet.append_row(values)
    row_num = _row_number_from_append(response)
    if row_num is None:
        cell = sheet.find(email["id"], in_column=MESSAGE_ID_COLUMN)
        row_num = cell.row if cell else None
    return row_num


def update_status(sheet, row_num, status):
    if row_num is None:
        print("WARNING: could not determine sheet row for status update.")
        return
    sheet.update_cell(row_num, STATUS_COLUMN, status)


def load_sheet_state(sheet):
    state = {}
    rows = sheet.get_all_values()
    for row_num, row in enumerate(rows, start=1):
        if len(row) < MESSAGE_ID_COLUMN:
            continue
        message_id = str(row[MESSAGE_ID_COLUMN - 1]).strip()
        if not message_id:
            continue
        def value(index):
            return str(row[index - 1]).strip() if len(row) >= index else ""
        state[message_id] = {
            "row": row_num,
            "category": value(4).lower(),
            "summary": value(6),
            "status": value(STATUS_COLUMN).lower(),
        }
    return state


def process_email(service, sheet, email, label_id, state):
    message_id = email["id"]
    existing = state.get(message_id)

    if existing and existing["status"] == "processed":
        apply_triaged_label(service, message_id, label_id)
        return

    if existing:
        row_num = existing["row"]
        category = existing["category"]
        summary = existing["summary"]
        status = existing["status"] or "classified"
        if status == "alerted":
            status = "processed"
            update_status(sheet, row_num, status)
            if message_id in state:
                state[message_id]["status"] = status
    else:
        result = call_grok(email["body"] or email["subject"])
        category = result["category"]
        summary = result["summary"]
        row_num = append_sheet_row(sheet, email, result)
        status = "classified"
        if row_num is not None:
            state[message_id] = {
                "row": row_num,
                "category": category,
                "summary": summary,
                "status": status,
            }

    if status == "classified":
        send_alert(service, email["sender"], email["subject"], summary, category)
        status = "alerted"
        update_status(sheet, row_num, status)
        if message_id in state:
            state[message_id]["status"] = status

    if status == "alerted":
        status = "processed"
        update_status(sheet, row_num, status)
        if message_id in state:
            state[message_id]["status"] = status

    apply_triaged_label(service, message_id, label_id)


def compute_watermark(run_started_at, last_run, failed_internal_dates):
    if any(value is None for value in failed_internal_dates):
        return last_run
    if not failed_internal_dates:
        return run_started_at
    return max(last_run, min([run_started_at] + failed_internal_dates))

# ---- Add Gmail label ----
def apply_triaged_label(service, message_id, label_id):
    service.users().messages().modify(
        userId="me",
        id=message_id,
        body={"addLabelIds": [label_id]}
    ).execute()

# ---- Get or create the triaged label ----
def get_or_create_label(service, label_name="triaged"):
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    for label in labels:
        if label["name"].lower() == label_name.lower():
            return label["id"]
    new_label = service.users().labels().create(
        userId="me",
        body={"name": label_name, "labelListVisibility": "labelShow", "messageListVisibility": "show"}
    ).execute()
    return new_label["id"]

# ---- Send category-based alert email ----
def _sanitize_header_value(value, max_length):
    text = str(value if value is not None else "")
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length]


def send_alert(service, sender_email, subject, summary, category):
    category_key = _sanitize_header_value(category, 40).lower() or "other"
    safe_subject = _sanitize_header_value(subject, 200) or "(no subject)"
    env_name = "ALERT_TO_BUG" if category_key == "bug" else "ALERT_TO_OTHER"
    alert_to = _sanitize_header_value(os.getenv(env_name), 1000)
    if not alert_to:
        raise RuntimeError(f"{env_name} is not set")
    if category_key == "bug":
        alert_subject = f"[triage-alert] Bug: {safe_subject}"
    else:
        alert_subject = f"[triage-alert] [{category_key.capitalize()}] {safe_subject}"

    alert_body = f"""A new email has been classified as: {category_key}

From: {sender_email}
Subject: {safe_subject}
Summary: {summary}

Check the triage sheet for full details.
"""
    message = mime_text.MIMEText(alert_body)
    message["to"] = alert_to
    message["subject"] = alert_subject
    encoded = base64.urlsafe_b64encode(message.as_bytes()).decode()
    service.users().messages().send(
        userId="me",
        body={"raw": encoded}
    ).execute()
    print(f"Alert sent to {alert_to} for category: {category_key}")

# ---- Sender blocklist ----
BLOCKED_SENDERS = [
    "no-reply", "noreply", "donotreply", "do-not-reply",
    "notifications", "newsletter", "mailer-daemon",
    "automated", "hello@", "info@",
    "github"  # block GitHub notification emails
]

def is_blocked_sender(sender):
    sender_lower = sender.lower()
    return any(blocked in sender_lower for blocked in BLOCKED_SENDERS)


def is_self_generated_alert(subject):
    return bool(re.search(r"\[triage-alert\]", subject or "", re.IGNORECASE))

# ---- Google Sheets auth ----
SHEETS_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

def get_sheet():
    service_account_env = os.getenv("GOOGLE_SERVICE_ACCOUNT")
    if service_account_env:
        service_account_info = json.loads(service_account_env)
        creds = Credentials.from_service_account_info(service_account_info, scopes=SHEETS_SCOPES)
    else:
        creds = Credentials.from_service_account_file("service-account.json", scopes=SHEETS_SCOPES)
    sheets_client = gspread.authorize(creds)
    return sheets_client.open("triage-engine-input").sheet1


def load_last_run(sheet):
    last_run_raw = sheet.acell("J1").value
    if last_run_raw:
        try:
            last_run = datetime.fromisoformat(last_run_raw)
            if last_run.tzinfo is None:
                last_run = last_run.replace(tzinfo=timezone.utc)
            return last_run.astimezone(timezone.utc)
        except (TypeError, ValueError):
            print(f"WARNING: invalid last-run timestamp {last_run_raw!r}; using 24h lookback.")
    return datetime.now(timezone.utc) - timedelta(hours=24)


def save_last_run(sheet, watermark):
    sheet.update([[watermark.isoformat()]], "J1", raw=True)

# ---- Run Gmail pipeline ----
def main():
    sheet = get_sheet()
    run_started_at = datetime.now(timezone.utc)
    last_run = load_last_run(sheet)
    gmail_service = get_gmail_service()
    label_id = get_or_create_label(gmail_service)
    state = load_sheet_state(sheet)
    emails = get_new_emails(gmail_service, last_run)

    print(f"Found {len(emails)} new emails since {last_run.isoformat()}.")

    processed = 0
    skipped = 0
    failed = 0
    failed_internal_dates = []

    for email in emails:
        try:
            if is_blocked_sender(email["sender"]) or is_self_generated_alert(email["subject"]):
                print(f"Skipped (blocked or self-generated): {email['subject']}")
                apply_triaged_label(gmail_service, email["id"], label_id)
                skipped += 1
                continue

            process_email(gmail_service, sheet, email, label_id, state)
            processed += 1
        except Exception as exc:
            failed += 1
            failed_internal_dates.append(email.get("internal_date"))
            print(f"ERROR processing message {email['id']} ({email['subject']!r}): {exc}", file=sys.stderr)

    watermark = compute_watermark(run_started_at, last_run, failed_internal_dates)
    save_last_run(sheet, watermark)
    print(
        f"Done. processed={processed} skipped={skipped} failed={failed} "
        f"watermark={watermark.isoformat()}"
    )


if __name__ == "__main__":
    main()