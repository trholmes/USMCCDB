"""API tests against a real PostgreSQL (needs TEST_DATABASE_URL pointing at a
dedicated, disposable database — the suite DROPS ALL TABLES in it). Skipped
automatically when no test database is configured.

Run inside the stack, against a separate test database on the compose db:
    docker compose exec db psql -U usmccdb -c "CREATE DATABASE usmccdb_test"
    docker compose exec backend sh -c \
        'TEST_DATABASE_URL=$(echo $DATABASE_URL | sed "s|/[^/]*$|/usmccdb_test|") pytest -q'

Never point TEST_DATABASE_URL at the live database; the fixture below refuses
to run against a database that carries an alembic stamp for exactly that
reason.
"""

import os
from datetime import date

import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")

if TEST_DB:
    os.environ["DATABASE_URL"] = TEST_DB
    os.environ["SECRET_KEY"] = "test-secret"
    os.environ["BOOTSTRAP_ADMIN_USERNAME"] = "testadmin"
    os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "testadmin-pw"
    # Enable email composition; tests monkeypatch delivery, and any
    # unpatched send fails fast against the invalid host and is logged.
    os.environ["SMTP_HOST"] = "smtp.test.invalid"
    os.environ["CONTACT_EMAIL"] = "office@example.edu"
    # Enable the ORCID endpoints; tests monkeypatch the code exchange.
    os.environ["ORCID_CLIENT_ID"] = "test-client"
    os.environ["ORCID_CLIENT_SECRET"] = "test-secret"
    # Every request here comes from the same TestClient address; the
    # dedicated rate-limit tests dial these back down on the live limiters.
    os.environ["LOGIN_RATE_LIMIT"] = "100000"
    os.environ["REGISTRATION_RATE_LIMIT"] = "100000"

    from fastapi.testclient import TestClient

    from app.db import Base, engine
    from app.main import app


@pytest.fixture(scope="module")
def client():
    from sqlalchemy import inspect, text

    # This fixture wipes every table in the target database. Deployed
    # databases get their schema from `alembic upgrade` and therefore carry an
    # alembic_version stamp; a test database created empty (schema comes from
    # create_all below) never does. Refuse the stamped ones so a mistaken
    # TEST_DATABASE_URL=$DATABASE_URL cannot destroy live data.
    if inspect(engine).has_table("alembic_version"):
        pytest.exit(
            "TEST_DATABASE_URL points at a migrated (live?) database and the "
            "test suite would drop all of its tables. Point it at a dedicated "
            "empty database instead, e.g.:\n"
            '  docker compose exec db psql -U usmccdb -c "CREATE DATABASE usmccdb_test"\n'
            "  docker compose exec backend sh -c "
            "'TEST_DATABASE_URL=$(echo $DATABASE_URL | sed \"s|/[^/]*$|/usmccdb_test|\") pytest -q'",
            returncode=1,
        )
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
        conn.commit()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with TestClient(app) as c:  # lifespan runs → bootstrap admin created
        yield c
    Base.metadata.drop_all(engine)


@pytest.fixture(scope="module")
def admin(client):
    resp = client.post(
        "/api/v1/auth/login", json={"username": "testadmin", "password": "testadmin-pw"}
    )
    assert resp.status_code == 200, resp.text
    return client  # cookie persists on the client


def test_health(client):
    assert client.get("/api/v1/health").json() == {"status": "ok"}


def test_startup_refuses_placeholder_secrets(monkeypatch):
    """cp .env.example .env must not yield a bootable app with known secrets
    (issue #59): lifespan refuses placeholder/empty SECRET_KEY and the
    'change-me' bootstrap admin password."""
    from app.config import get_settings

    try:
        for bad in ("change-me-openssl-rand-hex-32", "dev-only-change-me", "  "):
            monkeypatch.setenv("SECRET_KEY", bad)
            get_settings.cache_clear()
            with pytest.raises(RuntimeError, match="SECRET_KEY"):
                with TestClient(app):
                    pass

        monkeypatch.setenv("SECRET_KEY", "test-secret")
        monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "change-me")
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_PASSWORD"):
            with TestClient(app):
                pass
    finally:
        # monkeypatch restores the env after this; drop the poisoned cache so
        # later tests re-read the real test settings.
        get_settings.cache_clear()


def test_me_requires_auth(client):
    fresh = TestClient(app)
    assert fresh.get("/api/v1/auth/me").status_code == 401


def test_register_and_approve_flow(admin):
    # Public registration.
    resp = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Priya",
            "middle_name": "R.",
            "family_name": "Kumar",
            "email": "priya@example.edu",
            "career_stage": "postdoc",
            "institution_name": "Test University",
            "institution_is_us": True,
            "is_voting": True,
        },
    )
    assert resp.status_code == 201, resp.text
    pid = resp.json()["id"]
    assert resp.json()["status"] == "pending"

    # Office approves.
    resp = admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "active"

    # Audit trail recorded both transitions.
    events = admin.get(f"/api/v1/people/{pid}/events").json()
    assert [e["to_status"] for e in events] == ["pending", "active"]

    # The initial affiliation records the stage given at registration.
    person = admin.get(f"/api/v1/people/{pid}").json()
    assert person["affiliations"][0]["career_stage"] == "postdoc"
    assert person["middle_name"] == "R."


def test_registration_confirmations(admin):
    """Students must confirm advisor approval; everyone is asked whether their
    name and photo may go on the public people page, and may change that
    answer later on their own profile."""
    base = {
        "given_name": "Stu",
        "family_name": "Dent",
        "email": "stu.dent@example.edu",
        "career_stage": "grad",
    }
    # A student registration without the advisor confirmation is refused…
    r = admin.post("/api/v1/people/register", json=base)
    assert r.status_code == 422
    assert "advisor" in r.json()["detail"].lower()
    assert all(p["email"] != base["email"] for p in admin.get("/api/v1/people").json())
    # …and goes through once confirmed; both answers are recorded.
    r = admin.post(
        "/api/v1/people/register",
        json={**base, "advisor_approved": True, "public_listing_consent": True},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    person = admin.get(f"/api/v1/people/{pid}").json()
    assert person["advisor_approved"] is True
    assert person["public_listing_consent"] is True

    # Non-students need no advisor confirmation; consent defaults to no.
    r = admin.post(
        "/api/v1/people/register",
        json={**base, "email": "post.doc@example.edu", "career_stage": "postdoc"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "pending"
    other = admin.get(f"/api/v1/people/{r.json()['id']}").json()
    assert other["advisor_approved"] is False
    assert other["public_listing_consent"] is False

    # The member may withdraw (or give) the listing consent on their profile,
    # but the advisor confirmation is not theirs to edit afterwards.
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
    admin.post(
        "/api/v1/auth/users",
        json={"username": "stu", "password": "pw-stu-1234", "role": "member", "person_id": pid},
    )
    member = TestClient(app)
    assert member.post(
        "/api/v1/auth/login", json={"username": "stu", "password": "pw-stu-1234"}
    ).status_code == 200
    r = member.patch(f"/api/v1/people/{pid}", json={"public_listing_consent": False})
    assert r.status_code == 200, r.text
    assert r.json()["public_listing_consent"] is False
    assert member.patch(f"/api/v1/people/{pid}", json={"advisor_approved": False}).status_code == 403
    assert member.patch(f"/api/v1/people/{pid}", json={"public_listing_consent": None}).status_code == 422


def test_admin_deletes_person(admin):
    """An admin may delete a record outright — pending or approved — taking a
    member-role login with it; nobody else may, and not their own record."""
    inst = admin.post("/api/v1/institutions", json={"name": "Del U"}).json()
    # A pending registration with a member login (as an ORCID sign-in makes).
    pending = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Spam", "family_name": "Bot", "email": "spam.bot@example.edu"},
    ).json()
    uid = admin.post(
        "/api/v1/auth/users",
        json={"username": "spambot", "password": "pw-spam-1234", "role": "member",
              "person_id": pending["id"]},
    ).json()["id"]
    # A member may not delete anyone.
    member, mid = _linked_member(admin, given="Mem", family="Ber", email="mem.ber@example.edu")
    assert member.delete(f"/api/v1/people/{pending['id']}").status_code == 403
    assert member.delete(f"/api/v1/people/{mid}").status_code == 403

    assert admin.delete(f"/api/v1/people/{pending['id']}").status_code == 204
    assert admin.get(f"/api/v1/people/{pending['id']}").status_code == 404
    assert all(u["id"] != uid for u in admin.get("/api/v1/auth/users").json())

    # An approved member with history can be deleted after the fact too.
    assert admin.post(
        f"/api/v1/people/{mid}/affiliations",
        json={"institution_id": inst["id"], "is_primary": True, "start_date": "2025-01-01"},
    ).status_code == 201
    assert admin.delete(f"/api/v1/people/{mid}").status_code == 204
    assert admin.get(f"/api/v1/people/{mid}").status_code == 404
    assert member.get("/api/v1/auth/me").status_code in (401, 403)

    # An office login linked to the record is kept, just unlinked…
    staff_pid = _active_person(admin, given="Off", family="Icer", email="off.icer@example.edu")
    staff_uid = admin.post(
        "/api/v1/auth/users",
        json={"username": "officer", "password": "pw-off-1234", "role": "office",
              "person_id": staff_pid},
    ).json()["id"]
    assert admin.delete(f"/api/v1/people/{staff_pid}").status_code == 204
    kept = [u for u in admin.get("/api/v1/auth/users").json() if u["id"] == staff_uid]
    assert kept and kept[0]["person_id"] is None

    # …and an admin cannot delete their own record.
    me = admin.get("/api/v1/auth/me").json()
    own = _active_person(admin, given="Ad", family="Min", email="ad.min@example.edu")
    admin.patch(f"/api/v1/auth/users/{me['user']['id']}", json={"person_id": own})
    assert admin.delete(f"/api/v1/people/{own}").status_code == 400
    assert admin.get(f"/api/v1/people/{own}").status_code == 200
    # Leave the admin login unlinked again (later tests assume it has no
    # person record), then the record can go.
    admin.patch(f"/api/v1/auth/users/{me['user']['id']}", json={"person_id": None})
    assert admin.delete(f"/api/v1/people/{own}").status_code == 204


def test_author_list_generation(admin):
    # Institution with a formal address.
    inst = admin.post(
        "/api/v1/institutions",
        json={"name": "Univ One", "short_name": "U1", "latex_address": "Univ One, TN, USA"},
    ).json()

    # Two people, alphabetically tricky (accent should not matter).
    p1 = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Zoe", "family_name": "Ábel", "email": "zoe@example.edu"},
    ).json()
    p2 = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Al", "family_name": "Baker", "email": "al@example.edu"},
    ).json()

    for pid in (p1["id"], p2["id"]):
        admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})
        r = admin.post(
            f"/api/v1/people/{pid}/affiliations",
            json={"institution_id": inst["id"], "is_primary": True, "start_date": "2025-01-01"},
        )
        assert r.status_code == 201, r.text
        r = admin.post(
            f"/api/v1/people/{pid}/author-periods", json={"start_date": "2025-06-01"}
        )
        assert r.status_code == 201, r.text

    # Overlapping author period must be rejected.
    r = admin.post(
        f"/api/v1/people/{p1['id']}/author-periods", json={"start_date": "2026-01-01"}
    )
    assert r.status_code == 409

    # Preview: Ábel sorts before Baker despite the accent.
    snap = admin.post(
        "/api/v1/author-lists/preview", json={"cutoff_date": "2026-07-01"}
    ).json()
    names = [a["family_name"] for a in snap["authors"]]
    assert names.index("Ábel") < names.index("Baker")

    # Cutoff before the periods start → nobody.
    early = admin.post(
        "/api/v1/author-lists/preview", json={"cutoff_date": "2025-01-15"}
    ).json()
    assert early["authors"] == []

    # Full flow via a publication + exports.
    pub = admin.post("/api/v1/publications", json={"title": "First USMCC Paper"}).json()
    alist = admin.post(
        f"/api/v1/publications/{pub['id']}/author-list",
        json={"cutoff_date": "2026-07-01"},
    ).json()
    assert len(alist["snapshot"]["authors"]) >= 2

    tex = admin.get(f"/api/v1/author-lists/{alist['id']}/export?format=tex")
    assert tex.status_code == 200
    assert "\\author[" in tex.text
    xml = admin.get(f"/api/v1/author-lists/{alist['id']}/export?format=xml")
    assert "<collaborationauthorlist" in xml.text


def test_author_list_dedup_and_missing_affiliation_warning(admin):
    inst = admin.post(
        "/api/v1/institutions",
        json={"name": "Dup University", "latex_address": "Dup University, USA"},
    ).json()

    # Two overlapping affiliation rows at the same institution (possible via
    # office add_affiliation or importer re-runs) must yield one id, not two.
    dup = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Dee", "family_name": "Dupe", "email": "dee.dupe@example.edu"},
    ).json()
    admin.post(f"/api/v1/people/{dup['id']}/status", json={"status": "active"})
    r = admin.post(
        f"/api/v1/people/{dup['id']}/affiliations",
        json={"institution_id": inst["id"], "is_primary": True, "start_date": "2025-01-01"},
    )
    assert r.status_code == 201, r.text
    r = admin.post(
        f"/api/v1/people/{dup['id']}/affiliations",
        json={
            "institution_id": inst["id"],
            "is_primary": False,
            "start_date": "2025-06-01",
            "end_date": "2027-01-01",
        },
    )
    assert r.status_code == 201, r.text
    admin.post(f"/api/v1/people/{dup['id']}/author-periods", json={"start_date": "2025-01-01"})

    # An active author period but no affiliation on the cutoff date.
    gap = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Gale", "family_name": "Gapp", "email": "gale.gapp@example.edu"},
    ).json()
    admin.post(f"/api/v1/people/{gap['id']}/status", json={"status": "active"})
    admin.post(f"/api/v1/people/{gap['id']}/author-periods", json={"start_date": "2025-01-01"})

    snap = admin.post(
        "/api/v1/author-lists/preview", json={"cutoff_date": "2026-06-01"}
    ).json()

    dup_row = next(a for a in snap["authors"] if a["person_id"] == dup["id"])
    assert dup_row["institution_ids"] == [inst["id"]]

    gap_row = next(a for a in snap["authors"] if a["person_id"] == gap["id"])
    assert gap_row["institution_ids"] == []
    assert any("Gale Gapp" in w for w in snap["warnings"])
    assert not any("Dee Dupe" in w for w in snap["warnings"])


def test_member_cannot_do_office_things(admin):
    # Create a plain member account.
    r = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "plainmember",
            "password": "member-pw-123",
            "role": "member",
            "person_id": _active_person(
                admin, given="Plain", family="Member", email="plain.member@example.edu"
            ),
        },
    )
    assert r.status_code == 201, r.text

    member = TestClient(app)
    assert (
        member.post(
            "/api/v1/auth/login", json={"username": "plainmember", "password": "member-pw-123"}
        ).status_code
        == 200
    )
    # Directory is visible…
    assert member.get("/api/v1/people").status_code == 200
    # …but office/admin actions are forbidden.
    somebody = _active_person(admin, given="Some", family="Body", email="some.body@example.edu")
    assert member.post(f"/api/v1/people/{somebody}/status", json={"status": "inactive"}).status_code == 403
    assert member.post("/api/v1/institutions", json={"name": "Nope U"}).status_code == 403
    assert member.get("/api/v1/auth/users").status_code == 403


def _active_person(admin, *, given, family, email):
    """Create an approved (active) person and return their id — a member-role
    login needs one to get past the membership gate."""
    person = admin.post(
        "/api/v1/people/register",
        json={"given_name": given, "family_name": family, "email": email},
    ).json()
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "active"})
    return person["id"]


def _linked_member(admin, *, given, family, email, career_stage="postdoc"):
    """Create an active person + a member account linked to them, and return a
    logged-in TestClient plus the person id."""
    person = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": given,
            "family_name": family,
            "email": email,
            "career_stage": career_stage,
            # Student registrations require the advisor confirmation.
            "advisor_approved": career_stage in ("grad", "undergrad"),
        },
    ).json()
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "active"})
    uname = email.split("@")[0]
    r = admin.post(
        "/api/v1/auth/users",
        json={
            "username": uname,
            "password": "member-pw-123",
            "role": "member",
            "person_id": person["id"],
        },
    )
    assert r.status_code == 201, r.text
    c = TestClient(app)
    assert c.post(
        "/api/v1/auth/login", json={"username": uname, "password": "member-pw-123"}
    ).status_code == 200
    return c, person["id"]


def test_member_self_status_change_with_effective_date(admin):
    member, pid = _linked_member(
        admin, given="Sam", family="Self", email="sam.self@example.edu"
    )

    # A member may step back as of a date they enter; history records it.
    r = member.post(
        f"/api/v1/people/{pid}/status",
        json={"status": "inactive", "effective_date": "2026-03-15"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "inactive"

    events = member.get(f"/api/v1/people/{pid}/events").json()
    last = events[-1]
    assert last["to_status"] == "inactive"
    assert last["effective_date"] == "2026-03-15"

    # Members cannot self-assign moderation states.
    assert member.post(f"/api/v1/people/{pid}/status", json={"status": "rejected"}).status_code == 403
    assert member.post(f"/api/v1/people/{pid}/status", json={"status": "pending"}).status_code == 403


def test_member_self_institution_move_keeps_history(admin):
    member, pid = _linked_member(
        admin, given="Ida", family="Inst", email="ida.inst@example.edu"
    )
    a = admin.post("/api/v1/institutions", json={"name": "Alpha University"}).json()
    b = admin.post("/api/v1/institutions", json={"name": "Beta Institute"}).json()

    # Start at Alpha.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2025-01-01"},
    ).status_code == 201

    # Move to Beta as of a later date — history is preserved.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": b["id"], "start_date": "2026-06-01"},
    ).status_code == 201

    person = member.get(f"/api/v1/people/{pid}").json()
    affils = sorted(person["affiliations"], key=lambda x: x["start_date"])
    assert [x["institution"]["name"] for x in affils] == ["Alpha University", "Beta Institute"]
    # The old affiliation ends ON the move date (issue #67) — ranges are
    # inclusive on both ends, so the person carries both affiliations on the
    # transition day.
    assert affils[0]["end_date"] == "2026-06-01"
    assert affils[1]["end_date"] is None  # new one is open

    # An author list cut exactly on the move date shows both institutions;
    # cut the day after, only the new one.
    for inst_id in (a["id"], b["id"]):
        admin.patch(f"/api/v1/institutions/{inst_id}", json={"latex_address": "addr"})
    admin.post(f"/api/v1/people/{pid}/author-periods", json={"start_date": "2025-01-01"})
    snap = admin.post(
        "/api/v1/author-lists/preview", json={"cutoff_date": "2026-06-01"}
    ).json()
    row = next(x for x in snap["authors"] if x["person_id"] == pid)
    assert row["institution_ids"] == [a["id"], b["id"]]
    snap = admin.post(
        "/api/v1/author-lists/preview", json={"cutoff_date": "2026-06-02"}
    ).json()
    row = next(x for x in snap["authors"] if x["person_id"] == pid)
    assert row["institution_ids"] == [b["id"]]

    # Backdating before the current start is rejected; future dates are
    # rejected; no cross-profile moves.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2025-01-01"},
    ).status_code == 400
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2199-01-01"},
    ).status_code == 422
    other = admin.get("/api/v1/people").json()[0]["id"]
    if other != pid:
        assert member.post(
            f"/api/v1/people/{other}/institution",
            json={"institution_id": a["id"], "start_date": "2026-01-01"},
        ).status_code == 403

    # A same-day move is a correction: the superseded row is dropped rather
    # than left as a one-day affiliation.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2026-06-01"},
    ).status_code == 201
    person = member.get(f"/api/v1/people/{pid}").json()
    open_affils = [x for x in person["affiliations"] if x["end_date"] is None]
    assert len(open_affils) == 1 and open_affils[0]["institution"]["id"] == a["id"]
    assert all(x["institution"]["id"] != b["id"] for x in person["affiliations"])


def test_member_institution_move_needs_confirmation(admin, monkeypatch):
    """A member's own institution move is applied immediately but mailed to
    the office and flagged on the Alerts page until the office confirms it;
    an office-made move needs neither."""
    import app.services.email as email_mod

    from app.config import get_settings

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    monkeypatch.setenv("ADMIN_EMAIL", "db-admins@example.edu")
    get_settings.cache_clear()
    try:
        member, pid = _linked_member(
            admin, given="Mona", family="Mover", email="mona.mover@example.edu"
        )
        a = admin.post("/api/v1/institutions", json={"name": "Gamma University"}).json()
        b = admin.post("/api/v1/institutions", json={"name": "Delta Institute"}).json()

        # An office-made placement raises no flag and sends no mail.
        sent.clear()
        assert admin.post(
            f"/api/v1/people/{pid}/institution",
            json={"institution_id": a["id"], "start_date": "2025-01-01"},
        ).status_code == 201
        assert pid not in [
            x["person_id"]
            for x in admin.get("/api/v1/alerts").json()["affiliation_changes_to_review"]
        ]
        assert sent == []

        # The member's own move is applied, mailed, and flagged.
        assert member.post(
            f"/api/v1/people/{pid}/institution",
            json={"institution_id": b["id"], "start_date": "2026-06-01"},
        ).status_code == 201
        assert [m["Subject"] for m in sent] == ["Institution change: Mona Mover"]
        assert "db-admins@example.edu" in sent[0]["To"]
        assert "mona.mover@example.edu" not in sent[0]["To"]  # never the mover
        alerts = admin.get("/api/v1/alerts").json()
        row = next(
            x for x in alerts["affiliation_changes_to_review"] if x["person_id"] == pid
        )
        assert "Gamma University" in row["detail"]
        assert "Delta Institute" in row["detail"]
        assert "2026-06-01" in row["detail"]

        # Members cannot confirm; the office can, and the alert clears.
        assert member.post(
            f"/api/v1/alerts/affiliation-changes/{row['affiliation_id']}/reviewed"
        ).status_code == 403
        assert admin.post(
            f"/api/v1/alerts/affiliation-changes/{row['affiliation_id']}/reviewed"
        ).status_code == 204
        assert pid not in [
            x["person_id"]
            for x in admin.get("/api/v1/alerts").json()["affiliation_changes_to_review"]
        ]
    finally:
        get_settings.cache_clear()


def test_secondary_affiliation(admin):
    """One additional, non-primary affiliation alongside the primary (issue #3):
    members add it for themselves, it shows in author lists next to the
    primary, and at most one may be open at a time."""
    member, pid = _linked_member(
        admin, given="Dua", family="Places", email="dua.places@example.edu"
    )
    a = admin.post("/api/v1/institutions", json={"name": "Home University"}).json()
    b = admin.post("/api/v1/institutions", json={"name": "Second Lab"}).json()
    c = admin.post("/api/v1/institutions", json={"name": "Third Center"}).json()
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2025-01-01"},
    ).status_code == 201

    r = member.post(
        f"/api/v1/people/{pid}/secondary-affiliation",
        json={"institution_id": b["id"], "start_date": "2025-06-01"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["is_primary"] is False
    person = member.get(f"/api/v1/people/{pid}").json()
    open_affils = [x for x in person["affiliations"] if x["end_date"] is None]
    assert {(x["institution"]["id"], x["is_primary"]) for x in open_affils} == {
        (a["id"], True),
        (b["id"], False),
    }

    # The primary institution is refused, and only one secondary may be open.
    assert member.post(
        f"/api/v1/people/{pid}/secondary-affiliation",
        json={"institution_id": a["id"], "start_date": "2025-07-01"},
    ).status_code == 400
    assert member.post(
        f"/api/v1/people/{pid}/secondary-affiliation",
        json={"institution_id": c["id"], "start_date": "2025-07-01"},
    ).status_code == 409

    # No cross-profile adds; future dates are rejected.
    other = admin.get("/api/v1/people").json()[0]["id"]
    if other != pid:
        assert member.post(
            f"/api/v1/people/{other}/secondary-affiliation",
            json={"institution_id": b["id"], "start_date": "2025-06-01"},
        ).status_code == 403
    assert member.post(
        f"/api/v1/people/{pid}/secondary-affiliation",
        json={"institution_id": c["id"], "start_date": "2199-01-01"},
    ).status_code == 422

    # Author lists carry both institutions, primary first.
    for inst_id in (a["id"], b["id"]):
        admin.patch(f"/api/v1/institutions/{inst_id}", json={"latex_address": "addr"})
    admin.post(f"/api/v1/people/{pid}/author-periods", json={"start_date": "2025-01-01"})
    snap = admin.post(
        "/api/v1/author-lists/preview", json={"cutoff_date": "2025-12-01"}
    ).json()
    row = next(x for x in snap["authors"] if x["person_id"] == pid)
    assert row["institution_ids"] == [a["id"], b["id"]]

    # The office ends the secondary through the normal affiliation endpoints;
    # after that, a new one may be added — free text creates a review-pending
    # institution (same as a primary move).
    sec_id = next(x["id"] for x in open_affils if not x["is_primary"])
    assert admin.patch(
        f"/api/v1/people/{pid}/affiliations/{sec_id}", json={"end_date": "2026-01-01"}
    ).status_code == 200
    r = member.post(
        f"/api/v1/people/{pid}/secondary-affiliation",
        json={
            "institution_name": "Brand New Center",
            "institution_is_us": True,
            "start_date": "2026-02-01",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["institution"]["name"] == "Brand New Center"


def test_institution_history_records_career_stage(admin):
    member, pid = _linked_member(
        admin, given="Cara", family="Stage", email="cara.stage@example.edu", career_stage="grad"
    )
    a = admin.post("/api/v1/institutions", json={"name": "Gamma College"}).json()
    b = admin.post("/api/v1/institutions", json={"name": "Delta Lab"}).json()

    # A move without a stage stamps the person's current stage.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2025-01-01"},
    ).status_code == 201
    person = member.get(f"/api/v1/people/{pid}").json()
    assert person["affiliations"][0]["career_stage"] == "grad"

    # A move with a new stage updates the profile and the new affiliation,
    # while the closed affiliation keeps the old stage.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": b["id"], "start_date": "2026-06-01", "career_stage": "postdoc"},
    ).status_code == 201
    person = member.get(f"/api/v1/people/{pid}").json()
    assert person["career_stage"] == "postdoc"
    affils = sorted(person["affiliations"], key=lambda x: x["start_date"])
    assert [x["career_stage"] for x in affils] == ["grad", "postdoc"]

    # Editing the stage on the profile keeps the open affiliation in step.
    assert member.patch(f"/api/v1/people/{pid}", json={"career_stage": "staff"}).status_code == 200
    person = member.get(f"/api/v1/people/{pid}").json()
    open_affil = next(x for x in person["affiliations"] if x["end_date"] is None)
    assert open_affil["career_stage"] == "staff"

    # A voting member cannot become a student via an institution move (same
    # rule as a profile edit); nothing about the move is applied.
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 200
    r = member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2026-07-01", "career_stage": "grad"},
    )
    assert r.status_code == 422
    person = member.get(f"/api/v1/people/{pid}").json()
    assert person["career_stage"] == "staff"
    open_affil = next(x for x in person["affiliations"] if x["end_date"] is None)
    assert open_affil["institution"]["id"] == b["id"]


def test_institution_people_count(admin):
    a = admin.post("/api/v1/institutions", json={"name": "Count University"}).json()
    b = admin.post("/api/v1/institutions", json={"name": "Empty Tech"}).json()

    pids = []
    for name in ("One", "Two", "Three"):
        p = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": name,
                "family_name": "Counter",
                "email": f"{name.lower()}.counter@example.edu",
            },
        ).json()
        pids.append(p["id"])

    # Two people currently at Count University…
    for pid in pids[:2]:
        assert admin.post(
            f"/api/v1/people/{pid}/affiliations",
            json={"institution_id": a["id"], "start_date": "2025-01-01"},
        ).status_code == 201
    # …and one whose affiliation already ended — past members don't count.
    assert admin.post(
        f"/api/v1/people/{pids[2]}/affiliations",
        json={"institution_id": a["id"], "start_date": "2024-01-01", "end_date": "2024-12-31"},
    ).status_code == 201

    counts = {i["name"]: i["people_count"] for i in admin.get("/api/v1/institutions").json()}
    assert counts["Count University"] == 2
    assert counts["Empty Tech"] == 0
    assert admin.get(f"/api/v1/institutions/{a['id']}").json()["people_count"] == 2


def test_institution_delete(admin):
    """Only an institution nothing references may be deleted — a free-text
    registration against a misspelled name leaves an empty inactive entry
    behind once the person is moved to the right one, and the office cleans
    those up. Anything with history (even ended affiliations) or
    institution-scoped roles is refused."""
    inst = admin.post("/api/v1/institutions", json={"name": "Typo Tech"}).json()
    pid = _active_person(admin, given="Dupe", family="Entry", email="dupe.entry@example.edu")
    r = admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={"institution_id": inst["id"], "is_primary": True, "start_date": "2025-01-01"},
    )
    assert r.status_code == 201
    affil_id = r.json()["id"]

    # A current affiliation blocks deletion, and so does an ended one.
    assert admin.delete(f"/api/v1/institutions/{inst['id']}").status_code == 409
    assert admin.patch(
        f"/api/v1/people/{pid}/affiliations/{affil_id}", json={"end_date": "2025-06-01"}
    ).status_code == 200
    assert admin.delete(f"/api/v1/institutions/{inst['id']}").status_code == 409
    assert admin.delete(f"/api/v1/people/{pid}/affiliations/{affil_id}").status_code == 204

    # An institution-scoped role blocks it too — the FK would cascade and
    # silently take the role with it.
    role = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "admin_contact",
            "detail": None,
            "working_group_id": None,
            "institution_id": inst["id"],
            "start_date": "2025-01-01",
        },
    ).json()
    assert admin.delete(f"/api/v1/institutions/{inst['id']}").status_code == 409
    assert admin.delete(f"/api/v1/collab-roles/{role['id']}").status_code == 204

    # Only the office may delete; an unreferenced entry then goes.
    member, _ = _linked_member(admin, given="Nod", family="Elete", email="nod.elete@example.edu")
    assert member.delete(f"/api/v1/institutions/{inst['id']}").status_code == 403
    assert admin.delete(f"/api/v1/institutions/{inst['id']}").status_code == 204
    assert admin.get(f"/api/v1/institutions/{inst['id']}").status_code == 404


def test_member_voting_eligibility(admin):
    # A grad student cannot self-assign voting membership.
    grad, gid = _linked_member(
        admin, given="Gale", family="Grad", email="gale.grad@example.edu", career_stage="grad"
    )
    assert grad.patch(f"/api/v1/people/{gid}", json={"is_voting": True}).status_code == 422
    # …and neither can the office (the invariant binds every actor).
    assert admin.patch(f"/api/v1/people/{gid}", json={"is_voting": True}).status_code == 422

    # An active postdoc at a US institution can.
    pd, pdid = _linked_member(
        admin, given="Paz", family="Postdoc", email="paz.pd@example.edu", career_stage="postdoc"
    )
    inst = admin.post("/api/v1/institutions", json={"name": "Voting University"}).json()
    assert pd.post(
        f"/api/v1/people/{pdid}/institution",
        json={"institution_id": inst["id"], "start_date": "2025-01-01"},
    ).status_code == 201
    assert pd.patch(f"/api/v1/people/{pdid}", json={"is_voting": True}).status_code == 200
    assert pd.get(f"/api/v1/people/{pdid}").json()["is_voting"] is True

    # Becoming a student again while voting is rejected (invariant enforced).
    assert pd.patch(f"/api/v1/people/{pdid}", json={"career_stage": "grad"}).status_code == 422

    # Explicit nulls on non-nullable fields are a 422, not a 500.
    assert pd.patch(f"/api/v1/people/{pdid}", json={"is_voting": None}).status_code == 422
    assert pd.patch(f"/api/v1/people/{pdid}", json={"career_stage": None}).status_code == 422

    # Stepping back to inactive clears voting automatically.
    assert pd.post(f"/api/v1/people/{pdid}/status", json={"status": "inactive"}).status_code == 200
    assert pd.get(f"/api/v1/people/{pdid}").json()["is_voting"] is False

    # Even with a (hypothetically) stale voting flag, unrelated self-edits
    # must not be blocked by the eligibility check while inactive.
    r = pd.patch(f"/api/v1/people/{pdid}", json={"expertise": "detector R&D"})
    assert r.status_code == 200, r.text


def test_voting_requires_us_institution(admin):
    member, pid = _linked_member(
        admin, given="Uma", family="Usonly", email="uma.usonly@example.edu", career_stage="faculty"
    )
    us = admin.post("/api/v1/institutions", json={"name": "Stateside University"}).json()
    assert us["is_us"] is True  # US is the default
    abroad = admin.post(
        "/api/v1/institutions",
        json={"name": "Overseas Institute", "country": "Switzerland", "is_us": False},
    ).json()

    # Without a current primary affiliation there is no US institution to
    # qualify through.
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 422

    # At a non-US institution, neither the member nor the office can set the
    # flag (the invariant binds every actor).
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": abroad["id"], "start_date": "2025-01-01"},
    ).status_code == 201
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 422
    assert admin.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 422

    # Moving to a US institution unlocks it.
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": us["id"], "start_date": "2025-06-01"},
    ).status_code == 201
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 200

    # A voting member cannot move to a non-US institution while keeping the
    # flag (same rule as becoming a student); nothing about the move applies.
    r = member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": abroad["id"], "start_date": "2026-01-01"},
    )
    assert r.status_code == 422
    person = member.get(f"/api/v1/people/{pid}").json()
    open_affil = next(x for x in person["affiliations"] if x["end_date"] is None)
    assert open_affil["institution"]["id"] == us["id"]
    assert person["is_voting"] is True

    # The office affiliation route enforces the same rule for open primaries.
    assert admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={"institution_id": abroad["id"], "is_primary": True, "start_date": "2026-01-01"},
    ).status_code == 422
    # …but recording closed history at a non-US institution is fine.
    assert admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={
            "institution_id": abroad["id"],
            "is_primary": False,
            "start_date": "2020-01-01",
            "end_date": "2020-12-31",
        },
    ).status_code == 201

    # Reclassifying the institution as non-US clears the voting flag of the
    # people currently there (like a deactivation does).
    assert admin.patch(f"/api/v1/institutions/{us['id']}", json={"is_us": False}).status_code == 200
    assert member.get(f"/api/v1/people/{pid}").json()["is_voting"] is False
    # …and flipping it back does not silently restore the flag.
    assert admin.patch(f"/api/v1/institutions/{us['id']}", json={"is_us": True}).status_code == 200
    assert member.get(f"/api/v1/people/{pid}").json()["is_voting"] is False


def test_registration_voting_eligibility_enforced(admin):
    us = admin.post("/api/v1/institutions", json={"name": "Register US University"}).json()
    abroad = admin.post(
        "/api/v1/institutions",
        json={"name": "Register Overseas Institute", "country": "France", "is_us": False},
    ).json()
    base = {
        "given_name": "Vic",
        "family_name": "Registrant",
        "email": "vic.registrant@example.edu",
        "is_voting": True,
    }

    # A student cannot register as a voting member…
    r = admin.post(
        "/api/v1/people/register",
        json={**base, "career_stage": "grad", "institution_id": us["id"]},
    )
    assert r.status_code == 422
    # …nor can anyone without an institution to qualify through…
    assert admin.post(
        "/api/v1/people/register", json={**base, "career_stage": "postdoc"}
    ).status_code == 422
    # …nor through a non-US institution.
    assert admin.post(
        "/api/v1/people/register",
        json={**base, "career_stage": "postdoc", "institution_id": abroad["id"]},
    ).status_code == 422
    # The rejected attempts created no person record.
    assert all(
        p["email"] != "vic.registrant@example.edu" for p in admin.get("/api/v1/people").json()
    )

    # An eligible registration goes through, and approval keeps the flag.
    r = admin.post(
        "/api/v1/people/register",
        json={**base, "career_stage": "postdoc", "institution_id": us["id"]},
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert r.json()["is_voting"] is True
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
    assert admin.get(f"/api/v1/people/{pid}").json()["is_voting"] is True


def test_activation_revalidates_voting(admin):
    # A registration naming a new free-text institution is taken at its word…
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Renata",
            "family_name": "Recheck",
            "email": "renata.recheck@example.edu",
            "career_stage": "postdoc",
            "institution_name": "Recheck Institute",
            "institution_is_us": True,
            "is_voting": True,
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    # …but the office review finds it bogus and removes the affiliation
    # before approving, so with no US institution left to qualify through the
    # approval transition drops the requested voting flag instead of granting
    # it unchecked.
    affil_id = admin.get(f"/api/v1/people/{pid}").json()["affiliations"][0]["id"]
    assert admin.delete(f"/api/v1/people/{pid}/affiliations/{affil_id}").status_code == 204
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
    person = admin.get(f"/api/v1/people/{pid}").json()
    assert person["status"] == "active"
    assert person["is_voting"] is False


def test_affiliation_edit_and_delete_revalidate_voting(admin):
    # Office affiliation PATCH/DELETE must enforce the voting invariant like
    # every other path that touches the involved fields (issue #57).
    us = admin.post("/api/v1/institutions", json={"name": "Affil Edit University"}).json()
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Vera",
            "family_name": "Votingedit",
            "email": "vera.votingedit@example.edu",
            "career_stage": "postdoc",
            "institution_id": us["id"],
            "is_voting": True,
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
    assert admin.get(f"/api/v1/people/{pid}").json()["is_voting"] is True
    affil = admin.get(f"/api/v1/people/{pid}").json()["affiliations"][0]
    affil_id = affil["id"]

    # Recording a departure by closing the open primary leaves no current US
    # affiliation — the voting flag is cleared, not left stale. (Closing on
    # the start date keeps the range valid: ranges are inclusive, and the
    # affiliation began today.)
    r = admin.patch(
        f"/api/v1/people/{pid}/affiliations/{affil_id}", json={"end_date": affil["start_date"]}
    )
    assert r.status_code == 200, r.text
    assert admin.get(f"/api/v1/people/{pid}").json()["is_voting"] is False

    # Reopening the affiliation does not silently restore the flag, but the
    # member becomes eligible again and the office can re-grant it.
    assert admin.patch(
        f"/api/v1/people/{pid}/affiliations/{affil_id}", json={"end_date": None}
    ).status_code == 200
    assert admin.get(f"/api/v1/people/{pid}").json()["is_voting"] is False
    assert admin.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 200

    # Deleting the open primary outright clears the flag the same way.
    assert admin.delete(f"/api/v1/people/{pid}/affiliations/{affil_id}").status_code == 204
    assert admin.get(f"/api/v1/people/{pid}").json()["is_voting"] is False


def test_affiliation_edit_second_open_primary_is_409(admin):
    # Editing a second affiliation into an open primary trips
    # uq_one_open_primary_affiliation — a clean 409, not a 500 (issue #57).
    us = admin.post("/api/v1/institutions", json={"name": "Affil Conflict University"}).json()
    other = admin.post("/api/v1/institutions", json={"name": "Affil Conflict Institute"}).json()
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Colin",
            "family_name": "Conflictson",
            "email": "colin.conflictson@example.edu",
            "career_stage": "postdoc",
            "institution_id": us["id"],
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
    r = admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={
            "institution_id": other["id"],
            "is_primary": False,
            "start_date": "2020-01-01",
            "end_date": "2020-12-31",
        },
    )
    assert r.status_code == 201, r.text
    second_id = r.json()["id"]

    r = admin.patch(
        f"/api/v1/people/{pid}/affiliations/{second_id}",
        json={"is_primary": True, "end_date": None},
    )
    assert r.status_code == 409, r.text
    # The rejected edit was rolled back entirely.
    person = admin.get(f"/api/v1/people/{pid}").json()
    second = next(a for a in person["affiliations"] if a["id"] == second_id)
    assert second["is_primary"] is False
    assert second["end_date"] == "2020-12-31"


def test_inverted_date_ranges_rejected(admin):
    # An affiliation or author period with end_date < start_date matches no
    # cutoff date — the person silently drops off every generated author
    # list — so inverted ranges must be rejected up front (issue #61).
    inst = admin.post("/api/v1/institutions", json={"name": "Inverted Range University"}).json()
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Ivy",
            "family_name": "Inverted",
            "email": "ivy.inverted@example.edu",
            "career_stage": "postdoc",
            "institution_id": inst["id"],
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200

    # Creating an inverted affiliation is rejected by the schema...
    r = admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={"institution_id": inst["id"], "start_date": "2024-01-01", "end_date": "2023-01-01"},
    )
    assert r.status_code == 422, r.text

    # ...and a partial edit that inverts the stored range is caught too.
    affil_id = admin.get(f"/api/v1/people/{pid}").json()["affiliations"][0]["id"]
    r = admin.patch(
        f"/api/v1/people/{pid}/affiliations/{affil_id}", json={"end_date": "1990-01-01"}
    )
    assert r.status_code == 422, r.text
    r = admin.patch(
        f"/api/v1/people/{pid}/affiliations/{affil_id}",
        json={"start_date": "2024-01-01", "end_date": "2023-01-01"},
    )
    assert r.status_code == 422, r.text
    # The rejected edits left the affiliation open.
    person = admin.get(f"/api/v1/people/{pid}").json()
    assert next(a for a in person["affiliations"] if a["id"] == affil_id)["end_date"] is None

    # Author periods: an inverted create is a 422, not a misleading
    # "overlapping" 409 from the bare daterange rejection.
    r = admin.post(
        f"/api/v1/people/{pid}/author-periods",
        json={"start_date": "2024-01-01", "end_date": "2023-01-01"},
    )
    assert r.status_code == 422, r.text

    # A valid period cannot be inverted by a partial edit either...
    r = admin.post(
        f"/api/v1/people/{pid}/author-periods",
        json={"start_date": "2024-01-01", "end_date": "2024-12-31"},
    )
    assert r.status_code == 201, r.text
    period_id = r.json()["id"]
    r = admin.patch(
        f"/api/v1/people/{pid}/author-periods/{period_id}", json={"end_date": "2023-06-01"}
    )
    assert r.status_code == 422, r.text
    periods = admin.get(f"/api/v1/people/{pid}/author-periods").json()
    assert next(p for p in periods if p["id"] == period_id)["end_date"] == "2024-12-31"

    # ...and a genuine overlap still maps to 409.
    r = admin.post(f"/api/v1/people/{pid}/author-periods", json={"start_date": "2024-06-01"})
    assert r.status_code == 409, r.text


def test_free_text_institution_requires_us_declaration(admin):
    base = {
        "given_name": "Nina",
        "family_name": "Newinst",
        "email": "nina.newinst@example.edu",
        "career_stage": "postdoc",
    }
    # Naming a new institution without declaring it US / non-US is rejected —
    # is_us gates voting eligibility, so the backend never guesses (issue #56).
    r = admin.post(
        "/api/v1/people/register",
        json={**base, "institution_name": "Somewhere Institute"},
    )
    assert r.status_code == 422

    # A declared non-US institution closes the free-text voting bypass.
    r = admin.post(
        "/api/v1/people/register",
        json={
            **base,
            "institution_name": "University of Elsewhere",
            "institution_is_us": False,
            "is_voting": True,
        },
    )
    assert r.status_code == 422

    # A non-voting registration goes through, and the new (inactive)
    # institution records the declaration.
    r = admin.post(
        "/api/v1/people/register",
        json={
            **base,
            "institution_name": "University of Elsewhere",
            "institution_is_us": False,
        },
    )
    assert r.status_code == 201, r.text
    inst = next(
        i
        for i in admin.get("/api/v1/institutions").json()
        if i["name"] == "University of Elsewhere"
    )
    assert inst["is_us"] is False
    assert inst["is_active"] is False
    assert inst["country"] is None


def test_institution_move_free_text_requires_us_declaration(admin):
    member, pid = _linked_member(
        admin, given="Mo", family="Mover", email="mo.mover@example.edu"
    )
    us = admin.post("/api/v1/institutions", json={"name": "Stateside U"}).json()
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": us["id"], "start_date": "2025-01-01"},
    ).status_code == 201
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 200

    # A free-text move must declare the new institution US / non-US.
    r = member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_name": "University of Tokyo", "start_date": "2026-01-01"},
    )
    assert r.status_code == 422

    # A voting member cannot move to a declared non-US institution while
    # keeping the flag (the issue #56 bypass).
    r = member.post(
        f"/api/v1/people/{pid}/institution",
        json={
            "institution_name": "University of Tokyo",
            "institution_is_us": False,
            "start_date": "2026-01-01",
        },
    )
    assert r.status_code == 422
    assert member.get(f"/api/v1/people/{pid}").json()["is_voting"] is True

    # After giving up the flag the move goes through, and the non-US record
    # blocks re-granting voting membership.
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": False}).status_code == 200
    r = member.post(
        f"/api/v1/people/{pid}/institution",
        json={
            "institution_name": "University of Tokyo",
            "institution_is_us": False,
            "start_date": "2026-01-01",
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["institution"]["is_us"] is False
    assert member.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 422


def test_research_areas_normalized(admin):
    member, pid = _linked_member(
        admin, given="Ria", family="Areas", email="ria.areas@example.edu"
    )
    # Standard categories are normalized: case, spacing, and duplicates.
    r = member.patch(
        f"/api/v1/people/{pid}",
        json={
            "research_areas": "experimental particle physics,  ACCELERATOR PHYSICS,"
            " Experimental Particle Physics"
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["research_areas"] == "Experimental Particle Physics, Accelerator Physics"
    # Values outside the standard set are rejected.
    r = member.patch(f"/api/v1/people/{pid}", json={"research_areas": "magnets"})
    assert r.status_code == 422
    # The field can be cleared, and free-form topics live in expertise.
    r = member.patch(
        f"/api/v1/people/{pid}", json={"research_areas": None, "expertise": "muon cooling, MDI"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["research_areas"] is None
    assert body["expertise"] == "muon cooling, MDI"


def test_directory_filters(admin):
    member, pid = _linked_member(
        admin, given="Fay", family="Filter", email="fay.filter@example.edu", career_stage="staff"
    )
    other, oid = _linked_member(
        admin, given="Ned", family="Nofilter", email="ned.nofilter@example.edu"
    )
    inst = admin.post("/api/v1/institutions", json={"name": "Filter University"}).json()
    assert member.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": inst["id"], "start_date": "2025-01-01"},
    ).status_code == 201
    assert member.patch(
        f"/api/v1/people/{pid}",
        json={"research_areas": "Accelerator Physics, Other", "is_voting": True},
    ).status_code == 200

    # Research-area filter matches case-insensitively against the canonical
    # names, and the summary rows expose research_areas for the frontend.
    r = member.get("/api/v1/people?research_area=accelerator physics")
    assert r.status_code == 200, r.text
    ids = {p["id"] for p in r.json()}
    assert pid in ids and oid not in ids
    row = next(p for p in r.json() if p["id"] == pid)
    assert row["research_areas"] == "Accelerator Physics, Other"

    # Unknown areas are rejected rather than silently matching nothing.
    assert member.get("/api/v1/people?research_area=magnets").status_code == 422

    # Voting filter, both polarities.
    voting = {p["id"] for p in member.get("/api/v1/people?is_voting=true").json()}
    assert pid in voting and oid not in voting
    nonvoting = {p["id"] for p in member.get("/api/v1/people?is_voting=false").json()}
    assert oid in nonvoting and pid not in nonvoting

    # Filters combine.
    r = member.get("/api/v1/people?research_area=Other&career_stage=staff&is_voting=true")
    assert [p["id"] for p in r.json()] == [pid]


def test_office_status_change_clears_voting(admin):
    _, pid = _linked_member(
        admin, given="Vera", family="Vote", email="vera.vote@example.edu", career_stage="faculty"
    )
    inst = admin.post("/api/v1/institutions", json={"name": "Vote Lab"}).json()
    assert admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={"institution_id": inst["id"], "is_primary": True, "start_date": "2025-01-01"},
    ).status_code == 201
    assert admin.patch(f"/api/v1/people/{pid}", json={"is_voting": True}).status_code == 200

    # Office deactivation must clear the voting flag too, not just self-service.
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "inactive"}).status_code == 200
    assert admin.get(f"/api/v1/people/{pid}").json()["is_voting"] is False


def test_member_cannot_self_reinstate(admin):
    # A pending registration's login gets no API access at all (issue #50):
    # the password sign-in is refused with a clear reason…
    person = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Pat", "family_name": "Pending", "email": "pat.pending@example.edu"},
    ).json()
    r = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "patpending",
            "password": "member-pw-123",
            "role": "member",
            "person_id": person["id"],
        },
    )
    assert r.status_code == 201, r.text
    member = TestClient(app)
    r = member.post(
        "/api/v1/auth/login", json={"username": "patpending", "password": "member-pw-123"}
    )
    assert r.status_code == 403
    assert "awaiting approval" in r.json()["detail"]

    # …so a pending member cannot self-approve either.
    assert member.post(
        f"/api/v1/people/{person['id']}/status", json={"status": "active"}
    ).status_code == 401  # never signed in

    # Once approved, sign-in works and the directory opens up.
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "active"})
    assert member.post(
        "/api/v1/auth/login", json={"username": "patpending", "password": "member-pw-123"}
    ).status_code == 200
    assert member.get("/api/v1/people").status_code == 200

    # Rejection cuts off an existing session immediately (the status is read
    # per request, not baked into the token)…
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "rejected"})
    r = member.get("/api/v1/people")
    assert r.status_code == 403
    assert "not approved" in r.json()["detail"]
    # …and a rejected member cannot reinstate themselves.
    assert member.post(
        f"/api/v1/people/{person['id']}/status", json={"status": "active"}
    ).status_code == 403

    # Future-dated status changes are rejected outright.
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "active"})
    assert member.post(
        f"/api/v1/people/{person['id']}/status",
        json={"status": "inactive", "effective_date": "2199-01-01"},
    ).status_code == 422


def test_membership_notes_hidden_from_members(admin):
    member, pid = _linked_member(
        admin, given="Nia", family="Note", email="nia.note@example.edu"
    )
    admin.post(
        f"/api/v1/people/{pid}/status",
        json={"status": "inactive", "note": "office-internal: verify affiliation"},
    )
    # Office sees the note; the member sees the transition but not the note.
    admin_events = admin.get(f"/api/v1/people/{pid}/events").json()
    assert any(e["note"] == "office-internal: verify affiliation" for e in admin_events)
    member_events = member.get(f"/api/v1/people/{pid}/events").json()
    assert [e["to_status"] for e in member_events] == [e["to_status"] for e in admin_events]
    assert all(e["note"] is None and e["actor_user_id"] is None for e in member_events)


def test_person_notes_hidden_from_members(admin):
    member, pid = _linked_member(
        admin, given="Priya", family="Private", email="priya.private@example.edu"
    )
    r = admin.patch(
        f"/api/v1/people/{pid}", json={"notes": "application dubious — verify employment"}
    )
    assert r.status_code == 200, r.text
    # Office sees the note on the profile; everyone else — including the
    # person themselves — gets it scrubbed (same policy as event notes).
    assert admin.get(f"/api/v1/people/{pid}").json()["notes"] == (
        "application dubious — verify employment"
    )
    assert member.get(f"/api/v1/people/{pid}").json()["notes"] is None
    # The PersonOut returned by a self-edit must not leak it either.
    r = member.patch(f"/api/v1/people/{pid}", json={"preferred_name": "Pri"})
    assert r.status_code == 200, r.text
    assert r.json()["notes"] is None


def test_photo_upload_and_serve(admin, tmp_path_factory):
    os.environ["PHOTOS_DIR"] = str(tmp_path_factory.mktemp("photos"))
    from io import BytesIO

    from PIL import Image

    from app.config import get_settings

    get_settings.cache_clear()

    person = admin.get("/api/v1/people").json()[0]
    # An oversized PNG with EXIF metadata: normalization (issue #137) must
    # re-encode it to WebP, cap the longest edge, and strip the metadata.
    buf = BytesIO()
    exif = Image.Exif()
    exif[0x010F] = "TestCam"  # Make tag
    Image.new("RGB", (2000, 1200), "red").save(buf, format="PNG", exif=exif)
    r = admin.post(
        f"/api/v1/people/{person['id']}/photo",
        files={"file": ("me.png", buf.getvalue(), "image/png")},
    )
    assert r.status_code == 201, r.text
    assert r.json()["photo_file"].endswith(".webp")

    served = admin.get(f"/api/v1/people/{person['id']}/photo")
    assert served.status_code == 200
    stored = Image.open(BytesIO(served.content))
    assert stored.format == "WEBP"
    assert max(stored.size) == 1024
    assert stored.size[0] / stored.size[1] == pytest.approx(2000 / 1200, rel=0.01)
    assert not stored.getexif()

    # Wrong content type is rejected.
    bad = admin.post(
        f"/api/v1/people/{person['id']}/photo",
        files={"file": ("evil.svg", b"<svg/>", "image/svg+xml")},
    )
    assert bad.status_code == 422

    assert admin.delete(f"/api/v1/people/{person['id']}/photo").status_code == 204
    assert admin.get(f"/api/v1/people/{person['id']}/photo").status_code == 404


def test_registration_accepts_inline_photo(admin, tmp_path_factory, monkeypatch):
    """The public form may send a photo inline as a base64 data URL (issue
    #165): stored like an upload, served once the registration is approved;
    bad payloads fail the registration before any record is created."""
    import base64
    from io import BytesIO

    import app.services.email as email_mod
    from PIL import Image

    from app.config import get_settings

    os.environ["PHOTOS_DIR"] = str(tmp_path_factory.mktemp("photos"))
    get_settings.cache_clear()
    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)

    buf = BytesIO()
    Image.new("RGB", (900, 600), "blue").save(buf, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

    anon = TestClient(app)
    base = {
        "given_name": "Pho",
        "family_name": "Tographer",
        "email": "pho.tographer@example.edu",
        "career_stage": "postdoc",
    }
    # Garbage that claims to be an image: refused, nothing created.
    r = anon.post(
        "/api/v1/people/register",
        json={**base, "photo": "data:image/png;base64," + base64.b64encode(b"nope").decode()},
    )
    assert r.status_code == 422, r.text
    assert not [
        p for p in admin.get("/api/v1/people").json() if p["email"] == base["email"]
    ]
    assert anon.post(
        "/api/v1/people/register", json={**base, "photo": "https://example.edu/me.png"}
    ).status_code == 422

    r = anon.post("/api/v1/people/register", json={**base, "photo": data_url})
    assert r.status_code == 201, r.text
    person = next(p for p in admin.get("/api/v1/people").json() if p["email"] == base["email"])
    assert person["photo_file"].endswith(".webp")
    served = admin.get(f"/api/v1/people/{person['id']}/photo")
    assert served.status_code == 200
    assert served.content[:4] == b"RIFF"


def test_photo_upload_rejects_bad_content(admin, tmp_path_factory, monkeypatch):
    os.environ["PHOTOS_DIR"] = str(tmp_path_factory.mktemp("photos"))
    from app.config import get_settings

    get_settings.cache_clear()
    person = admin.get("/api/v1/people").json()[0]
    before = admin.get(f"/api/v1/people/{person['id']}").json()["photo_file"]

    # An allowed Content-Type whose bytes are not that format is rejected.
    fake = admin.post(
        f"/api/v1/people/{person['id']}/photo",
        files={"file": ("fake.png", b"<html>not an image</html>", "image/png")},
    )
    assert fake.status_code == 422
    assert admin.get(f"/api/v1/people/{person['id']}").json()["photo_file"] == before

    # Right magic bytes but an undecodable body fails normalization (issue #137).
    corrupt = admin.post(
        f"/api/v1/people/{person['id']}/photo",
        files={"file": ("corrupt.png", b"\x89PNG\r\n\x1a\n" + b"\xde\xad" * 40, "image/png")},
    )
    assert corrupt.status_code == 422
    assert admin.get(f"/api/v1/people/{person['id']}").json()["photo_file"] == before

    # An oversized body is rejected (shrink the limit rather than posting 10 MB).
    from app.routers import people as people_router

    monkeypatch.setattr(people_router, "MAX_PHOTO_BYTES", 1024)
    big = admin.post(
        f"/api/v1/people/{person['id']}/photo",
        files={"file": ("big.png", b"\x89PNG\r\n\x1a\n" + b"\0" * 2048, "image/png")},
    )
    assert big.status_code == 413


def test_speakers_flow(admin):
    event = admin.post("/api/v1/events", json={"name": "Snowmass 2026"}).json()
    talk = admin.post(
        "/api/v1/talks",
        json={
            "title": "Muon Collider Status",
            "event_id": event["id"],
            "talk_type": "plenary",
            "date": "2026-08-01",
            "is_invited": True,
            "url": "https://indico.example.org/event/1/contributions/2/",
            "slides_url": "https://indico.example.org/event/1/contributions/2/attachments/3.pdf",
        },
    ).json()
    assert talk["url"] == "https://indico.example.org/event/1/contributions/2/"
    assert talk["recording_url"] is None

    # Links can be added after the fact, e.g. once the recording is up (#140).
    r = admin.patch(
        f"/api/v1/talks/{talk['id']}",
        json={"recording_url": "https://www.youtube.com/watch?v=abc123"},
    )
    assert r.status_code == 200
    assert r.json()["recording_url"] == "https://www.youtube.com/watch?v=abc123"
    assert r.json()["slides_url"] == talk["slides_url"]

    person = admin.get("/api/v1/people").json()[0]
    nom = admin.post(
        f"/api/v1/talks/{talk['id']}/nominations", json={"person_id": person["id"]}
    )
    assert nom.status_code == 201, nom.text

    # Assigning the nomination sets the talk's speaker.
    r = admin.patch(f"/api/v1/nominations/{nom.json()['id']}", json={"status": "assigned"})
    assert r.status_code == 200
    talk_now = admin.get(f"/api/v1/talks?event_id={event['id']}").json()[0]
    assert talk_now["speaker_person_id"] == person["id"]
    assert talk_now["status"] == "assigned"

    stats = admin.get("/api/v1/stats/talks?by=person").json()
    row = next(s for s in stats if s["key_id"] == person["id"])
    assert row["talks"] >= 1 and row["invited"] >= 1


def test_withdraw_assigned_nomination_resets_talk(admin):
    """Withdrawing an assigned nomination must release the talk instead of
    leaving the withdrawn speaker assigned (issue #64)."""
    member, pid = _linked_member(
        admin, given="Wilma", family="Withdrawer", email="wilma.withdrawer@example.edu"
    )
    event = admin.post("/api/v1/events", json={"name": "Withdrawal Workshop"}).json()
    talk = admin.post(
        "/api/v1/talks",
        json={"title": "Cooling Channel Update", "event_id": event["id"], "date": "2026-10-01"},
    ).json()

    nom = admin.post(f"/api/v1/talks/{talk['id']}/nominations", json={"person_id": pid}).json()
    r = admin.patch(f"/api/v1/nominations/{nom['id']}", json={"status": "assigned"})
    assert r.status_code == 200

    # The assigned speaker withdraws themselves: talk goes back to open with
    # no speaker (no other live nominations remain).
    r = member.patch(f"/api/v1/nominations/{nom['id']}", json={"status": "withdrawn"})
    assert r.status_code == 200, r.text
    talk_now = admin.get(f"/api/v1/talks?event_id={event['id']}").json()[0]
    assert talk_now["speaker_person_id"] is None
    assert talk_now["status"] == "open"
    stats = admin.get("/api/v1/stats/talks?by=person").json()
    assert not any(s["key_id"] == pid for s in stats)

    # With another live nomination the talk drops back to "nominations" instead.
    other = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Norm",
            "family_name": "Nominee",
            "email": "norm.nominee@example.edu",
            "career_stage": "postdoc",
        },
    ).json()
    admin.post(f"/api/v1/talks/{talk['id']}/nominations", json={"person_id": other["id"]})
    r = admin.patch(f"/api/v1/nominations/{nom['id']}", json={"status": "assigned"})
    assert r.status_code == 200
    r = admin.patch(f"/api/v1/nominations/{nom['id']}", json={"status": "withdrawn"})
    assert r.status_code == 200
    talk_now = admin.get(f"/api/v1/talks?event_id={event['id']}").json()[0]
    assert talk_now["speaker_person_id"] is None
    assert talk_now["status"] == "nominations"

    # Office demoting the assigned nomination to shortlisted also unassigns,
    # and the still-live nomination keeps the talk in "nominations".
    other_nom = admin.get(f"/api/v1/talks?event_id={event['id']}").json()[0]["nominations"]
    other_nom_id = next(n["id"] for n in other_nom if n["person"]["id"] == other["id"])
    r = admin.patch(f"/api/v1/nominations/{other_nom_id}", json={"status": "assigned"})
    assert r.status_code == 200
    r = admin.patch(f"/api/v1/nominations/{other_nom_id}", json={"status": "shortlisted"})
    assert r.status_code == 200
    talk_now = admin.get(f"/api/v1/talks?event_id={event['id']}").json()[0]
    assert talk_now["speaker_person_id"] is None
    assert talk_now["status"] == "nominations"


def test_dangling_references_are_404(admin):
    # Nonexistent FK targets on talk / publication writes must come back as
    # 404s, not unhandled IntegrityError 500s (issue #61).
    event = admin.post("/api/v1/events", json={"name": "FK Check Workshop"}).json()
    r = admin.post("/api/v1/talks", json={"title": "Ghost speaker", "speaker_person_id": 999999})
    assert r.status_code == 404, r.text
    r = admin.post("/api/v1/talks", json={"title": "Ghost WG", "working_group_id": 999999})
    assert r.status_code == 404, r.text

    talk = admin.post("/api/v1/talks", json={"title": "Real talk", "event_id": event["id"]}).json()
    for patch in (
        {"event_id": 999999},
        {"speaker_person_id": 999999},
        {"working_group_id": 999999},
    ):
        r = admin.patch(f"/api/v1/talks/{talk['id']}", json=patch)
        assert r.status_code == 404, r.text
    # Clearing a reference is still allowed.
    r = admin.patch(f"/api/v1/talks/{talk['id']}", json={"event_id": None})
    assert r.status_code == 200 and r.json()["event_id"] is None

    pub = admin.post("/api/v1/publications", json={"title": "FK Check Paper"}).json()
    r = admin.patch(f"/api/v1/publications/{pub['id']}", json={"working_group_id": 999999})
    assert r.status_code == 404, r.text

    assert admin.delete(f"/api/v1/talks/{talk['id']}").status_code == 204


def test_member_self_service_colloquia(admin):
    """Members can record their own seminars/colloquia — talks with a venue
    but no conference — and manage only the talks they added (issue #33)."""
    member, pid = _linked_member(
        admin, given="Sem", family="Speaker", email="sem.speaker@example.edu"
    )

    r = member.post(
        "/api/v1/talks",
        json={
            "title": "Muon Colliders 101",
            "venue": "MIT physics colloquium",
            "talk_type": "colloquium",
            "date": "2026-03-02",
            "speaker_person_id": pid,
            "status": "given",
            "is_invited": True,
        },
    )
    assert r.status_code == 201, r.text
    talk = r.json()
    assert talk["event_id"] is None
    assert talk["venue"] == "MIT physics colloquium"

    # It shows up in the shared talks list alongside conference talks.
    listed = member.get("/api/v1/talks").json()
    assert any(t["id"] == talk["id"] for t in listed)
    mine = member.get(f"/api/v1/talks?speaker_person_id={pid}").json()
    assert [t["id"] for t in mine] == [talk["id"]]

    # The creator may fix their own entry; others' talks stay office-only.
    r = member.patch(f"/api/v1/talks/{talk['id']}", json={"venue": "MIT LNS colloquium"})
    assert r.status_code == 200 and r.json()["venue"] == "MIT LNS colloquium"
    office_talk = admin.post("/api/v1/talks", json={"title": "Office seminar"}).json()
    assert member.patch(
        f"/api/v1/talks/{office_talk['id']}", json={"title": "hijacked"}
    ).status_code == 403
    assert member.delete(f"/api/v1/talks/{office_talk['id']}").status_code == 403

    # Colloquia count toward the fair-share talk statistics.
    stats = member.get("/api/v1/stats/talks?by=person").json()
    row = next(s for s in stats if s["key_id"] == pid)
    assert row["talks"] == 1 and row["invited"] == 1

    assert member.delete(f"/api/v1/talks/{talk['id']}").status_code == 204
    assert admin.delete(f"/api/v1/talks/{office_talk['id']}").status_code == 204


def test_collab_roles_lifecycle(admin):
    member, pid = _linked_member(
        admin, given="Lea", family="Lead", email="lea.lead@example.edu"
    )

    # Simple roles need no qualifier.
    chair = admin.post(
        "/api/v1/collab-roles",
        json={"person_id": pid, "role": "chair", "start_date": "2025-01-01"},
    )
    assert chair.status_code == 201, chair.text

    # Generic organigram roles require a detail qualifier…
    r = admin.post(
        "/api/v1/collab-roles",
        json={"person_id": pid, "role": "representative", "start_date": "2025-01-01"},
    )
    assert r.status_code == 422
    # …and blank detail does not count.
    r = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "coordinator",
            "detail": "   ",
            "start_date": "2025-01-01",
        },
    )
    assert r.status_code == 422

    rep = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "representative",
            "detail": "Accelerator",
            "start_date": "2025-01-01",
        },
    )
    assert rep.status_code == 201, rep.text
    assert rep.json()["detail"] == "Accelerator"

    # Representatives stand for one of the fixed Leadership Council areas
    # (issue #159): any capitalization of a known area is normalized…
    dep = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "deputy_representative",
            "detail": " theory ",
            "start_date": "2025-01-01",
        },
    )
    assert dep.status_code == 201, dep.text
    assert dep.json()["detail"] == "Theory"
    # …anything else is refused, on create and on edit alike…
    r = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "representative",
            "detail": "Outreach",
            "start_date": "2025-01-01",
        },
    )
    assert r.status_code == 422 and "Accelerator" in r.json()["detail"]
    dep_id = dep.json()["id"]
    assert admin.patch(
        f"/api/v1/collab-roles/{dep_id}", json={"detail": "Physics"}
    ).status_code == 422
    r = admin.patch(f"/api/v1/collab-roles/{dep_id}", json={"detail": "communications"})
    assert r.status_code == 200 and r.json()["detail"] == "Communications"
    # …while the free-text detail roles are untouched.
    lead = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "area_lead",
            "detail": "Target",
            "start_date": "2025-01-01",
        },
    )
    assert lead.status_code == 201, lead.text
    for rid in (dep_id, lead.json()["id"]):
        assert admin.delete(f"/api/v1/collab-roles/{rid}").status_code == 204

    # Scoped roles keep their existing requirements.
    assert admin.post(
        "/api/v1/collab-roles",
        json={"person_id": pid, "role": "wg_coordinator", "start_date": "2025-01-01"},
    ).status_code == 422

    # Listings resolve the person (for the leadership page).
    roles = admin.get(f"/api/v1/collab-roles?person_id={pid}").json()
    assert {x["role"] for x in roles} == {"chair", "representative"}
    assert all(x["person"]["family_name"] == "Lead" for x in roles)

    # Office can close a term; dates stay editable.
    rep_id = rep.json()["id"]
    r = admin.patch(f"/api/v1/collab-roles/{rep_id}", json={"end_date": "2026-06-30"})
    assert r.status_code == 200 and r.json()["end_date"] == "2026-06-30"
    # …but cannot blank a required qualifier.
    assert admin.patch(
        f"/api/v1/collab-roles/{rep_id}", json={"detail": None}
    ).status_code == 422

    # Members can read but not manage roles.
    assert member.get("/api/v1/collab-roles").status_code == 200
    assert member.post(
        "/api/v1/collab-roles",
        json={"person_id": pid, "role": "chair", "start_date": "2025-01-01"},
    ).status_code == 403
    assert member.patch(
        f"/api/v1/collab-roles/{rep_id}", json={"end_date": "2025-12-31"}
    ).status_code == 403
    assert member.delete(f"/api/v1/collab-roles/{rep_id}").status_code == 403

    assert admin.delete(f"/api/v1/collab-roles/{rep_id}").status_code == 204


def test_admin_contact_role_and_scoped_edits(admin):
    inst = admin.post("/api/v1/institutions", json={"name": "Contact University"}).json()
    other = admin.post("/api/v1/institutions", json={"name": "Elsewhere Institute"}).json()

    contact, contact_pid = _linked_member(
        admin, given="Ada", family="Contact", email="ada.contact@example.edu",
        career_stage="staff",
    )
    member, member_pid = _linked_member(
        admin, given="Mo", family="Member", email="mo.member@example.edu"
    )
    _, away_pid = _linked_member(
        admin, given="Ana", family="Away", email="ana.away@example.edu"
    )
    for pid, inst_id in (
        (contact_pid, inst["id"]),
        (member_pid, inst["id"]),
        (away_pid, other["id"]),
    ):
        r = admin.post(
            f"/api/v1/people/{pid}/affiliations",
            json={"institution_id": inst_id, "is_primary": True, "start_date": "2025-01-01"},
        )
        assert r.status_code == 201, r.text

    # The charter role is institution-scoped: no institution_id → rejected.
    r = admin.post(
        "/api/v1/collab-roles",
        json={"person_id": contact_pid, "role": "admin_contact", "start_date": "2025-01-01"},
    )
    assert r.status_code == 422
    role = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": contact_pid,
            "role": "admin_contact",
            "institution_id": inst["id"],
            "start_date": "2025-01-01",
        },
    )
    assert role.status_code == 201, role.text

    # Institution-scoped listing feeds the institution detail page.
    rows = admin.get(
        f"/api/v1/collab-roles?institution_id={inst['id']}&role=admin_contact"
    ).json()
    assert [x["person_id"] for x in rows] == [contact_pid]

    # Members record the charter institutional info on their own profile:
    # the position (free text behind "other") and research time…
    r = member.patch(
        f"/api/v1/people/{member_pid}",
        json={
            "career_stage": "other",
            "professional_title": "Research Scientist",
            "usmcc_percent": 50,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["professional_title"] == "Research Scientist"
    assert r.json()["usmcc_percent"] == 50
    # …bounded to a sensible percent range.
    assert member.patch(
        f"/api/v1/people/{member_pid}", json={"usmcc_percent": 150}
    ).status_code == 422

    # The registration form collects the same info.
    applied = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Tia",
            "family_name": "Titled",
            "email": "tia.titled@example.edu",
            "career_stage": "other",
            "professional_title": "Beam Physicist",
            "usmcc_percent": 25,
        },
    )
    assert applied.status_code == 201, applied.text
    fetched = admin.get(f"/api/v1/people/{applied.json()['id']}").json()
    assert fetched["professional_title"] == "Beam Physicist"
    assert fetched["usmcc_percent"] == 25
    # The free text belongs to "other" only: a listed stage drops it, on
    # registration and on edit alike.
    listed_stage = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Fay", "family_name": "Faculty", "email": "fay.faculty@example.edu",
              "career_stage": "faculty", "professional_title": "Ignored"},
    ).json()
    assert admin.get(f"/api/v1/people/{listed_stage['id']}").json()["professional_title"] is None

    # The admin contact keeps that info up to date for people currently at
    # their institution…
    r = contact.patch(
        f"/api/v1/people/{member_pid}",
        json={"usmcc_percent": 40, "career_stage": "staff"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["usmcc_percent"] == 40
    assert r.json()["career_stage"] == "staff"
    assert r.json()["professional_title"] is None  # cleared with the stage
    # …but cannot touch anything else…
    assert contact.patch(
        f"/api/v1/people/{member_pid}", json={"email": "hijack@example.edu"}
    ).status_code == 403
    # …and has no reach into other institutions.
    assert contact.patch(
        f"/api/v1/people/{away_pid}", json={"usmcc_percent": 10}
    ).status_code == 403

    # An ended term grants nothing.
    r = admin.patch(
        f"/api/v1/collab-roles/{role.json()['id']}", json={"end_date": "2025-12-31"}
    )
    assert r.status_code == 200
    assert contact.patch(
        f"/api/v1/people/{member_pid}", json={"usmcc_percent": 30}
    ).status_code == 403


def test_member_publication_flow(admin, monkeypatch):
    """Any member can register a publication, attach involved people, build a
    subset author list, and request collaboration review — but only the office
    can move it further or assign reviewers. Workflow steps notify the right
    people by email."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)

    editor, editor_pid = _linked_member(
        admin, given="Erin", family="Editor", email="erin.editor@example.edu"
    )
    friend, friend_pid = _linked_member(
        admin, given="Finn", family="Friend", email="finn.friend@example.edu"
    )

    r = editor.post(
        "/api/v1/publications",
        json={"title": "A Democratized Paper", "abstract": "Anyone can start one."},
    )
    assert r.status_code == 201, r.text
    pub = r.json()
    assert pub["status"] == "in_progress"
    # The creator is automatically a contact…
    assert [(pp["person"]["id"], pp["role"]) for pp in pub["people"]] == [(editor_pid, "contact")]

    # …and may edit the record and attach involved people from the directory.
    assert editor.patch(
        f"/api/v1/publications/{pub['id']}", json={"target_journal": "PRD"}
    ).status_code == 200
    r = editor.post(
        f"/api/v1/publications/{pub['id']}/people",
        json={"person_id": friend_pid, "role": "contributor", "contribution": "Detector plots"},
    )
    assert r.status_code == 201, r.text
    pp_friend = r.json()
    assert pp_friend["contribution"] == "Detector plots"

    # Contributions: the person edits their own, contacts can edit anyone's,
    # an uninvolved member cannot.
    r = friend.patch(
        f"/api/v1/publications/{pub['id']}/people/{pp_friend['id']}",
        json={"contribution": "Detector plots and simulation"},
    )
    assert r.status_code == 200 and r.json()["contribution"] == "Detector plots and simulation"
    r = editor.patch(
        f"/api/v1/publications/{pub['id']}/people/{pp_friend['id']}",
        json={"contribution": "Detector plots, simulation, and validation"},
    )
    assert r.status_code == 200
    outsider, _out_pid = _linked_member(
        admin, given="Uma", family="Uninvolved", email="uma.uninvolved@example.edu"
    )
    assert outsider.patch(
        f"/api/v1/publications/{pub['id']}/people/{pp_friend['id']}",
        json={"contribution": "vandalism"},
    ).status_code == 403

    # Reviewers stay office-assigned.
    assert editor.post(
        f"/api/v1/publications/{pub['id']}/people",
        json={"person_id": friend_pid, "role": "reviewer"},
    ).status_code == 403

    # An uninvolved member can neither edit nor attach people.
    assert friend.patch(
        f"/api/v1/publications/{pub['id']}", json={"title": "Hijacked"}
    ).status_code == 403
    assert friend.post(
        f"/api/v1/publications/{pub['id']}/people",
        json={"person_id": friend_pid, "role": "contact"},
    ).status_code == 403

    # Author list from just the involved people (no author periods needed).
    r = editor.post(
        f"/api/v1/publications/{pub['id']}/author-list",
        json={"cutoff_date": "2026-07-01", "scope": "involved"},
    )
    assert r.status_code == 201, r.text
    names = sorted(a["family_name"] for a in r.json()["snapshot"]["authors"])
    assert names == ["Editor", "Friend"]

    # Members cannot skip ahead in the workflow…
    assert editor.post(
        f"/api/v1/publications/{pub['id']}/status", json={"status": "published"}
    ).status_code == 403
    assert friend.post(
        f"/api/v1/publications/{pub['id']}/status", json={"status": "collab_review"}
    ).status_code == 403
    # …but a contact may request collaboration review, which emails the office.
    sent.clear()
    r = editor.post(
        f"/api/v1/publications/{pub['id']}/status", json={"status": "collab_review"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "collab_review"
    # Review requests go to the admin list plus the leadership (issue #166);
    # whoever holds a Council position in this run is included too.
    assert len(sent) == 1
    assert sent[0]["Subject"] == "Collaboration review requested: A Democratized Paper"
    assert "office@example.edu" in sent[0]["To"]
    assert "erin.editor@example.edu" not in sent[0]["To"]  # the requester knows
    assert "Erin Editor" in sent[0].get_content()

    # Suggested acknowledgment: generic until the office assigns reviewers.
    ack = editor.get(f"/api/v1/publications/{pub['id']}/acknowledgment").json()
    assert "US Muon Collider Collaboration" in ack["text"]
    assert ack["reviewers"] == []

    reviewer_person = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Rae",
            "family_name": "Reviewer",
            "email": "rae.reviewer@example.edu",
            "career_stage": "faculty",
        },
    ).json()
    # Assigning a reviewer emails them…
    sent.clear()
    assert admin.post(
        f"/api/v1/publications/{pub['id']}/people",
        json={"person_id": reviewer_person["id"], "role": "reviewer"},
    ).status_code == 201
    assert [(m["To"], m["Subject"]) for m in sent] == [
        ("rae.reviewer@example.edu", "Review request: A Democratized Paper")
    ]
    # …and they now appear in the suggested acknowledgment.
    ack = editor.get(f"/api/v1/publications/{pub['id']}/acknowledgment").json()
    assert ack["reviewers"] == ["Rae Reviewer"]
    assert "Rae Reviewer" in ack["text"]

    # Office status changes notify the paper's contacts.
    sent.clear()
    r = admin.post(f"/api/v1/publications/{pub['id']}/status", json={"status": "submitted"})
    assert r.status_code == 200, r.text
    assert [(m["To"], m["Subject"]) for m in sent] == [
        ("erin.editor@example.edu", "Publication status update: A Democratized Paper")
    ]
    assert "collab review to submitted" in sent[0].get_content()


def test_working_group_crud(admin):
    # Office creates a group.
    r = admin.post(
        "/api/v1/working-groups",
        json={"name": "Detector Simulation", "slug": "detector-sim", "description": "Sim work"},
    )
    assert r.status_code == 201, r.text
    wg = r.json()
    assert wg["slug"] == "detector-sim"
    assert wg["is_active"] is True
    assert wg["member_count"] == 0

    # Duplicate slug is rejected; malformed slug fails validation.
    assert admin.post(
        "/api/v1/working-groups", json={"name": "Dup", "slug": "detector-sim"}
    ).status_code == 409
    assert admin.post(
        "/api/v1/working-groups", json={"name": "Bad", "slug": "Not A Slug!"}
    ).status_code == 422

    # Office edits name/description/is_active.
    r = admin.patch(
        f"/api/v1/working-groups/{wg['id']}",
        json={"name": "Detector & Simulation", "is_active": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "Detector & Simulation"
    assert r.json()["is_active"] is False
    assert admin.patch("/api/v1/working-groups/999999", json={"name": "x"}).status_code == 404

    # Leadership Council areas: zero or more of REPRESENTATIVE_AREAS, matched
    # case-insensitively and normalized to the canonical names; unknown values
    # are rejected; null clears them.
    assert wg["areas"] is None
    r = admin.patch(
        f"/api/v1/working-groups/{wg['id']}", json={"areas": "experimental, THEORY"}
    )
    assert r.status_code == 200, r.text
    assert r.json()["areas"] == "Experimental, Theory"
    assert admin.patch(
        f"/api/v1/working-groups/{wg['id']}", json={"areas": "Detectors"}
    ).status_code == 422
    r = admin.post(
        "/api/v1/working-groups",
        json={"name": "Cooling", "slug": "cooling", "areas": "Accelerator"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["areas"] == "Accelerator"
    assert admin.post(
        "/api/v1/working-groups", json={"name": "Bad Area", "slug": "bad-area", "areas": "Nope"}
    ).status_code == 422
    r = admin.patch(f"/api/v1/working-groups/{wg['id']}", json={"areas": None})
    assert r.status_code == 200 and r.json()["areas"] is None

    # Members can see the list but cannot create or edit groups.
    member, pid = _linked_member(
        admin, given="Wanda", family="Groupless", email="wanda.groupless@example.edu"
    )
    assert member.get("/api/v1/working-groups").status_code == 200
    assert member.post(
        "/api/v1/working-groups", json={"name": "Rogue", "slug": "rogue"}
    ).status_code == 403
    assert member.patch(
        f"/api/v1/working-groups/{wg['id']}", json={"name": "Hijacked"}
    ).status_code == 403

    # A member may join a group themselves, but not enroll someone else.
    r = member.post(f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": pid})
    assert r.status_code == 201, r.text
    # The membership shows up on the person detail (profile page display).
    detail = member.get(f"/api/v1/people/{pid}").json()
    assert [w["slug"] for w in detail["working_groups"]] == ["detector-sim"]
    assert member.post(
        f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": pid}
    ).status_code == 409
    other = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Otto",
            "family_name": "Other",
            "email": "otto.other@example.edu",
            "career_stage": "postdoc",
        },
    ).json()
    assert member.post(
        f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": other["id"]}
    ).status_code == 403

    listed = admin.get("/api/v1/working-groups").json()
    assert {"slug": "detector-sim", "count": 1} in [
        {"slug": w["slug"], "count": w["member_count"]} for w in listed
    ]
    names = [p["family_name"] for p in admin.get(f"/api/v1/working-groups/{wg['id']}/members").json()]
    assert names == ["Groupless"]

    # A member may not remove someone else, but may leave themselves.
    assert admin.post(
        f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": other["id"]}
    ).status_code == 201
    assert member.delete(
        f"/api/v1/working-groups/{wg['id']}/members/{other['id']}"
    ).status_code == 403
    assert member.delete(
        f"/api/v1/working-groups/{wg['id']}/members/{pid}"
    ).status_code == 204
    assert member.get(f"/api/v1/people/{pid}").json()["working_groups"] == []
    # Leaving again is a 404 — no longer a member.
    assert member.delete(
        f"/api/v1/working-groups/{wg['id']}/members/{pid}"
    ).status_code == 404

    # The office can remove anyone.
    assert admin.delete(
        f"/api/v1/working-groups/{wg['id']}/members/{other['id']}"
    ).status_code == 204
    listed = admin.get("/api/v1/working-groups").json()
    assert {"slug": "detector-sim", "count": 0} in [
        {"slug": w["slug"], "count": w["member_count"]} for w in listed
    ]

    # Deleting a group is admin-only: neither a member nor the office may.
    assert member.delete(f"/api/v1/working-groups/{wg['id']}").status_code == 403
    assert admin.post(
        "/api/v1/auth/users",
        json={"username": "wg.officer", "password": "office-pw-123", "role": "office"},
    ).status_code == 201
    office = TestClient(app)
    assert office.post(
        "/api/v1/auth/login", json={"username": "wg.officer", "password": "office-pw-123"}
    ).status_code == 200
    assert office.delete(f"/api/v1/working-groups/{wg['id']}").status_code == 403

    # An admin deletes the group; memberships and coordinator roles go with it.
    assert admin.post(
        f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": pid}
    ).status_code == 201
    assert admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "wg_coordinator",
            "working_group_id": wg["id"],
            "start_date": "2025-01-01",
        },
    ).status_code == 201
    assert admin.delete(f"/api/v1/working-groups/{wg['id']}").status_code == 204
    assert admin.delete(f"/api/v1/working-groups/{wg['id']}").status_code == 404
    assert wg["id"] not in [w["id"] for w in admin.get("/api/v1/working-groups").json()]
    assert member.get(f"/api/v1/people/{pid}").json()["working_groups"] == []
    assert admin.get(f"/api/v1/collab-roles?person_id={pid}").json() == []


def test_member_stats(admin):
    # An active member with a research area and a US affiliation, so every
    # breakdown has at least one known row (the test stays self-sufficient).
    member, pid = _linked_member(
        admin, given="Ana", family="Areas", email="ana.areas@example.edu"
    )
    r = member.patch(
        f"/api/v1/people/{pid}",
        json={"research_areas": "Accelerator Physics", "usmcc_percent": 50},
    )
    assert r.status_code == 200, r.text
    inst = admin.post("/api/v1/institutions", json={"name": "Stats University"}).json()
    assert admin.post(
        f"/api/v1/people/{pid}/affiliations",
        json={"institution_id": inst["id"], "is_primary": True, "start_date": "2026-01-01"},
    ).status_code == 201

    r = admin.get("/api/v1/stats/members")
    assert r.status_code == 200, r.text
    stats = r.json()

    # The status breakdown covers every person record.
    by_status = {row["label"]: row["count"] for row in stats["by_status"]}
    assert sum(by_status.values()) == stats["total_people"] > 0
    assert stats["active"] == by_status.get("active", 0) > 0

    # career_stage is NOT NULL, so the stage breakdown covers all actives.
    assert sum(row["count"] for row in stats["by_career_stage"]) == stats["active"]

    # Everyone active in this run went through a recorded pending→active
    # transition, so the growth series accounts for at least all of them.
    assert sum(row["count"] for row in stats["new_members_by_month"]) >= stats["active"]
    # The series is a contiguous, ordered run of YYYY-MM buckets.
    months = [row["month"] for row in stats["new_members_by_month"]]
    assert months == sorted(months)
    assert all(len(m) == 7 and m[4] == "-" for m in months)

    # Voting members and US-based members are subsets of the active members
    # (non-voting is presented as active - voting, so the bound covers both).
    assert 0 <= stats["voting"] <= stats["active"]
    assert 1 <= stats["us_active"] <= stats["active"]
    assert stats["institutions_with_active"] >= 1

    # Effort aggregates cover the active members who reported usmcc_percent —
    # at least the 50% reported above.
    assert 1 <= stats["usmcc_reporting"] <= stats["active"]
    assert 0 < stats["avg_usmcc_percent"] <= 100
    # The percent-time buckets partition exactly the members reporting.
    assert sum(row["count"] for row in stats["by_usmcc_percent"]) == stats["usmcc_reporting"]
    by_pct = {row["label"]: row["count"] for row in stats["by_usmcc_percent"]}
    assert by_pct.get("50-100%", 0) >= 1  # the 50% reported above
    assert stats["usmcc_fte"] >= 0.5
    # avg × reporting and summed FTE describe the same underlying values.
    expected_fte = stats["avg_usmcc_percent"] * stats["usmcc_reporting"] / 100
    assert abs(stats["usmcc_fte"] - expected_fte) < 1e-6

    areas = {row["label"]: row["count"] for row in stats["by_research_area"]}
    assert areas.get("Accelerator Physics", 0) >= 1

    # Requires authentication.
    fresh = TestClient(app)
    assert fresh.get("/api/v1/stats/members").status_code == 401


def test_imported_members_counted_in_growth_stats(admin, tmp_path):
    # The CSV/XLSX importers create people directly as active, bypassing the
    # status-change endpoint; they must still record the transition-to-active
    # event that the "new members per month" chart is built from (issue #41).
    from app.cli import import_members

    csv_file = tmp_path / "members.csv"
    csv_file.write_text(
        "given_name,family_name,email,orcid,institution_short_name,"
        "career_stage,start_date,is_author\n"
        "Imre,Importson,imre.importson@example.edu,,ImpU,faculty,2019-05-01,false\n"
    )
    import_members(csv_path=csv_file, dry_run=False)

    people = admin.get("/api/v1/people", params={"q": "imre.importson"}).json()
    assert len(people) == 1
    pid = people[0]["id"]
    events = admin.get(f"/api/v1/people/{pid}/events").json()
    assert [(e["to_status"], e["effective_date"]) for e in events] == [
        ("active", "2019-05-01")
    ]

    # The growth series buckets the import under its start_date month.
    stats = admin.get("/api/v1/stats/members").json()
    months = {row["month"]: row["count"] for row in stats["new_members_by_month"]}
    assert months.get("2019-05", 0) >= 1

    # Re-importing (upsert) must not duplicate the activation event.
    import_members(csv_path=csv_file, dry_run=False)
    assert len(admin.get(f"/api/v1/people/{pid}/events").json()) == 1


def test_import_members_institution_move(admin, tmp_path):
    # Re-importing a member whose primary affiliation moved to another
    # institution must close the old open primary with the API's move
    # semantics instead of inserting a second open primary, which trips
    # uq_one_open_primary_affiliation and rolls back the whole import
    # (issue #54).
    from app.cli import import_members

    header = (
        "given_name,family_name,email,orcid,institution_short_name,"
        "career_stage,start_date,is_author\n"
    )

    def run(inst: str, start: str) -> None:
        csv_file = tmp_path / "members.csv"
        csv_file.write_text(
            header
            + f"Mona,Moverson,mona.moverson@example.edu,,{inst},faculty,{start},false\n"
        )
        import_members(csv_path=csv_file, dry_run=False)

    run("MovA", "2024-01-10")
    run("MovB", "2025-03-01")

    pid = admin.get("/api/v1/people", params={"q": "mona.moverson"}).json()[0]["id"]
    person = admin.get(f"/api/v1/people/{pid}").json()
    affils = sorted(person["affiliations"], key=lambda x: x["start_date"])
    assert [a["institution"]["short_name"] for a in affils] == ["MovA", "MovB"]
    # The old row ends ON the move date (inclusive on both ends, issue #67).
    assert affils[0]["end_date"] == "2025-03-01"
    assert affils[1]["end_date"] is None

    # A same-day move is a correction: the superseded row is deleted.
    run("MovC", "2025-03-01")
    person = admin.get(f"/api/v1/people/{pid}").json()
    open_affils = [x for x in person["affiliations"] if x["end_date"] is None]
    assert [x["institution"]["short_name"] for x in open_affils] == ["MovC"]
    assert all(x["institution"]["short_name"] != "MovB" for x in person["affiliations"])

    # A start date before the current affiliation's start can't be applied as
    # a move; the row's affiliation change is skipped, not stacked or crashed.
    run("MovD", "2020-01-01")
    person = admin.get(f"/api/v1/people/{pid}").json()
    open_affils = [x for x in person["affiliations"] if x["end_date"] is None]
    assert [x["institution"]["short_name"] for x in open_affils] == ["MovC"]

    # Re-importing at the current institution stays idempotent.
    run("MovC", "2026-01-01")
    person = admin.get(f"/api/v1/people/{pid}").json()
    assert len([x for x in person["affiliations"] if x["end_date"] is None]) == 1


def test_import_members_xlsx_institution_move(admin, tmp_path):
    # Same as above through the XLSX importer path (issue #54).
    from datetime import datetime

    import openpyxl

    from app.cli import import_members_xlsx

    header = [
        "Timestamp",
        "According to this definition, are you registering to be a voting "
        "or non-voting member of USMCC?",
        "First Name",
        "Middle Name",
        "Last Name",
        "Primary Affiliation",
        "Any additional affiliations",
        "Email",
        "ORCID ID (if available)",
        "Position",
        "Area(s) of Expertise",
        "What percent of your research time do you expect to spend on muon "
        "colliders in the next few years?",
    ]

    def run(inst: str, ts: "datetime") -> None:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Members"
        ws.append(header)
        ws.append(
            [ts, "Voting member", "Xavier", None, "Xlsxson", inst, None,
             "xavier.xlsxson@example.edu", None, "Faculty",
             "Accelerator Physics", "10-24%"]
        )
        path = tmp_path / "members.xlsx"
        wb.save(path)
        import_members_xlsx(
            xlsx_path=path, sheet="Members", authors_from_voting=False, dry_run=False
        )

    run("Xlsx Institute A", datetime(2025, 4, 10))
    run("Xlsx Institute B", datetime(2025, 9, 2))

    pid = admin.get("/api/v1/people", params={"q": "xavier.xlsxson"}).json()[0]["id"]
    person = admin.get(f"/api/v1/people/{pid}").json()
    affils = sorted(person["affiliations"], key=lambda x: x["start_date"])
    assert [a["institution"]["name"] for a in affils] == [
        "Xlsx Institute A",
        "Xlsx Institute B",
    ]
    assert affils[0]["end_date"] == "2025-09-02"
    assert affils[1]["end_date"] is None


def test_import_members_xlsx_percent_time(admin, tmp_path):
    # The registration form asks for percent of research time as a range
    # ('10-24%'); the importer stores the midpoint in usmcc_percent, and
    # non-answers ('Too unsure to estimate here') stay unset.
    from datetime import datetime

    import openpyxl

    from app.cli import import_members_xlsx

    header = [
        "Timestamp",
        "According to this definition, are you registering to be a voting "
        "or non-voting member of USMCC?",
        "First Name",
        "Middle Name",
        "Last Name",
        "Primary Affiliation",
        "Any additional affiliations",
        "Email",
        "ORCID ID (if available)",
        "Position",
        "Area(s) of Expertise",
        "What percent of your research time do you expect to spend on muon "
        "colliders in the next few years?",
    ]

    def build(rows):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Members"
        ws.append(header)
        for r in rows:
            ws.append(r)
        path = tmp_path / "members.xlsx"
        wb.save(path)
        return path

    common = [datetime(2025, 4, 10), "Voting member"]
    path = build(
        [
            common
            + ["Pia", None, "Percentson", "PctU", None,
               "pia.percentson@example.edu", None, "Faculty",
               "Accelerator Physics", "10-24%"],
            common
            + ["Ulla", None, "Unsure", "PctU", None,
               "ulla.unsure@example.edu", None, "Postdoc",
               "Accelerator Physics", "Too unsure to estimate here"],
        ]
    )
    import_members_xlsx(
        xlsx_path=path, sheet="Members", authors_from_voting=False, dry_run=False
    )

    pia = admin.get("/api/v1/people", params={"q": "pia.percentson"}).json()[0]
    assert admin.get(f"/api/v1/people/{pia['id']}").json()["usmcc_percent"] == 17
    ulla = admin.get("/api/v1/people", params={"q": "ulla.unsure"}).json()[0]
    assert admin.get(f"/api/v1/people/{ulla['id']}").json()["usmcc_percent"] is None

    # Re-import (upsert): a real answer updates the stored value, and a
    # non-answer must not wipe one that exists.
    path = build(
        [
            common
            + ["Pia", None, "Percentson", "PctU", None,
               "pia.percentson@example.edu", None, "Faculty",
               "Accelerator Physics", "Too unsure to estimate here"],
            common
            + ["Ulla", None, "Unsure", "PctU", None,
               "ulla.unsure@example.edu", None, "Postdoc",
               "Accelerator Physics", "50-100%"],
        ]
    )
    import_members_xlsx(
        xlsx_path=path, sheet="Members", authors_from_voting=False, dry_run=False
    )
    assert admin.get(f"/api/v1/people/{pia['id']}").json()["usmcc_percent"] == 17
    assert admin.get(f"/api/v1/people/{ulla['id']}").json()["usmcc_percent"] == 75


def test_import_members_xlsx_public_column(admin, tmp_path):
    # The old system's spreadsheet carries a "Public" column ('Opt out' kept
    # the member off muoncollider.us/people). Imported accounts must follow
    # the selection they had (issue #173): an explicit answer decides, a
    # blank cell keeps the stored value.
    from datetime import datetime

    import openpyxl

    from app.cli import import_members_xlsx

    header = [
        "Timestamp",
        "According to this definition, are you registering to be a voting "
        "or non-voting member of USMCC?",
        "First Name",
        "Middle Name",
        "Last Name",
        "Primary Affiliation",
        "Any additional affiliations",
        "Email",
        "ORCID ID (if available)",
        "Position",
        "Area(s) of Expertise",
        "Public",
    ]

    def build(rows):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Members"
        ws.append(header)
        for r in rows:
            ws.append(r)
        path = tmp_path / "members.xlsx"
        wb.save(path)
        return path

    def person(email_fragment: str) -> dict:
        hit = admin.get("/api/v1/people", params={"q": email_fragment}).json()[0]
        return admin.get(f"/api/v1/people/{hit['id']}").json()

    common = [datetime(2025, 4, 10), "Non-voting member"]
    path = build(
        [
            common + ["Olive", None, "Optout", "PubColU", None,
                      "olive.optout@example.edu", None, "Faculty",
                      "Accelerator Physics", "Opt out"],
            common + ["Ivan", None, "Included", "PubColU", None,
                      "ivan.included@example.edu", None, "Faculty",
                      "Accelerator Physics", "Include me"],
            common + ["Bela", None, "Blank", "PubColU", None,
                      "bela.blank@example.edu", None, "Faculty",
                      "Accelerator Physics", None],
        ]
    )
    import_members_xlsx(
        xlsx_path=path, sheet="Members", authors_from_voting=False, dry_run=False
    )
    assert person("olive.optout")["public_listing_consent"] is False
    assert person("ivan.included")["public_listing_consent"] is True
    # A blank answer never publishes anyone.
    assert person("bela.blank")["public_listing_consent"] is False

    # Re-import with blank cells: stored selections survive.
    path = build(
        [
            common + ["Ivan", None, "Included", "PubColU", None,
                      "ivan.included@example.edu", None, "Faculty",
                      "Accelerator Physics", None],
            common + ["Olive", None, "Optout", "PubColU", None,
                      "olive.optout@example.edu", None, "Faculty",
                      "Accelerator Physics", None],
        ]
    )
    import_members_xlsx(
        xlsx_path=path, sheet="Members", authors_from_voting=False, dry_run=False
    )
    assert person("ivan.included")["public_listing_consent"] is True
    assert person("olive.optout")["public_listing_consent"] is False

    # A sheet without the column (older export) touches nothing.
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Members"
    ws.append(header[:-1])
    ws.append(common + ["Ivan", None, "Included", "PubColU", None,
                        "ivan.included@example.edu", None, "Faculty",
                        "Accelerator Physics"])
    old_path = tmp_path / "members-old.xlsx"
    wb.save(old_path)
    import_members_xlsx(
        xlsx_path=old_path, sheet="Members", authors_from_voting=False, dry_run=False
    )
    assert person("ivan.included")["public_listing_consent"] is True


def test_import_members_xlsx_keeps_unmapped_position(admin, tmp_path):
    """A Position the importer can't map to a career stage ("FNAL emeritus")
    is kept as the professional title so the public page can show it instead
    of "Other" (issue #205); a title the member already set is never
    overwritten; recognized positions set no title; and double spaces in
    name cells are collapsed."""
    from datetime import datetime

    import openpyxl

    from app.cli import import_members_xlsx

    header = [
        "Timestamp", "According to this definition, are you registering",
        "First Name", "Middle Name", "Last Name", "Primary Affiliation",
        "Any additional affiliations", "Email", "ORCID ID (if available)",
        "Position", "Area(s) of Expertise",
    ]

    def build(rows):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Members"
        ws.append(header)
        for r in rows:
            ws.append(r)
        path = tmp_path / "members.xlsx"
        wb.save(path)
        return path

    def person(email_fragment: str) -> dict:
        hit = admin.get("/api/v1/people", params={"q": email_fragment}).json()[0]
        return admin.get(f"/api/v1/people/{hit['id']}").json()

    common = [datetime(2025, 4, 10), "Non-voting member"]
    rows = [
        common + ["Daniel", None, "Emeritus", "TitleU", None,
                  "daniel.emeritus@example.edu", None, "FNAL  emeritus", "Accelerator Physics"],
        common + ["Fiona", None, "Faculty", "TitleU", None,
                  "fiona.faculty@example.edu", None, "Faculty", "Accelerator Physics"],
        common + ["Michael ", " ", "Spaces", "TitleU", None,
                  "michael.spaces@example.edu", None, "Lab Emeritus", "Accelerator Physics"],
    ]
    import_members_xlsx(xlsx_path=build(rows), sheet="Members", authors_from_voting=False, dry_run=False)
    d = person("daniel.emeritus")
    assert d["career_stage"] == "other" and d["professional_title"] == "FNAL emeritus"
    f = person("fiona.faculty")
    assert f["career_stage"] == "faculty" and f["professional_title"] is None
    m = person("michael.spaces")
    assert (m["given_name"], m["middle_name"], m["professional_title"]) == ("Michael", None, "Lab Emeritus")

    # The member's own edit survives a re-import; a blank gets backfilled.
    admin.patch(f"/api/v1/people/{d['id']}", json={"professional_title": "Scientist Emeritus"})
    admin.patch(f"/api/v1/people/{m['id']}", json={"professional_title": None})
    import_members_xlsx(xlsx_path=build(rows), sheet="Members", authors_from_voting=False, dry_run=False)
    assert person("daniel.emeritus")["professional_title"] == "Scientist Emeritus"
    assert person("michael.spaces")["professional_title"] == "Lab Emeritus"


def test_import_members_xlsx_voting_eligibility(admin, tmp_path):
    # A blank voting answer must not grant the flag, and explicit voting
    # requests are subject to the same charter rules the API enforces:
    # active, non-student, currently at a US institution (issue #58).
    from datetime import datetime

    import openpyxl

    from app.cli import import_members_xlsx

    header = [
        "Timestamp",
        "According to this definition, are you registering to be a voting "
        "or non-voting member of USMCC?",
        "First Name",
        "Middle Name",
        "Last Name",
        "Primary Affiliation",
        "Any additional affiliations",
        "Email",
        "ORCID ID (if available)",
        "Position",
        "Area(s) of Expertise",
        "What percent of your research time do you expect to spend on muon "
        "colliders in the next few years?",
    ]

    admin.post(
        "/api/v1/institutions",
        json={"name": "Xlsx Overseas Institute", "country": "Japan", "is_us": False},
    )

    def run(rows):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Members"
        ws.append(header)
        for r in rows:
            ws.append(r)
        path = tmp_path / "members.xlsx"
        wb.save(path)
        import_members_xlsx(
            xlsx_path=path, sheet="Members", authors_from_voting=True, dry_run=False
        )

    ts = datetime(2025, 4, 10)
    run(
        [
            # Blank answer: imports as non-voting, not voting.
            [ts, None, "Blanche", None, "Blankvote", "Xlsx Voting University", None,
             "blanche.blankvote@example.edu", None, "Faculty",
             "Accelerator Physics", "10-24%"],
            # A grad student's voting request is dropped (charter rule).
            [ts, "Voting member", "Stu", None, "Studentvote", "Xlsx Voting University",
             None, "stu.studentvote@example.edu", None, "Graduate Student",
             "Detector R&D", "10-24%"],
            # A voting request from a non-US institution is dropped too.
            [ts, "Voting member", "Oli", None, "Overseasvote", "Xlsx Overseas Institute",
             None, "oli.overseasvote@example.edu", None, "Faculty",
             "Accelerator Physics", "10-24%"],
            # An eligible request is granted (and opens an author period).
            [ts, "Voting member", "Val", None, "Validvote", "Xlsx Voting University",
             None, "val.validvote@example.edu", None, "Faculty",
             "Accelerator Physics", "10-24%"],
        ]
    )

    def fetch(q):
        pid = admin.get("/api/v1/people", params={"q": q}).json()[0]["id"]
        return admin.get(f"/api/v1/people/{pid}").json()

    assert fetch("blanche.blankvote")["is_voting"] is False
    assert fetch("stu.studentvote")["is_voting"] is False
    assert fetch("oli.overseasvote")["is_voting"] is False
    val = fetch("val.validvote")
    assert val["is_voting"] is True

    # authors_from_voting only opens periods for members actually granted
    # the flag.
    assert admin.get(f"/api/v1/people/{val['id']}/author-periods").json() != []
    ineligible = fetch("stu.studentvote")
    assert admin.get(f"/api/v1/people/{ineligible['id']}/author-periods").json() == []

    # Re-import (upsert) with a blank answer keeps the stored flag rather
    # than silently revoking (or granting) voting membership.
    run(
        [
            [ts, None, "Val", None, "Validvote", "Xlsx Voting University", None,
             "val.validvote@example.edu", None, "Faculty",
             "Accelerator Physics", "10-24%"],
        ]
    )
    assert fetch("val.validvote")["is_voting"] is True
    # …and an explicit "non-voting" answer clears it.
    run(
        [
            [ts, "Non-voting member", "Val", None, "Validvote", "Xlsx Voting University",
             None, "val.validvote@example.edu", None, "Faculty",
             "Accelerator Physics", "10-24%"],
        ]
    )
    assert fetch("val.validvote")["is_voting"] is False


def test_import_members_warns_on_bad_start_date(admin, tmp_path, capsys):
    # An unparseable start_date must not silently become today with no trace
    # (issue #66): the row still imports, but with a per-row warning.
    from app.cli import import_members

    csv_file = tmp_path / "members.csv"
    csv_file.write_text(
        "given_name,family_name,email,orcid,institution_short_name,"
        "career_stage,start_date,is_author\n"
        "Dana,Dateson,dana.dateson@example.edu,,DateU,faculty,07/15/2024,false\n"
    )
    import_members(csv_path=csv_file, dry_run=False)
    out = capsys.readouterr().out
    assert "unparseable start_date '07/15/2024'" in out
    assert len(admin.get("/api/v1/people", params={"q": "dana.dateson"}).json()) == 1


def test_import_members_xlsx_warns_on_bad_timestamp(admin, tmp_path, capsys):
    # A non-date Timestamp cell must not silently become today either
    # (issue #66).
    import openpyxl

    from app.cli import import_members_xlsx

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Members"
    ws.append(
        ["Timestamp",
         "According to this definition, are you registering to be a voting "
         "or non-voting member of USMCC?",
         "First Name", "Middle Name", "Last Name", "Primary Affiliation",
         "Any additional affiliations", "Email", "ORCID ID (if available)",
         "Position", "Area(s) of Expertise",
         "What percent of your research time do you expect to spend on muon "
         "colliders in the next few years?"]
    )
    ws.append(
        ["07/15/2024", "Non-voting member", "Tim", None, "Stampson",
         "Stamp University", None, "tim.stampson@example.edu", None,
         "Faculty", "Accelerator Physics", "10-24%"]
    )
    path = tmp_path / "members.xlsx"
    wb.save(path)
    import_members_xlsx(
        xlsx_path=path, sheet="Members", authors_from_voting=False, dry_run=False
    )
    out = capsys.readouterr().out
    assert "Timestamp '07/15/2024' is not a date cell" in out
    assert len(admin.get("/api/v1/people", params={"q": "tim.stampson"}).json()) == 1


def test_percent_time_fraction_cells():
    # Excel stores a cell *displayed* as "25%" as the float 0.25, which used
    # to round to 0 and record 0% effort (issue #66); fractions in (0, 1]
    # scale back to percent. Range strings and plain numbers are unchanged.
    from app.cli import _percent_time

    assert _percent_time(0.25) == 25
    assert _percent_time(0.5) == 50
    assert _percent_time(1) == 100  # a percent-formatted 100%
    assert _percent_time(0) == 0
    assert _percent_time(50) == 50
    assert _percent_time("0-10%") == 5
    assert _percent_time(150) is None
    assert _percent_time(None) is None


def test_import_members_infile_duplicate_rows(admin, tmp_path):
    # The session is autoflush=False, so pending rows used to be invisible to
    # the dedup SELECTs: the same email twice in one CSV produced a second
    # activation event (double-counting growth stats), a second open primary
    # affiliation, and a second author period — the latter two roll back the
    # whole import on their constraints (issue #66).
    from app.cli import import_members

    csv_file = tmp_path / "members.csv"
    row = "Dupla,Duplison,dupla.duplison@example.edu,,DupU,faculty,2024-02-01,true\n"
    csv_file.write_text(
        "given_name,family_name,email,orcid,institution_short_name,"
        "career_stage,start_date,is_author\n" + row + row
    )
    import_members(csv_path=csv_file, dry_run=False)

    pid = admin.get("/api/v1/people", params={"q": "dupla.duplison"}).json()[0]["id"]
    events = admin.get(f"/api/v1/people/{pid}/events").json()
    assert [e["to_status"] for e in events] == ["active"]
    assert len(admin.get(f"/api/v1/people/{pid}/author-periods").json()) == 1
    person = admin.get(f"/api/v1/people/{pid}").json()
    assert len([a for a in person["affiliations"] if a["end_date"] is None]) == 1


def test_import_talks_xlsx_infile_duplicate_rows(admin, tmp_path):
    # Same autoflush=False pitfall in the talks importer: the duplicate
    # SELECT must see talks pending from earlier rows of the same file
    # (issue #66).
    from datetime import datetime

    import openpyxl

    from app.cli import import_talks_xlsx

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Assigned Talks"
    ws.append(["Date", "Conference", "Topic", "Name", "Plenary/Parallel",
               "Invited/Contributed", "URL", "Notes"])
    row = [datetime(2025, 5, 6), "DupConf 2025", "Duplicated Topic", None,
           "Plenary", "Invited", None, None]
    ws.append(row)
    ws.append(row)
    path = tmp_path / "talks.xlsx"
    wb.save(path)
    import_talks_xlsx(xlsx_path=path, sheet="Assigned Talks", dry_run=False)

    talks = admin.get("/api/v1/talks").json()
    assert len([t for t in talks if t["title"] == "Duplicated Topic"]) == 1


def test_publication_short_code_survives_gaps(admin):
    # _next_short_code must allocate one past the highest existing suffix; a
    # row count re-issues an existing code once the sequence has gaps and the
    # unique constraint turns the next create into a 500 (issue #66).
    from sqlalchemy import text

    from app.db import engine

    first = admin.post(
        "/api/v1/publications", json={"title": "Gap One", "pub_type": "proceedings"}
    ).json()
    second = admin.post(
        "/api/v1/publications", json={"title": "Gap Two", "pub_type": "proceedings"}
    ).json()
    assert second["short_code"] > first["short_code"]

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM publications WHERE id = :id"), {"id": first["id"]})

    r = admin.post(
        "/api/v1/publications", json={"title": "Gap Three", "pub_type": "proceedings"}
    )
    assert r.status_code == 201, r.text
    assert r.json()["short_code"] > second["short_code"]


def test_publication_short_code_collision_retries(admin, monkeypatch):
    # Two concurrent creates can compute the same code; the loser must retry
    # with a fresh code instead of surfacing the IntegrityError as a 500
    # (issue #66).
    import app.routers.publications as pubs_router

    first = admin.post(
        "/api/v1/publications", json={"title": "Race One", "pub_type": "note"}
    ).json()

    real = pubs_router._next_short_code
    calls = []

    def collide_once(db, pub_type):
        calls.append(pub_type)
        if len(calls) == 1:
            return first["short_code"]
        return real(db, pub_type)

    monkeypatch.setattr(pubs_router, "_next_short_code", collide_once)
    r = admin.post("/api/v1/publications", json={"title": "Race Two", "pub_type": "note"})
    assert r.status_code == 201, r.text
    assert r.json()["short_code"] != first["short_code"]
    assert len(calls) == 2


# --- ORCID sign-in & registration approval (issue #50) -------------------------


def _orcid_signin(monkeypatch, orcid_id, name):
    """Drive the full OAuth round trip with a faked code exchange; returns a
    fresh client (carrying whatever cookie the callback set) and the
    redirect. Starting at /orcid/login matters: the callback only accepts a
    state whose nonce matches the cookie minted there (issue #62)."""
    from urllib.parse import parse_qs, urlparse

    from app.routers import auth as auth_router

    async def fake_exchange(code, redirect_uri):
        return {"orcid": orcid_id, "name": name}

    monkeypatch.setattr(auth_router.orcid_svc, "exchange_code", fake_exchange)
    c = TestClient(app)
    r = c.get("/api/v1/auth/orcid/login", follow_redirects=False)
    assert r.status_code == 307, r.text
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = c.get(
        f"/api/v1/auth/orcid/callback?code=fake&state={state}", follow_redirects=False
    )
    return c, r


def _no_session_cookie(r) -> bool:
    """True when the response granted no login session. (The callback always
    sends one Set-Cookie clearing its single-use state cookie, so 'no
    set-cookie at all' is not the right check.)"""
    return not any(
        c.startswith("usmccdb_session=") for c in r.headers.get_list("set-cookie")
    )


def _orcid_register(admin, monkeypatch, orcid_id, given, family, email, **extra):
    """An ORCID sign-in that matches nothing, then the registration form:
    the person (carrying the authenticated iD) and the login are created
    together on submit. Returns (client, person id, login id)."""
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    c, r = _orcid_signin(monkeypatch, orcid_id, f"{given} {family}")
    assert r.headers["location"] == "/register?welcome=orcid", r.headers
    r = c.post(
        "/api/v1/people/register",
        json={"given_name": given, "family_name": family, "email": email, **extra},
    )
    assert r.status_code == 201, r.text
    pid = admin.get("/api/v1/people", params={"q": email}).json()[0]["id"]
    uid = next(u["id"] for u in admin.get("/api/v1/auth/users").json() if u["orcid"] == orcid_id)
    return c, pid, uid


def test_orcid_stranger_gets_no_access_until_approved(admin, monkeypatch):
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    orcid = "0000-0002-1825-0097"

    stranger, r = _orcid_signin(monkeypatch, orcid, "Josiah Carberry")
    assert r.status_code == 307, r.text
    assert r.headers["location"] == "/register?welcome=orcid"
    # No session, and — crucially — no record yet: the sign-in only parks
    # the authenticated iD in a cookie for the form. Closing the form
    # leaves nothing behind for the office to clean up.
    assert _no_session_cookie(r)
    assert stranger.get("/api/v1/auth/me").status_code == 401
    assert admin.get("/api/v1/people", params={"q": "Carberry"}).json() == []
    assert all(u["orcid"] != orcid for u in admin.get("/api/v1/auth/users").json())
    assert not [
        a for a in admin.get("/api/v1/alerts").json()["pending_registrations"]
        if "Carberry" in a["name"]
    ]

    # The form reads the iD and profile name to prefill; without the
    # sign-in there is nothing waiting.
    reg = stranger.get("/api/v1/auth/orcid/registration")
    assert reg.status_code == 200, reg.text
    assert reg.json() == {
        "orcid": orcid,
        "name": "Josiah Carberry",
        "given_name": "Josiah",
        "family_name": "Carberry",
        "name_match": False,
    }
    assert TestClient(app).get("/api/v1/auth/orcid/registration").status_code == 404

    # Submitting creates the pending person with the authenticated iD and
    # its login, in one go.
    form = {
        "given_name": "Josiah",
        "family_name": "Carberry",
        "email": "josiah.carberry@example.edu",
        "career_stage": "faculty",
        "institution_name": "Brown University",
        "institution_is_us": True,
    }
    r = stranger.post("/api/v1/people/register", json=form)
    assert r.status_code == 201, r.text
    # Non-office registration answers with the neutral acknowledgement only
    # (issue #62); the record itself shows the completed registration.
    assert set(r.json()) == {"detail"}
    pend = admin.get("/api/v1/people", params={"status": "pending", "q": "Carberry"}).json()
    assert len(pend) == 1
    pid = pend[0]["id"]
    assert pend[0]["orcid"] == orcid
    assert pend[0]["email"] == "josiah.carberry@example.edu"
    events = admin.get(f"/api/v1/people/{pid}/events").json()
    assert [e["to_status"] for e in events] == ["pending"]
    login = next(u for u in admin.get("/api/v1/auth/users").json() if u["orcid"] == orcid)
    assert login["person_id"] == pid and login["role"] == "member"

    # The submission asked the approvers to review it.
    assert len(sent) == 1
    assert "office@example.edu" in sent[0]["To"]
    assert sent[0]["Subject"] == "New membership registration: Josiah Carberry"

    # The hand-off cookie was spent: a resubmission (double click, reload)
    # creates nothing more — it is a duplicate for the office, like any
    # other registration with a known email.
    assert stranger.get("/api/v1/auth/orcid/registration").status_code == 404
    r = stranger.post("/api/v1/people/register", json=form)
    assert r.status_code == 201, r.text
    assert len(admin.get("/api/v1/people", params={"q": "Carberry"}).json()) == 1
    assert len(admin.get("/api/v1/auth/users").json()) == len(
        {u["id"] for u in admin.get("/api/v1/auth/users").json()}
    )
    assert sent[-1]["Subject"] == "Duplicate membership registration: Josiah Carberry"

    # Still no access while pending: no session was ever granted, and a
    # fresh ORCID sign-in parks at the login page without one.
    assert stranger.get("/api/v1/people").status_code == 401
    parked, r = _orcid_signin(monkeypatch, orcid, "Josiah Carberry")
    assert r.headers["location"] == "/login?error=membership_pending"
    assert _no_session_cookie(r)

    # Approval opens the door: a new ORCID sign-in lands on the home page.
    assert admin.post(
        f"/api/v1/people/{pid}/status", json={"status": "active"}
    ).status_code == 200
    approved, r = _orcid_signin(monkeypatch, orcid, "Josiah Carberry")
    assert r.headers["location"] == "/"
    assert approved.get("/api/v1/people").status_code == 200
    assert approved.get("/api/v1/auth/me").json()["person_id"] == pid


def test_orcid_handoff_cookie_is_the_only_way_to_carry_an_orcid(admin, monkeypatch):
    """A plain form submission — no sign-in — never gets an ORCID iD or a
    login, and a forged hand-off cookie is ignored."""
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    c = TestClient(app)
    c.cookies.set("usmccdb_orcid_registration", "forged")
    r = c.post(
        "/api/v1/people/register",
        json={"given_name": "Plain", "family_name": "Former", "email": "plain.former@example.edu"},
    )
    assert r.status_code == 201, r.text
    person = admin.get("/api/v1/people", params={"q": "plain.former"}).json()[0]
    assert person["orcid"] is None
    assert all(u["person_id"] != person["id"] for u in admin.get("/api/v1/auth/users").json())


def test_orcid_rejected_registration_turned_away(admin, monkeypatch):
    stranger, pid, _ = _orcid_register(
        admin, monkeypatch, "0000-0003-1111-2222", "Rae", "Jected", "rae.jected@example.edu"
    )
    admin.post(f"/api/v1/people/{pid}/status", json={"status": "rejected"})

    # The rejection keeps future sign-ins out.
    assert stranger.get("/api/v1/people").status_code == 401
    _, r = _orcid_signin(monkeypatch, "0000-0003-1111-2222", "Rae Jected")
    assert r.headers["location"] == "/login?error=membership_rejected"
    assert _no_session_cookie(r)


def test_orcid_admin_without_membership(admin, monkeypatch):
    """An ORCID registration is a pending person plus its login; an admin
    can drop that person whatever the login's role. As a member the login
    then has no access (nothing approved to point at); made office/admin it
    is a non-member account."""
    orcid_id = "0000-0003-4444-5555"
    stranger, pid, uid = _orcid_register(
        admin, monkeypatch, orcid_id, "Nora", "Member", "nora.member@example.edu"
    )

    # Removing the person from a member-role login works, and the login is
    # then blocked at the membership gate rather than let through it.
    r = admin.delete(f"/api/v1/auth/users/{uid}/person")
    assert r.status_code == 200, r.text
    assert r.json()["person_id"] is None and r.json()["role"] == "member"
    assert admin.get(f"/api/v1/people/{pid}").status_code == 404
    assert admin.get("/api/v1/people", params={"q": "nora.member"}).json() == []
    blocked, r = _orcid_signin(monkeypatch, orcid_id, "Nora Member")
    assert r.headers["location"] == "/login?error=account_unlinked"
    assert _no_session_cookie(r)
    # No second pending person was provisioned: the login exists.
    assert admin.get("/api/v1/people", params={"q": "nora.member"}).json() == []

    # As admin the same login is a legitimate non-member account: a fresh
    # sign-in reuses it — no new pending person, no registration redirect.
    assert admin.patch(f"/api/v1/auth/users/{uid}", json={"role": "admin"}).status_code == 200
    again, r = _orcid_signin(monkeypatch, orcid_id, "Nora Member")
    assert r.headers["location"] == "/"
    assert again.get("/api/v1/auth/users").status_code == 200
    assert admin.get("/api/v1/people", params={"q": "nora.member"}).json() == []

    # Nothing left to remove.
    assert admin.delete(f"/api/v1/auth/users/{uid}/person").status_code == 400


def test_remove_user_person_refuses_approved_member(admin):
    _, pid = _linked_member(admin, given="Kee", family="Pme", email="keep.me@example.edu")
    uid = next(u["id"] for u in admin.get("/api/v1/auth/users").json() if u["person_id"] == pid)
    admin.patch(f"/api/v1/auth/users/{uid}", json={"role": "office"})
    r = admin.delete(f"/api/v1/auth/users/{uid}/person")
    assert r.status_code == 409, r.text
    assert admin.get(f"/api/v1/people/{pid}").status_code == 200
    assert admin.delete("/api/v1/auth/users/999999/person").status_code == 404


def test_orcid_links_existing_approved_member(admin, monkeypatch):
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)

    person = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Ora",
            "family_name": "Linked",
            "email": "ora.linked@example.edu",
        },
    ).json()
    # ORCID iDs are office-entered (or come from an authenticated sign-in) —
    # the registration form no longer takes one.
    admin.patch(f"/api/v1/people/{person['id']}", json={"orcid": "0000-0001-2345-6789"})
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "active"})

    # First ORCID sign-in auto-links a login to the approved person record.
    member, r = _orcid_signin(monkeypatch, "0000-0001-2345-6789", "Ora Linked")
    assert r.headers["location"] == "/"
    me = member.get("/api/v1/auth/me")
    assert me.status_code == 200, me.text
    assert me.json()["person_id"] == person["id"]
    assert member.get("/api/v1/people").status_code == 200


def _wrong_orcid_import(admin, monkeypatch, *, given, family, email, wrong, right):
    """The scenario behind the relink tools: the directory record was imported
    with a mistyped ORCID iD, so the person's real sign-in matched nothing
    and they registered a pending duplicate (plus its login). Returns
    (directory person id, duplicate person id, login id)."""
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    person = admin.post(
        "/api/v1/people/register",
        json={"given_name": given, "family_name": family, "email": email},
    ).json()
    admin.patch(f"/api/v1/people/{person['id']}", json={"orcid": wrong})
    admin.post(f"/api/v1/people/{person['id']}/status", json={"status": "active"})

    # Their real sign-in matched nothing, and they registered again (with
    # another address — the record's own would have been a duplicate).
    _, dup_id, uid = _orcid_register(
        admin, monkeypatch, right, given, family, email.replace("@", ".again@")
    )
    dup = admin.get("/api/v1/people", params={"q": email.replace("@", ".again@")}).json()
    assert len(dup) == 1 and dup[0]["id"] == dup_id and dup_id != person["id"]
    # The directory record cannot simply take the right iD: the duplicate holds it.
    r = admin.patch(f"/api/v1/people/{person['id']}", json={"orcid": right})
    assert r.status_code == 409, r.text
    return person["id"], dup[0]["id"], uid


def test_relink_orcid_login_replaces_duplicate_and_corrects_orcid(admin, monkeypatch):
    """PATCH /auth/users {person_id, replace_person}: one step moves the login
    onto the directory record, deletes the pending duplicate, and puts the
    login's authenticated iD on the record in place of the mistyped one."""
    wrong, right = "0000-0002-6060-0001", "0000-0002-6060-0002"
    pid, dup_id, uid = _wrong_orcid_import(
        admin, monkeypatch, given="Ida", family="Import", email="ida.import@example.edu",
        wrong=wrong, right=right,
    )

    # Without replace_person the duplicate stays and keeps the iD, so the
    # link is refused rather than leaving two records claiming one iD.
    r = admin.patch(f"/api/v1/auth/users/{uid}", json={"person_id": pid})
    assert r.status_code == 409, r.text
    assert admin.get(f"/api/v1/people/{dup_id}").status_code == 200
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == wrong

    r = admin.patch(
        f"/api/v1/auth/users/{uid}", json={"person_id": pid, "replace_person": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["person_id"] == pid and r.json()["orcid"] == right
    assert admin.get(f"/api/v1/people/{dup_id}").status_code == 404
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == right

    # The next sign-in lands on the directory record with member access.
    member, r = _orcid_signin(monkeypatch, right, "Ida Import")
    assert r.headers["location"] == "/"
    assert member.get("/api/v1/auth/me").json()["person_id"] == pid
    # No second duplicate was provisioned: the sign-in's iD is on one record.

    # replace_person never deletes an approved member.
    other = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Ono", "family_name": "Approved", "email": "ono.appr@example.edu"},
    ).json()
    r = admin.patch(
        f"/api/v1/auth/users/{uid}", json={"person_id": other["id"], "replace_person": True}
    )
    assert r.status_code == 409, r.text
    assert admin.get(f"/api/v1/people/{pid}").status_code == 200
    assert next(u for u in admin.get("/api/v1/auth/users").json() if u["id"] == uid)[
        "person_id"
    ] == pid


def test_link_refuses_orcid_held_by_third_person(admin, monkeypatch):
    """The login's iD is already on an unrelated directory record: linking
    must not silently strip it from there — two people claim one iD."""
    wrong, right = "0000-0002-6060-0011", "0000-0002-6060-0012"
    pid, dup_id, uid = _wrong_orcid_import(
        admin, monkeypatch, given="Tia", family="Third", email="tia.third@example.edu",
        wrong=wrong, right=right,
    )
    # Move the iD from the duplicate onto a third, unrelated record.
    admin.patch(f"/api/v1/people/{dup_id}", json={"orcid": "0000-0002-6060-0013"})
    third = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Tom", "family_name": "Holder", "email": "tom.holder@example.edu"},
    ).json()
    assert admin.patch(f"/api/v1/people/{third['id']}", json={"orcid": right}).status_code == 200

    r = admin.patch(
        f"/api/v1/auth/users/{uid}", json={"person_id": pid, "replace_person": True}
    )
    assert r.status_code == 409, r.text
    assert "Tom Holder" in r.json()["detail"]
    # Nothing moved: the refusal rolled the whole change back.
    assert admin.get(f"/api/v1/people/{dup_id}").status_code == 200
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == wrong
    assert next(u for u in admin.get("/api/v1/auth/users").json() if u["id"] == uid)[
        "person_id"
    ] == dup_id


def test_merge_drops_unapproved_duplicate_person(admin, monkeypatch):
    """The directory person already has a local login. Merging the ORCID
    login into it deletes the pending duplicate, links the merged login to
    the directory person and corrects that record's iD."""
    wrong, right = "0000-0002-6060-0021", "0000-0002-6060-0022"
    pid, dup_id, uid = _wrong_orcid_import(
        admin, monkeypatch, given="Mel", family="Merged", email="mel.merged@example.edu",
        wrong=wrong, right=right,
    )
    local = admin.post(
        "/api/v1/auth/users",
        json={"username": "mel.local", "password": "long-password", "person_id": pid},
    ).json()

    r = admin.post(f"/api/v1/auth/users/{local['id']}/merge/{uid}")
    assert r.status_code == 200, r.text
    merged = r.json()
    assert merged["username"] == "mel.local" and merged["orcid"] == right
    assert merged["person_id"] == pid and merged["role"] == "member"
    assert admin.get(f"/api/v1/people/{dup_id}").status_code == 404
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == right
    assert uid not in [u["id"] for u in admin.get("/api/v1/auth/users").json()]

    # Either direction: keeping the ORCID login works the same way.
    wrong, right = "0000-0002-6060-0031", "0000-0002-6060-0032"
    pid2, dup2, uid2 = _wrong_orcid_import(
        admin, monkeypatch, given="Mia", family="Mirror", email="mia.mirror@example.edu",
        wrong=wrong, right=right,
    )
    local2 = admin.post(
        "/api/v1/auth/users",
        json={"username": "mia.local", "password": "long-password", "person_id": pid2},
    ).json()
    r = admin.post(f"/api/v1/auth/users/{uid2}/merge/{local2['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["person_id"] == pid2 and r.json()["username"] == "mia.local"
    assert admin.get(f"/api/v1/people/{dup2}").status_code == 404
    assert admin.get(f"/api/v1/people/{pid2}").json()["orcid"] == right

    # Two approved people are still two people: refused.
    _, pid_x = _linked_member(admin, given="Xa", family="One", email="xa.one@example.edu")
    _, pid_y = _linked_member(admin, given="Ya", family="Two", email="ya.two@example.edu")
    users = admin.get("/api/v1/auth/users").json()
    ux = next(u["id"] for u in users if u["person_id"] == pid_x)
    uy = next(u["id"] for u in users if u["person_id"] == pid_y)
    # One local + one ORCID-less local would fail the username rule first;
    # give one of them an ORCID-only shape via a fresh sign-in instead.
    _, _, uz = _orcid_register(
        admin, monkeypatch, "0000-0002-6060-0041", "Zed", "Pending", "zed.pending@example.edu"
    )
    r = admin.post(f"/api/v1/auth/users/{ux}/merge/{uz}")
    assert r.status_code == 200, r.text  # pending duplicate dropped, as above
    assert admin.get(f"/api/v1/people/{pid_x}").json()["orcid"] == "0000-0002-6060-0041"
    assert admin.get("/api/v1/people", params={"q": "zed.pending"}).json() == []
    _, pz2, uz2 = _orcid_register(
        admin, monkeypatch, "0000-0002-6060-0042", "Zoe", "Pending", "zoe.pending@example.edu"
    )
    admin.post(f"/api/v1/people/{pz2}/status", json={"status": "active"})
    r = admin.post(f"/api/v1/auth/users/{uy}/merge/{uz2}")
    assert r.status_code == 409, r.text
    assert "different people" in r.json()["detail"]


def test_member_cannot_self_edit_orcid(admin, monkeypatch):
    """orcid is not SELF_EDITABLE: the sign-in auto-link trusts Person.orcid,
    so a self-asserted iD would let a member capture someone else's first
    ORCID sign-in. Only the office (or an authenticated sign-in) sets it."""
    member, pid = _linked_member(
        admin, given="Orla", family="Ownid", email="orla.ownid@example.edu"
    )
    r = member.patch(f"/api/v1/people/{pid}", json={"orcid": "0000-0002-0000-0002"})
    assert r.status_code == 403, r.text
    assert "orcid" in r.json()["detail"]
    # The office can.
    r = admin.patch(f"/api/v1/people/{pid}", json={"orcid": "0000-0002-0000-0002"})
    assert r.status_code == 200, r.text


def test_orcid_conflicting_directory_record_goes_to_office_review(admin, monkeypatch):
    """A directory person carries the ORCID iD but their login already has a
    *different* one: the sign-in must not guess. No person is created; the
    sign-in is turned away, parked as a login with no person, and the
    office is emailed (once) to reconcile."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)

    # An ORCID registration whose record the office later points at a
    # different iD (say, correcting what they believe is a typo).
    _, holder_pid, holder_uid = _orcid_register(
        admin, monkeypatch, "0000-0002-7777-0001", "Orig", "Holder", "orig.holder@example.edu"
    )
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    assert admin.patch(
        f"/api/v1/people/{holder_pid}", json={"orcid": "0000-0002-7777-0002"}
    ).status_code == 200

    sent.clear()
    # Now the real owner of the reassigned iD signs in: person record matches,
    # but its login carries a different iD — ambiguous, office decides.
    stranger, r = _orcid_signin(monkeypatch, "0000-0002-7777-0002", "Connie Conflict")
    assert r.status_code == 307, r.text
    assert r.headers["location"] == "/login?error=orcid_conflict"
    assert _no_session_cookie(r)
    assert stranger.get("/api/v1/auth/orcid/registration").status_code == 404

    # No person was created; the sign-in is a parked login with no person
    # (no access), the directory person keeps the (unique) iD.
    assert admin.get("/api/v1/people", params={"q": "Connie"}).json() == []
    users = admin.get("/api/v1/auth/users").json()
    parked = [u for u in users if u["orcid"] == "0000-0002-7777-0002"]
    assert len(parked) == 1
    assert parked[0]["person_id"] is None and parked[0]["role"] == "member"
    assert next(u for u in users if u["id"] == holder_uid)["orcid"] == "0000-0002-7777-0001"

    # The office was told to sort it out.
    assert len(sent) == 1
    assert sent[0]["Subject"] == "ORCID sign-in needs review: 0000-0002-7777-0002"
    assert "office@example.edu" in sent[0]["To"]
    assert "Connie Conflict" in sent[0].get_content()

    # Signing in again reuses the parked login — no duplicate, no more mail.
    sent.clear()
    _, r = _orcid_signin(monkeypatch, "0000-0002-7777-0002", "Connie Conflict")
    assert r.headers["location"] == "/login?error=account_unlinked"
    assert _no_session_cookie(r)
    assert sent == []
    users = admin.get("/api/v1/auth/users").json()
    assert len([u for u in users if u["orcid"] == "0000-0002-7777-0002"]) == 1

    # The office decides the new iD is the right one: drop the old login and
    # link the parked one to the record — which then signs straight in.
    admin.post(f"/api/v1/people/{holder_pid}/status", json={"status": "active"})
    assert admin.delete(f"/api/v1/auth/users/{holder_uid}").status_code == 204
    r = admin.patch(f"/api/v1/auth/users/{parked[0]['id']}", json={"person_id": holder_pid})
    assert r.status_code == 200, r.text
    linked, r = _orcid_signin(monkeypatch, "0000-0002-7777-0002", "Connie Conflict")
    assert r.headers["location"] == "/"
    assert linked.get("/api/v1/auth/me").json()["person_id"] == holder_pid


def test_orcid_signin_does_not_attach_to_privileged_account(admin, monkeypatch):
    """A directory match alone must not open an office/admin account: a
    mistyped iD on such a record would sign a stranger into it. The sign-in
    is parked as a person-less login and the office reviews the link."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)

    orcid = "0000-0002-8888-0001"
    pid = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Office",
            "family_name": "Holder",
            "email": "office.holder@example.edu",
        },
    ).json()["id"]
    admin.patch(f"/api/v1/people/{pid}", json={"orcid": orcid})
    admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})
    uid = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "office.holder",
            "password": "long-password",
            "role": "office",
            "person_id": pid,
        },
    ).json()["id"]

    sent.clear()
    c, r = _orcid_signin(monkeypatch, orcid, "Office Holder")
    assert r.status_code == 307, r.text
    assert r.headers["location"] == "/login?error=orcid_conflict"
    assert _no_session_cookie(r)

    # The office account was not touched; the sign-in is parked.
    users = admin.get("/api/v1/auth/users").json()
    office_user = next(u for u in users if u["id"] == uid)
    assert office_user["orcid"] is None
    parked = next(u for u in users if u["orcid"] == orcid)
    assert parked["role"] == "member" and parked["person_id"] is None
    assert c.get("/api/v1/people").status_code == 401

    # The office was told to review the link.
    assert len(sent) == 1
    assert sent[0]["Subject"] == f"ORCID sign-in needs review: {orcid}"

    # It really is them: merging the parked login into the office login
    # gives it the iD, and the next sign-in is the office account.
    r = admin.post(f"/api/v1/auth/users/{uid}/merge/{parked['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["orcid"] == orcid and r.json()["role"] == "office"
    again, r = _orcid_signin(monkeypatch, orcid, "Office Holder")
    assert r.headers["location"] == "/"
    assert again.get("/api/v1/auth/me").json()["user"]["role"] == "office"


def _claim_link(msg) -> str:
    import re

    m = re.search(r"https?://\S+/api/v1/auth/orcid/claim/verify\?token=\S+", msg.get_content())
    assert m, msg.get_content()
    return m.group(0)


def test_orcid_claim_links_existing_member_record(admin, monkeypatch):
    """The case behind this flow: a long-standing member whose directory
    record has no ORCID iD signs in with ORCID for the first time. Instead
    of registering again they give the email on their record; a
    verification link goes there, and following it links the iD and signs
    them in. Nothing is linked on a name match alone, and the claim
    endpoint never says whether an address is a member's (issue #62)."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    orcid = "0000-0002-9999-0001"

    person = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Jullian", "family_name": "Watts", "email": "jullian.watts@example.edu"},
    ).json()
    pid = person["id"]
    admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})

    sent.clear()
    c, r = _orcid_signin(monkeypatch, orcid, "Jullian Watts")
    assert r.headers["location"] == "/register?welcome=orcid"
    # The form is told a record with this name exists — a hint only.
    assert c.get("/api/v1/auth/orcid/registration").json()["name_match"] is True
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] is None

    # Without the sign-in there is nothing to claim.
    r = TestClient(app).post("/api/v1/auth/orcid/claim", json={"email": "jullian.watts@example.edu"})
    assert r.status_code == 403, r.text

    # An address on no record: the same acknowledgement, no mail.
    r = c.post("/api/v1/auth/orcid/claim", json={"email": "nobody@example.edu"})
    assert r.status_code == 200, r.text
    ack = r.json()
    assert sent == []

    # The record's address (any case): same acknowledgement, and the
    # record's address gets the verification link.
    r = c.post("/api/v1/auth/orcid/claim", json={"email": "Jullian.Watts@example.edu"})
    assert r.status_code == 200, r.text
    assert r.json() == ack
    assert len(sent) == 1
    assert sent[0]["To"] == "jullian.watts@example.edu"
    assert sent[0]["Subject"] == "Link your ORCID iD to your USMCC member record"
    link = _claim_link(sent[0])
    # Still nothing linked or created.
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] is None
    assert all(u["orcid"] != orcid for u in admin.get("/api/v1/auth/users").json())

    # A bad token links nothing.
    other = TestClient(app)
    r = other.get("/api/v1/auth/orcid/claim/verify?token=forged", follow_redirects=False)
    assert r.headers["location"] == "/login?error=orcid_claim_expired"
    assert _no_session_cookie(r)

    # Following the link — in any browser, the mail client opens whatever
    # it likes — links the iD to the record and signs them in.
    r = other.get(link, follow_redirects=False)
    assert r.status_code == 307, r.text
    assert r.headers["location"] == "/"
    assert not _no_session_cookie(r)
    assert other.get("/api/v1/auth/me").json()["person_id"] == pid
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == orcid
    logins = [u for u in admin.get("/api/v1/auth/users").json() if u["orcid"] == orcid]
    assert len(logins) == 1
    assert logins[0]["person_id"] == pid and logins[0]["role"] == "member"
    # The directory now matches the iD: a fresh sign-in goes straight in.
    again, r = _orcid_signin(monkeypatch, orcid, "Jullian Watts")
    assert r.headers["location"] == "/"
    assert again.get("/api/v1/auth/me").json()["person_id"] == pid


def test_orcid_claim_attaches_to_existing_local_login(admin, monkeypatch):
    """A member who already signs in with a local account: the verified
    claim puts the iD on that account rather than creating a parallel
    login. A pending record is linked too, but stays without a session."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    _, pid = _linked_member(admin, given="Loc", family="Alone", email="loc.alone@example.edu")
    uid = next(u["id"] for u in admin.get("/api/v1/auth/users").json() if u["person_id"] == pid)
    orcid = "0000-0002-9999-0002"

    sent.clear()
    c, r = _orcid_signin(monkeypatch, orcid, "Loc Alone")
    assert c.post("/api/v1/auth/orcid/claim", json={"email": "loc.alone@example.edu"}).status_code == 200
    r = TestClient(app).get(_claim_link(sent[0]), follow_redirects=False)
    assert r.headers["location"] == "/"
    login = next(u for u in admin.get("/api/v1/auth/users").json() if u["id"] == uid)
    assert login["orcid"] == orcid and login["username"] == "loc.alone"
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == orcid

    # Pending record: linked, approval still gates access.
    pend = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Pen", "family_name": "Ding", "email": "pen.ding@example.edu"},
    ).json()
    sent.clear()
    c, r = _orcid_signin(monkeypatch, "0000-0002-9999-0003", "Pen Ding")
    assert c.post("/api/v1/auth/orcid/claim", json={"email": "pen.ding@example.edu"}).status_code == 200
    r = TestClient(app).get(_claim_link(sent[0]), follow_redirects=False)
    assert r.headers["location"] == "/login?error=membership_pending"
    assert _no_session_cookie(r)
    assert admin.get(f"/api/v1/people/{pend['id']}").json()["orcid"] == "0000-0002-9999-0003"
    login = next(u for u in admin.get("/api/v1/auth/users").json() if u["orcid"] == "0000-0002-9999-0003")
    assert login["person_id"] == pend["id"]


def test_orcid_claim_conflict_goes_to_office(admin, monkeypatch):
    """Claiming a record whose login already carries another ORCID iD is
    the same conflict as the sign-in's: no verification mail, the sign-in
    is parked and the office told."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    _, pid, _ = _orcid_register(
        admin, monkeypatch, "0000-0002-9999-0010", "Tay", "Ken", "tay.ken@example.edu"
    )
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})

    sent.clear()
    c, r = _orcid_signin(monkeypatch, "0000-0002-9999-0011", "Tay Ken")
    r = c.post("/api/v1/auth/orcid/claim", json={"email": "tay.ken@example.edu"})
    assert r.status_code == 200, r.text
    assert [m["Subject"] for m in sent] == ["ORCID sign-in needs review: 0000-0002-9999-0011"]
    assert "office@example.edu" in sent[0]["To"]
    parked = next(u for u in admin.get("/api/v1/auth/users").json() if u["orcid"] == "0000-0002-9999-0011")
    assert parked["person_id"] is None
    assert admin.get(f"/api/v1/people/{pid}").json()["orcid"] == "0000-0002-9999-0010"


def test_incomplete_orcid_registration_stubs_are_listed_and_discarded(admin):
    """Records an earlier design left behind (an ORCID sign-in created the
    person before the form was submitted): listed for the admin, kept out
    of the pending-registrations list, and removable with their login — one
    by one from the alert, or in bulk by the CLI."""
    from datetime import UTC, datetime, timedelta

    from app.cli import purge_incomplete_registrations
    from app.db import SessionLocal
    from app.models import MemberStatus, MembershipEvent, Person, User, UserRole

    with SessionLocal() as db:
        stubs = []
        for i, age in enumerate((30, 1)):
            p = Person(
                given_name="Half",
                family_name=f"Filled{i}",
                email=f"0000-0002-5555-000{i}@orcid.placeholder",
                orcid=f"0000-0002-5555-000{i}",
                status=MemberStatus.pending,
            )
            db.add(p)
            db.flush()
            p.created_at = datetime.now(UTC) - timedelta(days=age)
            db.add(MembershipEvent(person_id=p.id, from_status=None, to_status="pending"))
            db.add(User(orcid=p.orcid, person_id=p.id, role=UserRole.member))
            stubs.append(p.id)
        db.commit()
    old_id, new_id = stubs

    alerts = admin.get("/api/v1/alerts").json()
    listed = {a["person_id"]: a for a in alerts["incomplete_orcid_registrations"]}
    assert set(stubs) <= set(listed)
    assert listed[old_id]["detail"] == "ORCID iD 0000-0002-5555-0000"
    assert not {old_id, new_id} & {a["person_id"] for a in alerts["pending_registrations"]}

    # The alert's Discard button: the record and its login go together.
    assert admin.delete(f"/api/v1/people/{new_id}").status_code == 204
    assert all(u["orcid"] != "0000-0002-5555-0001" for u in admin.get("/api/v1/auth/users").json())
    assert new_id not in {
        a["person_id"] for a in admin.get("/api/v1/alerts").json()["incomplete_orcid_registrations"]
    }

    # The CLI: a dry run touches nothing; the real run removes only the old ones.
    purge_incomplete_registrations(older_than_days=7, dry_run=True)
    assert admin.get(f"/api/v1/people/{old_id}").status_code == 200
    purge_incomplete_registrations(older_than_days=7, dry_run=False)
    assert admin.get(f"/api/v1/people/{old_id}").status_code == 404
    assert all(u["orcid"] != "0000-0002-5555-0000" for u in admin.get("/api/v1/auth/users").json())


def test_admin_contact_approves_pending_registration(admin, monkeypatch):
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)

    inst = admin.post("/api/v1/institutions", json={"name": "Approve University"}).json()
    other_inst = admin.post("/api/v1/institutions", json={"name": "Far Away Tech"}).json()
    contact, contact_pid = _linked_member(
        admin, given="Cal", family="Contact", email="cal.contact@example.edu",
        career_stage="staff",
    )
    assert admin.post(
        f"/api/v1/people/{contact_pid}/affiliations",
        json={"institution_id": inst["id"], "is_primary": True, "start_date": "2025-01-01"},
    ).status_code == 201
    assert admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": contact_pid,
            "role": "admin_contact",
            "institution_id": inst["id"],
            "start_date": "2025-01-01",
        },
    ).status_code == 201

    # A stranger registers at the contact's institution.
    sent.clear()  # drop mail generated by the setup above
    registrant = TestClient(app)
    r = registrant.post(
        "/api/v1/people/register",
        json={
            "given_name": "New",
            "family_name": "Comer",
            "email": "new.comer@example.edu",
            "career_stage": "grad",
            "institution_id": inst["id"],
            "advisor_approved": True,
        },
    )
    assert r.status_code == 201, r.text
    pid = admin.get("/api/v1/people", params={"q": "new.comer@example.edu"}).json()[0]["id"]

    # The approval request went to the office and the institution's contact.
    assert len(sent) == 1
    assert "office@example.edu" in sent[0]["To"]
    assert "cal.contact@example.edu" in sent[0]["To"]

    # The admin contact may approve the pending registration…
    assert contact.post(
        f"/api/v1/people/{pid}/status", json={"status": "active"}
    ).status_code == 200
    # …but gets no say over regular status changes afterwards…
    assert contact.post(
        f"/api/v1/people/{pid}/status", json={"status": "inactive"}
    ).status_code == 403
    # …or over pending registrations at other institutions.
    outsider = TestClient(app)
    r = outsider.post(
        "/api/v1/people/register",
        json={
            "given_name": "Els",
            "family_name": "Ewhere",
            "email": "els.ewhere@example.edu",
            "institution_id": other_inst["id"],
        },
    )
    assert r.status_code == 201, r.text
    els_id = admin.get("/api/v1/people", params={"q": "els.ewhere@example.edu"}).json()[0]["id"]
    assert contact.post(
        f"/api/v1/people/{els_id}/status", json={"status": "rejected"}
    ).status_code == 403

    # The contact's alerts panel lists pending registrations at their own
    # institution only — and nothing of the admin's other categories.
    r = registrant.post(
        "/api/v1/people/register",
        json={
            "given_name": "Second",
            "family_name": "Comer",
            "email": "second.comer@example.edu",
            "institution_id": inst["id"],
        },
    )
    assert r.status_code == 201, r.text
    second_id = admin.get("/api/v1/people", params={"q": "second.comer@example.edu"}).json()[0]["id"]
    alerts = contact.get("/api/v1/alerts").json()
    assert alerts["scope"] == "admin_contact"
    assert [p["person_id"] for p in alerts["pending_registrations"]] == [second_id]
    assert alerts["pending_registrations"][0]["detail"] == "Approve University"
    assert alerts["total"] == 1
    assert alerts["unreviewed_institutions"] == [] and alerts["role_suggestions"] == []
    # Deciding it clears the alert.
    assert contact.post(
        f"/api/v1/people/{second_id}/status", json={"status": "rejected"}
    ).status_code == 200
    assert contact.get("/api/v1/alerts").json()["total"] == 0


# --- Auth hardening (issue #62) -------------------------------------------------


def test_login_gives_one_generic_failure_answer(admin):
    """Unknown username, wrong password, and disabled account must be
    indistinguishable — a distinct answer confirms the account exists."""
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "dis.abled", "password": "pw-123456", "role": "member"},
    )
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    assert admin.patch(f"/api/v1/auth/users/{uid}", json={"is_active": False}).status_code == 200

    c = TestClient(app)
    unknown = c.post(
        "/api/v1/auth/login", json={"username": "no.such.user", "password": "whatever"}
    )
    wrong = c.post(
        "/api/v1/auth/login", json={"username": "dis.abled", "password": "not-the-pw"}
    )
    disabled = c.post(
        "/api/v1/auth/login", json={"username": "dis.abled", "password": "pw-123456"}
    )
    assert unknown.status_code == wrong.status_code == disabled.status_code == 401
    assert unknown.json() == wrong.json() == disabled.json()


def test_orcid_callback_rejects_state_from_another_session(admin, monkeypatch):
    """A signed state minted in one browser must not sign in another browser:
    an attacker could otherwise hand their own callback URL to a victim and
    silently log the victim into the attacker's account (login CSRF)."""
    from urllib.parse import parse_qs, urlparse

    from app.routers import auth as auth_router

    async def fake_exchange(code, redirect_uri):
        return {"orcid": "0000-0002-0000-0001", "name": "Eve Attacker"}

    monkeypatch.setattr(auth_router.orcid_svc, "exchange_code", fake_exchange)

    # The attacker starts a sign-in and captures their callback URL…
    attacker = TestClient(app)
    r = attacker.get("/api/v1/auth/orcid/login", follow_redirects=False)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]

    # …but the victim's browser carries no matching state cookie.
    victim = TestClient(app)
    r = victim.get(
        f"/api/v1/auth/orcid/callback?code=fake&state={state}", follow_redirects=False
    )
    assert r.headers["location"] == "/login?error=orcid_state"
    assert _no_session_cookie(r)

    # A validly-signed state without a nonce (the pre-fix format) fails too.
    legacy_state = auth_router._state_serializer().dumps({"next": "/"})
    r = victim.get(
        f"/api/v1/auth/orcid/callback?code=fake&state={legacy_state}",
        follow_redirects=False,
    )
    assert r.headers["location"] == "/login?error=orcid_state"
    assert _no_session_cookie(r)


def test_registration_does_not_reveal_existing_records(admin, monkeypatch):
    """Anonymous registration answers identically whether or not the email
    already belongs to a member; the office is told about the duplicate
    instead. Office callers keep the informative 409."""
    import app.services.email as email_mod

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)

    existing = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Dana",
            "family_name": "Duplicated",
            "email": "dana.duplicated@example.edu",
        },
    )
    assert existing.status_code == 201, existing.text

    anon = TestClient(app)
    sent.clear()

    # Same email as the existing member…
    dup = anon.post(
        "/api/v1/people/register",
        json={
            "given_name": "Pat",
            "family_name": "Probe",
            "email": "dana.duplicated@example.edu",
        },
    )
    # …and a genuinely new person get the exact same answer.
    fresh = anon.post(
        "/api/v1/people/register",
        json={
            "given_name": "Frida",
            "family_name": "Fresh",
            "email": "frida.fresh@example.edu",
            # The form takes no ORCID iD (only sign-in / the office set one);
            # a submitted claim is ignored, not stored.
            "orcid": "0000-0002-4444-5555",
        },
    )
    assert dup.status_code == fresh.status_code == 201
    assert dup.json() == fresh.json()
    assert set(fresh.json()) == {"detail"}

    # The probe created nothing; the real registration went through, without
    # the self-asserted ORCID iD.
    assert admin.get("/api/v1/people", params={"q": "Probe"}).json() == []
    assert len(admin.get("/api/v1/people", params={"q": "dana.duplicated"}).json()) == 1
    frida = admin.get("/api/v1/people", params={"q": "frida.fresh"}).json()
    assert len(frida) == 1
    assert frida[0]["orcid"] is None

    # The office heard about the duplicate attempt (and the fresh one).
    subjects = [m["Subject"] for m in sent]
    assert subjects.count("Duplicate membership registration: Pat Probe") == 1
    assert "New membership registration: Frida Fresh" in subjects
    dup_mail = next(m for m in sent if m["Subject"].startswith("Duplicate"))
    assert "office@example.edu" in dup_mail["To"]
    assert "Dana Duplicated" in dup_mail.get_content()

    # Office/admin callers still get the informative 409.
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Dana",
            "family_name": "Duplicated",
            "email": "dana.duplicated@example.edu",
        },
    )
    assert r.status_code == 409
    assert "already exists" in r.json()["detail"]


def test_login_rate_limited_per_ip(admin, monkeypatch):
    from app import ratelimit

    limiter = ratelimit.login_limiter()
    monkeypatch.setattr(limiter, "limit", 3)
    limiter.reset()
    try:
        c = TestClient(app)
        bad = {"username": "no.such.user", "password": "guess"}
        for _ in range(3):
            assert c.post("/api/v1/auth/login", json=bad).status_code == 401
        r = c.post("/api/v1/auth/login", json=bad)
        assert r.status_code == 429
        assert "retry-after" in r.headers
        # Existing sessions are untouched — only the login endpoint is gated.
        assert admin.get("/api/v1/auth/me").status_code == 200
    finally:
        limiter.reset()


def test_registration_rate_limited_for_non_office(admin, monkeypatch):
    import app.services.email as email_mod
    from app import ratelimit

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    limiter = ratelimit.registration_limiter()
    monkeypatch.setattr(limiter, "limit", 2)
    limiter.reset()
    try:
        anon = TestClient(app)

        def payload(i):
            return {
                "given_name": "Rate",
                "family_name": f"Limited{i}",
                "email": f"rate.limited{i}@example.edu",
            }

        assert anon.post("/api/v1/people/register", json=payload(1)).status_code == 201
        assert anon.post("/api/v1/people/register", json=payload(2)).status_code == 201
        r = anon.post("/api/v1/people/register", json=payload(3))
        assert r.status_code == 429
        assert "retry-after" in r.headers
        # Signed-in office accounts are not rate limited.
        assert admin.post("/api/v1/people/register", json=payload(4)).status_code == 201
    finally:
        limiter.reset()


# --- Institution dedup + public autocomplete (issues #93/#105/#108) --------------


def test_public_institution_list_unauthenticated(admin):
    inst = admin.post(
        "/api/v1/institutions",
        json={"name": "Autocomplete University", "short_name": "AutoU", "is_us": True},
    ).json()
    anon = TestClient(app)
    r = anon.get("/api/v1/institutions/public")
    assert r.status_code == 200
    rows = {i["name"]: i for i in r.json()}
    assert "Autocomplete University" in rows
    entry = rows["Autocomplete University"]
    # Minimal shape only — no address/country/people data leaks unauthenticated.
    assert set(entry) == {"id", "name", "short_name", "is_us"}
    assert entry["id"] == inst["id"]
    # Inactive (review-pending) institutions stay out of the picker.
    admin.patch(f"/api/v1/institutions/{inst['id']}", json={"is_active": False})
    names = [i["name"] for i in anon.get("/api/v1/institutions/public").json()]
    assert "Autocomplete University" not in names


def test_create_institution_warns_on_similar_name(admin):
    assert (
        admin.post(
            "/api/v1/institutions", json={"name": "Dedup Institute of Technology"}
        ).status_code
        == 201
    )
    # Case/punctuation variants are flagged...
    r = admin.post("/api/v1/institutions", json={"name": "dedup institute of technology."})
    assert r.status_code == 409
    assert "Similar institution" in r.json()["detail"]
    # ...but the office can override after confirming it's really distinct.
    r = admin.post(
        "/api/v1/institutions",
        json={"name": "dedup institute of technology.", "allow_similar": True},
    )
    assert r.status_code == 201


def test_ror_id_unique_and_normalized(admin):
    r = admin.post(
        "/api/v1/institutions",
        json={"name": "Ror University", "ror_id": "https://ror.org/05gvnxz63"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["ror_id"] == "05gvnxz63"  # URL form stored as the bare id
    # The same ROR id on another institution is a hard conflict.
    r2 = admin.post(
        "/api/v1/institutions",
        json={"name": "Ror College", "ror_id": "05gvnxz63"},
    )
    assert r2.status_code == 409
    assert "05gvnxz63" in r2.json()["detail"]
    # Garbage is rejected by validation, with the field named in the error.
    r3 = admin.post(
        "/api/v1/institutions", json={"name": "Ror Polytechnic", "ror_id": "not-a-ror"}
    )
    assert r3.status_code == 422


def test_register_free_text_links_existing_institution(admin, monkeypatch):
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    inst = admin.post(
        "/api/v1/institutions",
        json={"name": "Existing State University", "short_name": "ESU", "is_us": True},
    ).json()
    # Free text naming the existing institution (any case, via short name too)
    # links to it instead of creating a review-pending duplicate (issue #105).
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Link",
            "family_name": "Byname",
            "email": "link.byname@example.edu",
            "institution_name": "existing state university",
            "institution_is_us": True,
        },
    )
    assert r.status_code == 201, r.text
    person = admin.get(f"/api/v1/people/{r.json()['id']}").json()
    assert person["affiliations"][0]["institution"]["id"] == inst["id"]

    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Link",
            "family_name": "Byshort",
            "email": "link.byshort@example.edu",
            "institution_name": "esu",
            "institution_is_us": True,
        },
    )
    assert r.status_code == 201, r.text
    person = admin.get(f"/api/v1/people/{r.json()['id']}").json()
    assert person["affiliations"][0]["institution"]["id"] == inst["id"]


# --- Account settings & account merge (issues #98/#97) ---------------------------


def test_change_own_password(admin):
    r = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "pw.user",
            "password": "first-password",
            "role": "member",
            "person_id": _active_person(admin, given="Pw", family="User", email="pw.user@example.edu"),
        },
    )
    assert r.status_code == 201, r.text

    c = TestClient(app)
    assert (
        c.post(
            "/api/v1/auth/login", json={"username": "pw.user", "password": "first-password"}
        ).status_code
        == 200
    )
    # Wrong current password is refused; the stored password is unchanged.
    r = c.post(
        "/api/v1/auth/me/password",
        json={"current_password": "not-it", "new_password": "second-password"},
    )
    assert r.status_code == 403
    r = c.post(
        "/api/v1/auth/me/password",
        json={"current_password": "first-password", "new_password": "second-password"},
    )
    assert r.status_code == 200, r.text
    fresh = TestClient(app)
    assert (
        fresh.post(
            "/api/v1/auth/login", json={"username": "pw.user", "password": "first-password"}
        ).status_code
        == 401
    )
    assert (
        fresh.post(
            "/api/v1/auth/login", json={"username": "pw.user", "password": "second-password"}
        ).status_code
        == 200
    )


def test_orcid_signin_attaches_to_existing_local_account(admin, monkeypatch):
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    orcid = "0000-0002-9079-5930"
    # An approved member with a local account and an ORCID on their profile.
    pid = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Local",
            "family_name": "Orcidholder",
            "email": "local.orcidholder@example.edu",
            "institution_name": "Attach University",
            "institution_is_us": True,
        },
    ).json()["id"]
    admin.patch(f"/api/v1/people/{pid}", json={"orcid": orcid})
    admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})
    uid = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "local.orcidholder",
            "password": "long-password",
            "role": "member",
            "person_id": pid,
        },
    ).json()["id"]

    users_before = len(admin.get("/api/v1/auth/users").json())
    c, r = _orcid_signin(monkeypatch, orcid, "Local Orcidholder")
    assert r.status_code == 307, r.text
    assert r.headers["location"] == "/"
    # No parallel account: the ORCID attached to the existing local login.
    users = admin.get("/api/v1/auth/users").json()
    assert len(users) == users_before
    merged = next(u for u in users if u["id"] == uid)
    assert merged["orcid"] == orcid
    assert merged["username"] == "local.orcidholder"
    # And the session belongs to that account.
    me = c.get("/api/v1/auth/me").json()
    assert me["user"]["id"] == uid


def test_admin_merges_local_and_orcid_accounts(admin, monkeypatch):
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)
    # An ORCID sign-in that registered its own account (stranger flow)...
    _, _, orcid_uid = _orcid_register(
        admin, monkeypatch, "0000-0001-5109-3700", "Merge", "Target", "merge.target@example.edu"
    )
    users = admin.get("/api/v1/auth/users").json()
    orcid_user = next(u for u in users if u["id"] == orcid_uid)
    # ...and a separate local account for the same human.
    local = admin.post(
        "/api/v1/auth/users",
        json={"username": "merge.local", "password": "long-password", "role": "office"},
    ).json()

    r = admin.post(f"/api/v1/auth/users/{local['id']}/merge/{orcid_user['id']}")
    assert r.status_code == 200, r.text
    merged = r.json()
    assert merged["username"] == "merge.local"
    assert merged["orcid"] == "0000-0001-5109-3700"
    assert merged["role"] == "office"  # keeps the more privileged role
    assert merged["person_id"] == orcid_user["person_id"]
    ids = [u["id"] for u in admin.get("/api/v1/auth/users").json()]
    assert orcid_user["id"] not in ids
    # Both sign-in methods still work... (local login)
    c = TestClient(app)
    assert (
        c.post(
            "/api/v1/auth/login", json={"username": "merge.local", "password": "long-password"}
        ).status_code
        == 200
    )

    # Merging two local accounts is refused.
    other = admin.post(
        "/api/v1/auth/users",
        json={"username": "merge.other", "password": "long-password", "role": "member"},
    ).json()
    r = admin.post(f"/api/v1/auth/users/{local['id']}/merge/{other['id']}")
    assert r.status_code == 409


def test_admin_person_link_management(admin, monkeypatch):
    """PATCH /auth/users tells an explicit person_id null (unlink) apart from
    the field being omitted, blocks an unlinked member-role account at the
    membership gate, and answers 409 — not an IntegrityError 500 — when the
    person is already linked to another account (users.person_id is unique)."""
    import app.services.email as email_mod

    monkeypatch.setattr(email_mod, "_deliver", lambda msg: None)

    pids = []
    for given, family, email in [
        ("Uma", "Unlinked", "uma.unlinked@example.edu"),
        ("Toby", "Taken", "toby.taken@example.edu"),
    ]:
        pids.append(
            admin.post(
                "/api/v1/people/register",
                json={"given_name": given, "family_name": family, "email": email},
            ).json()["id"]
        )
    pid_a, pid_b = pids
    user_a = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "uma.local",
            "password": "long-password",
            "role": "member",
            "person_id": pid_a,
        },
    ).json()
    user_b = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "toby.local",
            "password": "long-password",
            "role": "office",
            "person_id": pid_b,
        },
    ).json()

    # Creating or relinking onto an already-linked person is a 409, not a 500.
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "dupe.local", "password": "long-password", "person_id": pid_a},
    )
    assert r.status_code == 409, r.text
    r = admin.patch(f"/api/v1/auth/users/{user_b['id']}", json={"person_id": pid_a})
    assert r.status_code == 409, r.text

    # An unrelated PATCH leaves the link alone (omitted != null).
    r = admin.patch(f"/api/v1/auth/users/{user_a['id']}", json={"is_active": True})
    assert r.status_code == 200 and r.json()["person_id"] == pid_a

    # Unlinking a member-role account works; the person record survives and
    # the login is blocked at the membership gate until linked again.
    admin.post(f"/api/v1/people/{pid_a}/status", json={"status": "active"})
    uma = TestClient(app)
    login = {"username": "uma.local", "password": "long-password"}
    assert uma.post("/api/v1/auth/login", json=login).status_code == 200
    r = admin.patch(f"/api/v1/auth/users/{user_a['id']}", json={"person_id": None})
    assert r.status_code == 200, r.text
    assert r.json()["person_id"] is None
    assert admin.get(f"/api/v1/people/{pid_a}").status_code == 200
    assert uma.get("/api/v1/people").status_code == 403
    r = TestClient(app).post("/api/v1/auth/login", json=login)
    assert r.status_code == 403 and "not linked" in r.json()["detail"]
    r = admin.patch(f"/api/v1/auth/users/{user_a['id']}", json={"role": "office"})
    assert r.status_code == 200, r.text

    # The freed person can now be linked elsewhere.
    r = admin.patch(f"/api/v1/auth/users/{user_b['id']}", json={"person_id": pid_a})
    assert r.status_code == 200 and r.json()["person_id"] == pid_a


# --- Backups (issue #109) ------------------------------------------------------


def _backups_env(tmp_path_factory, timeout="5"):
    """Point the app at a throwaway backups dir; caller must cache_clear after."""
    from app.config import get_settings

    root = tmp_path_factory.mktemp("backups")
    os.environ["BACKUPS_DIR"] = str(root)
    os.environ["BACKUP_TRIGGER_TIMEOUT_SECONDS"] = timeout
    get_settings.cache_clear()
    return root, get_settings


def test_backups_admin_only(admin):
    admin.post(
        "/api/v1/auth/users",
        json={"username": "backup.office", "password": "office-pw-123", "role": "office"},
    )
    office = TestClient(app)
    assert (
        office.post(
            "/api/v1/auth/login",
            json={"username": "backup.office", "password": "office-pw-123"},
        ).status_code
        == 200
    )
    # A snapshot is the whole database: even the office role is turned away.
    assert office.get("/api/v1/backups").status_code == 403
    assert office.post("/api/v1/backups/run").status_code == 403
    assert office.get("/api/v1/backups/download/daily/x.dump").status_code == 403
    assert TestClient(app).get("/api/v1/backups").status_code == 401


def test_backup_list_and_download(admin, tmp_path_factory):
    root, get_settings = _backups_env(tmp_path_factory)
    try:
        (root / "daily").mkdir()
        (root / "weekly").mkdir()
        (root / "daily" / "usmccdb-2026-07-27.dump").write_bytes(b"PGDMP-fake")
        (root / "daily" / "photos-2026-07-27.tar.gz").write_bytes(b"tarball")
        (root / "weekly" / "usmccdb-2026-07-26.dump").write_bytes(b"PGDMP-older")
        # Not snapshots: dotfiles and the request-handshake dir stay hidden.
        (root / "daily" / ".partial").write_bytes(b"x")
        (root / "requests").mkdir()
        (root / "requests" / "abc.request").write_text("pending")

        status = admin.get("/api/v1/backups")
        assert status.status_code == 200, status.text
        body = status.json()
        names = {(s["category"], s["filename"]) for s in body["snapshots"]}
        assert names == {
            ("daily", "usmccdb-2026-07-27.dump"),
            ("daily", "photos-2026-07-27.tar.gz"),
            ("weekly", "usmccdb-2026-07-26.dump"),
        }
        assert body["last_backup_at"] is not None
        assert body["backup_hour_utc"]
        sizes = {s["filename"]: s["size_bytes"] for s in body["snapshots"]}
        assert sizes["usmccdb-2026-07-27.dump"] == len(b"PGDMP-fake")

        r = admin.get("/api/v1/backups/download/daily/usmccdb-2026-07-27.dump")
        assert r.status_code == 200
        assert r.content == b"PGDMP-fake"
        assert "attachment" in r.headers["content-disposition"]

        # Traversal / oddball names never reach the filesystem.
        assert admin.get("/api/v1/backups/download/daily/.partial").status_code == 404
        assert (
            admin.get("/api/v1/backups/download/daily/%2e%2e%2fsecret").status_code == 404
        )
        assert (
            admin.get("/api/v1/backups/download/requests/abc.request").status_code == 404
        )
        assert admin.get("/api/v1/backups/download/daily/nope.dump").status_code == 404
    finally:
        os.environ.pop("BACKUPS_DIR", None)
        os.environ.pop("BACKUP_TRIGGER_TIMEOUT_SECONDS", None)
        get_settings.cache_clear()


def _backup_container_sim(root, outcome, dump_name=None):
    """Play the backup container: watch requests/, 'take a dump', mark done."""
    import threading
    import time as _time

    def responder():
        deadline = _time.time() + 10
        requests_dir = root / "requests"
        while _time.time() < deadline:
            reqs = sorted(requests_dir.glob("*.request")) if requests_dir.is_dir() else []
            if reqs:
                if dump_name:
                    (root / "daily").mkdir(exist_ok=True)
                    (root / "daily" / dump_name).write_bytes(b"PGDMP-manual")
                reqs[0].rename(reqs[0].with_suffix(f".{outcome}"))
                return
            _time.sleep(0.05)

    t = threading.Thread(target=responder, daemon=True)
    t.start()
    return t


def test_backup_manual_trigger(admin, tmp_path_factory):
    root, get_settings = _backups_env(tmp_path_factory)
    try:
        t = _backup_container_sim(root, "done", dump_name="usmccdb-2026-07-28.dump")
        r = admin.post("/api/v1/backups/run")
        t.join()
        assert r.status_code == 200, r.text
        assert any(
            s["filename"] == "usmccdb-2026-07-28.dump" for s in r.json()["snapshots"]
        )
        # Handshake files are consumed.
        assert list((root / "requests").iterdir()) == []

        t = _backup_container_sim(root, "failed")
        r = admin.post("/api/v1/backups/run")
        t.join()
        assert r.status_code == 502
    finally:
        os.environ.pop("BACKUPS_DIR", None)
        os.environ.pop("BACKUP_TRIGGER_TIMEOUT_SECONDS", None)
        get_settings.cache_clear()


def test_backup_trigger_times_out_without_container(admin, tmp_path_factory):
    root, get_settings = _backups_env(tmp_path_factory, timeout="1")
    try:
        r = admin.post("/api/v1/backups/run")
        assert r.status_code == 504
        # The withdrawn request must not fire later.
        assert list((root / "requests").glob("*.request")) == []
    finally:
        os.environ.pop("BACKUPS_DIR", None)
        os.environ.pop("BACKUP_TRIGGER_TIMEOUT_SECONDS", None)
        get_settings.cache_clear()


# --- Issues #89+ wave: bulk author add, institution coordinates, talk edits ------


def test_bulk_add_publication_people(admin):
    pub = admin.post("/api/v1/publications", json={"title": "Bulk-author test paper"}).json()
    pids = []
    for name in ("Ada", "Ben", "Cyd"):
        p = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": name,
                "family_name": "Bulk",
                "email": f"{name.lower()}.bulk@example.edu",
            },
        ).json()
        admin.post(f"/api/v1/people/{p['id']}/status", json={"status": "active"})
        pids.append(p["id"])

    # Add two at once (duplicates within the request are collapsed).
    r = admin.post(
        f"/api/v1/publications/{pub['id']}/people/bulk",
        json={"person_ids": [pids[0], pids[1], pids[0]], "role": "contributor"},
    )
    assert r.status_code == 201, r.text
    assert sorted(pp["person"]["id"] for pp in r.json()) == sorted(pids[:2])

    # Re-adding an overlapping set skips the ones already attached.
    r = admin.post(
        f"/api/v1/publications/{pub['id']}/people/bulk",
        json={"person_ids": pids, "role": "contributor"},
    )
    assert r.status_code == 201, r.text
    assert [pp["person"]["id"] for pp in r.json()] == [pids[2]]
    attached = admin.get(f"/api/v1/publications/{pub['id']}").json()["people"]
    assert sorted(pp["person"]["id"] for pp in attached) == sorted(pids)

    # Unknown person fails the whole request.
    r = admin.post(
        f"/api/v1/publications/{pub['id']}/people/bulk",
        json={"person_ids": [999999], "role": "contributor"},
    )
    assert r.status_code == 404

    # A member who is neither contact, coordinator, nor office cannot bulk-add…
    member, mid = _linked_member(
        admin, given="Nadia", family="Nonauthor", email="nadia.nonauthor@example.edu"
    )
    r = member.post(
        f"/api/v1/publications/{pub['id']}/people/bulk",
        json={"person_ids": [mid], "role": "contributor"},
    )
    assert r.status_code == 403
    # …and even a contact cannot bulk-assign reviewers (office only).
    admin.post(
        f"/api/v1/publications/{pub['id']}/people",
        json={"person_id": mid, "role": "contact"},
    )
    r = member.post(
        f"/api/v1/publications/{pub['id']}/people/bulk",
        json={"person_ids": [pids[0]], "role": "reviewer"},
    )
    assert r.status_code == 403


def test_institution_coordinates(admin):
    inst = admin.post(
        "/api/v1/institutions",
        json={"name": "Mapped University", "latitude": 41.79, "longitude": -87.6},
    ).json()
    assert inst["latitude"] == 41.79 and inst["longitude"] == -87.6

    r = admin.patch(
        f"/api/v1/institutions/{inst['id']}", json={"latitude": 42.0, "longitude": -71.1}
    )
    assert r.status_code == 200
    assert r.json()["latitude"] == 42.0

    # Out-of-range coordinates are rejected.
    assert admin.patch(
        f"/api/v1/institutions/{inst['id']}", json={"latitude": 91}
    ).status_code == 422
    assert admin.patch(
        f"/api/v1/institutions/{inst['id']}", json={"longitude": -200}
    ).status_code == 422

    # Coordinates can be cleared again.
    r = admin.patch(
        f"/api/v1/institutions/{inst['id']}", json={"latitude": None, "longitude": None}
    )
    assert r.status_code == 200
    assert r.json()["latitude"] is None


def test_office_can_edit_member_talk(admin):
    """Office/admin may edit any talk, including member-added ones (issue #119)."""
    member, pid = _linked_member(
        admin, given="Tessa", family="Talker", email="tessa.talker@example.edu"
    )
    talk = member.post(
        "/api/v1/talks",
        json={"title": "My seminar", "venue": "Somewhere U", "speaker_person_id": pid},
    ).json()
    r = admin.patch(
        f"/api/v1/talks/{talk['id']}",
        json={"title": "My seminar (corrected)", "status": "given", "is_invited": True},
    )
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "My seminar (corrected)"
    assert r.json()["status"] == "given"
    assert r.json()["is_invited"] is True


def test_personal_acknowledgement_text(admin):
    """Members set a grant/acknowledgement on their profile; the text is
    appended to the suggested acknowledgment of publications they are
    attached to (issue #127)."""
    member, pid = _linked_member(
        admin, given="Greta", family="Grant", email="greta.grant@example.edu"
    )
    # Self-editable: the member sets grant number + text on their own profile.
    r = member.patch(
        f"/api/v1/people/{pid}",
        json={
            "grant_number": "DE-SC0099999",
            "acknowledgement_text": (
                "The work of Greta Grant was supported by the U.S. Department "
                "of Energy under Grant No. DE-SC0099999."
            ),
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["grant_number"] == "DE-SC0099999"

    # A second person shares the same grant text — it must appear only once.
    twin = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Gustav", "family_name": "Grant", "email": "g.grant2@example.edu"},
    ).json()
    admin.post(f"/api/v1/people/{twin['id']}/status", json={"status": "active"})
    admin.patch(
        f"/api/v1/people/{twin['id']}",
        json={"acknowledgement_text": r.json()["acknowledgement_text"]},
    )
    # A reviewer's own acknowledgement must not leak into the text.
    reviewer = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Rea", "family_name": "Viewer", "email": "rea.viewer@example.edu"},
    ).json()
    admin.post(f"/api/v1/people/{reviewer['id']}/status", json={"status": "active"})
    admin.patch(
        f"/api/v1/people/{reviewer['id']}",
        json={"acknowledgement_text": "Reviewer funding that must not appear."},
    )

    pub = admin.post("/api/v1/publications", json={"title": "Acknowledgement test"}).json()
    admin.post(
        f"/api/v1/publications/{pub['id']}/people/bulk",
        json={"person_ids": [pid, twin["id"]], "role": "contributor"},
    )
    admin.post(
        f"/api/v1/publications/{pub['id']}/people",
        json={"person_id": reviewer["id"], "role": "reviewer"},
    )

    ack = admin.get(f"/api/v1/publications/{pub['id']}/acknowledgment").json()["text"]
    assert ack.count("Grant No. DE-SC0099999") == 1
    assert "must not appear" not in ack
    # The collaboration boilerplate still leads the text.
    assert ack.startswith("We thank our colleagues")


# --- Admin panel upgrades: site settings, login audit, reset/delete ------------


def test_site_settings_banner(admin):
    # Defaults: nothing set, unauthenticated read works (login page needs it).
    fresh = TestClient(app)
    r = fresh.get("/api/v1/site/settings")
    assert r.status_code == 200
    assert r.json() == {
        "banner_message": None,
        "banner_level": "info",
        "login_message": None,
        "carto_api_key": None,
    }

    # Admin sets a banner + login message.
    r = admin.patch(
        "/api/v1/site/settings",
        json={
            "banner_message": "Maintenance tonight 22:00 UTC",
            "banner_level": "warning",
            "login_message": "Contact the office for accounts.",
        },
    )
    assert r.status_code == 200, r.text
    pub = fresh.get("/api/v1/site/settings").json()
    assert pub["banner_message"] == "Maintenance tonight 22:00 UTC"
    assert pub["banner_level"] == "warning"
    assert pub["login_message"] == "Contact the office for accounts."

    # Members cannot write settings.
    member, _pid = _linked_member(
        admin, given="Seta", family="Settings", email="seta.settings@example.edu"
    )
    assert member.patch(
        "/api/v1/site/settings", json={"banner_message": "hax"}
    ).status_code == 403

    # Clearing the message takes the banner down; the level needn't be reset.
    admin.patch("/api/v1/site/settings", json={"banner_message": ""})
    assert fresh.get("/api/v1/site/settings").json()["banner_message"] is None

    # Unknown levels are rejected by the schema.
    assert admin.patch(
        "/api/v1/site/settings", json={"banner_level": "sparkly"}
    ).status_code == 422

    # CARTO basemap key (issue #138): admin sets it, everyone reads it, and
    # clearing it falls back to keyless tiles.
    admin.patch("/api/v1/site/settings", json={"carto_api_key": "test-carto-key"})
    assert fresh.get("/api/v1/site/settings").json()["carto_api_key"] == "test-carto-key"
    admin.patch("/api/v1/site/settings", json={"carto_api_key": ""})
    assert fresh.get("/api/v1/site/settings").json()["carto_api_key"] is None


def test_admin_password_reset_and_delete(admin):
    u = admin.post(
        "/api/v1/auth/users",
        json={
            "username": "lockedout",
            "password": "forgotten-pw",
            "role": "member",
            "person_id": _active_person(
                admin, given="Locked", family="Out", email="locked.out@example.edu"
            ),
        },
    ).json()

    r = admin.post(f"/api/v1/auth/users/{u['id']}/reset-password")
    assert r.status_code == 200, r.text
    temp = r.json()["temporary_password"]
    assert len(temp) >= 8

    # Old password is dead, the temporary one signs in.
    fresh = TestClient(app)
    assert fresh.post(
        "/api/v1/auth/login", json={"username": "lockedout", "password": "forgotten-pw"}
    ).status_code == 401
    assert fresh.post(
        "/api/v1/auth/login", json={"username": "lockedout", "password": temp}
    ).status_code == 200

    # Deleting the login removes the account (and self-delete is refused).
    me_id = admin.get("/api/v1/auth/me").json()["user"]["id"]
    assert admin.delete(f"/api/v1/auth/users/{me_id}").status_code == 400
    assert admin.delete(f"/api/v1/auth/users/{u['id']}").status_code == 204
    assert fresh.post(
        "/api/v1/auth/login", json={"username": "lockedout", "password": temp}
    ).status_code == 401


def test_login_events_audit(admin):
    # A failed then successful local sign-in both land in the audit.
    admin.post(
        "/api/v1/auth/users",
        json={
            "username": "audited",
            "password": "audited-pw-1",
            "role": "member",
            "person_id": _active_person(
                admin, given="Aud", family="Ited", email="aud.ited@example.edu"
            ),
        },
    )
    fresh = TestClient(app)
    fresh.post("/api/v1/auth/login", json={"username": "audited", "password": "wrong"})
    fresh.post("/api/v1/auth/login", json={"username": "audited", "password": "audited-pw-1"})

    events = admin.get("/api/v1/auth/login-events?limit=10").json()
    ours = [e for e in events if e["login"] == "audited" or e["username_attempted"] == "audited"]
    assert any(e["success"] for e in ours)
    assert any(not e["success"] for e in ours)
    # Newest first.
    assert events[0]["id"] >= events[-1]["id"]

    # Members cannot read the audit.
    assert fresh.get("/api/v1/auth/login-events").status_code == 403


def test_system_status(admin):
    r = admin.get("/api/v1/site/system")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["db_size_bytes"] > 0
    assert body["counts"]["users"] >= 1
    # Test databases get their schema from create_all, so there is no
    # alembic_version row — that must read as "not pending", not an error.
    assert body["db_revision"] is None
    assert body["migrations_pending"] is False
    assert body["code_revision"]  # the alembic head shipped with the code


# --- Web-based restore + multiple grants --------------------------------------


def test_restore_endpoint_validation_and_handshake(admin, tmp_path_factory):
    root, get_settings = _backups_env(tmp_path_factory)
    try:
        (root / "daily").mkdir()
        dump = root / "daily" / "usmccdb-2026-08-01.dump"
        dump.write_bytes(b"PGDMP" + b"\x00" * 16)

        # Idle before anything happened.
        assert admin.get("/api/v1/backups/restore-status").json()["state"] == "idle"

        # Confirmation word is required, verbatim.
        r = admin.post(
            "/api/v1/backups/restore",
            data={"confirm": "yes", "path": "daily/usmccdb-2026-08-01.dump"},
        )
        assert r.status_code == 400

        # Naming no target (or both kinds at once) is a 400.
        assert admin.post(
            "/api/v1/backups/restore", data={"confirm": "RESTORE"}
        ).status_code == 400

        # Path traversal / unknown files are 404s.
        for bad in ("daily/../evil.dump", "nope/usmccdb-2026-08-01.dump", "daily/missing.dump"):
            assert admin.post(
                "/api/v1/backups/restore", data={"confirm": "RESTORE", "path": bad}
            ).status_code == 404, bad

        # A valid request stages the sentinel and reports queued.
        r = admin.post(
            "/api/v1/backups/restore",
            data={"confirm": "RESTORE", "path": "daily/usmccdb-2026-08-01.dump"},
        )
        assert r.status_code == 202, r.text
        assert r.json()["state"] == "queued"
        assert r.json()["backup"] == "daily/usmccdb-2026-08-01.dump"
        sentinels = list((root / "requests").glob("*.restore"))
        assert len(sentinels) == 1
        assert sentinels[0].read_text().strip() == "daily/usmccdb-2026-08-01.dump"

        # While queued, a second restore is refused.
        assert admin.post(
            "/api/v1/backups/restore",
            data={"confirm": "RESTORE", "path": "daily/usmccdb-2026-08-01.dump"},
        ).status_code == 409

        # Simulate the sidecar finishing; status parses through.
        (root / "restore-status").write_text(
            "state=success\nat=2026-08-19T16:00:00Z\n"
            "backup=daily/usmccdb-2026-08-01.dump\ndetail=Restored.\n"
        )
        body = admin.get("/api/v1/backups/restore-status").json()
        assert body["state"] == "success"
        assert body["detail"] == "Restored."

        # Uploads must be pg_dump archives (PGDMP magic); good ones land in
        # uploads/ and show up in the snapshot list under that category.
        r = admin.post(
            "/api/v1/backups/restore",
            data={"confirm": "RESTORE"},
            files={"file": ("evil.dump", b"#!/bin/sh", "application/octet-stream")},
        )
        assert r.status_code == 400
        r = admin.post(
            "/api/v1/backups/restore",
            data={"confirm": "RESTORE"},
            files={"file": ("mine.dump", b"PGDMP" + b"\x01" * 8, "application/octet-stream")},
        )
        assert r.status_code == 202, r.text
        assert r.json()["backup"].startswith("uploads/upload-")
        cats = {s["category"] for s in admin.get("/api/v1/backups").json()["snapshots"]}
        assert "uploads" in cats
    finally:
        os.environ.pop("BACKUPS_DIR", None)
        os.environ.pop("BACKUP_TRIGGER_TIMEOUT_SECONDS", None)
        get_settings.cache_clear()


def test_multiple_grant_numbers(admin):
    member, pid = _linked_member(
        admin, given="Multi", family="Grant", email="multi.grant@example.edu"
    )
    grants = "DE-SC0011111, DE-SC0022222, PHY-2210533"
    r = member.patch(f"/api/v1/people/{pid}", json={"grant_number": grants})
    assert r.status_code == 200, r.text
    assert r.json()["grant_number"] == grants
    # More headroom than a single number: a long list still fits.
    many = ", ".join(f"DE-SC00{i:05d}" for i in range(20))
    assert len(many) < 500
    assert member.patch(f"/api/v1/people/{pid}", json={"grant_number": many}).status_code == 200


def test_institution_short_name_conflict(admin):
    a = admin.post(
        "/api/v1/institutions", json={"name": "Conflict U One", "short_name": "CU-A"}
    ).json()
    # Duplicate short_name on create is a 409.
    r = admin.post("/api/v1/institutions", json={"name": "Conflict U Two", "short_name": "CU-A"})
    assert r.status_code == 409
    b = admin.post(
        "/api/v1/institutions", json={"name": "Conflict U Two", "short_name": "CU-B"}
    ).json()
    # PATCHing onto a taken short_name must 409 too, not hit the unique
    # constraint (500) — the ROR auto-fill relies on this being catchable.
    r = admin.patch(f"/api/v1/institutions/{b['id']}", json={"short_name": "CU-A"})
    assert r.status_code == 409
    assert "Conflict U One" in r.json()["detail"]
    # Re-saving a row's own short_name stays fine.
    assert (
        admin.patch(f"/api/v1/institutions/{a['id']}", json={"short_name": "CU-A"}).status_code
        == 200
    )


def test_admin_alerts(admin):
    assert TestClient(app).get("/api/v1/alerts").status_code == 401
    # A plain member has nothing to act on: an empty panel, no nav item.
    member, member_pid = _linked_member(
        admin, given="Al", family="Erts", email="al.erts@example.edu"
    )
    r = member.get("/api/v1/alerts")
    assert r.status_code == 200, r.text
    assert r.json()["scope"] == "none" and r.json()["total"] == 0

    # A fresh registration: pending person at a new institution that has no
    # administrative contact yet.
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Nina",
            "family_name": "New",
            "email": "nina.new@example.edu",
            "career_stage": "postdoc",
            "institution_name": "Alertless University",
            "institution_is_us": True,
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    alerts = admin.get("/api/v1/alerts").json()
    assert alerts["scope"] == "admin"
    pending = {p["person_id"]: p for p in alerts["pending_registrations"]}
    assert pid in pending
    assert pending[pid]["detail"] == "Alertless University"
    # The office sees the membership and institution items, not the
    # account-management ones.
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "alerts.officer", "password": "office-pw-123", "role": "office"},
    )
    assert r.status_code == 201, r.text
    officer = TestClient(app)
    assert officer.post(
        "/api/v1/auth/login", json={"username": "alerts.officer", "password": "office-pw-123"}
    ).status_code == 200
    office_alerts = officer.get("/api/v1/alerts").json()
    assert office_alerts["scope"] == "office"
    assert pid in [p["person_id"] for p in office_alerts["pending_registrations"]]
    assert office_alerts["unreviewed_institutions"] == alerts["unreviewed_institutions"]
    assert office_alerts["unlinked_accounts"] == []
    assert office_alerts["role_suggestions"] == []
    assert office_alerts["migrations_pending"] is False
    # Free-text registration created the institution inactive: it shows up
    # for review, not (yet) as missing an administrative contact.
    unreviewed = {i["name"]: i for i in alerts["unreviewed_institutions"]}
    assert "Alertless University" in unreviewed
    inst_id = unreviewed["Alertless University"]["institution_id"]
    assert unreviewed["Alertless University"]["current_members"] == 1
    assert "Alertless University" not in [
        i["name"] for i in alerts["institutions_missing_admin_contact"]
    ]
    # The nav badge total counts every category.
    assert alerts["total"] == (
        len(alerts["pending_registrations"])
        + len(alerts["duplicate_registrations"])
        + len(alerts["unreviewed_institutions"])
        + len(alerts["institutions_missing_admin_contact"])
        + len(alerts["admin_contacts_away"])
        + len(alerts["unlinked_accounts"])
        + len(alerts["role_suggestions"])
        + len(alerts["active_without_affiliation"])
        + len(alerts["ineligible_voting_members"])
        + len(alerts["open_author_periods_not_active"])
        + len(alerts["affiliation_changes_to_review"])
        + (1 if alerts["migrations_pending"] else 0)
    )

    # Approval clears the pending alert; activating the institution moves it
    # from "review" to "no administrative contact".
    r = admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})
    assert r.status_code == 200, r.text
    r = admin.patch(f"/api/v1/institutions/{inst_id}", json={"is_active": True})
    assert r.status_code == 200, r.text
    alerts = admin.get("/api/v1/alerts").json()
    assert pid not in [p["person_id"] for p in alerts["pending_registrations"]]
    assert "Alertless University" not in [i["name"] for i in alerts["unreviewed_institutions"]]
    assert "Alertless University" in [
        i["name"] for i in alerts["institutions_missing_admin_contact"]
    ]

    # Naming an administrative contact clears the institution alert.
    r = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "admin_contact",
            "institution_id": inst_id,
            "start_date": "2025-01-01",
        },
    )
    assert r.status_code == 201, r.text
    alerts = admin.get("/api/v1/alerts").json()
    assert "Alertless University" not in [
        i["name"] for i in alerts["institutions_missing_admin_contact"]
    ]

    # An unlinked member sign-in shows up until it is linked to a person.
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "unlinked-orphan", "password": "orphan-pw-123", "role": "member"},
    )
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    alerts = admin.get("/api/v1/alerts").json()
    assert "unlinked-orphan" in [u["login"] for u in alerts["unlinked_accounts"]]
    assert admin.patch(f"/api/v1/auth/users/{uid}", json={"person_id": pid}).status_code == 200
    alerts = admin.get("/api/v1/alerts").json()
    assert uid not in [u["user_id"] for u in alerts["unlinked_accounts"]]

    # Ending the only affiliation leaves an active member without a current
    # institution.
    affil_id = admin.get(f"/api/v1/people/{pid}").json()["affiliations"][0]["id"]
    r = admin.patch(
        f"/api/v1/people/{pid}/affiliations/{affil_id}", json={"end_date": str(date.today())}
    )
    assert r.status_code == 200, r.text
    alerts = admin.get("/api/v1/alerts").json()
    assert pid in [p["person_id"] for p in alerts["active_without_affiliation"]]
    # …and flags them as an administrative contact who is no longer at the
    # institution they are the contact of.
    away = {c["person_id"]: c for c in alerts["admin_contacts_away"]}
    assert pid in away
    assert away[pid]["institution"] == "Alertless University"
    assert away[pid]["detail"] == "no current affiliation"

    # A stale voting flag (the API clears them on every edit path, so plant
    # one directly, as a bulk import or manual SQL could) is reported with
    # the reason.
    from sqlalchemy import text as sa_text

    with engine.begin() as conn:
        conn.execute(sa_text("UPDATE people SET is_voting = true WHERE id = :id"), {"id": pid})
    alerts = admin.get("/api/v1/alerts").json()
    voting = {p["person_id"]: p for p in alerts["ineligible_voting_members"]}
    assert pid in voting
    assert "US institution" in voting[pid]["detail"]
    with engine.begin() as conn:
        conn.execute(sa_text("UPDATE people SET is_voting = false WHERE id = :id"), {"id": pid})

    # An open-ended author period on someone who is no longer active.
    r = admin.post(f"/api/v1/people/{member_pid}/author-periods", json={"start_date": "2025-01-01"})
    assert r.status_code == 201, r.text
    alerts = admin.get("/api/v1/alerts").json()
    assert member_pid not in [
        p["person_id"] for p in alerts["open_author_periods_not_active"]
    ]
    r = admin.post(f"/api/v1/people/{member_pid}/status", json={"status": "alumni"})
    assert r.status_code == 200, r.text
    alerts = admin.get("/api/v1/alerts").json()
    stale = {p["person_id"]: p for p in alerts["open_author_periods_not_active"]}
    assert member_pid in stale
    assert stale[member_pid]["detail"] == "status is alumni"


def test_admin_contact_away_alert(admin):
    """An administrative contact who moves their primary affiliation away
    from their institution is flagged for re-assignment; ending the
    admin_contact position clears the alert."""
    pid = _active_person(
        admin, given="Connie", family="Tact", email="connie.tact@example.edu"
    )
    a = admin.post("/api/v1/institutions", json={"name": "Wandering Contact University"}).json()
    b = admin.post("/api/v1/institutions", json={"name": "Faraway Institute"}).json()
    assert admin.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": a["id"], "start_date": "2025-01-01"},
    ).status_code == 201
    r = admin.post(
        "/api/v1/collab-roles",
        json={
            "person_id": pid,
            "role": "admin_contact",
            "institution_id": a["id"],
            "start_date": "2025-01-01",
        },
    )
    assert r.status_code == 201, r.text
    role_id = r.json()["id"]

    # While they are at their institution, nothing is flagged.
    assert pid not in [
        c["person_id"] for c in admin.get("/api/v1/alerts").json()["admin_contacts_away"]
    ]

    # Moving the primary affiliation away raises the alert, naming both the
    # institution they are the contact of and where they went.
    assert admin.post(
        f"/api/v1/people/{pid}/institution",
        json={"institution_id": b["id"], "start_date": "2026-06-01"},
    ).status_code == 201
    alerts = admin.get("/api/v1/alerts").json()
    away = {c["person_id"]: c for c in alerts["admin_contacts_away"]}
    assert pid in away
    assert away[pid]["institution_id"] == a["id"]
    assert away[pid]["institution"] == "Wandering Contact University"
    assert away[pid]["detail"] == "now at Faraway Institute"
    assert alerts["total"] >= 1

    # The institution page's past-members listing: the mover is gone from the
    # current people list but shows under former=true with their period there
    # (the move closed the old affiliation on the move date, inclusive).
    assert pid not in [
        p["id"] for p in admin.get(f"/api/v1/people?institution_id={a['id']}").json()
    ]
    former = admin.get(f"/api/v1/people?institution_id={a['id']}&former=true").json()
    row = next(p for p in former if p["id"] == pid)
    assert row["affiliation_start"] == "2025-01-01"
    assert row["affiliation_end"] == "2026-06-01"
    # Where they are now, they are current, not former.
    assert pid not in [
        p["id"]
        for p in admin.get(f"/api/v1/people?institution_id={b['id']}&former=true").json()
    ]

    # The office sees the alert; a plain member sees nothing.
    member, _ = _linked_member(
        admin, given="Window", family="Shopper", email="window.shopper@example.edu"
    )
    assert member.get("/api/v1/alerts").json()["admin_contacts_away"] == []

    # Ending the position resolves it.
    assert admin.patch(
        f"/api/v1/collab-roles/{role_id}", json={"end_date": "2026-06-01"}
    ).status_code == 200
    assert pid not in [
        c["person_id"] for c in admin.get("/api/v1/alerts").json()["admin_contacts_away"]
    ]


def _role_account(admin, *, given, family, email, role):
    """Active person + an account with the given role linked to them; returns
    the logged-in client and the person id."""
    client, pid = _linked_member(admin, given=given, family=family, email=email)
    users = admin.get("/api/v1/auth/users").json()
    uid = next(u["id"] for u in users if u["person_id"] == pid)
    r = admin.patch(f"/api/v1/auth/users/{uid}", json={"role": role})
    assert r.status_code == 200, r.text
    return client, pid, uid


def test_speakers_role_manages_talks_only(admin):
    """Speakers committee accounts (issue #167) edit any talk, event and
    nomination but nothing else beyond a member."""
    speaker, _spid, _ = _role_account(
        admin, given="Sia", family="Speakers", email="sia.speakers@example.edu", role="speakers_committee"
    )
    assert speaker.get("/api/v1/auth/me").json()["permissions"] == ["speakers_committee", "member"]
    member, mpid = _linked_member(
        admin, given="Tom", family="Talkgiver", email="tom.talkgiver@example.edu"
    )

    # Events: members may not, the speakers committee may.
    assert member.post("/api/v1/events", json={"name": "Nope"}).status_code == 403
    r = speaker.post("/api/v1/events", json={"name": "Speakers Workshop"})
    assert r.status_code == 201, r.text
    event = r.json()
    assert speaker.patch(f"/api/v1/events/{event['id']}", json={"location": "Chicago"}).status_code == 200

    # Any talk, including one a member added.
    talk = member.post(
        "/api/v1/talks",
        json={"title": "Member seminar", "venue": "Home U", "speaker_person_id": mpid},
    ).json()
    r = speaker.patch(f"/api/v1/talks/{talk['id']}", json={"event_id": event["id"], "status": "given"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "given"

    # Nominations on a talk somebody else opened.
    open_talk = admin.post("/api/v1/talks", json={"title": "Plenary slot", "event_id": event["id"]}).json()
    nom = speaker.post(f"/api/v1/talks/{open_talk['id']}/nominations", json={"person_id": mpid})
    assert nom.status_code == 201, nom.text
    r = speaker.patch(f"/api/v1/nominations/{nom.json()['id']}", json={"status": "assigned"})
    assert r.status_code == 200, r.text
    assert member.patch(f"/api/v1/nominations/{nom.json()['id']}", json={"status": "shortlisted"}).status_code == 403

    # Nothing beyond talks: no working groups, roles, institutions, people
    # moderation, or account listing.
    assert speaker.post("/api/v1/working-groups", json={"name": "WG", "slug": "spk-wg"}).status_code == 403
    assert speaker.post(
        "/api/v1/collab-roles", json={"person_id": mpid, "role": "chair", "start_date": "2026-01-01"}
    ).status_code == 403
    assert speaker.post("/api/v1/institutions", json={"name": "Nope U"}).status_code == 403
    assert speaker.post(f"/api/v1/people/{mpid}/status", json={"status": "inactive"}).status_code == 403
    assert speaker.get("/api/v1/auth/users").status_code == 403
    # The alerts panel is scoped, not gated: a speakers-committee account has nothing in it.
    assert speaker.get("/api/v1/alerts").json()["scope"] == "none"
    assert speaker.delete(f"/api/v1/events/{event['id']}").status_code == 204


def test_leadership_role_manages_working_groups(admin):
    """Leadership accounts (representatives / deputies, issue #167): working
    groups, their members and coordinators, plus everything speakers can do —
    but no other positions and no membership moderation."""
    lead, lpid, _ = _role_account(
        admin, given="Rep", family="Resentative", email="rep.resentative@example.edu", role="leadership"
    )
    assert lead.get("/api/v1/auth/me").json()["permissions"] == ["leadership", "speakers_committee", "member"]
    member, mpid = _linked_member(
        admin, given="Wanda", family="Worker", email="wanda.worker@example.edu"
    )

    r = lead.post("/api/v1/working-groups", json={"name": "Targetry", "slug": "targetry"})
    assert r.status_code == 201, r.text
    wg = r.json()
    assert lead.patch(
        f"/api/v1/working-groups/{wg['id']}", json={"description": "Targets", "areas": "Accelerator"}
    ).status_code == 200
    # Adding somebody else to a group (members may only add themselves).
    assert member.post(f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": lpid}).status_code == 403
    assert lead.post(f"/api/v1/working-groups/{wg['id']}/members", json={"person_id": mpid}).status_code == 201
    assert lead.delete(f"/api/v1/working-groups/{wg['id']}/members/{mpid}").status_code == 204
    # Deleting a group stays admin-only.
    assert lead.delete(f"/api/v1/working-groups/{wg['id']}").status_code == 403

    # Coordinators yes; any other position no.
    r = lead.post(
        "/api/v1/collab-roles",
        json={"person_id": mpid, "role": "wg_coordinator", "working_group_id": wg["id"], "start_date": "2026-01-01"},
    )
    assert r.status_code == 201, r.text
    coordinator_role = r.json()
    # Naming a coordinator re-adds them to the group's members (they were
    # removed above) and the member listing tags them; role listings carry
    # the group's areas for the Leadership page's Area column.
    members = lead.get(f"/api/v1/working-groups/{wg['id']}/members").json()
    assert [(m["id"], m["is_coordinator"]) for m in members] == [(mpid, True)]
    assert coordinator_role["working_group"]["areas"] == "Accelerator"
    assert lead.patch(f"/api/v1/collab-roles/{coordinator_role['id']}", json={"end_date": "2026-12-31"}).status_code == 200
    assert lead.post(
        "/api/v1/collab-roles",
        json={"person_id": mpid, "role": "speakers_comm", "start_date": "2026-01-01"},
    ).status_code == 403
    inst = admin.post("/api/v1/institutions", json={"name": "Lead Lab"}).json()
    assert lead.post(
        "/api/v1/collab-roles",
        json={"person_id": mpid, "role": "admin_contact", "institution_id": inst["id"], "start_date": "2026-01-01"},
    ).status_code == 403
    office_role = admin.post(
        "/api/v1/collab-roles",
        json={"person_id": mpid, "role": "lsg_member", "start_date": "2026-01-01"},
    ).json()
    assert lead.patch(f"/api/v1/collab-roles/{office_role['id']}", json={"end_date": "2026-06-30"}).status_code == 403
    assert lead.delete(f"/api/v1/collab-roles/{office_role['id']}").status_code == 403
    assert lead.delete(f"/api/v1/collab-roles/{coordinator_role['id']}").status_code == 204
    # The membership survives the role: still listed, no longer tagged.
    members = lead.get(f"/api/v1/working-groups/{wg['id']}/members").json()
    assert [(m["id"], m["is_coordinator"]) for m in members] == [(mpid, False)]

    # Talks and events come with the role.
    assert lead.post("/api/v1/events", json={"name": "Leadership Retreat"}).status_code == 201
    talk = member.post("/api/v1/talks", json={"title": "WG talk", "venue": "X", "speaker_person_id": mpid}).json()
    assert lead.patch(f"/api/v1/talks/{talk['id']}", json={"working_group_id": wg["id"]}).status_code == 200

    # Publications: full control, including status changes, reviewers and
    # author-list previews, on a paper somebody else opened.
    pub = member.post(
        "/api/v1/publications", json={"title": "A Paper by Wanda", "pub_type": "paper"}
    )
    assert pub.status_code == 201, pub.text
    pub = pub.json()
    assert lead.patch(f"/api/v1/publications/{pub['id']}", json={"title": "A Paper (edited)"}).status_code == 200
    assert lead.post(
        f"/api/v1/publications/{pub['id']}/people", json={"person_id": lpid, "role": "reviewer"}
    ).status_code == 201
    r = lead.post(f"/api/v1/publications/{pub['id']}/status", json={"status": "collab_review"})
    assert r.status_code == 200, r.text
    assert lead.post("/api/v1/author-lists/preview", json={"cutoff_date": "2026-01-01"}).status_code == 200
    assert member.post("/api/v1/author-lists/preview", json={"cutoff_date": "2026-01-01"}).status_code == 403

    # Not the office: no moderation, institutions, affiliations, or accounts.
    assert lead.post(f"/api/v1/people/{mpid}/status", json={"status": "inactive"}).status_code == 403
    assert lead.post("/api/v1/institutions", json={"name": "Nope U"}).status_code == 403
    assert lead.get("/api/v1/auth/users").status_code == 403


def test_role_suggestion_alerts(admin):
    """Leadership positions never change an account by themselves (issue
    #167): the alerts panel suggests the matching role and the admin applies
    it — and flags position-only roles once the position has ended."""

    def suggestion_for(uid):
        alerts = admin.get("/api/v1/alerts").json()
        assert alerts["total"] >= len(alerts["role_suggestions"])
        return next((s for s in alerts["role_suggestions"] if s["user_id"] == uid), None)

    # A deputy representative signs in as a plain member: suggested leadership.
    dep, dpid = _linked_member(admin, given="Dee", family="Puty", email="dee.puty@example.edu")
    duid = next(u["id"] for u in admin.get("/api/v1/auth/users").json() if u["person_id"] == dpid)
    assert suggestion_for(duid) is None
    pos = admin.post(
        "/api/v1/collab-roles",
        json={"person_id": dpid, "role": "deputy_representative", "detail": "Theory", "start_date": "2026-01-01"},
    )
    assert pos.status_code == 201, pos.text
    # The position alone grants nothing.
    assert dep.post("/api/v1/working-groups", json={"name": "Theory WG", "slug": "theory-wg"}).status_code == 403
    s = suggestion_for(duid)
    assert s is not None
    assert (s["current_role"], s["suggested_role"]) == ("member", "leadership")
    assert s["detail"] == "Deputy Theory Representative"
    assert s["person_id"] == dpid and s["login"] == "dee.puty"
    # Applying the suggestion (what the panel's button does) clears it and
    # unlocks the permissions.
    assert admin.patch(f"/api/v1/auth/users/{duid}", json={"role": "leadership"}).status_code == 200
    assert suggestion_for(duid) is None
    assert dep.post("/api/v1/working-groups", json={"name": "Theory WG", "slug": "theory-wg"}).status_code == 201

    # The chair, already office, is nudged towards admin; two positions list both.
    chair, cpid, cuid = _role_account(
        admin, given="Cha", family="Irperson", email="cha.irperson@example.edu", role="office"
    )
    for role in ("chair", "speakers_comm"):
        assert admin.post(
            "/api/v1/collab-roles", json={"person_id": cpid, "role": role, "start_date": "2026-01-01"}
        ).status_code == 201
    s = suggestion_for(cuid)
    assert (s["current_role"], s["suggested_role"]) == ("office", "admin")
    assert s["detail"] == "Chair, Speakers Committee"

    # A future-dated or ended position does not count …
    fut, fpid, fuid = _role_account(
        admin, given="Fu", family="Ture", email="fu.ture@example.edu", role="member"
    )
    assert admin.post(
        "/api/v1/collab-roles",
        json={"person_id": fpid, "role": "representative", "detail": "Accelerator", "start_date": "2999-01-01"},
    ).status_code == 201
    assert suggestion_for(fuid) is None

    # … and a leadership/speakers account whose position ended is flagged for
    # demotion, naming the position; one with no position history too.
    spk, spid, suid = _role_account(
        admin, given="Ex", family="Speaker", email="ex.speaker@example.edu", role="speakers_committee"
    )
    assert admin.post(
        "/api/v1/collab-roles",
        json={"person_id": spid, "role": "speakers_comm", "start_date": "2024-01-01", "end_date": "2025-06-30"},
    ).status_code == 201
    s = suggestion_for(suid)
    assert (s["current_role"], s["suggested_role"]) == ("speakers_committee", "member")
    assert s["detail"] == "Speakers Committee ended 2025-06-30"
    _, _, nuid = _role_account(
        admin, given="No", family="Position", email="no.position@example.edu", role="leadership"
    )
    s = suggestion_for(nuid)
    assert (s["suggested_role"], s["detail"]) == ("member", "no active leadership position")
    # A leadership account whose only active position is on the speakers
    # committee is suggested the narrower role.
    assert admin.post(
        "/api/v1/collab-roles", json={"person_id": spid, "role": "speakers_comm", "start_date": "2026-01-01"}
    ).status_code == 201
    assert admin.patch(f"/api/v1/auth/users/{suid}", json={"role": "leadership"}).status_code == 200
    s = suggestion_for(suid)
    assert (s["current_role"], s["suggested_role"]) == ("leadership", "speakers_committee")
    assert s["detail"] == "current position: Speakers Committee"

    # Office and admin accounts with no position history are never flagged —
    # they are given for other reasons …
    _, _, ouid = _role_account(
        admin, given="Off", family="Ice", email="off.ice@example.edu", role="office"
    )
    assert suggestion_for(ouid) is None
    # … but an ex-chair still holding admin is, naming the ended term; and so
    # is an office account whose only remaining position is a lesser one.
    assert admin.patch(f"/api/v1/auth/users/{suid}", json={"role": "office"}).status_code == 200
    s = suggestion_for(suid)
    assert (s["current_role"], s["suggested_role"]) == ("office", "speakers_committee")
    exc, xpid, xuid = _role_account(
        admin, given="Ex", family="Chair", email="ex.chair@example.edu", role="admin"
    )
    assert admin.post(
        "/api/v1/collab-roles",
        json={"person_id": xpid, "role": "chair", "start_date": "2024-01-01", "end_date": "2025-12-31"},
    ).status_code == 201
    s = suggestion_for(xuid)
    assert (s["current_role"], s["suggested_role"]) == ("admin", "member")
    assert s["detail"] == "Chair ended 2025-12-31"

    # The admin may reject a suggestion: it stays quiet (the account keeps its
    # role) until the person's positions change again.
    r = admin.post(
        "/api/v1/alerts/role-suggestions/dismiss",
        json={"user_id": xuid, "suggested_role": "member", "detail": s["detail"]},
    )
    assert r.status_code == 204, r.text
    assert suggestion_for(xuid) is None
    assert admin.get("/api/v1/auth/users").json() and any(
        u["id"] == xuid and u["role"] == "admin" for u in admin.get("/api/v1/auth/users").json()
    )
    assert admin.post(
        "/api/v1/alerts/role-suggestions/dismiss",
        json={"user_id": xuid, "suggested_role": "member", "detail": s["detail"]},
    ).status_code == 204  # idempotent
    assert admin.post(
        "/api/v1/alerts/role-suggestions/dismiss",
        json={"user_id": 999999, "suggested_role": "member", "detail": "x"},
    ).status_code == 404
    # A new (later-ending) term changes the detail and raises it again.
    assert admin.post(
        "/api/v1/collab-roles",
        json={"person_id": xpid, "role": "vice_chair", "start_date": "2026-01-01", "end_date": "2026-03-31"},
    ).status_code == 201
    s = suggestion_for(xuid)
    assert s is not None and s["detail"] == "Vice Chair ended 2026-03-31"
    # Only admins dismiss.
    assert exc.post(
        "/api/v1/alerts/role-suggestions/dismiss",
        json={"user_id": xuid, "suggested_role": "member", "detail": s["detail"]},
    ).status_code == 204  # exc is an admin account itself
    # Inactive accounts are left alone.
    assert admin.patch(f"/api/v1/auth/users/{nuid}", json={"is_active": False}).status_code == 200
    assert suggestion_for(nuid) is None


def test_merge_keeps_more_privileged_new_role(admin):
    """Account merge picks the higher of the two roles across the full
    ladder — leadership outranks speakers_committee."""
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "merge-lead", "password": "merge-pw-123", "role": "leadership"},
    )
    assert r.status_code == 201, r.text
    keep = r.json()
    from sqlalchemy import text as sa_text

    with engine.begin() as conn:
        conn.execute(
            sa_text(
                "INSERT INTO users (orcid, role, is_active, created_at, updated_at) "
                "VALUES ('0000-0002-9999-1234', 'speakers_committee', true, now(), now())"
            )
        )
    other = next(u for u in admin.get("/api/v1/auth/users").json() if u["orcid"] == "0000-0002-9999-1234")
    r = admin.post(f"/api/v1/auth/users/{other['id']}/merge/{keep['id']}")
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "leadership"
    assert r.json()["username"] == "merge-lead"


def test_notification_routing_and_email_log(admin, monkeypatch):
    """Issue #166: registrants hear back on approval / rejection, office-made
    status changes tell the member, nominations reach the speakers committee,
    assigned speakers and new coordinators are told, the admin list can be a
    separate address from CONTACT_EMAIL, and every send lands in the admin
    email log."""
    import app.services.email as email_mod

    from app.config import get_settings

    sent = []
    monkeypatch.setattr(email_mod, "_deliver", sent.append)
    monkeypatch.setenv("ADMIN_EMAIL", "db-admins@example.edu")
    get_settings.cache_clear()
    try:
        # --- Registration: the admin list (not CONTACT_EMAIL) is asked to review.
        r = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": "Nadia",
                "family_name": "Newcomer",
                "email": "nadia.newcomer@example.edu",
                "career_stage": "postdoc",
            },
        )
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        assert len(sent) == 1
        assert "db-admins@example.edu" in sent[0]["To"]
        assert "office@example.edu" not in sent[0]["To"]

        # Approval tells the registrant how to get in.
        sent.clear()
        assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
        assert [(m["To"], m["Subject"]) for m in sent] == [
            ("nadia.newcomer@example.edu", "Your USMCC membership has been approved")
        ]
        assert "Sign in with your ORCID iD" in sent[0].get_content()

        # An office-made change afterwards tells the member…
        sent.clear()
        assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "inactive"}).status_code == 200
        assert [(m["To"], m["Subject"]) for m in sent] == [
            ("nadia.newcomer@example.edu", "Your USMCC membership status is now inactive")
        ]
        # …a member's own change tells nobody.
        nadia, _ = _linked_member(
            admin, given="Only", family="Placeholder", email="only.placeholder@example.edu"
        )
        # (Give Nadia a login of her own instead of the helper's throwaway.)
        assert admin.post(
            "/api/v1/auth/users",
            json={"username": "nadia", "password": "member-pw-123", "role": "member", "person_id": pid},
        ).status_code == 201
        nadia = TestClient(app)
        assert nadia.post(
            "/api/v1/auth/login", json={"username": "nadia", "password": "member-pw-123"}
        ).status_code == 200
        sent.clear()
        assert nadia.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
        assert sent == []

        # Rejection is neutral and never quotes the office's note.
        rej = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": "Rob",
                "family_name": "Refused",
                "email": "rob.refused@example.edu",
                "career_stage": "other",
            },
        ).json()
        sent.clear()
        assert admin.post(
            f"/api/v1/people/{rej['id']}/status",
            json={"status": "rejected", "note": "INTERNAL: not a physicist"},
        ).status_code == 200
        assert [(m["To"], m["Subject"]) for m in sent] == [
            ("rob.refused@example.edu", "Your USMCC membership registration")
        ]
        assert "INTERNAL" not in sent[0].get_content()

        # --- Speakers bureau: a speakers-committee account (no position row)
        # hears about nominations; the nominator does not; the assigned
        # speaker is told.
        committee, committee_pid = _linked_member(
            admin, given="Sam", family="Speakers", email="sam.speakers@example.edu"
        )
        committee_user = next(
            u for u in admin.get("/api/v1/auth/users").json() if u["person_id"] == committee_pid
        )
        assert admin.patch(
            f"/api/v1/auth/users/{committee_user['id']}", json={"role": "speakers_committee"}
        ).status_code == 200
        event = admin.post("/api/v1/events", json={"name": "Notify Workshop"}).json()
        talk = admin.post(
            "/api/v1/talks", json={"title": "Notified Talk", "event_id": event["id"]}
        ).json()
        sent.clear()
        nom = nadia.post(f"/api/v1/talks/{talk['id']}/nominations", json={"person_id": pid})
        assert nom.status_code == 201, nom.text
        assert len(sent) == 1
        assert "sam.speakers@example.edu" in sent[0]["To"]
        assert "nadia.newcomer@example.edu" not in sent[0]["To"]
        assert sent[0]["Subject"] == "Speaker nomination: Nadia Newcomer for Notified Talk"

        sent.clear()
        assert committee.patch(
            f"/api/v1/nominations/{nom.json()['id']}", json={"status": "assigned"}
        ).status_code == 200
        assert [(m["To"], m["Subject"]) for m in sent] == [
            ("nadia.newcomer@example.edu", "You have been assigned a talk: Notified Talk")
        ]
        # Re-saving the same speaker on the talk sends nothing; a new one is told.
        sent.clear()
        assert admin.patch(
            f"/api/v1/talks/{talk['id']}", json={"speaker_person_id": pid}
        ).status_code == 200
        assert sent == []
        assert admin.patch(
            f"/api/v1/talks/{talk['id']}", json={"speaker_person_id": committee_pid}
        ).status_code == 200
        assert [m["To"] for m in sent] == ["sam.speakers@example.edu"]

        # --- Working groups: a new coordinator is announced to the leadership
        # (role account or Council position) and to the person.
        lead, lead_pid = _linked_member(
            admin, given="Lena", family="Leader", email="lena.leader@example.edu"
        )
        lead_user = next(
            u for u in admin.get("/api/v1/auth/users").json() if u["person_id"] == lead_pid
        )
        assert admin.patch(
            f"/api/v1/auth/users/{lead_user['id']}", json={"role": "leadership"}
        ).status_code == 200
        wg = admin.post(
            "/api/v1/working-groups", json={"name": "Notify WG", "slug": "notify-wg"}
        ).json()
        sent.clear()
        role = admin.post(
            "/api/v1/collab-roles",
            json={
                "person_id": pid,
                "role": "wg_coordinator",
                "working_group_id": wg["id"],
                "start_date": "2026-01-01",
            },
        )
        assert role.status_code == 201, role.text
        assert len(sent) == 1
        assert sent[0]["Subject"] == "New coordinator for Notify WG: Nadia Newcomer"
        for addr in ("lena.leader@example.edu", "nadia.newcomer@example.edu"):
            assert addr in sent[0]["To"]
        # Ending the term (patch) and removing (delete) both announce; a
        # date-only edit that keeps the term open does not.
        sent.clear()
        assert admin.patch(
            f"/api/v1/collab-roles/{role.json()['id']}", json={"start_date": "2025-12-01"}
        ).status_code == 200
        assert sent == []
        assert admin.patch(
            f"/api/v1/collab-roles/{role.json()['id']}", json={"end_date": "2026-01-31"}
        ).status_code == 200
        assert [m["Subject"] for m in sent] == ["Ended coordinator for Notify WG: Nadia Newcomer"]
        sent.clear()
        assert admin.delete(f"/api/v1/collab-roles/{role.json()['id']}").status_code == 204
        assert sent == []  # already closed — nothing to announce

        # --- The email log: admin-only, newest first, filterable, and the
        # test-email button records its send like any other.
        assert nadia.get("/api/v1/email-log").status_code == 403
        page = admin.get("/api/v1/email-log?limit=5").json()
        assert page["total"] >= 8
        assert len(page["items"]) == 5
        assert page["items"][0]["kind"] == "wg_coordinator_changed"
        assert page["items"][0]["status"] == "sent"
        assert page["items"][0]["person_name"] == "Nadia Newcomer"
        assert page["items"][0]["actor_login"] == "testadmin"
        assert "registration_approved" in page["kinds"]
        approved = admin.get(
            "/api/v1/email-log?kind=registration_approved&q=nadia.newcomer"
        ).json()
        assert approved["total"] == 1
        assert approved["items"][0]["recipients"] == "nadia.newcomer@example.edu"
        assert "welcome" in approved["items"][0]["body"]
        assert admin.get("/api/v1/email-log?q=rob.refused").json()["total"] == 1

        # The bootstrap admin has no person → no address to test with.
        assert admin.post("/api/v1/email-log/test").status_code == 400
        sent.clear()
        # An admin with a person can; the send is logged.
        lead_admin = next(
            u for u in admin.get("/api/v1/auth/users").json() if u["person_id"] == lead_pid
        )
        assert admin.patch(
            f"/api/v1/auth/users/{lead_admin['id']}", json={"role": "admin"}
        ).status_code == 200
        r = lead.post("/api/v1/email-log/test")
        assert r.status_code == 202, r.text
        assert r.json()["sent_to"] == ["lena.leader@example.edu"]
        assert [m["Subject"] for m in sent] == ["USMCC database test email"]
        latest = admin.get("/api/v1/email-log?kind=test").json()["items"][0]
        assert latest["status"] == "sent" and latest["actor_login"] == "lena.leader"

        # A delivery failure is logged as such, with the error.
        def boom(msg):
            raise RuntimeError("SMTP said no")

        monkeypatch.setattr(email_mod, "_deliver", boom)
        assert lead.post("/api/v1/email-log/test").status_code == 202
        latest = admin.get("/api/v1/email-log?status=failed").json()["items"][0]
        assert latest["kind"] == "test" and "SMTP said no" in latest["error"]
    finally:
        get_settings.cache_clear()


def test_admin_view_as(admin, monkeypatch):
    """An admin may see the site as any account holder and act with their
    permissions, while everything done is still recorded as the admin."""
    sent = []
    monkeypatch.setattr("app.services.notifications.send_email", lambda m: sent.append(m))

    member, pid = _linked_member(
        admin, given="Viewed", family="Person", email="viewed.person@example.edu"
    )
    users = {u["username"]: u for u in admin.get("/api/v1/auth/users").json()}
    admin_id = users["testadmin"]["id"]
    member_id = users["viewed.person"]["id"]

    # Members cannot view as anyone.
    assert member.post(f"/api/v1/auth/view-as/{admin_id}").status_code == 403

    viewer = TestClient(app)
    assert (
        viewer.post(
            "/api/v1/auth/login", json={"username": "testadmin", "password": "testadmin-pw"}
        ).status_code
        == 200
    )
    # Not as yourself, not as a deactivated account, not as one the
    # membership gate turns away.
    assert viewer.post(f"/api/v1/auth/view-as/{admin_id}").status_code == 400
    assert viewer.post("/api/v1/auth/view-as/999999").status_code == 404
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "nobody-linked", "password": "member-pw-123", "role": "member"},
    )
    assert r.status_code == 201, r.text
    r = viewer.post(f"/api/v1/auth/view-as/{r.json()['id']}")
    assert r.status_code == 400 and "no access" in r.json()["detail"]

    r = viewer.post(f"/api/v1/auth/view-as/{member_id}")
    assert r.status_code == 200, r.text
    me = r.json()
    assert me["user"]["id"] == member_id
    assert me["person_id"] == pid
    assert me["permissions"] == ["member"]
    assert me["actor"]["id"] == admin_id
    # The session now acts as the member: admin pages are gone, the member's
    # own contextual permissions are there.
    assert viewer.get("/api/v1/auth/me").json()["user"]["id"] == member_id
    assert viewer.get("/api/v1/auth/users").status_code == 403
    assert viewer.get("/api/v1/people").status_code == 200
    assert viewer.post(f"/api/v1/auth/view-as/{admin_id}").status_code == 400  # self again
    r = viewer.post("/api/v1/auth/me/password", json={"current_password": "x" * 8, "new_password": "y" * 8})
    assert r.status_code == 403 and "viewing" in r.json()["detail"]
    talk = member.post(
        "/api/v1/talks", json={"title": "Member's own seminar", "talk_type": "seminar"}
    ).json()
    assert viewer.patch(f"/api/v1/talks/{talk['id']}", json={"title": "Edited while viewing"}).status_code == 200

    # …but what is done is recorded against the admin, and mail names them.
    r = viewer.post(f"/api/v1/people/{pid}/status", json={"status": "inactive"})
    assert r.status_code == 200, r.text
    events = admin.get(f"/api/v1/people/{pid}/events").json()
    assert events[-1]["to_status"] == "inactive"
    assert events[-1]["actor_user_id"] == admin_id
    assert sent and sent[-1].actor_user_id == admin_id
    assert "testadmin" in sent[-1].body
    r = viewer.post("/api/v1/talks", json={"title": "Added while viewing", "talk_type": "seminar"})
    assert r.status_code == 201, r.text
    assert r.json()["created_by_user_id"] == admin_id
    # The start is in the sign-in history.
    history = admin.get("/api/v1/auth/login-events?limit=5").json()
    viewed = [e for e in history if e["method"] == "view_as"]
    assert viewed and viewed[0]["login"] == "testadmin"
    assert viewed[0]["username_attempted"] == "viewed.person"

    # Deactivating the viewed account reverts the session to the admin's own
    # view instead of locking them out.
    assert admin.patch(f"/api/v1/auth/users/{member_id}", json={"is_active": False}).status_code == 200
    me = viewer.get("/api/v1/auth/me").json()
    assert me["user"]["id"] == admin_id and me["actor"] is None
    admin.patch(f"/api/v1/auth/users/{member_id}", json={"is_active": True})

    # Stop: back to the admin's own rights.
    assert viewer.post(f"/api/v1/auth/view-as/{member_id}").status_code == 200
    r = viewer.post("/api/v1/auth/view-as/stop")
    assert r.status_code == 200, r.text
    assert r.json()["user"]["id"] == admin_id and r.json()["actor"] is None
    assert "admin" in r.json()["permissions"]
    assert viewer.get("/api/v1/auth/users").status_code == 200


def test_set_public_listing_bulk_update(admin, tmp_path):
    # One-time bulk opt-in of members who consented in another system: all
    # people are set to listed except the excluded emails, which are set to
    # not listed — case-insensitively, from --exclude and a file — and an
    # excluded email that matches nobody aborts without writing anything.
    import typer

    from app.cli import set_public_listing

    def make(given: str, email: str, consent: bool) -> int:
        r = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": given,
                "family_name": "Listing",
                "email": email,
                "public_listing_consent": consent,
            },
        )
        assert r.status_code == 201, r.text
        return r.json()["id"]

    yes = make("Yes", "yes.listing@example.edu", False)
    already = make("Already", "already.listing@example.edu", True)
    no_flag = make("Noflag", "noflag.listing@example.edu", True)
    no_file = make("Nofile", "nofile.listing@example.edu", False)

    def consent(pid: int) -> bool:
        return admin.get(f"/api/v1/people/{pid}").json()["public_listing_consent"]

    # A typo in the exclusion list must not silently list someone who opted out.
    with pytest.raises(typer.Exit):
        set_public_listing(exclude=["nobody@example.edu"], exclude_file=None, dry_run=False)
    assert consent(yes) is False and consent(no_flag) is True

    exclude_file = tmp_path / "opt-out.txt"
    exclude_file.write_text("# people who asked not to be listed\n\nnofile.listing@example.edu\n")

    set_public_listing(
        exclude=["NOFLAG.Listing@example.edu"], exclude_file=exclude_file, dry_run=True
    )
    assert consent(yes) is False and consent(no_flag) is True  # dry run wrote nothing

    set_public_listing(
        exclude=["NOFLAG.Listing@example.edu"], exclude_file=exclude_file, dry_run=False
    )
    assert consent(yes) is True
    assert consent(already) is True
    assert consent(no_flag) is False
    assert consent(no_file) is False


def test_public_talks_list(admin):
    """The public talks page (issue #175) needs no sign-in and shows assigned
    and given talks with their conference — but names a speaker only with
    their public-listing consent, strips non-http links, and never leaks
    notes, nominations, status or the committee's open slots."""
    listed = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Pat",
            "family_name": "Public",
            "preferred_name": "Patty",
            "email": "pat.public@example.edu",
            "public_listing_consent": True,
        },
    ).json()
    private = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Quinn",
            "family_name": "Quiet",
            "email": "quinn.quiet@example.edu",
            "public_listing_consent": False,
        },
    ).json()
    for p in (listed, private):
        admin.post(f"/api/v1/people/{p['id']}/status", json={"status": "active"})
    # Institution history: at Old U until the move, at New U from 2026-06-01.
    old_u = admin.post("/api/v1/institutions", json={"name": "Old Public U", "short_name": "OldU"}).json()
    new_u = admin.post("/api/v1/institutions", json={"name": "New Public U", "short_name": "NewU"}).json()
    admin.post(
        f"/api/v1/people/{listed['id']}/institution",
        json={"institution_id": old_u["id"], "start_date": "2020-01-01"},
    )
    admin.post(
        f"/api/v1/people/{listed['id']}/institution",
        json={"institution_id": new_u["id"], "start_date": "2026-06-01"},
    )
    wg = admin.post(
        "/api/v1/working-groups", json={"name": "Public Detector WG", "slug": "public-det"}
    ).json()
    event = admin.post(
        "/api/v1/events",
        json={
            "name": "Public Talks Conf 2026",
            "url": "https://conf.example.org/2026",
            "location": "Knoxville, TN",
            "start_date": "2026-06-01",
            "end_date": "2026-06-05",
            "notes": "internal planning notes",
        },
    ).json()

    def talk(**extra):
        body = {"title": "t", "event_id": event["id"], "status": "given", **extra}
        r = admin.post("/api/v1/talks", json=body)
        assert r.status_code == 201, r.text
        return r.json()

    shown = talk(
        title="Muon collider overview",
        speaker_person_id=listed["id"],
        date="2026-06-02",
        talk_type="plenary",
        is_invited=True,
        url="https://indico.example.org/contrib/1",
        notes="selection committee discussion",
        working_group_id=wg["id"],
    )
    # The API refuses non-http links (issue #188), but imported or legacy
    # rows may carry them — plant some below the API and make sure the
    # public page still drops them.
    from sqlalchemy import text

    from app.db import engine

    with engine.begin() as conn:
        conn.execute(
            text("UPDATE talks SET slides_url = 'ftp://not-allowed.example.org/slides' WHERE id = :id"),
            {"id": shown["id"]},
        )
        conn.execute(
            text("UPDATE events SET url = 'javascript:alert(1)' WHERE id = :id"),
            {"id": event["id"]},
        )
    withheld = talk(title="Detector status", speaker_person_id=private["id"], date="2026-06-03")
    upcoming = talk(title="Upcoming plenary", status="assigned", date="2026-06-04")
    seminar = talk(
        title="Campus colloquium",
        event_id=None,
        venue="UTK physics colloquium",
        talk_type="colloquium",
        speaker_person_id=listed["id"],
        date="2026-05-20",
    )
    hidden = [
        talk(title="Open slot", status="open")["id"],
        talk(title="Nominations running", status="nominations")["id"],
        talk(title="Cancelled talk", status="cancelled")["id"],
    ]

    anon = TestClient(app)
    r = anon.get("/api/v1/talks/public")
    assert r.status_code == 200, r.text
    by_id = {t["id"]: t for t in r.json()}
    assert shown["id"] in by_id and withheld["id"] in by_id
    assert upcoming["id"] in by_id and seminar["id"] in by_id
    assert not any(h in by_id for h in hidden)

    s = by_id[shown["id"]]
    # Preferred name, like the directory shows it; invited flag and links kept.
    assert s["speaker_name"] == "Patty Public"
    # Institution as of the talk date (moved to NewU on 2026-06-01) and the
    # working group as the "area".
    assert s["speaker_institution"] == "NewU"
    assert s["working_group"] == "Public Detector WG"
    assert by_id[seminar["id"]]["speaker_institution"] == "OldU"  # 2026-05-20
    assert s["is_invited"] is True and s["talk_type"] == "plenary"
    assert s["url"] == "https://indico.example.org/contrib/1"
    assert s["slides_url"] is None  # non-http scheme dropped
    assert s["event"]["name"] == "Public Talks Conf 2026"
    assert s["event"]["location"] == "Knoxville, TN"
    assert s["event"]["url"] is None  # javascript: scheme dropped
    # Nothing internal in either the talk or the conference.
    for key in ("notes", "nominations", "status", "speaker_person_id", "speaker", "created_by_user_id"):
        assert key not in s
    assert "notes" not in s["event"] and "abstract_deadline" not in s["event"]

    # No consent → talk listed, speaker not named (nor placed).
    assert by_id[withheld["id"]]["speaker_name"] is None
    assert by_id[withheld["id"]]["speaker_institution"] is None
    # Seminars carry their venue and no conference.
    assert by_id[seminar["id"]]["event"] is None
    assert by_id[seminar["id"]]["venue"] == "UTK physics colloquium"

    # Withdrawing consent takes the name off the public page immediately.
    admin.patch(f"/api/v1/people/{listed['id']}", json={"public_listing_consent": False})
    assert {t["id"]: t for t in anon.get("/api/v1/talks/public").json()}[shown["id"]][
        "speaker_name"
    ] is None

    # The member-facing list still needs a session.
    assert anon.get("/api/v1/talks").status_code in (401, 403)


def test_public_people_list(admin, tmp_path_factory):
    """The public members export (issue #173) feeds muoncollider.us/people:
    no sign-in, only active members with public-listing consent, and only
    what the page shows — never email, status or the voting flag. The photo
    rides the same consent."""
    os.environ["PHOTOS_DIR"] = str(tmp_path_factory.mktemp("public-photos"))
    from io import BytesIO

    from PIL import Image

    from app.config import get_settings

    get_settings.cache_clear()

    inst = admin.post(
        "/api/v1/institutions", json={"name": "Public Export U", "short_name": "PubU"}
    ).json()

    anon = TestClient(app)
    # Snapshot the public stats before adding anyone; the DB is module-scoped,
    # so the assertions below work on deltas.
    stats_before = anon.get("/api/v1/people/public/stats").json()

    def make(given: str, family: str, consent: bool, status: str | None = "active") -> int:
        r = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": given,
                "family_name": family,
                "email": f"{given}.{family}@example.edu".lower(),
                "career_stage": "postdoc",
                "research_areas": "Accelerator Physics",
                "institution_id": inst["id"],
                "public_listing_consent": consent,
            },
        )
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        if status is not None:
            admin.post(f"/api/v1/people/{pid}/status", json={"status": status})
        return pid

    listed = make("Lena", "Listed", True)
    private = make("Priit", "Unlisted", False)
    pending = make("Penn", "Pendington", True, status=None)  # stays pending
    gone = make("Ingrid", "Inactive", True)
    admin.post(f"/api/v1/people/{gone}/status", json={"status": "inactive"})
    admin.patch(
        f"/api/v1/people/{listed}",
        json={"preferred_name": "Leni", "orcid": "0000-0002-9079-593X"},
    )

    buf = BytesIO()
    Image.new("RGB", (300, 300), "blue").save(buf, format="PNG")
    for pid in (listed, private):
        r = admin.post(
            f"/api/v1/people/{pid}/photo",
            files={"file": ("me.png", buf.getvalue(), "image/png")},
        )
        assert r.status_code == 201, r.text

    r = anon.get("/api/v1/people/public")
    assert r.status_code == 200, r.text
    rows = {p["id"]: p for p in r.json()}
    assert listed in rows
    assert not any(pid in rows for pid in (private, pending, gone))

    row = rows[listed]
    # Preferred name like the directory; institution for the page's grouping.
    assert row["name"] == "Leni Listed"
    assert row["career_stage"] == "postdoc"
    assert row["research_areas"] == "Accelerator Physics"
    assert row["institution"] == "Public Export U"
    assert row["institution_short"] == "PubU"
    assert row["orcid"] == "0000-0002-9079-593X"
    assert row["has_photo"] is True
    # The member's own position text rides along so the page can show it in
    # place of "Other" (issue #205).
    assert row["professional_title"] is None
    admin.patch(
        f"/api/v1/people/{listed}",
        json={"career_stage": "other", "professional_title": "Lab Emeritus"},
    )
    assert {p["id"]: p for p in anon.get("/api/v1/people/public").json()}[listed][
        "professional_title"
    ] == "Lab Emeritus"
    # Back to a listed stage: the free text goes with it.
    admin.patch(f"/api/v1/people/{listed}", json={"career_stage": "postdoc"})
    assert {p["id"]: p for p in anon.get("/api/v1/people/public").json()}[listed][
        "professional_title"
    ] is None
    # Nothing internal leaves the building.
    for key in ("email", "status", "is_voting", "notes", "usmcc_percent", "photo_file"):
        assert key not in row

    # The photo follows the consent: served for the listed member, a plain
    # 404 for everyone else (no consent, unknown id — indistinguishable).
    served = anon.get(f"/api/v1/people/public/{listed}/photo")
    assert served.status_code == 200
    assert Image.open(BytesIO(served.content)).format == "WEBP"
    assert anon.get(f"/api/v1/people/public/{private}/photo").status_code == 404
    assert anon.get("/api/v1/people/public/999999/photo").status_code == 404

    # The anonymous stats count ALL active members — opted-out included,
    # pending and inactive not: of the four added, listed + private are the
    # two new active ones (both postdocs with one research area).
    stats = anon.get("/api/v1/people/public/stats").json()
    assert stats["total"] == stats_before["total"] + 2
    assert (
        stats["by_career_stage"].get("postdoc", 0)
        == stats_before["by_career_stage"].get("postdoc", 0) + 2
    )
    assert (
        stats["by_research_area"].get("Accelerator Physics", 0)
        == stats_before["by_research_area"].get("Accelerator Physics", 0) + 2
    )

    # Withdrawing consent takes the member (and photo) off immediately.
    admin.patch(f"/api/v1/people/{listed}", json={"public_listing_consent": False})
    assert listed not in {p["id"] for p in anon.get("/api/v1/people/public").json()}
    assert anon.get(f"/api/v1/people/public/{listed}/photo").status_code == 404
    # ... but never out of the headcount.
    assert anon.get("/api/v1/people/public/stats").json()["total"] == stats["total"]

    # The member directory itself still needs a session.
    assert anon.get("/api/v1/people").status_code in (401, 403)


def test_website_rebuild_dispatch(admin, monkeypatch):
    """When WEBSITE_REPO + WEBSITE_DISPATCH_TOKEN are set, changes to what
    the public People page shows poke the website repository with a GitHub
    repository_dispatch so the page rebuilds right away; unset (the default),
    nothing is sent and the nightly schedule is the only trigger."""
    import httpx

    from app.config import get_settings

    calls: list[tuple[str, dict]] = []

    class FakeResponse:
        def raise_for_status(self):
            return None

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse()

    monkeypatch.setattr(httpx, "post", fake_post)

    pid = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Wanda",
            "family_name": "Webhook",
            "email": "wanda.webhook@example.edu",
        },
    ).json()["id"]

    # Default (unset): approving a member sends nothing.
    get_settings.cache_clear()
    assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
    assert calls == []

    monkeypatch.setenv("WEBSITE_REPO", "example-org/example-site")
    monkeypatch.setenv("WEBSITE_DISPATCH_TOKEN", "test-token")
    get_settings.cache_clear()
    try:
        r = admin.patch(f"/api/v1/people/{pid}", json={"public_listing_consent": True})
        assert r.status_code == 200, r.text
        assert len(calls) == 1
        url, kwargs = calls[0]
        assert url == "https://api.github.com/repos/example-org/example-site/dispatches"
        assert kwargs["json"] == {"event_type": "membership-updated"}
        assert kwargs["headers"]["Authorization"] == "Bearer test-token"

        # A dispatch failure is logged, never surfaced to the member.
        def failing_post(url, **kwargs):
            raise httpx.ConnectError("github unreachable")

        monkeypatch.setattr(httpx, "post", failing_post)
        r = admin.post(f"/api/v1/people/{pid}/status", json={"status": "inactive"})
        assert r.status_code == 200, r.text
    finally:
        monkeypatch.delenv("WEBSITE_REPO")
        monkeypatch.delenv("WEBSITE_DISPATCH_TOKEN")
        get_settings.cache_clear()


def test_public_leadership_feed(admin, tmp_path_factory):
    """The public leadership feed (issue #204) lists current positions with
    their printed title and holder (name, institution, photo flag) for the
    website's org chart: no sign-in, no email, ended and future positions
    left out, administrative contacts left out, and the photo flag following
    the holder's public-listing consent."""
    os.environ["PHOTOS_DIR"] = str(tmp_path_factory.mktemp("leadership-photos"))
    from io import BytesIO

    from PIL import Image

    from app.config import get_settings

    get_settings.cache_clear()

    inst = admin.post(
        "/api/v1/institutions", json={"name": "Org Chart U", "short_name": "OCU"}
    ).json()
    wg = admin.post(
        "/api/v1/working-groups", json={"name": "Org Chart WG", "slug": "org-chart-wg"}
    ).json()

    def make(given: str, family: str, consent: bool) -> int:
        r = admin.post(
            "/api/v1/people/register",
            json={
                "given_name": given,
                "family_name": family,
                "email": f"{given}.{family}@example.edu".lower(),
                "career_stage": "faculty",
                "institution_id": inst["id"],
                "public_listing_consent": consent,
            },
        )
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        assert admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"}).status_code == 200
        return pid

    chair = make("Cora", "Chairwoman", True)
    rep = make("Rex", "Representative", False)
    contact = make("Adam", "Contact", True)
    former = make("Fay", "Former", True)
    buf = BytesIO()
    Image.new("RGB", (700, 700), "green").save(buf, format="PNG")
    for pid in (chair, rep):
        assert admin.post(
            f"/api/v1/people/{pid}/photo", files={"file": ("me.png", buf.getvalue(), "image/png")}
        ).status_code == 201

    def position(**body) -> int:
        r = admin.post("/api/v1/collab-roles", json=body)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    chair_role = position(person_id=chair, role="chair", start_date="2025-01-01")
    position(person_id=chair, role="wg_coordinator", working_group_id=wg["id"], start_date="2025-01-01")
    rep_role = position(
        person_id=rep, role="representative", detail="Accelerator", start_date="2025-06-01"
    )
    position(
        person_id=contact, role="admin_contact", institution_id=inst["id"], start_date="2025-01-01"
    )
    position(person_id=former, role="vice_chair", start_date="2024-01-01", end_date="2024-12-31")
    position(person_id=former, role="secretary", start_date="2999-01-01")

    anon = TestClient(app)
    r = anon.get("/api/v1/people/public/leadership")
    assert r.status_code == 200, r.text
    rows = r.json()
    by_id = {row["id"]: row for row in rows}
    assert chair_role in by_id and rep_role in by_id
    assert not any(row["person"]["id"] in (contact, former) for row in rows)

    c = by_id[chair_role]
    assert c["role"] == "chair" and c["title"] == "Chair" and c["detail"] is None
    assert c["person"] == {
        "id": chair,
        "name": "Cora Chairwoman",
        "institution": "Org Chart U",
        "institution_short": "OCU",
        "has_photo": True,
    }
    assert c["start_date"] == "2025-01-01" and c["end_date"] is None
    assert c["working_group"] is None and c["institution"] is None
    rr = by_id[rep_role]
    assert rr["title"] == "Accelerator Representative" and rr["detail"] == "Accelerator"
    # No consent: named (the office is public record) but no photo.
    assert rr["person"]["has_photo"] is False
    assert anon.get(f"/api/v1/people/public/{rep}/photo").status_code == 404
    assert anon.get(f"/api/v1/people/public/{chair}/photo").status_code == 200
    coord = next(row for row in rows if row["role"] == "wg_coordinator" and row["person"]["id"] == chair)
    assert coord["title"] == "Working Group Coordinator"
    assert coord["working_group"] == "Org Chart WG" and coord["working_group_slug"] == "org-chart-wg"
    # Chair sorts first; nothing internal in the rows.
    ids = [row["id"] for row in rows]
    assert ids.index(chair_role) < ids.index(rep_role)
    for row in rows:
        assert "email" not in row["person"] and "person_id" not in row

    # Ending the term takes the position off the feed; an inactive holder too.
    admin.patch(f"/api/v1/collab-roles/{rep_role}", json={"end_date": "2025-12-31"})
    admin.post(f"/api/v1/people/{chair}/status", json={"status": "inactive"})
    ids = {row["id"] for row in anon.get("/api/v1/people/public/leadership").json()}
    assert rep_role not in ids and chair_role not in ids


def test_website_rebuild_dispatch_on_position_change(admin, monkeypatch):
    """Leadership positions feed the public org chart (issue #204), so
    adding, editing and removing one pokes the website like a profile edit."""
    import httpx

    from app.config import get_settings

    calls: list[str] = []

    class FakeResponse:
        def raise_for_status(self):
            return None

    monkeypatch.setattr(httpx, "post", lambda url, **kw: calls.append(url) or FakeResponse())
    pid = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Pat", "family_name": "Position", "email": "pat.position@example.edu"},
    ).json()["id"]
    monkeypatch.setenv("WEBSITE_REPO", "example-org/example-site")
    monkeypatch.setenv("WEBSITE_DISPATCH_TOKEN", "test-token")
    get_settings.cache_clear()
    try:
        r = admin.post(
            "/api/v1/collab-roles", json={"person_id": pid, "role": "secretary", "start_date": "2026-01-01"}
        )
        assert r.status_code == 201, r.text
        rid = r.json()["id"]
        # Ending the term takes it off the feed (poke); deleting the now
        # ended position changes nothing on the feed (no poke).
        assert admin.patch(f"/api/v1/collab-roles/{rid}", json={"end_date": "2026-06-30"}).status_code == 200
        assert admin.delete(f"/api/v1/collab-roles/{rid}").status_code == 204
        assert len(calls) == 2
        r = admin.post(
            "/api/v1/collab-roles", json={"person_id": pid, "role": "secretary", "start_date": "2026-01-01"}
        )
        assert admin.delete(f"/api/v1/collab-roles/{r.json()['id']}").status_code == 204
        assert len(calls) == 4
        # Positions the feed never shows rebuild nothing: an administrative
        # contact, and a term that ended long ago.
        inst = admin.post("/api/v1/institutions", json={"name": "Poke-free U"}).json()
        r = admin.post(
            "/api/v1/collab-roles",
            json={"person_id": pid, "role": "admin_contact", "institution_id": inst["id"],
                  "start_date": "2026-01-01"},
        )
        assert r.status_code == 201, r.text
        r = admin.post(
            "/api/v1/collab-roles",
            json={"person_id": pid, "role": "chair", "start_date": "2020-01-01",
                  "end_date": "2020-12-31"},
        )
        assert r.status_code == 201, r.text
        assert admin.delete(f"/api/v1/collab-roles/{r.json()['id']}").status_code == 204
        assert len(calls) == 4
    finally:
        monkeypatch.delenv("WEBSITE_REPO")
        monkeypatch.delenv("WEBSITE_DISPATCH_TOKEN")
        get_settings.cache_clear()


def test_name_whitespace_is_squashed(admin):
    """Double spaces inside a name ("Michael  Hedges", issue #205) are
    collapsed on registration and on edit so they never reach the public
    page."""
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "  Michael   J. ",
            "middle_name": "  ",
            "family_name": "Hedges  Jr",
            "preferred_name": "Mike   ",
            "email": "michael.hedges@example.edu",
        },
    )
    assert r.status_code == 201, r.text
    p = admin.get(f"/api/v1/people/{r.json()['id']}").json()
    assert (p["given_name"], p["family_name"], p["preferred_name"]) == (
        "Michael J.",
        "Hedges Jr",
        "Mike",
    )
    assert p["middle_name"] is None
    p = admin.patch(f"/api/v1/people/{p['id']}", json={"given_name": "Michael  ", "preferred_name": " "}).json()
    assert p["given_name"] == "Michael" and p["preferred_name"] is None


def test_public_photo_is_served_at_website_size(admin, tmp_path_factory):
    """The public endpoint serves a copy capped at 600px (what the website's
    cards render), cached beside the original and dropped with it; members
    signed in still get the full stored photo (issue #205)."""
    photos = tmp_path_factory.mktemp("sized-photos")
    os.environ["PHOTOS_DIR"] = str(photos)
    from io import BytesIO

    from PIL import Image

    from app.config import get_settings
    from app.services import photos as photo_service

    get_settings.cache_clear()
    pid = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Big", "family_name": "Picture", "email": "big.picture@example.edu",
              "public_listing_consent": True},
    ).json()["id"]
    admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})

    def upload(size: int, color: str):
        buf = BytesIO()
        Image.new("RGB", (size, size), color).save(buf, format="PNG")
        r = admin.post(
            f"/api/v1/people/{pid}/photo", files={"file": ("me.png", buf.getvalue(), "image/png")}
        )
        assert r.status_code == 201, r.text
        return r.json()["photo_file"]

    first = upload(1000, "blue")
    anon = TestClient(app)
    public = Image.open(BytesIO(anon.get(f"/api/v1/people/public/{pid}/photo").content))
    assert public.size == (600, 600) and public.format == "WEBP"
    full = Image.open(BytesIO(admin.get(f"/api/v1/people/{pid}/photo").content))
    assert full.size == (1000, 1000)
    variant = photos / photo_service.PUBLIC_SUBDIR / first
    assert variant.is_file()

    # Replacing the photo drops the old derivative; a small original is
    # served as it is, without a derivative.
    second = upload(400, "red")
    assert not variant.is_file() and not (photos / first).is_file()
    public = Image.open(BytesIO(anon.get(f"/api/v1/people/public/{pid}/photo").content))
    assert public.size == (400, 400)
    assert not (photos / photo_service.PUBLIC_SUBDIR / second).is_file()

    # Removing the photo removes both files.
    third = upload(900, "green")
    assert anon.get(f"/api/v1/people/public/{pid}/photo").status_code == 200
    assert (photos / photo_service.PUBLIC_SUBDIR / third).is_file()
    assert admin.delete(f"/api/v1/people/{pid}/photo").status_code == 204
    assert not (photos / third).is_file()
    assert not (photos / photo_service.PUBLIC_SUBDIR / third).is_file()
    assert anon.get(f"/api/v1/people/public/{pid}/photo").status_code == 404


def test_photo_upload_warns_when_small(admin, tmp_path_factory):
    """A photo under the sharpness threshold is stored but the upload answers
    with a warning so the member can pick a better one (issue #205)."""
    os.environ["PHOTOS_DIR"] = str(tmp_path_factory.mktemp("small-photos"))
    from io import BytesIO

    from PIL import Image

    from app.config import get_settings

    get_settings.cache_clear()
    pid = admin.post(
        "/api/v1/people/register",
        json={"given_name": "Tiny", "family_name": "Picture", "email": "tiny.picture@example.edu"},
    ).json()["id"]

    def upload(size: int):
        buf = BytesIO()
        Image.new("RGB", (size, size // 2), "red").save(buf, format="PNG")
        r = admin.post(
            f"/api/v1/people/{pid}/photo", files={"file": ("me.png", buf.getvalue(), "image/png")}
        )
        assert r.status_code == 201, r.text
        return r.json()

    small = upload(200)
    assert small["photo_file"] and "200px" in small["warning"]
    assert upload(800)["warning"] is None


def test_talk_and_event_links_must_be_http(admin):
    """Talk and conference links render as hrefs for every member, so the API
    stores only http(s) URLs (issue #188): a javascript: link would run when
    a colleague clicked it. Blank clears a link."""
    for bad in ("javascript:alert(1)", "ftp://files.example.org/x", "indico.example.org/e/1"):
        r = admin.post("/api/v1/events", json={"name": "Bad Link Conf", "url": bad})
        assert r.status_code == 422, (bad, r.text)
        for field in ("url", "slides_url", "recording_url"):
            r = admin.post("/api/v1/talks", json={"title": "Bad link talk", field: bad})
            assert r.status_code == 422, (field, bad, r.text)

    event = admin.post("/api/v1/events", json={"name": "Good Link Conf"}).json()
    talk = admin.post(
        "/api/v1/talks",
        json={"title": "Good link talk", "url": "https://indico.example.org/e/1", "event_id": event["id"]},
    ).json()
    assert talk["url"] == "https://indico.example.org/e/1"
    assert admin.patch(f"/api/v1/talks/{talk['id']}", json={"slides_url": "javascript:x"}).status_code == 422
    assert admin.patch(f"/api/v1/events/{event['id']}", json={"url": "data:text/html,x"}).status_code == 422
    # Surrounding whitespace is trimmed; blank clears.
    r = admin.patch(f"/api/v1/talks/{talk['id']}", json={"slides_url": "  https://x.example.org/s.pdf "})
    assert r.status_code == 200 and r.json()["slides_url"] == "https://x.example.org/s.pdf"
    r = admin.patch(f"/api/v1/talks/{talk['id']}", json={"slides_url": "   "})
    assert r.status_code == 200 and r.json()["slides_url"] is None
    r = admin.patch(f"/api/v1/events/{event['id']}", json={"url": "HTTP://CONF.example.org"})
    assert r.status_code == 200 and r.json()["url"] == "HTTP://CONF.example.org"
    assert admin.delete(f"/api/v1/talks/{talk['id']}").status_code == 204
    assert admin.delete(f"/api/v1/events/{event['id']}").status_code == 204


def test_alert_history(admin):
    """Issue #215: every alert leaves a trace — when it appeared, when it went
    and who did what — and a duplicate registration, which creates nothing
    the panel could query, is an alert of its own until marked handled."""
    r = admin.post(
        "/api/v1/people/register",
        json={
            "given_name": "Hilda",
            "family_name": "History",
            "preferred_name": "Hil",
            "email": "hilda.history@example.edu",
            "career_stage": "faculty",
            "institution_name": "Ledger University",
            "institution_is_us": True,
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    # Loading the panel opens ledger rows for what it shows.
    alerts = admin.get("/api/v1/alerts").json()
    pending = {p["person_id"]: p for p in alerts["pending_registrations"]}
    inst_id = next(
        i["institution_id"] for i in alerts["unreviewed_institutions"]
        if i["name"] == "Ledger University"
    )
    assert pending[pid]["institution_id"] == inst_id
    before = {h["id"] for h in admin.get("/api/v1/alerts/history").json()}

    # Approving closes the pending alert on the spot, attributed to the admin.
    r = admin.post(f"/api/v1/people/{pid}/status", json={"status": "active"})
    assert r.status_code == 200, r.text
    history = [h for h in admin.get("/api/v1/alerts/history").json() if h["id"] not in before]
    approved = [h for h in history if h["category"] == "pending_registration"]
    assert len(approved) == 1
    assert approved[0]["person_id"] == pid
    assert approved[0]["resolution"] == "registration approved"
    assert approved[0]["resolved_by"] == "testadmin"
    assert "Hil History" in approved[0]["summary"]
    assert approved[0]["opened_at"] <= approved[0]["resolved_at"]

    # Activating the institution makes the review alert vanish; the next
    # panel load attributes that to the activation.
    r = admin.patch(f"/api/v1/institutions/{inst_id}", json={"is_active": True})
    assert r.status_code == 200, r.text
    assert "Ledger University" not in [
        i["name"] for i in admin.get("/api/v1/alerts").json()["unreviewed_institutions"]
    ]
    history = [h for h in admin.get("/api/v1/alerts/history").json() if h["id"] not in before]
    reviewed = [h for h in history if h["category"] == "unreviewed_institution"]
    assert len(reviewed) == 1
    assert reviewed[0]["institution_id"] == inst_id
    assert reviewed[0]["resolution"] == "institution activated"
    assert reviewed[0]["resolved_by"] == "testadmin"
    # Newest first.
    assert history[0]["category"] == "unreviewed_institution"

    # A public registration with the member's email creates nothing but an
    # alert the office closes by hand once they have followed up.
    r = TestClient(app).post(
        "/api/v1/people/register",
        json={
            "given_name": "Hilda",
            "family_name": "Again",
            "email": "hilda.history@example.edu",
            "career_stage": "faculty",
            "institution_name": "Ledger University",
            "institution_is_us": True,
        },
    )
    assert r.status_code == 201, r.text
    assert "id" not in r.json()
    alerts = admin.get("/api/v1/alerts").json()
    dup = [d for d in alerts["duplicate_registrations"] if d["person_id"] == pid]
    assert len(dup) == 1
    assert "Hilda Again <hilda.history@example.edu>" in dup[0]["summary"]
    assert "Hil History" in dup[0]["summary"]
    assert alerts["total"] >= 1
    # A resubmission while it is open does not pile up.
    TestClient(app).post(
        "/api/v1/people/register",
        json={
            "given_name": "Hilda",
            "family_name": "Again",
            "email": "hilda.history@example.edu",
            "career_stage": "faculty",
            "institution_name": "Ledger University",
            "institution_is_us": True,
        },
    )
    alerts = admin.get("/api/v1/alerts").json()
    assert len([d for d in alerts["duplicate_registrations"] if d["person_id"] == pid]) == 1
    alert_id = dup[0]["alert_id"]
    # Live categories cannot be closed by hand; the ledger-only one can.
    r = admin.post(f"/api/v1/alerts/{alert_id}/resolve", json={"note": "same person, told them"})
    assert r.status_code == 204, r.text
    assert admin.post(f"/api/v1/alerts/{alert_id}/resolve", json={}).status_code == 404
    assert pid not in [
        d["person_id"] for d in admin.get("/api/v1/alerts").json()["duplicate_registrations"]
    ]
    history = admin.get("/api/v1/alerts/history").json()
    assert history[0]["category"] == "duplicate_registration"
    assert history[0]["resolution"] == "marked handled: same person, told them"
    assert history[0]["resolved_by"] == "testadmin"

    # Scope: a member has no history; the office sees it without the
    # admin-only categories.
    member, _ = _linked_member(admin, given="No", family="History", email="no.history@example.edu")
    assert member.get("/api/v1/alerts/history").status_code == 403
    r = admin.post(
        "/api/v1/auth/users",
        json={"username": "history.officer", "password": "office-pw-123", "role": "office"},
    )
    assert r.status_code == 201, r.text
    officer = TestClient(app)
    assert officer.post(
        "/api/v1/auth/login", json={"username": "history.officer", "password": "office-pw-123"}
    ).status_code == 200
    office_history = officer.get("/api/v1/alerts/history").json()
    assert {h["category"] for h in office_history} <= {
        "pending_registration", "duplicate_registration", "unreviewed_institution",
        "institution_missing_admin_contact", "admin_contact_away",
        "active_without_affiliation", "ineligible_voting_member",
        "open_author_period_not_active", "affiliation_change_to_review",
    }
    assert any(h["id"] == history[0]["id"] for h in office_history)
