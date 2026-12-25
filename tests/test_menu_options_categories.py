"""Menu: allergens, option groups, the location's own categories, dishes
without a photo, price validation and the stale-save check (manage-menu,
get-menu, shared/menu.py)."""

import importlib.util
import json
from decimal import Decimal
from pathlib import Path

import pytest

from shared import menu
from test_manage_menu import (  # noqa: F401  (fixture)
    ITEM_ID, LOCATION_ID, app_and_table, get_item, make_event, menu_item, put_item, response_body, valid_body,
)

GET_MENU = Path(__file__).parents[1] / "functions" / "get-menu" / "app.py"


def _get_menu_app():
    spec = importlib.util.spec_from_file_location("get_menu_app_options", GET_MENU)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- prices ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ['"abc"', '"89,50"', '"89.50"', "-10", "1.234", "null", "true", '""', "10000.01"])
def test_bad_prices_get_400_and_nothing_is_saved(app_and_table, raw):
    app, table = app_and_table
    body = json.dumps(valid_body(price=0)).replace('"price": 0', f'"price": {raw}')
    response = app.handler(make_event(method="POST", body=body), None)
    assert response["statusCode"] == 400
    assert response_body(response)["field"] == "price"
    assert table.scan()["Items"] == []


@pytest.mark.parametrize("raw, stored", [("89.5", Decimal("89.5")), ("0", Decimal("0")), ("10000", Decimal("10000"))])
def test_good_prices_are_saved(app_and_table, raw, stored):
    app, _ = app_and_table
    body = json.dumps(valid_body(price=0)).replace('"price": 0', f'"price": {raw}')
    assert app.handler(make_event(method="POST", body=body), None)["statusCode"] == 201
    assert get_item(app_and_table[1])["price"] == stored


def test_price_kr_unit():
    assert menu.price_kr(Decimal("89.50")) == Decimal("89.5")
    assert menu.price_kr(Decimal("100.00")) == Decimal("100")
    for bad in ("12", True, Decimal("-1"), Decimal("1.001"), Decimal("NaN"), Decimal("10000.01")):
        with pytest.raises(ValueError):
            menu.price_kr(bad)


# --- photo optional -------------------------------------------------------------------

def test_dish_without_photo_is_created_and_listed(app_and_table):
    app, table = app_and_table
    body = valid_body()
    del body["imageKey"]
    response = app.handler(make_event(method="POST", body=body), None)
    assert response["statusCode"] == 201
    assert response_body(response)["imageKey"] is None
    assert "imageKey" not in get_item(table)
    public = _get_menu_app().handler(
        {"requestContext": {"http": {"method": "GET"}}, "pathParameters": {"locationId": LOCATION_ID}}, None)
    assert json.loads(public["body"])["items"][0]["imageKey"] is None


def test_photo_can_be_removed(app_and_table):
    app, table = app_and_table
    put_item(table)
    response = app.handler(make_event(method="PUT", proxy=f"items/{ITEM_ID}", body={"imageKey": None}), None)
    assert response["statusCode"] == 200
    assert "imageKey" not in get_item(table)


# --- allergens and options -------------------------------------------------------------

OPTIONS = [{"name": "Storlek", "required": True, "maxChoices": 1,
            "choices": [{"name": "Normal", "price": 0}, {"name": "Stor", "price": 30}]},
           {"name": "Extra", "choices": [{"name": "Ost", "price": 10.5}, {"name": "Bacon", "price": 15}],
            "maxChoices": 2}]


def test_allergens_and_options_are_stored_and_shown_to_guests(app_and_table):
    app, table = app_and_table
    body = valid_body(allergens=["milk", "gluten"], options=OPTIONS)
    response = app.handler(make_event(method="POST", body=body), None)
    assert response["statusCode"] == 201, response["body"]
    saved = response_body(response)
    assert saved["allergens"] == ["gluten", "milk"]  # EU order
    assert saved["options"][1] == {"name": "Extra", "required": False, "maxChoices": 2,
                                   "choices": [{"name": "Ost", "price": 10.5}, {"name": "Bacon", "price": 15}]}
    public = json.loads(_get_menu_app().handler(
        {"requestContext": {"http": {"method": "GET"}}, "pathParameters": {"locationId": LOCATION_ID}}, None)["body"])
    assert public["items"][0]["allergens"] == ["gluten", "milk"]
    assert public["items"][0]["options"][0]["choices"][1] == {"name": "Stor", "price": 30}
    cleared = app.handler(make_event(method="PUT", proxy=f"items/{ITEM_ID}",
                                     body={"allergens": [], "options": None}), None)
    assert response_body(cleared)["allergens"] == [] and response_body(cleared)["options"] == []
    assert "options" not in get_item(table) and "allergens" not in get_item(table)


@pytest.mark.parametrize("field, value", [
    ("allergens", ["peanut"]),
    ("allergens", ["milk", "milk"]),
    ("allergens", "milk"),
    ("options", [{"name": "Storlek", "choices": []}]),
    ("options", [{"name": "", "choices": [{"name": "A", "price": 0}]}]),
    ("options", [{"name": "S", "choices": [{"name": "A", "price": -5}]}]),
    ("options", [{"name": "S", "choices": [{"name": "A", "price": "5"}]}]),
    ("options", [{"name": "S", "choices": [{"name": "A", "price": 1.005}]}]),
    ("options", [{"name": "S", "maxChoices": 2, "choices": [{"name": "A", "price": 0}]}]),
    ("options", [{"name": "S", "choices": [{"name": "A", "price": 0}, {"name": "a", "price": 0}]}]),
    ("options", [{"name": "S", "choices": [{"name": "A", "price": 0}]},
                 {"name": "s", "choices": [{"name": "A", "price": 0}]}]),
    ("options", [{"name": "S", "required": "yes", "choices": [{"name": "A", "price": 0}]}]),
])
def test_bad_allergens_and_options_are_refused(app_and_table, field, value):
    app, table = app_and_table
    response = app.handler(make_event(method="POST", body=valid_body(**{field: value})), None)
    assert response["statusCode"] == 400
    assert table.scan()["Items"] == []


def test_choose_options_unit():
    item = {"options": menu.validate_options({"options": json.loads(json.dumps(OPTIONS), parse_float=Decimal,
                                                                   parse_int=Decimal)})["options"]}
    extra, chosen = menu.choose_options(item, [{"group": "Extra", "choice": "Bacon"},
                                               {"group": "Storlek", "choice": "Stor"},
                                               {"group": "Extra", "choice": "Ost"}])
    assert extra == 3000 + 1050 + 1500
    assert [c["choice"] for c in chosen] == ["Stor", "Ost", "Bacon"]
    with pytest.raises(ValueError, match="option_required"):
        menu.choose_options(item, [])
    assert menu.choose_options({}, []) == (0, [])
    with pytest.raises(ValueError, match="option_invalid"):
        menu.choose_options({}, [{"group": "Storlek", "choice": "Stor"}])


# --- stale save (two tabs) ---------------------------------------------------------------

def test_second_stale_save_gets_409_and_changes_nothing(app_and_table, monkeypatch):
    app, table = app_and_table
    monkeypatch.setattr(app, "_utc_now", lambda: "2026-11-14T12:00:00.123456Z")
    put_item(table)
    loaded = get_item(table)["updatedAt"]
    first = app.handler(make_event(method="PUT", proxy=f"items/{ITEM_ID}",
                                   body={"price": 99, "expectedUpdatedAt": loaded}), None)
    assert first["statusCode"] == 200
    second = app.handler(make_event(method="PUT", proxy=f"items/{ITEM_ID}",
                                    body={"price": 120, "expectedUpdatedAt": loaded}), None)
    assert second["statusCode"] == 409
    body = response_body(second)
    assert body["code"] == "stale_item" and body["item"]["price"] == 99
    assert get_item(table)["price"] == 99


def test_expected_updated_at_is_only_for_updates(app_and_table):
    app, _ = app_and_table
    response = app.handler(make_event(method="POST", body=valid_body(expectedUpdatedAt="x")), None)
    assert response["statusCode"] == 400


# --- categories ----------------------------------------------------------------------------

def _put_categories(app, body):
    return app.handler(make_event(method="PUT", proxy="categories", body=body), None)


def _protected_categories():
    return json.loads(_get_menu_app().handler(
        make_event(method="GET", proxy="categories"), None)["body"])


def test_defaults_until_the_owner_changes_them(app_and_table):
    assert _protected_categories() == {"categories": menu.default_categories(), "version": 0}


def test_create_rename_reorder_and_delete_categories(app_and_table):
    app, table = app_and_table
    cats = [{"categoryId": "drinks", "name": "Drycker"}, {"name": "Pizzor"}, {"categoryId": "mains", "name": "Pasta"},
            {"categoryId": "starters", "name": "Förrätter"}]
    response = _put_categories(app, {"categories": cats, "version": 0})
    assert response["statusCode"] == 200, response["body"]
    saved = response_body(response)
    pizza_id = saved["categories"][1]["categoryId"]
    assert menu.valid_category_id(pizza_id) and saved["version"] == 1
    assert [c["name"] for c in _protected_categories()["categories"]] == ["Drycker", "Pizzor", "Pasta", "Förrätter"]

    # a dish in the new category; the public menu carries the categories
    assert app.handler(make_event(method="POST", body=valid_body(category=pizza_id)), None)["statusCode"] == 201
    public = json.loads(_get_menu_app().handler(
        {"requestContext": {"http": {"method": "GET"}}, "pathParameters": {"locationId": LOCATION_ID}}, None)["body"])
    assert public["items"][0]["category"] == pizza_id
    assert public["categories"][1] == {"categoryId": pizza_id, "name": "Pizzor", "description": None,
                                       "availability": None}

    # deleting a category with dishes is refused
    without_pizza = [c for c in saved["categories"] if c["categoryId"] != pizza_id]
    refused = _put_categories(app, {"categories": without_pizza, "version": 1})
    assert refused["statusCode"] == 409 and response_body(refused)["code"] == "category_in_use"
    # an empty one may go (desserts was dropped above already)
    assert table.get_item(Key=menu.categories_key(LOCATION_ID))["Item"]["version"] == 1

    # a stale version is refused
    stale = _put_categories(app, {"categories": saved["categories"], "version": 0})
    assert stale["statusCode"] == 409 and response_body(stale)["code"] == "stale_categories"


def test_dish_category_must_be_the_locations(app_and_table):
    app, _ = app_and_table
    response = app.handler(make_event(method="POST", body=valid_body(category="pizzor")), None)
    assert response["statusCode"] == 400


@pytest.mark.parametrize("body", [
    {"categories": [], "version": 0},
    {"categories": [{"name": "A"}, {"name": "a"}], "version": 0},
    {"categories": [{"name": " "}], "version": 0},
    {"categories": [{"categoryId": "Bad Id", "name": "A"}], "version": 0},
    {"categories": [{"name": "A", "extra": 1}], "version": 0},
    {"categories": [{"name": "x" * 41}], "version": 0},
    {"version": 0},
])
def test_bad_category_lists_are_refused(app_and_table, body):
    app, _ = app_and_table
    assert _put_categories(app, body)["statusCode"] == 400


# --- category text and serving hours ---------------------------------------------------

LUNCH = [{"days": [1, 2, 3, 4, 5], "from": "11:00", "to": "14:30"}]


def _save(app, version, *categories):
    response = _put_categories(app, {"categories": list(categories), "version": version})
    return response["statusCode"], response_body(response)


def test_category_text_and_hours_are_stored_kept_when_absent_and_cleared(app_and_table):
    app, table = app_and_table
    status, saved = _save(app, 0, {"categoryId": "mains", "name": "Lunch",
                                   "description": "  Dryck   ingår ", "serving": LUNCH})
    assert status == 200
    full = {"categoryId": "mains", "name": "Lunch", "description": "Dryck ingår", "serving": LUNCH}
    assert saved == {"categories": [full], "version": 1} == _protected_categories()

    # An old admin tab sends neither field: the stored values stay, also through a rename.
    status, saved = _save(app, 1, {"categoryId": "mains", "name": "Dagens"}, {"name": "Ny"})
    assert status == 200 and saved["categories"][0] == {**full, "name": "Dagens"}
    assert set(saved["categories"][1]) == {"categoryId", "name"}

    for version, empty in ((2, None), (4, ""), (6, [])):
        status, saved = _save(app, version, {"categoryId": "mains", "name": "Dagens",
                                             "description": empty, "serving": empty})
        assert status == 200 and saved["categories"] == [{"categoryId": "mains", "name": "Dagens"}]
        row = table.get_item(Key=menu.categories_key(LOCATION_ID))["Item"]
        assert row["categories"] == saved["categories"]
        assert _save(app, version + 1, {**full, "name": "Dagens"})[0] == 200


def test_a_stale_tab_gets_the_current_text_and_hours(app_and_table):
    app, _ = app_and_table
    _save(app, 0, {"categoryId": "mains", "name": "Lunch", "serving": LUNCH})
    status, body = _save(app, 0, {"categoryId": "mains", "name": "Lunch"})
    assert status == 409 and body["code"] == "stale_categories"
    assert body["categories"][0]["serving"] == LUNCH


@pytest.mark.parametrize("extra", [
    {"description": "x" * 201}, {"description": 5}, {"description": "a\nb"}, {"description": "a\x7f"},
    {"description": ["a"]}, {"serving": "lunch"}, {"serving": LUNCH * 7},
    {"serving": [{"days": [1], "from": "11:00", "to": "11:00"}]}, {"availability": None},
])
def test_bad_category_text_or_hours_are_refused(app_and_table, extra):
    app, table = app_and_table
    status, _ = _save(app, 0, {"categoryId": "mains", "name": "Lunch", **extra})
    assert status == 400
    assert "Item" not in table.get_item(Key=menu.categories_key(LOCATION_ID))


def test_a_200_character_text_is_accepted(app_and_table):
    app, _ = app_and_table
    assert _save(app, 0, {"name": "A", "description": "x" * 200})[0] == 200


def test_a_corrupt_stored_value_is_never_silently_kept_and_can_be_cleared(app_and_table):
    app, table = app_and_table
    row = {**menu.categories_key(LOCATION_ID), "version": 1,
           "categories": [{"categoryId": "mains", "name": "Lunch", "serving": "broken"}]}
    table.put_item(Item=row)

    status, _ = _save(app, 1, {"categoryId": "mains", "name": "Lunch"})
    assert status == 503
    assert table.get_item(Key=menu.categories_key(LOCATION_ID))["Item"]["version"] == 1
    # A dish can still be saved into the category.
    assert app.handler(make_event(method="POST", body=valid_body(category="mains")), None)["statusCode"] == 201

    status, saved = _save(app, 1, {"categoryId": "mains", "name": "Lunch", "serving": None})
    assert status == 200 and saved["categories"] == [{"categoryId": "mains", "name": "Lunch"}]


# --- "none of the 14 allergens" --------------------------------------------------------

def _public_dish():
    return json.loads(_get_menu_app().handler(
        {"requestContext": {"http": {"method": "GET"}}, "pathParameters": {"locationId": LOCATION_ID}}, None)["body"]
    )["items"][0]


def _update(app, **body):
    return app.handler(make_event(method="PUT", proxy=f"items/{ITEM_ID}", body=body), None)


def test_allergens_none_true_false_and_missing(app_and_table):
    app, table = app_and_table
    put_item(table)
    assert "allergensNone" not in _public_dish()  # an old dish: not answered
    saved = _update(app, allergens=[], allergensNone=True)
    assert saved["statusCode"] == 200 and response_body(saved)["allergensNone"] is True
    assert _public_dish()["allergensNone"] is True
    # A screen that knows nothing of the flag saves its empty list: the answer stays.
    assert response_body(_update(app, allergens=[]))["allergensNone"] is True
    assert "allergensNone" not in response_body(_update(app, allergensNone=False))
    assert "allergensNone" not in get_item(table) and "allergensNone" not in _public_dish()


def test_naming_allergens_clears_allergens_none(app_and_table):
    app, table = app_and_table
    put_item(table)
    _update(app, allergensNone=True)
    assert "allergensNone" not in response_body(_update(app, allergens=["milk"]))
    assert "allergensNone" not in get_item(table)


@pytest.mark.parametrize("stored, body", [
    ({}, {"allergens": ["milk"], "allergensNone": True}),
    ({"allergens": ["milk"]}, {"allergensNone": True}),
    ({}, {"allergensNone": "yes"}),
    ({}, {"allergensNone": 1}),
])
def test_allergens_none_with_allergens_is_refused(app_and_table, stored, body):
    app, table = app_and_table
    put_item(table, {**menu_item(), **stored})
    assert _update(app, **body)["statusCode"] == 400
    assert "allergensNone" not in get_item(table)
