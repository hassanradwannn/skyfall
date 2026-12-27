"""Resolve registered Windows browser names to the executable that accepts a URL."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path


def browser_executable(name: str) -> str | None:
    import winreg

    def registered_value(root, key: str) -> str:
        try:
            with winreg.OpenKey(root, key) as entry:
                value, _ = winreg.QueryValueEx(entry, "")
        except OSError:
            return ""
        return os.path.expandvars(value) if isinstance(value, str) else ""

    def executable(value: str) -> str | None:
        path = Path(value.strip('" '))
        if path.is_absolute() and path.suffix.casefold() == ".exe" and path.is_file():
            return str(path)
        return None

    name = name.strip()
    if not name or any(char in name for char in '\\/:'):
        return None
    filename = name if name.casefold().endswith(".exe") else f"{name}.exe"
    roots = (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE)
    for root in roots:
        app_path = registered_value(root, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{filename}")
        if path := executable(app_path):
            return path

    clients = r"Software\Clients\StartMenuInternet"
    for root in roots:
        try:
            with winreg.OpenKey(root, clients) as key:
                installed = [winreg.EnumKey(key, index) for index in range(winreg.QueryInfoKey(key)[0])]
        except OSError:
            continue
        for entry in installed:
            key_path = f"{clients}\\{entry}"
            if name.casefold() not in (entry.casefold(), registered_value(root, key_path).casefold()):
                continue
            command = registered_value(root, rf"{key_path}\shell\open\command")
            match = re.match(r'^\s*(?:"([^"]+)"|(.+?\.exe))(?=\s|$)', command, flags=re.I)
            if match and (path := executable(match[1] or match[2])):
                return path
    return executable(shutil.which(filename) or "")
