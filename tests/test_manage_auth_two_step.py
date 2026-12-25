"""manage-auth: optional two-step login with an authenticator app.

/auth/mfa/status, start, verify and off work with the caller's own access
token (Cognito checks it); the code at sign-in goes through /auth/challenge.
"""

import base64
import json
import logging
from unittest.mock import Mock

import pytest
from botocore.exceptions import EndpointConnectionError

from test_manage_auth import _GuardTable, app, auth_event, cognito_error  # noqa: F401

SUB = "0a1b2c3d-1111-2222-3333-444455556666"
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
CODE = "123456"
PASSWORD = "Example123!"
SCOPE = "aws.cognito.signin.user.admin"


def token(**claims):
    body = {"sub": SUB, "client_id": "local-test-client", "role": "owner_user", "scope": SCOPE, **claims}
    part = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"head.{part}.signature"


def user(on=False):
    return {"Username": SUB, "UserAttributes": [{"Name": "sub", "Value": SUB},
                                                {"Name": "email", "Value": "owner+1@example.com"}],
            **({"UserMFASettingList": ["SOFTWARE_TOKEN_MFA"]} if on else {})}


@pytest.fixture
def cognito(app):  # noqa: F811
    client = Mock()
    client.get_user.return_value = user()
    client.associate_software_token.return_value = {"SecretCode": SECRET}
    client.verify_software_token.return_value = {"Status": "SUCCESS"}
    client.set_user_mfa_preference.return_value = {}
    challenge = {"ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "s" * 20,
                                         "ChallengeParameters": {"USER_ID_FOR_SRP": SUB}}
    signed_in = {"AuthenticationResult": {
        "AccessToken": "a", "IdToken": "i", "RefreshToken": "side-session", "ExpiresIn": 3600, "TokenType": "Bearer"}}
    # As Cognito: the code is asked for only once two-step login is on.
    client.initiate_auth.side_effect = lambda **_: (
        challenge if client.get_user.return_value.get("UserMFASettingList") else signed_in)
    client.respond_to_auth_challenge.return_value = signed_in
    app._cognito_client = client
    return client


@pytest.fixture
def guard(app, monkeypatch):  # noqa: F811
    from shared import request_guard

    monkeypatch.setenv("REQUEST_GUARD_TABLE_NAME", "guard")
    table = _GuardTable()
    monkeypatch.setattr(request_guard, "table", lambda name: table)
    frozen = app._now()
    monkeypatch.setattr(app, "_now", lambda: frozen)
    return table


def call(app, action, body=None, access_token=None):  # noqa: F811
    event = auth_event(f"mfa/{action}", body or {})
    event["headers"] = {"authorization": f"Bearer {access_token or token()}"}
    response = app.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def answer_code(app, code=CODE, username=SUB, session=None):  # noqa: F811
    session = session or app._signed_session(username, "s" * 20)
    response = app.handler(auth_event("challenge", {
        "challengeName": "SOFTWARE_TOKEN_MFA", "session": session, "username": username,
        "responses": {"SOFTWARE_TOKEN_MFA_CODE": code}}), None)
    return response["statusCode"], json.loads(response["body"])


# --- turning it on ------------------------------------------------------------------

def test_status_says_whether_it_is_on(app, cognito):  # noqa: F811
    assert call(app, "status") == (200, {"enabled": False})
    cognito.get_user.return_value = user(on=True)
    assert call(app, "status") == (200, {"enabled": True})


def test_start_gives_the_key_and_turns_nothing_on(app, cognito):  # noqa: F811
    status, body = call(app, "start")

    assert status == 200
    assert body["secret"] == SECRET
    assert body["otpauthUri"] == (
        f"otpauth://totp/Booqy%20dev:owner%2B1%40example.com?secret={SECRET}&issuer=Booqy%20dev")
    cognito.associate_software_token.assert_called_once_with(AccessToken=token())
    cognito.set_user_mfa_preference.assert_not_called()


def test_the_key_is_never_cached(app, cognito):  # noqa: F811
    event = auth_event("mfa/start", {})
    event["headers"] = {"Authorization": f"Bearer {token()}"}
    assert app.handler(event, None)["headers"]["Cache-Control"] == "no-store"


def test_verify_turns_it_on_with_the_callers_own_token(app, cognito):  # noqa: F811
    assert call(app, "verify", {"password": PASSWORD, "code": " 123 456 "}) == (200, {"enabled": True})

    cognito.verify_software_token.assert_called_once_with(AccessToken=token(), UserCode=CODE)
    cognito.set_user_mfa_preference.assert_called_once_with(
        AccessToken=token(), SoftwareTokenMfaSettings={"Enabled": True, "PreferredMfa": True})


@pytest.mark.parametrize("wrong", ["EnableSoftwareTokenMFAException", "CodeMismatchException", "ERROR"])
def test_a_wrong_code_turns_nothing_on(app, cognito, wrong):  # noqa: F811
    if wrong == "ERROR":
        cognito.verify_software_token.return_value = {"Status": "ERROR"}
    else:
        cognito.verify_software_token.side_effect = cognito_error(wrong)

    status, body = call(app, "verify", {"password": PASSWORD, "code": "000000"})

    assert (status, body["code"]) == (400, "invalid_code")
    cognito.set_user_mfa_preference.assert_not_called()


@pytest.mark.parametrize("action", ["start", "verify"])
def test_a_running_second_step_is_never_replaced(app, cognito, action):  # noqa: F811
    cognito.get_user.return_value = user(on=True)

    status, body = call(app, action, {"password": PASSWORD, "code": CODE})

    assert (status, body["error"]) == (409, "two_step_already_on")
    cognito.associate_software_token.assert_not_called()
    cognito.verify_software_token.assert_not_called()


def test_turning_it_on_needs_the_password(app, cognito, guard):  # noqa: F811
    """A tablet left signed in: a colleague must not tie the account to their own phone."""
    assert call(app, "verify", {"code": CODE})[0] == 400
    cognito.initiate_auth.side_effect = cognito_error("NotAuthorizedException", "Incorrect username or password.")
    answers = [call(app, "verify", {"password": "guess", "code": CODE}) for _ in range(6)]
    assert [a[0] for a in answers] == [400] * 5 + [429]
    assert answers[0][1]["code"] == "wrong_password"
    cognito.verify_software_token.assert_not_called()
    cognito.set_user_mfa_preference.assert_not_called()


def test_checking_the_password_leaves_no_session_behind(app, cognito):  # noqa: F811
    cognito.verify_software_token.side_effect = cognito_error("EnableSoftwareTokenMFAException")
    assert call(app, "verify", {"password": PASSWORD, "code": CODE})[0] == 400
    assert cognito.initiate_auth.call_args.kwargs["AuthParameters"]["USERNAME"] == "owner+1@example.com"
    assert cognito.revoke_token.call_args.kwargs["Token"] == "side-session"


# --- the limit on codes -------------------------------------------------------------

def test_five_wrong_codes_per_user_whatever_the_route(app, cognito, guard):  # noqa: F811
    cognito.verify_software_token.side_effect = cognito_error("EnableSoftwareTokenMFAException")
    cognito.respond_to_auth_challenge.side_effect = cognito_error("CodeMismatchException")

    assert [call(app, "verify", {"password": PASSWORD, "code": "000000"})[0] for _ in range(2)] == [400] * 2
    assert [answer_code(app)[0] for _ in range(4)] == [400, 400, 400, 429]
    assert cognito.respond_to_auth_challenge.call_count == 3
    # Someone else is not affected.
    assert answer_code(app, username="another-user")[0] == 400


@pytest.mark.parametrize("username", ["owner+1@example.com", SUB.upper(), f"{SUB} ", "another-user"])
def test_a_login_session_works_only_for_its_own_user_id(app, cognito, guard, username):  # noqa: F811
    session = app._signed_session(SUB, "s" * 20)
    status, body = answer_code(app, username=username, session=session)
    assert (status, body["code"]) == (401, "session_expired")
    cognito.respond_to_auth_challenge.assert_not_called()


def test_nobody_without_the_password_uses_up_the_tries(app, cognito, guard):  # noqa: F811
    cognito.respond_to_auth_challenge.side_effect = cognito_error("CodeMismatchException")
    assert [answer_code(app, session="A" * 200)[0] for _ in range(8)] == [401] * 8
    assert answer_code(app)[0] == 400


def test_right_codes_are_not_counted(app, cognito, guard):  # noqa: F811
    assert [answer_code(app)[0] for _ in range(8)] == [200] * 8


@pytest.mark.parametrize("error", [cognito_error("NotAuthorizedException", "Invalid session for the user."),
                                   EndpointConnectionError(endpoint_url="https://cognito")])
def test_nobody_is_locked_out_by_answers_that_tested_no_code(app, cognito, guard, error):  # noqa: F811
    cognito.respond_to_auth_challenge.side_effect = error
    assert 429 not in [answer_code(app)[0] for _ in range(8)]


# --- signing in ---------------------------------------------------------------------

def test_login_asks_for_the_code_and_the_code_signs_in(app, cognito):  # noqa: F811
    cognito.get_user.return_value = user(on=True)
    login = app.handler(auth_event("login", {"username": "owner@example.com", "password": PASSWORD}), None)
    body = json.loads(login["body"])
    assert (body["status"], body["challengeName"], body["challengeUsername"]) == (
        "challenge", "SOFTWARE_TOKEN_MFA", SUB)

    assert answer_code(app, "123 456", session=body["session"])[1]["status"] == "authenticated"
    sent = cognito.respond_to_auth_challenge.call_args.kwargs
    assert sent["Session"] == "s" * 20
    assert sent["ChallengeResponses"] == {
        "USERNAME": SUB, "SECRET_HASH": app._secret_hash(SUB), "SOFTWARE_TOKEN_MFA_CODE": CODE}


@pytest.mark.parametrize(("error", "message", "status", "code"), [
    ("CodeMismatchException", "", 400, "invalid_code"),
    ("ExpiredCodeException", "Your software token has already been used once.", 400, "code_already_used"),
    ("NotAuthorizedException", "Invalid session for the user, session is expired.", 401, "session_expired"),
    ("NotAuthorizedException", "User is disabled.", 403, "account_disabled"),
    ("TooManyRequestsException", "", 429, "too_many_attempts"),
    # The tokens are made in this step, so the trigger refuses here, not at the password.
    ("UserLambdaValidationException", "", 403, "account_not_provisioned"),
    ("InternalErrorException", "", 502, "authentication_service_unavailable"),
])
def test_what_the_code_step_answers(app, cognito, error, message, status, code):  # noqa: F811
    cognito.respond_to_auth_challenge.side_effect = cognito_error(error, message)
    got, body = answer_code(app)
    assert (got, body.get("code", body["error"])) == (status, code)


@pytest.mark.parametrize("session", ["x", ".", "s" * 20, "s" * 20 + "." + "0" * 64, "s" * 20 + ".\u00e5"])
def test_a_made_up_session_is_not_a_fault_of_ours(app, cognito, session):  # noqa: F811
    status, body = answer_code(app, session=session)
    assert (status, body["code"]) == (401, "session_expired")
    cognito.respond_to_auth_challenge.assert_not_called()


@pytest.mark.parametrize("code", ["", "12345", "1234567", "abcdef"])
def test_a_code_is_six_digits(app, cognito, code):  # noqa: F811
    assert answer_code(app, code)[0] == 400
    assert call(app, "verify", {"password": PASSWORD, "code": code})[0] == 400
    cognito.respond_to_auth_challenge.assert_not_called()
    cognito.verify_software_token.assert_not_called()


def test_nobody_is_asked_for_a_code_before_turning_it_on(app, cognito):  # noqa: F811
    login = app.handler(auth_event("login", {"username": "owner@example.com", "password": PASSWORD}), None)
    assert json.loads(login["body"])["status"] == "authenticated"


def test_a_forgotten_password_does_not_skip_the_code(app, cognito):  # noqa: F811
    cognito.get_user.return_value = user(on=True)
    cognito.confirm_forgot_password.return_value = {}
    reset = app.handler(auth_event("reset-password", {
        "username": "owner@example.com", "code": CODE, "newPassword": "NewPassword123!"}), None)
    # No tokens from the reset itself, and the second step is left on.
    assert json.loads(reset["body"]) == {"status": "reset"}
    cognito.set_user_mfa_preference.assert_not_called()
    login = app.handler(auth_event("login", {"username": "owner@example.com", "password": "NewPassword123!"}), None)
    assert json.loads(login["body"])["challengeName"] == "SOFTWARE_TOKEN_MFA"


# --- turning it off -----------------------------------------------------------------

def test_off_needs_the_password_and_a_current_code(app, cognito):  # noqa: F811
    cognito.get_user.return_value = user(on=True)

    assert call(app, "off", {"password": PASSWORD, "code": CODE}) == (200, {"enabled": False})

    assert cognito.initiate_auth.call_args.kwargs["AuthParameters"]["USERNAME"] == "owner+1@example.com"
    assert cognito.respond_to_auth_challenge.call_args.kwargs["ChallengeResponses"]["SOFTWARE_TOKEN_MFA_CODE"] == CODE
    cognito.set_user_mfa_preference.assert_called_once_with(
        AccessToken=token(), SoftwareTokenMfaSettings={"Enabled": False, "PreferredMfa": False})
    # The sign-in that checked them leaves no session behind.
    assert cognito.revoke_token.call_args.kwargs["Token"] == "side-session"


@pytest.mark.parametrize("body", [{}, {"password": PASSWORD}, {"code": CODE}, {"password": PASSWORD, "code": "12"}])
def test_off_without_a_code_or_password_is_refused(app, cognito, body):  # noqa: F811
    cognito.get_user.return_value = user(on=True)
    assert call(app, "off", body)[0] == 400
    cognito.set_user_mfa_preference.assert_not_called()


def test_off_with_a_wrong_code_or_password_is_refused_and_limited(app, cognito, guard):  # noqa: F811
    cognito.get_user.return_value = user(on=True)
    body = {"password": PASSWORD, "code": "000000"}
    cognito.respond_to_auth_challenge.side_effect = cognito_error("CodeMismatchException")
    assert call(app, "off", body)[1]["code"] == "invalid_code"
    cognito.initiate_auth.side_effect = cognito_error("NotAuthorizedException", "Incorrect username or password.")
    # 400, not 401: the session is fine, only the typed password is wrong.
    status, answer = call(app, "off", body)
    assert (status, answer["code"]) == (400, "wrong_password")

    assert [call(app, "off", body)[0] for _ in range(4)] == [400, 400, 400, 429]
    cognito.set_user_mfa_preference.assert_not_called()


def test_a_refused_check_is_not_a_401(app, cognito):  # noqa: F811
    """A 401 would make the admin app renew a session that is fine and send it all again."""
    cognito.get_user.return_value = user(on=True)
    cognito.respond_to_auth_challenge.side_effect = cognito_error("NotAuthorizedException", "Password attempts exceeded")
    assert call(app, "off", {"password": PASSWORD, "code": CODE})[0] == 400
    cognito.set_user_mfa_preference.assert_not_called()


def test_off_when_it_is_already_off_changes_nothing(app, cognito):  # noqa: F811
    assert call(app, "off", {"password": PASSWORD, "code": CODE}) == (200, {"enabled": False})
    cognito.initiate_auth.assert_not_called()


# --- who may call -------------------------------------------------------------------

@pytest.mark.parametrize("action", ["status", "start", "verify", "off"])
def test_a_valid_token_from_this_app_is_required(app, cognito, action):  # noqa: F811
    body = {"code": CODE, "password": PASSWORD}
    missing = auth_event(f"mfa/{action}", body)
    assert app.handler(missing, None)["statusCode"] == 401
    cognito.get_user.assert_not_called()

    # Cognito accepts any pool's token in GetUser: another app's is refused here.
    assert call(app, action, body, token(client_id="operator-client"))[0] == 401
    # Booqy support signs in with single-use accounts.
    assert call(app, action, body, token(role="super_user"))[0] == 403

    cognito.get_user.side_effect = cognito_error("NotAuthorizedException", "Access Token has been revoked")
    assert call(app, action, body)[0] == 401
    cognito.associate_software_token.assert_not_called()
    cognito.set_user_mfa_preference.assert_not_called()


def test_only_post_and_only_known_actions(app, cognito):  # noqa: F811
    event = auth_event("mfa/start", {})
    event["requestContext"]["http"]["method"] = "GET"
    assert app.handler(event, None)["statusCode"] == 405
    assert call(app, "reset")[0] == 404


def test_no_key_or_code_in_the_logs(app, cognito, guard, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    call(app, "start")
    call(app, "verify", {"password": PASSWORD, "code": CODE})
    cognito.verify_software_token.side_effect = cognito_error("EnableSoftwareTokenMFAException", f"bad {CODE}")
    cognito.respond_to_auth_challenge.side_effect = cognito_error("InternalErrorException", f"bad {CODE}")
    call(app, "verify", {"password": PASSWORD, "code": CODE})
    answer_code(app)
    cognito.get_user.return_value = user(on=True)
    call(app, "off", {"password": PASSWORD, "code": CODE})
    for secret in (SECRET, CODE, PASSWORD, token(), "owner"):
        assert secret not in caplog.text
