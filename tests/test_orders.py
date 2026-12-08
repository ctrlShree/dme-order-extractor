import pytest

from tests.conftest import register_and_login

VALID = {
    "patient_first_name": "Marie",
    "patient_last_name": "Curie",
    "patient_dob": "12/05/1950",
    "provider_name": "Arjun Raj D.P.M",
    "provider_npi": "1234567893",
}


def _create(client, headers, body=None):
    return client.post("/orders", json=VALID if body is None else body, headers=headers)


# ---------------- Create / read ----------------

def test_create_complete_order(client, auth_headers):
    r = _create(client, auth_headers)
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "complete"
    assert o["patient_dob"] == "1950-12-05"
    assert o["provider_name"] == "Arjun Raj"
    assert o["provider_credentials"] == "D.P.M"
    assert o["provider_npi"] == "1234567893"
    assert o["extraction"] is None


def test_partial_order_needs_review(client, auth_headers):
    r = _create(client, auth_headers, {"patient_first_name": "Marie"})
    assert r.status_code == 201
    assert r.json()["status"] == "needs_review"
    assert r.json()["provider_npi"] is None


def test_invalid_npi_is_rejected_with_reason_and_nothing_saved(client, auth_headers):
    r = _create(client, auth_headers, {**VALID, "provider_npi": "9182734556"})
    assert r.status_code == 422
    assert "Luhn" in r.json()["detail"]["fields"]["provider_npi"][0]
    assert client.get("/orders", headers=auth_headers).json()["total"] == 0


def test_all_failing_fields_are_reported(client, auth_headers):
    r = _create(client, auth_headers, {**VALID, "patient_dob": "2/30/24", "patient_last_name": "C3PO"})
    assert r.status_code == 422
    assert set(r.json()["detail"]["fields"]) == {"patient_dob", "patient_last_name"}


def test_client_cannot_set_status(client, auth_headers):
    r = _create(client, auth_headers, {"patient_first_name": "Marie", "status": "complete"})
    assert r.status_code == 422


def test_get_order(client, auth_headers):
    order_id = _create(client, auth_headers).json()["id"]
    r = client.get(f"/orders/{order_id}", headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["id"] == order_id


def test_missing_order_is_404(client, auth_headers):
    assert client.get("/orders/999", headers=auth_headers).status_code == 404


# ---------------- List / pagination ----------------

def test_list_is_paginated_newest_first(client, auth_headers):
    ids = [_create(client, auth_headers).json()["id"] for _ in range(3)]
    r = client.get("/orders?limit=2&offset=0", headers=auth_headers).json()
    assert r["total"] == 3
    assert [o["id"] for o in r["items"]] == [ids[2], ids[1]]
    r = client.get("/orders?limit=2&offset=2", headers=auth_headers).json()
    assert [o["id"] for o in r["items"]] == [ids[0]]


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1"])
def test_bad_pagination_is_422(client, auth_headers, query):
    assert client.get(f"/orders?{query}", headers=auth_headers).status_code == 422


# ---------------- Update ----------------

def test_patch_fixes_field_and_recomputes_status(client, auth_headers):
    order = _create(client, auth_headers, {**VALID, "provider_npi": None}).json()
    assert order["status"] == "needs_review"
    r = client.patch(f"/orders/{order['id']}", json={"provider_npi": "1234567893"}, headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["status"] == "complete"
    assert r.json()["patient_first_name"] == "Marie"  # untouched fields are kept


def test_patch_null_clears_field(client, auth_headers):
    order = _create(client, auth_headers).json()
    r = client.patch(f"/orders/{order['id']}", json={"provider_npi": None}, headers=auth_headers)
    assert r.json()["provider_npi"] is None
    assert r.json()["status"] == "needs_review"


def test_patch_invalid_value_is_422_and_keeps_old_value(client, auth_headers):
    order = _create(client, auth_headers).json()
    r = client.patch(f"/orders/{order['id']}", json={"provider_npi": "9182734556"}, headers=auth_headers)
    assert r.status_code == 422
    again = client.get(f"/orders/{order['id']}", headers=auth_headers).json()
    assert again["provider_npi"] == "1234567893"
    assert again["status"] == "complete"


def test_patch_provider_name_updates_credentials(client, auth_headers):
    order = _create(client, auth_headers).json()
    r = client.patch(f"/orders/{order['id']}", json={"provider_name": "Jane Doe"}, headers=auth_headers)
    assert r.json()["provider_name"] == "Jane Doe"
    assert r.json()["provider_credentials"] is None


# ---------------- Delete ----------------

def test_delete_order(client, auth_headers):
    order_id = _create(client, auth_headers).json()["id"]
    assert client.delete(f"/orders/{order_id}", headers=auth_headers).status_code == 204
    assert client.get(f"/orders/{order_id}", headers=auth_headers).status_code == 404


# ---------------- Auth and ownership ----------------

@pytest.mark.parametrize(
    "method, path",
    [("get", "/orders"), ("post", "/orders"), ("get", "/orders/1"), ("patch", "/orders/1"), ("delete", "/orders/1")],
)
def test_all_order_routes_require_token(client, method, path):
    assert client.request(method, path, json={}).status_code == 401


def test_other_users_orders_are_invisible_and_untouchable(client, auth_headers):
    order_id = _create(client, auth_headers).json()["id"]
    bob = register_and_login(client, "bob")

    assert client.get("/orders", headers=bob).json() == {"items": [], "total": 0, "limit": 50, "offset": 0}
    assert client.get(f"/orders/{order_id}", headers=bob).status_code == 404
    assert client.patch(f"/orders/{order_id}", json={"provider_npi": None}, headers=bob).status_code == 404
    assert client.delete(f"/orders/{order_id}", headers=bob).status_code == 404

    # Alice's order is unchanged.
    mine = client.get(f"/orders/{order_id}", headers=auth_headers).json()
    assert mine["provider_npi"] == "1234567893"
