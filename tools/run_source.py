"""Run Backpost from a clone with a separate, reusable data folder."""
from __future__ import annotations

import argparse
import os
from pathlib import Path

import yaml

from backpost import app_settings, brand, config, frozen, playback


def prepare(profile: Path) -> Path:
    """Set up this process and its children only. Never adopt an unrelated data folder."""
    if playback.active():
        raise ValueError("Start a source run outside playback.")
    profile = profile.resolve()
    if profile.is_relative_to(frozen.REPO):
        raise ValueError("Choose a folder outside the source checkout.")
    data = profile / "data"
    backups = data / "backups"
    # The app uses LOCALAPPDATA for its state and USERNAME for its single-instance pipe.
    # The supervisor starts Python in the data folder, not in the clone.
    os.environ.update(LOCALAPPDATA=str(profile / "Local"),
                      USERNAME=os.environ.get("USERNAME", "user") + "-backpost-source",
                      PYTHONPATH=str(frozen.REPO), PYTHONSAFEPATH="1",
                      BACKPOST_SCHEMA_BACKUP_DIR=str(backups))
    path = data / "config.yaml"
    if not profile.exists() or not any(profile.iterdir()):
        data.mkdir(parents=True)
        with path.open("x", encoding="utf-8", newline="\n") as out:
            out.write(config.bootstrap_text())
            yaml.safe_dump({"data_dir": str(data), "backup_dir": str(backups), "backup": False}, out)
        problem = app_settings.save_data_root(data)
        if problem:
            raise OSError(problem)

    # Do not follow a redirected profile or let a missing configuration fall back to the clone.
    paths = (frozen.settings_path(), path, data / brand.DB_NAME, data / "logs", backups)
    if any(p.resolve() != p for p in paths) or frozen.settings_state() != ("ok", data):
        raise ValueError("Choose an empty folder or an existing Backpost source profile.")
    cfg = config.load(path)
    if Path(cfg.data_dir) != data or not cfg.backup_dir or Path(cfg.backup_dir) != backups:
        raise ValueError(f"Keep data_dir and backup_dir inside this source profile: {path}")
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path, help="a writable folder outside the checkout")
    args = parser.parse_args(argv)
    local = os.environ.get("LOCALAPPDATA")
    try:
        data = prepare(args.profile)
    except config.ConfigError:
        parser.error("Check the source profile’s config.yaml for invalid settings.")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Backpost source data: {data}", flush=True)
    from backpost import app
    from backpost.__main__ import main as backpost_main
    # Setup needs Epic's install list from before the redirect, not the source profile's empty list.
    app.EPIC_INSTALLS = app.epic_installs({"LOCALAPPDATA": local})
    return backpost_main(["app"])


if __name__ == "__main__":
    raise SystemExit(main())
