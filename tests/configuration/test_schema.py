# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Key Schema checks its own table when it loads, and hands out fresh
defaults."""

import pytest

from fim.core.configuration import schema


def test_a_key_declared_twice_refuses_to_load(monkeypatch):
    twice = schema.SETTINGS + (schema.Setting("seed", schema.Group.NEUTRAL),)
    monkeypatch.setattr(schema, "SETTINGS", twice)
    with pytest.raises(ValueError, match="'seed' declared as a Setting and as a Setting"):
        schema._check_table()


def test_an_alias_that_is_also_a_key_refuses_to_load(monkeypatch):
    clash = schema.SETTINGS + (schema.Setting("x_new", schema.Group.NEUTRAL, aliases=("seed",)),)
    monkeypatch.setattr(schema, "SETTINGS", clash)
    with pytest.raises(ValueError, match="'seed' declared as a Setting and as an alias"):
        schema._check_table()


def test_defaults_are_fresh_copies():
    a, b = schema.defaults(), schema.defaults()
    a["results"]["cleanup_injections"] = True
    assert b["results"]["cleanup_injections"] is False
