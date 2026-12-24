"""Personalliggare personal code (ADR-H amendment): set, rotate and remove
rules, lookup, check in and out by code, lockout, tenant and location
isolation, and that no code ever lands in a row, log, audit entry or export.
Same moto setup as tests/test_personalliggare.py."""

import json
import logging
from datetime import timedelta

import boto3
import pytest

from shared import tenant as shared_tenant
from shared.features import personalliggare as pl
from tenant_support import (LOC_A, LOC_A2, LOC_B, OWNER_A_SUB, REGION, STAFF_A_SUB, TENANT_A, TENANT_B,
                            with_tenant_claims)
from test_personalliggare import (BASE, DAY, NOW, OWNER_A, OWNER_B, P_B, P_HELPER, P_OWNER, P_STAFF, STAFF_A,
                                  PNR_HELPER, call, check, env, ledger, put_person, rid)  # noqa: F401

PEPPER = "x" * 48


@pytest.fixture
def cenv(env, monkeypatch):
    secret = boto3.client("secretsmanager", region_name=REGION).create_secret(Name="pl-pepper", SecretString=PEPPER)
    monkeypatch.setenv("PERSONALLIGGARE_PEPPER_SECRET_ARN", secret["ARN"])
    pl.reset_pepper()
    yield env
    pl.reset_pepper()


def ccall(e, method, template, *, as_=OWNER_A, location=LOC_A, body=None, person=None, ip="10.0.0.1", sub=None,
          auth_time="now"):
    params = {"locationId": location}
    if person:
        params["personId"] = person
    event = {"routeKey": f"{method} {template}", "pathParameters": params, "queryStringParameters": None,
             "requestContext": {"http": {"method": method, "sourceIp": ip}},
             "body": json.dumps(body) if body is not None else None}
    tenant_id, role = as_
    with_tenant_claims(event, tenant_id, role, sub or (STAFF_A_SUB if role == "staff_user" else None))
    if auth_time is not None:
        event["requestContext"]["authorizer"]["jwt"]["claims"]["auth_time"] = (
            str(int(e.clock().timestamp())) if auth_time == "now" else str(auth_time))
    response = e.api.handler(event, None)
    out = json.loads(response["body"]) if response.get("body") else None
    ccall.last = response
    return response["statusCode"], out


PCODE = "/tenant/personalliggare/persons/{personId}/code"
LOOKUP, REGISTER = BASE + "/code/lookup", BASE + "/code/register"
ME = BASE + "/me/code"


def new_code(e, person=P_HELPER, as_=OWNER_A):
    status, body = ccall(e, "PUT", PCODE, person=person, as_=as_)
    assert status == 200, body
    return body["code"]


def lookup(e, code, **kw):
    return ccall(e, "POST", LOOKUP, body={"code": code}, **kw)


def register(e, ticket, kind, record_id=None, **kw):
    return ccall(e, "POST", REGISTER, body={"ticket": ticket, "kind": kind, "recordId": record_id or rid()}, **kw)


def by_code(e, code, kind, **kw):
    status, found = lookup(e, code, **kw)
    assert status == 200, found
    return register(e, found["ticket"], kind, **kw)


def all_state_items():
    return pl.state_table().scan()["Items"]


# --- generation and storage ----------------------------------------------------------------------

@pytest.mark.parametrize("code", ["000000", "111111", "123456", "654321", "012345", "789012", "543210", "121212",
                                  "123123", "112233", "123321", "121121"])
def test_trivial_codes_are_rejected(code):
    assert pl.is_trivial_code(code)


def test_generated_codes_are_six_digits_and_never_trivial():
    for _ in range(300):
        code = pl.generate_code()
        assert len(code) == 6 and code.isdigit() and not pl.is_trivial_code(code)


def test_leading_zero_codes_are_allowed():
    assert not pl.is_trivial_code("007391")


def test_owner_sets_a_code_that_is_stored_only_as_a_keyed_hash(cenv):
    status, body = ccall(cenv, "PUT", PCODE, person=P_HELPER)
    assert status == 200 and len(body["code"]) == 6 and body["setAt"]
    assert ccall.last["headers"]["Cache-Control"] == "no-store"
    code = body["code"]
    rows = all_state_items()
    assert not any(code in json.dumps(r, default=str) for r in rows)
    ref = [r for r in rows if r["SK"].startswith("CODE#")]
    assert len(ref) == 1 and ref[0]["SK"] == "CODE#" + pl.code_hmac(TENANT_A, code)
    assert pl.code_hmac(TENANT_A, code) != pl.code_hmac(TENANT_B, code)
    audit = [r for r in rows if r["SK"].startswith("CODEAUDIT#")]
    assert len(audit) == 1 and audit[0]["action"] == "set" and audit[0]["via"] == "owner"
    assert code not in json.dumps(audit, default=str) and pl.code_hmac(TENANT_A, code) not in json.dumps(audit, default=str)
    assert audit[0]["ttl"] > int(NOW.timestamp())


def test_rotating_replaces_the_old_code(cenv):
    first = new_code(cenv)
    second = new_code(cenv)
    assert first != second
    assert lookup(cenv, first)[0] == 422
    assert lookup(cenv, second)[0] == 200
    rows = all_state_items()
    assert len([r for r in rows if r["SK"].startswith("CODE#")]) == 1
    assert sorted(r["action"] for r in rows if r["SK"].startswith("CODEAUDIT#")) == ["rotated", "set"]
    status, persons = call(cenv, "GET", "/tenant/personalliggare/persons")
    helper = next(p for p in persons["persons"] if p["personId"] == P_HELPER)
    assert helper["hasCode"] and helper["codeSetAt"] and helper["codeRotatedAt"]
    assert "codeKey" not in json.dumps(persons) and pl.code_hmac(TENANT_A, second) not in json.dumps(persons)
    other = next(p for p in persons["persons"] if p["personId"] == P_STAFF)
    assert other["hasCode"] is False and other["codeSetAt"] is None


def test_codes_are_unique_in_the_tenant_collisions_retry(cenv, monkeypatch):
    taken = new_code(cenv, P_HELPER)
    seq = iter([taken, taken, "482915"])
    monkeypatch.setattr(pl, "generate_code", lambda: next(seq))
    status, body = ccall(cenv, "PUT", PCODE, person=P_STAFF)
    assert status == 200 and body["code"] == "482915"
    monkeypatch.setattr(pl, "generate_code", lambda: taken)
    assert ccall(cenv, "PUT", PCODE, person=P_OWNER)[0] == 409  # gives up after 20 tries
    assert lookup(cenv, taken)[0] == 200


def test_only_the_owner_sets_or_removes_someone_elses_code(cenv):
    assert ccall(cenv, "PUT", PCODE, person=P_HELPER, as_=STAFF_A)[0] == 403
    assert ccall(cenv, "DELETE", PCODE, person=P_HELPER, as_=STAFF_A)[0] == 403
    assert ccall(cenv, "PUT", PCODE, person=P_B)[0] == 404  # another tenant's person
    assert ccall(cenv, "PUT", PCODE, person=P_B, as_=OWNER_B)[0] == 200
    assert ccall(cenv, "PUT", PCODE, person="01NOSUCHPERSONAAAAAAAAAAA")[0] == 404
    assert ccall(cenv, "DELETE", PCODE, person=P_B)[0] == 404


def test_inactive_person_gets_no_code_and_deactivating_drops_it(cenv):
    code = new_code(cenv)
    assert put_person(cenv, P_HELPER, active=False, version=1)[0] == 200
    assert lookup(cenv, code)[0] == 422
    assert not [r for r in all_state_items() if r["SK"].startswith(("CODE#", "PCODE#"))]
    assert ccall(cenv, "PUT", PCODE, person=P_HELPER)[0] == 400
    assert any(r.get("action") == "removed" and r.get("via") == "deactivated" for r in all_state_items())
    status, back = put_person(cenv, P_HELPER, active=True, version=2)
    assert status == 200 and back["hasCode"] is False
    assert lookup(cenv, code)[0] == 422  # a returning person gets a new code


def test_remove_code(cenv):
    code = new_code(cenv)
    assert ccall(cenv, "DELETE", PCODE, person=P_HELPER)[0] == 204
    assert lookup(cenv, code)[0] == 422
    assert not [r for r in all_state_items() if r["SK"].startswith(("CODE#", "PCODE#"))]
    assert ccall(cenv, "DELETE", PCODE, person=P_HELPER)[0] == 204  # nothing to remove: same answer
    assert sorted(r["action"] for r in all_state_items() if r["SK"].startswith("CODEAUDIT#")) == ["removed", "set"]


# --- self service ----------------------------------------------------------------------------------

def test_own_code_needs_a_recent_login(cenv):
    status, body = ccall(cenv, "PUT", ME, as_=STAFF_A)
    assert status == 200 and len(body["code"]) == 6
    assert any(r.get("via") == "self" for r in all_state_items() if r["SK"].startswith("CODEAUDIT#"))
    old = int(cenv.clock().timestamp()) - 16 * 60
    assert ccall(cenv, "PUT", ME, as_=STAFF_A, auth_time=old)[1]["error"] == "recent_login_required"
    assert ccall(cenv, "DELETE", ME, as_=STAFF_A, auth_time=old)[0] == 403
    assert ccall(cenv, "PUT", ME, as_=STAFF_A, auth_time=None)[0] == 403  # claim missing: not recent
    assert ccall(cenv, "PUT", ME, as_=STAFF_A, auth_time="garbage")[0] == 403
    assert ccall(cenv, "DELETE", ME, as_=STAFF_A)[0] == 204
    assert lookup(cenv, body["code"])[0] == 422


def test_own_code_without_a_person_is_a_409(cenv):
    staff = next(p for p in call(cenv, "GET", "/tenant/personalliggare/persons")[1]["persons"]
                 if p["personId"] == P_STAFF)
    assert put_person(cenv, P_STAFF, name=staff["name"], personalIdentity=staff["personalIdentity"],
                      userSub=None, version=staff["version"])[0] == 200  # the login has no person any more
    status, body = ccall(cenv, "PUT", ME, as_=STAFF_A)
    assert status == 409 and body["error"] == "no_person_for_user"
    assert ccall(cenv, "DELETE", ME, as_=STAFF_A)[0] == 409


def test_own_code_for_a_person_not_working_here_is_404(cenv):
    staff = next(p for p in call(cenv, "GET", "/tenant/personalliggare/persons")[1]["persons"]
                 if p["personId"] == P_STAFF)
    assert put_person(cenv, P_STAFF, name=staff["name"], personalIdentity=staff["personalIdentity"],
                      userSub=STAFF_A_SUB, locationIds=[LOC_A2], version=staff["version"])[0] == 200
    assert ccall(cenv, "PUT", ME, as_=STAFF_A)[0] == 404


# --- lookup ----------------------------------------------------------------------------------------

def test_lookup_returns_name_and_state_and_a_ticket(cenv):
    code = new_code(cenv)
    status, body = lookup(cenv, code, as_=STAFF_A)
    assert status == 200 and body["name"] == "Hugo Hjälpreda" and body["present"] is False and body["ticket"]
    assert "since" not in body and code not in json.dumps(body)
    assert by_code(cenv, code, "check_in", as_=STAFF_A)[0] == 201
    status, body = lookup(cenv, code, as_=STAFF_A)
    assert body["present"] is True and body["since"] == "2026-11-05T08:00:00Z" and body["sinceLocal"].endswith("09:00:00")


def test_unknown_malformed_other_location_and_inactive_codes_look_identical(cenv):
    good = new_code(cenv)
    staff = next(p for p in call(cenv, "GET", "/tenant/personalliggare/persons")[1]["persons"]
                 if p["personId"] == P_STAFF)
    assert put_person(cenv, P_STAFF, name=staff["name"], personalIdentity=staff["personalIdentity"],
                      userSub=STAFF_A_SUB, locationIds=[LOC_A2], version=staff["version"])[0] == 200
    elsewhere = new_code(cenv, P_STAFF)
    other_tenant = new_code(cenv, P_B, as_=OWNER_B)
    gone = new_code(cenv, P_OWNER)
    owner = next(p for p in call(cenv, "GET", "/tenant/personalliggare/persons")[1]["persons"]
                 if p["personId"] == P_OWNER)
    assert put_person(cenv, P_OWNER, name=owner["name"], personalIdentity=owner["personalIdentity"],
                      userSub=OWNER_A_SUB, locationIds=[], active=False, version=owner["version"])[0] == 200
    seen = set()
    for n, bad in enumerate(("482915", elsewhere, other_tenant, gone, "12345", "1234567", "abcdef", "", None, 123456)):
        ip = f"10.9.{n}.1"
        status, body = ccall(cenv, "POST", LOOKUP, body={"code": bad}, ip=ip, sub=f"dev-{ip}", as_=OWNER_A)
        seen.add((status, json.dumps(body, sort_keys=True), ccall.last["body"]))
    assert seen == {(422, json.dumps({"code": "invalid_code", "error": "invalid_code"}, sort_keys=True),
                     ccall.last["body"])}
    assert lookup(cenv, good, ip="10.8.8.8", sub="other-dev")[0] == 200


def test_cross_tenant_a_code_never_works_for_the_other_tenant(cenv):
    b_code = new_code(cenv, P_B, as_=OWNER_B)
    assert lookup(cenv, b_code, as_=OWNER_A)[0] == 422
    assert lookup(cenv, b_code, as_=OWNER_B, location=LOC_B)[0] == 200
    assert ccall(cenv, "POST", LOOKUP, body={"code": b_code}, as_=OWNER_B, location=LOC_A)[0] in (403, 404)


def test_staff_of_another_location_cannot_use_this_one(cenv):
    code = new_code(cenv)
    assert ccall(cenv, "POST", LOOKUP, body={"code": code}, location=LOC_A2, as_=STAFF_A)[0] in (403, 404)


def test_code_routes_need_the_feature(cenv):
    code = new_code(cenv)
    from test_personalliggare import turn_off
    turn_off(cenv)
    assert lookup(cenv, code)[0] == 403


# --- lockout ----------------------------------------------------------------------------------------

def test_five_wrong_codes_then_locked_even_with_the_right_code(cenv):
    code = new_code(cenv)
    for _ in range(5):
        assert lookup(cenv, "482915", as_=STAFF_A)[0] == 422
    status, body = lookup(cenv, code, as_=STAFF_A)
    assert status == 429 and body["error"] == "code_locked" and body["retryAfterSeconds"] == 300
    assert ccall.last["headers"]["Retry-After"] == "300"
    cenv.clock.value = NOW + timedelta(seconds=120)
    status, body = lookup(cenv, code, as_=STAFF_A)
    assert status == 429 and body["retryAfterSeconds"] == 180
    assert lookup(cenv, "482915", as_=STAFF_A)[0] == 429  # a wrong one answers the same while locked
    cenv.clock.value = NOW + timedelta(seconds=301)
    assert lookup(cenv, code, as_=STAFF_A)[0] == 200  # unlocked, and the old count is gone


def test_lock_is_counted_before_the_code_is_evaluated(cenv, monkeypatch):
    for _ in range(5):
        lookup(cenv, "482915", as_=STAFF_A)
    monkeypatch.setattr(pl, "find_person_by_code", lambda *a: pytest.fail("evaluated while locked"))
    assert lookup(cenv, "482915", as_=STAFF_A)[0] == 429


def test_a_right_code_gives_the_attempt_back(cenv):
    code = new_code(cenv)
    for _ in range(12):
        assert lookup(cenv, code, as_=STAFF_A)[0] == 200
    for _ in range(4):
        assert lookup(cenv, "482915", as_=STAFF_A)[0] == 422
    assert lookup(cenv, code, as_=STAFF_A)[0] == 200


def test_lockout_per_ip(cenv):
    code = new_code(cenv)
    for i in range(5):
        assert lookup(cenv, "482915", sub=f"dev-{i}", as_=OWNER_A, ip="9.9.9.9")[0] == 422
    assert lookup(cenv, code, sub="fresh-device", as_=OWNER_A, ip="9.9.9.9")[0] == 429  # same IP, new session
    assert lookup(cenv, code, sub="another-device", as_=OWNER_A, ip="9.9.9.10")[0] == 200  # other IP is fine
    assert lookup(cenv, code, sub="third-device", as_=OWNER_A, ip="9.9.9.9")[0] == 429  # the IP stays locked


def test_lockout_per_location_and_other_locations_unaffected(cenv):
    code = new_code(cenv)
    for i in range(30):
        assert lookup(cenv, "482915", sub=f"d{i}", as_=OWNER_A, ip=f"7.7.{i}.1")[0] == 422
    assert lookup(cenv, code, sub="late", as_=OWNER_A, ip="7.7.99.1")[0] == 429
    status, body = lookup(cenv, code, sub="late", as_=OWNER_A, ip="7.7.99.1", location=LOC_A2)
    assert status == 422  # LOC_A2 has its own counters (and the person works at LOC_A only)


def test_the_lock_fails_closed_when_the_store_fails(cenv, monkeypatch):
    code = new_code(cenv)

    def boom(*a, **k):
        raise pl.ClientError({"Error": {"Code": "InternalServerError"}}, "GetItem")

    monkeypatch.setattr(pl, "state_table", boom)
    status, body = lookup(cenv, code)
    assert status == 503 and body["error"] == "service_unavailable"


def test_missing_pepper_answers_503(env, monkeypatch):
    monkeypatch.delenv("PERSONALLIGGARE_PEPPER_SECRET_ARN", raising=False)
    pl.reset_pepper()
    assert lookup(env, "482915")[0] == 503
    assert ccall(env, "PUT", PCODE, person=P_HELPER)[0] == 503


# --- register ---------------------------------------------------------------------------------------

def test_check_in_and_out_by_code_writes_the_normal_record_plus_method(cenv):
    code = new_code(cenv)
    status, body = by_code(cenv, code, "check_in", as_=STAFF_A)
    assert status == 201 and body["name"] == "Hugo Hjälpreda" and body["kind"] == "check_in"
    assert body["localTime"] == "2026-11-05 09:00:00"
    cenv.clock.value = NOW + timedelta(hours=8)
    assert by_code(cenv, code, "check_out", as_=STAFF_A)[0] == 201
    rows = ledger(cenv)
    assert [r["kind"] for r in rows] == ["check_in", "check_out"]
    assert pl.verify(rows, pl.get_head(LOC_A)) is None
    first = rows[0]
    assert first["method"] == "code" and first["deviceUserId"] == STAFF_A_SUB
    assert first["name"] == "Hugo Hjälpreda" and first["personalIdentity"] == "19" + PNR_HELPER
    assert first["employer"] == {"legalName": "Bistro A AB", "orgNumber": "556677-8899"}
    assert first["premises"]["address"] == "Storgatan 1, Stockholm"
    assert first["recordedAt"] == "2026-11-05T08:00:00Z" and first["recordedBy"] == {"sub": STAFF_A_SUB, "role": "staff"}
    # same fields as a normal record (only method and deviceUserId are added)
    status, _ = check(cenv, "check-in", person=P_STAFF)
    normal = [r for r in ledger(cenv) if r["personId"] == P_STAFF][0]
    assert set(first) - set(normal) == {"method", "deviceUserId"}
    assert "method" not in normal
    assert [t for t, _ in cenv.published][-3:-1] == ["Personalliggare.CheckedIn", "Personalliggare.CheckedOut"]


def test_double_check_in_and_out_are_409_state_errors(cenv):
    code = new_code(cenv)
    assert by_code(cenv, code, "check_out")[1]["error"] == "not_checked_in"
    assert by_code(cenv, code, "check_in")[0] == 201
    assert by_code(cenv, code, "check_in")[1]["error"] == "already_checked_in"
    assert by_code(cenv, code, "check_out")[0] == 201
    assert by_code(cenv, code, "check_out")[1]["error"] == "not_checked_in"
    assert len(ledger(cenv)) == 2


def test_the_same_record_id_is_idempotent_and_other_persons_cannot_reuse_it(cenv):
    a, b = new_code(cenv, P_HELPER), new_code(cenv, P_STAFF)
    ticket = lookup(cenv, a)[1]["ticket"]
    rec = rid()
    s1, b1 = register(cenv, ticket, "check_in", rec)
    s2, b2 = register(cenv, ticket, "check_in", rec)
    assert (s1, s2) == (201, 200) and b1 == b2 and len(ledger(cenv)) == 1
    other = lookup(cenv, b)[1]["ticket"]
    status, body = register(cenv, other, "check_in", rec)
    assert status == 409 and body["error"] == "record_id_reused" and len(ledger(cenv)) == 1
    assert register(cenv, ticket, "check_out", rec)[1]["error"] == "record_id_reused"


def test_tickets_expire_and_cannot_be_tampered_or_moved(cenv):
    code = new_code(cenv)
    ticket = lookup(cenv, code, as_=STAFF_A)[1]["ticket"]
    assert register(cenv, ticket, "check_in", as_=OWNER_A)[1]["error"] == "invalid_ticket"  # another device user
    assert ccall(cenv, "POST", REGISTER, body={"ticket": ticket, "kind": "check_in", "recordId": rid()},
                 location=LOC_A2, as_=STAFF_A)[0] in (400, 403, 404)
    payload, sig = ticket.split(".")
    for bad in (payload + "." + "0" * 64, payload + "A." + sig, "x." + sig, ticket + ".x", "", None, 5, "nodot"):
        status, body = ccall(cenv, "POST", REGISTER, body={"ticket": bad, "kind": "check_in", "recordId": rid()},
                             as_=STAFF_A)
        assert status == 400 and body["error"] == "invalid_ticket"
    cenv.clock.value = NOW + timedelta(seconds=61)
    assert register(cenv, ticket, "check_in", as_=STAFF_A)[1]["error"] == "ticket_expired"
    assert ledger(cenv) == []


def test_ticket_from_another_tenant_is_refused(cenv):
    b_code = new_code(cenv, P_B, as_=OWNER_B)
    ticket = ccall(cenv, "POST", LOOKUP, body={"code": b_code}, as_=OWNER_B, location=LOC_B)[1]["ticket"]
    status, body = ccall(cenv, "POST", REGISTER, body={"ticket": ticket, "kind": "check_in", "recordId": rid()},
                         as_=OWNER_A)
    assert status == 400 and body["error"] == "invalid_ticket"


def test_ticket_is_checked_in_constant_time_and_person_is_reloaded(cenv, monkeypatch):
    code = new_code(cenv)
    ticket = lookup(cenv, code)[1]["ticket"]
    from shared import safe_compare
    calls = []
    real = safe_compare.equal
    monkeypatch.setattr(safe_compare, "equal", lambda a, b: calls.append(1) or real(a, b))
    assert register(cenv, ticket, "check_in")[0] == 201 and calls
    ticket = lookup(cenv, code)[1]["ticket"]
    assert put_person(cenv, P_HELPER, active=False, version=1)[0] == 200  # deactivated after the lookup
    assert register(cenv, ticket, "check_out")[1]["error"] == "invalid_ticket"


def test_register_validates_the_body(cenv):
    ticket = lookup(cenv, new_code(cenv))[1]["ticket"]
    assert ccall(cenv, "POST", REGISTER, body={"ticket": ticket, "kind": "correction", "recordId": rid()})[0] == 400
    assert ccall(cenv, "POST", REGISTER, body={"ticket": ticket, "kind": "check_in", "recordId": "x"})[0] == 400
    assert ccall(cenv, "POST", REGISTER, body={"ticket": ticket, "kind": "check_in", "recordId": rid(),
                                               "personId": P_STAFF})[0] == 400  # no choosing someone else
    assert ccall(cenv, "POST", LOOKUP, body={"code": "482915", "x": 1})[0] == 400


# --- ledger views and export --------------------------------------------------------------------------

def test_views_and_exports_show_the_method(cenv):
    code = new_code(cenv)
    assert by_code(cenv, code, "check_in", as_=STAFF_A)[0] == 201
    assert check(cenv, "check-in", person=P_STAFF)[0] == 201
    status, day = call(cenv, "GET", BASE, query={"day": DAY})
    methods = {r["name"]: r["method"] for r in day["records"]}
    assert methods == {"Hugo Hjälpreda": "code", "Sara Personal": "login"}
    assert all("deviceUserId" not in r for r in day["records"])  # H1 never shows the device
    status, insp = call(cenv, "GET", BASE + "/inspection", query={"day": DAY})
    row = next(r for r in insp["records"] if r["name"] == "Hugo Hjälpreda")
    assert row["method"] == "code" and row["deviceUserId"] == STAFF_A_SUB
    status, js = call(cenv, "GET", BASE + "/export", query={"from": DAY, "to": DAY, "format": "json"})
    rows = {r["name"]: r for r in js["records"] if r["kind"] == "check_in"}
    assert rows["Hugo Hjälpreda"]["method"] == "code" and rows["Hugo Hjälpreda"]["deviceUserId"] == STAFF_A_SUB
    assert rows["Sara Personal"]["method"] == "login" and "deviceUserId" not in rows["Sara Personal"]
    status, csv_out = call(cenv, "GET", BASE + "/export", query={"from": DAY, "to": DAY, "format": "csv"})
    lines = csv_out["content"].lstrip("\ufeff").split("\r\n")
    assert js["chainOk"] and csv_out["chainOk"]
    anna = next(l for l in lines if "Hugo" in l)
    sara = next(l for l in lines if "Sara Personal" in l)
    # the simple CSV has no method column, but a code registration says so in Anmärkning
    assert anna.count(";") == 5 and anna.endswith(";Registrerad med kod") and STAFF_A_SUB not in csv_out["content"]
    assert sara.count(";") == 5 and "kod" not in sara.lower().replace("personal", "")
    # a correction by the owner stays beside the original, which keeps its method
    status, fixed = call(cenv, "POST", BASE + "/corrections", body={
        "recordId": rid(), "correctsSeq": 1, "personId": P_HELPER, "kind": "check_in",
        "eventTime": "2026-11-05T07:30:00Z", "reason": "Kom tidigare"})
    assert status == 201
    status, insp = call(cenv, "GET", BASE + "/inspection", query={"day": DAY})
    fixed_row = next(r for r in insp["records"] if r["name"] == "Hugo Hjälpreda")
    assert fixed_row["original"]["method"] == "code" and fixed_row["original"]["deviceUserId"] == STAFF_A_SUB
    # presence works from a code check-in
    status, day = call(cenv, "GET", BASE, query={"day": DAY})
    assert {p["name"] for p in day["present"]} == {"Hugo Hjälpreda", "Sara Personal"}
    assert all("personalIdentity" not in p for p in day["present"])


# --- no code in logs, rows or events ----------------------------------------------------------------------

def test_a_code_never_reaches_logs_events_rows_or_exports(cenv, caplog):
    caplog.set_level(logging.INFO)
    code = new_code(cenv)
    lookup(cenv, "482915")
    lookup(cenv, code)
    by_code(cenv, code, "check_in")
    for _ in range(6):
        lookup(cenv, "482915", sub="x", ip="1.1.1.1")
    ccall(cenv, "DELETE", PCODE, person=P_HELPER)
    haystack = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith(("boto", "moto", "urllib"))) + json.dumps(cenv.published, default=str) \
        + json.dumps(all_state_items(), default=str) + json.dumps(
            [dict(r) for r in ledger(cenv)], default=str)
    for secret in (code, "482915", pl.code_hmac(TENANT_A, code)):
        assert secret not in haystack
    status, export = call(cenv, "GET", BASE + "/export", query={"from": DAY, "to": DAY, "format": "csv"})
    assert code not in export["content"]


def test_error_bodies_never_echo_the_code(cenv):
    for body in ({"code": "482915"}, {"code": "12ab"}):
        status, out = ccall(cenv, "POST", LOOKUP, body=body)
        assert "482915" not in json.dumps(out) and "12ab" not in json.dumps(out)


# --- offboarding -------------------------------------------------------------------------------------------

def test_purge_removes_code_rows_and_lock_counters_but_not_the_ledger(cenv):
    code = new_code(cenv)
    by_code(cenv, code, "check_in")
    for _ in range(6):
        lookup(cenv, "482915", sub="y", ip="2.2.2.2")
    assert any(r["SK"].startswith("CODELOCK#") for r in all_state_items())
    cenv.api.handler({"hook": "tenant.purge", "tenantId": TENANT_A, "locationIds": [LOC_A, LOC_A2]})
    left = [r["SK"] for r in all_state_items() if r.get("tenantId") == TENANT_A or r["PK"] == f"LOCATION#{LOC_A}"]
    assert left == ["HEAD"]
    assert len(ledger(cenv)) == 1
    assert [r["SK"] for r in all_state_items() if r["PK"] == f"TENANT#{TENANT_B}"]  # tenant B untouched


def test_correction_rows_carry_no_registration_method(env):
    _, original = check(env, "check-in", person=P_HELPER)
    status, _ = call(env, "POST", BASE + "/corrections", body={
        "recordId": rid(), "correctsSeq": original["seq"], "personId": P_HELPER, "kind": "check_in",
        "eventTime": "2026-11-05T07:15:00Z", "reason": "Kom tidigare"})
    assert status == 201
    records = ledger(env)
    fix = [r for r in records if r["kind"] == "correction"][0]
    assert "method" not in pl.export_record(fix)
    assert "method" not in pl._row(fix, with_identity=True)
    assert "method" not in env.api._record_view(fix, with_identity=True)
    assert env.api._record_view(records[0])["method"] == "login"


def test_lockout_covers_the_whole_ipv6_network(cenv):
    code = new_code(cenv)
    for i in range(5):
        assert lookup(cenv, "482915", sub=f"dev-{i}", as_=OWNER_A, ip=f"2001:db8:1:2::{i + 1}")[0] == 422
    assert lookup(cenv, code, sub="fresh-device", as_=OWNER_A, ip="2001:db8:1:2:aaaa::9")[0] == 429
    assert lookup(cenv, code, sub="another-device", as_=OWNER_A, ip="2001:db8:1:3::1")[0] == 200
