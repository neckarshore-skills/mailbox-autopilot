"""#76 L11: smoke tests for the keychain probe. The probe itself runs only on the target
Mac, with the owner at the keyboard, so these hold what can be held anywhere: it refuses
everywhere else, its secrets stay out of argv, and the value it reads is never printed."""

import importlib.util
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import keyring.backends.macOS as macos
import keyring.errors
import pytest

ROOT = Path(__file__).resolve().parent.parent
PROBE = ROOT / "scripts" / "keychain_probe"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"keychain_probe_{name}", PROBE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


job = _load("job")
show = _load("show")


def test_the_runner_refuses_anywhere_but_the_target_mac_as_root():
    r = subprocess.run(
        ["bash", str(PROBE / "probe.sh"), "setup"], capture_output=True, text=True, timeout=30
    )
    assert r.returncode == 2
    assert "probe:" in r.stderr


def test_the_runner_can_be_started_as_the_sheet_says():
    """James on #97, finding 1: the sheet says `sudo ./probe.sh`."""
    assert os.access(PROBE / "probe.sh", os.X_OK)


def _script_commands() -> set[str]:
    script = (PROBE / "probe.sh").read_text(encoding="utf-8")
    return set(re.findall(r"^  ([a-z0-9-]+)\) cmd_", script, re.M))


def test_every_command_of_the_run_sheet_exists():
    sheet = (ROOT / "docs/2026-11-02-keychain-probe-runsheet.md").read_text(encoding="utf-8")
    used = set(re.findall(r"probe\.sh ([a-z0-9-]+)", sheet))
    assert {"setup", "arm3", "arm4b", "status", "cleanup"} <= used
    assert used <= _script_commands()


def test_the_printed_command_runs_for_the_throwaway_user_only(tmp_path):
    """James's third read of #97, T1: it is printed into the owner's own terminal, and without
    a keychain argument it writes to the default keychain of whoever runs it. The check runs
    in a real shell here, as somebody who is not `mbxprobe`, with `id` on the path and no
    `security`, so a line that got past the check would fail and print nothing of use."""
    (tmp_path / "id").symlink_to(shutil.which("id"))
    script = (PROBE / "probe.sh").read_text(encoding="utf-8")
    line = re.search(r"^  printf '(\[ .*)\\n' \\$", script, re.M).group(1)
    r = subprocess.run(
        ["/bin/bash", "-c", line.replace("%s", "/nonexistent/python")],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": str(tmp_path)},
    )
    assert "NOT DONE" in r.stdout and "not found" not in r.stderr


def test_the_sheet_checks_the_owners_keychain_and_bans_writes_there():
    sheet = (ROOT / "docs/2026-11-02-keychain-probe-runsheet.md").read_text(encoding="utf-8")
    assert "security find-generic-password -s mailbox-cleanup-probe" in sheet
    assert "No `security` write as `german`" in sheet


def test_the_output_directory_is_not_open_to_everyone():
    """James on #97, finding 5: root writes predictable names there."""
    script = (PROBE / "probe.sh").read_text(encoding="utf-8")
    assert "1777" not in script and "chown -h" in script


def test_setup_keeps_root_out_of_the_owners_home():
    """James on #97, finding 6: sudo keeps HOME on macOS, and uv writes there."""
    script = (PROBE / "probe.sh").read_text(encoding="utf-8")
    assert "export HOME=/var/root" in script


def test_the_runner_is_valid_bash():
    subprocess.run(["bash", "-n", str(PROBE / "probe.sh")], check=True, timeout=30)


def test_the_uv_it_installs_is_the_one_ci_pins():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    pins = set(re.findall(r'version: "(\d+\.\d+\.\d+)"', ci))
    script = (PROBE / "probe.sh").read_text(encoding="utf-8")
    assert re.search(r'^UV_VERSION="(.+?)"', script, re.M).group(1) in pins


def test_the_probe_reads_with_the_locked_keyring():
    pin = re.search(r'"keyring==([\d.]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = (PROBE / "requirements.txt").read_text(encoding="utf-8")
    assert f"keyring=={pin.group(1)}" in requirements
    assert "--hash=sha256:" in requirements


def _argv():
    return ["--arm", "armX", "--mode", "username", "--action", "read"] + [
        "--user",
        "u",
        "--group",
        "g",
        "--search-domain",
        "user",
    ]


PATH_MISSING = {"outcome": "status", "osstatus": -25300, "value_equals_canary": False}


@pytest.fixture
def no_system(lists, monkeypatch):
    monkeypatch.setattr(job, "read_at", lambda path, service: PATH_MISSING)


def test_the_value_never_reaches_the_output(no_system, monkeypatch, capsys):
    monkeypatch.setattr(macos.Keyring, "get_password", lambda self, s, a: job.CANARY)
    assert job.main(_argv()) == 0
    out = capsys.readouterr().out
    assert job.CANARY not in out
    assert json.loads(out)["read"] == {
        "outcome": "value",
        "osstatus": None,
        "value_equals_canary": True,
    }


def test_a_value_that_is_not_the_canary_is_not_taken_for_it(no_system, monkeypatch, capsys):
    monkeypatch.setattr(macos.Keyring, "get_password", lambda self, s, a: "something else")
    job.main(_argv())
    out = capsys.readouterr().out
    assert "something else" not in out and json.loads(out)["read"]["value_equals_canary"] is False


def _raises(kind, status):
    def get_password(self, service, account):
        try:
            raise OSError(status, "from the Security framework")
        except OSError as e:
            raise kind("cannot read") from e

    return get_password


@pytest.mark.parametrize(
    "answer, outcome, status",
    [
        (lambda self, s, a: None, "none", None),
        (_raises(keyring.errors.KeyringLocked, -128), "KeyringLocked", -128),
        (_raises(keyring.errors.KeyringError, -25308), "KeyringError", -25308),
        (_raises(RuntimeError, -1), "other", -1),
    ],
    ids=["missing", "locked", "not-allowed", "other"],
)
def test_each_answer_of_the_keychain_is_told_apart(monkeypatch, answer, outcome, status):
    """Arm 7 needs missing told from locked, or a red arm proves nothing."""
    monkeypatch.setattr(macos.Keyring, "get_password", answer)
    read = job.read_item(job.SERVICE)
    assert (read["outcome"], read["osstatus"]) == (outcome, status)


@pytest.fixture
def framework(monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("keyring's macOS module loads the Security framework at import")
    """The Security framework calls `read_at` makes, stood in for. The real calls run only in
    the macOS CI job (tests/test_keychain_probe_real.py), never on a laptop's own keychain."""
    from keyring.backends.macOS import api

    state = {"open": 0, "copy": -25300, "value": job.CANARY, "queries": []}

    def open_keychain(path, ref):
        state["path"] = path
        return state["open"]

    def copy(query, ref):
        state["queries"].append(query)
        return state["copy"]

    def query(**kwargs):
        return kwargs

    monkeypatch.setattr(api._sec, "SecKeychainOpen", open_keychain, raising=False)
    monkeypatch.setattr(
        api._sec,
        "SecKeychainSetUserInteractionAllowed",
        lambda allowed: state.__setitem__("ui", allowed) or 0,
        raising=False,
    )
    monkeypatch.setattr(api._found, "CFArrayCreate", lambda *a: 4096, raising=False)
    monkeypatch.setattr(api, "create_query", query)
    monkeypatch.setattr(api, "SecItemCopyMatching", copy)
    monkeypatch.setattr(api, "cfstr_to_str", lambda data: state["value"])
    return state


@pytest.mark.parametrize("status", [-25300, -25294, -25308, -128, -25293])
def test_the_path_read_keeps_the_frameworks_status(framework, status):
    """Not-found is never turned into `None` here: that is the mapping that hid sitting 1
    and sitting 2 behind a `none`."""
    framework["copy"] = status
    read = job.read_at("/k/probe.keychain-db", job.SERVICE)
    assert read == {"outcome": "status", "osstatus": status, "value_equals_canary": False}
    assert framework["path"] == b"/k/probe.keychain-db"
    sent = framework["queries"][0]
    assert sent["kSecMatchSearchList"].value is not None
    assert (sent["kSecAttrService"], sent["kSecAttrAccount"]) == (job.SERVICE, job.ACCOUNT)


def test_the_path_read_turns_prompts_off_before_it_reads(framework):
    """A locked keychain otherwise waits for a dialog (macOS CI job, first green run)."""
    job.read_at("/k/probe.keychain-db", job.SERVICE)
    assert framework["ui"] == 0


def test_the_list_read_runs_before_prompts_are_turned_off(monkeypatch):
    order = []
    monkeypatch.setattr(job, "read_item", lambda service: order.append("list") or {})
    monkeypatch.setattr(job, "read_at", lambda path, service: order.append("path") or {})
    job.both_reads(job.SERVICE, "/k/probe.keychain-db", reached=True)
    assert order == ["list", "path"]


def test_the_path_read_names_a_keychain_it_cannot_open(framework):
    framework["open"] = -25294
    read = job.read_at("/k/absent.keychain-db", job.SERVICE)
    assert read["osstatus"] == -25294 and framework["queries"] == []


@pytest.mark.parametrize("value, equal", [(job.CANARY, True), ("something else", False)])
def test_the_path_read_compares_and_drops_the_value(framework, value, equal):
    framework["copy"], framework["value"] = 0, value
    read = job.read_at("/k/probe.keychain-db", job.SERVICE)
    assert read == {"outcome": "value", "osstatus": 0, "value_equals_canary": equal}
    assert value not in json.dumps(read)


def test_a_failing_arm_still_prints_its_line(monkeypatch, capsys):
    def broken(group):
        raise OSError("no such thing")

    monkeypatch.setattr(job, "facts", broken)
    assert job.main(_argv()) == 0
    assert json.loads(capsys.readouterr().out)["failed"] == "OSError"


@pytest.fixture
def security(monkeypatch, tmp_path):
    calls = []

    def run(argv, input=None, **kw):
        calls.append((argv, input))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setenv("HOME", str(tmp_path))
    return calls


def _scripts(calls) -> str:
    return "\n".join(script for _, script in calls)


def test_the_unlock_secret_goes_to_security_on_stdin_never_in_argv(security):
    job.prepare("s3cret", trust=True, partition="unsigned")
    assert all(argv == [job.SECURITY, "-i"] for argv, _ in security)
    script = _scripts(security)
    assert "create-keychain -p s3cret" in script
    assert "-S apple-tool:,apple:,unsigned: " in script


def test_the_cdhash_half_names_this_interpreter(security, monkeypatch):
    """James on #97, section 2: an ad-hoc signed binary may get a `cdhash:` partition."""
    monkeypatch.setattr(job, "_codesign", lambda: "Identifier=x\nCDHash=abc123\n")
    job.prepare("s", trust=True, partition="cdhash")
    assert "-S apple-tool:,apple:,cdhash:abc123 " in _scripts(security)


def test_the_signature_is_read_at_the_level_that_shows_the_cdhash(security):
    """`codesign -dv` prints no CDHash, and half 3c needs it."""
    job._codesign()
    assert security[0][0][:2] == ["/usr/bin/codesign", "-dvvv"]


def test_the_partition_list_and_the_trust_entry_are_each_a_switch(security):
    job.prepare("s", trust=False, partition="none")
    script = _scripts(security)
    assert "add-generic-password" in script
    assert " -T " not in script and "partition-list" not in script


def test_a_secret_in_an_error_line_is_masked(monkeypatch):
    def run(argv, input=None, **kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="unlock -p s3cret: returned 1")

    monkeypatch.setattr(job.subprocess, "run", run)
    assert job.security_script(["x"], "s3cret")["errors"] == ["unlock -p ***: returned 1"]


def _report(tmp_path, *lines) -> str:
    path = tmp_path / "report.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    return str(path)


def _arm(name, read):
    return {"arm": name, "read": {"value_equals_canary": read}}


@pytest.mark.parametrize(
    "reads, partition",
    [
        ((True, True, True), "list none"),
        ((False, True, True), "list unsigned"),
        ((False, False, True), "list cdhash"),
        ((False, False, False), ""),
    ],
    ids=["3a", "3b", "3c", "none"],
)
def test_later_arms_use_the_half_that_read_and_none_stops_them(tmp_path, reads, partition):
    lines = [_arm(f"arm3{h}", r) for h, r in zip("abc", reads, strict=True)]
    assert show.winner(_report(tmp_path, _arm("arm1", True), *lines)) == partition


def test_the_list_route_wins_over_the_path_route_and_the_path_route_counts(tmp_path):
    """The list route leaves the host's read path as it is, so it is preferred."""
    path_b = {"arm": "arm3b", "read_path": {"value_equals_canary": True}}
    assert show.winner(_report(tmp_path, path_b)) == "path unsigned"
    both = [path_b, _arm("arm3c", True)]
    assert show.winner(_report(tmp_path, *both)) == "list cdhash"


@pytest.mark.parametrize(
    "record, ok",
    [
        ({"prepare": {"rc": 0}}, True),
        ({"prepare": {"rc": 1}}, False),
        ({"failed": "OSError"}, False),
    ],
    ids=["ok", "failed-line", "failed-job"],
)
def test_a_failed_prepare_stops_the_run(tmp_path, record, ok):
    assert show.prepared(_report(tmp_path, record)) is ok


def test_an_empty_prepare_output_stops_the_run(tmp_path):
    assert show.prepared(_report(tmp_path)) is False


def test_no_winner_writes_nothing_at_all(tmp_path):
    """James's re-read of #97, N1: a lone newline passed the shell's `-s`."""
    report = _report(tmp_path, _arm("arm3a", False), _arm("arm3b", False), _arm("arm3c", False))
    r = subprocess.run(
        [sys.executable, str(PROBE / "show.py"), "--winner", report],
        capture_output=True,
        timeout=30,
    )
    assert (r.returncode, r.stdout) == (0, b"")


def test_a_failed_line_with_a_good_return_code_is_a_failed_prepare(tmp_path):
    """James's re-read of #97, N2: `security -i` returns the status of its last line."""
    record = {"prepare": {"rc": 0, "errors": ["add-generic-password: returned 45"]}}
    assert show.prepared(_report(tmp_path, record)) is False


def test_a_failed_create_stops_before_the_canary_can_land_elsewhere(monkeypatch, tmp_path):
    """Measured: `add-generic-password` with a keychain that does not exist writes to the
    default keychain without a word."""
    seen = []

    def run(argv, input=None, **kw):
        seen.append(input)
        return SimpleNamespace(returncode=1, stdout="create-keychain: returned 1", stderr="")

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = job.prepare("s", trust=True, partition="none")
    assert result["errors"] == ["create-keychain: returned 1"]
    assert len(seen) == 1 and "add-generic-password" not in seen[0]


# --- the search list: sitting 1 on the target Mac, 2026-11-03 ---------------------------
# Measured there: a user search list written in one launchd job is on disk, but the next job
# sees only the System keychain. keyring 25.7.0 ignores a keychain path, so a reading job
# reaches the probe keychain only if it puts it on its own search list first.


def test_keyring_cannot_be_pointed_at_a_keychain():
    """The reason the list is set in the job: the pinned backend says so in its own code."""
    source = Path(macos.__file__).read_text(encoding="utf-8")
    assert "Specified keychain is ignored" in source


@pytest.mark.parametrize(
    "entries, listed",
    [
        (["/Users/u/Library/Keychains/probe.keychain-db"], True),
        (["~/Library/Keychains/probe.keychain"], True),  # how the plist on disk spelled it
        (["/Users/u/Library/Keychains/probe.keychain"], True),
        (["/Library/Keychains/System.keychain", "/Library/Keychains/System.keychain"], False),
        (["/Users/other/Library/Keychains/probe.keychain-db"], False),
        ([], False),
    ],
    ids=["db", "tilde", "no-db", "system-only", "other-home", "empty"],
)
def test_a_keychain_is_found_on_the_list_in_either_spelling(entries, listed):
    path = "/Users/u/Library/Keychains/probe.keychain-db"
    assert job.on_list(entries, path, home="/Users/u") is listed


def test_arm_5_reads_the_keychain_the_gui_login_made(monkeypatch):
    monkeypatch.setenv("HOME", "/Users/u")
    assert job._keychain_path("login") == "/Users/u/Library/Keychains/login.keychain-db"
    assert job._keychain_path() == "/Users/u/Library/Keychains/probe.keychain-db"


SYSTEM_ONLY = ["/Library/Keychains/System.keychain", "/Library/Keychains/System.keychain"]


@pytest.fixture
def lists(monkeypatch, tmp_path):
    """`security` whose search list holds what this job set, and nothing a job before it set.

    `works` are the domains whose list takes the keychain. `reaches` are the domains whose
    list also reaches the effective one, the list `list-keychains` without `-d` prints and a
    read goes through. Sitting 2 measured a domain in the first set and not in the second:
    the stand-in sitting 1's fix was tested against could not show that, so it is a switch."""
    state = {"calls": [], "domain": {}, "effective": [], "works": {"user"}, "reaches": {"user"}}

    def run(argv, input=None, **kw):
        state["calls"].append((argv, input))
        for line in (input or "").splitlines():
            m = re.match(r"list-keychains -d (\w+) -s (\S+)", line)
            if m and m.group(1) in state["works"]:
                state["domain"][m.group(1)] = [m.group(2)]
                if m.group(1) in state["reaches"]:
                    state["effective"] = [m.group(2)]
        if list(argv[1:2]) == ["list-keychains"]:
            if "-d" in argv:
                shown = state["domain"].get(argv[argv.index("-d") + 1], [])
            else:
                shown = state["effective"] or SYSTEM_ONLY
            return SimpleNamespace(returncode=0, stdout="".join(f'    "{x}"\n' for x in shown))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(job.subprocess, "run", run)
    monkeypatch.setattr(job, "facts", lambda group: {"uid": 1})
    monkeypatch.setenv("HOME", str(tmp_path))
    return state


def _job(action):
    return ["--arm", "armX", "--mode", "drop", "--action", action, "--user", "u", "--group", "g"]


def test_the_job_sets_the_search_list_before_it_reads(lists, monkeypatch, capsys):
    order = []
    monkeypatch.setattr(job, "drop_to", lambda user: None)
    monkeypatch.setattr(job, "read_at", lambda path, service: PATH_MISSING)
    monkeypatch.setattr(
        job, "read_item", lambda service: order.append(len(lists["calls"])) or {"outcome": "none"}
    )
    job.main(_job("read") + ["--search-domain", "user"])
    record = json.loads(capsys.readouterr().out)
    sets = [i for i, (_, s) in enumerate(lists["calls"]) if s and "list-keychains -d user -s" in s]
    assert sets and order and sets[0] < order[0]
    assert record["search"]["on_list"] is True and record["search"]["domain"] == "user"


def test_a_keychain_that_is_not_on_the_list_is_not_read_through_it(lists, monkeypatch, capsys):
    """Sitting 1: a read past the list says `none`, which looks like an answer and is not.
    The path route still runs, because it does not go through the list."""
    lists["works"] = set()
    paths = []
    monkeypatch.setattr(job, "drop_to", lambda user: None)
    monkeypatch.setattr(job, "read_item", lambda service: pytest.fail("read past the list"))
    monkeypatch.setattr(job, "read_at", lambda path, service: paths.append(path) or PATH_MISSING)
    job.main(_job("unlock-read") + ["--search-domain", "user"])
    record = json.loads(capsys.readouterr().out)
    assert record["search"]["on_list"] is False
    assert "read" not in record and record["list_read"] == "not reached"
    assert record["read_path"] == PATH_MISSING and paths[0].endswith("probe.keychain-db")
    assert record["unlock"] == {"rc": 0, "errors": []}


def test_a_job_without_a_list_reads_by_path_only(lists, monkeypatch, capsys):
    """Arm 1, and every arm when no domain reached the effective list in arm 2."""
    monkeypatch.setattr(job, "drop_to", lambda user: None)
    monkeypatch.setattr(job, "read_item", lambda service: pytest.fail("a list read, no list"))
    monkeypatch.setattr(job, "read_at", lambda path, service: PATH_MISSING)
    job.main(_job("read"))
    record = json.loads(capsys.readouterr().out)
    assert "search" not in record and record["list_read"] == "not reached"
    assert record["read_path"]["osstatus"] == -25300


def test_sitting_2_a_domain_list_that_holds_is_not_the_list_a_read_goes_through(
    lists, monkeypatch, capsys
):
    """Sitting 2, 2026-11-24, every reading job: `list-keychains -d user` held the probe
    keychain and plain `list-keychains` held the System keychain twice. The guard looked at
    the first, said `on_list`, and three halves of arm 3 read nothing they could have read."""
    lists["reaches"] = set()
    monkeypatch.setattr(job, "drop_to", lambda user: None)
    monkeypatch.setattr(job, "read_item", lambda service: pytest.fail("read past the list"))
    monkeypatch.setattr(job, "read_at", lambda path, service: PATH_MISSING)
    job.main(_job("unlock-read") + ["--search-domain", "user"])
    search = json.loads(capsys.readouterr().out)["search"]
    assert search["domain_on_list"] is True
    assert search["search_list"] == SYSTEM_ONLY
    assert search["on_list"] is False


def test_a_search_job_only_sets_and_looks(lists, monkeypatch, capsys):
    monkeypatch.setattr(job, "drop_to", lambda user: None)
    monkeypatch.setattr(job, "read_item", lambda service: pytest.fail("a search job read"))
    job.main(_job("search") + ["--search-domain", "user"])
    assert json.loads(capsys.readouterr().out)["search"]["on_list"] is True


def test_prepare_records_the_list_it_leaves_behind(lists, monkeypatch, capsys):
    """Sitting 1 could not tell 'the write did not land' from 'the next job did not see it',
    because the facts were taken before `prepare` ran."""
    monkeypatch.setattr(job, "drop_to", lambda user: None)
    job.main(_job("prepare"))
    record = json.loads(capsys.readouterr().out)
    assert record["after_prepare"]["search_list"][0].endswith("probe.keychain-db")


PROBE_KC = "/Users/mbxprobe/Library/Keychains/probe.keychain-db"


def _searched(on_list, effective=None):
    if effective is None:
        effective = [PROBE_KC] if on_list else SYSTEM_ONLY
    return {
        "arm": "armX",
        "facts": {"home_env": "/Users/mbxprobe"},
        "search": {
            "domain": "user",
            "target": PROBE_KC,
            "domain_list": [PROBE_KC],
            "search_list": effective,
            "on_list": on_list,
        },
    }


SITTING_2_ARM_3A = {  # trimmed from the report of 2026-11-24, 17:52:58Z; uids and paths only
    "arm": "arm3a",
    "mode": "drop",
    "action": "unlock-read",
    "facts": {"uid": 502, "console_user": "german", "home_env": "/Users/mbxprobe"},
    "search": {
        "domain": "user",
        "domain_list": [PROBE_KC],
        "on_list": True,
        "search_list": SYSTEM_ONLY,
    },
    "unlock": {"errors": [], "rc": 0},
    "read": {"osstatus": None, "outcome": "none", "value_equals_canary": False},
}


@pytest.mark.parametrize(
    "lines, ok",
    [
        ((_searched(True),), True),
        ((_searched(True), _searched(False)), False),
        (({"arm": "armX", "read": {}},), False),  # a reading job that set no list at all
        ((), False),
        ((_searched(True, effective=SYSTEM_ONLY),), False),  # the job says yes, its list no
        ((SITTING_2_ARM_3A,), False),
    ],
    ids=["listed", "one-not", "no-search", "empty", "job-wrong", "sitting-2"],
)
def test_the_runner_learns_whether_the_job_had_the_keychain_on_its_list(tmp_path, lines, ok):
    assert show.listed(_report(tmp_path, *lines)) is ok


def test_sitting_2_would_have_stopped_at_arm_2_on_the_line_the_owner_reads():
    line = show.line(SITTING_2_ARM_3A)
    assert "NOT ON THE SEARCH LIST" in line and "no canary" not in line


def test_a_refused_read_says_so_on_the_line_the_owner_reads():
    refused = {"arm": "arm3a", "mode": "drop", "search": {"domain": "user", "on_list": False}}
    line = show.line(refused)
    assert "NOT ON THE SEARCH LIST" in line and "no canary" not in line


def test_a_failed_unlock_shows_on_the_line_the_owner_reads():
    line = show.line(
        {
            "arm": "arm3a",
            "mode": "drop",
            "unlock": {"rc": 1, "errors": ["unlock-keychain: returned 1"]},
            "read": {"outcome": "none", "osstatus": None, "value_equals_canary": False},
        }
    )
    assert "UNLOCK FAILED" in line


# --- the runner past its guard, against stand-ins for the system ----------------------

FAKE_LAUNCHCTL = r"""#!PYTHON
import json, os, plistlib, sys
if sys.argv[1] != "bootstrap":
    sys.exit(1 if sys.argv[1] == "print" else 0)
doc = plistlib.load(open(sys.argv[3], "rb"))
args = doc["ProgramArguments"]
open(os.environ["WALK_LOG"], "a").write(json.dumps(args) + "\n")
get = lambda flag: args[args.index(flag) + 1]
arm, action = get("--arm"), get("--action")
r = {"arm": arm, "mode": get("--mode"), "action": action, "facts": {"uid": 501}}
if action == "prepare":
    bad = arm == os.environ.get("WALK_FAIL_PREPARE")
    r["prepare"] = {"rc": 0, "errors": ["add-generic-password: returned 45"] if bad else []}
# Sitting 1: a list set in an earlier job is gone; only a domain set in this job can hold.
domain = get("--search-domain") if "--search-domain" in args else ""
listed = bool(domain) and domain in os.environ.get("WALK_DOMAINS", "user").split(",")
# Sitting 2: a domain may take the keychain and still not reach the effective list.
wrong = domain in os.environ.get("WALK_DOMAIN_ONLY", "").split(",")
kc = "/Users/mbxprobe/Library/Keychains/probe.keychain-db"
r["facts"]["home_env"] = "/Users/mbxprobe"
if domain:
    effective = [kc] if listed and not wrong else ["/Library/Keychains/System.keychain"]
    r["search"] = {"domain": domain, "target": kc, "search_list": effective,
                   "on_list": listed or wrong}
    listed = listed and not wrong
if action == "unlock-read":
    bad = arm in os.environ.get("WALK_FAIL_UNLOCK", "").split(",")
    r["unlock"] = {"rc": 1 if bad else 0, "errors": ["unlock-keychain: returned 51"] if bad else []}
if action in ("read", "unlock-read"):
    # job.both_reads: the list route only where the list reaches, the path route always.
    if listed:
        hit = arm in os.environ.get("WALK_READS", "").split(",")
        r["read"] = {"outcome": "value" if hit else "none", "osstatus": None,
                     "value_equals_canary": hit}
    else:
        r["list_read"] = "not reached"
    hit = arm in os.environ.get("WALK_PATH_READS", "").split(",")
    r["read_path"] = {"outcome": "value" if hit else "status", "osstatus": 0 if hit else -25300,
                      "value_equals_canary": hit}
open(doc["StandardOutPath"], "a").write(json.dumps(r) + "\n")
"""
FAKE_ID = r"""#!/bin/bash
if [ "$1" = "-u" ]; then echo 0; exit 0; fi
[ -e "$WALK_ROOT/user-exists" ]
"""
FAKE_SYSADMINCTL = r"""#!/bin/bash
if [ "$1" = "-addUser" ]; then
  touch "$WALK_ROOT/user-exists"
else
  rm -f "$WALK_ROOT/user-exists"
fi
"""
FAKE_INSTALL = r"""#!/bin/bash
while [ "${1#-}" != "$1" ]; do shift 2; done
cp "$@"
"""
FAKE_UV = r"""#!/bin/bash
for a; do last="$a"; done
if [ "$2" = "venv" ]; then
  mkdir -p "$last/bin"
  ln -s "$WALK_PYTHON" "$last/bin/python"
fi
if [ "$2" = "python" ]; then mkdir -p "$UV_PYTHON_INSTALL_DIR"; fi
"""
FAKE_TAR = r"""#!/bin/bash
for a; do dir="$a"; done
mkdir -p "$dir/uv-aarch64-apple-darwin"
cp "$WALK_ROOT/stubs/fake-uv" "$dir/uv-aarch64-apple-darwin/uv"
"""
SIMPLE_STUBS = {
    "chown": "",
    "createhomedir": 'mkdir -p "$WALK_ROOT/Users/mbxprobe"',
    "curl": "",
    "dscl": "exit 1",
    "dseditgroup": "",
    "hostname": "echo M1mini",
    "openssl": "echo abc123",
    "sfltool": "",
    "shasum": "cat >/dev/null",
    "stat": "echo german",
    "uname": "echo Darwin",
}


@pytest.fixture
def walk(tmp_path):
    """`probe.sh` with its paths moved under tmp_path and the system's tools stood in for, so
    every branch past `guard` runs, under `/bin/bash`, which is 3.2 on a Mac. This shows the
    script holds together. It says nothing about launchd, the keychain or the real tools."""
    root = tmp_path / "root"
    for d in ("Library/LaunchDaemons", "Users/Shared", "run", "stubs"):
        (root / d).mkdir(parents=True)
    text = (PROBE / "probe.sh").read_text(encoding="utf-8")
    script = root / "run" / "probe.sh"
    script.write_text(
        text.replace("/Library/", f"{root}/Library/").replace("/Users/", f"{root}/Users/"),
        encoding="utf-8",
    )
    script.chmod(0o755)
    for name in ("job.py", "show.py", "requirements.txt"):
        (root / "run" / name).write_text(
            (PROBE / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    stubs = {
        "id": FAKE_ID,
        "install": FAKE_INSTALL,
        "fake-uv": FAKE_UV,
        "launchctl": FAKE_LAUNCHCTL.replace("PYTHON", sys.executable, 1),
        "sysadminctl": FAKE_SYSADMINCTL,
        "tar": FAKE_TAR,
    }
    stubs.update({k: f"#!/bin/bash\n{v}\n" for k, v in SIMPLE_STUBS.items()})
    for name, body in stubs.items():
        path = root / "stubs" / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    env = {
        "PATH": f"{root / 'stubs'}:{os.environ['PATH']}",
        "WALK_ROOT": str(root),
        "WALK_LOG": str(root / "jobs.log"),
        "WALK_PYTHON": sys.executable,
    }

    def run(*commands, **extra):
        last = None
        for command in commands:
            last = subprocess.run(
                [str(script), command],
                capture_output=True,
                text=True,
                timeout=60,
                env={**env, **extra},
            )
            if last.returncode != 0:
                return last
        return last

    run.root = root
    run.jobs = lambda: [
        json.loads(line) for line in (root / "jobs.log").read_text(encoding="utf-8").splitlines()
    ]
    return run


def test_the_whole_sitting_walks_through_and_later_arms_use_the_half_that_read(walk):
    reads = "arm3b,arm4b,arm7,arm5"
    r = walk("setup", "arm1", "arm2", "arm3", "arm6", "arm7", "arm4-install", WALK_READS=reads)
    assert r.returncode == 0, r.stderr
    boot = plistlib.loads(
        (walk.root / "Library/LaunchDaemons/ai.neckarshore.keychain-probe.plist").read_bytes()
    )["ProgramArguments"]
    assert boot[boot.index("--search-domain") + 1] == "user"
    directory = walk.root / "Library/mailbox-autopilot-probe"
    (directory / "out/arm4-boot.out").write_text(
        json.dumps(
            {
                "arm": "arm4",
                "mode": "drop",
                "facts": {"home_env": "/Users/mbxprobe"},
                "unlock": {"rc": 0, "errors": []},  # job.unlock_and_read records it
                "search": {
                    "domain": "user",
                    "target": PROBE_KC,
                    "search_list": [PROBE_KC],
                    "on_list": True,
                },
                "read": {"value_equals_canary": True},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    r = walk("arm4-read", "arm4b", WALK_READS=reads)
    assert r.returncode == 0, r.stderr
    r = walk("arm5-reset")
    assert r.returncode == 0, r.stderr
    printed = next(x for x in r.stdout.splitlines() if "add-generic-password" in x)
    assert printed.startswith('[ "$(id -un)" = mbxprobe ] && security add-generic-password ')
    assert printed.endswith('|| echo "NOT DONE: wrong user, or the add failed"')
    r = walk("arm5-read", "report", WALK_READS=reads)
    assert r.returncode == 0, r.stderr
    assert "arm5/username" in r.stdout or '"arm5"' in r.stdout
    arms = [a[a.index("--arm") + 1] for a in walk.jobs()]
    assert arms == [
        "arm1",
        "arm1",
        "arm2-prepare",
        "arm2-search-user",
        "arm2",
        "arm2",
        "arm3a-prepare",
        "arm3a",
        "arm3b-prepare",
        "arm3b",
        "arm3c-prepare",
        "arm3c",
        "arm6a-prepare",
        "arm6a",
        "arm6b-prepare",
        "arm6b",
        "arm7-prepare",
        "arm7",
        "arm4-prepare",
        "arm4b",
        "arm5-reset",
        "arm5",
        "arm5",
    ]
    prepared = [a for a in walk.jobs() if "prepare" in a]
    later = [a for a in prepared if a[a.index("--arm") + 1].startswith(("arm4", "arm6", "arm7"))]
    assert later and all(a[a.index("--partition") + 1] == "unsigned" for a in later)
    assert any(a[0].endswith("venv312/bin/python") for a in walk.jobs())
    reading = [a for a in walk.jobs() if a[a.index("--action") + 1] in ("read", "unlock-read")]
    past_arm1 = [a for a in reading if a[a.index("--arm") + 1] != "arm1"]
    assert past_arm1 and all(a[a.index("--search-domain") + 1] == "user" for a in past_arm1)
    arm5 = [a for a in reading if a[a.index("--arm") + 1] == "arm5"]
    assert arm5 and all(a[a.index("--keychain") + 1] == "login" for a in arm5)

    r = walk("cleanup")
    assert r.returncode == 1  # the report is still there, and status says so
    assert "keychain-probe-report.jsonl exists" in r.stdout
    (walk.root / "Users/Shared/keychain-probe-report.jsonl").unlink()
    r = walk("status")
    assert r.returncode == 0 and "of the probe is left" in r.stdout


def test_no_half_of_arm_3_stops_the_run_with_the_right_reason(walk):
    r = walk("setup", "arm2", "arm3")
    assert r.returncode == 2 and "no half of arm 3 read the canary" in r.stderr
    for arm in ("arm6", "arm7", "arm4-install", "arm4b"):
        r = walk(arm)
        assert r.returncode == 2 and "no half of arm 3 read the canary" in r.stderr


def test_the_second_domain_is_tried_and_kept_when_the_first_does_not_hold(walk):
    r = walk("setup", "arm2", "arm3", WALK_DOMAINS="dynamic", WALK_READS="arm3a")
    assert r.returncode == 0, r.stderr
    arms = [a[a.index("--arm") + 1] for a in walk.jobs()]
    assert arms[1:3] == ["arm2-search-user", "arm2-search-dynamic"]
    later = [a for a in walk.jobs() if a[a.index("--arm") + 1].startswith("arm3")]
    assert all(a[a.index("--search-domain") + 1] == "dynamic" for a in later if "unlock-read" in a)


def test_no_domain_that_holds_leaves_the_path_route_alone(walk):
    """Row 4b of the sheet: no domain reaches the effective list. The run goes on, every
    reading job reads by path only and sets no list, and the winner says so."""
    env = {"WALK_DOMAINS": "", "WALK_PATH_READS": "arm3c"}
    r = walk("setup", "arm2", **env)
    assert r.returncode == 0, r.stderr
    assert "the path route reads alone" in r.stdout
    r = walk("arm3", **env)
    assert r.returncode == 0, r.stderr
    assert "route and partition that read: path cdhash" in r.stdout
    r = walk("arm7", "arm4-install", **env)
    assert r.returncode == 0, r.stderr
    reading = [a for a in walk.jobs() if a[a.index("--action") + 1] in ("read", "unlock-read")]
    assert reading and all("--search-domain" not in a for a in reading)
    boot = plistlib.loads(
        (walk.root / "Library/LaunchDaemons/ai.neckarshore.keychain-probe.plist").read_bytes()
    )["ProgramArguments"]
    assert "--search-domain" not in boot
    later = [a for a in walk.jobs() if a[a.index("--arm") + 1] in ("arm7-prepare", "arm4-prepare")]
    assert later and all(a[a.index("--partition") + 1] == "cdhash" for a in later)


def test_arm_3_reading_on_neither_route_stops_the_later_arms(walk):
    r = walk("setup", "arm2", "arm3", WALK_DOMAINS="")
    assert r.returncode == 2 and "on either route" in r.stderr
    for arm in ("arm6", "arm7", "arm4-install", "arm4b"):
        r = walk(arm)
        assert r.returncode == 2 and "on either route" in r.stderr, arm


def test_a_job_that_calls_a_domain_list_reached_does_not_get_past_the_runner(walk):
    """Sitting 2 from the runner's side: the job said `on_list` for the domain's own list.
    The runner judges the effective list in the record itself and stops."""
    r = walk("setup", "arm2", WALK_DOMAIN_ONLY="user,dynamic")
    assert r.returncode == 0, r.stderr
    assert "the path route reads alone" in r.stdout
    reading = [a for a in walk.jobs() if a[a.index("--action") + 1] == "read"]
    assert reading and all("--search-domain" not in a for a in reading)


def test_a_reading_arm_without_the_list_stops_the_run(walk):
    """Corrupt the runner the way f6df90b was built, one arm without the in-job list, and the
    gate must stop it instead of reporting `no canary`."""
    script = walk.root / "run/probe.sh"
    text = script.read_text(encoding="utf-8")
    good = 'run_job_with "$@" --search-domain "$domain"'
    assert good in text
    script.write_text(text.replace(good, 'run_job_with "$@"'), encoding="utf-8")
    r = walk("setup", "arm2")
    assert r.returncode == 2 and "not on the job's search list" in r.stderr


def test_a_failed_prepare_line_stops_the_run_with_the_right_reason(walk):
    r = walk("setup", "arm2", WALK_FAIL_PREPARE="arm2-prepare")
    assert r.returncode == 2 and "prepare failed" in r.stderr


def test_a_failing_sfltool_is_not_a_clean_status(walk):
    (walk.root / "stubs/sfltool").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    r = walk("status")
    assert r.returncode == 1 and "sfltool failed" in r.stdout


def test_a_background_task_record_is_named(walk):
    (walk.root / "stubs/sfltool").write_text(
        "#!/bin/bash\necho ai.neckarshore.keychain-probe\n", encoding="utf-8"
    )
    r = walk("status")
    assert r.returncode == 1 and "background task record" in r.stdout


@pytest.mark.parametrize("user, shaped", [(None, False), ("u", True)], ids=["drop", "username"])
def test_the_plist_is_valid_and_keeps_stderr(user, shaped):
    doc = plistlib.loads(job.plist(label="l", program=["p"], out="o", err="e", user=user))
    assert doc["RunAtLoad"] is True and doc["StandardErrorPath"] == "e"
    assert ("UserName" in doc) is shaped


# C1: the runner stops on a failed unlock like on its other stop rules.
@pytest.mark.parametrize(
    "lines, ok",
    [
        (({"arm": "arm6a", "unlock": {"rc": 0, "errors": []}},), True),
        (({"arm": "arm6a", "unlock": {"rc": 1, "errors": []}},), False),
        (({"arm": "arm6a", "unlock": {"rc": 0, "errors": ["unlock-keychain: bad"]}},), False),
        (({"arm": "arm6a"},), False),  # an unlocking job that recorded no unlock at all
        ((), False),
    ],
    ids=["unlocked", "rc", "errors", "no-unlock-record", "empty"],
)
def test_the_runner_learns_whether_the_unlock_succeeded(tmp_path, lines, ok):
    assert show.unlocked(_report(tmp_path, *lines)) is ok


def test_a_failed_unlock_stops_the_run_before_the_next_arm(walk):
    r = walk("setup", "arm2", "arm3", WALK_READS="arm3a")
    assert r.returncode == 0, r.stderr
    r = walk("arm6", WALK_READS="arm3a", WALK_FAIL_UNLOCK="arm6a")
    assert r.returncode == 2 and "arm6a: the unlock failed" in r.stderr
    arms = [a[a.index("--arm") + 1] for a in walk.jobs()]
    assert "arm6a" in arms and "arm6b" not in arms
