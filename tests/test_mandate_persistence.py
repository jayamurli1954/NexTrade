from trading_app.daily_mandate_engine import DailyMandateManager, MandateState
import json
import pytest


def _make(mgr):
    return mgr.create_daily_mandate("SIDEWAYS", "orb", "Opening Range Breakout", 70, ["test"])


def test_approval_survives_restart_same_day(tmp_path):
    path = tmp_path / "today.json"
    m1 = DailyMandateManager(state_path=path)
    mid = _make(m1).mandate_id
    m1.approve_mandate(mid)
    today = json.loads(path.read_text())["trading_date"]

    m2 = DailyMandateManager(state_path=path, today=today)
    cur = m2.get_current_mandate()
    assert cur.mandate_id == mid
    assert cur.state == MandateState.AUTONOMOUS_TRADING_ACTIVE
    assert m2.verify_u5_autonomous_boundary() is True


def test_new_day_needs_fresh_approval(tmp_path):
    path = tmp_path / "today.json"
    m1 = DailyMandateManager(state_path=path)
    m1.approve_mandate(_make(m1).mandate_id)
    m2 = DailyMandateManager(state_path=path, today="2099-01-01")
    assert m2.get_current_mandate() is None
    with pytest.raises(Exception):
        m2.verify_u5_autonomous_boundary()


def test_stop_and_pause_also_survive(tmp_path):
    path = tmp_path / "today.json"
    m1 = DailyMandateManager(state_path=path)
    mid = _make(m1).mandate_id
    m1.approve_mandate(mid)
    m1.emergency_stop(mid)
    today = json.loads(path.read_text())["trading_date"]
    m2 = DailyMandateManager(state_path=path, today=today)
    assert m2.get_current_mandate().state == MandateState.SAFETY_STOPPED
    with pytest.raises(Exception):
        m2.verify_u5_autonomous_boundary()


def test_tampered_file_is_ignored(tmp_path):
    path = tmp_path / "today.json"
    m1 = DailyMandateManager(state_path=path)
    m1.approve_mandate(_make(m1).mandate_id)
    data = json.loads(path.read_text())
    data["limits"]["daily_loss_limit"] = 999999
    path.write_text(json.dumps(data))
    m2 = DailyMandateManager(state_path=path, today=data["trading_date"])
    assert m2.get_current_mandate() is None


def test_no_path_keeps_old_in_memory_behaviour():
    m = DailyMandateManager()
    _make(m)
    assert m.get_current_mandate().state == MandateState.AWAITING_USER_APPROVAL
