"""
src/utils/app_logger.py
Thread-safe in-memory ring buffer handler for application logging.
Captures logs across all multireport modules for live inspection and Web GUI download.
"""

import logging
from collections import deque
from typing import List


class AppLogBufferHandler(logging.Handler):
    """Stores the most recent N log records in an in-memory deque."""

    def __init__(self, capacity: int = 2500):
        super().__init__()
        self.buffer: deque[str] = deque(maxlen=capacity)
        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        self.setFormatter(formatter)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.buffer.append(msg)
        except Exception:
            self.handleError(record)

    def get_lines(self) -> List[str]:
        return list(self.buffer)

    def clear(self) -> None:
        self.buffer.clear()


# Global singleton instance attached to Python logging
app_log_handler = AppLogBufferHandler(capacity=2500)


def get_app_log_lines() -> List[str]:
    """Retrieves all buffered application log entries."""
    return app_log_handler.get_lines()


def set_app_log_level(level_name: str) -> None:
    """Dynamically adjusts the log verbosity level across multireport and root loggers."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    app_log_handler.setLevel(level)

    # Apply to multireport sub-loggers and root
    logging.getLogger("multireport").setLevel(level)
    logging.getLogger().setLevel(level)
