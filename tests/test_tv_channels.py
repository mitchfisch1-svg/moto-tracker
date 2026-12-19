"""Which channel a race is on.

NBC's cable channel and its free one have logos that start the same, and the app
sent people to NBC for nine 2027 Supercross races that are on NBCSN. The blocks
below are shaped like the series' own markup, cut to what is read.

    python -m pytest tests/ -q
"""

import datetime
import json
import pathlib
import sys

import pytest
from bs4 import BeautifulSoup

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.adapters.schedule_smx import parse_broadcast, provider_of  # noqa: E402


def card(*options):
    rows = "".join(
        f'<div class="broadcast-option us-only">{label} {at} ET on '
        + "".join(f'<img src="https://x/{logo}">' for logo in logos) + "</div>"
        for label, at, logos in options)
    return BeautifulSoup(f'<div><div class="broadcast-options">{rows}</div></div>',
                         "html.parser")


def channels(c, when=None):
    return [(b["label"], b["providers"]) for b in json.loads(parse_broadcast(c, when))]


TAMPA = card(("Race", "7 p.m.", ["peacock-logo-white.png", "logo-nbcsn.png"]))
A1 = card(("Pre-Race Show", "6:30 p.m.", ["peacock-logo-white.png"]),
          ("Race", "7:00 p.m.", ["peacock-logo-white.png"]),
          ("Sunday Encore", "12:30 p.m.", ["logo-nbc-new.png"]))


@pytest.mark.parametrize("logo, name", [
    ("logo-nbcsn.png", "NBCSN"), ("logo-nbc-new.png", "NBC"), ("logo-cnbc.png", "CNBC"),
    ("peacock-logo-white.png", "Peacock"), ("logo-smx-vp-new.png", "SMX Video Pass"),
    ("something-new.png", None), (None, None)])
def test_a_logo_is_one_channel(logo, name):
    assert provider_of(logo) == name


def test_tampa_is_on_nbcsn_not_nbc():
    assert channels(TAMPA, datetime.date(2027, 2, 6)) == [("Race", ["Peacock", "NBCSN"])]


def test_a1_gets_the_channel_the_series_page_leaves_off():
    assert channels(A1, datetime.date(2027, 1, 9)) == [
        ("Pre-Race Show", ["Peacock", "NBCSN"]), ("Race", ["Peacock", "NBCSN"]),
        ("Sunday Encore", ["NBC"])]


def test_no_other_round_gains_a_channel():
    assert channels(A1, datetime.date(2027, 1, 23))[1] == ("Race", ["Peacock"])
