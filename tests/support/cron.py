"""Check cron's minute steps across hour and day boundaries."""


def assert_cron_interval(line: str, minutes: int) -> None:
    minute, hour, day, month, weekday, _ = line.split(maxsplit=5)
    assert (hour, day, month, weekday) == ("*", "*", "*", "*")
    if minute == "*":
        slots = range(60)
    elif minute.startswith("*/"):
        slots = range(0, 60, int(minute[2:]))
    else:
        slots = sorted({int(value) for value in minute.split(",")})
    ticks = [hour * 60 + minute for hour in range(48) for minute in slots]
    assert ticks == list(range(0, 48 * 60, minutes))
