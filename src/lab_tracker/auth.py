"""Authentication and authorization helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from threading import RLock
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from lab_tracker.config import (
    DEFAULT_AUTH_SESSION_MAX_AGE_HOURS,
    MAX_AUTH_SESSION_MAX_AGE_HOURS,
)
from lab_tracker.db_models import (
    DeviceEnrollmentModel,
    DeviceTokenModel,
    InvitationModel,
    PersonalAccessTokenModel,
    UserModel,
)
from lab_tracker.db_types import ensure_uuid
from lab_tracker.errors import (
    AuthError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from lab_tracker.patching import NOT_PROVIDED, PatchValue, is_provided

LOCAL_AUTH_USER_ID = ensure_uuid("00000000-0000-4000-8000-000000000001")
LOCAL_AUTH_USERNAME = "local-tester"
LOCAL_AUTH_PASSWORD_HASH = "local-auth-disabled"
MIN_PASSWORD_LENGTH = 6
MIN_INVITED_PASSWORD_LENGTH = 12


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Role(str, Enum):
    ADMIN = "admin"
    EDITOR = "editor"
    VIEWER = "viewer"


class PrincipalType(str, Enum):
    USER = "user"
    DEVICE = "device"
    SERVICE = "service"
    SYSTEM = "system"


@dataclass(frozen=True)
class AuthContext:
    user_id: UUID
    role: Role
    principal_type: PrincipalType = PrincipalType.USER
    device_token_id: UUID | None = None
    # Human label of the presenting credential: the paired-device label or the
    # personal-access-token label. None for browser sessions and the
    # local/system principal.
    principal_label: str | None = None
    # Registered scope of the presenting personal access token (a PAT_SCOPES
    # value). None for every other principal type.
    service_scope: str | None = None

    @property
    def is_device(self) -> bool:
        return self.principal_type == PrincipalType.DEVICE

    @property
    def is_service(self) -> bool:
        return self.principal_type == PrincipalType.SERVICE

    @property
    def is_system(self) -> bool:
        return self.principal_type == PrincipalType.SYSTEM

    @property
    def is_stage_evidence_scoped(self) -> bool:
        """Whether a stage_evidence-scoped service token presents this request.

        The middleware policy admits such a token only to reads and the staged
        capture routes; the body-level rules (staged note status only, bundle
        previews only) are enforced in the routes through this flag.
        """
        return self.is_service and self.service_scope == PAT_SCOPE_STAGE_EVIDENCE

    @property
    def is_graph_curate_scoped(self) -> bool:
        """Whether a graph_curate-scoped service token presents this request.

        Such a token stages evidence like a stage_evidence token and may also
        accept and commit graph drafts, but only in a project whose owner has
        delegated curation and only for the operations that delegation admits
        (``services.graph_draft_delegation``). Every accept it makes is
        recorded as ``auto_accepted``.
        """
        return self.is_service and self.service_scope == PAT_SCOPE_GRAPH_CURATE

    @property
    def is_staged_capture_scoped(self) -> bool:
        """Whether this service token's *direct* writes are limited to staged capture.

        True for the stage_evidence and graph_curate scopes: neither may create
        a committed note or commit an evidence bundle directly. A graph_curate
        token's only path to a committed record is the delegated review gate.
        """
        return self.is_stage_evidence_scoped or self.is_graph_curate_scoped

    @property
    def is_interactive(self) -> bool:
        """Whether a person is directly operating this request.

        The graph-draft accept and commit gates require an interactive
        principal, so that only a person -- not a delegated token or an
        unattended automation -- turns an AI proposal into a committed graph
        edge. A browser session (``USER``) and a paired phone (``DEVICE``)
        count; a long-lived service token (``SERVICE``, which a script may
        drive unattended) and the automation principal (``SYSTEM``) do not.
        Allow-list rather than deny-list so a future principal type is
        fail-closed (excluded) until it is deliberately admitted here.
        """
        return self.principal_type in {
            PrincipalType.USER,
            PrincipalType.DEVICE,
        }


@dataclass
class User:
    user_id: UUID
    username: str
    password_hash: str
    role: Role
    created_at: datetime = field(default_factory=utc_now)
    session_epoch: int = 0


class PasswordHasher:
    algorithm = "pbkdf2_sha256"
    iterations = 120_000
    salt_bytes = 16

    @classmethod
    def hash_password(cls, password: str) -> str:
        if not password or not password.strip():
            raise ValidationError("Password must not be empty.")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValidationError(
                f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
            )
        salt = os.urandom(cls.salt_bytes)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, cls.iterations)
        return f"{cls.algorithm}${cls.iterations}${salt.hex()}${digest.hex()}"

    @classmethod
    def verify_password(cls, password: str, encoded: str) -> bool:
        try:
            algorithm, iterations, salt_hex, digest_hex = encoded.split("$")
        except ValueError:
            return False
        if algorithm != cls.algorithm:
            return False
        try:
            iterations_int = int(iterations)
        except ValueError:
            return False
        try:
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(digest_hex)
        except ValueError:
            return False
        computed = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations_int,
        )
        return hmac.compare_digest(computed, expected)


def _validate_invited_password(password: str, password_confirmation: str) -> None:
    if password != password_confirmation:
        raise ValidationError("Password confirmation does not match.")
    if len(password) < MIN_INVITED_PASSWORD_LENGTH:
        raise ValidationError(
            "Invited-account passwords must be at least "
            f"{MIN_INVITED_PASSWORD_LENGTH} characters long."
        )


# Well-formed hash with an all-zero digest that no real password derives;
# see AuthService.authenticate.
_UNKNOWN_USER_PASSWORD_HASH = (
    f"{PasswordHasher.algorithm}${PasswordHasher.iterations}$"
    f"{'00' * PasswordHasher.salt_bytes}${'00' * hashlib.sha256().digest_size}"
)


class AuthService:
    """Authentication user store with optional SQLAlchemy persistence."""

    def __init__(self, session_factory: sessionmaker[Session] | None = None) -> None:
        self._session_factory = session_factory
        self._users_by_username: dict[str, User] = {}
        self._memory_lock = RLock()

    def register_user(self, username: str, password: str, role: Role) -> User:
        normalized = self._normalize_username(username)
        password_hash = PasswordHasher.hash_password(password)
        if self._session_factory is None:
            with self._memory_lock:
                if normalized in self._users_by_username:
                    raise ConflictError("Username already exists.")
                user = User(
                    user_id=uuid4(),
                    username=normalized,
                    password_hash=password_hash,
                    role=role,
                )
                self._users_by_username[normalized] = user
                return user

        with self._session_factory() as session:
            existing = session.scalar(select(UserModel).where(UserModel.username == normalized))
            if existing is not None:
                raise ConflictError("Username already exists.")
            user_row = UserModel(
                user_id=str(uuid4()),
                username=normalized,
                password_hash=password_hash,
                role=role.value,
                created_at=utc_now(),
            )
            session.add(user_row)
            session.commit()
            return _user_from_model(user_row)

    def register_invited_user(
        self,
        *,
        invitation_token_service: InvitationTokenService,
        invite_token: str,
        username: str,
        password: str,
        password_confirmation: str,
    ) -> User:
        """Atomically create one user and consume the invitation authorizing it."""

        _ensure_non_empty(invite_token, "invite_token")
        if not invite_token.startswith(INVITATION_TOKEN_PREFIX):
            raise AuthError("Unrecognized invitation token.")
        normalized = invitation_token_service.normalize_email(username)
        _validate_invited_password(password, password_confirmation)
        token_hash = _hash_token(invite_token)

        if self._session_factory is None:
            if invitation_token_service._session_factory is not None:
                raise ValidationError("Authentication services must share one persistence mode.")
            with invitation_token_service._memory_lock:
                preflight_row = invitation_token_service._memory_invitations_by_hash.get(token_hash)
                if preflight_row is None:
                    raise AuthError("Invitation token is invalid.")
                preflight_invitation = _invitation_from_model(preflight_row)
                invitation_token_service._ensure_invitation_pending(preflight_invitation)
                preflight_email = invitation_token_service.normalize_email(
                    preflight_invitation.email
                )
                if normalized != preflight_email:
                    raise AuthError("Invitation token does not match this email address.")
            password_hash = PasswordHasher.hash_password(password)
            with invitation_token_service._memory_lock, self._memory_lock:
                row = invitation_token_service._memory_invitations_by_hash.get(token_hash)
                if row is None:
                    raise AuthError("Invitation token is invalid.")
                invitation = _invitation_from_model(row)
                invitation_token_service._ensure_invitation_pending(invitation)
                invited_email = invitation_token_service.normalize_email(invitation.email)
                if normalized != invited_email:
                    raise AuthError("Invitation token does not match this email address.")
                if invited_email in self._users_by_username:
                    # The invitation is still pending (checked above); the
                    # email already belongs to an account.
                    raise ConflictError("Username already exists.")
                user = User(
                    user_id=uuid4(),
                    username=invited_email,
                    password_hash=password_hash,
                    role=invitation.role,
                )
                self._users_by_username[invited_email] = user
                row.consumed_at = utc_now()
                row.consumed_by_user_id = user.user_id
                return user

        if invitation_token_service._session_factory is not self._session_factory:
            raise ValidationError(
                "Authentication services must share one database session factory."
            )

        with self._session_factory() as lookup_session:
            invitation_row = lookup_session.scalar(
                select(InvitationModel).where(InvitationModel.token_hash == token_hash)
            )
            if invitation_row is None:
                raise AuthError("Invitation token is invalid.")
            invitation = _invitation_from_model(invitation_row)
        invitation_token_service._ensure_invitation_pending(invitation)
        invited_email = invitation_token_service.normalize_email(invitation.email)
        if normalized != invited_email:
            raise AuthError("Invitation token does not match this email address.")

        password_hash = PasswordHasher.hash_password(password)
        accepted_at = utc_now()
        user_id = uuid4()
        try:
            with self._session_factory() as session, session.begin():
                user_row = UserModel(
                    user_id=str(user_id),
                    username=invited_email,
                    password_hash=password_hash,
                    role=invitation.role.value,
                    created_at=accepted_at,
                )
                session.add(user_row)
                session.flush()
                claimed = invitation_token_service._claim_persistent_invitation(
                    session,
                    invitation_id=invitation.invitation_id,
                    token_hash=token_hash,
                    consumed_by_user_id=user_id,
                    consumed_at=accepted_at,
                )
                if not claimed:
                    raise AuthError("Invitation is no longer available.")
                user = _user_from_model(user_row)
        except IntegrityError as exc:
            # The insert collided on users.username. If this invitation was
            # consumed meanwhile, a concurrent acceptance of it won; otherwise
            # the invited email already belongs to an account.
            current = invitation_token_service._invitation_for_token(invite_token)
            if current.consumed_at is not None:
                raise ConflictError("Invitation has already been used.") from exc
            raise ConflictError("Username already exists.") from exc
        return user

    def authenticate(self, username: str, password: str) -> User:
        normalized = self._normalize_username(username)
        user = self.get_user(normalized)
        if user is None:
            # Spend the same key-derivation work as a real check so the
            # response time does not reveal whether the username exists.
            PasswordHasher.verify_password(password, _UNKNOWN_USER_PASSWORD_HASH)
            raise AuthError("Invalid credentials.")
        if not PasswordHasher.verify_password(password, user.password_hash):
            raise AuthError("Invalid credentials.")
        return user

    def get_user(self, username: str) -> User | None:
        normalized = self._normalize_username(username)
        if self._session_factory is None:
            return self._users_by_username.get(normalized)
        with self._session_factory() as session:
            row = session.scalar(select(UserModel).where(UserModel.username == normalized))
            if row is None:
                return None
            return _user_from_model(row)

    def get_user_by_id(self, user_id: UUID) -> User | None:
        if self._session_factory is None:
            for user in self._users_by_username.values():
                if user.user_id == user_id:
                    return user
            return None
        with self._session_factory() as session:
            row = session.get(UserModel, str(user_id))
            if row is None:
                return None
            return _user_from_model(row)

    def list_users(self) -> list[User]:
        if self._session_factory is None:
            return sorted(self._users_by_username.values(), key=lambda user: user.username)
        with self._session_factory() as session:
            rows = list(session.scalars(select(UserModel).order_by(UserModel.username)))
            return [_user_from_model(row) for row in rows]

    def update_user(
        self,
        user_id: UUID,
        *,
        role: PatchValue[Role | None] = NOT_PROVIDED,
        password: PatchValue[str | None] = NOT_PROVIDED,
    ) -> User:
        if not is_provided(role) and not is_provided(password):
            raise ValidationError("A role or password update is required.")
        if role is None:
            raise ValidationError("role must not be null.")
        if password is None:
            raise ValidationError("password must not be null.")

        password_hash = PasswordHasher.hash_password(password) if is_provided(password) else None
        if self._session_factory is None:
            with self._memory_lock:
                user = self.get_user_by_id(user_id)
                if user is None:
                    raise NotFoundError("User does not exist.")
                if is_provided(role):
                    self._ensure_not_demoting_last_admin(user, role, self.list_users())
                    if user.role != role:
                        user.role = role
                        user.session_epoch += 1
                if password_hash is not None:
                    user.password_hash = password_hash
                    user.session_epoch += 1
                return user

        with self._session_factory() as session:
            if is_provided(role):
                # Lock the target and admins in a consistent order before checking
                # the last-admin rule. SQLite needs a writer reservation instead.
                if session.get_bind().dialect.name == "sqlite":
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                target_id = ensure_uuid(user_id)
                accounts = (
                    select(UserModel)
                    .where((UserModel.role == Role.ADMIN.value) | (UserModel.user_id == target_id))
                    .order_by(UserModel.user_id)
                    .with_for_update()
                )
                rows = list(session.scalars(accounts))
                row = next((item for item in rows if item.user_id == target_id), None)
            else:
                row = session.get(UserModel, str(user_id))
            if row is None:
                raise NotFoundError("User does not exist.")
            changed = False
            if is_provided(role):
                self._ensure_not_demoting_last_admin(
                    _user_from_model(row), role, (_user_from_model(item) for item in rows)
                )
                if row.role != role.value:
                    row.role = role.value
                    changed = True
            if password_hash is not None:
                row.password_hash = password_hash
                changed = True
            if not changed:
                return _user_from_model(row)
            # A role or password change ends every existing session.
            row.session_epoch = UserModel.session_epoch + 1
            session.commit()
            session.refresh(row)
            return _user_from_model(row)

    def revoke_sessions(self, user_id: UUID) -> User:
        """Invalidate every session JWT issued to ``user_id`` so far."""

        if self._session_factory is None:
            with self._memory_lock:
                user = self.get_user_by_id(user_id)
                if user is None:
                    raise NotFoundError("User does not exist.")
                user.session_epoch += 1
                return user
        with self._session_factory() as session:
            row = session.get(UserModel, str(user_id))
            if row is None:
                raise NotFoundError("User does not exist.")
            row.session_epoch = UserModel.session_epoch + 1
            session.commit()
            session.refresh(row)
            return _user_from_model(row)

    def has_users(self) -> bool:
        if self._session_factory is None:
            return bool(self._users_by_username)
        with self._session_factory() as session:
            return session.scalar(select(UserModel.user_id).limit(1)) is not None

    @staticmethod
    def _normalize_username(username: str) -> str:
        if not username or not username.strip():
            raise ValidationError("Username must not be empty.")
        return username.strip().lower()

    @staticmethod
    def _ensure_not_demoting_last_admin(
        user: User,
        next_role: Role,
        users: Iterable[User],
    ) -> None:
        if user.role != Role.ADMIN or next_role == Role.ADMIN:
            return
        admin_count = sum(1 for item in users if item.role == Role.ADMIN)
        if admin_count <= 1:
            raise ValidationError("At least one admin account is required.")


def ensure_local_auth_user(session_factory: sessionmaker[Session]) -> User:
    """Persist the synthetic local-auth user for DB-backed features.

    Auth-disabled local mode still needs a user row for foreign-keyed surfaces
    such as paired device tokens. The placeholder password hash is intentionally
    not a valid PasswordHasher value, so this account cannot log in if auth is
    later enabled against the same local database.
    """

    with session_factory() as session:
        row = session.get(UserModel, str(LOCAL_AUTH_USER_ID))
        if row is None:
            row = UserModel(
                user_id=str(LOCAL_AUTH_USER_ID),
                username=LOCAL_AUTH_USERNAME,
                password_hash=LOCAL_AUTH_PASSWORD_HASH,
                role=Role.ADMIN.value,
                created_at=utc_now(),
            )
            session.add(row)
        else:
            row.username = LOCAL_AUTH_USERNAME
            row.password_hash = LOCAL_AUTH_PASSWORD_HASH
            row.role = Role.ADMIN.value
        session.commit()
        return _user_from_model(row)


@dataclass(frozen=True)
class AccessToken:
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class TokenClaims:
    user_id: UUID
    role: Role
    expires_at: datetime
    issued_at: datetime
    session_epoch: int
    auth_time: datetime


@dataclass(frozen=True)
class InvitationClaims:
    invitation_id: UUID
    email: str
    role: Role
    expires_at: datetime
    issued_at: datetime


@dataclass(frozen=True)
class Invitation:
    invitation_id: UUID
    email: str
    role: Role
    expires_at: datetime
    created_at: datetime
    consumed_at: datetime | None = None
    consumed_by_user_id: UUID | None = None
    revoked_at: datetime | None = None

    @property
    def status(self) -> str:
        if self.revoked_at is not None:
            return "revoked"
        if self.consumed_at is not None:
            return "consumed"
        if self.expires_at <= utc_now():
            return "expired"
        return "pending"


@dataclass(frozen=True)
class IssuedInvitation:
    invitation: Invitation
    token: str


class TokenService:
    """HMAC-signed JWT-style session token issuer and verifier.

    Every token carries the user's ``session_epoch`` (``sv``), checked against
    the live user by :func:`resolve_session_user`, and the time of the original
    sign-in (``auth_time``). Refreshing carries ``auth_time`` forward, and no
    token outlives ``auth_time + max_session_age_hours``, so refresh cannot
    extend a session indefinitely.
    """

    def __init__(
        self,
        secret_key: str,
        *,
        ttl_minutes: int = 60,
        max_session_age_hours: int = DEFAULT_AUTH_SESSION_MAX_AGE_HOURS,
    ) -> None:
        if not secret_key or not secret_key.strip():
            raise ValidationError("auth_secret_key must not be empty.")
        if ttl_minutes < 1:
            raise ValidationError("auth_token_ttl_minutes must be at least 1.")
        if not 1 <= max_session_age_hours <= MAX_AUTH_SESSION_MAX_AGE_HOURS:
            raise ValidationError(
                "max_session_age_hours must be between 1 and "
                f"{MAX_AUTH_SESSION_MAX_AGE_HOURS}."
            )
        if max_session_age_hours * 60 < ttl_minutes:
            raise ValidationError(
                "max_session_age_hours must be no shorter than auth_token_ttl_minutes."
            )
        self._secret = secret_key.encode("utf-8")
        self._ttl_minutes = ttl_minutes
        self._max_session_age = timedelta(hours=max_session_age_hours)

    def issue_access_token(
        self,
        user: User,
        *,
        auth_time: datetime | None = None,
    ) -> AccessToken:
        """Issue a session token; pass the verified ``auth_time`` to refresh."""

        issued_at = utc_now()
        # JWT times are whole seconds; truncate so refreshes round-trip exactly.
        session_started_at = datetime.fromtimestamp(
            int((issued_at if auth_time is None else auth_time).timestamp()),
            tz=timezone.utc,
        )
        session_ends_at = session_started_at + self._max_session_age
        if session_ends_at <= issued_at:
            raise AuthError(_SESSION_LIFETIME_EXCEEDED)
        expires_at = min(issued_at + timedelta(minutes=self._ttl_minutes), session_ends_at)
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "sub": str(user.user_id),
            "role": user.role.value,
            "iat": int(issued_at.timestamp()),
            "exp": int(expires_at.timestamp()),
            "auth_time": int(session_started_at.timestamp()),
            "sv": user.session_epoch,
        }
        header_segment = _b64url_encode_json(header)
        payload_segment = _b64url_encode_json(payload)
        signature = self._sign(f"{header_segment}.{payload_segment}".encode())
        token = f"{header_segment}.{payload_segment}.{_b64url_encode(signature)}"
        return AccessToken(token=token, expires_at=expires_at)

    def verify_access_token(self, token: str) -> TokenClaims:
        _ensure_non_empty(token, "token")
        parts = token.split(".")
        if len(parts) != 3:
            raise AuthError("Invalid token.")
        header_segment, payload_segment, signature_segment = parts
        signing_input = f"{header_segment}.{payload_segment}".encode()
        expected_signature = self._sign(signing_input)
        provided_signature = _b64url_decode(signature_segment)
        if not hmac.compare_digest(expected_signature, provided_signature):
            raise AuthError("Invalid token.")
        payload = _b64url_decode_json(payload_segment)
        try:
            user_id = ensure_uuid(str(payload["sub"]))
            role = Role(str(payload["role"]))
            issued_at = datetime.fromtimestamp(int(payload["iat"]), tz=timezone.utc)
            expires_at = datetime.fromtimestamp(int(payload["exp"]), tz=timezone.utc)
            auth_time = datetime.fromtimestamp(int(payload["auth_time"]), tz=timezone.utc)
            session_epoch = payload["sv"]
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise AuthError("Invalid token.") from exc
        if type(session_epoch) is not int or auth_time > issued_at:
            raise AuthError("Invalid token.")
        now = utc_now()
        if expires_at <= now:
            raise AuthError("Token has expired.")
        if auth_time + self._max_session_age <= now:
            raise AuthError(_SESSION_LIFETIME_EXCEEDED)
        return TokenClaims(
            user_id=user_id,
            role=role,
            expires_at=expires_at,
            issued_at=issued_at,
            session_epoch=session_epoch,
            auth_time=auth_time,
        )

    def _sign(self, data: bytes) -> bytes:
        return hmac.new(self._secret, data, hashlib.sha256).digest()


_SESSION_LIFETIME_EXCEEDED = "Session has reached its maximum lifetime. Sign in again."


def resolve_session_user(
    token: str,
    *,
    token_service: TokenService,
    auth_service: AuthService,
) -> tuple[TokenClaims, User]:
    """Verify a session JWT against the live user it names.

    Rejects tokens for users that no longer exist and tokens minted before the
    user's current ``session_epoch`` (password or role change, or an explicit
    sign-out-everywhere).
    """

    claims = token_service.verify_access_token(token)
    user = auth_service.get_user_by_id(claims.user_id)
    if user is None:
        raise AuthError("Invalid token.")
    if claims.session_epoch != user.session_epoch:
        raise AuthError("Session has been revoked.")
    return claims, user


class InvitationTokenService:
    """Persistent single-use invitation issuer and verifier."""

    def __init__(
        self,
        *,
        ttl_hours: int = 168,
        session_factory: sessionmaker[Session] | None = None,
    ) -> None:
        if ttl_hours < 1:
            raise ValidationError("auth_invite_ttl_hours must be at least 1.")
        self._ttl_hours = ttl_hours
        self._session_factory = session_factory
        self._memory_invitations_by_hash: dict[str, InvitationModel] = {}
        self._memory_lock = RLock()

    def issue_invitation(self, *, email: str, role: Role) -> IssuedInvitation:
        issued_at = utc_now()
        expires_at = issued_at + timedelta(hours=self._ttl_hours)
        token = _generate_secret(INVITATION_TOKEN_PREFIX)
        token_hash = _hash_token(token)
        invitation_id = uuid4()
        row = InvitationModel(
            invitation_id=str(invitation_id),
            email=self.normalize_email(email),
            role=role.value,
            token_hash=token_hash,
            expires_at=expires_at,
            created_at=issued_at,
        )
        if self._session_factory is None:
            with self._memory_lock:
                self._memory_invitations_by_hash[token_hash] = row
            return IssuedInvitation(invitation=_invitation_from_model(row), token=token)

        with self._session_factory() as session:
            session.add(row)
            session.commit()
            session.refresh(row)
            return IssuedInvitation(invitation=_invitation_from_model(row), token=token)

    def verify_invitation_token(self, token: str) -> InvitationClaims:
        _ensure_non_empty(token, "invite_token")
        invitation = self._invitation_for_token(token)
        self._ensure_invitation_pending(invitation)
        return InvitationClaims(
            invitation_id=invitation.invitation_id,
            email=invitation.email,
            role=invitation.role,
            expires_at=invitation.expires_at,
            issued_at=invitation.created_at,
        )

    @staticmethod
    def _claim_persistent_invitation(
        session: Session,
        *,
        invitation_id: UUID,
        token_hash: str,
        consumed_by_user_id: UUID,
        consumed_at: datetime,
    ) -> bool:
        result = cast(
            CursorResult[Any],
            session.execute(
                update(InvitationModel)
                .where(
                    InvitationModel.invitation_id == str(invitation_id),
                    InvitationModel.token_hash == token_hash,
                    InvitationModel.consumed_at.is_(None),
                    InvitationModel.revoked_at.is_(None),
                    InvitationModel.expires_at > consumed_at,
                )
                .values(
                    consumed_at=consumed_at,
                    consumed_by_user_id=str(consumed_by_user_id),
                )
            )
        )
        return result.rowcount == 1

    def list_invitations(self) -> list[Invitation]:
        if self._session_factory is None:
            with self._memory_lock:
                return sorted(
                    (
                        _invitation_from_model(row)
                        for row in self._memory_invitations_by_hash.values()
                    ),
                    key=lambda invitation: invitation.created_at,
                    reverse=True,
                )
        with self._session_factory() as session:
            rows = list(
                session.scalars(
                    select(InvitationModel).order_by(InvitationModel.created_at.desc())
                )
            )
            return [_invitation_from_model(row) for row in rows]

    def revoke_invitation(self, invitation_id: UUID) -> Invitation:
        if self._session_factory is None:
            with self._memory_lock:
                for row in self._memory_invitations_by_hash.values():
                    if str(row.invitation_id) == str(invitation_id):
                        if row.consumed_at is not None:
                            raise ValidationError("Consumed invitations cannot be revoked.")
                        if row.revoked_at is None:
                            row.revoked_at = utc_now()
                        return _invitation_from_model(row)
                raise NotFoundError("Invitation does not exist.")

        with self._session_factory() as session:
            revoked_at = utc_now()
            result = cast(
                CursorResult[Any],
                session.execute(
                    update(InvitationModel)
                    .where(
                        InvitationModel.invitation_id == str(invitation_id),
                        InvitationModel.consumed_at.is_(None),
                        InvitationModel.revoked_at.is_(None),
                    )
                    .values(revoked_at=revoked_at)
                )
            )
            if result.rowcount == 1:
                session.commit()
            else:
                session.rollback()
            persistent_row = session.get(InvitationModel, str(invitation_id))
            if persistent_row is None:
                raise NotFoundError("Invitation does not exist.")
            if persistent_row.consumed_at is not None:
                raise ValidationError("Consumed invitations cannot be revoked.")
            return _invitation_from_model(persistent_row)

    def _invitation_for_token(self, token: str) -> Invitation:
        if not token.startswith(INVITATION_TOKEN_PREFIX):
            raise AuthError("Unrecognized invitation token.")
        token_hash = _hash_token(token)
        if self._session_factory is None:
            with self._memory_lock:
                row = self._memory_invitations_by_hash.get(token_hash)
                if row is None:
                    raise AuthError("Invitation token is invalid.")
                return _invitation_from_model(row)

        with self._session_factory() as session:
            row = session.scalar(
                select(InvitationModel).where(InvitationModel.token_hash == token_hash)
            )
            if row is None:
                raise AuthError("Invitation token is invalid.")
            return _invitation_from_model(row)

    @staticmethod
    def _ensure_invitation_pending(invitation: Invitation) -> None:
        if invitation.revoked_at is not None:
            raise AuthError("Invitation has been revoked.")
        if invitation.consumed_at is not None:
            raise AuthError("Invitation has already been used.")
        if invitation.expires_at <= utc_now():
            raise AuthError("Invitation token has expired.")

    @staticmethod
    def normalize_email(email: str) -> str:
        normalized = (email or "").strip().lower()
        if not normalized or "@" not in normalized or normalized.startswith("@"):
            raise ValidationError("Invite email must be a valid email address.")
        local_part, _, domain = normalized.partition("@")
        if not local_part or "." not in domain or domain.endswith("."):
            raise ValidationError("Invite email must be a valid email address.")
        return normalized


DEVICE_TOKEN_PREFIX = "ldev_"
ENROLLMENT_OFFER_PREFIX = "lpair_"
INVITATION_TOKEN_PREFIX = "linv_"
LPAT_TOKEN_PREFIX = "lpat_"
# Personal-access-token scopes. "all" preserves the role-based service policy;
# "batch_run_due" narrows a token to POST /batches/run-due only (nothing else,
# not even reads), so a leaked scheduler token cannot read other data or make
# arbitrary writes. It can still trigger the (human-gated) drafting run that
# endpoint performs — that is the token's sole purpose. "stage_evidence" is
# the least-privilege writable scope for capture hooks and coding agents: every
# read, staged-note capture and patching, draft requests, transcription, and
# evidence-bundle previews — never a committed record, and never /auth.
# "graph_curate" is stage_evidence plus the delegated review gate: run-now
# batches, accepting graph-draft operations, and committing drafts. The
# middleware admits those routes; the service layer still refuses them unless
# the project owner has delegated curation for the operations involved.
PAT_SCOPE_ALL = "all"
PAT_SCOPE_BATCH_RUN_DUE = "batch_run_due"
PAT_SCOPE_STAGE_EVIDENCE = "stage_evidence"
PAT_SCOPE_GRAPH_CURATE = "graph_curate"
PAT_SCOPES = frozenset(
    {
        PAT_SCOPE_ALL,
        PAT_SCOPE_BATCH_RUN_DUE,
        PAT_SCOPE_STAGE_EVIDENCE,
        PAT_SCOPE_GRAPH_CURATE,
    }
)
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Capture routes a stage_evidence token may POST to. The routes additionally
# require a staged note status and, for bundles, dry_run=true.
STAGE_EVIDENCE_CAPTURE_POSTS = frozenset(
    {
        "/notes",
        "/notes/upload-file",
        "/notes/quick-capture",
        "/notes/voice-capture",
        "/evidence-bundles",
    }
)
# POST routes that are semantically reads: they select and return bounded
# context without persisting anything, so read-only service tokens may call them.
SERVICE_SEMANTIC_READ_POSTS = frozenset(
    {"/external-artifacts/resolve", "/assistant/decision-context"}
)
# Per-note actions (POST /notes/{id}/<action>) a stage_evidence token may take:
# requesting drafts lands proposals in the human review queue, and transcribing
# only enriches a capture.
STAGE_EVIDENCE_NOTE_ACTIONS = frozenset({"graph-drafts", "analysis-graph-drafts", "transcript"})
# The delegated review gate a graph_curate token may additionally reach: one
# batch trigger and the three draft-review writes. Submit, review, and revise
# stay a person's actions.
GRAPH_CURATE_POSTS = frozenset({"/batches/run-now"})
GRAPH_CURATE_DRAFT_ACTIONS = frozenset({"accept-all", "commit"})
# Admin-only scheduler triggers: the due daily-review batches and the due
# server capture pollers (docs/server-capture-channels.md).
SCHEDULER_RUN_DUE_POSTS = frozenset({"/batches/run-due", "/integrations/run-due"})
DEVICE_LAST_USED_UPDATE_INTERVAL = timedelta(minutes=5)
PERSONAL_ACCESS_TOKEN_LAST_USED_UPDATE_INTERVAL = timedelta(minutes=5)
PERSONAL_ACCESS_TOKEN_MAX_TTL = timedelta(days=90)
_ROLE_RANK = {
    Role.VIEWER: 0,
    Role.EDITOR: 1,
    Role.ADMIN: 2,
}


def device_principal_can_access(method: str, path: str) -> bool:
    """Coarse-grained policy for paired-device principals.

    Devices can read everything (the data is the user's own anyway) but
    can only write to capture endpoints. /auth/* is off-limits in both
    directions so a stolen device cannot enumerate other devices, refresh
    arbitrary sessions, or escalate.
    """
    method = method.upper()
    # Device principals may introspect their own session (/auth/me) so the
    # phone PWA can confirm pairing succeeded without a parallel endpoint;
    # all other /auth/* surfaces stay off-limits.
    if path == "/auth/me":
        return method in {"GET", "HEAD", "OPTIONS"}
    if path.startswith("/auth"):
        return False
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    if method != "POST":
        return False
    if path in {"/notes", "/notes/upload-file", "/notes/quick-capture", "/notes/voice-capture"}:
        return True
    segments = [segment for segment in path.split("/") if segment]
    return len(segments) == 3 and segments[0] == "notes" and segments[2] == "transcript"


def _note_action_path(path: str) -> str | None:
    """Return ``<action>`` when ``path`` is exactly ``/notes/<id>/<action>``."""
    segments = path.split("/")
    if len(segments) != 4 or segments[0] != "" or segments[1] != "notes":
        return None
    note_id, action = segments[2], segments[3]
    if not note_id or not action:
        return None
    return action


def _is_note_patch_path(path: str) -> bool:
    """Whether ``path`` is exactly ``/notes/<id>``."""
    segments = path.split("/")
    return len(segments) == 3 and segments[0] == "" and segments[1] == "notes" and bool(segments[2])


def _graph_draft_action_path(path: str) -> str | None:
    """Return ``<action>`` when ``path`` is exactly ``/graph-drafts/<id>/<action>``."""
    segments = path.split("/")
    if len(segments) != 4 or segments[0] != "" or segments[1] != "graph-drafts":
        return None
    change_set_id, action = segments[2], segments[3]
    if not change_set_id or not action:
        return None
    return action


def _is_graph_draft_operation_path(path: str) -> bool:
    """Whether ``path`` is exactly ``/graph-drafts/<id>/operations/<operation_id>``."""
    segments = path.split("/")
    return (
        len(segments) == 5
        and segments[0] == ""
        and segments[1] == "graph-drafts"
        and bool(segments[2])
        and segments[3] == "operations"
        and bool(segments[4])
    )


def stage_evidence_principal_can_access(
    method: str,
    path: str,
    *,
    read_only: bool,
    role: Role,
) -> bool:
    """Path/method allow-list for stage_evidence-scoped lpat_ principals.

    Reads and the semantic-read POSTs are always allowed. Writes require a
    write-enabled token with a contributing role and are limited to staged
    capture: the capture POSTs, per-note draft/transcript actions, and note
    patches. The middleware sees only method and path, so the body-level
    rules — a note status other than ``staged`` and an evidence bundle with
    ``dry_run=false`` are refused — live in the routes
    (``routes.shared.ensure_scope_allows_note_status`` and
    ``ensure_scope_allows_evidence_bundle``). /auth stays off-limits.
    """
    method = method.upper()
    if path.startswith("/auth"):
        return False
    if method in _READ_METHODS:
        return True
    if method == "POST" and path in SERVICE_SEMANTIC_READ_POSTS:
        return True
    if read_only or role not in {Role.ADMIN, Role.EDITOR}:
        return False
    if method == "POST":
        return (
            path in STAGE_EVIDENCE_CAPTURE_POSTS
            or _note_action_path(path) in STAGE_EVIDENCE_NOTE_ACTIONS
        )
    return method == "PATCH" and _is_note_patch_path(path)


def graph_curate_principal_can_access(
    method: str,
    path: str,
    *,
    read_only: bool,
    role: Role,
) -> bool:
    """Path/method allow-list for graph_curate-scoped lpat_ principals.

    Everything stage_evidence allows, plus the delegated review gate: ``POST
    /batches/run-now``, ``PATCH /graph-drafts/{id}/operations/{op}``, ``POST
    /graph-drafts/{id}/accept-all`` and ``POST /graph-drafts/{id}/commit``.
    The middleware only opens the routes; whether the token may actually
    accept or commit is decided per operation in the service layer against
    the project's delegated-curation grant. The same body-level staged-only
    rules apply to its direct note and bundle writes.
    """
    if stage_evidence_principal_can_access(method, path, read_only=read_only, role=role):
        return True
    method = method.upper()
    if read_only or role not in {Role.ADMIN, Role.EDITOR}:
        return False
    if method == "POST":
        return path in GRAPH_CURATE_POSTS or _graph_draft_action_path(path) in (
            GRAPH_CURATE_DRAFT_ACTIONS
        )
    return method == "PATCH" and _is_graph_draft_operation_path(path)


def service_principal_can_access(
    method: str,
    path: str,
    *,
    read_only: bool,
    role: Role,
    scope: str = PAT_SCOPE_ALL,
) -> bool:
    """Coarse-grained policy for lpat_ service principals."""
    method = method.upper()
    if scope not in PAT_SCOPES:
        # Persisted corruption or a token created by a newer server must not
        # inherit the ordinary "all" policy through a permissive fallback.
        return False
    if scope == PAT_SCOPE_BATCH_RUN_DUE:
        # A batch-runner token may ONLY trigger the due-batch run — no reads, no
        # other writes, no /auth — so a leaked scheduler credential cannot read
        # other data or make arbitrary writes (it can still kick off the
        # human-gated drafting run, which is its purpose). Still gated on the
        # admin role that running the daily review requires. The same scheduler
        # credential may also run the due capture pollers, which only stage notes.
        return method == "POST" and path in SCHEDULER_RUN_DUE_POSTS and role is Role.ADMIN
    if scope == PAT_SCOPE_STAGE_EVIDENCE:
        return stage_evidence_principal_can_access(
            method, path, read_only=read_only, role=role
        )
    if scope == PAT_SCOPE_GRAPH_CURATE:
        return graph_curate_principal_can_access(method, path, read_only=read_only, role=role)
    if scope != PAT_SCOPE_ALL:
        # New registered scopes remain fail-closed until this policy gives them
        # an explicit branch above.
        return False
    if path.startswith("/auth"):
        return False
    if method in _READ_METHODS:
        return True
    if method == "POST" and path in SCHEDULER_RUN_DUE_POSTS:
        return role is Role.ADMIN
    if read_only and method == "POST" and path in SERVICE_SEMANTIC_READ_POSTS:
        # Semantically read-only POSTs: artifact resolution selects a captured
        # artifact, verifies its bytes, and returns a bounded representation;
        # decision context builds bounded graph context from its request body.
        # Entity-level and project/anchor authorization remain inside the route
        # and use case, where inaccessible records keep the same opaque
        # contracts as missing ones.
        return True
    if read_only:
        return False
    return role in {Role.ADMIN, Role.EDITOR}


@dataclass(frozen=True)
class DeviceToken:
    device_token_id: UUID
    user_id: UUID
    label: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None


@dataclass(frozen=True)
class EnrollmentOffer:
    enrollment_id: UUID
    user_id: UUID
    offer_token: str
    expires_at: datetime


@dataclass(frozen=True)
class IssuedDeviceToken:
    device_token: DeviceToken
    secret: str


@dataclass(frozen=True)
class DevicePrincipal:
    user_id: UUID
    device_token_id: UUID
    label: str


@dataclass(frozen=True)
class PersonalAccessToken:
    token_id: UUID
    user_id: UUID
    label: str
    role: Role
    read_only: bool
    scope: str
    expires_at: datetime
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def expired(self) -> bool:
        return self.expires_at <= utc_now()


@dataclass(frozen=True)
class IssuedPersonalAccessToken:
    token: PersonalAccessToken
    secret: str


@dataclass(frozen=True)
class PersonalAccessTokenPrincipal:
    user_id: UUID
    token_id: UUID
    label: str
    role: Role
    read_only: bool
    scope: str = PAT_SCOPE_ALL


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _generate_secret(prefix: str) -> str:
    return f"{prefix}{secrets.token_urlsafe(32)}"


def _device_token_from_model(model: DeviceTokenModel) -> DeviceToken:
    return DeviceToken(
        device_token_id=ensure_uuid(model.device_token_id),
        user_id=ensure_uuid(model.user_id),
        label=model.label,
        created_at=model.created_at,
        last_used_at=model.last_used_at,
        revoked_at=model.revoked_at,
    )


def _personal_access_token_from_model(model: PersonalAccessTokenModel) -> PersonalAccessToken:
    return PersonalAccessToken(
        token_id=ensure_uuid(model.token_id),
        user_id=ensure_uuid(model.user_id),
        label=model.label,
        role=Role(model.role),
        read_only=bool(model.read_only),
        scope=model.scope,
        expires_at=model.expires_at,
        created_at=model.created_at,
        last_used_at=model.last_used_at,
        revoked_at=model.revoked_at,
    )


class DeviceAuthService:
    """Issues, verifies, and revokes long-lived per-device tokens.

    Tokens are stored only as SHA-256 hashes; the raw secret is returned
    exactly once at issuance (or enrollment offer creation) and never
    persisted. Enrollment offers are short-lived single-use grants the
    desktop generates so the paired phone can claim a token without ever
    needing the user's password.
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        if session_factory is None:
            raise ValidationError("DeviceAuthService requires a session_factory.")
        self._session_factory = session_factory

    def create_enrollment(
        self,
        user_id: UUID,
        *,
        ttl_minutes: int = 5,
    ) -> EnrollmentOffer:
        if ttl_minutes < 1:
            raise ValidationError("Enrollment TTL must be at least one minute.")
        offer_token = _generate_secret(ENROLLMENT_OFFER_PREFIX)
        offer_hash = _hash_token(offer_token)
        expires_at = utc_now() + timedelta(minutes=ttl_minutes)
        enrollment_id = uuid4()
        with self._session_factory() as session:
            user = session.get(UserModel, str(user_id))
            if user is None:
                raise NotFoundError("User does not exist.")
            row = DeviceEnrollmentModel(
                enrollment_id=str(enrollment_id),
                user_id=str(user_id),
                offer_token_hash=offer_hash,
                expires_at=expires_at,
                created_at=utc_now(),
            )
            session.add(row)
            session.commit()
        return EnrollmentOffer(
            enrollment_id=enrollment_id,
            user_id=user_id,
            offer_token=offer_token,
            expires_at=expires_at,
        )

    def consume_enrollment(self, offer_token: str, *, label: str) -> IssuedDeviceToken:
        if not offer_token or not offer_token.strip():
            raise AuthError("Enrollment offer token must not be empty.")
        if not label or not label.strip():
            raise ValidationError("Device label must not be empty.")
        if not offer_token.startswith(ENROLLMENT_OFFER_PREFIX):
            raise AuthError("Unrecognized enrollment offer token.")
        offer_hash = _hash_token(offer_token)
        label = label.strip()
        claim_time = utc_now()
        with self._session_factory() as session:
            claim_result = session.execute(
                update(DeviceEnrollmentModel)
                .where(
                    DeviceEnrollmentModel.offer_token_hash == offer_hash,
                    DeviceEnrollmentModel.consumed_at.is_(None),
                    DeviceEnrollmentModel.expires_at > claim_time,
                )
                .values(consumed_at=claim_time)
            )
            if claim_result.rowcount != 1:
                enrollment = session.scalar(
                    select(DeviceEnrollmentModel).where(
                        DeviceEnrollmentModel.offer_token_hash == offer_hash
                    )
                )
                if enrollment is None:
                    raise AuthError("Enrollment offer is invalid.")
                if enrollment.consumed_at is not None:
                    raise AuthError("Enrollment offer has already been consumed.")
                if _as_utc(enrollment.expires_at) <= claim_time:
                    raise AuthError("Enrollment offer has expired.")
                raise AuthError("Enrollment offer has already been consumed.")

            enrollment = session.scalar(
                select(DeviceEnrollmentModel).where(
                    DeviceEnrollmentModel.offer_token_hash == offer_hash
                )
            )
            if enrollment is None:
                raise AuthError("Enrollment offer is invalid.")
            secret = _generate_secret(DEVICE_TOKEN_PREFIX)
            device_row = DeviceTokenModel(
                device_token_id=str(uuid4()),
                user_id=enrollment.user_id,
                label=label,
                token_hash=_hash_token(secret),
                created_at=utc_now(),
            )
            session.add(device_row)
            session.flush()
            session.execute(
                update(DeviceEnrollmentModel)
                .where(DeviceEnrollmentModel.enrollment_id == enrollment.enrollment_id)
                .values(consumed_device_token_id=device_row.device_token_id)
            )
            session.commit()
            session.refresh(device_row)
            return IssuedDeviceToken(
                device_token=_device_token_from_model(device_row),
                secret=secret,
            )

    def list_devices(self, user_id: UUID) -> list[DeviceToken]:
        with self._session_factory() as session:
            rows = (
                session.scalars(
                    select(DeviceTokenModel)
                    .where(DeviceTokenModel.user_id == str(user_id))
                    .order_by(DeviceTokenModel.created_at)
                )
                .all()
            )
            return [_device_token_from_model(row) for row in rows]

    def revoke_device(self, user_id: UUID, device_token_id: UUID) -> DeviceToken:
        with self._session_factory() as session:
            row = session.get(DeviceTokenModel, str(device_token_id))
            if row is None or str(row.user_id) != str(user_id):
                raise NotFoundError("Device token does not exist.")
            if row.revoked_at is None:
                row.revoked_at = utc_now()
                session.commit()
                session.refresh(row)
            return _device_token_from_model(row)

    def verify_device_token(self, token: str) -> DevicePrincipal | None:
        if not token or not token.startswith(DEVICE_TOKEN_PREFIX):
            return None
        token_hash = _hash_token(token)
        with self._session_factory() as session:
            row = session.scalar(
                select(DeviceTokenModel).where(DeviceTokenModel.token_hash == token_hash)
            )
            if row is None or row.revoked_at is not None:
                return None
            now = utc_now()
            last_used_at = _as_utc(row.last_used_at) if row.last_used_at is not None else None
            if (
                last_used_at is None
                or now - last_used_at >= DEVICE_LAST_USED_UPDATE_INTERVAL
            ):
                row.last_used_at = now
                session.commit()
            return DevicePrincipal(
                user_id=ensure_uuid(row.user_id),
                device_token_id=ensure_uuid(row.device_token_id),
                label=row.label,
            )


class PersonalAccessTokenService:
    """Issues, verifies, and revokes lpat_ personal access tokens."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        if session_factory is None:
            raise ValidationError("PersonalAccessTokenService requires a session_factory.")
        self._session_factory = session_factory

    def issue_token(
        self,
        user: User,
        *,
        label: str,
        role: Role,
        read_only: bool = True,
        scope: str = PAT_SCOPE_ALL,
        expires_at: datetime,
    ) -> IssuedPersonalAccessToken:
        if not label or not label.strip():
            raise ValidationError("Token label must not be empty.")
        if scope not in PAT_SCOPES:
            raise ValidationError(f"Unknown token scope: {scope!r}.")
        now = utc_now()
        expires_at = _as_utc(expires_at)
        if expires_at <= now:
            raise ValidationError("Token expiration must be in the future.")
        if expires_at - now > PERSONAL_ACCESS_TOKEN_MAX_TTL:
            raise ValidationError("Token expiration exceeds the maximum token TTL.")
        capped_role = _cap_role(role, issuer_role=user.role)
        secret = _generate_secret(LPAT_TOKEN_PREFIX)
        row = PersonalAccessTokenModel(
            token_id=str(uuid4()),
            user_id=str(user.user_id),
            label=label.strip(),
            token_hash=_hash_token(secret),
            role=capped_role.value,
            read_only=bool(read_only),
            scope=scope,
            expires_at=expires_at,
            created_at=now,
        )
        with self._session_factory() as session:
            if session.get(UserModel, str(user.user_id)) is None:
                raise NotFoundError("User does not exist.")
            session.add(row)
            session.commit()
            session.refresh(row)
            return IssuedPersonalAccessToken(
                token=_personal_access_token_from_model(row),
                secret=secret,
            )

    def list_tokens(self, user_id: UUID) -> list[PersonalAccessToken]:
        with self._session_factory() as session:
            rows = list(
                session.scalars(
                    select(PersonalAccessTokenModel)
                    .where(PersonalAccessTokenModel.user_id == str(user_id))
                    .order_by(PersonalAccessTokenModel.created_at.desc())
                )
            )
            return [_personal_access_token_from_model(row) for row in rows]

    def revoke_token(self, user_id: UUID, token_id: UUID) -> PersonalAccessToken:
        with self._session_factory() as session:
            row = session.get(PersonalAccessTokenModel, str(token_id))
            if row is None or str(row.user_id) != str(user_id):
                raise NotFoundError("Personal access token does not exist.")
            if row.revoked_at is None:
                row.revoked_at = utc_now()
                session.commit()
                session.refresh(row)
            return _personal_access_token_from_model(row)

    def verify_token(self, token: str) -> PersonalAccessTokenPrincipal | None:
        if not token or not token.startswith(LPAT_TOKEN_PREFIX):
            return None
        token_hash = _hash_token(token)
        with self._session_factory() as session:
            row = session.scalar(
                select(PersonalAccessTokenModel).where(
                    PersonalAccessTokenModel.token_hash == token_hash
                )
            )
            now = utc_now()
            if row is None or row.revoked_at is not None or _as_utc(row.expires_at) <= now:
                return None
            owner = session.get(UserModel, row.user_id)
            if owner is None:
                return None
            effective_role = effective_personal_access_token_role(
                Role(row.role), owner_role=Role(owner.role)
            )
            last_used_at = _as_utc(row.last_used_at) if row.last_used_at is not None else None
            if (
                last_used_at is None
                or now - last_used_at >= PERSONAL_ACCESS_TOKEN_LAST_USED_UPDATE_INTERVAL
            ):
                row.last_used_at = now
                session.commit()
            return PersonalAccessTokenPrincipal(
                user_id=ensure_uuid(row.user_id),
                token_id=ensure_uuid(row.token_id),
                label=row.label,
                role=effective_role,
                read_only=bool(row.read_only),
                scope=row.scope,
            )


def extract_bearer_token(authorization_header: str | None) -> str:
    if authorization_header is None:
        raise AuthError("Missing Authorization header.")
    prefix, _, token = authorization_header.partition(" ")
    if prefix.lower() != "bearer" or not token.strip():
        raise AuthError("Authorization header must use Bearer token.")
    return token.strip()


def require_role(actor: AuthContext | None, allowed_roles: Iterable[Role]) -> None:
    if actor is None:
        raise AuthError("Authentication required.")
    if actor.role not in set(allowed_roles):
        raise PermissionDeniedError("Insufficient role.")


def require_interactive_admin(actor: AuthContext) -> None:
    """Managing another user's devices or tokens needs a person at an admin session.

    Paired devices and lpat_ service tokens are already fenced off /auth/* by
    the middleware; this re-check keeps those routes fail-closed on their own.
    """

    if actor.principal_type is not PrincipalType.USER:
        raise PermissionDeniedError("Managing another user's credentials requires a user session.")
    if actor.role is not Role.ADMIN:
        raise PermissionDeniedError("Admin privileges required.")


def effective_personal_access_token_role(token_role: Role, *, owner_role: Role) -> Role:
    """The role an lpat_ token acts with right now.

    The stored role is the issuance-time cap. The effective role is the lower
    of that cap and the owner's live role, so demoting a user immediately
    narrows every token they minted while promotion never widens one.
    """

    return _cap_role(token_role, issuer_role=owner_role)


def _cap_role(role: Role, *, issuer_role: Role) -> Role:
    if _ROLE_RANK[role] <= _ROLE_RANK[issuer_role]:
        return role
    return issuer_role


def _ensure_non_empty(value: str, field_name: str) -> None:
    if not value or not value.strip():
        raise ValidationError(f"{field_name} must not be empty.")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * ((4 - len(data) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(data + padding)
    except (ValueError, binascii.Error) as exc:
        raise AuthError("Invalid token.") from exc


def _b64url_encode_json(payload: dict[str, object]) -> str:
    packed = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _b64url_encode(packed)


def _b64url_decode_json(data: str) -> dict[str, object]:
    try:
        decoded = _b64url_decode(data)
        parsed = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AuthError("Invalid token.") from exc
    if not isinstance(parsed, dict):
        raise AuthError("Invalid token.")
    return parsed


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _optional_as_utc(value: datetime | None) -> datetime | None:
    return None if value is None else _as_utc(value)


def _invitation_from_model(row: InvitationModel) -> Invitation:
    return Invitation(
        invitation_id=ensure_uuid(row.invitation_id),
        email=row.email,
        role=Role(row.role),
        expires_at=_as_utc(row.expires_at),
        created_at=_as_utc(row.created_at),
        consumed_at=_optional_as_utc(row.consumed_at),
        consumed_by_user_id=(
            ensure_uuid(row.consumed_by_user_id) if row.consumed_by_user_id else None
        ),
        revoked_at=_optional_as_utc(row.revoked_at),
    )


def _user_from_model(row: UserModel) -> User:
    return User(
        user_id=ensure_uuid(row.user_id),
        username=row.username,
        password_hash=row.password_hash,
        role=Role(row.role),
        created_at=_as_utc(row.created_at),
        session_epoch=int(row.session_epoch),
    )
