#!/usr/bin/env python3
"""Shared Windows helpers: hide console windows of background child processes."""

import os
import subprocess

# When the desktop app (windowed exe) spawns g++, python children, taskkill etc.,
# Windows would otherwise flash a black console window for each call.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
HIDDEN_CREATIONFLAGS = CREATE_NO_WINDOW


def hidden_kwargs():
    """Return subprocess keyword arguments that suppress console windows."""
    return {"creationflags": HIDDEN_CREATIONFLAGS}
