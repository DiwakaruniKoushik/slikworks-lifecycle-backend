from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager

from app.config import settings
from app.db import connect_to_mongo, close_mongo_connection
from app.api.v1 import item_def, hazop, hara, mechanisms, fsr, gates, staleness

@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_to_mongo()
    yield
    await close_mongo_connection()
    
app = FastAPI(
    title="Requirements Lifecycle Backend",
    description="Safety Requirements Lifecycle Management",
    version="1.0.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ------------------------------------------------------------------------------
# ROUTES
# ------------------------------------------------------------------------------

app.include_router(
    item_def.router,
    prefix="/api/v1/requirements",
    tags=["Item Definition"],
)
app.include_router(
    hazop.router,
    prefix="/api/v1/requirements",
    tags=["HAZOP"],
)
app.include_router(
    hara.router,
    prefix="/api/v1/requirements",
    tags=["HARA"],
)
app.include_router(
    mechanisms.router,
    prefix="/api/v1/requirements",
    tags=["Mechanisms"],
)
app.include_router(
    fsr.router,
    prefix="/api/v1/requirements",
    tags=["FSR"],
)
app.include_router(
    gates.router,
    prefix="/api/v1/requirements",
    tags=["Gates"],
)
app.include_router(
    staleness.router,
    prefix="/api/v1/requirements",
    tags=["Staleness"],
)
 
# ------------------------------------------------------------------------------
# HEALTH
# ------------------------------------------------------------------------------

@app.get("/")
async def root():
    return {"message": "Requirements Backend is running"}
 
 
@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": "Requirements"}