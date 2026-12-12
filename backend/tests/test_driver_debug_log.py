from app.plugins.base import BaseDriver


class _Driver(BaseDriver):
    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


def test_clear_debug_log_keeps_recording():
    driver = _Driver(1, {}, lambda _event: None)
    driver.enable_debug_log()
    driver.log_debug("in", "report", {"a": 1})

    driver.clear_debug_log()
    assert driver.get_debug_log() == []

    driver.log_debug("in", "report", {"b": 2})
    assert [e["payload"] for e in driver.get_debug_log()] == [{"b": 2}]


def test_disable_debug_log_stops_recording():
    driver = _Driver(1, {}, lambda _event: None)
    driver.enable_debug_log()
    driver.disable_debug_log()
    driver.log_debug("in", "report", {"a": 1})
    assert driver.get_debug_log() == []
