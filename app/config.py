import os
from typing import List
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """
    Environment-aware configuration for Requirements Backend.

    Automatically detects:
    - PRODUCTION: When RAILWAY_ENVIRONMENT=production or ENVIRONMENT=production
    - PREVIEW:    When RAILWAY_ENVIRONMENT=preview    or ENVIRONMENT=preview
    - LOCAL:      When running locally (no Railway env vars)
    """

    # ==========================================================================
    # ENVIRONMENT DETECTION
    # ==========================================================================
    ENVIRONMENT:         str = os.getenv("ENVIRONMENT",         "local")
    RAILWAY_ENVIRONMENT: str = os.getenv("RAILWAY_ENVIRONMENT", "")

    # ==========================================================================
    # MONGODB CONFIGURATION
    # ==========================================================================
    MONGODB_URL: str = os.getenv(
        "MONGODB_URL",
        os.getenv("MONGO_URL", "mongodb://localhost:27017")
    )
    DATABASE_NAME:    str = os.getenv("DATABASE_NAME",    "fmea_db")
    MONGODB_DATABASE: str = os.getenv("MONGODB_DATABASE", "fmea_db")

    # ==========================================================================
    # SUPABASE CONFIGURATION (same project as HAZOP / HARA)
    # ==========================================================================
    SUPABASE_URL: str = os.getenv(
        "SUPABASE_URL",
        "https://vtrfekobfljbubletozj.supabase.co"
    )
    SUPABASE_ANON_KEY: str = os.getenv("SUPABASE_ANON_KEY", "")
    SUPABASE_JWT_SECRET: str = os.getenv("SUPABASE_JWT_SECRET", "")

    # ==========================================================================
    # API CONFIGURATION
    # ==========================================================================
    API_V1_PREFIX: str = "/api/v1"
    SERVICE_PORT:  int = int(os.getenv("PORT", "5005"))

    # ==========================================================================
    # CORS ORIGINS
    # ==========================================================================
    @property
    def allowed_origins(self) -> List[str]:
        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT

        origins = [
            "http://localhost:3000",
            "http://localhost:3001",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:3001",
        ]

        if env == "production":
            origins.extend([
                "https://slikworks.app",
                "https://www.slikworks.app",
                "https://striking-vision-production-d219.up.railway.app",
            ])
        elif env == "preview":
            origins.extend([
                "https://slikworks-frontend.vercel.app",
                "https://slikworks-frontend-git-develop-*.vercel.app",
                "https://*.vercel.app",
                "https://slikworks-frontend-lyetoz9qe-safe-link-innovations.vercel.app",
                "https://slikworks-frontend-encyxagr1-safe-link-innovations.vercel.app",
            ])

        custom_origins = os.getenv("ALLOWED_ORIGINS", "")
        if custom_origins:
            origins.extend([o.strip() for o in custom_origins.split(",")])

        return origins

    ALLOWED_ORIGINS: List[str] = []

    # ==========================================================================
    # EXTERNAL SERVICE URLS — HAZOP and HARA backends
    # ==========================================================================
    @property
    def hazop_backend_url(self) -> str:
        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT
        if env == "local":
            return os.getenv("HAZOP_BACKEND_URL", "http://127.0.0.1:5003")
        elif env == "preview":
            return os.getenv("HAZOP_BACKEND_URL", "https://slikworks-hazop-backend-preview.up.railway.app")
        elif env == "production":
            return os.getenv("HAZOP_BACKEND_URL", "https://slikworks-hazop-backend-production.up.railway.app")
        return os.getenv("HAZOP_BACKEND_URL", "http://127.0.0.1:5003")

    @property
    def hara_backend_url(self) -> str:
        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT
        if env == "local":
            return os.getenv("HARA_BACKEND_URL", "http://127.0.0.1:5004")
        elif env == "preview":
            return os.getenv("HARA_BACKEND_URL", "https://slikworks-hara-backend-preview.up.railway.app")
        elif env == "production":
            return os.getenv("HARA_BACKEND_URL", "https://slikworks-hara-backend-production.up.railway.app")
        return os.getenv("HARA_BACKEND_URL", "http://127.0.0.1:5004")

    HAZOP_BACKEND_URL: str = ""
    HARA_BACKEND_URL:  str = ""

    # ==========================================================================
    # LLM CONFIGURATION
    # ==========================================================================
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
    LLM_MODEL:         str = os.getenv("LLM_MODEL", "claude-sonnet-4-20250514")

    class Config:
        env_file       = ".env"
        case_sensitive = True
        extra          = "allow"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.ALLOWED_ORIGINS   = self.allowed_origins
        self.HAZOP_BACKEND_URL = self.hazop_backend_url
        self.HARA_BACKEND_URL  = self.hara_backend_url

        env = self.RAILWAY_ENVIRONMENT or self.ENVIRONMENT
        print(f"Requirements Backend Configuration:")
        print(f"   Environment:       {env}")
        print(f"   MongoDB URI:       {self._mask_uri(self.MONGODB_URL)}")
        print(f"   Database:          {self.DATABASE_NAME}")
        print(f"   Service Port:      {self.SERVICE_PORT}")
        print(f"   CORS Origins:      {len(self.ALLOWED_ORIGINS)} configured")
        print(f"   HAZOP Backend URL: {self.HAZOP_BACKEND_URL}")
        print(f"   HARA Backend URL:  {self.HARA_BACKEND_URL}")

    @staticmethod
    def _mask_uri(uri: str) -> str:
        if "mongodb://" not in uri:
            return uri
        parts = uri.split("@")
        if len(parts) > 1:
            return f"mongodb://***@{parts[1]}"
        return "mongodb://localhost:27017"


settings = Settings()