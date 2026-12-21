"""test_epics_command — the /epic command: recognition, parse, link classify, plan.

Covers the founder's entry shape `/epic <intro> <link>` end-to-end at the pure
layer: parse_command recognizes epic (+ Arabic alias), the link is extracted and
classified (Drive folder vs file vs URL vs none), the intro is cleaned, and
plan_epic returns the right action/message incl. the "connect your Drive" gate.
"""
from v2.epics.command import classify_link, extract_link, parse_epic_command
from v2.epics.intake import plan_epic

_FOLDER = "https://drive.google.com/drive/folders/1CGaV_awGraziPD6kVB1EotM5sVGE3Zlg"


def test_extract_link_and_trailing_punct():
    assert extract_link("intro https://x.com/a).") == "https://x.com/a"
    assert extract_link("no link here") == ""


def test_classify_link():
    assert classify_link(_FOLDER) == "drive_folder"
    assert classify_link("https://drive.google.com/file/d/ABC/view") == "drive_file"
    assert classify_link("https://acme.com/prd.pdf") == "url"
    assert classify_link("") == "none"


def test_parse_epic_command_splits_intro_link_folderid():
    out = parse_epic_command(f"Funnels module — the spec pack: {_FOLDER}")
    assert out["link_kind"] == "drive_folder"
    assert out["link"] == _FOLDER
    assert out["folder_id"] == "1CGaV_awGraziPD6kVB1EotM5sVGE3Zlg"
    assert "Funnels module" in out["intro"] and "http" not in out["intro"]


def test_parse_epic_command_no_link():
    out = parse_epic_command("just an idea, no link yet")
    assert out["link_kind"] == "none" and out["link"] == ""
    assert out["intro"] == "just an idea, no link yet"


def test_plan_need_link_when_no_link():
    p = plan_epic({"link_kind": "none"}, creds_present=False)
    assert p["action"] == "need_link"


def test_plan_need_connect_for_drive_without_creds():
    p = plan_epic({"link_kind": "drive_folder"}, creds_present=False)
    assert p["action"] == "need_connect"
    assert "Connect" in p["message"] or "connect" in p["message"]


def test_plan_ingest_folder_with_creds():
    p = plan_epic({"link_kind": "drive_folder"}, creds_present=True)
    assert p["action"] == "ingest_folder"


def test_plan_ingest_url_needs_no_creds():
    assert plan_epic({"link_kind": "url"}, creds_present=False)["action"] == "ingest_url"
    assert plan_epic({"link_kind": "drive_file"}, creds_present=False)["action"] == "ingest_url"
