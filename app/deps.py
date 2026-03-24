"""
Dependency Injection for Requirements Lifecycle Backend
 
Provides FastAPI dependencies for database and authentication.
Matches the exact pattern from HAZOP / HARA backends.
"""

from motor.motor_asyncio import AsyncIOMotorDatabase
from fastapi import Depends, Header, HTTPException
from datetime import datetime
import logging

from app.db import get_database
from app.config import settings

logger = logging.getLogger(__name__)

# ==============================================================================
# DATABASE DEPENDENCY
# ==============================================================================

async def get_db() -> AsyncIOMotorDatabase:
    """Get database connection"""
    return await get_database()


# ==============================================================================
# SUPABASE AUTHENTICATION (same project as HAZOP / HARA)
# ==============================================================================
 
async def verify_supabase_token(
    authorization: str = Header(None),
) -> dict:
    """
    Verify Supabase JWT token using Supabase Python SDK.
 
    Args:
        authorization: Bearer token from request header
 
    Returns:
        dict: {"id": "supabase_user_id", "email": "user@example.com"}
 
    Raises:
        HTTPException: 401 if token is invalid, expired, or missing
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header missing")
 
    try:
        scheme, token = authorization.split()
        if scheme.lower() != "bearer":
            raise HTTPException(status_code=401, detail="Invalid auth scheme")
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid auth header")
 
    try:
        from supabase import create_client, Client
 
        supabase: Client = create_client(
            settings.SUPABASE_URL,
            settings.SUPABASE_ANON_KEY
        )
 
        response = supabase.auth.get_user(token)
 
        if not response or not response.user:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
 
        return {
            "id":    response.user.id,
            "email": response.user.email,
        }
 
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Token verification failed: {str(e)}")
    

async def get_mongo_user_id(
    user: dict = Depends(verify_supabase_token),
) -> str:
    """
    Get MongoDB ObjectId for Supabase user.
 
    Automatically creates MongoDB user if it doesn't exist.
    Shares the same users collection with HAZOP / HARA backends.
 
    Returns:
        str: MongoDB ObjectId as string
    """
    supabase_user_id = user["id"]
    email = user["email"]
    
    db = await get_database()
    
    mongo_user = await db.users.find_one({"supabaseId": supabase_user_id})
    if mongo_user:
        return str(mongo_user["_id"])
    
    old_user = await db.users.find_one({
        "email": email,
        "supabaseId": {"$exists": False}
    })
    
    if old_user:
        await db.users.update_one(
            {"_id": old_user["_id"]},
            {"$set": {
                "supabaseId": supabase_user_id,
                "migratedAt": datetime.utcnow()
            }}
        )
        old_user_id = str(old_user["_id"])
        logger.info(f"[REQUIREMENTS] Linked old user {old_user_id} to Supabase {supabase_user_id}")
        return old_user_id
 
    new_user = {
        "supabaseId":  supabase_user_id,
        "email":       email,
        "name":        email.split("@")[0],
        "createdAt":   datetime.utcnow(),
        "lastLoginAt": datetime.utcnow(),
    }
    
    result = await db.users.insert_one(new_user)
    mongo_id = str(result.inserted_id)
    
    logger.info(f"[REQUIREMENTS] Created MongoDB user {mongo_id} for Supabase {supabase_user_id}")
    
    return mongo_id

async def get_raw_token(
    authorization: str = Header(None),
) -> str:
    """
    Extract the raw Bearer token string.
 
    Used by adapters to forward the user's token to HAZOP / HARA backends.
    The token is already verified upstream via get_mongo_user_id — this
    dependency is purely for extraction, not re-verification.
 
    Returns:
        str: Raw JWT token string (without "Bearer " prefix)
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header missing")
    
    try:
        scheme, token = authorization.split()
        if scheme.lower() != "bearer":
            raise HTTPException(status_code=401, detail="Invalid auth scheme")
        return token
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid auth header value")