from __future__ import annotations

import logging
import stat

from app.logging_config import OwnerOnlyRotatingFileHandler


def test_log_and_rotated_backups_are_owner_only(tmp_path):
    log_path = tmp_path / "vocotype.log"
    log_path.write_text("legacy\n", encoding="utf-8")
    log_path.chmod(0o644)

    handler = OwnerOnlyRotatingFileHandler(
        str(log_path),
        maxBytes=96,
        backupCount=2,
        encoding="utf-8",
    )
    logger = logging.Logger("privacy-test", level=logging.INFO)
    logger.addHandler(handler)
    try:
        for _ in range(8):
            logger.info("bounded metadata only")
        handler.flush()
    finally:
        handler.close()

    files = list(tmp_path.glob("vocotype.log*"))
    assert files
    assert any(path.name != "vocotype.log" for path in files)
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files)
