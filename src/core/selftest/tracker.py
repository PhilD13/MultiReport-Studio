import json
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional

logger = logging.getLogger("multireport.selftest.tracker")

TRACKING_FILE = Path("/config/selftest_history.json")


class TestHistoryTracker:
    """Persists test execution history and maintains the long-test rotation index."""

    def __init__(self, file_path: Path = TRACKING_FILE):
        self.file_path = file_path
        self.data: Dict[str, Any] = self._load()

    def _load(self) -> Dict[str, Any]:
        if self.file_path.exists():
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Error loading {self.file_path}: {e}")
        return {"rotation_index": 0, "drives": {}}

    def save(self):
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.file_path.with_suffix(".tmp")
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2)
            temp_path.replace(self.file_path)
        except Exception as e:
            logger.error(f"Error saving {self.file_path}: {e}")

    def get_rotation_index(self) -> int:
        return self.data.get("rotation_index", 0)

    def set_rotation_index(self, index: int):
        self.data["rotation_index"] = index
        self.save()

    def record_test(self, serial: str, test_type: str, status: str):
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if "drives" not in self.data:
            self.data["drives"] = {}
        if serial not in self.data["drives"]:
            self.data["drives"][serial] = {}

        self.data["drives"][serial][f"last_{test_type}_test"] = now_str
        self.data["drives"][serial][f"last_{test_type}_status"] = status
        self.save()
