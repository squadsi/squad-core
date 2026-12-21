"""Structured logging for Squad."""

import logging
import sys
from datetime import datetime


class StructuredFormatter(logging.Formatter):
    def format(self, record):
        ts = datetime.utcnow().strftime("%H:%M:%S")
        lvl = record.levelname[0]
        mod = record.name.split(".")[-1][:12]
        return f"[{ts}] {lvl} {mod:12} | {record.getMessage()}"


_loggers = {}

def get_logger(name):
    if name in _loggers:
        return _loggers[name]
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(StructuredFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
    _loggers[name] = logger
    return logger

log = get_logger("squadcode")

def debug(msg, **kw): log.debug(msg)
def info(msg, **kw): log.info(msg)
def warn(msg, **kw): log.warning(msg)
def error(msg, **kw): log.error(msg)
