import os
import time
from dotenv import load_dotenv
from supabase import create_client, Client
from typing import Dict, Optional, Tuple

# Load environment variables
load_dotenv()

MASTER_SUPABASE_URL = os.getenv("MASTER_SUPABASE_URL") or os.getenv("SUPABASE_URL")
MASTER_SUPABASE_SERVICE_KEY = os.getenv("MASTER_SUPABASE_SERVICE_KEY") or os.getenv("SUPABASE_KEY")

if not MASTER_SUPABASE_URL or not MASTER_SUPABASE_SERVICE_KEY:
    raise ValueError("MASTER_SUPABASE_URL (or SUPABASE_URL) and MASTER_SUPABASE_SERVICE_KEY (or SUPABASE_KEY) must be set in the environment")

# Singleton Master Supabase Client
master_supabase: Client = create_client(MASTER_SUPABASE_URL, MASTER_SUPABASE_SERVICE_KEY)

CONFIG_CACHE_TTL = int(os.getenv("CONFIG_CACHE_TTL", "120"))  # 2 minutes
PROMPT_CACHE_TTL = int(os.getenv("PROMPT_CACHE_TTL", "120"))  # 2 minutes

class ClientDatabaseManager:
    """
    Manages tenant Supabase client connections dynamically and caches them
    plus short-TTL caches for client_configurations and Prompts.
    """
    _clients: Dict[str, Client] = {}
    _config_cache: Dict[str, Tuple[float, dict]] = {}
    _prompt_cache: Dict[str, Tuple[float, str]] = {}

    @classmethod
    def get_client(cls, client_id: str) -> Client:
        if client_id in cls._clients:
            return cls._clients[client_id]

        # Reuse cached config if available
        config = cls.get_client_config(client_id)
        supabase_url = config.get("supabase_url")
        supabase_service_key = config.get("supabase_service_key")

        if not supabase_url or not supabase_service_key:
            raise ValueError(f"Incomplete Supabase credentials for client_id: {client_id}")

        # Initialize tenant client and cache it
        client = create_client(supabase_url, supabase_service_key)
        cls._clients[client_id] = client
        return client

    @classmethod
    def get_client_config(cls, client_id: str, force_refresh: bool = False) -> dict:
        """
        Helper to fetch all configurations of a client from Master DB with short TTL cache.
        """
        now = time.monotonic()
        if not force_refresh:
            cached = cls._config_cache.get(client_id)
            if cached and now < cached[0]:
                return cached[1]

        res = master_supabase.table("client_configurations")\
            .select("*")\
            .eq("client_id", client_id)\
            .single()\
            .execute()
        
        if not res.data:
            raise ValueError(f"Client configuration not found for client_id: {client_id}")
        
        cls._config_cache[client_id] = (now + CONFIG_CACHE_TTL, res.data)
        return res.data

    @classmethod
    def get_prompt_text(cls, prompt_id, force_refresh: bool = False) -> str:
        """
        Fetches Prompt_Text from Master DB with short TTL cache.
        """
        key = str(prompt_id)
        now = time.monotonic()
        if not force_refresh:
            cached = cls._prompt_cache.get(key)
            if cached and now < cached[0]:
                return cached[1]

        res = master_supabase.table("Prompts").select("Prompt_Text").eq("id", prompt_id).single().execute()
        data = res.data or {}
        raw_prompt = data.get("Prompt_Text", "") or "" if isinstance(data, dict) else str(data)
        cls._prompt_cache[key] = (now + PROMPT_CACHE_TTL, str(raw_prompt))
        return str(raw_prompt)

    @classmethod
    def invalidate_cache(cls, client_id: Optional[str] = None) -> None:
        if client_id is None:
            cls._config_cache.clear()
            cls._prompt_cache.clear()
        else:
            cls._config_cache.pop(client_id, None)
