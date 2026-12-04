"""Gmail 插件的单次发送交接；本模块不联网、不保管 OAuth 令牌。"""

from dataclasses import dataclass
import json
import os
import uuid

from .formatting import render_html
from .ledger import validate_ledger
from .mail import ConfigError, mailbox, make_message, recipient_key
from .state import StateError


@dataclass(frozen=True, repr=False)
class GmailConfig:
    sender: str
    recipient: str

    @classmethod
    def from_environment(cls):
        required = ("TAROT_MAIL_FROM", "TAROT_MAIL_TO")
        if missing := [name for name in required if not os.environ.get(name)]:
            raise ConfigError("缺少环境变量：" + ", ".join(missing))
        return cls(mailbox(os.environ["TAROT_MAIL_FROM"], "TAROT_MAIL_FROM"),
                   mailbox(os.environ["TAROT_MAIL_TO"], "TAROT_MAIL_TO"))


def _message_payload(snapshot, recipient):
    return {
        "to": recipient,
        "subject": snapshot["subject"],
        "text": snapshot["body"],
        "html": snapshot.get("body_html") or render_html(snapshot["body"]),
    }


def prepare_gmail(store, snapshot, config):
    # 先提交 sending，再向调用方交出正文；中断后不允许重新领取或自动重发。
    attempt_id = uuid.uuid4().hex
    message_id = str(make_message(snapshot, config.sender, config.recipient)["Message-ID"])
    if not store.claim(snapshot["date"], recipient_key(config.recipient), message_id,
                       channel="gmail", attempt_id=attempt_id):
        return {"date": snapshot["date"], "status": "already_sent"}
    return {
        "date": snapshot["date"], "status": "send_required", "attempt_id": attempt_id,
        "expected_sender": config.sender,
        "message": _message_payload(snapshot, config.recipient),
    }


def verify_gmail_handoff(ledger, claimed_ledger, handoff, *, expected_ledger_id, provider_message_id=None):
    validate_ledger(ledger, expected_ledger_id)
    validate_ledger(claimed_ledger, expected_ledger_id)
    if not isinstance(handoff, dict) or handoff.get("status") != "send_required":
        raise StateError("缺少待发送的 Gmail 交接")

    local_date = handoff["date"]
    row = next((record for record in ledger["draws"] if record["local_date"] == local_date), None)
    claimed = next((record for record in claimed_ledger["draws"] if record["local_date"] == local_date), None)
    if row is None or claimed is None:
        raise StateError("账本缺少交接日期的记录")
    if claimed["status"] != "sending" or claimed["provider_message_id"] is not None:
        raise StateError("发送前的账本缺少有效领取记录")

    expected_status = "sending" if provider_message_id is None else "sent"
    if row["status"] != expected_status or row["provider_message_id"] != provider_message_id:
        raise StateError("回读账本的发送状态或 Gmail 回执不一致")
    if any(record["delivery_channel"] != "gmail" or record["attempt_id"] != handoff["attempt_id"]
           for record in (row, claimed)):
        raise StateError("账本的 Gmail 发送尝试与交接不一致")
    if any(row[field] != claimed[field] for field in ("snapshot", "attempts", "message_id", "recipient_hash")):
        raise StateError("回读账本的牌面快照或领取信息发生变化")

    snapshot = json.loads(row["snapshot"])
    message = handoff.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("to"), str):
        raise StateError("Gmail 交接缺少有效的邮件或收件地址")
    recipient = mailbox(message["to"], "Gmail 交接收件地址")
    if row["recipient_hash"] != recipient_key(recipient) or message != _message_payload(snapshot, recipient):
        raise StateError("Gmail 交接的收件地址或正文与账本不一致")
