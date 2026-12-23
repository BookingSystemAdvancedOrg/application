"""Only the owner (or Booqy) changes a colleague's login e-mail: staff the
owner granted Personal could otherwise take the account over."""

from types import SimpleNamespace

from shared import tenant
from test_manage_user import (CALLER_SUB, TARGET_SUB, app_state, assert_response, make_event,  # noqa: F401
                              put_user, response_body, user_item)
from tenant_support import TENANT_A


def test_staff_with_personal_cannot_change_a_colleagues_email(app_state, monkeypatch):
    app, user_table, cognito = app_state
    put_user(user_table, user_item(sub=TARGET_SUB, email="b@example.com"))
    ctx = SimpleNamespace(role="staff_user", sub=CALLER_SUB, tenant_id=TENANT_A)
    monkeypatch.setattr(tenant, "for_jwt", lambda event, **kwargs: ctx)
    monkeypatch.setattr(tenant, "staff_location", lambda sub, tenant_id: "location-id")

    response = app.handler(make_event(method="PUT", proxy=TARGET_SUB, groups='["staff_user"]',
                                      body={"email": "attacker@example.com"}), None)

    assert_response(response, 403)
    cognito.admin_update_user_attributes.assert_not_called()
    assert response_body(response)["reason"] == "email_owner_only"
    item = user_table.get_item(Key={"PK": f"USER#{TARGET_SUB}", "SK": "PROFILE"})["Item"]
    assert item["email"] == "b@example.com"
