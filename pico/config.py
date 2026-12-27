from __future__ import annotations

import logging
import os
import re

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
# DEBUG is intentional opt-in: third-party clients (websockets) log request
# headers, including ``Authorization: Bearer ...``, at DEBUG.
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

_BEARER_RE = re.compile(
    r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?bearer\s+)([^\s\"',}]+)"
)
_SENSITIVE_LOGGER_NAMES = ("websockets", "websockets.client", "websockets.server")


class _RedactBearerFilter(logging.Filter):
    """Defense-in-depth redaction for bearer credentials in log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        redacted = _BEARER_RE.sub(r"\1[redacted]", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def setup_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", LOG_LEVEL).upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # Keep upstream client debug records (which include Authorization headers)
    # out of production logs even when LOG_LEVEL=DEBUG is explicitly requested.
    for name in _SENSITIVE_LOGGER_NAMES:
        logging.getLogger(name).setLevel(logging.WARNING)
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(item, _RedactBearerFilter) for item in handler.filters):
            handler.addFilter(_RedactBearerFilter())


# ---------------------------------------------------------------------------
# Default config
# ---------------------------------------------------------------------------
DISP_W = 240
DISP_H = 240
APP_DIR = os.path.dirname(os.path.abspath(__file__))
ICON_PATH = os.path.join(APP_DIR, "img", "icon.png")

# ---------------------------------------------------------------------------
# SPI LCD (ST7789)
# ---------------------------------------------------------------------------
SPI_PORT = 4
SPI_DC = "A28"
SPI_RST = "A27"
SPI_BACKLIGHT = "A19"
SPI_SPEED_HZ = 50_000_000
SPI_ROTATION = 180

# ---------------------------------------------------------------------------
# GPIO
# ---------------------------------------------------------------------------
KEY_GPIO = 504
BACK_KEY_GPIO = 509
LED_ON_GPIO = 495
LED_OFF_GPIO = 498
KEY_ACTIVE_LOW = False
KEY_DEBOUNCE_MS = 50

# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------
FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
FONT_NAME = "sourcehansans"
FONT_SIZE = 17
FONT_NAME_LARGE = "sourcehansans20"
FONT_SIZE_LARGE = 20

# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------
SAMPLE_RATE = 16000
AUDIO_CHANNELS = 1
RECORDER_VOLUME = 100

# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------
AGENT_TIMEOUT = 120.0

# ---------------------------------------------------------------------------
# UI layout
# ---------------------------------------------------------------------------
LINE_H = 24        # Line height
TEXT_MARGIN = 8     # Left/right text margin
MAX_TEXT_W = DISP_W - TEXT_MARGIN * 2   # Max pixel width per line
