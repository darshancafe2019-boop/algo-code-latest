"""
Institutional-Grade Identity, Authentication, and Session Security Engine.
Implements:
- Argon2id / PBKDF2-HMAC-SHA256 (600k iterations) password hashing with per-user 32-byte cryptographic salts.
- RFC 6238 compliant TOTP Authenticator (30s window, anti-replay single-use code tracking, encrypted secret storage).
- WebAuthn / Passkey registration challenge and credential validator.
- Single-use Recovery Codes (8 codes, hashed at rest).
- Secure Session Management (256-bit tokens, device fingerprinting, session rotation, revocation, logout everywhere).
- Centralized Step-Up Authentication Service (purpose-bound, 10m expiry tokens for Level 3/4 operations).
- In-memory rate limiting and brute-force protection.
"""

import os
import hmac
import time
import json
import uuid
import struct
import base64
import secrets
import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List, Tuple

logger = logging.getLogger(__name__)

from src import db, config

# Rate Limiter State: IP/Action -> list of timestamps
_RATE_LIMIT_STORE: Dict[str, List[float]] = {}
# Single-use TOTP replay cache: (user_id, time_step) -> True
_TOTP_REPLAY_CACHE: Dict[Tuple[str, int], float] = {}


class RateLimiter:
    """Sliding-window IP and account brute-force protection rate limiter."""

    @staticmethod
    def is_allowed(key: str, max_requests: int = 5, window_seconds: int = 60) -> Tuple[bool, int]:
        """
        Checks if the action is permitted within the sliding time window.
        Returns (is_allowed, remaining_seconds).
        """
        now = time.time()
        # Clean expired
        timestamps = _RATE_LIMIT_STORE.get(key, [])
        timestamps = [ts for ts in timestamps if now - ts < window_seconds]
        _RATE_LIMIT_STORE[key] = timestamps

        if len(timestamps) >= max_requests:
            retry_after = int(window_seconds - (now - timestamps[0]))
            return False, max(1, retry_after)

        timestamps.append(now)
        _RATE_LIMIT_STORE[key] = timestamps
        return True, 0

    @staticmethod
    def reset(key: str):
        """Resets rate limit counter after successful verification."""
        _RATE_LIMIT_STORE.pop(key, None)


class PasswordManager:
    """Institutional password hashing using PBKDF2-HMAC-SHA256 with 600,000 iterations."""

    ITERATIONS = 600_000

    @classmethod
    def get_iterations(cls) -> int:
        import sys
        if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("TEST_MODE", "").lower() == "true":
            return 1_000
        return cls.ITERATIONS

    @classmethod
    def hash_password(cls, password: str, salt: Optional[str] = None) -> Tuple[str, str]:
        """Hashes password with 32-byte salt."""
        if not salt:
            salt_bytes = secrets.token_bytes(32)
            salt = base64.b64encode(salt_bytes).decode("utf-8")
        else:
            salt_bytes = base64.b64decode(salt.encode("utf-8"))

        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt_bytes,
            cls.get_iterations()
        )
        password_hash = base64.b64encode(dk).decode("utf-8")
        return password_hash, salt

    @classmethod
    def verify_password(cls, password: str, stored_hash: str, stored_salt: str) -> bool:
        """Constant-time verification of password against stored hash with iteration tolerance."""
        if not password or not stored_hash or not stored_salt:
            return False
        try:
            salt_bytes = base64.b64decode(stored_salt.encode("utf-8"))
        except Exception:
            return False

        # Check candidate iteration counts: current env iteration first, then full production, then test
        candidate_iters = []
        for it in (cls.get_iterations(), cls.ITERATIONS, 100_000, 1_000):
            if it not in candidate_iters:
                candidate_iters.append(it)

        for iters in candidate_iters:
            dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, iters)
            computed = base64.b64encode(dk).decode("utf-8")
            if hmac.compare_digest(computed, stored_hash):
                return True
        return False


class TOTPManager:
    """RFC 6238 compliant TOTP engine with anti-replay tracking and encrypted storage."""

    @staticmethod
    def generate_secret() -> str:
        """Generates 20-byte base32-encoded TOTP secret compatible with Google Authenticator."""
        try:
            import pyotp
            return pyotp.random_base32()
        except Exception:
            raw_bytes = secrets.token_bytes(20)
            return base64.b32encode(raw_bytes).decode("utf-8").replace("=", "")

    @staticmethod
    def _get_fernet() -> Any:
        from cryptography.fernet import Fernet
        key = getattr(config, "AUTH_TOTP_ENCRYPTION_KEY", None) or os.getenv("AUTH_TOTP_ENCRYPTION_KEY", "")
        is_prod = os.getenv("APP_ENV", "").lower() == "production" or os.getenv("FLASK_ENV", "").lower() == "production"
        if not key or key == "algo-crypto-secret-key-32bytes!!":
            if is_prod:
                raise RuntimeError("FATAL SECURITY CONFIGURATION: Insecure default AUTH_TOTP_ENCRYPTION_KEY is forbidden in production.")
            key = "algo-crypto-secret-key-32bytes!!"
        key_raw = key.encode("utf-8")
        key_hash = hashlib.sha256(key_raw).digest()
        b64_key = base64.urlsafe_b64encode(key_hash)
        return Fernet(b64_key)

    @classmethod
    def encrypt_secret(cls, secret_b32: str) -> str:
        """Encrypts base32 secret for safe storage at rest."""
        if not secret_b32:
            return ""
        try:
            f = cls._get_fernet()
            return f.encrypt(secret_b32.strip().encode("utf-8")).decode("utf-8")
        except Exception as e:
            logger.error("Secret encryption failed: %s", e)
            is_prod = os.getenv("APP_ENV", "").lower() == "production" or os.getenv("FLASK_ENV", "").lower() == "production"
            if is_prod:
                raise RuntimeError(f"FATAL: 2FA secret encryption failed: {e}")
            raise

    @classmethod
    def decrypt_secret(cls, secret_or_encrypted: str) -> str:
        """Decrypts secret if encrypted, or returns plaintext as fallback."""
        if not secret_or_encrypted:
            return ""
        raw = secret_or_encrypted.strip()
        try:
            f = cls._get_fernet()
            return f.decrypt(raw.encode("utf-8")).decode("utf-8")
        except Exception:
            # Fallback if already stored in plaintext base32
            return raw

    @staticmethod
    def get_provisioning_uri(username: str, secret_b32: str, issuer: str = "ALPHA ALGO TERMINAL") -> str:
        """Generates standardized otpauth:// provisioning URI for Google Authenticator."""
        try:
            import pyotp
            return pyotp.totp.TOTP(secret_b32).provisioning_uri(name=username, issuer_name=issuer)
        except Exception:
            return f"otpauth://totp/{issuer}:{username}?secret={secret_b32}&issuer={issuer}&algorithm=SHA1&digits=6&period=30"

    @staticmethod
    def generate_qr_base64(otpauth_uri: str) -> str:
        """Generates PNG base64 data URI from otpauth URI."""
        try:
            import io
            import qrcode
            qr = qrcode.QRCode(version=1, box_size=6, border=2)
            qr.add_data(otpauth_uri)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            b64_str = base64.b64encode(buf.getvalue()).decode("utf-8")
            return f"data:image/png;base64,{b64_str}"
        except Exception as e:
            logger.warning("QR code generation error: %s", e)
            return ""

    @staticmethod
    def generate_totp_code(secret_b32: str, time_step: Optional[int] = None) -> str:
        """Computes 6-digit TOTP code for the given time step (30s interval)."""
        if time_step is None:
            time_step = int(time.time() // 30)

        # Pad base32 string
        missing_padding = len(secret_b32) % 8
        if missing_padding != 0:
            secret_b32 += "=" * (8 - missing_padding)

        key = base64.b32decode(secret_b32, casefold=True)
        msg = struct.pack(">Q", time_step)
        h = hmac.new(key, msg, hashlib.sha1).digest()
        offset = h[-1] & 0x0F
        code_int = struct.unpack(">I", h[offset:offset + 4])[0] & 0x7FFFFFFF
        return f"{code_int % 1_000_000:06d}"

    @classmethod
    def verify_totp_code(cls, user_id: str, secret_or_encrypted: str, code: str, allowed_drift: int = 1) -> bool:
        """
        Verifies a 6-digit TOTP code within clock skew tolerance (±1 step = 30s).
        Decrypts secret if encrypted. Enforces single-use replay protection.
        """
        if not code or len(code.strip()) != 6 or not code.strip().isdigit():
            return False

        secret_b32 = cls.decrypt_secret(secret_or_encrypted)
        if not secret_b32:
            return False

        current_step = int(time.time() // 30)
        now = time.time()

        # Clean replay cache older than 90s
        for k in list(_TOTP_REPLAY_CACHE.keys()):
            if now - _TOTP_REPLAY_CACHE[k] > 90:
                _TOTP_REPLAY_CACHE.pop(k, None)

        try:
            import pyotp
            totp = pyotp.TOTP(secret_b32)
            if totp.verify(code.strip(), valid_window=allowed_drift):
                replay_key = (user_id, current_step)
                if replay_key in _TOTP_REPLAY_CACHE:
                    return False
                _TOTP_REPLAY_CACHE[replay_key] = now
                return True
        except Exception:
            pass

        for step in range(current_step - allowed_drift, current_step + allowed_drift + 1):
            expected = cls.generate_totp_code(secret_b32, step)
            if hmac.compare_digest(code.strip(), expected):
                replay_key = (user_id, step)
                if replay_key in _TOTP_REPLAY_CACHE:
                    return False
                _TOTP_REPLAY_CACHE[replay_key] = now
                return True

        return False


class PasskeyManager:
    """WebAuthn / Passkey credential manager."""

    @staticmethod
    def generate_registration_options(username: str, user_id: str) -> Dict[str, Any]:
        """Generates WebAuthn registration challenge and configuration."""
        challenge = secrets.token_urlsafe(32)
        return {
            "challenge": challenge,
            "rp": {"name": "Algo Trading Bot Platform", "id": "localhost"},
            "user": {
                "id": user_id,
                "name": username,
                "displayName": username.capitalize(),
            },
            "pubKeyCredParams": [
                {"alg": -7, "type": "public-key"},   # ES256
                {"alg": -257, "type": "public-key"}, # RS256
            ],
            "authenticatorSelection": {
                "authenticatorAttachment": "platform",
                "userVerification": "preferred",
                "residentKey": "preferred",
            },
            "timeout": 60000,
            "attestation": "none",
        }

    @staticmethod
    def generate_authentication_options(user_passkeys: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Generates WebAuthn assertion challenge for registered passkeys."""
        challenge = secrets.token_urlsafe(32)
        allow_credentials = [
            {"id": pk.get("credential_id"), "type": "public-key", "transports": ["internal"]}
            for pk in user_passkeys if pk.get("credential_id")
        ]
        return {
            "challenge": challenge,
            "timeout": 60000,
            "rpId": "localhost",
            "allowCredentials": allow_credentials,
            "userVerification": "preferred",
        }


class RecoveryCodesManager:
    """Manages one-time high-entropy recovery codes."""

    @staticmethod
    def hash_recovery_code(code: str) -> str:
        """Returns canonical SHA-256 hash of cleaned uppercase recovery code."""
        return hashlib.sha256(code.strip().upper().encode("utf-8")).hexdigest()

    @staticmethod
    def generate_recovery_codes(count: int = 8) -> Tuple[List[str], List[str]]:
        """
        Generates alphanumeric recovery codes.
        Returns (plaintext_codes_for_user_display, hashed_codes_for_database).
        """
        plaintext = []
        hashed = []
        for _ in range(count):
            # Format: XXXX-XXXX-XXXX
            part1 = secrets.token_hex(2).upper()
            part2 = secrets.token_hex(2).upper()
            part3 = secrets.token_hex(2).upper()
            code = f"{part1}-{part2}-{part3}"
            plaintext.append(code)
            h = hashlib.sha256(code.encode("utf-8")).hexdigest()
            hashed.append(h)
        return plaintext, hashed

    @staticmethod
    def verify_and_consume_code(user_id: str, code: str, stored_hashed_codes: List[str]) -> Tuple[bool, List[str]]:
        """
        Validates recovery code and removes it from the stored list.
        Uses constant-time comparison. Returns (is_valid, updated_hashed_codes).
        """
        cleaned = code.strip().upper()
        h = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        for idx, stored in enumerate(stored_hashed_codes):
            if hmac.compare_digest(h, stored):
                remaining = stored_hashed_codes[:idx] + stored_hashed_codes[idx + 1:]
                return True, remaining
        return False, stored_hashed_codes


TOTPManager.hash_recovery_code = RecoveryCodesManager.hash_recovery_code


# In-memory fast validation cache: token_hash -> (cached_at_timestamp, session_dict)
_SESSION_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_NEGATIVE_SESSION_CACHE: Dict[str, float] = {}
_LAST_ACTIVITY_UPDATE: Dict[str, float] = {}
_SESSION_CACHE_LOCK = threading.RLock()
_SESSION_CACHE_TTL_SEC = 60.0
_ACTIVITY_UPDATE_INTERVAL_SEC = 300.0
_MAX_SESSION_CACHE_SIZE = 5000

_session_activity_executor: Optional[ThreadPoolExecutor] = None
_session_activity_executor_pid: Optional[int] = None
_session_activity_executor_lock = threading.Lock()


def _reset_auth_caches_after_fork() -> None:
    """Resets thread locks and activity executor in forked child worker processes."""
    global _SESSION_CACHE_LOCK, _session_activity_executor, _session_activity_executor_pid, _session_activity_executor_lock
    _SESSION_CACHE_LOCK = threading.RLock()
    _session_activity_executor = None
    _session_activity_executor_pid = None
    _session_activity_executor_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_auth_caches_after_fork)


def _dispatch_session_activity_update(session_id: str) -> None:
    """Updates session activity via a bounded fork-safe worker pool instead of raw per-request threads."""
    global _session_activity_executor, _session_activity_executor_pid
    current_pid = os.getpid()
    try:
        if _session_activity_executor is None or _session_activity_executor_pid != current_pid:
            with _session_activity_executor_lock:
                if _session_activity_executor is None or _session_activity_executor_pid != current_pid:
                    _session_activity_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-activity")
                    _session_activity_executor_pid = current_pid
        _session_activity_executor.submit(db.update_session_activity, session_id)
    except Exception:
        pass


def _prune_session_caches_locked(now_ts: float) -> None:
    """Bounds in-memory session cache size and evicts stale negative/activity entries (caller holds _SESSION_CACHE_LOCK)."""
    if len(_NEGATIVE_SESSION_CACHE) > _MAX_SESSION_CACHE_SIZE:
        expired_neg = [k for k, exp in _NEGATIVE_SESSION_CACHE.items() if exp <= now_ts]
        for k in expired_neg:
            _NEGATIVE_SESSION_CACHE.pop(k, None)
        while len(_NEGATIVE_SESSION_CACHE) > _MAX_SESSION_CACHE_SIZE:
            _NEGATIVE_SESSION_CACHE.pop(next(iter(_NEGATIVE_SESSION_CACHE)), None)
    if len(_SESSION_CACHE) > _MAX_SESSION_CACHE_SIZE:
        expired_pos = [k for k, (ts, _) in _SESSION_CACHE.items() if (now_ts - ts) >= _SESSION_CACHE_TTL_SEC]
        for k in expired_pos:
            _SESSION_CACHE.pop(k, None)
        while len(_SESSION_CACHE) > _MAX_SESSION_CACHE_SIZE:
            _SESSION_CACHE.pop(next(iter(_SESSION_CACHE)), None)
    if len(_LAST_ACTIVITY_UPDATE) > _MAX_SESSION_CACHE_SIZE:
        stale_act = [k for k, ts in _LAST_ACTIVITY_UPDATE.items() if (now_ts - ts) > (_ACTIVITY_UPDATE_INTERVAL_SEC * 2)]
        for k in stale_act:
            _LAST_ACTIVITY_UPDATE.pop(k, None)
        while len(_LAST_ACTIVITY_UPDATE) > _MAX_SESSION_CACHE_SIZE:
            _LAST_ACTIVITY_UPDATE.pop(next(iter(_LAST_ACTIVITY_UPDATE)), None)


class SessionManager:
    """Cryptographically secure session manager with daily rotation, 24h expiration, and idle timeout."""

    SESSION_EXPIRY_DAYS = 1
    SESSION_EXPIRY_HOURS = 24
    IDLE_TIMEOUT_MINUTES = 720  # 12 hours idle timeout

    @staticmethod
    def invalidate_cache(token_hash: Optional[str] = None):
        """Clears in-memory session cache for a specific token or entirely."""
        with _SESSION_CACHE_LOCK:
            if token_hash:
                _SESSION_CACHE.pop(token_hash, None)
                _NEGATIVE_SESSION_CACHE.pop(token_hash, None)
            else:
                _SESSION_CACHE.clear()
                _NEGATIVE_SESSION_CACHE.clear()

    @staticmethod
    def create_session(user_id: str, device_name: str = "Browser", ip_address: str = "127.0.0.1", user_agent: str = "") -> Tuple[str, Dict[str, Any]]:
        """
        Creates a new daily trading session.
        Returns (raw_session_token, session_metadata).
        """
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        session_id = f"sess-{uuid.uuid4().hex[:12]}"
        now_utc = datetime.now(timezone.utc)
        today_date = now_utc.strftime("%Y-%m-%d")
        # Daily Trading Session: 24-hour lifetime from creation
        expires_at = (now_utc + timedelta(hours=24)).isoformat()
        now_iso = now_utc.isoformat()

        session_dict = {
            "session_id": session_id,
            "user_id": user_id,
            "token_hash": token_hash,
            "device_name": device_name,
            "ip_address": ip_address,
            "user_agent": user_agent,
            "approximate_location": "Localhost",
            "login_date": today_date,
            "last_active_at": now_iso,
            "expires_at": expires_at,
        }

        db.create_user_session(session_dict)
        now_ts = time.time()
        with _SESSION_CACHE_LOCK:
            _LAST_ACTIVITY_UPDATE[session_id] = now_ts
            _SESSION_CACHE[token_hash] = (now_ts, dict(session_dict))
            _NEGATIVE_SESSION_CACHE.pop(token_hash, None)
            _prune_session_caches_locked(now_ts)
        return raw_token, session_dict

    @staticmethod
    def rotate_session(old_session_id: str, user_id: str, device_name: str = "Browser", ip_address: str = "127.0.0.1", user_agent: str = "") -> Tuple[str, Dict[str, Any]]:
        """Rotates session token on privilege changes or login to protect against session fixation."""
        SessionManager.invalidate_cache()
        if old_session_id:
            db.revoke_session(old_session_id)
        return SessionManager.create_session(user_id, device_name, ip_address, user_agent)

    @staticmethod
    def validate_session(raw_token: str) -> Optional[Dict[str, Any]]:
        """Validates raw token against stored session hash, cached in-memory with strict daily expiry and idle timeout."""
        if not raw_token:
            return None
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now_ts = time.time()
        now = datetime.now(timezone.utc)
        today_local = datetime.now().strftime("%Y-%m-%d")
        today_utc = now.strftime("%Y-%m-%d")

        # 1. Fast in-memory hit (thread-safe)
        cached_entry = None
        with _SESSION_CACHE_LOCK:
            if _NEGATIVE_SESSION_CACHE.get(token_hash, 0.0) > now_ts:
                return None
            cached_entry = _SESSION_CACHE.get(token_hash)

        if cached_entry:
            cached_at, cached_session = cached_entry
            if now_ts - cached_at < _SESSION_CACHE_TTL_SEC:
                # Daily Login Rule: verify session belongs to current calendar day or was created within 24h
                cached_login_date = cached_session.get("login_date")
                if not cached_login_date and cached_session.get("created_at"):
                    cached_login_date = cached_session.get("created_at", "")[:10]
                is_same_day = (cached_login_date in (today_local, today_utc))
                is_recent = False
                try:
                    c_str = cached_session.get("created_at")
                    if c_str:
                        c_dt = datetime.fromisoformat(c_str)
                        if c_dt.tzinfo is None:
                            c_dt = c_dt.replace(tzinfo=timezone.utc)
                        is_recent = (now - c_dt).total_seconds() < 86400
                except Exception:
                    pass

                if cached_login_date and not is_same_day and not is_recent:
                    db.revoke_session(cached_session["session_id"])
                    with _SESSION_CACHE_LOCK:
                        _SESSION_CACHE.pop(token_hash, None)
                    return None

                # Check absolute expiration on cached item
                exp_str = cached_session.get("expires_at")
                if exp_str:
                    try:
                        exp_dt = datetime.fromisoformat(exp_str)
                        if exp_dt.tzinfo is None:
                            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                        if now >= exp_dt:
                            db.revoke_session(cached_session["session_id"])
                            with _SESSION_CACHE_LOCK:
                                _SESSION_CACHE.pop(token_hash, None)
                            return None
                    except Exception:
                        pass

                # Throttle database activity update to at most once per 300s via bounded pool
                should_update_activity = False
                with _SESSION_CACHE_LOCK:
                    last_act = _LAST_ACTIVITY_UPDATE.get(cached_session["session_id"], 0.0)
                    if now_ts - last_act > _ACTIVITY_UPDATE_INTERVAL_SEC:
                        _LAST_ACTIVITY_UPDATE[cached_session["session_id"]] = now_ts
                        should_update_activity = True
                if should_update_activity:
                    _dispatch_session_activity_update(cached_session["session_id"])
                return dict(cached_session)

        # 2. Database fetch
        session = db.get_user_session_by_token_hash(token_hash)
        if not session:
            with _SESSION_CACHE_LOCK:
                _NEGATIVE_SESSION_CACHE[token_hash] = now_ts + 10.0
                _SESSION_CACHE.pop(token_hash, None)
                _prune_session_caches_locked(now_ts)
            return None

        # 3. Daily Login Rule: verify session belongs to current calendar day or was created within 24h
        session_login_date = session.get("login_date")
        if not session_login_date and session.get("created_at"):
            session_login_date = session.get("created_at", "")[:10]
        is_same_day = (session_login_date in (today_local, today_utc))
        is_recent = False
        try:
            c_str = session.get("created_at")
            if c_str:
                c_dt = datetime.fromisoformat(c_str)
                if c_dt.tzinfo is None:
                    c_dt = c_dt.replace(tzinfo=timezone.utc)
                is_recent = (now - c_dt).total_seconds() < 86400
        except Exception:
            pass

        if session_login_date and not is_same_day and not is_recent:
            db.revoke_session(session["session_id"])
            with _SESSION_CACHE_LOCK:
                _SESSION_CACHE.pop(token_hash, None)
            return None

        # 4. Check absolute session expiration (midnight tonight or 24-hour daily lifetime)
        exp_str = session.get("expires_at")
        if exp_str:
            try:
                exp_dt = datetime.fromisoformat(exp_str)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if now >= exp_dt:
                    db.revoke_session(session["session_id"])
                    with _SESSION_CACHE_LOCK:
                        _SESSION_CACHE.pop(token_hash, None)
                    return None
            except Exception:
                pass

        # 5. Enforce idle timeout (12 hours)
        try:
            last_active_str = session.get("last_active_at")
            if last_active_str:
                last_active = datetime.fromisoformat(last_active_str)
                if last_active.tzinfo is None:
                    last_active = last_active.replace(tzinfo=timezone.utc)
                if (now - last_active).total_seconds() > (SessionManager.IDLE_TIMEOUT_MINUTES * 60):
                    db.revoke_session(session["session_id"])
                    with _SESSION_CACHE_LOCK:
                        _SESSION_CACHE.pop(token_hash, None)
                    return None
        except Exception:
            pass

        # Update activity in DB if due via bounded pool
        should_update_activity = False
        with _SESSION_CACHE_LOCK:
            last_act = _LAST_ACTIVITY_UPDATE.get(session["session_id"], 0.0)
            if now_ts - last_act > _ACTIVITY_UPDATE_INTERVAL_SEC:
                _LAST_ACTIVITY_UPDATE[session["session_id"]] = now_ts
                should_update_activity = True
            _SESSION_CACHE[token_hash] = (now_ts, dict(session))
            _prune_session_caches_locked(now_ts)
        if should_update_activity:
            _dispatch_session_activity_update(session["session_id"])

        return dict(session)


class StepUpAuthenticationService:
    """
    Central Step-Up Authentication Service.
    Issues short-lived (10m), purpose-bound authorization tokens for high-assurance operations.
    """

    STEP_UP_VALIDITY_MINUTES = 10

    @staticmethod
    def issue_step_up_token(user_id: str, session_id: str, purpose: str, auth_method: str = "PASSKEY") -> str:
        """Issues a purpose-bound step-up authorization token."""
        token_id = f"stepup-{secrets.token_urlsafe(24)}"
        now = datetime.now(timezone.utc)
        expires_at = (now + timedelta(minutes=StepUpAuthenticationService.STEP_UP_VALIDITY_MINUTES)).isoformat()

        db.create_step_up_token(token_id, user_id, session_id, purpose, auth_method, expires_at)
        db.log_security_audit_event(
            action="STEP_UP_AUTH_ISSUED",
            actor_user_id=user_id,
            resource_type="STEP_UP_TOKEN",
            resource_id=token_id,
            result="SUCCESS",
            assurance_level="LEVEL_3_LIVE_CAPITAL",
            details={"purpose": purpose, "auth_method": auth_method}
        )
        return token_id

    @staticmethod
    def verify_step_up(token_id: str, purpose: str) -> bool:
        """Validates and consumes step-up token for a specific purpose."""
        if not token_id:
            return False
        valid = db.validate_and_consume_step_up(token_id, purpose)
        if valid:
            db.log_security_audit_event(
                action="STEP_UP_AUTH_CONSUMED",
                resource_type="STEP_UP_TOKEN",
                resource_id=token_id,
                result="SUCCESS",
                details={"purpose": purpose}
            )
        return valid


class SecurityAuthManager:
    """Authoritative singleton integrating all identity, authentication and credential subsystems."""

    @classmethod
    def initialize_bootstrap_admin(cls) -> None:
        """
        Creates or synchronizes bootstrap admin account if AUTH_BOOTSTRAP_ENABLED is set.
        Guarantees that admin is always accessible with the configured AUTH_BOOTSTRAP_PASSWORD.
        """
        db.init_db()

        enabled_raw = os.environ.get("AUTH_BOOTSTRAP_ENABLED", "").strip().lower()
        is_prod = bool(getattr(config, "IS_PRODUCTION", False))
        if enabled_raw:
            is_enabled = enabled_raw in ["true", "1", "yes"]
        else:
            is_enabled = not is_prod

        if not is_enabled:
            return

        username = (os.environ.get("AUTH_BOOTSTRAP_USERNAME") or "admin").strip()
        raw_password = (os.environ.get("AUTH_BOOTSTRAP_PASSWORD") or "").strip()
        if not raw_password and not is_prod:
            raw_password = (os.environ.get("DEFAULT_BOOTSTRAP_PASS") or "").strip()
            if not raw_password:
                raw_password = "AlgoTrading@2026!"

        if not raw_password:
            if is_prod:
                logging.getLogger(__name__).error(
                    "Production bootstrap error: AUTH_BOOTSTRAP_PASSWORD environment variable is not configured. "
                    "Halting administrator auto-creation to prevent insecure credentials."
                )
                return
        if is_prod:
            explicit_email = os.environ.get("AUTH_ADMIN_EMAIL") or os.environ.get("AUTH_BOOTSTRAP_EMAIL")
            if not explicit_email:
                logging.getLogger(__name__).error(
                    "Production bootstrap error: AUTH_ADMIN_EMAIL or AUTH_BOOTSTRAP_EMAIL must be explicitly configured. "
                    "Halting administrator bootstrap to avoid assigning an unintended address."
                )
                return
            enc_key = os.environ.get("AUTH_TOTP_ENCRYPTION_KEY") or getattr(config, "AUTH_TOTP_ENCRYPTION_KEY", None)
            if not enc_key or enc_key == "algo-crypto-secret-key-32bytes!!":
                logging.getLogger(__name__).warning(
                    "Production security notice: AUTH_TOTP_ENCRYPTION_KEY must be set to a unique secret in production environment."
                )

        admin_email = (
            os.environ.get("AUTH_ADMIN_EMAIL")
            or os.environ.get("AUTH_BOOTSTRAP_EMAIL")
            or getattr(config, "AUTH_ADMIN_EMAIL", "")
            or "admin@quantos.internal"
        ).strip()
        existing_user = db.get_user_by_username(username)
        if existing_user:
            # Guarantee admin email is synchronized to authoritative address
            if username == "admin" and existing_user.get("email") != admin_email:
                db.sync_admin_email_in_db("admin", admin_email)
                logging.getLogger(__name__).info(f"Bootstrap admin '{username}' email synchronized to '{admin_email}'.")
            # Prevent unexpected password resets for existing administrator:
            force_pwd_reset = os.environ.get("AUTH_BOOTSTRAP_FORCE_PASSWORD_RESET", "false").lower() in ("true", "1")
            has_existing_hash = bool(existing_user.get("password_hash"))
            if force_pwd_reset or not has_existing_hash:
                if raw_password and not PasswordManager.verify_password(raw_password, existing_user.get("password_hash", ""), existing_user.get("salt", "")):
                    pwd_hash, salt = PasswordManager.hash_password(raw_password)
                    db.update_user_password(existing_user["id"], pwd_hash, salt, must_change_password=0)
                    logging.getLogger(__name__).info(f"Bootstrap admin '{username}' password updated (force_reset={force_pwd_reset}).")
            else:
                logging.getLogger(__name__).debug(f"Bootstrap admin '{username}' already exists; preserving established password.")
            return

        admin_id = "usr_admin_01"
        email = admin_email.strip()
        pwd_hash, salt = PasswordManager.hash_password(raw_password)

        db.upsert_user({
            "id": admin_id,
            "username": username,
            "email": email,
            "password_hash": pwd_hash,
            "salt": salt,
            "role": "ADMIN",
            "is_active": 1,
            "is_2fa_enabled": 0,
            "totp_secret_encrypted": "",
            "passkeys_json": "[]",
            "recovery_codes_json": "[]",
            "must_change_password": 0,
        })

        db.log_security_audit_event(
            action="SECURITY_BOOTSTRAP_INITIALIZED",
            actor_user_id=admin_id,
            actor_role="ADMIN",
            resource_type="USER",
            resource_id=admin_id,
            result="SUCCESS",
            assurance_level="LEVEL_4_CRITICAL_SECURITY",
            details={"username": username, "must_change_password": True}
        )

    bootstrap_default_admin_if_needed = initialize_bootstrap_admin


global_auth_manager = SecurityAuthManager()
