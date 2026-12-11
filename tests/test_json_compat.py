from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from uuid import UUID

import pytest
from asyncpg.pgproto.pgproto import UUID as PostgresUUID

from app.utils.json_compat import dumps, dumps_bytes, json, loads


@pytest.mark.parametrize("buffer_type", [str, bytes, bytearray, memoryview])
def test_ordinary_utf8_input_and_distinct_wire_output_types(buffer_type):
    text = '{"цвет":"ёлка 🌲","line":"a\\nb","precision":0.00001}'
    raw = text.encode()
    obj = loads(text if buffer_type is str else buffer_type(raw))
    assert obj == {"цвет": "ёлка 🌲", "line": "a\nb", "precision": 0.00001}
    assert dumps(obj, ensure_ascii=True, separators=(", ", ": ")) == text
    assert dumps_bytes(obj) == raw


def test_object_member_order_and_duplicate_spellings_are_not_lost():
    value = {"z": [{7: "numeric", "7": "text", None: True, "null": None}], 2: "два"}
    assert dumps(value, sort_keys=True) == '{"2":"два","z":[{"7":"numeric","7":"text","null":true,"null":null}]}'
    assert dumps_bytes(value).decode() == '{"z":[{"7":"numeric","7":"text","null":true,"null":null}],"2":"два"}'


class Tone(Enum):
    QUIET = "тихо"


@dataclass
class Entry:
    when: datetime
    name: str
    _internal: str
    tone: Tone


def test_owner_export_datetimes_dataclass_uuid_and_fallback():
    seen = []

    def fallback(value):
        seen.append(value)
        return str(value)

    ident = UUID("1974cd2e-56ba-419a-970a-7353e423c832")
    when = datetime(2026, 7, 8, 2, 1, 5, 1200, UTC)
    value = {ident: Entry(when, "дата", "not-on-wire", Tone.QUIET), "day": date(2026, 7, 8), "decimal": Decimal("1.20")}
    value[ident].detail = "visible"
    text = dumps(value, indent=4, sort_keys=True, default=fallback)
    assert text == (
        '{\n  "1974cd2e-56ba-419a-970a-7353e423c832": {\n'
        '    "when": "2026-07-08T02:01:05.001200+00:00",\n    "name": "дата",\n    "tone": "тихо",\n    "detail": "visible"\n'
        '  },\n  "day": "2026-07-08",\n  "decimal": "1.20"\n}'
    )
    assert seen == [value["decimal"]]


def test_json_numbers_preserve_wire_lexemes_and_integer_boundaries():
    assert dumps_bytes([1e-5, 1e-6, 1e16, -0.0, float("nan"), float("inf")]) == b"[0.00001,1e-6,1e+16,-0.0,null,null]"
    assert loads(str((1 << 64) - 1)) == (1 << 64) - 1
    assert type(loads(str(1 << 64))) is float
    with pytest.raises(TypeError):
        dumps(1 << 64)


@pytest.mark.parametrize("value", [b"abc", {"x", "y"}, timedelta(seconds=5), Decimal("0.20")])
def test_nonnative_values_still_require_explicit_default(value):
    with pytest.raises(TypeError):
        dumps_bytes({"v": value})
    assert dumps_bytes({"v": value}, default=lambda _obj: "ok") == b'{"v":"ok"}'


@pytest.mark.parametrize("text", ["not json", '{"broken":}', "NaN", "Infinity"])
def test_invalid_json_keeps_namespace_decode_error(text):
    with pytest.raises(json.JSONDecodeError):
        loads(text)


@pytest.mark.parametrize(
    ("offset", "expected"), [(1172, "+00:20"), (7324, "+02:02"), (-599, "-00:10"), (19800, "+05:30")]
)
def test_datetime_offsets_use_minutes_without_shifting_local_time(offset, expected):
    local = datetime(1900, 2, 3, 12, 30, tzinfo=timezone(timedelta(seconds=offset)))
    assert dumps(local) == f'"1900-02-03T12:30:00{expected}"'


def test_valid_escaped_unicode_decodes_as_scalar_text_and_keeps_escapes_literal_when_quoted():
    assert loads(r'{"face":"\ud83d\ude42","letter":"\u0451"}') == {"face": "🙂", "letter": "ё"}
    assert loads(dumps(r"literal \u0451 content")) == r"literal \u0451 content"


def test_namedtuple_uses_the_callers_default_instead_of_an_array():
    from app.search_jina import JinaSearchResult

    result = JinaSearchResult("лёд", "заметка", [])
    with pytest.raises(TypeError):
        dumps_bytes(result)
    assert loads(dumps_bytes(result, default=str)) == str(result)
    assert dumps_bytes(("лёд", [])) == '["лёд",[]]'.encode()


@pytest.mark.parametrize(
    "value",
    [
        type("LocalDate", (date,), {})(2026, 12, 11),
        type("LocalTime", (time,), {})(12, 30),
        type("LocalDateTime", (datetime,), {})(2026, 12, 11, 12, 30, tzinfo=UTC),
        type("LocalUuid", (UUID,), {})(int=7),
        PostgresUUID("550e8400-e29b-41d4-a716-446655440000"),
    ],
)
def test_native_type_extensions_delegate_values_but_not_object_names(value):
    calls = []

    def fallback(item):
        calls.append(item)
        return "fallback"

    with pytest.raises(TypeError):
        dumps({"value": value})
    assert dumps_bytes({"value": value}, default=fallback) == b'{"value":"fallback"}'
    with pytest.raises(TypeError):
        dumps({value: 1}, default=fallback)
    assert len(calls) == 1 and calls[0] is value


def test_dataclass_with_inherited_slots_but_own_dict_uses_its_public_attrs():
    @dataclass(slots=True)
    class Base:
        slotted: int

    @dataclass
    class Child(Base):
        own: int

    state = Child(5, 9)
    state.note = "видно"
    assert dumps(Base(5)) == '{"slotted":5}'
    assert dumps(state) == '{"own":9,"note":"видно"}'


@pytest.mark.parametrize("slotted", [False, True])
def test_undecorated_dataclass_descendant_remains_the_callers_responsibility(slotted):
    @dataclass(slots=slotted)
    class Card:
        points: int

    class Child(Card):
        pass

    value = Child(8)
    with pytest.raises(TypeError):
        dumps(value)
    assert dumps(value, default=lambda item: {"score": item.points}) == '{"score":8}'
