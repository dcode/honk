"""Per-model credit weights, normally read from the gateway's ``GET /v1/models`` (#24).

Each model entry may carry ``credit_weights: {input, output}``, plus ``lane``, ``pool``
and ``capabilities``. Lookup order for a model's weights:

1. ``[proxy.multipliers]`` entry for the model (config wins);
2. the gateway's listing (cached on disk so a restart doesn't start blind);
3. ``[proxy.multipliers] default``;
4. the highest weights seen in the listing (conservative), else ``(1, 1)``.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

log = logging.getLogger(__name__)

REFRESH_SECONDS = 60 * 60


@dataclass(frozen=True, slots=True)
class ModelInfo:
    id: str
    input_weight: int
    output_weight: int
    lane: str | None = None
    pool: str | None = None
    tools: bool | None = None


def parse_models(listing: object) -> dict[str, ModelInfo]:
    """Models with credit weights from an OpenAI-style ``{"data": [...]}`` listing."""
    if not isinstance(listing, dict):
        return {}
    out: dict[str, ModelInfo] = {}
    entries: list[object] = cast("dict[str, Any]", listing).get("data") or []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        e = cast("dict[str, Any]", entry)
        weights = e.get("credit_weights")
        model_id = e.get("id")
        if not isinstance(model_id, str) or not isinstance(weights, dict):
            continue
        w = cast("dict[str, Any]", weights)
        inp, outp = w.get("input"), w.get("output")
        if not isinstance(inp, int | float) or not isinstance(outp, int | float):
            continue
        caps = e.get("capabilities")
        tools = cast("dict[str, Any]", caps).get("tools") if isinstance(caps, dict) else None
        out[model_id] = ModelInfo(
            model_id,
            math.ceil(inp),
            math.ceil(outp),
            e.get("lane") if isinstance(e.get("lane"), str) else None,
            e.get("pool") if isinstance(e.get("pool"), str) else None,
            tools if isinstance(tools, bool) else None,
        )
    return out


def credits_for(weights: tuple[int, int], input_tokens: int, output_tokens: int) -> int:
    return weights[0] * input_tokens + weights[1] * output_tokens


class ModelCatalog:
    def __init__(
        self,
        overrides: Mapping[str, tuple[int, int]],
        cache_path: Path | None,
        clock: Callable[[], float],
    ) -> None:
        self.overrides = dict(overrides)
        self.cache_path = cache_path
        self.clock = clock
        self.models: dict[str, ModelInfo] = {}
        self.fetched_at = 0.0
        self._load_cache()

    def _load_cache(self) -> None:
        if self.cache_path is None:
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            self.models = {m["id"]: ModelInfo(**m) for m in data["models"]}
            self.fetched_at = float(data["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            self.models, self.fetched_at = {}, 0.0

    def update(self, listing: object) -> int:
        """Take a fresh ``/v1/models`` listing; returns how many models had weights."""
        models = parse_models(listing)
        if not models:
            return 0
        self.models = models
        self.fetched_at = self.clock()
        if self.cache_path is not None:
            try:
                self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                payload = {
                    "fetched_at": self.fetched_at,
                    "models": [asdict(m) for m in models.values()],
                }
                self.cache_path.write_text(json.dumps(payload), encoding="utf-8")
            except OSError:
                log.warning("could not write model cache %s", self.cache_path)
        return len(models)

    def stale(self) -> bool:
        """True when weights were never loaded, or the listing is over an hour old."""
        return not self.models or self.clock() - self.fetched_at > REFRESH_SECONDS

    def knows(self, model: str | None) -> bool:
        return model is not None and (model in self.overrides or model in self.models)

    def weights(self, model: str | None) -> tuple[int, int]:
        if model is not None:
            if model in self.overrides:
                return self.overrides[model]
            if model in self.models:
                m = self.models[model]
                return (m.input_weight, m.output_weight)
        if "default" in self.overrides:
            return self.overrides["default"]
        if self.models:
            return (
                max(m.input_weight for m in self.models.values()),
                max(m.output_weight for m in self.models.values()),
            )
        return (1, 1)
