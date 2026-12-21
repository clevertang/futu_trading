"""MockGateway's quote snapshot: deterministic, shaped like the real one."""

from ftrade.config import load_config
from ftrade.gateway.mock import MockGateway


def test_mock_snapshot_is_deterministic_and_shaped_like_futu():
    cfg = load_config()
    a = MockGateway(cfg).get_snapshot(["US.AAPL", "US.QQQ"])
    b = MockGateway(cfg).get_snapshot(["US.AAPL", "US.QQQ"])
    assert a.equals(b)
    assert list(a.columns) == ["code", "last_price", "prev_close", "update_time"]
    assert a["code"].tolist() == ["US.AAPL", "US.QQQ"]
    gw = MockGateway(cfg)
    aapl = gw.prices["US.AAPL"]
    assert a.iloc[0]["last_price"] == aapl[max(aapl)]
