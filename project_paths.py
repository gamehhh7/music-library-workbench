"""Installed resources are relative to the executable; user state is separate."""
from pathlib import Path
import os
import sys


def resource_root():
    if getattr(sys, 'frozen', False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def state_root():
    override = os.environ.get('MOVPKG_STATE_DIR')
    if override:
        return Path(override).expanduser().resolve()
    return Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData/Local')) / 'MovpkgMusic'


def default_export():
    return Path.home() / 'Music' / 'MovpkgMusic Exports'
