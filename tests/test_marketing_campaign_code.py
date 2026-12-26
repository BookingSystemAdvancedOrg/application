"""Campaign discount codes: one personal, single-use code per recipient."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shared import marketing as m
from shared import marketing_offer as offer
from tenant_support import LOC_A, TENANT_A
from test_marketing import (ORDER_TABLE, TEMPLATE, admin, body_of, draft, env, load, make_subscribers,  # noqa: F401  env: fixture
                            outbox, stream)

CTX = SimpleNamespace(get_remaining_time_in_millis=lambda: 120000)
DISCOUNT = {"percent": 15, "minOrderOre": 20000, "validDays": 30}
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def code_of(mail):
    return offer.CODE_RE.search(mail["text"]).group(0)


def discount_campaign(env, fn, discount=DISCOUNT):
    tpl, cmp = draft(env, fn)
    cid = cmp["campaignId"]
    saved = body_of(admin(fn, "PUT", f"/marketing/campaigns/{cid}",
                          {"name": cmp["name"], "templateId": tpl["templateId"], "audience": {"type": "all"},
                           "discount": discount}))
    assert saved["discount"] == discount
    return cid


def stats_of(fn, cid):
    return body_of(admin(fn, "GET", f"/marketing/campaigns/{cid}"))["stats"]


@pytest.mark.parametrize("bad", [{"percent": 4}, {"percent": 51}, {"validDays": 6}, {"validDays": 91},
                                 {"minOrderOre": -1}, {"percent": "10"}, {"percent": True}, {"extra": 1}, "10"])
def test_discount_ranges_match_the_welcome_offer(bad):
    base = {"percent": 10, "minOrderOre": 0, "validDays": 30}
    with pytest.raises(ValueError):
        offer.validate_campaign_discount({**base, **bad} if isinstance(bad, dict) else bad)


def test_discount_is_optional_and_defaults_to_none():
    assert offer.validate_campaign_discount(None) is None
    assert offer.validate_campaign_discount({}) is None
    assert offer.validate_campaign_discount({"percent": 5, "validDays": 7}) == \
        {"percent": 5, "minOrderOre": 0, "validDays": 7}


def test_discount_is_saved_and_can_be_removed(env):
    fn = load("marketing")
    tpl, _ = draft(env, fn)
    cid = discount_campaign(env, fn)
    assert body_of(admin(fn, "GET", f"/marketing/campaigns/{cid}"))["discount"] == DISCOUNT
    assert admin(fn, "PUT", f"/marketing/campaigns/{cid}", {"name": "x", "templateId": tpl["templateId"],
                                                           "discount": {"percent": 80}})["statusCode"] == 400
    saved = body_of(admin(fn, "PUT", f"/marketing/campaigns/{cid}", {"name": "x", "templateId": tpl["templateId"]}))
    assert saved["discount"] is None
    assert admin(fn, "PUT", f"/marketing/campaigns/{cid}", {"name": "x", "templateId": tpl["templateId"],
                                                           "discount": {"percent": 10}})["statusCode"] == 200
    assert body_of(admin(fn, "GET", f"/marketing/campaigns/{cid}"))["discount"]["percent"] == 10


def test_campaign_that_names_another_percent_is_refused(env):
    fn = load("marketing")
    make_subscribers(env, 1)
    cid = discount_campaign(env, fn, {**DISCOUNT, "percent": 15})
    tpl_id = body_of(admin(fn, "GET", f"/marketing/campaigns/{cid}"))["templateId"]
    template = {"name": "Fel", "subject": "20 % till dig", "blocks": [{"type": "text", "text": "Hej"}]}
    tpl2 = body_of(admin(fn, "POST", "/marketing/templates", template))
    assert tpl_id != tpl2["templateId"]
    admin(fn, "PUT", f"/marketing/campaigns/{cid}", {"name": "x", "templateId": tpl2["templateId"],
                                                    "discount": {**DISCOUNT, "percent": 15}})
    refused = admin(fn, "POST", f"/marketing/campaigns/{cid}/send", {})
    assert refused["statusCode"] == 400 and "discount_claim_mismatch" in refused["body"]


def test_test_send_shows_a_sample_code_that_can_never_be_used(env):
    fn = load("marketing")
    cid = discount_campaign(env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{cid}/test")
    (mail,) = outbox(env)
    assert "TEST-0000" in mail["text"] and "15 % på din nästa beställning" in mail["text"]
    assert offer.normalize_code("TEST-0000") is None
    assert env.table.scan()["Items"] and not [i for i in env.table.scan()["Items"] if i["SK"].startswith("CODE#")]


def test_the_preview_shows_the_code_box(env):  # noqa: F811
    fn = load("marketing")
    html = body_of(admin(fn, "POST", "/marketing/preview", {"template": TEMPLATE, "discount": DISCOUNT}))["html"]
    assert "TEST-0000" in html and "15 % på din nästa beställning, minst 200 kr" in html
    assert "TEST-0000" not in body_of(admin(fn, "POST", "/marketing/preview", {"template": TEMPLATE}))["html"]
    assert admin(fn, "POST", "/marketing/preview",
                 {"template": TEMPLATE, "discount": {**DISCOUNT, "percent": 90}})["statusCode"] == 400


def test_every_recipient_gets_their_own_code_bound_to_their_address(env):
    fn, sender = load("marketing"), load("marketing-send")
    make_subscribers(env, 3)
    cid = discount_campaign(env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{cid}/send", {})
    assert sender.handler({"source": "schedule"}, CTX) == {"campaigns": 1}
    mails = {x["to"]: code_of(x) for x in outbox(env)}
    assert len(mails) == 3 and len(set(mails.values())) == 3
    assert "minst 200 kr" in outbox(env)[0]["text"]
    stats = stats_of(fn, cid)
    assert stats["sent"] == 3 and stats["codes"] == 3
    now = datetime.now(timezone.utc)
    mine, other = "guest0@example.se", "guest1@example.se"
    # The owner can reserve it for their own order ...
    item = offer.reserve_code(env.table, TENANT_A, mails[mine], "o1", LOC_A, mine, 30000, now)
    assert item["campaignId"] == cid and item["percent"] == 15
    # ... and nobody else can use it.
    with pytest.raises(offer.CodeRefused) as refused:
        offer.reserve_code(env.table, TENANT_A, mails[other], "o2", LOC_A, mine, 30000, now)
    assert refused.value.code == "discount_other_email"
    with pytest.raises(offer.CodeRefused) as small:
        offer.reserve_code(env.table, TENANT_A, mails[other], "o3", LOC_A, other, 19999, now)
    assert small.value.code == "discount_min_order"


def test_a_resumed_run_mails_the_same_code_and_never_two(env):
    sub = m.subscriber_id(TENANT_A, "anna@example.se")
    terms = {"percent": 10, "minOrderOre": 0, "validDays": 14}
    first = offer.issue_campaign_code(env.table, TENANT_A, "c" * 16, sub, "anna@example.se", terms, NOW)
    again = offer.issue_campaign_code(env.table, TENANT_A, "c" * 16, sub, "Anna@Example.se", terms, NOW)
    assert first == again and first[1] == "2026-12-15T22:59:59Z"
    other_campaign = offer.issue_campaign_code(env.table, TENANT_A, "d" * 16, sub, "anna@example.se", terms, NOW)
    assert other_campaign[0] != first[0]
    codes = [i for i in env.table.scan()["Items"] if i["SK"].startswith("CODE#")]
    assert len(codes) == 2


def test_redeeming_counts_on_the_campaign_not_the_welcome_offer(env):
    fn, sender, sync = load("marketing"), load("marketing-send"), load("marketing-sync")
    make_subscribers(env, 1)
    cid = discount_campaign(env, fn)
    admin(fn, "POST", f"/marketing/campaigns/{cid}/send", {})
    sender.handler({"source": "schedule"}, CTX)
    code = code_of(outbox(env)[0])
    paid = {"tenantId": TENANT_A, "locationId": LOC_A, "orderId": "o1", "paymentStatus": "paid",
            "totalAmount": 25500, "createdAt": "2026-12-02T10:00:00Z", "timezone": "Europe/Stockholm",
            "date": "2026-12-02", "customerEmail": "guest0@example.se", "customerName": "Gäst0 Test",
            "discount": {"code": code, "percent": 15, "amount": 4500, "subtotal": 30000}}
    for _ in range(2):  # the second is a retried stream record
        assert sync.handler(stream(ORDER_TABLE, paid, {**paid, "paymentStatus": "processing"}), None) == \
            {"batchItemFailures": []}
    stats = stats_of(fn, cid)
    assert (stats["codesRedeemed"], stats["codeRevenueOre"], stats["codeDiscountOre"]) == (1, 25500, 4500)
    assert env.table.get_item(Key=offer.code_key(TENANT_A, code))["Item"]["status"] == "redeemed"
    assert body_of(admin(fn, "GET", "/marketing/offer"))["stats"]["redeemed"] == 0
    # The welcome-offer branch is skipped: no consent grant, no change to the subscriber.
    assert env.table.get_item(Key=m.sub_key(TENANT_A, m.subscriber_id(TENANT_A, "guest0@example.se")))["Item"].get(
        "confirmedVia") is None


def test_the_code_works_through_the_whole_last_day_swedish_time():
    late = datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)  # 00:30 on 2 Dec in Sweden
    stamp = offer.expires_at(30, late)
    assert stamp == "2027-01-01T22:59:59Z"  # 23:59:59 Swedish time on 1 Jan 2027 (UTC+1)
    assert offer.last_day(stamp) == "2027-01-01"
    summer = offer.expires_at(30, datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc))
    assert summer == "2026-07-01T21:59:59Z" and offer.last_day(summer) == "2026-07-01"
    assert "gäller till och med 2027-01-01" in offer.code_note({"percent": 10}, stamp)


def test_a_percent_in_the_preheader_or_alt_text_is_refused():
    base = {"preheader": "", "blocks": [{"type": "text", "text": "Hej"}]}
    offer.check_campaign_claims(base, "Hej", 10)
    for bad in ({**base, "preheader": "20 % rabatt i helgen"},
                {**base, "blocks": [{"type": "image", "alt": "20 % rabatt"}]}):
        with pytest.raises(offer.DiscountClaimMismatch):
            offer.check_campaign_claims(bad, "Hej", 10)


def test_a_wrong_percent_at_send_has_a_stable_error_code(env):
    fn = load("marketing")
    cid = discount_campaign(env, fn)
    tpl = body_of(admin(fn, "POST", "/marketing/templates",
                        {"name": "Fel", "subject": "Hej", "preheader": "20 % i helgen",
                         "blocks": [{"type": "text", "text": "Hej"}]}))
    admin(fn, "PUT", f"/marketing/campaigns/{cid}", {"name": "x", "templateId": tpl["templateId"], "discount": DISCOUNT})
    refused = admin(fn, "POST", f"/marketing/campaigns/{cid}/send", {})
    assert refused["statusCode"] == 400 and "discount_claim_mismatch" in refused["body"]


def test_a_missing_campaign_row_does_not_stop_the_code_being_spent(env):
    sub = m.subscriber_id(TENANT_A, "anna@example.se")
    code, _ = offer.issue_campaign_code(env.table, TENANT_A, "e" * 16, sub, "anna@example.se",
                                        {"percent": 10, "minOrderOre": 0, "validDays": 14}, NOW)
    assert offer.redeem_code(env.table, TENANT_A, code, "o9", 20000, 2000, campaign_id="e" * 16) == "redeemed"
    assert env.table.get_item(Key=offer.code_key(TENANT_A, code))["Item"]["status"] == "redeemed"
    assert offer.redeem_code(env.table, TENANT_A, code, "o9", 20000, 2000, campaign_id="e" * 16) == "already"
