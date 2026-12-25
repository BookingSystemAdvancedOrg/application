"""The cancel link of a booking SMS as a short link: written by notification,
the token added by get-reservation's GET /k/{code}, one SMS part."""

from datetime import datetime, timedelta, timezone

import boto3
import pytest

from shared import manage_link, messages, short_link, sms
from shared import tenant as shared_tenant
from tenant_support import REGION, TENANT_A, TENANT_B, TENANT_TABLE
from test_notification import NOW, booking, env, record, run  # noqa: F401 - env is a fixture
from test_phone_short_link import open_link
from test_reservations import LOC_A, RESERVATION_TABLE
from test_reservations import env as api_env  # noqa: F401 - a fixture

BASE = "https://restaurang.dev.booqy.se/api/k"  # the longest SHORT_LINK_BASE
ENDS = "2026-09-20T18:00:00Z"
RID = "a" * 32


@pytest.fixture
def links(env, monkeypatch):  # noqa: F811
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName="test-reservation", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}])
    monkeypatch.setenv("SHORT_LINK_BASE", BASE)
    return env


def _rows():
    return boto3.resource("dynamodb", region_name=REGION).Table("test-reservation").scan()["Items"]


def _text(sns):
    return sns.calls[-1]["Message"]


# --- writing it ---

def test_the_sms_carries_a_short_link_and_the_row_never_the_token(links, caplog):
    module, ses, sns = links
    caplog.set_level("DEBUG")
    item = booking(endsAt=ENDS)
    run(module, record(item, event_name="INSERT"))
    code = manage_link.short_code(item)
    assert short_link.valid_code(code) and _text(sns).endswith(f"Avboka: {BASE}/{code}")
    (row,) = _rows()
    assert row["PK"] == f"LINK#{code}" and row["purpose"] == "manage" and row["linkVersion"] == 1
    assert row["target"] == f"https://dev123.cloudfront.net/bokning/{LOC_A}/{RID}?restaurang=roma&steg=avboka"
    assert (row["tenantId"], row["locationId"], row["reservationId"]) == (TENANT_A, LOC_A, RID)
    assert row["expiresAt"] == "2026-09-21T18:00:00Z"
    assert int(row["ttl"]) == int(datetime(2026, 9, 21, 18, tzinfo=timezone.utc).timestamp())
    token = manage_link.token_for(item)
    assert token not in str(row) and token not in caplog.text and code not in token
    # the e-mail keeps the long link
    assert token in ses.calls[0]["Message"]["Body"]["Text"]["Data"]


def test_the_restaurants_own_site_is_the_base_when_it_is_live(links):
    module, _, sns = links
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(Item={
        "PK": f"TENANT#{TENANT_A}", "SK": "DOMAIN#roma.se", "domain": "roma.se", "status": "active"})
    shared_tenant.reset_caches()
    item = booking(endsAt=ENDS)
    run(module, record(item, event_name="INSERT"))
    assert f"https://roma.se/api/k/{manage_link.short_code(item)}" in _text(sns)
    assert _rows()[0]["target"] == f"https://roma.se/bokning/{LOC_A}/{RID}?steg=avboka"


def test_a_long_own_address_gives_way_when_it_would_cost_another_part(links, monkeypatch):
    module, _, sns = links
    host = "restaurang-sodra-bryggans.booqy.se"
    boto3.resource("dynamodb", region_name=REGION).Table(TENANT_TABLE).put_item(Item={
        "PK": f"TENANT#{TENANT_A}", "SK": f"DOMAIN#{host}", "domain": host, "status": "active", "kind": "platform"})
    shared_tenant.reset_caches()
    item = booking(endsAt=ENDS, partySize=50, customerName="Maximilian-Alexander Berg")
    run(module, record(item, event_name="INSERT"))
    assert f"https://{host}/api/k/" in _text(sns) and sms.parts(_text(sns)) == 1    # fits: the own address stays
    location = shared_tenant.get_location(TENANT_A, LOC_A)
    monkeypatch.setattr(shared_tenant, "get_location", lambda *_a: {**location, "name": "Restaurang Södra Bryggans"})
    run(module, record(booking(endsAt=ENDS, partySize=50, date="2026-09-24", notice={
        "id": "m" * 32, "type": "changed", "at": NOW.isoformat()}), old=booking()))
    assert f"{BASE}/{manage_link.short_code(item)}" in _text(sns) and sms.parts(_text(sns)) == 1


def test_sending_again_reuses_the_code_with_the_new_end(links):
    module, _, sns = links
    run(module, record(booking(endsAt=ENDS), event_name="INSERT"))
    moved = booking(endsAt="2026-09-25T18:00:00Z", notice={"id": "m" * 32, "type": "changed", "at": NOW.isoformat()})
    run(module, record(moved, old=booking()))
    (row,) = _rows()
    assert row["expiresAt"] == "2026-09-26T18:00:00Z" and len(sns.calls) == 2


def test_a_code_taken_by_another_booking_or_a_failed_put_sends_the_long_link(links, monkeypatch):
    module, _, sns = links
    item = booking(endsAt=ENDS)
    table = boto3.resource("dynamodb", region_name=REGION).Table("test-reservation")
    table.put_item(Item={**short_link.key(manage_link.short_code(item)), "reservationId": "other"})
    run(module, record(item, event_name="INSERT"))
    assert f"#{manage_link.token_for(item)}" in _text(sns) and _rows()[0]["reservationId"] == "other"
    monkeypatch.setenv("RESERVATION_TABLE_NAME", "no-such-table")
    module._reservation(record(item, event_name="INSERT"))
    assert len(sns.calls) == 2 and f"#{manage_link.token_for(item)}" in _text(sns)


def test_a_notice_without_a_link_writes_no_row(links):
    module, _, sns = links
    run(module, record(booking(endsAt=ENDS, notice={"id": "c" * 32, "type": "cancelled_by_guest", "at": NOW.isoformat()}),
                       old=booking()))
    assert len(sns.calls) == 1 and _rows() == []


def test_the_link_row_itself_sends_nothing(links):
    module, ses, sns = links
    run(module, record(booking(endsAt=ENDS), event_name="INSERT"))
    ses.calls.clear(), sns.calls.clear()
    assert run(module, record(_rows()[0], event_name="INSERT")) == {"batchItemFailures": []}
    assert ses.calls == [] and sns.calls == []


def test_the_code_follows_the_booking_and_its_link_version(monkeypatch):
    monkeypatch.setattr(manage_link, "_key", lambda: b"k" * 64)
    item = booking()
    codes = {manage_link.short_code({**item, **change}) for change in (
        {}, {"linkVersion": 2}, {"tenantId": TENANT_B}, {"locationId": "x"}, {"reservationId": "b" * 32})}
    assert len(codes) == 5 and all(short_link.valid_code(c) for c in codes)
    assert manage_link.short_code(item) == manage_link.short_code({**item, "status": "arrived"})


# --- one part ---

@pytest.mark.parametrize("language", ["sv", "en"])
@pytest.mark.parametrize("name", ["Anna Svensson", "Maximilian-Alexander Berg", "Zoë Łuk", "محمد علي", ""])
@pytest.mark.parametrize("kind", [k for k in messages.GUEST_NOTICES if not k.startswith("fee_")])
def test_every_booking_sms_without_fees_is_one_part(kind, name, language):
    # Wednesday 23 September / torsdag 24 september: the longest dates
    item = booking(language=language, customerName=name, partySize=50,
                   date="2026-09-23" if language == "en" else "2026-09-24")
    location = {"name": "Restaurang Södra Bryggan"[:25].ljust(25, "a"), "phoneNumber": "+46812345678",
                "email": "bokning@restaurangsodrabryggan.se"}
    text = messages.guest_sms(kind, item, {"name": ""}, location, f"{BASE}/Ab3dE5fG7h")
    assert len(location["name"]) == 25
    assert sms.parts(sms.to_gsm(text)) == 1, (len(text), text)


def test_the_greeting_stays_when_leaving_it_out_saves_nothing():
    text = messages.guest_sms("confirmed", booking(), {"name": "Roma"}, {}, f"{BASE}/Ab3dE5fG7h")
    assert text.startswith("Roma: Hej Anna! ")


# --- opening it ---

@pytest.fixture
def stored(api_env):  # noqa: F811
    table = api_env["res"].Table(RESERVATION_TABLE)
    now = api_env["clock"]()
    item = booking(endsAt=(now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), linkVersion=2)
    table.put_item(Item=item)
    table.put_item(Item={"PK": item["PK"], "SK": f"RID#{RID}", "date": item["date"]})

    def write(**changes):
        code = manage_link.short_code(item)
        short_link.put_manage(code, table=RESERVATION_TABLE, target="https://roma.se/bokning/x/y?steg=avboka",
                              item={**item, **changes}, link_version=2,
                              ends_at=datetime.fromisoformat(item["endsAt"].replace("Z", "+00:00")))
        return code
    return api_env, item, table, write


def test_opening_it_redirects_to_the_manage_page_with_the_token(stored):
    env_, item, table, write = stored
    code = write()
    for status in ("reserved", "arrived", "cancelled_by_guest"):
        table.update_item(Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="SET #s = :s",
                          ExpressionAttributeNames={"#s": "status"}, ExpressionAttributeValues={":s": status})
        out = open_link(env_, code, query={"url": "https://evil.example"})
        assert out["statusCode"] == 302
        assert out["headers"]["Location"] == f"https://roma.se/bokning/x/y?steg=avboka#{manage_link.token_for(item)}"
        assert out["headers"]["Cache-Control"] == "no-store" and out["headers"]["Referrer-Policy"] == "no-referrer"


def test_an_old_link_version_does_not_redirect(stored):
    env_, item, table, write = stored
    code = write()
    table.update_item(Key={"PK": item["PK"], "SK": item["SK"]}, UpdateExpression="SET linkVersion = :v",
                      ExpressionAttributeValues={":v": 3})
    out = open_link(env_, code)
    assert out["statusCode"] == 404 and "Location" not in out["headers"]
    assert "Länken till bokningen gäller inte längre" in out["body"]


def test_another_tenants_code_does_not_redirect(stored):
    env_, _, _, write = stored
    out = open_link(env_, write(tenantId=TENANT_B))
    assert out["statusCode"] == 404 and "Location" not in out["headers"]


def test_it_stops_a_day_after_the_visit(stored):
    env_, _, _, write = stored
    code = write()
    env_["clock"].value += timedelta(days=2, hours=23)
    assert open_link(env_, code)["statusCode"] == 302
    env_["clock"].value += timedelta(hours=2)
    assert open_link(env_, code)["statusCode"] == 404
