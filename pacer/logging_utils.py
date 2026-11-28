import logging
import os
import re
import sys
from typing import Optional

# Indian mobile numbers, with or without +91 / 0 prefix. Log lines identify borrowers by id only;
# this is a safety net for anything that slips through (vendor error text, tracebacks).
_PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{9}(?!\d)")


def redact(text: str) -> str:
    return _PHONE.sub("<phone>", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(path: Optional[str] = "logs/pacer.log") -> logging.Logger:
    """path=None logs to stdout (the container: read-only filesystem, awslogs ships stdout)."""
    logger = logging.getLogger("pacer")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    if path:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fh = logging.FileHandler(path, mode="w")
    else:
        fh = logging.StreamHandler(sys.stdout)
    fh.setFormatter(RedactingFormatter("%(levelname)s %(name)s %(message)s"))
    logger.addHandler(fh)
    logger.propagate = False
    return logger
