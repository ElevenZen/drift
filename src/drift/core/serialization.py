"""Core JSON serialization helpers and base model."""

import json
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Dict

from ..utils.path_utils import as_posix, check_is_absolute_path


def assert_valid_drift_root(drift_root: Any, model_name: str) -> None:
    """Validates that a model's required drift_root field is a strictly absolute Path."""
    if not isinstance(drift_root, Path):
        raise TypeError(f"{model_name}.drift_root must be a Path instance, got {type(drift_root).__name__}.")
    if not check_is_absolute_path(drift_root):
        raise ValueError(f"{model_name}.drift_root '{drift_root.as_posix()}' must be an absolute path.")


def serialize_for_json(obj: Any) -> Any:
    """Recursively converts Dataclasses, Paths, Enums, and Sets into standard JSON primitives."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict) and not isinstance(obj, type):
        return obj.to_dict()
    if isinstance(obj, Path):
        return obj.as_posix()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, (list, tuple, set)):
        return [serialize_for_json(item) for item in obj]
    if isinstance(obj, dict):
        return {as_posix(k): serialize_for_json(v) for k, v in obj.items()}
    if is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: serialize_for_json(getattr(obj, f.name))
            for f in fields(obj)
            if f.metadata.get("serialize", True)
        }
    if isinstance(obj, Exception):
        return str(obj) or type(obj).__name__
    return str(obj)



@dataclass
class SerializableModel:
    """Base dataclass providing automatic dictionary and JSON serialization."""

    def to_dict(self) -> Dict[str, Any]:
        """Converts model to a JSON-serializable dictionary, omitting fields marked serialize=False."""
        return {
            f.name: serialize_for_json(getattr(self, f.name))
            for f in fields(self)
            if f.metadata.get("serialize", True)
        }

    def to_json(self, indent: int = 2) -> str:
        """Serializes model to a formatted JSON string."""
        return json.dumps(self.to_dict(), indent=indent)
