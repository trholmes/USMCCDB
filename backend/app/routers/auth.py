import hmac
import secrets
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import LoginEvent, MemberStatus, Person, User, UserRole
from app.models.auth import ROLE_RANK
from app.ratelimit import enforce, login_limiter, registration_limiter
from app.schemas.auth import (
    LoginRequest,
    MeOut,
    OrcidClaimAck,
    OrcidClaimRequest,
    OrcidRegistrationOut,
    PasswordChange,
    UserCreate,
    UserOut,
    UserUpdate,
)
from app.schemas.site import LoginEventOut
from app.security import (
    check_login_password,
    clear_orcid_registration_cookie,
    clear_session_cookie,
    cookie_secure,
    actor_id,
    actor_of,
    create_access_token,
    get_current_user,
    get_signed_in_user,
    hash_password,
    make_orcid_claim_token,
    membership_block_reason,
    read_orcid_claim_token,
    read_orcid_registration,
    require_admin,
    session_expiry,
    set_orcid_registration_cookie,
    set_session_cookie,
    view_as_block_reason,
)
from app.services import alert_log, notifications
from app.services import orcid as orcid_svc

router = APIRouter(prefix="/auth", tags=["auth"])

STATE_MAX_AGE = 600  # seconds
# Ties the signed OAuth state to the browser that started the sign-in; the
# callback rejects any state minted for a different session (login CSRF).
STATE_COOKIE = "usmccdb_oauth_state"


def _state_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt="orcid-state")


def _client_ip(request: Request) -> str | None:
    """Best-effort client address for the login audit — the reverse proxy
    sets X-Real-IP; direct connections fall back to the socket peer."""
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else None)
    return ip[:64] if ip else None


def _log_login(
    db: Session,
    request: Request,
    *,
    method: str,
    success: bool,
    user: User | None = None,
    username: str | None = None,
) -> None:
    """Append to the sign-in audit (admin panel login history). The caller
    commits — on failures we commit here since the request ends in a raise."""
    db.add(
        LoginEvent(
            user_id=user.id if user else None,
            method=method,
            success=success,
            username_attempted=None if success else (username or None),
            ip=_client_ip(request),
        )
    )


def _redirect_uri(request: Request) -> str:
    return f"{_api_base(request)}/api/v1/auth/orcid/callback"


@router.post("/login")
def login(
    body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)
) -> UserOut:
    enforce(login_limiter(), request)
    user = db.execute(
        select(User).where(User.username == body.username)
    ).scalar_one_or_none()
    # One generic answer for unknown username, wrong password, and disabled
    # account alike — the response must not confirm that an account exists
    # (issue #62). check_login_password burns a bcrypt verification even for
    # unknown usernames so timing gives the same nothing away.
    if not check_login_password(user, body.password) or not user.is_active:
        _log_login(db, request, method="local", success=False, user=user, username=body.username)
        db.commit()
        raise HTTPException(401, "Invalid username or password")
    reason = membership_block_reason(db, user)
    if reason:
        raise HTTPException(403, reason)
    user.last_login_at = datetime.now(UTC)
    _log_login(db, request, method="local", success=True, user=user)
    db.commit()
    set_session_cookie(response, request, create_access_token(user))
    return UserOut.model_validate(user)


@router.post("/logout")
def logout(response: Response) -> dict:
    clear_session_cookie(response)
    return {"detail": "Signed out"}


def _me(db: Session, user: User) -> MeOut:
    settings = get_settings()
    person = db.get(Person, user.person_id) if user.person_id else None
    # Every role at or below the account's own: the frontend gates on
    # membership ("office" in permissions), so a leadership account also
    # carries "speakers_committee" and "member".
    permissions = [r.value for r in UserRole if ROLE_RANK[r] <= ROLE_RANK[user.role]]
    actor = actor_of(user)
    return MeOut(
        user=UserOut.model_validate(user),
        person_id=user.person_id,
        display_name=person.display_name if person else user.username,
        permissions=permissions,
        actor=UserOut.model_validate(actor) if actor is not user else None,
        orcid_enabled=settings.orcid_enabled,
        email_enabled=settings.email_enabled,
        contact_email=settings.contact_email,
    )


@router.get("/me")
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> MeOut:
    return _me(db, user)


# --- View as (admin) ----------------------------------------------------------


@router.post("/view-as/stop")
def stop_view_as(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    actor: User = Depends(get_signed_in_user),
) -> MeOut:
    """Back to the signed-in account's own view. Harmless when not viewing
    as anyone: the session is simply reissued without the claim."""
    set_session_cookie(
        response, request, create_access_token(actor, exp=session_expiry(request))
    )
    actor.view_as_actor = None
    return _me(db, actor)


@router.post("/view-as/{user_id}")
def start_view_as(
    user_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    actor: User = Depends(get_signed_in_user),
) -> MeOut:
    """Let an admin see the site — and act — exactly as another account
    holder: the session acts with that account's role, person and
    contextual permissions (the admin's own rights are set aside until
    they stop). Everything done meanwhile is still recorded against the
    admin (`actor_of`): membership events, talks added, nominations, author
    lists, the email log and the mails themselves name the admin, never the
    viewed person. The start is logged in the sign-in history.

    Deactivated accounts and accounts the membership gate turns away cannot
    be viewed as (there is nothing to see). Switching straight from one
    viewed account to another is fine: the signed-in admin is what counts."""
    if actor.role != UserRole.admin:
        raise HTTPException(403, "Only admins can view the site as another account")
    target = db.get(User, user_id)
    if target is None:
        raise HTTPException(404, "User not found")
    reason = view_as_block_reason(db, actor, target)
    if reason:
        raise HTTPException(400, reason)
    db.add(
        LoginEvent(
            user_id=actor.id,
            method="view_as",
            success=True,
            username_attempted=(target.username or target.orcid or f"#{target.id}")[:80],
            ip=_client_ip(request),
        )
    )
    db.commit()
    # Keep the signed-in session's expiry: viewing as someone must not
    # extend it.
    set_session_cookie(
        response,
        request,
        create_access_token(actor, view_as=target, exp=session_expiry(request)),
    )
    target.view_as_actor = actor
    return _me(db, target)


@router.post("/me/password")
def change_my_password(
    body: PasswordChange,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Self-service password change for local accounts (issue #98)."""
    if actor_of(user) is not user:
        raise HTTPException(403, "Stop viewing as this account before changing a password")
    if not user.username or not user.password_hash:
        raise HTTPException(400, "This account signs in with ORCID and has no password")
    if not check_login_password(user, body.current_password):
        raise HTTPException(403, "Current password is incorrect")
    user.password_hash = hash_password(body.new_password)
    db.commit()
    return {"detail": "Password changed"}


@router.get("/config")
def auth_config() -> dict:
    """Unauthenticated: what login methods are available."""
    settings = get_settings()
    return {
        "orcid_enabled": settings.orcid_enabled,
        "email_enabled": settings.email_enabled,
        "contact_email": settings.contact_email,
    }


# --- Local account management (admin) ---------------------------------------


def _check_person_free(db: Session, person_id: int, except_user_id: int | None = None) -> None:
    """409 when the person is already linked to another login (users.person_id
    is unique — without this the commit dies with an IntegrityError 500)."""
    stmt = select(User).where(User.person_id == person_id)
    if except_user_id is not None:
        stmt = stmt.where(User.id != except_user_id)
    if db.execute(stmt).scalar_one_or_none() is not None:
        raise HTTPException(
            409,
            "That person is already linked to another account — merge the "
            "accounts or unlink the person there first",
        )


def _is_unapproved(person: Person | None) -> bool:
    return person is not None and person.status in (MemberStatus.pending, MemberStatus.rejected)


def _drop_unapproved_person(db: Session, person: Person) -> None:
    """Delete an unapproved (pending/rejected) registration — typically the
    duplicate an ORCID newcomer registers when the directory record they
    belong to carries a different iD. Approved members carry history that
    must not vanish with a click. Flushed so the record's unique values
    (email, ORCID iD) are free for whatever the caller does next."""
    if not _is_unapproved(person):
        raise HTTPException(
            409, "Only an unapproved (pending or rejected) registration can be removed"
        )
    db.delete(person)  # FKs cascade / SET NULL, incl. users.person_id
    db.flush()


def _carry_orcid(db: Session, user: User, person: Person) -> None:
    """A login's ORCID iD was proven by an OAuth round trip, so the person it
    is linked to carries that iD: linking corrects a mistyped or stale iD
    on the directory record (an import typo, issue #97 follow-up). Refused
    when a *different* record already holds the iD — that is two people
    claiming one iD, for the office to sort out first."""
    if not user.orcid or person.orcid == user.orcid:
        return
    holder = db.execute(
        select(Person).where(Person.orcid == user.orcid, Person.id != person.id)
    ).scalar_one_or_none()
    if holder is not None:
        raise HTTPException(
            409,
            f"The login's ORCID iD {user.orcid} is on another directory record "
            f"({holder.display_name}) — remove it there first",
        )
    person.orcid = user.orcid


def _link_person(db: Session, user: User, person: Person, *, replace_person: bool) -> None:
    """Point a login at a person record. With replace_person, the login's
    current person (an unapproved duplicate) is deleted first so its ORCID
    iD and email are free to move over."""
    if user.person_id == person.id:
        return
    _check_person_free(db, person.id, except_user_id=user.id)
    if replace_person and user.person_id is not None:
        current = db.get(Person, user.person_id)
        if current is not None:
            _drop_unapproved_person(db, current)
    user.person_id = person.id
    _carry_orcid(db, user, person)


@router.get("/users", dependencies=[Depends(require_admin)])
def list_users(db: Session = Depends(get_db)) -> list[UserOut]:
    users = db.execute(select(User).order_by(User.id)).scalars().all()
    return [UserOut.model_validate(u) for u in users]


@router.post("/users", dependencies=[Depends(require_admin)], status_code=201)
def create_user(body: UserCreate, db: Session = Depends(get_db)) -> UserOut:
    exists = db.execute(select(User).where(User.username == body.username)).scalar_one_or_none()
    if exists:
        raise HTTPException(409, "Username already taken")
    if body.person_id is not None:
        if db.get(Person, body.person_id) is None:
            raise HTTPException(404, "person_id not found")
        _check_person_free(db, body.person_id)
    user = User(
        username=body.username,
        password_hash=hash_password(body.password),
        role=body.role,
        person_id=body.person_id,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return UserOut.model_validate(user)


@router.patch("/users/{user_id}")
def update_user(
    user_id: int,
    body: UserUpdate,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
) -> UserOut:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    actions = []
    if body.role is not None:
        if user.id == actor_id(actor) and body.role != UserRole.admin:
            raise HTTPException(400, "You cannot demote your own account")
        user.role = body.role
        actions.append(f"role set to {body.role.value}")
    if body.is_active is not None:
        if user.id == actor_id(actor) and not body.is_active:
            raise HTTPException(400, "You cannot deactivate your own account")
        user.is_active = body.is_active
        actions.append("account activated" if body.is_active else "account deactivated")
    if body.password is not None:
        user.password_hash = hash_password(body.password)
    # For person_id an explicit null means "unlink" — model_fields_set tells
    # it apart from the field simply being omitted. A member-role login left
    # without a person gets no access (membership_block_reason), so unlinking
    # never opens the approval gate.
    if "person_id" in body.model_fields_set:
        if body.person_id is None:
            user.person_id = None
            actions.append("person unlinked")
        else:
            person = db.get(Person, body.person_id)
            if person is None:
                raise HTTPException(404, "person_id not found")
            previous = user.person_id
            _link_person(db, user, person, replace_person=body.replace_person)
            actions.append(f"linked to {person.display_name}")
            if body.replace_person and previous is not None:
                alert_log.touch(db, actor, "duplicate record removed", person_id=previous)
    if actions:
        alert_log.touch(db, actor, "; ".join(actions), user_id=user_id, person_id=user.person_id)
    db.commit()
    db.refresh(user)
    return UserOut.model_validate(user)


@router.post("/users/{keep_id}/merge/{other_id}")
def merge_users(
    keep_id: int,
    other_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
) -> UserOut:
    """Merge two accounts belonging to the same human — typically a local
    username account and an ORCID account (issue #97). The kept account
    absorbs the other's credentials (username/password, ORCID iD), person
    link, and the more privileged role; the other account is deleted.

    When the two logins point at different people and exactly one of them
    is an unapproved registration, that record is the duplicate an ORCID
    newcomer registered (the directory record carried a mistyped iD, or its
    login could not take the link): it is deleted and the approved person
    kept, whose record then takes the login's authenticated ORCID iD."""
    if keep_id == other_id:
        raise HTTPException(400, "Pick two different accounts")
    if other_id == actor_id(actor):
        raise HTTPException(400, "You cannot merge away the account you are signed in with")
    keep = db.get(User, keep_id)
    other = db.get(User, other_id)
    if keep is None or other is None:
        raise HTTPException(404, "User not found")
    if keep.username and other.username:
        raise HTTPException(409, "Both accounts have usernames — these are two local accounts")
    if keep.orcid and other.orcid:
        raise HTTPException(409, "Both accounts have ORCID iDs — these are two ORCID accounts")
    person_id = keep.person_id or other.person_id
    duplicate: Person | None = None
    if keep.person_id and other.person_id and keep.person_id != other.person_id:
        keep_person = db.get(Person, keep.person_id)
        other_person = db.get(Person, other.person_id)
        if _is_unapproved(other_person) and not _is_unapproved(keep_person):
            duplicate, person_id = other_person, keep.person_id
        elif _is_unapproved(keep_person) and not _is_unapproved(other_person):
            duplicate, person_id = keep_person, other.person_id
        else:
            raise HTTPException(
                409,
                "Accounts are linked to different people, neither an unapproved "
                "registration — fix the person links first",
            )
    username = keep.username or other.username
    password_hash = keep.password_hash or other.password_hash
    orcid = keep.orcid or other.orcid
    role = keep.role if ROLE_RANK[keep.role] >= ROLE_RANK[other.role] else other.role
    db.delete(other)
    if duplicate is not None:
        db.delete(duplicate)  # frees its ORCID iD for the kept person
    db.flush()  # release the unique username/orcid/person_id before reassigning
    keep.username = username
    keep.password_hash = password_hash
    keep.orcid = orcid
    keep.person_id = person_id
    keep.role = role
    if person_id is not None:
        _carry_orcid(db, keep, db.get(Person, person_id))
    kept_login = keep.username or keep.orcid or f"#{keep.id}"
    alert_log.touch(db, actor, f"account merged into {kept_login}", user_id=other_id,
                    person_id=duplicate.id if duplicate is not None else None)
    db.commit()
    db.refresh(keep)
    return UserOut.model_validate(keep)


@router.delete("/users/{user_id}/person")
def remove_user_person(
    user_id: int,
    db: Session = Depends(get_db),
    _actor: User = Depends(require_admin),
) -> UserOut:
    """Delete the unapproved person record linked to a login, keeping the
    login. For someone who registered after an ORCID sign-in but needs only
    an office/admin account, not a membership —
    or whose registration duplicates a directory record the login should be
    linked to instead (PATCH person_id with replace_person does both at once).

    Only pending/rejected records can go this way: approved members carry
    history that must not vanish with a click. A member-role login left
    without a person gets no access (membership_block_reason) until it is
    linked to an approved member."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    if user.person_id is None:
        raise HTTPException(400, "This account has no linked person")
    person = db.get(Person, user.person_id)
    if person is not None:
        alert_log.touch(db, _actor, "unapproved record removed", person_id=person.id)
        _drop_unapproved_person(db, person)
    user.person_id = None
    db.commit()
    db.refresh(user)
    return UserOut.model_validate(user)


@router.post("/users/{user_id}/reset-password")
def reset_password(
    user_id: int,
    db: Session = Depends(get_db),
    _actor: User = Depends(require_admin),
) -> dict:
    """Admin resets a local account's password to a one-time temporary value,
    shown once in the response — for locked-out users (there is no email
    self-reset for local accounts)."""
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    if not user.username:
        raise HTTPException(400, "This account signs in with ORCID and has no password")
    temporary = secrets.token_urlsafe(9)  # 12 chars, > the 8-char minimum
    user.password_hash = hash_password(temporary)
    db.commit()
    return {"temporary_password": temporary}


@router.delete("/users/{user_id}", status_code=204)
def delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(require_admin),
) -> None:
    """Delete a login. The linked person record and everything referencing
    the account (talks added, nominations, history) stay — those foreign
    keys are all SET NULL."""
    if user_id == actor_id(actor):
        raise HTTPException(400, "You cannot delete the account you are signed in with")
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found")
    alert_log.touch(db, actor, "account deleted", user_id=user_id)
    db.delete(user)
    db.commit()


@router.get("/login-events", dependencies=[Depends(require_admin)])
def list_login_events(
    db: Session = Depends(get_db), limit: int = 100
) -> list[LoginEventOut]:
    """Most recent sign-in attempts (successes and failures), newest first."""
    limit = max(1, min(limit, 500))
    rows = db.execute(
        select(LoginEvent, User)
        .outerjoin(User, User.id == LoginEvent.user_id)
        .order_by(LoginEvent.id.desc())
        .limit(limit)
    ).all()
    out = []
    for event, user in rows:
        item = LoginEventOut.model_validate(event)
        item.login = (user.username or user.orcid) if user else None
        out.append(item)
    return out


# --- ORCID OAuth --------------------------------------------------------------


@router.get("/orcid/login")
def orcid_login(request: Request) -> RedirectResponse:
    settings = get_settings()
    if not settings.orcid_enabled:
        raise HTTPException(404, "ORCID sign-in is not configured")
    nonce = secrets.token_urlsafe(32)
    state = _state_serializer().dumps({"nonce": nonce})
    response = RedirectResponse(orcid_svc.authorize_url(_redirect_uri(request), state))
    response.set_cookie(
        STATE_COOKIE,
        nonce,
        max_age=STATE_MAX_AGE,
        httponly=True,
        secure=cookie_secure(request),
        samesite="lax",
        path="/",
    )
    return response


@router.get("/orcid/callback")
async def orcid_callback(
    request: Request,
    background: BackgroundTasks,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    settings = get_settings()
    if not settings.orcid_enabled:
        raise HTTPException(404, "ORCID sign-in is not configured")

    def bounce(dest: str) -> RedirectResponse:
        # The state cookie is single-use — drop it whichever way this ends.
        r = RedirectResponse(dest)
        r.delete_cookie(STATE_COOKIE, path="/")
        return r

    if error or not code or not state:
        return bounce("/login?error=orcid_denied")
    try:
        payload = _state_serializer().loads(state, max_age=STATE_MAX_AGE)
    except BadSignature:
        return bounce("/login?error=orcid_state")
    # The state must have been minted for THIS browser: its nonce has to
    # match the cookie set when the sign-in started. Otherwise an attacker
    # could hand their own callback URL to a victim and silently sign the
    # victim into the attacker's account (login CSRF, issue #62).
    nonce = payload.get("nonce") or ""
    cookie_nonce = request.cookies.get(STATE_COOKIE) or ""
    if not nonce or not hmac.compare_digest(nonce, cookie_nonce):
        return bounce("/login?error=orcid_state")

    token = await orcid_svc.exchange_code(code, _redirect_uri(request))
    orcid_id: str = token["orcid"]
    name: str = token.get("name") or ""

    # 1. Existing login with this ORCID iD.
    user = db.execute(select(User).where(User.orcid == orcid_id)).scalar_one_or_none()

    if user is None:
        # 2. Directory member with this ORCID iD: link automatically. If the
        # person already signs in with a local account, attach the ORCID to
        # that account instead of creating a parallel login — the OAuth
        # round trip just proved ownership of the id (issue #97).
        person = db.execute(
            select(Person).where(Person.orcid == orcid_id)
        ).scalar_one_or_none()
        if person is not None:
            existing = db.execute(
                select(User).where(User.person_id == person.id)
            ).scalar_one_or_none()
            if existing is None:
                user = User(orcid=orcid_id, person_id=person.id, role=UserRole.member)
                db.add(user)
                db.commit()
                db.refresh(user)
            elif existing.orcid is None and existing.role == UserRole.member:
                existing.orcid = orcid_id
                user = existing
                db.commit()
            else:
                # The person's account already carries a *different* ORCID iD
                # (ambiguous records), or it holds a role above member — a
                # directory match alone must not hand out a privileged
                # session (a mistyped iD on such a record would otherwise
                # sign a stranger into it). Park the sign-in as a login
                # without a person and tell the office instead of guessing.
                _park_conflicting_signin(db, background, person, orcid_id, name)
                return bounce("/login?error=orcid_conflict")

    if user is None:
        # 3. Unknown ORCID: nothing is created yet. The authenticated iD
        # rides in a short-lived signed cookie to the registration form,
        # which creates the person + login together on submit — so closing
        # the form leaves no half-filled record behind.
        response = bounce("/register?welcome=orcid")
        set_orcid_registration_cookie(response, request, orcid=orcid_id, name=name)
        return response

    if not user.is_active:
        return bounce("/login?error=account_disabled")

    # Unapproved memberships get no session (everything else is gated by
    # membership_block_reason in get_current_user).
    person = db.get(Person, user.person_id) if user.person_id else None
    if user.role == UserRole.member:
        if person is None:
            return bounce("/login?error=account_unlinked")
        if person.status == MemberStatus.pending:
            return bounce("/login?error=membership_pending")
        if person.status == MemberStatus.rejected:
            return bounce("/login?error=membership_rejected")

    user.last_login_at = datetime.now(UTC)
    _log_login(db, request, method="orcid", success=True, user=user)
    db.commit()

    response = bounce("/")
    set_session_cookie(response, request, create_access_token(user))
    return response


def _park_conflicting_signin(
    db: Session, background: BackgroundTasks, existing: Person, orcid_id: str, name: str
) -> None:
    """An authenticated ORCID iD matched a directory record it must not be
    linked to automatically. Keep a member login carrying the iD but no
    person — it gets no access (membership_block_reason) and shows up under
    "sign-ins not linked" — so the office can link or merge it from Admin →
    Accounts, and tell them. A repeat sign-in reuses the parked login."""
    parked = db.execute(select(User).where(User.orcid == orcid_id)).scalar_one_or_none()
    if parked is None:
        parked = User(orcid=orcid_id, person_id=None, role=UserRole.member)
        db.add(parked)
        db.commit()
        db.refresh(parked)
        notifications.queue(
            background, notifications.orcid_link_conflict(db, existing, orcid_id, name)
        )


def _split_orcid_name(name: str) -> tuple[str, str]:
    """ORCID's profile name is "Given Family" — a best-effort split for
    prefilling the form (the registrant corrects it)."""
    if not name:
        return "", ""
    parts = name.rsplit(" ", 1)
    return (parts[0], parts[1]) if len(parts) == 2 else ("", name)


def _directory_name_match(db: Session, name: str) -> bool:
    """True when exactly one directory record with no ORCID iD carries this
    name — a hint to an ORCID newcomer that they may already be a member. A
    hint only: the record is linked solely through the emailed verification
    (never from a name match), and rejected registrations don't count."""
    given, family = _split_orcid_name(name)
    if not given or not family:
        return False
    stmt = select(func.count(Person.id)).where(
        Person.orcid.is_(None),
        Person.status != MemberStatus.rejected,
        func.lower(Person.family_name) == family.lower(),
        or_(
            func.lower(Person.given_name) == given.lower(),
            func.lower(Person.preferred_name) == given.lower(),
        ),
    )
    return db.execute(stmt).scalar_one() == 1


@router.get("/orcid/registration")
def orcid_registration(request: Request, db: Session = Depends(get_db)) -> OrcidRegistrationOut:
    """What the registration form shows an ORCID newcomer: the authenticated
    iD, the profile name to prefill, and whether the directory holds an
    unlinked record with that name. 404 once the hand-off cookie is gone."""
    pending = read_orcid_registration(request)
    if pending is None:
        raise HTTPException(404, "No ORCID sign-in is waiting to be registered")
    given, family = _split_orcid_name(pending["name"])
    return OrcidRegistrationOut(
        orcid=pending["orcid"],
        name=pending["name"],
        given_name=given,
        family_name=family,
        name_match=_directory_name_match(db, pending["name"]),
    )


@router.post("/orcid/claim")
def orcid_claim(
    body: OrcidClaimRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> OrcidClaimAck:
    """"I'm already a member": link the ORCID iD just authenticated to the
    directory record carrying this email. Nothing is linked here — a
    verification link goes to that address, and following it (orcid_claim_verify)
    proves both the iD and the address. The answer never says whether the
    address matched a record (issue #62: the public endpoints must not let
    anyone probe who is a member); a record whose login already carries a
    different iD goes to the office instead."""
    enforce(registration_limiter(), request)
    pending = read_orcid_registration(request)
    if pending is None:
        raise HTTPException(403, "Sign in with ORCID first")
    orcid_id, name = pending["orcid"], pending["name"]
    email = body.email.lower()
    person = db.execute(
        select(Person).where(func.lower(Person.email) == email)
    ).scalar_one_or_none()
    if person is not None:
        login = db.execute(select(User).where(User.person_id == person.id)).scalar_one_or_none()
        if (person.orcid is not None and person.orcid != orcid_id) or (
            login is not None and login.orcid is not None and login.orcid != orcid_id
        ):
            _park_conflicting_signin(db, background, person, orcid_id, name)
        else:
            token = make_orcid_claim_token(orcid=orcid_id, person_id=person.id)
            link = f"{_api_base(request)}/api/v1/auth/orcid/claim/verify?token={token}"
            notifications.queue(
                background, notifications.orcid_claim_verification(person, orcid_id, link)
            )
    return OrcidClaimAck()


@router.get("/orcid/claim/verify")
def orcid_claim_verify(
    request: Request, token: str, db: Session = Depends(get_db)
) -> RedirectResponse:
    """The emailed verification link: link the ORCID iD to the record and
    sign the member in (an unapproved record is linked but, as always, gets
    no session until approved). May be opened in any browser — the token
    alone carries the claim."""

    def bounce(dest: str) -> RedirectResponse:
        r = RedirectResponse(dest)
        clear_orcid_registration_cookie(r)
        return r

    claim = read_orcid_claim_token(token)
    if claim is None:
        return bounce("/login?error=orcid_claim_expired")
    orcid_id = claim["orcid"]
    person = db.get(Person, claim["person_id"])
    if person is None:
        return bounce("/login?error=orcid_claim_expired")

    # Re-check what the claim endpoint checked — the records may have moved
    # on since the mail went out.
    other = db.execute(
        select(Person).where(Person.orcid == orcid_id, Person.id != person.id)
    ).scalar_one_or_none()
    if other is not None or (person.orcid is not None and person.orcid != orcid_id):
        return bounce("/login?error=orcid_conflict")
    user = db.execute(select(User).where(User.person_id == person.id)).scalar_one_or_none()
    by_orcid = db.execute(select(User).where(User.orcid == orcid_id)).scalar_one_or_none()
    if user is None:
        if by_orcid is not None and by_orcid.person_id is None:
            # A parked conflict login for this iD: it becomes the record's.
            user = by_orcid
            user.person_id = person.id
        elif by_orcid is not None:
            return bounce("/login?error=orcid_conflict")
        else:
            user = User(orcid=orcid_id, person_id=person.id, role=UserRole.member)
            db.add(user)
    elif user.orcid is None:
        if by_orcid is not None:
            return bounce("/login?error=orcid_conflict")
        user.orcid = orcid_id
    elif user.orcid != orcid_id:
        return bounce("/login?error=orcid_conflict")
    person.orcid = orcid_id
    db.commit()
    db.refresh(user)

    if not user.is_active:
        return bounce("/login?error=account_disabled")
    if user.role == UserRole.member:
        if person.status == MemberStatus.pending:
            return bounce("/login?error=membership_pending")
        if person.status == MemberStatus.rejected:
            return bounce("/login?error=membership_rejected")

    user.last_login_at = datetime.now(UTC)
    _log_login(db, request, method="orcid", success=True, user=user)
    db.commit()
    response = bounce("/")
    set_session_cookie(response, request, create_access_token(user))
    return response


def _api_base(request: Request) -> str:
    settings = get_settings()
    if settings.site_url:
        return settings.site_url.rstrip("/")
    return str(request.base_url).rstrip("/")
