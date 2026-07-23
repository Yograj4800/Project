from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from runtime_paths import (
    ALERT_LOG_PATH,
    API_LOG_PATH,
    ENGINE_LOG_PATH,
    ERROR_LOG_PATH,
    GUARDIAN_LOG_PATH,
    ensure_runtime_dirs,
)


LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5
LOG_FORMAT = "%(asctime)s.%(msecs)03d | %(name)s | %(levelname)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_CONFIGURED = False
_LOGGER_FILES = {
    "api": API_LOG_PATH,
    "engine": ENGINE_LOG_PATH,
    "guardian": GUARDIAN_LOG_PATH,
    "alerts": ALERT_LOG_PATH,
    "error": ERROR_LOG_PATH,
    "desktop": ERROR_LOG_PATH,
}


class SafeConsoleHandler(logging.StreamHandler):
    """Console handler that degrades gracefully on Windows cp1252 consoles."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except UnicodeEncodeError:
            try:
                msg = self.format(record)
                stream = self.stream
                encoding = getattr(stream, "encoding", None) or "utf-8"
                safe_msg = msg.encode(encoding, errors="backslashreplace").decode(
                    encoding, errors="ignore"
                )
                stream.write(safe_msg + self.terminator)
                self.flush()
            except Exception:
                self.handleError(record)


def _build_handler(path: Path, level: int) -> RotatingFileHandler:
    handler = RotatingFileHandler(
        path,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
    return handler


def configure_logging() -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return

    ensure_runtime_dirs()
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    console_exists = any(isinstance(h, logging.StreamHandler) for h in root_logger.handlers)
    if not console_exists:
        console_handler = SafeConsoleHandler()
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
        root_logger.addHandler(console_handler)

    for name, path in _LOGGER_FILES.items():
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.propagate = True
        if not any(
            isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == path
            for handler in logger.handlers
        ):
            logger.addHandler(_build_handler(path, logging.INFO))

    error_logger = logging.getLogger("error")
    if not any(
        isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == ERROR_LOG_PATH
        for handler in root_logger.handlers
    ):
        root_logger.addHandler(_build_handler(ERROR_LOG_PATH, logging.ERROR))

    _CONFIGURED = True
    error_logger.info("Desktop logging configured")


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    return logging.getLogger(name)


def shutdown_logging() -> None:
    logging.shutdown()
