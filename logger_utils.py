import os
import glob
import logging
from datetime import datetime
from colorlog import ColoredFormatter
from typing import Tuple, Optional

def get_logger(name: Optional[str] = None, keep: int = 3) -> Tuple[logging.Logger, str]:
    """
    Configure and return a logger shared across modules.

    - Writes to a timestamped file in ./pipeline_logs
    - Colored console output
    - Keeps only the N most recent log files (default 3, including the new one)
    - Robust if called multiple times in the same process
    """
    os.makedirs("pipeline_logs", exist_ok=True)

    # 1) Housekeeping: keep only the last (keep-1) existing logs before creating the new one
    all_logs = sorted(
        glob.glob(os.path.join("pipeline_logs", "logfile_*.log")),
        key=lambda p: os.path.getmtime(p)
    )
    if keep < 1:
        keep = 1  # never keep less than 1 total (the one we're about to create)

    # keep-1 old files now; the new file will bring the total to `keep`
    to_delete = all_logs[:max(0, len(all_logs) - (keep - 1))]
    for path in to_delete:
        try:
            os.remove(path)
        except Exception as e:
            # Don't crash the app if cleanup fails
            print(f"Could not remove {path}: {e}")

    # 2) Create new logfile path
    timestamp = datetime.now().strftime('%Y%m%d')
    log_file_path = os.path.join("pipeline_logs", f'logfile_{timestamp}.log')

    # 3) Configure logger
    logger = logging.getLogger(name or __name__)
    logger.setLevel(logging.INFO)
    logger.propagate = False

    # --- Ensure exactly one FileHandler pointing to the new file ---
    # Close & remove any existing FileHandlers
    for h in list(logger.handlers):
        if isinstance(h, logging.FileHandler):
            try:
                h.flush()
                h.close()
            except Exception:
                pass
            logger.removeHandler(h)

    # Add the fresh FileHandler
    file_handler = logging.FileHandler(log_file_path, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)  # Allow DEBUG logs to be written to file
    file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # --- Ensure we have a colored console handler (only one) ---
    has_console = any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
                      for h in logger.handlers)
    if not has_console:
        console_handler = logging.StreamHandler()
        color_formatter = ColoredFormatter(
            "%(log_color)s%(asctime)s - %(levelname)-8s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
            log_colors={
                "DEBUG":    "cyan",
                "INFO":     "green",
                "WARNING":  "yellow",
                "ERROR":    "red",
                "CRITICAL": "red,bg_white",
            },
        )
        console_handler.setFormatter(color_formatter)
        logger.addHandler(console_handler)

    # 4) Wire agentic_pipeline.* to the same handlers so node logs appear in the
    #    same file and console stream as the main pipeline logger.
    ap_logger = logging.getLogger("agentic_pipeline")
    ap_logger.setLevel(logging.DEBUG)   # let individual handlers filter by level
    ap_logger.propagate = False         # don't double-log if root has handlers

    # Sync handlers: remove stale ones, add current file + console handlers
    for h in list(ap_logger.handlers):
        ap_logger.removeHandler(h)
    for h in logger.handlers:
        ap_logger.addHandler(h)

    return logger, log_file_path
