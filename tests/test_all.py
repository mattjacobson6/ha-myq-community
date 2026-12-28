"""Whole integration in a Home Assistant test instance, against a simulated myQ."""
import time
import httpx, pytest, respx
from homeassistant.config_entries import ConfigEntryState as S, SOURCE_REAUTH, SOURCE_USER
from homeassistant.data_entry_flow import FlowResultType as F
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from datetime import timedelta
from homeassistant.util import dt as dt_util

D = "myq_community"; ID = "https://id.myq.com"
LOGIN = '<form action="/Account/LoginWithEmail" method="post"><input name="Email"><input name="Password" type="password"></form>'
OTP = ('<form action="/AccountMfa/VerifyOtp" method="post"><input name="SelectedMfaMethod" value="Sms"/>'
       '<input name="MaskedPhoneNumber" value="(XXX) XXX-3392"/><input name="Otp" type="number" value=""/></form>')
TOK = {"access_token": "OLD", "refresh_token": "OLDR", "expires_at": 9e9, "token_type": "Bearer"}

@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations): yield

class MyQ:
    down = False; reject = False; after_otp = "ok"; unlocks = 0
    def __init__(s): s.bearers = []; s.refreshes = []
    def __call__(s, r):
        if s.down: raise httpx.ConnectError("no internet")
        p, body = r.url.path, r.content.decode()
        go = lambda u: httpx.Response(302, headers={"Location": u})
        if r.url.host == "id.myq.com":
            if p == "/connect/authorize": return go("/Account/LoginWithEmail")
            if p == "/Account/LoginWithEmail": 
                return httpx.Response(200, text=LOGIN) if r.method == "GET" else (go("/AccountMfa/VerifyOtp") if "Password=pw" in body else httpx.Response(200, text="invalid password"))
            if p == "/AccountMfa/VerifyOtp":
                if r.method == "GET" or "Otp=123456" not in body: return httpx.Response(200, text=OTP)
                if s.after_otp == "drop": raise httpx.ConnectError("dropped")
                return go("/Account/SignInComplete?returnUrl=%2Fconnect%2Fauthorize%2Fcallback%3Fa%3D1")
            if p == "/Account/SignInComplete": return httpx.Response(200, text="Continue")
            if p == "/connect/authorize/callback": return go("com.myqops://mobile?code=AC")
            if p == "/connect/token":
                assert r.headers["user-agent"].startswith("myq-community-client/")
                if "refresh_token" in body.split("grant_type=")[1][:14]:
                    s.refreshes.append(body)
                    if s.reject: return httpx.Response(400, json={"error": "invalid_grant"})
                return httpx.Response(200, json={"access_token": "NEW", "refresh_token": "NEWR", "expires_in": 3600})
        s.bearers.append(r.headers.get("authorization"))
        if s.reject: return httpx.Response(401)
        if p.endswith("/communities"): return httpx.Response(200, json={"items": [{"id": "c1", "name": "Maple"}]})
        if p.endswith("/unlock"): s.unlocks += 1; return httpx.Response(200, json={})
        if p.endswith("/devices"): return httpx.Response(200, json={"items": [{"serial_number": "G1", "device_family": "access_panel", "device_type": "access_panel_door", "name": "Front Gate", "online": True, "kind": "door"}]})
        return httpx.Response(200, json={"items": []})

@pytest.fixture
def myq():
    m = MyQ()
    with respx.mock(assert_all_called=False) as r:
        r.route().mock(side_effect=m); yield m

@pytest.fixture
def entry(hass):
    e = MockConfigEntry(domain=D, title="x", data={"email": "me@example.com", "token": dict(TOK)}); e.add_to_hass(hass); return e

async def setup(hass, e):
    await hass.config_entries.async_setup(e.entry_id); await hass.async_block_till_done()

async def test_setup_opens_gate_from_button_and_lock(hass, myq, entry):
    await setup(hass, entry); assert entry.state is S.LOADED
    assert sorted(x for x in hass.states.async_entity_ids() if "front_gate" in x) == [
        "binary_sensor.front_gate_online", "button.front_gate_open", "image.front_gate_snapshot", "lock.front_gate", "sensor.front_gate_last_access"]
    await hass.services.async_call("button", "press", {"entity_id": "button.front_gate_open"}, blocking=True)
    await hass.services.async_call("lock", "unlock", {"entity_id": "lock.front_gate"}, blocking=True)
    assert myq.unlocks == 2
    assert entry.data["token"]["refresh_token"] == "NEWR"  # rotated token kept, no reload
    assert await hass.config_entries.async_unload(entry.entry_id)

async def test_1_retries_when_internet_is_down_at_start(hass, myq, entry):
    myq.down = True; await setup(hass, entry); assert entry.state is S.SETUP_RETRY
    myq.down = False; async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2)); await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is S.LOADED and hass.states.get("lock.front_gate")

async def test_2_rejected_login_at_start_asks_to_sign_in(hass, myq, entry):
    myq.reject = True; await setup(hass, entry); assert entry.state is S.SETUP_ERROR
    assert [f["context"]["source"] for f in hass.config_entries.flow.async_progress()] == [SOURCE_REAUTH]

@pytest.mark.parametrize("how", ["poll", "unlock"])
async def test_2_and_3_login_lost_while_running(hass, myq, entry, how):
    await setup(hass, entry); myq.reject = True
    if how == "poll": async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
    else:
        with pytest.raises(HomeAssistantError): await hass.services.async_call("button", "press", {"entity_id": "button.front_gate_open"}, blocking=True)
    await hass.async_block_till_done()
    flow, = hass.config_entries.flow.async_progress(); myq.reject = False
    r = await hass.config_entries.flow.async_configure(flow["flow_id"], {"email": "other@example.com", "password": "pw"})
    assert r["reason"] == "wrong_account"
    entry.async_start_reauth(hass); await hass.async_block_till_done()
    flow, = hass.config_entries.flow.async_progress()
    r = await hass.config_entries.flow.async_configure(flow["flow_id"], {"email": "me@example.com", "password": "pw"})
    n = len(myq.refreshes)
    r = await hass.config_entries.flow.async_configure(flow["flow_id"], {"code": "123456"}); await hass.async_block_till_done()
    assert r["type"] is F.ABORT and r["reason"] == "reauth_successful"
    assert len(myq.refreshes) > n and "refresh_token=NEWR" in myq.refreshes[-1]  # reloaded with the new login
    assert entry.state is S.LOADED and hass.states.get("lock.front_gate").state != "unavailable"

async def new_flow(hass, pw="pw"):
    r = await hass.config_entries.flow.async_init(D, context={"source": SOURCE_USER})
    return await hass.config_entries.flow.async_configure(r["flow_id"], {"email": " me@example.com", "password": pw})

async def test_sign_in_wrong_then_right_code(hass, myq):
    r = await new_flow(hass, "bad"); assert r["errors"] == {"base": "invalid_auth"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"email": "me@example.com", "password": "pw"}); assert r["step_id"] == "mfa" and r["description_placeholders"]["destination"] == "(XXX) XXX-3392"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "000000"}); assert r["errors"] == {"base": "invalid_code"}
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"}); await hass.async_block_till_done()
    assert r["type"] is F.CREATE_ENTRY and "password" not in str(r["data"]) and "pw" not in r["data"].values()
    r = await new_flow(hass); assert r["reason"] == "already_configured"

async def test_connection_lost_at_code_starts_over(hass, myq):
    r = await new_flow(hass); myq.after_otp = "drop"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"})
    assert r["step_id"] == "user" and r["errors"] == {"base": "login_expired"}
    myq.after_otp = "ok"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"email": "me@example.com", "password": "pw"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"code": "123456"}); assert r["type"] is F.CREATE_ENTRY
    await hass.async_block_till_done()

async def test_4_polling_setting(hass, myq, entry):
    await setup(hass, entry)
    r = await hass.config_entries.options.async_init(entry.entry_id); assert r["type"] is F.FORM
    r = await hass.config_entries.options.async_configure(r["flow_id"], {"scan_interval": 300}); await hass.async_block_till_done()
    assert r["type"] is F.CREATE_ENTRY and entry.state is S.LOADED
    assert hass.data[D][entry.entry_id].update_interval == timedelta(seconds=300)

async def test_community_sensors_have_a_device(hass, myq, entry):
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    await setup(hass, entry)
    device, = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[-1:]
    assert (D, "community_c1") in device.identifiers
    assert device.name == "Maple"
    ids = sorted(e.entity_id for e in er.async_entries_for_device(er.async_get(hass), device.id))
    assert ids == ["sensor.maple_activity", "sensor.maple_announcements", "sensor.maple_guest_passes"]
    assert hass.services.has_service(D, "create_guest_pass")
