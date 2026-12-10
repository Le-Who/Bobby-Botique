"""Offline replay of local timezone selection using the packaged GeoNames catalog only."""

import asyncio
import hashlib
import json
import math
import os
import random
import statistics
from datetime import UTC, datetime
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from app.handlers import horoscope_subscription as subscription
from app.natal.city_catalog import _catalog, nearest_city_timezone


class ReplayDate(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 15, 12, tzinfo=UTC).astimezone(tz)


async def replay_subscription(lat, lon):
    replies = []

    async def delete():
        replies.append("deleted")

    async def reply_text(text, **kwargs):
        replies.append((text, kwargs["reply_markup"].to_dict()))
        return SimpleNamespace(delete=delete)

    update = SimpleNamespace(
        message=SimpleNamespace(location=SimpleNamespace(latitude=lat, longitude=lon), reply_text=reply_text)
    )
    context = SimpleNamespace(user_data={"horo_sign": "aries"})
    state = await subscription.on_tz_location(update, context)
    return state, context.user_data["horo_utc_offset"], replies


async def main():
    if os.environ.get("NATAL_CITY_OVERRIDES_PATH"):
        raise SystemExit("Unset NATAL_CITY_OVERRIDES_PATH to measure only the packaged catalog.")
    start = perf_counter_ns()
    catalog = _catalog()
    print(json.dumps({"cities": len(catalog._cities), "catalog_ms": (perf_counter_ns() - start) / 1e6}), flush=True)
    rng = random.Random(19315)
    points = [
        (
            max(-90, min(90, c.latitude + rng.uniform(-0.04, 0.04))),
            max(-180, min(180, c.longitude + rng.uniform(-0.04, 0.04))),
        )
        for c in rng.sample(catalog._cities, 96)
    ]
    world = [(math.degrees(math.asin(rng.uniform(-1, 1))), rng.uniform(-180, 180)) for _ in range(96)]
    edges = [(90, 180), (-90, -180), (0, -179.99), (0, 179.99), (0, -140), (-48.88, -123.39)]
    for label, pairs in (("city-jitter", points), ("world", world), ("edges", edges)):
        for stage in ("lookup", "subscription"):
            times, outputs = [], []
            with patch.object(subscription, "datetime", ReplayDate):
                for lat, lon in pairs:
                    start = perf_counter_ns()
                    outputs.append(
                        nearest_city_timezone(lat, lon) if stage == "lookup" else await replay_subscription(lat, lon)
                    )
                    times.append((perf_counter_ns() - start) / 1e6)
            print(
                json.dumps(
                    {
                        "workload": f"{label}/{stage}",
                        "locations": len(pairs),
                        "total_ms": sum(times),
                        "median_ms": statistics.median(times),
                        "p95_ms": sorted(times)[math.ceil(len(times) * 0.95) - 1],
                        "checksum": hashlib.sha256(json.dumps(outputs).encode()).hexdigest(),
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    asyncio.run(main())
