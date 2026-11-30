"""
src/config/manager.py
Manages two-tier configuration, schema reconciliation, and persistence.
Exclusively manages single monolithic master_config.json under /config/user/.
"""

import os
import json
import shutil
import logging
from pathlib import Path
from typing import Dict, Any, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[2]
logger = logging.getLogger("multireport.config.manager")


def _resolve_config_paths() -> Tuple[Path, Path]:
    """Resolves base blueprint and user persistent configuration paths."""
    if Path("/config").exists() and os.access("/config", os.W_OK):
        cfg_root = Path("/config")
        app_root = Path("/app")
    else:
        cfg_root = PROJECT_ROOT / "config"
        app_root = PROJECT_ROOT

    base_file = cfg_root / "base" / "base_config.json"
    if not base_file.exists():
        base_file = app_root / "src" / "config" / "defaults.json"

    user_file = cfg_root / "user" / "master_config.json"

    # Restore from migrated backup if present
    migrated_backup = user_file.with_suffix(".json.migrated")
    if not user_file.exists() and migrated_backup.exists():
        try:
            shutil.copy(str(migrated_backup), str(user_file))
            logger.info("Restored master_config.json from migrated backup.")
        except Exception as e:
            logger.warning(f"Could not restore migrated config: {e}")

    # Backward compatibility: migrate /config/master_config.json if present
    legacy_user_file = cfg_root / "master_config.json"
    if not user_file.exists() and legacy_user_file.exists():
        user_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy(str(legacy_user_file), str(user_file))
            logger.info("Copied legacy master_config.json into config/user/ directory.")
        except Exception as e:
            logger.warning(f"Could not migrate legacy config path: {e}")

    return base_file, user_file


BASE_FILE, USER_FILE = _resolve_config_paths()

from src.config.models import MasterConfig


class ConfigManager:
    """Manages two-tier configuration and safe additive reconciliation."""

    def __init__(self):
        self.is_first_run: bool = False
        self.config: MasterConfig = self.load()

    def _load_base_blueprint(self) -> Dict[str, Any]:
        """Loads the read-only base blueprint shipped with the application."""
        if BASE_FILE.exists():
            try:
                with open(BASE_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Error loading base template from {BASE_FILE}: {e}")
        return MasterConfig().model_dump()

    def _reconcile_dictionaries(self, user_dict: dict, base_dict: dict) -> bool:
        """Recursively reconciles user settings with base defaults additively."""
        modified = False
        for key, default_val in base_dict.items():
            if key not in user_dict:
                user_dict[key] = default_val
                modified = True
                logger.info(f"Reconciliation: Added new default parameter '{key}'.")
            elif isinstance(user_dict[key], dict) and isinstance(default_val, dict):
                sub_mod = self._reconcile_dictionaries(user_dict[key], default_val)
                if sub_mod:
                    modified = True
        return modified

    def load(self) -> MasterConfig:
        base_data = self._load_base_blueprint()

        if not USER_FILE.exists():
            logger.info(f"User config not found at {USER_FILE}. Initializing from base blueprint.")
            self.is_first_run = True
            self.config = MasterConfig.model_validate(base_data)
            self.save()
            return self.config

        try:
            with open(USER_FILE, "r", encoding="utf-8") as f:
                user_data = json.load(f)

            new_keys_added = self._reconcile_dictionaries(user_data, base_data)
            user_data["version"] = base_data.get("version", "5.0.0")

            self.config = MasterConfig.model_validate(user_data)

            if new_keys_added:
                self.save()

            to_addrs = self.config.notifications.to_addresses
            if not to_addrs or to_addrs == ["email@example.com"]:
                self.is_first_run = True

            logger.info("Successfully loaded and reconciled user configuration.")
            return self.config

        except Exception as e:
            logger.error(f"Failed to load {USER_FILE}, falling back to base template: {e}")
            self.config = MasterConfig.model_validate(base_data)
            return self.config

    def save(self) -> bool:
        """Atomically saves user configuration to config/user/master_config.json."""
        try:
            USER_FILE.parent.mkdir(parents=True, exist_ok=True)
            temp_json = USER_FILE.with_suffix(".tmp")
            with open(temp_json, "w", encoding="utf-8") as f:
                f.write(self.config.model_dump_json(indent=2))
            try:
                temp_json.replace(USER_FILE)
            except OSError:
                shutil.move(str(temp_json), str(USER_FILE))
            logger.info(f"Saved master configuration to {USER_FILE}")
            return True
        except Exception as e:
            logger.error(f"Save failed: {e}")
            return False
