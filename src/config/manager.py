"""
src/config/manager.py
Manages two-tier configuration, schema reconciliation, and persistence.
Exclusively manages single monolithic master_config.json under /config/user/
with automated .bak snapshots and corrupted JSON failover recovery.
"""

import os
import json
import time
import shutil
import logging
from pathlib import Path
from typing import Dict, Any, Tuple, Optional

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


DEFAULT_BASE_FILE, DEFAULT_USER_FILE = _resolve_config_paths()

from src.config.models import MasterConfig


class ConfigManager:
    """Manages two-tier configuration, safe additive reconciliation, and .bak recovery."""

    def __init__(
        self,
        user_file: Optional[Path] = None,
        base_file: Optional[Path] = None,
    ):
        self.user_file: Path = user_file or DEFAULT_USER_FILE
        self.base_file: Path = base_file or DEFAULT_BASE_FILE
        self.bak_file: Path = self.user_file.with_suffix(".json.bak")
        self.is_first_run: bool = False
        self.config: MasterConfig = self.load()

    def _load_base_blueprint(self) -> Dict[str, Any]:
        """Loads the read-only base blueprint shipped with the application."""
        if self.base_file.exists():
            try:
                with open(self.base_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Error loading base template from {self.base_file}: {e}")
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
        """Loads, reconciles, and validates user configuration with automatic .bak recovery."""
        base_data = self._load_base_blueprint()

        if not self.user_file.exists():
            # Check if a .bak exists (in case user_file was accidentally deleted)
            if self.bak_file.exists():
                try:
                    shutil.copy(str(self.bak_file), str(self.user_file))
                    logger.warning("Restored master_config.json from existing .bak file.")
                except Exception as e:
                    logger.error(f"Failed to restore from .bak file: {e}")

        if not self.user_file.exists():
            logger.info(f"User config not found at {self.user_file}. Initializing from base blueprint.")
            self.is_first_run = True
            self.config = MasterConfig.model_validate(base_data)
            self.save()
            return self.config

        user_data = None
        try:
            with open(self.user_file, "r", encoding="utf-8") as f:
                user_data = json.load(f)
        except (json.JSONDecodeError, OSError) as decode_err:
            logger.error(f"Syntax error reading {self.user_file}: {decode_err}")
            # Quarantine the corrupted file so user changes are not permanently lost
            corrupt_target = self.user_file.with_name(
                f"{self.user_file.stem}_corrupted_{int(time.time())}.json"
            )
            try:
                shutil.copy(str(self.user_file), str(corrupt_target))
                logger.warning(f"Quarantined corrupted configuration to {corrupt_target}")
            except Exception:
                pass

            # Attempt recovery from .bak file
            if self.bak_file.exists():
                try:
                    with open(self.bak_file, "r", encoding="utf-8") as f:
                        user_data = json.load(f)
                    logger.warning(f"Successfully recovered configuration from backup: {self.bak_file}")
                except Exception as bak_err:
                    logger.error(f"Backup file {self.bak_file} also invalid: {bak_err}")

            if user_data is None:
                logger.warning("Falling back to base blueprint defaults.")
                user_data = base_data

        try:
            system = user_data.get("system")
            migrated_test_schedule = isinstance(system, dict) and "automatic_tests_enabled" not in system
            if migrated_test_schedule:
                system["automatic_tests_enabled"] = system.get("schedule_mode", "Daily") != "Disabled"
            new_keys_added = self._reconcile_dictionaries(user_data, base_data) or migrated_test_schedule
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
            logger.error(f"Failed to validate config model, falling back to base template: {e}")
            self.config = MasterConfig.model_validate(base_data)
            return self.config

    def save(self) -> bool:
        """Atomically saves configuration to master_config.json with .bak snapshotting."""
        try:
            self.user_file.parent.mkdir(parents=True, exist_ok=True)

            # Snapshot existing good configuration to .bak prior to replacing
            if self.user_file.exists():
                try:
                    shutil.copy(str(self.user_file), str(self.bak_file))
                except Exception as e:
                    logger.debug(f"Could not create .bak file: {e}")

            temp_json = self.user_file.with_suffix(".tmp")
            with open(temp_json, "w", encoding="utf-8") as f:
                f.write(self.config.model_dump_json(indent=2))
            try:
                temp_json.replace(self.user_file)
            except OSError:
                shutil.move(str(temp_json), str(self.user_file))
            logger.info(f"Saved master configuration to {self.user_file}")
            return True
        except Exception as e:
            logger.error(f"Save failed: {e}")
            return False
