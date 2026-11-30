"""Re-casing names the results feed shouts at us, without wrecking them.

Results arrive upper-cased, so every name has to be re-cased for display. A
plain .title() gets the ordinary cases right and the interesting ones wrong,
and Budds Creek showed both: the app listed "Will Canaguier Iii", and the lock
screen — which has room for one word — listed a rider called "III".

    python -m pytest tests/ -q
"""

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.names import display_surname, titlecase_name  # noqa: E402


@pytest.mark.parametrize("shouted,expected", [
    ("HAIDEN DEEGAN", "Haiden Deegan"),
    ("WILL CANAGUIER III", "Will Canaguier III"),   # was "Will Canaguier Iii"
    ("TRE FIERRO III", "Tre Fierro III"),
    ("CHANCE HYMAS JR", "Chance Hymas JR"),
    ("L MCGRATH", "L McGrath"),                     # was "L Mcgrath"
    ("SHANE O'BRIEN", "Shane O'Brien"),
])
def test_a_shouted_name_is_re_cased(shouted, expected):
    assert titlecase_name(shouted) == expected


def test_a_name_that_already_has_case_is_left_alone():
    """Mixed case means the source knew what it meant — don't second-guess it."""
    assert titlecase_name("Jett Lawrence") == "Jett Lawrence"
    assert titlecase_name("Cornelius Tøndel") == "Cornelius Tøndel"
    # Only its initials close up (11-30): see test_initials_close_up_however_they_arrive.
    assert titlecase_name("R.J. Hampshire") == "RJ Hampshire"


def test_empty_input_survives():
    assert titlecase_name("") == ""
    assert titlecase_name(None) is None


# --- the one word a lock screen has room for ---------------------------------

def test_a_suffix_brings_the_real_surname_with_it():
    """The lock screen listed a rider called "III" — the kind of detail that
    makes a whole board look untrustworthy."""
    assert display_surname("Tre Fierro III") == "Fierro III"
    assert display_surname("Will Canaguier III") == "Canaguier III"


@pytest.mark.parametrize("full,expected", [
    ("Haiden Deegan", "Deegan"),
    ("Jett Lawrence", "Lawrence"),
    ("R.J. Hampshire", "Hampshire"),
    ("Cornelius Tøndel", "Tøndel"),
])
def test_an_ordinary_name_gives_its_last_word(full, expected):
    assert display_surname(full) == expected


def test_a_single_word_is_its_own_surname():
    assert display_surname("Deegan") == "Deegan"


def test_nothing_in_nothing_out():
    assert display_surname("") == ""
    assert display_surname(None) == ""


# --- a shouted name the source did not shout consistently --------------------
def test_a_lowercase_accent_inside_capitals_is_still_shouting():
    """The results site writes Cornelius Tondel with a LOWERCASE o-slash inside
    an otherwise capitalised name. `s == s.upper()` therefore said "already
    mixed case, leave it alone", and the rider was stored shouted — in six
    cached boards, including ones scraped the day before this was found."""
    assert titlecase_name("CORNELIUS T\u00f8NDEL") == "Cornelius T\u00f8ndel"


def test_a_genuinely_mixed_case_source_is_still_left_alone():
    assert titlecase_name("Cornelius T\u00f8ndel") == "Cornelius T\u00f8ndel"
    assert titlecase_name("Jos\u00e9 Butr\u00f3n") == "Jos\u00e9 Butr\u00f3n"


def test_the_ordinary_cases_did_not_move():
    assert titlecase_name("HAIDEN DEEGAN") == "Haiden Deegan"
    assert titlecase_name("WILL CANAGUIER III") == "Will Canaguier III"
    assert titlecase_name("BAYLER MCKELLAR") == "Bayler McKellar"


def test_a_region_tag_does_not_hide_a_shouted_name():
    """San Diego's 250 combined qualifying read "HAIDEN DEEGAN (West)": the
    tag's casing made the name look already cased."""
    assert titlecase_name("HAIDEN DEEGAN (West)") == "Haiden Deegan (West)"
    assert titlecase_name("TRE FIERRO III (East)") == "Tre Fierro III (East)"
    assert titlecase_name("Haiden Deegan (West)") == "Haiden Deegan (West)"
    assert titlecase_name("HAIDEN DEEGAN (WEST)") == "Haiden Deegan (West)"


def test_two_letter_initials_stay_capitals():
    """The 2027 preview listed "Cj Benard"."""
    assert titlecase_name("CJ BENARD") == "CJ Benard"
    assert titlecase_name("TJ LANPHEAR") == "TJ Lanphear"
    assert titlecase_name("JJ CONCANNON") == "JJ Concannon"
    assert titlecase_name("TY MASTERPOOL") == "Ty Masterpool"   # a name, not initials
    assert titlecase_name("JESSON TURNER JR") == "Jesson Turner JR"


def test_a_known_surname_keeps_its_own_capitals():
    assert titlecase_name("RYDER DIFRANCESCO") == "Ryder DiFrancesco"


@pytest.mark.parametrize("raw", ["R J HAMPSHIRE", "R.J. HAMPSHIRE", "R.J. Hampshire",
                                 "R J Hampshire", "R. J. Hampshire", "RJ HAMPSHIRE"])
def test_initials_close_up_however_they_arrive(raw):
    """Every list said "R J Hampshire" and every board "R.J. Hampshire";
    his team, the series and the press write RJ."""
    assert titlecase_name(raw) == "RJ Hampshire"


def test_closed_initials_with_a_vowel_stay_capitals():
    assert titlecase_name("A.J. CATANZARO") == "AJ Catanzaro"


def test_one_initial_is_not_a_run():
    assert titlecase_name("L MCGRATH") == "L McGrath"
    assert titlecase_name("TY MASTERPOOL") == "Ty Masterpool"
