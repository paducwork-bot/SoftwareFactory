from app.main import health_check


def test_health_check_returns_ok() -> None:
    result = health_check()
    assert result["ok"] is True
    assert isinstance(result["env"], str)
