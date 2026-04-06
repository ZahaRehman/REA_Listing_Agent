import os
from dotenv import load_dotenv

# logger_utils is co-located in final_pipeline/
try:
    from logger_utils import get_logger
    logging, log_file_path = get_logger("pipeline")
except Exception:
    import logging as logging  # fallback

load_dotenv()

## SFTP SERVER
SFTP_SERVER = os.environ.get("SFTP_SERVER")
SFTP_USERNAME = os.environ.get("SFTP_USERNAME")
SFTP_PASSWORD = os.environ.get("SFTP_PASSWORD")

### SUPABASE — reads SUPABASE_SERVICE_ROLE_KEY (prod) with fallback to SUPABASE_KEY
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_KEY")
# Anon JWT for Edge Function calls
SUPABASE_ANON_KEY = os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_KEY")

## RESEND
RESEND_API_KEY = os.environ.get("RESEND_API_KEY")

## GCP / LLM
GCP_API_KEY = os.environ.get("GCP_API_KEY")
LLM_API_KEY = os.environ.get("LLM_API_KEY")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "google")
LLM_MODEL = os.environ.get("LLM_MODEL", "gemini-2.0-flash")