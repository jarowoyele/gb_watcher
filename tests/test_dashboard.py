"""The review dashboard: auth, the queue, and approving/rejecting."""

import os

import pytest

from gbilewatch.review import dashboard as dash

from conftest import FakeConnector, make_post

TOKEN = "test-token-123"


@pytest.fixture
def client(config, db, pipeline, monkeypatch):
    monkeypatch.setenv("DASHBOARD_TOKEN", TOKEN)
    # dashboard reads the token through config.env, which caches .env loading
    # but always re-reads os.environ, so setenv is enough.
    app = dash.create_app(config, db)
    app.config.update(TESTING=True)

    # Put one real pending draft in the queue.
    pipeline._connectors["youtube"] = FakeConnector(config, [make_post()])
    pipeline.run_cycle("youtube")

    return app.test_client()


def sign_in(client, name="Samuel"):
    return client.post("/login", data={"reviewer": name, "token": TOKEN},
                       follow_redirects=True)


def test_queue_requires_sign_in(client):
    response = client.get("/")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_wrong_token_is_refused(client):
    response = client.post("/login", data={"reviewer": "X", "token": "nope"})
    assert b"not right" in response.data
    assert client.get("/").status_code == 302


def test_sign_in_then_see_the_pending_draft(client, db):
    sign_in(client)
    response = client.get("/")
    assert response.status_code == 200
    assert b"testimony_or_praise" in response.data
    assert b"Approve" in response.data
    # The dry-run banner must be visible so no one mistakes the mode.
    assert b"Dry-run mode" in response.data


def test_approve_moves_the_draft_to_approved(client, db):
    sign_in(client)
    draft_id = db.pending_drafts()[0]["id"]
    response = client.post(
        "/draft/%d" % draft_id,
        data={"action": "approve", "text": "Thank you for sharing that with us."},
        follow_redirects=True,
    )
    assert response.status_code == 200
    row = db.get_draft(draft_id)
    assert row["status"] == "approved"
    assert row["reviewer"] == "Samuel"
    assert row["final_text"] == "Thank you for sharing that with us."


def test_reject_records_the_decision(client, db):
    sign_in(client)
    draft_id = db.pending_drafts()[0]["id"]
    client.post("/draft/%d" % draft_id,
                data={"action": "reject", "note": "too generic"},
                follow_redirects=True)
    row = db.get_draft(draft_id)
    assert row["status"] == "rejected"
    assert row["review_note"] == "too generic"


def test_an_edited_reply_is_still_safety_checked(client, db):
    """A human may reword, but cannot introduce a banned claim."""
    sign_in(client)
    draft_id = db.pending_drafts()[0]["id"]
    response = client.post(
        "/draft/%d" % draft_id,
        data={"action": "approve", "text": "God will heal you of that sickness."},
        follow_redirects=True,
    )
    assert b"fails a check" in response.data
    assert db.get_draft(draft_id)["status"] == "pending"


def test_edit_is_flagged_for_the_quality_gate(client, db):
    sign_in(client)
    draft_id = db.pending_drafts()[0]["id"]
    client.post("/draft/%d" % draft_id,
                data={"action": "approve", "text": "Completely different wording here."},
                follow_redirects=True)
    assert db.get_draft(draft_id)["edited"] == 1


def test_a_draft_cannot_be_decided_twice(client, db):
    sign_in(client)
    draft_id = db.pending_drafts()[0]["id"]
    client.post("/draft/%d" % draft_id, data={"action": "reject"},
                follow_redirects=True)
    response = client.post("/draft/%d" % draft_id,
                           data={"action": "approve", "text": "Thanks."},
                           follow_redirects=True)
    assert b"already" in response.data
    assert db.get_draft(draft_id)["status"] == "rejected"


def test_status_page_shows_autopost_is_off(client):
    sign_in(client)
    response = client.get("/status")
    assert response.status_code == 200
    assert b"every draft needs you" in response.data


def test_activity_and_blocklist_pages_render(client):
    sign_in(client)
    assert client.get("/activity").status_code == 200
    assert client.get("/blocklist").status_code == 200


def test_blocklist_add_withdraws_queued_drafts(client, db):
    sign_in(client)
    client.post("/blocklist/add",
                data={"platform": "youtube", "author_id": "UC_viewer",
                      "author_name": "A Viewer"},
                follow_redirects=True)
    assert db.is_do_not_engage("youtube", "UC_viewer")
    assert db.count_drafts_by_status("pending") == 0


def test_healthz_is_open(client):
    assert client.get("/healthz").status_code == 200
