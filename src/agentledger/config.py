"""File locations and user configuration.

The config file is INI text::

    [agentledger]
    local_name = laptop
    store_text = yes
    auto_sync_minutes = 10
    full_read_days = 1
    claude_plan_minutes = 0
    antigravity_plan_minutes = 0

    [machine:buildbox]
    ssh = buildbox

    [price:some-model-id-prefix]
    input = 1.0
    output = 5.0
    cache_read = 0.1
    cache_write = 1.25
"""
from __future__ import annotations

import configparser
import math
import os
import re
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Mapping, Optional

APP = "agentledger"
_MACHINE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
PRICE_KEYS = (
    "input", "output", "cache_read", "cache_write", "cache_write_1h",
    "long_over", "long_in_mult", "long_out_mult", "fast_mult",
)
# No price or factor comes near these. A larger number would make a cost that no report can show.
PRICE_MAX = 1e6
LONG_OVER_MAX = 1e12


@dataclass(frozen=True)
class Paths:
    """Where the store and the config file live."""

    data_dir: Path
    config_file: Path
    db_file: Path


@dataclass
class Config:
    """User configuration. ``machines`` maps a machine name to its ssh target."""

    local_name: str
    store_text: bool = True
    auto_sync_minutes: int = 10
    full_read_days: int = 1  # every file is read again after this many days; 0: never
    claude_plan_minutes: int = 0  # how often Claude Code is asked for a new plan reading; 0: never
    antigravity_plan_minutes: int = 0  # the same for Antigravity
    plan_notifications: bool = False  # the dashboard server tells when a limit is tight or about to expire (macOS)
    machines: Dict[str, str] = field(default_factory=dict)
    prices: Dict[str, Dict[str, float]] = field(default_factory=dict)


def paths() -> Paths:
    """Return the file locations. ``AGENTLEDGER_HOME`` puts everything in one folder."""
    home = os.environ.get("AGENTLEDGER_HOME")
    if home:
        base = Path(home).expanduser()
        return Paths(base, base / "config.ini", base / "ledger.db")
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP
    conf = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP
    return Paths(data, conf / "config.ini", data / "ledger.db")


def check_machine(name: str, target: str) -> None:
    """Raise ValueError unless ``name`` and ``target`` are safe to store and to pass to ssh."""
    if not _MACHINE_NAME.fullmatch(name) or name.lower().startswith("mirror"):
        raise ValueError("machine name must be letters, digits, '_', '.', '-' and must not start with 'mirror'")
    if not target or target.startswith("-") or any(c.isspace() for c in target):
        raise ValueError("ssh target must not be empty, start with '-' or contain spaces")


def check_price_prefix(prefix: str) -> None:
    """Raise ValueError unless ``prefix`` is safe to use in the name of a config section."""
    if not prefix or prefix != prefix.strip() or not prefix.isprintable() or any(c in "[]" for c in prefix):
        raise ValueError("model id prefix must not be empty, start or end with a space, or contain brackets, "
                         "line breaks or control characters")


def check_price_value(key: str, value: object) -> None:
    """Raise ValueError unless ``value`` can be the price key ``key``."""
    most = LONG_OVER_MAX if key == "long_over" else PRICE_MAX
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not 0 <= value <= most):
        raise ValueError("%s must be a number from 0 to %s" % (key, format(int(most), ",")))


def _parser(config_file: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    if config_file.exists():
        parser.read(config_file, encoding="utf-8")
    return parser


def load(config_file: Optional[Path] = None) -> Config:
    """Read the config file. A missing file gives the defaults."""
    parser = _parser(config_file or paths().config_file)
    main = parser[APP] if parser.has_section(APP) else {}
    cfg = Config(local_name=main.get("local_name") or default_name())
    cfg.store_text = str(main.get("store_text", "yes")).strip().lower() not in ("no", "false", "0", "off")
    cfg.auto_sync_minutes = _whole(main.get("auto_sync_minutes"), 10)
    cfg.full_read_days = max(0, _whole(main.get("full_read_days"), 1))
    cfg.claude_plan_minutes = max(0, _whole(main.get("claude_plan_minutes"), 0))
    cfg.antigravity_plan_minutes = max(0, _whole(main.get("antigravity_plan_minutes"), 0))
    cfg.plan_notifications = str(main.get("plan_notifications", "no")).strip().lower() in ("yes", "true", "1", "on")
    for section in parser.sections():
        if section.startswith("machine:"):
            name, target = section[len("machine:"):], parser[section].get("ssh", "")
            check_machine(name, target)
            cfg.machines[name] = target
        elif section.startswith("price:"):
            values = {}
            for key in PRICE_KEYS:
                if key in parser[section]:
                    values[key] = float(parser[section][key])
            cfg.prices[section[len("price:"):]] = values
    return cfg


def default_name() -> str:
    """The name of this machine when the config gives none.

    On macOS the host name can follow the network, and a new name would be a new machine in the store. So the name
    that the user gave the computer is taken there.
    """
    if sys.platform == "darwin":
        try:
            done = subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            done = None
        name = done.stdout.decode("utf-8", "replace").strip() if done is not None and done.returncode == 0 else ""
        if _MACHINE_NAME.fullmatch(name):
            return name
    return socket.gethostname().split(".")[0] or "local"


def _whole(value: Optional[str], default: int) -> int:
    try:
        return default if value is None else int(value)
    except ValueError:
        return default


def _write(parser: configparser.ConfigParser, config_file: Path) -> None:
    """Write the config for the user only: it names the machines that the user can reach."""
    config_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(os.open(str(config_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w",
              encoding="utf-8") as handle:
        os.chmod(str(config_file), 0o600)  # a file of an older version can be readable by others
        parser.write(handle)


def add_machine(name: str, target: str, config_file: Optional[Path] = None) -> None:
    """Add or replace a remote machine in the config file."""
    check_machine(name, target)
    config_file = config_file or paths().config_file
    parser = _parser(config_file)
    section = "machine:" + name
    if not parser.has_section(section):
        parser.add_section(section)
    parser[section]["ssh"] = target
    _write(parser, config_file)


def remove_machine(name: str, config_file: Optional[Path] = None) -> bool:
    """Remove a remote machine from the config file. Return False when it was not there."""
    config_file = config_file or paths().config_file
    parser = _parser(config_file)
    if not parser.remove_section("machine:" + name):
        return False
    _write(parser, config_file)
    return True


def set_price(prefix: str, values: Mapping[str, float], config_file: Optional[Path] = None) -> None:
    """Write one ``[price:PREFIX]`` section. A section that is there is replaced, also the keys not in ``values``."""
    check_price_prefix(prefix)
    for key, value in values.items():
        if key not in PRICE_KEYS:
            raise ValueError("unknown price key %r" % key)
        check_price_value(key, value)
    if not values:
        raise ValueError("no price given")
    config_file = config_file or paths().config_file
    parser = _parser(config_file)
    section = "price:" + prefix
    parser.remove_section(section)
    parser.add_section(section)
    for key in PRICE_KEYS:
        if key in values:
            parser[section][key] = repr(float(values[key]))
    _write(parser, config_file)


def remove_price(prefix: str, config_file: Optional[Path] = None) -> bool:
    """Remove a ``[price:PREFIX]`` section from the config file. Return False when it was not there."""
    config_file = config_file or paths().config_file
    parser = _parser(config_file)
    if not parser.remove_section("price:" + prefix):
        return False
    _write(parser, config_file)
    return True
