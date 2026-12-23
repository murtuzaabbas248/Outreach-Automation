"""Answering received replies from the dashboard, one or many at a time. Gmail and sending are faked."""
import pytest

from app import db, providers, replies

from .conftest import approve, prepare_and_confirm, set_settings
from .test_replies import msg, sent  # noqa: F401  (fixture)

LONG_ID = "<DB9PR04MB8429" + "A" * 60 + "@DB9PR04MB8429.eurprd04.prod.outlook.com>"


@pytest.fixture
def inbox(sent, client):  # noqa: F811
    """Both contacted sites have replied. Returns (fake gmail, sent rows, notification ids oldest first)."""
    fake, rows = sent
    details = {}
    for i, r in enumerate(rows):
        tid = fake.thread_of(r["provider_message_id"])
        m = {**msg(f"r{i}", r["to_email"], subject=f"Re: Pitch {i}"), "thread_id": tid, "message_id": f"<in{i}@site.com>",
             "references": f"<out{i}@example.org>", "reply_to": ""}
        fake.threads[tid] = [m]
        details[m["id"]] = m
    fake.details = details
    fake.message = lambda mid: details[mid]
    assert replies.check()["replies"] == 2
    with db.transaction() as conn:
        nids = [r["id"] for r in conn.execute("SELECT id FROM notifications WHERE kind='reply' ORDER BY id")]
    return fake, rows, nids


def save(client, *answers):
    r = client.post("/api/replies/drafts", json={"answers": [{"id": i, "body": b} for i, b in answers]})
    assert r.status_code == 200, r.text
    return r.json()


def test_bulk_answers_go_to_each_person_in_their_own_conversation(inbox, client, provider):
    fake, rows, nids = inbox
    r = save(client, (nids[0], "Hello A"), (nids[1], "Hello B"))
    assert len(r["created"]) == 2 and not r["skipped"]
    assert len(provider.sent) == 2                                   # saving sends nothing
    blocked = client.post("/api/send/prepare", json={"ids": r["created"]}).json()
    assert blocked["batch"] is None                                  # not approved yet
    approve(client, r["created"])
    prepare_and_confirm(client, r["created"])
    out = {m["To"]: (m, t) for m, t in zip(provider.sent[2:], provider.threads[2:])}
    assert len(out) == 2
    for i, row in enumerate(rows):
        m, thread = out[row["to_email"]]
        assert m["Subject"] == f"Re: Pitch {i}" and m["In-Reply-To"] == f"<in{i}@site.com>"
        assert m["References"] == f"<out{i}@example.org> <in{i}@site.com>"
        assert thread == fake.thread_of(row["provider_message_id"])
        assert m.get_content().strip() == ["Hello A", "Hello B"][i]
    assert all(x["answered_at"] for x in client.get("/api/notifications").json()["items"] if x["kind"] == "reply")


def test_same_message_is_never_answered_twice(inbox, client, provider):
    _, _, nids = inbox
    first = save(client, (nids[0], "One"))["created"]
    again = save(client, (nids[0], "One, edited"))["created"]
    assert first == again                                            # an unsent answer is replaced
    approve(client, again)
    prepare_and_confirm(client, again)
    assert provider.sent[-1].get_content().strip() == "One, edited"
    r = save(client, (nids[0], "Two"))
    assert not r["created"] and "Already answered" in r["skipped"][0]["reason"]


def test_edit_after_approval_needs_approval_again(inbox, client):
    _, _, nids = inbox
    ids = save(client, (nids[0], "One"))["created"]
    approve(client, ids)
    save(client, (nids[0], "Changed"))
    assert client.post("/api/send/prepare", json={"ids": ids}).json()["batch"] is None


def test_bad_answers_are_skipped_with_a_reason(inbox, client):
    fake, _, nids = inbox
    r = save(client, (nids[0], "  "), (nids[1], "Hi {name}"), (9999, "x"))
    reasons = " | ".join(s["reason"] for s in r["skipped"])
    assert not r["created"] and "empty" in reasons and "{name}" in reasons and "Only received replies" in reasons
    fake.details["r0"]["message_id"] = ""
    assert "same conversation" in save(client, (nids[0], "Hi"))["skipped"][0]["reason"]


def test_reply_to_header_and_colleague_address_are_used(inbox, client, provider):
    fake, _, nids = inbox
    fake.details["r0"]["reply_to"] = "desk@other-domain.com"
    ids = save(client, (nids[0], "Hi"))["created"]
    approve(client, ids)
    prepare_and_confirm(client, ids)
    assert provider.sent[-1]["To"] == "desk@other-domain.com"


def test_opted_out_contact_is_not_answered(inbox, client):
    _, rows, nids = inbox
    ids = save(client, (nids[0], "Hi"))["created"]
    approve(client, ids)
    client.post(f"/api/contacts/{rows[0]['contact_id']}/status", json={"status": "opted_out"})
    assert client.post("/api/send/prepare", json={"ids": ids}).json()["batch"] is None


def test_test_mode_copy_stays_out_of_the_conversation(inbox, client, provider):
    _, _, nids = inbox
    set_settings(test_mode="true")
    ids = save(client, (nids[0], "Hi"))["created"]
    approve(client, ids)
    prepare_and_confirm(client, ids)
    assert provider.sent[-1]["To"] == "me@example.org" and provider.threads[-1] == "" and provider.sent[-1]["In-Reply-To"] is None


def test_long_message_ids_survive_and_gmail_gets_the_thread(monkeypatch):
    import base64

    import googleapiclient.discovery
    m = providers.build_message("Me", "me@example.org", "a@b.com", "Re: Hi", "Line\n" + "word " * 300,
                                in_reply_to=LONG_ID, references=f"<x@y.z> {LONG_ID}")
    seen = {}

    class Svc:
        users = messages = lambda self: self

        def send(self, userId, body):
            seen.update(body)
            return self

        def execute(self, num_retries=0):
            return {"id": "ok"}

    monkeypatch.setattr(providers.GmailProvider, "_credentials", lambda self: None)
    monkeypatch.setattr(googleapiclient.discovery, "build", lambda *a, **k: Svc())
    assert providers.GmailProvider().send(m, thread_id="t9") == "ok" and seen["threadId"] == "t9"
    raw = base64.urlsafe_b64decode(seen["raw"]).decode()
    assert f"In-Reply-To: {LONG_ID}" in raw and f"References: <x@y.z> {LONG_ID}" in raw
    providers.GmailProvider().send(m)


def test_view_offers_greeting_signature_and_saved_answer(inbox, client):
    fake, _, nids = inbox
    fake.full_message = lambda mid: {**fake.details[mid], "text": "Yes, please."}
    save(client, (nids[0], "Draft answer"))
    v = client.get(f"/api/notifications/{nids[0]}/message").json()
    assert v["greeting"].startswith("Hi Editor") and "Test Sender" in v["signature"] and v["answer"]["body"] == "Draft answer"


def test_expired_gmail_login_is_explained(inbox, client, monkeypatch):
    from google.auth.exceptions import RefreshError

    def expired():
        raise RefreshError("invalid_grant")

    monkeypatch.setattr(replies, "get_reader", expired)
    r = client.post("/api/replies/drafts", json={"answers": [{"id": inbox[2][0], "body": "Hi"}]})
    assert r.status_code == 400 and "Reconnect Gmail" in r.json()["detail"]


def test_reply_from_a_deleted_contact_can_be_answered(inbox, client, provider):
    _, rows, nids = inbox
    client.delete(f"/api/contacts/{rows[0]['contact_id']}")
    ids = save(client, (nids[0], "Hi"))["created"]
    assert len(ids) == 1
    approve(client, ids)
    prepare_and_confirm(client, ids)
    assert provider.sent[-1]["To"] == rows[0]["to_email"]


def test_deleted_contact_who_opted_out_is_not_answered_at_another_address(inbox, client):
    fake, rows, nids = inbox
    fake.details["r0"]["reply_to"] = "other@elsewhere.com"
    client.post("/api/suppression", json={"email": rows[0]["to_email"]})
    client.delete(f"/api/contacts/{rows[0]['contact_id']}")
    ids = save(client, (nids[0], "Hi"))["created"]
    approve(client, ids)
    assert client.post("/api/send/prepare", json={"ids": ids}).json()["batch"] is None


def test_unexpected_error_names_the_problem(inbox, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    monkeypatch.setattr(replies, "create_reply_drafts", lambda a: 1 / 0)
    r = TestClient(app, raise_server_exceptions=False).post("/api/replies/drafts", json={"answers": []})
    assert r.status_code == 500 and "ZeroDivisionError" in r.json()["detail"]
