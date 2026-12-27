from __future__ import annotations

import base64
import os
import pickle
from urllib.parse import quote, quote_plus

import pytest

from factory_graph.secrets import SecretStore


def test_take_copies_and_removes_from_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KEY_ONE", "value-one-123")
    monkeypatch.setenv("KEY_TWO", "value-two-456")
    monkeypatch.setenv("UNRELATED", "keep-me")
    store = SecretStore()
    taken = store.take(["KEY_ONE", "KEY_TWO", "MISSING"])
    assert "KEY_ONE" not in os.environ
    assert "KEY_TWO" not in os.environ
    assert os.environ["UNRELATED"] == "keep-me"
    assert taken == {"KEY_ONE": "value-one-123", "KEY_TWO": "value-two-456"}
    assert store.get("KEY_ONE") == "value-one-123"
    assert store.get("KEY_TWO") == "value-two-456"
    assert store.get("MISSING") is None
    assert store.has("KEY_ONE") is True
    assert store.has("MISSING") is False


def test_take_accepts_single_name_and_ignores_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SINGLE_KEY", "single-value-123")
    monkeypatch.setenv("EMPTY_KEY", "")
    store = SecretStore()
    assert store.take("SINGLE_KEY") == {"SINGLE_KEY": "single-value-123"}
    assert "SINGLE_KEY" not in os.environ
    assert store.take(["EMPTY_KEY"]) == {}
    assert "EMPTY_KEY" not in os.environ
    assert store.has("EMPTY_KEY") is False


def test_redact_replaces_raw_url_and_base64_forms() -> None:
    secret = "s3cr3t/value+plus=eq"
    other = "another-secret-9876"
    store = SecretStore({"SECRET_A": secret, "SECRET_B": other})
    url_encoded = quote(secret, safe="")
    plus_encoded = quote_plus(secret)
    b64 = base64.b64encode(secret.encode()).decode()
    b64_url = base64.urlsafe_b64encode(secret.encode()).decode()
    text = " | ".join(
        [secret, url_encoded, plus_encoded, b64, b64_url, other],
    )
    redacted = store.redact(text)
    for form in (secret, url_encoded, plus_encoded, b64, b64_url, other):
        assert form not in redacted
    assert redacted.count("[REDACTED:SECRET_A]") >= 5
    assert "[REDACTED:SECRET_B]" in redacted
    assert store.redact("nothing secret here") == "nothing secret here"


def test_redact_ignores_short_values_and_prefers_longest() -> None:
    store = SecretStore({"SHORT": "1234567", "EIGHT": "12345678", "LONG": "12345678-extra"})
    assert store.redact("1234567 stays") == "1234567 stays"
    assert store.redact("value=12345678") == "value=[REDACTED:EIGHT]"
    assert store.redact("value=12345678-extra") == "value=[REDACTED:LONG]"


def test_redact_obj_handles_nested_json_values() -> None:
    secret = "nested-secret-value"
    store = SecretStore({"NESTED": secret})
    payload = {
        "text": f"token={secret}",
        secret: ["a", {"inner": secret, "count": 3}, ("tuple", secret)],
        "bool": True,
        "none": None,
        "number": 42,
    }
    redacted = store.redact_obj(payload)
    assert redacted["text"] == "token=[REDACTED:NESTED]"
    assert "[REDACTED:NESTED]" in redacted
    items = redacted["[REDACTED:NESTED]"]
    assert items[0] == "a"
    assert items[1] == {"inner": "[REDACTED:NESTED]", "count": 3}
    assert items[2] == ("tuple", "[REDACTED:NESTED]")
    assert redacted["bool"] is True
    assert redacted["none"] is None
    assert redacted["number"] == 42
    assert payload["text"] == f"token={secret}"


def test_repr_and_str_never_show_values() -> None:
    secret = "super-secret-value-xyz"
    store = SecretStore({"MY_KEY": secret})
    for rendered in (repr(store), str(store)):
        assert secret not in rendered
        assert "MY_KEY" in rendered


def test_put_keeps_value_only_in_memory_and_redacts_it() -> None:
    secret = "put-secret-value-123"
    store = SecretStore()
    store.put("PUT_KEY", secret)
    assert store.get("PUT_KEY") == secret
    assert store.has("PUT_KEY") is True
    assert secret not in repr(store)
    assert secret not in str(store)
    assert store.redact(f"token={secret}") == "token=[REDACTED:PUT_KEY]"
    assert store.redact_obj({"nested": [secret]}) == {
        "nested": ["[REDACTED:PUT_KEY]"],
    }
    store.put("PUT_KEY", "")
    assert store.get("PUT_KEY") == secret
    new_secret = "replacement-value-456"
    store.put("PUT_KEY", new_secret)
    assert store.get("PUT_KEY") == new_secret
    assert new_secret not in store.redact(f"token={new_secret}")


def test_pickling_raises() -> None:
    store = SecretStore({"MY_KEY": "super-secret-value-xyz"})
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        with pytest.raises(TypeError):
            pickle.dumps(store, protocol=protocol)
