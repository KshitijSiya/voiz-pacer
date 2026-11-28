"""C7: DPDP Act. Logs must not carry borrower name, mobile number or amount due."""
import asyncio
import logging
import re

from pacer.logging_utils import setup_logging
from tests.fakes import borrower, make_env

PHONE_RE = re.compile(r"(?<!\d)[6-9]\d{9}(?!\d)")  # same pattern sim/report.py audits


def test_dispatcher_logs_contain_no_borrower_pii(tmp_path):
    log_path = tmp_path / "pacer.log"
    setup_logging(str(log_path))
    try:
        async def go():
            for mode in ("ok", "fail"):
                env = make_env([borrower(1)], mode=mode)
                await env.dispatcher.handle(env.item(1))
        asyncio.run(go())
    finally:
        for h in logging.getLogger("pacer").handlers:
            h.close()
        logging.getLogger("pacer").handlers.clear()

    text = log_path.read_text()
    assert "borrower=1" in text  # still traceable by id
    assert not PHONE_RE.search(text)
    assert "Testname1" not in text
    assert "54321" not in text


def test_formatter_redacts_numbers_that_slip_into_messages_and_tracebacks(tmp_path):
    """Safety net: vendor error text or a traceback may quote a number we didn't put there on purpose."""
    log_path = tmp_path / "pacer.log"
    log = setup_logging(str(log_path))
    try:
        log.warning("vendor said: 503 for 9876512345 / +91 98765 12345 / 09876512345")
        try:
            raise RuntimeError("callee 9123456789 unreachable")
        except RuntimeError:
            log.exception("dial crashed borrower=7")
    finally:
        for h in logging.getLogger("pacer").handlers:
            h.close()
        logging.getLogger("pacer").handlers.clear()
    text = log_path.read_text()
    assert not PHONE_RE.search(text)
    assert "borrower=7" in text and "<phone>" in text
