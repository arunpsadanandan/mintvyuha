"""Password hashing and number formatting (FSD USR-005, USR-006, WEB-006). No database needed."""
import pytest

from mintvyuha.web import auth
from mintvyuha.web.app import indian


def test_password_is_stored_only_as_a_salted_hash():
    one, two = auth.hash_password("correct horse battery"), auth.hash_password("correct horse battery")
    assert "correct horse" not in one and one != two          # salted: the same password hashes differently
    assert auth.password_matches(one, "correct horse battery")
    assert not auth.password_matches(one, "correct horse batterx")


def test_short_password_is_refused_and_no_password_means_no_sign_in():
    with pytest.raises(ValueError, match="at least 12"):
        auth.hash_password("too short")
    assert not auth.password_matches(None, "anything at all")
    assert not auth.password_matches("not a real hash", "anything at all")


def test_indian_number_grouping():
    assert (indian(999), indian(1234), indian(1234567), indian(-45000.5, 2)) == ("999", "1,234", "12,34,567", "-45,000.50")
