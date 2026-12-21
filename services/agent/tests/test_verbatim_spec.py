"""Verbatim-spec contract (2026-07-12, spec_9c73c977 regression).

The customer pasted 14 literal C# property declarations; Squad delivered a
clean migration that renamed 12 of them (isActive→active, dateOfBirth→
birthdate, yearsOfExperience int?→totalYearsOfExperience string, …). These
tests pin the whole loop: extraction fires on the REAL incident message,
the renamed diff is caught, the honest diff passes, and the failure cause
classifies as verbatim_spec_violation (not unknown).
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from v2.verbatim_spec import (
    diff_implements_contract,
    extract_verbatim_identifiers,
    missing_from_diff,
    render_contract_block,
)

# The EXACT customer message from the incident.
INCIDENT_MSG = """add
public bool isActive { get; set; }
        public string city { get; set; }
        public DateTime? dateOfBirth { get; set; }
        public string finalDegree { get; set; }
        public int? yearsOfExperience { get; set; }
        public string language { get; set; }
        public string speciality { get; set; }
        public string experienceSector { get; set; }
        public bool providesConsultationsForTrainees { get; set; }
        public bool hasRecordedCoursesExperience { get; set; }
        public string resumeUrl { get; set; }
        public string facebookUrl { get; set; }
        public string instagramUrl { get; set; }
        public string youtubeUrl { get; set; }
to MAS_DEF_Trainers"""

# What Squad actually delivered (renamed).
RENAMED_DIFF = """--- a/MAS.Data/Models/MAS_DEF_Trainers.cs
+++ b/MAS.Data/Models/MAS_DEF_Trainers.cs
+        public bool active { get; set; }
+        public string city { get; set; }
+        public DateTime birthdate { get; set; }
+        public string educationalLevel { get; set; }
+        public string totalYearsOfExperience { get; set; }
+        public string languages { get; set; }
+        public string specialized { get; set; }
+        public string scopedExperience { get; set; }
+        public bool consultancy { get; set; }
+        public bool recorded { get; set; }
+        public string cvUrl { get; set; }
+        public string facebookpage { get; set; }
+        public string instagramprofile { get; set; }
+        public string youtubechannel { get; set; }
"""

# The correct delivery.
VERBATIM_DIFF = "\n".join(
    "+        public {t} {n} {{ get; set; }}".format(
        t=i["type"], n=i["name"])
    for i in extract_verbatim_identifiers(INCIDENT_MSG)
)


def test_extracts_all_14_from_incident_message():
    ids = extract_verbatim_identifiers(INCIDENT_MSG)
    names = [i["name"] for i in ids]
    assert len(ids) == 14
    assert names[0] == "isActive"
    assert "dateOfBirth" in names and "youtubeUrl" in names
    # Types preserved, including nullability.
    types = {i["name"]: i["type"] for i in ids}
    assert types["dateOfBirth"] == "DateTime?"
    assert types["yearsOfExperience"] == "int?"


def test_single_declaration_is_not_a_contract():
    assert extract_verbatim_identifiers(
        "please add public bool isActive { get; set; } somewhere") == []


def test_plain_text_is_not_a_contract():
    assert extract_verbatim_identifiers(
        "add an active flag and a city to trainers") == []


def test_renamed_delivery_is_caught():
    ids = extract_verbatim_identifiers(INCIDENT_MSG)
    missing = missing_from_diff(ids, [RENAMED_DIFF])
    # 12 of 14 renamed — city survived; `language` is a substring of
    # `languages` but word-boundary match must still flag it.
    assert "isActive" in missing
    assert "dateOfBirth" in missing
    assert "language" in missing          # `languages` must NOT satisfy it
    assert "city" not in missing
    assert len(missing) >= 12


def test_verbatim_delivery_passes():
    ids = extract_verbatim_identifiers(INCIDENT_MSG)
    assert missing_from_diff(ids, [VERBATIM_DIFF]) == []


def test_word_boundary_active_does_not_satisfy_isActive():
    ids = [{"name": "isActive", "type": "bool"}]
    assert missing_from_diff(ids, ["+ public bool active { get; set; }"]) == \
        ["isActive"]


def test_only_added_lines_count():
    ids = [{"name": "isActive", "type": "bool"}]
    # Name present only in a REMOVED line → still missing.
    diff = "- public bool isActive { get; set; }\n+ public bool active { get; set; }"
    assert missing_from_diff(ids, [diff]) == ["isActive"]


def test_no_diffs_never_blocks():
    ids = [{"name": "isActive", "type": "bool"}]
    assert missing_from_diff(ids, []) == []
    assert missing_from_diff([], [RENAMED_DIFF]) == []


def test_diff_implements_contract_trigger():
    assert diff_implements_contract([RENAMED_DIFF]) is True
    assert diff_implements_contract(["+ some ui change\n+ <div>hi</div>"]) is False


def test_contract_block_renders_names_and_law():
    block = render_contract_block(extract_verbatim_identifiers(INCIDENT_MSG))
    assert "isActive" in block and "DateTime?" in block
    assert "EXACTLY" in block


def test_failure_cause_classifies():
    from v2.orchestration.spec_pipeline_v2 import _classify_failure_cause
    err = ("VERBATIM_SPEC_VIOLATION: the delivered code renamed/omitted "
           "identifiers the customer pasted literally: isActive, dateOfBirth")
    assert _classify_failure_cause(err) == "verbatim_spec_violation"
