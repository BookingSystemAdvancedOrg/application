"""shared/dev_mail.py: which recipients dev really sends to (everyone but fiction), prod always."""

import pytest

from shared import dev_mail


@pytest.fixture(autouse=True)
def dev(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "dev")


@pytest.mark.parametrize("phone", [
    "+46701740605", "+46701740699", "+46701740650", "+46313900600", "+46313900699", "+46846500400",
    "+46846500499", "+46406280400", "+46406280499", "+46980319200", "+46980319299",
    "0701740610", "0046701740610", "070-174 06 10", "+46 70 174 06 10",
    "0313900650",
])
def test_fiction_numbers(phone):
    assert dev_mail.fiction_phone(phone) is True
    assert dev_mail.deliver_sms(phone) is False


@pytest.mark.parametrize("phone", [
    "+46701234567", "+46701740604", "+46701740700", "+46313900599", "+46313900700", "+4520123456",
    "0701234567", "0046701234567", "+4670174061", "+467017406100", "", "+", "abc", None, 12345, "+447700900123",
])
def test_real_numbers_and_junk_are_not_fiction(phone):
    assert dev_mail.fiction_phone(phone) is False


@pytest.mark.parametrize("phone", ["+46701234567", "0701234567", "0046701234567", "+4520123456"])
def test_dev_delivers_sms_to_normal_numbers(phone):
    assert dev_mail.deliver_sms(phone) is True


@pytest.mark.parametrize("address", [
    "a@example.se", "a@example.com", "a@mail.example.se", "a@deep.mail.example.se", "A@EXAMPLE.SE",
    " a@Example.org ", "a@restaurang.test", "a@test", "a@x.invalid", "a@site.localhost", "a@localhost",
    "a@example",
])
def test_fiction_addresses(address):
    assert dev_mail.fiction_address(address) is True
    assert dev_mail.deliver_email(address) is False


@pytest.mark.parametrize("address", [
    "a@gmail.com", "a@roma.se", "a@mail.roma.se", "a@examples.se", "a@myexample.se", "a@test.se",
    "a@invalid.com", "a@booqy.se", "example@gmail.com", "a.example@roma.se",
])
def test_real_addresses_are_not_fiction(address):
    assert dev_mail.fiction_address(address) is False
    assert dev_mail.deliver_email(address) is True


@pytest.mark.parametrize("address", [None, "", "no-at-sign", 5, ["a@b.se"]])
def test_junk_is_neither_fiction_nor_delivered(address):
    assert dev_mail.fiction_address(address) is False
    assert dev_mail.deliver_email(address) is False


def test_prod_answers_false_to_deliver(monkeypatch):
    """In prod the module says False to deliver_*: callers never consult it there (no outbox),
    and the notification tests prove prod sends everything."""
    monkeypatch.setenv("ENVIRONMENT", "prod")
    assert dev_mail.deliver_email("a@gmail.com") is False
    assert dev_mail.deliver_sms("+46701234567") is False
