import os
import json
import logging
from pathlib import Path
from typing import Dict, Any, Optional

from src.config.models import MasterConfig
from src.config.bridge import ConfigBridge

logger = logging.getLogger("multireport.config.manager")

DEFAULTS_FILE = Path("/app/src/config/defaults.json")
CONFIG_FILE = Path(os.getenv("CONFIG_FILE", "/config/master_config.json"))
LEGACY_FILE = Path("/app/legacy/multi_report_config.txt")


class ConfigManager:
    def __init__(self):
        self.is_first_run: bool = False
        self.config: MasterConfig = self.load()
        # Ensure Bash file exists on startup
        ConfigBridge.sync_to_file(self.config, str(LEGACY_FILE))

    def _load_defaults_dict(self) -> Dict[str, Any]:
        if DEFAULTS_FILE.exists():
            try:
                with open(DEFAULTS_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Error loading defaults from {DEFAULTS_FILE}: {e}")
        return MasterConfig().model_dump()

    def _deep_merge_missing(self, target: dict, source: dict):
        """Additively merges new keys from source into target without overwriting user data."""
        for k, v in source.items():
            if k not in target:
                target[k] = v
            elif isinstance(target[k], dict) and isinstance(v, dict):
                self._deep_merge_missing(target[k], v)

    def load(self) -> MasterConfig:
        defaults_data = self._load_defaults_dict()

        if not CONFIG_FILE.exists():
            logger.info(f"{CONFIG_FILE} not found. Initializing from defaults blueprint.")
            self.is_first_run = True
            self.config = MasterConfig.model_validate(defaults_data)
            self.save()
            return self.config

        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                user_data = json.load(f)

            # Smart additive merge for schema updates
            self._deep_merge_missing(user_data, defaults_data)
            user_data["version"] = defaults_data.get("version", "4.0.0")

            self.config = MasterConfig.model_validate(user_data)

            # Check if email is still default placeholder
            to_addrs = self.config.notifications.to_addresses
            if not to_addrs or to_addrs == ["email@example.com"]:
                self.is_first_run = True

            logger.info("Successfully loaded MasterConfig.")
            return self.config

        except Exception as e:
            logger.error(f"Failed to load {CONFIG_FILE}, falling back to defaults: {e}")
            self.config = MasterConfig.model_validate(defaults_data)
            return self.config

    def save(self) -> bool:
        """Atomically saves MasterConfig to /config and syncs legacy multi_report_config.txt."""
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            temp_json = CONFIG_FILE.with_suffix(".tmp")
            with open(temp_json, "w", encoding="utf-8") as f:
                f.write(self.config.model_dump_json(indent=2))
            temp_json.replace(CONFIG_FILE)

            # Sync legacy Bash file
            ConfigBridge.sync_to_file(self.config, str(LEGACY_FILE))
            logger.info(f"Saved configuration to {CONFIG_FILE} and synced {LEGACY_FILE}")
            return True
        except Exception as e:
            logger.error(f"Save failed: {e}")
            return False

    def export_legacy_environment(self) -> Dict[str, str]:
        return {
            "MR_SIMULATOR_MODE": "1" if self.config.system.simulator_mode else "0",
            "MR_REPORT_DIR": self.config.system.report_output_directory,
            "MR_EMAIL_ENABLED": "1" if self.config.notifications.email_enabled else "0",
            "MR_TO_ADDR": ",".join(self.config.notifications.to_addresses),
        }
