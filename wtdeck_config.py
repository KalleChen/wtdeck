"""User preferences. Only explicit automatic roots may expand the cleanup scope."""
from dataclasses import dataclass
from pathlib import Path
import os


@dataclass(frozen=True)
class Settings:
    roots: tuple = None
    max_depth: int = 5
    auto_roots: tuple = None
    merged_after_hours: int = 72
    max_parallel: int = 3
    protected_branches: tuple = ()
    default_sort: str = "default"
    show_disk_usage: bool = True
    editor: str = ""
    docker: str = "auto"
    github: str = "auto"
    gitlab: str = "auto"
    rex: str = "auto"

    def automatic(self, default):
        return (default,) if self.auto_roots is None else self.auto_roots


def parse(data):
    sections = {
        "scan": {"roots", "max_depth"},
        "cleanup": {"auto_roots", "merged_after_hours", "max_parallel", "protected_branches"},
        "dashboard": {"default_sort", "show_disk_usage", "editor"},
        "integrations": {"docker", "github", "gitlab", "rex"},
    }
    ranges = {"max_depth": (0, 20), "max_parallel": (1, 12), "merged_after_hours": (0, 87600)}
    options = {}
    for section, fields in data.items():
        if section not in sections or not isinstance(fields, dict):
            raise ValueError(f"unknown section [{section}]")
        for key, value in fields.items():
            if key not in sections[section]:
                raise ValueError(f"unknown option {section}.{key}")
            if key in {"roots", "auto_roots", "protected_branches"}:
                if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                    raise ValueError(f"{key} requires a list of strings")
                if key != "protected_branches":
                    value = [Path(v).expanduser() for v in value]
                    if any(not p.is_absolute() or p == Path("/") or ".." in p.parts for p in value):
                        raise ValueError(f"{key} requires absolute paths or ~/ paths below /")
                value = tuple(dict.fromkeys(value))
            elif key in ranges:
                lo, hi = ranges[key]
                if type(value) is not int or not lo <= value <= hi:
                    raise ValueError(f"{key} must be an integer in {lo}..{hi}")
            elif key == "show_disk_usage":
                if type(value) is not bool:
                    raise ValueError(f"{key} requires true or false")
            elif not isinstance(value, str):
                raise ValueError(f"{key} requires a string")
            elif key == "default_sort" and value not in ("default", "last_active", "size"):
                raise ValueError("default_sort must be default, last_active or size")
            elif section == "integrations" and value not in ("auto", "off"):
                raise ValueError(f"{key} must be auto or off")
            options[key] = value
    return Settings(**options)


def load(path):
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Settings()
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            raise ValueError("config.toml needs Python 3.11+ or tomli") from None
    return parse(tomllib.loads(content))


CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "wtdeck/config.toml"
if not CONFIG.is_absolute():
    raise SystemExit("XDG_CONFIG_HOME must be absolute")
try:
    settings = load(CONFIG)
except (ValueError, OSError, RuntimeError) as error:
    raise SystemExit(f"Invalid {CONFIG}: {error}") from None
