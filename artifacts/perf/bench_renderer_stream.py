"""Replay synthetic provider chunks through the real Telegram render session without network access.

Run the same script from each checkout with PYTHONPATH=. and its locked interpreter.
"""

import asyncio
import hashlib
import json
import statistics
import sys
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

from app.response_delivery import renderer as module

PROSE = "Утром мы вышли к реке. На воде ещё лежал туман, а у лодки ждал рыжий пёс. "
QUOTED = """She called it "the river" & asked, 'Is 2 < 3?' Всё по-прежнему тихо. """
MARKUP = "**Сначала так.** Потом _иначе_.\n> Цитата\nОдин `пример` и ещё немного текста. "


class Sink:
    def __init__(self):
        self.current_ref = module.TelegramMessageRef(1, 1)
        self.offset = 0
        self.calls = []

    async def edit(self, text, *, parse_mode, reply_markup):
        self.calls.append(("edit", self.offset, text, parse_mode))

    async def send(self, text, *, parse_mode, reply_markup):
        self.calls.append(("send", self.offset, text, parse_mode))
        self.current_ref = module.TelegramMessageRef(1, self.current_ref.message_id + 1)
        return self.current_ref


async def measure(body: str, width: int):
    sink = Sink()
    session = module.TelegramRenderer(
        sink, webapp_base_url="", telegraph_publication_enabled=False, private_content=True
    ).open()
    step = 0
    clock = SimpleNamespace(monotonic=lambda: 100.0 + step * 0.025)
    with patch.object(module, "time", clock):
        start = perf_counter_ns()
        for offset in range(0, len(body), width):
            step += 1
            sink.offset = min(offset + width, len(body))
            await session.append(body[offset : offset + width])
        receipt = await session.finalize(displayed_text=body, title="Offline replay", actions=None)
        elapsed = (perf_counter_ns() - start) / 1e6
    trace = json.dumps((sink.calls, receipt.kind.value, receipt.message_ids), ensure_ascii=False)
    return elapsed, len(sink.calls), hashlib.sha256(trace.encode()).hexdigest()


async def main(runs: int):
    cases = [
        ("prose-8", PROSE, 3200, 8),
        ("prose-32", PROSE, 3200, 32),
        ("quoted-8", QUOTED, 2100, 8),
        ("markdown-8", MARKUP, 2400, 8),
        ("long-8", PROSE, 5400, 8),
    ]
    for name, sentence, size, width in cases:
        body = (sentence * (size // len(sentence) + 1))[:size]
        await measure(body, width)
        rows = [await measure(body, width) for _ in range(runs)]
        traces = {(calls, digest) for _, calls, digest in rows}
        assert len(traces) == 1
        timing = sorted(row[0] for row in rows)
        calls, digest = traces.pop()
        print(
            json.dumps(
                {
                    "case": name,
                    "runs": runs,
                    "median_ms": round(statistics.median(timing), 3),
                    "p95_ms": round(timing[(95 * runs + 99) // 100 - 1], 3),
                    "calls": calls,
                    "trace_sha256": digest,
                }
            ),
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 9))
