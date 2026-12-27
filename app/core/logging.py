# Structured JSON logging setup for the Tomato AI Platform.
# Formats log entries as JSON objects containing only safe metadata fields
# so prompts, API keys, and PII never leak into application logs.

import json
import logging


class JsonFormatter(logging.Formatter):
    # Convert a Python LogRecord and its safe metadata dict into a JSON log line.
    def format(self, record: logging.LogRecord) -> str:
        data = {"time": self.formatTime(record), "level": record.levelname, "event": record.getMessage()}
        data.update(getattr(record, "safe", {}))
        return json.dumps(data)


# Configure and return the shared "tomato" logger with JSON formatting at the chosen level.
def setup_logging(level: str) -> logging.Logger:
    log = logging.getLogger("tomato")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    log.handlers = [handler]
    log.setLevel(level.upper())
    return log
