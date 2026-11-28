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
