"""check.py holds the probe's report against the run sheet's expected column, arm by arm.

Sitting 1 (2026-11-03) said `none` for arm 2 where the sheet expected locked, and only a
person reading the log noticed. These tests pin that a deviation is named by the script."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROBE = ROOT / "scripts" / "keychain_probe"
SHEET = ROOT / "docs" / "2026-11-02-keychain-probe-runsheet.md"

spec = importlib.util.spec_from_file_location("keychain_probe_check", PROBE / "check.py")
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


KC = "/Users/mbxprobe/Library/Keychains/probe.keychain-db"
SYSTEM_ONLY = ["/Library/Keychains/System.keychain", "/Library/Keychains/System.keychain"]


def _read(arm, outcome="none", canary=False, mode="drop", console="german", status=None):
    return {
        "arm": arm,
        "mode": mode,
        "action": "read",
        "facts": {"uid": 502, "console_user": console, "home_env": "/Users/mbxprobe"},
        "search": {"domain": "user", "target": KC, "search_list": [KC], "on_list": True},
        "read": {"outcome": outcome, "osstatus": status, "value_equals_canary": canary},
    }


def _sitting(**override):
    """A whole sitting that matches the sheet; `override` replaces records by arm name."""
    records = {
        "arm1/drop": _read("arm1"),
        "arm1/username": _read("arm1", mode="username"),
        "arm2/drop": _read("arm2", "KeyringLocked", status=-25308),
        "arm2/username": _read("arm2", "KeyringLocked", mode="username", status=-25308),
        "arm3a/drop": _read("arm3a", "KeyringError", status=-25293),
        "arm3b/drop": _read("arm3b", "value", canary=True),
        "arm3c/drop": _read("arm3c", "value", canary=True),
        "arm6a/drop": _read("arm6a", "KeyringError", status=-25293),
        "arm6b/drop": _read("arm6b", "KeyringError", status=-25293),
        "arm7/drop": _read("arm7"),
        "arm4/drop": _read("arm4", "value", canary=True, console=None),
        "arm4b/drop": _read("arm4b", "value", canary=True),
        "arm5/drop": _read("arm5", "KeyringLocked", status=-25308),
        "arm5/username": _read("arm5", "KeyringLocked", mode="username", status=-25308),
    }
    records.update(override)
    return [r for r in records.values() if r is not None]


def _report(tmp_path, records):
    path = tmp_path / "report.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return str(path)


def _verdicts(records):
    return {name: verdict for verdict, name, _ in check.judge(records)}


def test_a_sitting_that_matches_the_sheet_has_no_deviation():
    verdicts = _verdicts(_sitting())
    assert "DEVIATES" not in verdicts.values()
    assert "OPEN" not in verdicts.values()


def test_sitting_1_arm_2_would_have_been_flagged(tmp_path):
    """The real case: arm 2 off the search list, sitting 1's probe defect."""
    off = _read("arm2")
    off["search"] = {"domain": "user", "on_list": False}
    del off["read"]
    assert _verdicts(_sitting(**{"arm2/drop": off}))["arm2/drop"] == "DEVIATES"


@pytest.mark.parametrize(
    "key, record",
    [
        ("arm1/drop", _read("arm1", "value", canary=True)),
        ("arm4/drop", _read("arm4", "KeyringLocked", console=None)),
        ("arm4b/drop", _read("arm4b", "KeyringLocked")),
        ("arm4b/drop", _read("arm4b", "value", canary=True, console="mbxprobe")),
        ("arm5/drop", _read("arm5", "value", canary=True)),
        ("arm5/drop", _read("arm5", "none")),
        ("arm6b/drop", _read("arm6b", "value", canary=True)),
        ("arm7/drop", _read("arm7", "KeyringLocked")),
        ("arm7/drop", _read("arm7", "value", canary=True)),
    ],
    ids=[
        "1-canary",
        "4-locked",
        "4b-locked",
        "4b-not-german",
        "5-canary",
        "5-none",
        "6b-canary",
        "7-locked",
        "7-canary",
    ],
)
def test_each_expected_class_is_enforced(key, record):
    assert _verdicts(_sitting(**{key: record}))[key] == "DEVIATES"


def test_arm_3_deviates_only_when_no_half_read():
    none_read = {f"arm3{h}/drop": _read(f"arm3{h}", "KeyringError", status=-25293) for h in "abc"}
    assert _verdicts(_sitting(**none_read))["arm3"] == "DEVIATES"
    assert _verdicts(_sitting())["arm3"] == "MATCHES"


def test_arm_2_outcome_is_reported_not_judged():
    """The sheet calls a locked item's outcome in such a job unmeasured: say it, do not fail."""
    verdicts = _verdicts(_sitting(**{"arm2/drop": _read("arm2", "none")}))
    assert verdicts["arm2/drop"] == "MATCHES"
    lines = [t for _, n, t in check.judge(_sitting()) if n == "arm2/drop"]
    assert "KeyringLocked" in lines[0]


def test_sitting_2_arms_1_to_3_are_not_taken_for_reads():
    """Sitting 2, 2026-11-24: the domain's list held the keychain, the effective list did
    not, and check.py called arm 2 MATCHES because `none` fits "no canary"."""
    off = _read("arm2")
    off["search"] = {
        "domain": "user",
        "target": KC,
        "domain_list": [KC],
        "search_list": SYSTEM_ONLY,
        "on_list": True,
    }
    assert _verdicts(_sitting(**{"arm2/drop": off}))["arm2/drop"] == "DEVIATES"


def _by_path(arm, status=-25300, canary=False, mode="drop"):
    """A job with no list (no domain reached in arm 2): the path route only."""
    return {
        "arm": arm,
        "mode": mode,
        "action": "unlock-read",
        "facts": {"uid": 502, "console_user": "german", "home_env": "/Users/mbxprobe"},
        "list_read": "not reached",
        "read_path": {
            "outcome": "value" if canary else "status",
            "osstatus": 0 if canary else status,
            "value_equals_canary": canary,
        },
    }


def test_a_path_only_sitting_is_judged_on_the_frameworks_status():
    verdicts = _verdicts(
        _sitting(
            **{
                "arm2/drop": _by_path("arm2", -25308),
                "arm3a/drop": _by_path("arm3a", -25308),
                "arm3b/drop": _by_path("arm3b", canary=True),
                "arm3c/drop": _by_path("arm3c", canary=True),
                "arm7/drop": _by_path("arm7", -25300),
                "arm4b/drop": _by_path("arm4b", canary=True),
            }
        )
    )
    assert "DEVIATES" not in verdicts.values()


def test_arm_7_by_path_must_say_not_found_not_just_no_canary():
    """The red control: a locked or denied answer cannot tell missing from locked."""
    verdicts = _verdicts(_sitting(**{"arm7/drop": _by_path("arm7", -25308)}))
    assert verdicts["arm7/drop"] == "DEVIATES"


def test_arm_3_names_the_route_that_read():
    lines = {
        n: t
        for _, n, t in check.judge(
            _sitting(**{"arm3b/drop": _by_path("arm3b", canary=True), "arm3c/drop": _read("arm3c")})
        )
    }
    assert "arm3b/drop (path)" in lines["arm3"]


def test_a_list_route_that_did_not_reach_deviates_even_with_a_path_read():
    off = _by_path("arm6a", -25308)
    off["search"] = {"domain": "user", "target": KC, "search_list": SYSTEM_ONLY, "on_list": False}
    assert _verdicts(_sitting(**{"arm6a/drop": off}))["arm6a/drop"] == "DEVIATES"


def test_a_failed_job_deviates():
    failed = {"arm": "arm6a", "mode": "drop", "failed": "no output"}
    assert _verdicts(_sitting(**{"arm6a/drop": failed}))["arm6a/drop"] == "DEVIATES"


def test_a_missing_arm_is_open_not_a_deviation():
    verdicts = _verdicts(_sitting(**{"arm5/drop": None, "arm5/username": None}))
    assert verdicts["arm5/drop"] == "OPEN"
    assert "DEVIATES" not in verdicts.values()


def test_prepare_search_and_reset_records_are_not_judged():
    extra = [
        {"arm": "arm2-prepare", "mode": "drop", "action": "prepare", "prepare": {"rc": 0}},
        {
            "arm": "arm2-search-user",
            "mode": "drop",
            "action": "search",
            "search": {"domain": "user", "on_list": False},
        },
        {"arm": "arm5-reset", "mode": "drop", "action": "reset", "reset": {"rc": 0}},
    ]
    names = [n for _, n, _ in check.judge(_sitting() + extra)]
    assert not [n for n in names if "prepare" in n or "search" in n or "reset" in n]


def test_the_exit_code_is_1_on_a_deviation_and_0_otherwise(tmp_path):
    def run(records):
        return subprocess.run(
            [sys.executable, str(PROBE / "check.py"), _report(tmp_path, records)],
            capture_output=True,
            text=True,
        )

    good = run(_sitting())
    assert good.returncode == 0, good.stdout
    bad = run(_sitting(**{"arm7/drop": _read("arm7", "value", canary=True)}))
    assert bad.returncode == 1
    assert "DEVIATES arm7/drop" in bad.stdout


def test_the_judged_arms_are_exactly_the_reads_the_runner_makes():
    """Both ways: a renamed arm in probe.sh, or a new read nobody judges, must show."""
    runner = (PROBE / "probe.sh").read_text(encoding="utf-8")
    made = set(re.findall(r"read_job(?:_with \"\$PY2\")? (arm\w+) (drop|username)", runner))
    made |= set(re.findall(r"run_job (arm\w+) (drop|username) read", runner))  # arm 1, no list
    made |= set(re.findall(r"record (arm4) (drop)", runner))  # arm 4 runs at boot
    judged = {tuple(k.split("/")) for k in [*check.EXPECTED, *check.ARM3]}
    assert made == judged


def test_the_sheet_names_the_check():
    assert "check.py" in SHEET.read_text(encoding="utf-8")


def test_the_check_reads_no_value():
    """The report never holds the value; the check must not start reading one either."""
    source = (PROBE / "check.py").read_text(encoding="utf-8")
    assert "get_password" not in source and "keyring" not in source


def _run(*args):
    return subprocess.run(
        [sys.executable, str(PROBE / "check.py"), *args], capture_output=True, text=True
    )


def test_a_partial_report_does_not_exit_0(tmp_path):
    """A sitting that stopped early must not read as passed by its exit code."""
    partial = _sitting(**{"arm5/drop": None, "arm5/username": None})
    assert _run(_report(tmp_path, partial)).returncode == 3


def test_no_report_and_a_broken_line_are_told_apart_from_a_deviation(tmp_path):
    assert _run().returncode == 2
    assert _run(str(tmp_path / "absent.jsonl")).returncode == 2
    broken = tmp_path / "broken.jsonl"
    broken.write_text('{"arm": "arm1", "mode": "drop"\n', encoding="utf-8")
    result = _run(str(broken))
    assert result.returncode == 2
    assert "Traceback" not in result.stderr


# C1 (James, 2026-11-28, read of #114 at e362106): check.py never read `unlock`. Arms 6a/6b
# expect "no canary", and a keychain that stayed locked is classed `locked`, which fits that.
# So a failed unlock in the red control was reported as MATCHES, when nothing was tested.
FAILED_UNLOCK = {"rc": 1, "errors": ["unlock-keychain: returned 1"]}


def _unlock_failed(record):
    return {**record, "unlock": FAILED_UNLOCK}


@pytest.mark.parametrize(
    "key, record",
    [
        ("arm6a/drop", _unlock_failed(_by_path("arm6a", -25293))),
        ("arm6b/drop", _unlock_failed(_read("arm6b", "KeyringLocked", status=-25308))),
    ],
    ids=["arm6a-path-25293", "arm6b-list-locked"],
)
def test_a_failed_unlock_deviates_whatever_was_read(key, record):
    verdict, text = next((v, t) for v, n, t in check.judge(_sitting(**{key: record})) if n == key)
    assert verdict == "DEVIATES"
    assert "unlock failed" in text


def test_a_failed_unlock_with_only_an_errors_entry_deviates():
    record = {**_read("arm7"), "unlock": {"rc": 0, "errors": ["unlock-keychain: bad"]}}
    assert _verdicts(_sitting(**{"arm7/drop": record}))["arm7/drop"] == "DEVIATES"


def test_a_successful_unlock_is_judged_as_before():
    record = {**_by_path("arm6a", -25293), "unlock": {"rc": 0, "errors": []}}
    assert _verdicts(_sitting(**{"arm6a/drop": record}))["arm6a/drop"] == "MATCHES"


def test_an_arm_3_half_whose_unlock_failed_cannot_be_the_half_that_read():
    halves = {
        "arm3a/drop": _unlock_failed(_read("arm3a", "value", canary=True)),
        "arm3b/drop": _read("arm3b"),
        "arm3c/drop": _read("arm3c"),
    }
    verdicts = _verdicts(_sitting(**halves))
    assert verdicts["arm3"] == "DEVIATES"
