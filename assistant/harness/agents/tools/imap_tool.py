"""
IMAPTool — 封装 163 IMAP 读信及草稿操作。

163 邮箱特殊处理：
  1. 登录后必须发 IMAP ID 命令，否则 SELECT/SEARCH 被拒（Unsafe Login）
  2. imaplib 不内置 ID 命令，需要手动注册到 Commands 字典
"""

import email as email_lib
import email.utils
import imaplib
import logging
import os
from email.header import decode_header, make_header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

log = logging.getLogger(__name__)

IMAP_HOST = "imap.163.com"
IMAP_PORT = 993


class IMAPTool:

    def __init__(self, host: str = IMAP_HOST, port: int = IMAP_PORT):
        self.host = host
        self.port = port

    # ── 连接 ─────────────────────────────────────────────

    def _connect(self) -> imaplib.IMAP4_SSL:
        conn = imaplib.IMAP4_SSL(self.host, self.port)
        conn.login(os.environ["EMAIL_USER"], os.environ["EMAIL_PASS"])
        # 163 要求 IMAP ID 命令
        if "ID" not in imaplib.Commands:
            imaplib.Commands["ID"] = ("NONAUTH", "AUTH", "SELECTED")
        try:
            conn._simple_command("ID", '("name" "NeilAssistant" "version" "1.0")')
        except Exception as e:
            log.warning(f"[imap] ID 命令失败（非 163 服务器？）: {e}")
        return conn

    # ── 解码工具 ─────────────────────────────────────────

    @staticmethod
    def _decode(value) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return str(make_header(decode_header(value)))

    @staticmethod
    def _extract_body(msg) -> str:
        plain, html = "", ""
        if msg.is_multipart():
            for part in msg.walk():
                if part.get("Content-Disposition"):
                    continue
                ct = part.get_content_type()
                if ct == "text/plain" and not plain:
                    charset = part.get_content_charset() or "utf-8"
                    plain = part.get_payload(decode=True).decode(charset, errors="replace")
                elif ct == "text/html" and not html:
                    charset = part.get_content_charset() or "utf-8"
                    html = part.get_payload(decode=True).decode(charset, errors="replace")
        else:
            charset = msg.get_content_charset() or "utf-8"
            plain = msg.get_payload(decode=True).decode(charset, errors="replace")

        if plain.strip():
            return plain
        if html.strip():
            from bs4 import BeautifulSoup
            return BeautifulSoup(html, "html.parser").get_text(separator="\n", strip=True)
        return ""

    # ── 读邮件 ───────────────────────────────────────────

    def fetch_unseen(self, limit: int = 10) -> list[dict]:
        """拉取未读邮件，返回 [{uid, subject, sender, body}, ...]。"""
        conn = self._connect()
        try:
            conn.select("INBOX")
            _, data = conn.uid("SEARCH", None, "UNSEEN")
            uids = data[0].split()[:limit]
            emails = []
            for uid in uids:
                _, msg_data = conn.uid("FETCH", uid, "(RFC822)")
                msg = email_lib.message_from_bytes(msg_data[0][1])
                sender_raw = self._decode(msg.get("From", ""))
                to_addr = sender_raw
                if "<" in sender_raw and ">" in sender_raw:
                    to_addr = sender_raw[sender_raw.index("<") + 1: sender_raw.index(">")]
                emails.append({
                    "uid": uid.decode(),
                    "subject": self._decode(msg.get("Subject", "")),
                    "sender": to_addr,
                    "body": self._extract_body(msg),
                })
            return emails
        finally:
            conn.logout()

    def count_unseen(self) -> int:
        """返回收件箱未读邮件数量。"""
        conn = self._connect()
        try:
            conn.select("INBOX")
            _, data = conn.uid("SEARCH", None, "UNSEEN")
            return len(data[0].split()) if data[0] else 0
        finally:
            conn.logout()

    # ── 写操作 ───────────────────────────────────────────

    def mark_read(self, uid: str) -> None:
        conn = self._connect()
        try:
            conn.select("INBOX")
            conn.uid("STORE", uid, "+FLAGS", "\\Seen")
        finally:
            conn.logout()

    def save_draft(self, to: str, subject: str, body: str) -> None:
        """保存草稿（完整 RFC822 邮件）。"""
        from harness.agents.tools.smtp_tool import SMTPTool
        sender = os.environ["EMAIL_USER"]
        subj = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        msg = MIMEMultipart("alternative")
        msg["From"] = sender
        msg["To"] = to
        msg["Subject"] = subj
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(SMTPTool._text_to_html(body), "html", "utf-8"))

        conn = self._connect()
        try:
            conn.append("Drafts", "\\Draft", None, msg.as_bytes())
        finally:
            conn.logout()

    def save_draft_and_mark_read(self, uid: str, to: str, subject: str, body: str) -> None:
        """在同一个 IMAP session 内完成 append + flag，避免跨连接重复处理。"""
        from harness.agents.tools.smtp_tool import SMTPTool
        sender = os.environ["EMAIL_USER"]
        subj = subject if subject.lower().startswith("re:") else f"Re: {subject}"
        msg = MIMEMultipart("alternative")
        msg["From"] = sender
        msg["To"] = to
        msg["Subject"] = subj
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg.attach(MIMEText(body, "plain", "utf-8"))
        msg.attach(MIMEText(SMTPTool._text_to_html(body), "html", "utf-8"))

        conn = self._connect()
        try:
            conn.append("Drafts", "\\Draft", None, msg.as_bytes())
            conn.select("INBOX")
            conn.uid("STORE", uid, "+FLAGS", "\\Seen")
        finally:
            conn.logout()
