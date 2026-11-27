"""
Authentication: bcrypt password hashing, HS256 JWT tokens, FastAPI dependencies.

Passwords are SHA-256 pre-hashed (base64) before bcrypt so the 72-byte bcrypt limit never
truncates or rejects long passphrases.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.database import get_db
from backend.models import User

logger = logging.getLogger("voxera.auth")

bearer_scheme = HTTPBearer(auto_error=False)

_BCRYPT_ROUNDS = 12


# ----------------------------------------------------------------------------
# Passwords
# ----------------------------------------------------------------------------


def _prehash(password: str) -> bytes:
    return base64.b64encode(hashlib.sha256(password.encode("utf-8")).digest())


def hash_password(password: str) -> str:
    return bcrypt.hashpw(_prehash(password), bcrypt.gensalt(rounds=_BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(_prehash(password), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


async def hash_password_async(password: str) -> str:
    """bcrypt is CPU-bound; keep it off the event loop."""
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, password_hash: str) -> bool:
    return await asyncio.to_thread(verify_password, password, password_hash)


# ----------------------------------------------------------------------------
# JWT
# ----------------------------------------------------------------------------


def _secret() -> str:
    secret = (settings.JWT_SECRET or "").strip()
    if len(secret) < 16:
        raise RuntimeError("JWT_SECRET must be set to a random string of at least 16 characters.")
    return secret


def create_access_token(user_id: str, email: str, expires_minutes: Optional[int] = None) -> str:
    now = datetime.now(timezone.utc)
    minutes = expires_minutes if expires_minutes is not None else settings.JWT_EXPIRE_MINUTES
    payload: Dict[str, Any] = {
        "sub": str(user_id),
        "email": email,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=minutes)).timestamp()),
    }
    return jwt.encode(payload, _secret(), algorithm=settings.JWT_ALGORITHM)


def decode_access_token(token: str) -> Dict[str, Any]:
    """Returns the claims or raises HTTP 401."""
    try:
        return jwt.decode(
            token, _secret(), algorithms=[settings.JWT_ALGORITHM], options={"require": ["exp", "sub"]}
        )
    except jwt.ExpiredSignatureError:
        raise _unauthorized("Token has expired")
    except jwt.InvalidTokenError:
        raise _unauthorized("Invalid authentication token")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


# ----------------------------------------------------------------------------
# User helpers
# ----------------------------------------------------------------------------


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


async def get_user_by_email(db: AsyncSession, email: str) -> Optional[User]:
    result = await db.execute(select(User).where(User.email == normalize_email(email)))
    return result.scalar_one_or_none()


async def register_user(db: AsyncSession, name: str, email: str, password: str) -> User:
    if await get_user_by_email(db, email):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")
    user = User(
        name=name.strip()[:120],
        email=normalize_email(email),
        password_hash=await hash_password_async(password),
    )
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already registered")
    await db.refresh(user)
    return user


async def authenticate_user(db: AsyncSession, email: str, password: str) -> User:
    user = await get_user_by_email(db, email)
    if user is None or not await verify_password_async(password, user.password_hash):
        raise _unauthorized("Incorrect email or password")
    return user


# ----------------------------------------------------------------------------
# FastAPI dependencies
# ----------------------------------------------------------------------------


async def _user_from_credentials(
    credentials: Optional[HTTPAuthorizationCredentials], db: AsyncSession
) -> User:
    if credentials is None or not credentials.credentials:
        raise _unauthorized("Not authenticated")
    claims = decode_access_token(credentials.credentials)
    result = await db.execute(select(User).where(User.id == claims["sub"]))
    user = result.scalar_one_or_none()
    if user is None:
        raise _unauthorized("User no longer exists")
    return user


async def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Requires a valid Bearer token; otherwise HTTP 401."""
    return await _user_from_credentials(credentials, db)


async def get_optional_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> Optional[User]:
    """Returns the user if a valid token is present, else None (anonymous / demo mode)."""
    if credentials is None or not credentials.credentials:
        return None
    try:
        return await _user_from_credentials(credentials, db)
    except HTTPException:
        return None


async def get_optional_user_id(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> Optional[str]:
    """Zero-DB JWT extraction: returns verified user_id (sub) or None with 0ms DB overhead."""
    if credentials is None or not credentials.credentials:
        return None
    try:
        claims = decode_access_token(credentials.credentials)
        sub = claims.get("sub")
        return str(sub) if sub else None
    except HTTPException:
        return None
