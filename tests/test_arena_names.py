"""The arena a match shows is the name the game gives it, for every form of its map code."""
import pytest

from backpost import debrief


@pytest.mark.parametrize("code, name", [
    ("Stadium_P", "DFH Stadium"), ("cs_p", "Champions Field"), ("cs_day_p", "Champions Field"),
    ("cs_hw_p", "Rivals Arena"), ("UF_Day_P", "Futura Garden"), ("FF_Dusk_P", "Estadio Vida"),
    ("Street_P", "Sovereign Heights"), ("Park_Rainy_P", "Beckwith Park"), ("Underwater_P", "AquaDome"),
    ("Woods_Night_P", "Drift Woods"), ("outlaw_oasis_p", "Deadeye Canyon"), ("Labs_Octagon_02_P", "Octagon"),
    ("Labs_Holyfield_Space_P", "Holyfield"), ("Labs_Holyfield_P", "Loophole")])
def test_a_map_code_reads_as_its_arena(code, name):
    """A lighting or season word after the code does not change the arena; the longest known code wins."""
    assert debrief.arena_name(code) == name
    assert debrief.arena_name(code.lower()) == name


@pytest.mark.parametrize("code, name", [
    ("Wasteland_P", "Badlands"), ("Wasteland_S_P", "Wasteland"),
    ("NeoTokyo_P", "Tokyo Underpass"), ("NeoTokyo_Standard_P", "Neo Tokyo"),
    ("ARC_P", "Arctagon"), ("ARC_Standard_P", "Starbase ARC")])
def test_the_first_form_of_an_arena_has_its_own_name(code, name):
    assert debrief.arena_name(code) == name


def test_an_unknown_code_is_made_readable_and_an_absent_one_has_no_name():
    assert debrief.arena_name("NewPlace_Night_P") == "New Place Night"
    assert [debrief.arena_name(code) for code in (None, "", "  ")] == [None] * 3
