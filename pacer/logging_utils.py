import logging
import os
import re

# Indian mobile numbers, with or without +91 / 0 prefix. Log lines identify borrowers by id only;
# this is a safety net for anything that slips through (vendor error text, tracebacks).
_PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?|0)?[6-9]\d{9}(?!\d)")


def redact(text: str) -> str:
    return _PHONE.sub("<phone>", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(path: str = "logs/pacer.log") -> logging.Logger:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    logger = logging.getLogger("pacer")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    fh = logging.FileHandler(path, mode="w")
    fh.setFormatter(RedactingFormatter("%(levelname)s %(name)s %(message)s"))
    logger.addHandler(fh)
    logger.propagate = False
    return logger
