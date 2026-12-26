"""Fetching a build by Pathbuilder export id.

The endpoint is behind Cloudflare bot management, so the three ways this fails
-- a bot challenge, an id with no export, a dead connection -- look alike from outside
and are easy to confuse for each other. Each gets its own test, because a
caller told "that id is wrong" when the real answer was "Cloudflare blocked
us" will go and generate a fresh export for nothing.

A fetch can also succeed and return the wrong character, since an id belongs to
a player's account and not to a character (#118).

No test here touches the network: httpx is stubbed, so the suite stays offline.
"""

from __future__ import annotations

import httpx
import pytest

from pf2e_mcp.server import character, character_import, character_tools


@pytest.fixture
def responses(monkeypatch):
    """Capture the outgoing request and serve a canned reply."""
    sent: dict = {}

    def install(response=None, error=None):
        def fake_get(url, **kwargs):
            sent["url"] = url
            sent["params"] = kwargs.get("params")
            sent["headers"] = kwargs.get("headers")
            if error is not None:
                raise error
            return response

        monkeypatch.setattr(character_tools.httpx, "get", fake_get)
        return sent

    return install


def _response(status=200, json_body=None, text=None):
    return httpx.Response(
        status_code=status,
        json=json_body if text is None else None,
        text=text,
        request=httpx.Request("GET", character_tools._PATHBUILDER_URL),
    )


def test_successful_fetch_returns_the_envelope_and_says_whose_it_is(responses):
    sent = responses(_response(json_body={"success": True, "build": {"name": "Someone"}}))
    result = character_tools.fetch_pathbuilder(123456)
    assert result["success"] is True
    assert result["build"]["name"] == "Someone"
    assert next(iter(result)) == "_fetched"
    assert result["_fetched"] == {"name": "Someone", "class": None, "ancestry": None, "level": None}
    assert sent["params"] == {"id": 123456}


def test_request_looks_like_a_browser(responses):
    """A default httpx User-Agent draws the managed challenge; Foundry's
    ordinary browser fetch does not."""
    sent = responses(_response(json_body={"success": True, "build": {}}))
    character_tools.fetch_pathbuilder(1)
    assert "Mozilla/5.0" in sent["headers"]["User-Agent"]
    assert "httpx" not in sent["headers"]["User-Agent"]


def test_a_string_id_is_accepted(responses):
    responses(_response(json_body={"success": True, "build": {}}))
    assert "error" not in character_tools.fetch_pathbuilder(" 123456 ")


def test_a_non_numeric_id_is_rejected_before_any_request(responses):
    responses(_response(json_body={"success": True, "build": {}}))
    assert "must be a number" in character_tools.fetch_pathbuilder("not-an-id")["error"]


def test_html_is_reported_as_a_bot_challenge_not_a_bad_id(responses):
    responses(_response(text="<!DOCTYPE html><html><title>Just a moment...</title>"))
    error = character_tools.fetch_pathbuilder(123456)["error"]
    assert "Cloudflare" in error
    assert "no export" not in error


def test_success_false_is_reported_as_no_export(responses):
    responses(_response(json_body={"success": False}))
    error = character_tools.fetch_pathbuilder(123456)["error"]
    assert "no export" in error
    assert "Cloudflare" not in error


def test_missing_build_key_is_treated_as_no_export(responses):
    responses(_response(json_body={"success": True}))
    assert "no export" in character_tools.fetch_pathbuilder(123456)["error"]


def test_403_names_cloudflare_as_the_likely_cause(responses):
    responses(_response(status=403, text="forbidden"))
    error = character_tools.fetch_pathbuilder(123456)["error"]
    assert "403" in error and "Cloudflare" in error


def test_transport_failure_is_returned_not_raised(responses):
    responses(error=httpx.ConnectError("no route to host"))
    assert "Could not reach" in character_tools.fetch_pathbuilder(123456)["error"]


# ------------------------------------------------- whose build came back

BUILD = {
    "name": "Someone", "level": 4, "class": "Ranger", "ancestry": "Human", "background": "Farmhand",
    "abilities": {}, "feats": [],
}


def _file(**changes) -> dict:
    """The character file the build should belong to."""
    said = {"name": "Someone", "level": 4, "class": "ranger", "ancestry": "human", **changes}
    return {
        "schemaVersion": 1,
        "identity": {"name": said["name"], "currentLevel": said["level"], "pathbuilderId": 123456},
        "build": {"ancestry": said["ancestry"], "background": "farmhand", "class": said["class"]},
        "plan": [],
    }


@pytest.fixture
def compare(responses, conn):
    responses(_response(json_body={"success": True, "build": BUILD}))
    return lambda **changes: character_tools.fetch_pathbuilder(123456, _file(**changes))


def test_the_expected_character_raises_no_warning(compare):
    result = compare(name="  someone ")
    assert result["_differences"] == []
    assert "_warning" not in result


@pytest.mark.parametrize("field, value", [("name", "Another"), ("class", "wizard"), ("ancestry", "dwarf")])
def test_another_character_is_called_out(compare, field, value):
    result = compare(**{field: value})
    [difference] = result["_differences"]
    assert difference.startswith(f"{field}: ") and value in difference
    assert "different character" in result["_warning"]
    # Still returned, for the player to look at.
    assert result["success"] is True and result["build"] == BUILD


def test_another_level_alone_is_an_older_or_newer_export(compare):
    result = compare(level=5)
    assert result["_differences"] == ["level: 4 in the export, 5 in the file"]
    assert "another level" in result["_warning"] and "different character" not in result["_warning"]


def test_the_file_can_be_a_path_and_only_a_character_document(responses, conn, tmp_path):
    sent = responses(_response(json_body={"success": True, "build": BUILD}))
    path = tmp_path / "someone.pf2e.yaml"
    character.save(path, _file(name="Another"))
    assert character_tools.fetch_pathbuilder(123456, str(path))["_differences"]
    sent.clear()
    with pytest.raises(ValueError, match="build_import_pathbuilder"):
        character_tools.fetch_pathbuilder(123456, {"build": BUILD})
    assert not sent  # refused before anything is asked of Pathbuilder


def test_the_id_is_not_written_into_an_imported_character(compare, conn):
    """It would point at whichever character is exported next."""
    document = character_import.from_pathbuilder({**compare(), "_pathbuilderId": 123456}, conn)
    assert "pathbuilderId" not in document["identity"]


def test_a_file_that_records_the_id_stays_valid():
    assert character.check_structure(_file()) == []
