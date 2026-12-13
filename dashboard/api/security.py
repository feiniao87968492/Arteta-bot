import base64
import binascii
import ipaddress
import re
import secrets
from datetime import datetime, timedelta
from typing import Dict

from fastapi import Header, HTTPException
from jose import JWTError, jwt

from dashboard.api.config import DEV_SECRET_KEY, get_settings, validate_public_settings

ALGORITHM = "HS256"
TOKEN_TTL_MINUTES = 480
_LOCAL_SECRET_KEY = secrets.token_urlsafe(32)


def verify_admin_password(password: str) -> bool:
    settings = get_settings()
    return bool(settings.admin_password) and password == settings.admin_password


def _secret_key() -> str:
    settings = get_settings()
    try:
        validate_public_settings(settings)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    if settings.secret_key == DEV_SECRET_KEY:
        raise HTTPException(status_code=503, detail="Configure a non-default DASHBOARD_SECRET_KEY")
    host = str(settings.host or "").strip().strip("[]").lower()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if (settings.public or not loopback) and not _is_generated_signing_secret(settings.secret_key):
        raise HTTPException(
            status_code=503,
            detail="Externally reachable Dashboard authentication requires DASHBOARD_SECRET_KEY generated with secrets.token_urlsafe(32)",
        )
    return settings.secret_key or _LOCAL_SECRET_KEY


def _is_generated_signing_secret(secret: str) -> bool:
    if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", secret):
        return False
    try:
        decoded = base64.b64decode(secret + "=" * (-len(secret) % 4), altchars=b"-_", validate=True)
        known_weak = {b"0123456789abcdef" * 2, bytes(range(32)), b"abcdefghijklmnopqrstuvwxyzABCDEF"}
        return (
            len(decoded) >= 32
            and len(set(decoded)) >= 12
            and not re.search(r"(.)\1{5,}", secret)
            and decoded not in known_weak
            and base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") == secret
            and not any(word in secret.lower() for word in ("changeme", "change-me", "secret", "password"))
        )
    except (ValueError, binascii.Error):
        return False


def create_access_token(payload: Dict[str, str]) -> str:
    data = dict(payload)
    expire = datetime.utcnow() + timedelta(minutes=TOKEN_TTL_MINUTES)
    data.update({"exp": expire})
    return jwt.encode(data, _secret_key(), algorithm=ALGORITHM)


def decode_access_token(token: str) -> Dict[str, str]:
    return jwt.decode(token, _secret_key(), algorithms=[ALGORITHM])


def require_auth(authorization: str = Header("")) -> Dict[str, str]:
    return require_verified_auth(authorization)


def require_verified_auth(authorization: str = Header("")) -> Dict[str, str]:
    """Require a valid Dashboard bearer token for sensitive operations."""
    scheme, _, token = str(authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        payload = decode_access_token(token.strip())
    except JWTError:
        raise HTTPException(
            status_code=401,
            detail="invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    subject = str(payload.get("sub") or "").strip()
    if not subject:
        raise HTTPException(
            status_code=401,
            detail="invalid authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return {"sub": subject}


def require_verified_ops_auth(authorization: str = Header("")) -> Dict[str, str]:
    settings = get_settings()
    if settings.secret_key == DEV_SECRET_KEY or not _is_generated_signing_secret(settings.secret_key):
        raise HTTPException(status_code=503, detail="Verification operations require a non-default DASHBOARD_SECRET_KEY generated with secrets.token_urlsafe(32) (at least 32 bytes); configure it in the API process environment")
    return require_verified_auth(authorization)
