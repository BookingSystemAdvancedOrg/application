"""The card link of a booking that grew past the card threshold (Phase A
follow-up, shared/card_link.py): staff raise the party of a RESERVED
booking, no card is on file, so mark-arrived texts the guest a short link
to a Stripe Checkout page (notification:live, RequestResponse). The
booking keeps its status and its table; the webhook or the manage page's
confirm attach the card later without touching either."""

import io
import json
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from shared import card_link, link_sms, messages
from shared import reservations as shared_r
from shared import stripe_client
from test_guarantee import ACCOUNT, FakeStripe, START, g, hook, stored, stripe_event  # noqa: F401 (fixtures)
from test_party_change import no_card_booking, patch_item
from test_reservations import (DAY, LOC_A, NOW, OWNER_A, RESERVATION_TABLE, TENANT_A, body_of, edit,  # noqa: F401
                               env, event, free_tables_at, location_item)
from tenant_support import tenant_row

NOTIFICATION = "arn:aws:lambda:eu-north-1:000000000000:function:dev-notification:live"
SHORT_BASE = "https://restaurang.booqy.se/api/k"


class LinkStripe(FakeStripe):
    """FakeStripe plus Checkout Sessions: `completed` is the SetupIntent of
    a submitted page. Like Stripe, a reused idempotency key with other
    parameters is refused (400 idempotency_error); `down` makes the session
    lookup time out."""

    def __init__(self):
        super().__init__()
        self.completed = None
        self.sessions = 0
        self.seen = {}
        self.down = False

    def __call__(self, method, path, params=None, *, account=None, idempotency_key=None, timeout=None):
        if idempotency_key:
            request = json.dumps([method, path, params, account], sort_keys=True, default=str)
            if self.seen.setdefault(idempotency_key, request) != request:
                raise stripe_client.StripeError(400, {"type": "idempotency_error"})
        if self.down and method == "GET":
            raise stripe_client.StripeUnavailable("timeout")
        if path.startswith("/v1/checkout/sessions"):
            self.calls.append({"method": method, "path": path, "params": params or {}, "account": account,
                               "key": idempotency_key})
            if path == "/v1/checkout/sessions":
                self.sessions += 1
                n = self.sessions
                return {"id": f"cs_cn_{n}", "url": f"https://checkout.stripe.com/c/pay/cs_cn_{n}#fid%2Fx"}
            if path.endswith("/expire"):
                return {"status": "expired"}
            return {"id": path.split("/")[4], "status": "complete" if self.completed else "open",
                    "setup_intent": self.completed}
        return super().__call__(method, path, params, account=account, idempotency_key=idempotency_key,
                                timeout=timeout)

    def paths(self, path):
        return [c for c in self.calls if c["path"] == path]


class FakeLambda:
    def __init__(self):
        self.calls = []
        self.mode = "sent"

    def invoke(self, **kwargs):
        self.calls.append(kwargs)
        if self.mode == "client_error":
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "Invoke")
        if self.mode == "timeout":
            raise ReadTimeoutError(endpoint_url="https://lambda")
        if self.mode == "function_error":
            return {"StatusCode": 200, "FunctionError": "Unhandled", "Payload": io.BytesIO(b"{}")}
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps({"status": "sent"}).encode())}

    def notices(self):
        return [json.loads(c["Payload"])["notice"] for c in self.calls]


@pytest.fixture
def cl(g, monkeypatch):
    fake = LinkStripe()
    monkeypatch.setattr(stripe_client, "request", fake)
    g["stripe"] = fake
    monkeypatch.setenv("NOTIFICATION_FUNCTION_NAME", NOTIFICATION)
    monkeypatch.setenv("SHORT_LINK_BASE", SHORT_BASE)
    lam = FakeLambda()
    monkeypatch.setattr(link_sms, "_client", lambda read_timeout=8: lam)
    g["lambda"] = lam
    return g


def grown(env, party=4, **body):
    """A booking of 3 (no card asked) that staff raise past minPartySize 4."""
    rid = no_card_booking(env, party=3, minPartySize=4)
    response = edit(env, rid, {"partySize": party, **body})
    assert response["statusCode"] == 200, response
    return rid, body_of(response)


def short(env, code):
    return env["m"]["get"].handler({"routeKey": "GET /k/{code}", "pathParameters": {"code": code},
                                    "requestContext": {"http": {"method": "GET"}}}, None)


def card_done(env, rid, code, customer="cus_1"):
    env["stripe"].completed = {
        "id": "seti_cn", "object": "setup_intent", "status": "succeeded", "customer": customer,
        "payment_method": {"id": "pm_cn", "type": "card", "card": {"brand": "visa", "last4": "1881", "wallet": None}},
        "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed", "cardLinkCode": code}}


def link_row(env, code):
    return env["res"].Table(RESERVATION_TABLE).get_item(Key={"PK": f"LINK#{code}", "SK": "LINK"})["Item"]


# --- sending ----------------------------------------------------------------------------------

def test_growing_past_the_threshold_texts_the_card_link_and_keeps_the_table(cl):
    rid, body = grown(cl)
    change = body["partyChange"]
    assert change["cardRequired"] is True and change["cardLinkSent"] is True and "cardLinkSkipped" not in change
    item = stored(cl, rid)
    assert item["status"] == "reserved" and "pendingExpiresAt" not in item and "guarantee" not in item
    assert "table-b" not in free_tables_at(cl, "18:00")
    link = item["cardLink"]
    assert link["url"] == f"{SHORT_BASE}/{link['code']}" and link["sends"] == 1 and item["cardLinkSends"] == 1
    assert item["stripeAccountId"] == ACCOUNT and item["stripeCustomerId"] == "cus_1"
    assert item["history"][-1]["action"] == "card_link_sent"

    (session,) = cl["stripe"].paths("/v1/checkout/sessions")
    params = session["params"]
    assert session["account"] == ACCOUNT and params["mode"] == "setup" and params["customer"] == "cus_1"
    assert params["metadata"]["purpose"] == "card_needed" and params["metadata"]["cardLinkCode"] == link["code"]
    assert params["setup_intent_data"]["metadata"] == params["metadata"]
    assert params["success_url"] == link["url"]
    assert params["expires_at"] == int((NOW + card_link.PAGE_MAX).timestamp())  # Stripe's 24 h at most
    assert "800 kr" in params["custom_text"]["submit"]["message"]

    (notice,) = cl["lambda"].notices()
    assert notice["kind"] == "reservations.guarantee-link" and notice["to"] == "+46701234567"
    assert link["url"] in notice["text"] and "Din bokning" in notice["text"] and "4 personer" in notice["text"]
    assert "800 kr vid uteblivet besök" in notice["text"] and "#" not in notice["text"]
    assert cl["lambda"].calls[0]["InvocationType"] == "RequestResponse"

    row = link_row(cl, link["code"])
    assert row["purpose"] == "card_needed" and row["target"].startswith("https://checkout.stripe.com/")
    # Staff never see the bearer link.
    assert "url" not in json.dumps(body["cardLink"]) and body["cardLink"]["sends"] == 1
    assert "checkout.stripe.com" not in json.dumps(body)


def test_the_page_closes_when_the_visit_starts(cl):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    cl["clock"].value = START - timedelta(hours=2)
    assert body_of(edit(cl, rid, {"partySize": 4}))["partyChange"]["cardLinkSent"] is True
    (session,) = cl["stripe"].paths("/v1/checkout/sessions")
    assert session["params"]["expires_at"] == int(START.timestamp())
    assert stored(cl, rid)["cardLink"]["expiresAt"] == "2026-09-20T16:00:00Z"


def test_the_short_link_leads_to_the_page_while_the_card_is_needed(cl):
    rid, _ = grown(cl)
    code = stored(cl, rid)["cardLink"]["code"]
    response = short(cl, code)
    assert response["statusCode"] == 302 and response["headers"]["Location"].startswith("https://checkout.stripe.com/")


def test_a_failed_sms_keeps_the_booking_and_says_so(cl):
    cl["lambda"].mode = "function_error"
    rid, body = grown(cl)
    change = body["partyChange"]
    assert change["cardLinkSent"] is False and change["cardLinkSkipped"] == "sms_failed"
    item = stored(cl, rid)
    assert item["status"] == "reserved" and item["cardLink"]["smsFailed"] is True and item["cardLinkSends"] == 1
    assert body["cardLink"]["smsFailed"] is True and body["cardLink"]["canSend"] is True


def test_a_number_that_cannot_take_an_sms_gets_no_link(cl):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    patch_item(cl, rid, customerPhone="+46812345678")  # the restaurant's own (landline)
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSent"] is False and body["partyChange"]["cardLinkSkipped"] == "not_textable"
    assert cl["stripe"].paths("/v1/checkout/sessions") == [] and cl["lambda"].calls == []
    assert "cardLink" not in stored(cl, rid)


def test_without_the_notification_alias_nothing_is_sent(cl, monkeypatch):
    monkeypatch.delenv("NOTIFICATION_FUNCTION_NAME")
    _, body = grown(cl)
    assert body["partyChange"]["cardLinkSkipped"] == "sms_unavailable" and cl["stripe"].paths(
        "/v1/checkout/sessions") == []


def test_notify_guest_false_sends_no_link(cl):
    _, body = grown(cl, notifyGuest=False)
    assert body["partyChange"]["cardLinkSkipped"] == "notify_off" and cl["lambda"].calls == []


def test_too_close_to_the_visit_no_link(cl):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    cl["clock"].value = START - timedelta(minutes=20)
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSkipped"] == "too_soon" and cl["lambda"].calls == []


def test_a_repeated_patch_and_a_later_party_change_text_once(cl):
    rid, _ = grown(cl)
    assert body_of(edit(cl, rid, {"partySize": 4})).get("partyChange") is None
    body = body_of(edit(cl, rid, {"partySize": 5, "tableIds": ["table-c"]}))
    assert body["partyChange"]["cardLinkSent"] is False and body["partyChange"]["cardLinkSkipped"] == "already_sent"
    assert len(cl["lambda"].calls) == 1


def test_staff_may_send_it_again_up_to_three_times(cl):
    rid, _ = grown(cl)
    for n in (2, 3):
        body = body_of(edit(cl, rid, {"sendCardLink": True}))
        assert body["cardLinkSent"] is True and body["cardLink"]["sends"] == n
    body = body_of(edit(cl, rid, {"sendCardLink": True}))
    assert body["cardLinkSent"] is False and body["cardLinkSkipped"] == "limit" and body["cardLink"]["canSend"] is False
    assert len(cl["lambda"].calls) == 3
    # Each new link closes the page of the one before; only the newest code works.
    assert [c["path"] for c in cl["stripe"].calls if c["path"].endswith("/expire")] == [
        "/v1/checkout/sessions/cs_cn_1/expire", "/v1/checkout/sessions/cs_cn_2/expire"]
    codes = [n["text"].split(SHORT_BASE + "/")[1][:10] for n in cl["lambda"].notices()]
    assert short(cl, codes[0])["statusCode"] == 404 and short(cl, codes[2])["statusCode"] == 302


def test_send_card_link_needs_a_card_need(cl):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    response = edit(cl, rid, {"sendCardLink": True})
    assert response["statusCode"] == 409 and body_of(response)["error"] == "no_card_needed"
    assert edit(cl, rid, {"sendCardLink": "yes"})["statusCode"] == 400


def test_a_staff_edit_racing_the_link_record_sends_nothing(cl, monkeypatch):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    real = card_link._open_page

    def edit_meanwhile(*args, **kwargs):
        out = real(*args, **kwargs)
        patch_item(cl, rid, version=99)
        return out

    monkeypatch.setattr(card_link, "_open_page", edit_meanwhile)
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSkipped"] == "changed_retry" and cl["lambda"].calls == []
    assert "cardLink" not in stored(cl, rid)
    assert cl["stripe"].paths("/v1/checkout/sessions/cs_cn_1/expire")


def test_waiving_the_card_closes_the_page(cl):
    rid, _ = grown(cl)
    code = stored(cl, rid)["cardLink"]["code"]
    assert edit(cl, rid, {"waiveCard": True})["statusCode"] == 200
    assert cl["stripe"].paths("/v1/checkout/sessions/cs_cn_1/expire")
    response = short(cl, code)
    assert response["statusCode"] == 404 and "Din bokning finns kvar" in response["body"]


def test_falling_back_under_the_threshold_closes_the_page(cl):
    rid, _ = grown(cl)
    edit(cl, rid, {"partySize": 3})
    assert "cardNeeded" not in stored(cl, rid) and cl["stripe"].paths("/v1/checkout/sessions/cs_cn_1/expire")


# --- attaching the card ------------------------------------------------------------------------

def test_the_webhook_attaches_the_card_without_touching_status_or_tables(cl, hook):
    rid, _ = grown(cl)
    item = stored(cl, rid)
    code = item["cardLink"]["code"]
    obj = {"id": "seti_cn", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_cn",
           "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed", "cardLinkCode": code}}
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj, account="acct_other")))["result"] == "ignored"
    response = hook(stripe_event("setup_intent.succeeded", obj))
    assert body_of(response)["result"] == "card_attached"
    after = stored(cl, rid)
    assert after["status"] == "reserved" and after["tableIds"] == ["table-b"] and "pendingExpiresAt" not in after
    assert after["stripePaymentMethodId"] == "pm_cn" and after["setupIntentId"] == "seti_cn"
    assert after["guarantee"]["noShowFee"] == 80000 and after["guarantee"]["lateCancelFee"] == 40000
    assert after["guarantee"]["cancelCutoffHours"] == 24 and "cardNeeded" not in after
    assert after["guaranteeCard"]["method"] == "apple_pay"
    assert after["notice"]["type"] == "card_added" and after["version"] == item["version"] + 1
    assert after["history"][-1]["action"] == "guarantee_confirmed" and after["history"][-1]["purpose"] == "card_needed"
    assert "table-b" not in free_tables_at(cl, "18:00")
    # Twice: nothing more happens.
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj)))["result"] == "ignored"
    # The SMS link now says the card is in.
    page = short(cl, code)
    assert page["statusCode"] == 200 and "Kortet är tillagt" in page["body"]


def test_an_old_links_setup_intent_is_refused(cl, hook):
    rid, _ = grown(cl)
    obj = {"id": "seti_cn", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_cn",
           "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed",
                        "cardLinkCode": "AAAAAAAAAA"}}
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj)))["result"] == "ignored:card_not_confirmed"
    assert "stripePaymentMethodId" not in stored(cl, rid)


def test_the_manage_page_confirm_attaches_the_card_from_the_completed_page(cl):
    from test_guarantee import confirm
    from shared import manage_link
    rid, _ = grown(cl)
    item = stored(cl, rid)
    token = manage_link.token_for(item)
    assert confirm(cl, rid, token)["statusCode"] == 200
    assert "stripePaymentMethodId" not in stored(cl, rid)  # page not completed yet
    code = item["cardLink"]["code"]
    page = short(cl, code)
    assert page["statusCode"] == 302
    card_done(cl, rid, code)
    assert short(cl, code)["statusCode"] == 200  # completed, webhook not here yet: told it is done
    response = confirm(cl, rid, token)
    assert response["statusCode"] == 200 and body_of(response)["status"] == "reserved"
    after = stored(cl, rid)
    assert after["stripePaymentMethodId"] == "pm_cn" and after["guaranteeCard"]["last4"] == "1881"


def test_a_party_change_before_the_card_restamps_what_the_card_carries(cl, hook):
    rid, _ = grown(cl)
    edit(cl, rid, {"partySize": 5, "tableIds": ["table-c"]})
    code = stored(cl, rid)["cardLink"]["code"]
    obj = {"id": "seti_cn", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_cn",
           "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed", "cardLinkCode": code}}
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj)))["result"] == "card_attached"
    after = stored(cl, rid)
    assert after["guarantee"]["noShowFee"] == 100000 and after["partySize"] == 5


def test_an_arrived_guest_can_still_add_the_card(cl, hook):
    rid, _ = grown(cl)
    cl["clock"].value = START - timedelta(minutes=10)
    from test_guarantee import staff_status
    assert staff_status(cl, rid, "arrived")["statusCode"] == 200
    code = stored(cl, rid)["cardLink"]["code"]
    obj = {"id": "seti_cn", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_cn",
           "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed", "cardLinkCode": code}}
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj)))["result"] == "card_attached"
    assert stored(cl, rid)["status"] == "arrived"


def test_a_cancelled_booking_never_takes_the_card(cl, hook):
    rid, _ = grown(cl)
    code = stored(cl, rid)["cardLink"]["code"]
    from test_guarantee import staff_status
    assert staff_status(cl, rid, "cancelled")["statusCode"] == 200
    obj = {"id": "seti_cn", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_cn",
           "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed", "cardLinkCode": code}}
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj)))["result"] == "ignored"
    assert "stripePaymentMethodId" not in stored(cl, rid)
    page = short(cl, code)
    assert page["statusCode"] == 404 and "avbokad" in page["body"]


def test_the_card_added_texts(cl):
    rid, _ = grown(cl)
    item = {**stored(cl, rid), "stripePaymentMethodId": "pm_cn",
            "guarantee": card_link.snapshot_of(stored(cl, rid)["cardNeeded"])}
    tenant, location = tenant_row(TENANT_A), location_item(TENANT_A, LOC_A)
    assert "Kortet är tillagt för din bokning" in messages.guest_sms("card_added", item, tenant, location, None)
    _, text, _html = messages.guest_email("card_added", item, tenant, location, "https://x.se/b")
    assert "Kortet är sparat som garanti" in text and "Uteblivet besök: 200 kr/person (800 kr för 4 personer)." in text
    assert shared_r.NOTICE_CARD_ADDED in shared_r.NOTICE_TYPES


def test_a_new_need_after_the_old_one_went_away_gets_a_new_link(cl):
    rid, _ = grown(cl)
    first = stored(cl, rid)["cardLink"]["code"]
    edit(cl, rid, {"partySize": 3})
    assert "cardLink" not in stored(cl, rid) and stored(cl, rid)["cardLinkSends"] == 1
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSent"] is True
    second = stored(cl, rid)["cardLink"]["code"]
    assert second != first and short(cl, first)["statusCode"] == 404 and short(cl, second)["statusCode"] == 302
    assert stored(cl, rid)["cardLinkSends"] == 2


# --- review fixes ------------------------------------------------------------------------------

def test_an_attempt_that_was_never_stored_never_blocks_the_next(cl, monkeypatch):
    """The Stripe keys carry the link code: after a racing edit (the page was
    made, the record was not) staff send again and Stripe takes it."""
    rid = no_card_booking(cl, party=3, minPartySize=4)
    real = card_link._open_page
    state = {"raced": False}

    def edit_meanwhile_once(*args, **kwargs):
        out = real(*args, **kwargs)
        if not state["raced"]:
            state["raced"] = True
            patch_item(cl, rid, version=int(stored(cl, rid)["version"]) + 5)
        return out

    monkeypatch.setattr(card_link, "_open_page", edit_meanwhile_once)
    body = body_of(edit(cl, rid, {"partySize": 4}))
    assert body["partyChange"]["cardLinkSkipped"] == "changed_retry"
    body = body_of(edit(cl, rid, {"sendCardLink": True}))
    assert body["cardLinkSent"] is True and body["cardLink"]["sends"] == 1
    keys = cl["stripe"].keys("/v1/checkout/sessions")
    assert len(keys) == 2 and len(set(keys)) == 2
    assert all(k.endswith(c) for k, c in zip(keys[1:], [stored(cl, rid)["cardLink"]["code"]]))


def test_the_staff_list_says_the_link_can_be_sent_without_the_send_settings(cl, monkeypatch):
    rid, _ = grown(cl)
    monkeypatch.delenv("NOTIFICATION_FUNCTION_NAME")
    monkeypatch.delenv("SHORT_LINK_BASE")
    assert shared_r.staff_view(stored(cl, rid))["cardLink"]["canSend"] is True
    staff = body_of(cl["m"]["get"].handler(event("GET", "/locations/{locationId}/reservations",
                                                 query={"date": DAY}, staff=OWNER_A), None))
    (row,) = [i for i in staff["items"] if i["reservationId"] == rid]
    assert row["cardLink"]["canSend"] is True


def test_an_sms_without_an_answer_is_never_texted_again_by_itself(cl):
    cl["lambda"].mode = "timeout"
    rid, body = grown(cl)
    assert body["partyChange"]["cardLinkSkipped"] == "sms_unconfirmed"
    link = stored(cl, rid)["cardLink"]
    assert link["smsUnconfirmed"] is True and "smsFailed" not in link
    assert body["cardLink"]["smsUnconfirmed"] is True and body["cardLink"]["canSend"] is True
    cl["lambda"].mode = "sent"
    body = body_of(edit(cl, rid, {"partySize": 5, "tableIds": ["table-c"]}))
    assert body["partyChange"]["cardLinkSkipped"] == "already_sent" and len(cl["lambda"].calls) == 1
    assert body_of(edit(cl, rid, {"sendCardLink": True}))["cardLinkSent"] is True  # staff still can


def test_a_definite_failure_is_texted_again_on_the_next_party_change(cl):
    cl["lambda"].mode = "function_error"
    rid, _ = grown(cl)
    cl["lambda"].mode = "sent"
    body = body_of(edit(cl, rid, {"partySize": 5, "tableIds": ["table-c"]}))
    assert body["partyChange"]["cardLinkSent"] is True and len(cl["lambda"].calls) == 2


def test_the_change_notice_leaves_the_sms_to_the_card_link(cl):
    rid, _ = grown(cl)
    notice = stored(cl, rid)["notice"]
    assert notice["type"] == "changed" and notice["smsBy"] == "card_link"


def test_a_change_notice_texts_itself_when_no_card_link_goes_out(cl):
    rid = no_card_booking(cl, party=3, minPartySize=4)
    patch_item(cl, rid, customerPhone="+46812345678")
    edit(cl, rid, {"partySize": 4})
    assert "smsBy" not in stored(cl, rid)["notice"]


def test_a_new_time_closes_the_page_and_texts_a_new_link(cl):
    rid, _ = grown(cl)
    first = stored(cl, rid)["cardLink"]["code"]
    body = body_of(edit(cl, rid, {"startTime": "19:00"}))
    assert body["cardLinkSent"] is True
    after = stored(cl, rid)
    assert after["startTime"] == "19:00" and after["cardLink"]["code"] != first and after["cardLinkSends"] == 2
    assert cl["stripe"].paths("/v1/checkout/sessions/cs_cn_1/expire")
    assert short(cl, first)["statusCode"] == 404 and short(cl, after["cardLink"]["code"])["statusCode"] == 302
    assert link_row(cl, after["cardLink"]["code"])["ttl"] >= int(shared_r.parse_iso(after["endsAt"]).timestamp())


def test_a_card_from_the_page_a_resend_replaced_is_kept(cl, hook):
    rid, _ = grown(cl)
    first = stored(cl, rid)["cardLink"]["code"]
    edit(cl, rid, {"sendCardLink": True})
    assert stored(cl, rid)["cardLink"]["earlier"][0]["code"] == first
    obj = {"id": "seti_cn", "status": "succeeded", "customer": "cus_1", "payment_method": "pm_cn",
           "metadata": {"reservationId": rid, "locationId": LOC_A, "purpose": "card_needed", "cardLinkCode": first}}
    assert body_of(hook(stripe_event("setup_intent.succeeded", obj)))["result"] == "card_attached"
    assert stored(cl, rid)["stripePaymentMethodId"] == "pm_cn"
    assert cl["stripe"].paths("/v1/checkout/sessions/cs_cn_2/expire")  # the newer page closes
    page = short(cl, first)
    assert page["statusCode"] == 200 and "Kortet är tillagt" in page["body"]


def test_the_old_page_done_before_the_webhook_says_the_card_is_in(cl):
    rid, _ = grown(cl)
    first = stored(cl, rid)["cardLink"]["code"]
    edit(cl, rid, {"sendCardLink": True})
    card_done(cl, rid, first)
    page = short(cl, first)
    assert page["statusCode"] == 200 and "Kortet är tillagt" in page["body"]


def test_the_manage_page_confirm_with_stripe_down_answers_the_booking(cl):
    from test_guarantee import confirm
    from shared import manage_link
    rid, _ = grown(cl)
    cl["stripe"].down = True
    response = confirm(cl, rid, manage_link.token_for(stored(cl, rid)))
    assert response["statusCode"] == 200 and body_of(response)["status"] == "reserved"


def test_a_guest_change_under_the_threshold_closes_the_page(cl):
    from test_guest_change import confirm as change_confirm
    from test_guest_change import pick
    from shared import manage_link
    rid, _ = grown(cl)
    code = stored(cl, rid)["cardLink"]["code"]
    token = manage_link.token_for(stored(cl, rid))
    response, hold = pick(cl, rid, token, partySize=3)
    assert response["statusCode"] == 201, hold
    response, body = change_confirm(cl, rid, token, hold["holdId"])
    assert response["statusCode"] == 200, body
    after = stored(cl, rid)
    assert "cardNeeded" not in after and "cardLink" not in after
    assert cl["stripe"].paths("/v1/checkout/sessions/cs_cn_1/expire") and short(cl, code)["statusCode"] == 404
