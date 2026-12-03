"""Choices the user makes in the dashboard that should survive a restart (state.json, not committed):
which agent sits in the manager seat, which model each agent uses, which models failed."""
import json

import config

DEFAULT = {"manager": "claude", "models": {}, "unavailable": {}, "model_lists": {}}


def load() -> dict:
    try:
        data = json.loads(config.STATE_PATH.read_text())
    except (OSError, ValueError):
        data = {}
    return {**DEFAULT, **data}


def save(state: dict):
    config.STATE_PATH.write_text(json.dumps(state, indent=2))
