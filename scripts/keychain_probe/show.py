"""Reading job.py's JSON: one line per arm for the person at the keyboard, and the three
answers the runner's stop rules need."""

import json
import sys

HALVES = (("arm3a", "none"), ("arm3b", "unsigned"), ("arm3c", "cdhash"))


def _same(entry: str, target: str, home: str) -> bool:
    if entry.startswith("~/") and home:
        entry = home.rstrip("/") + entry[1:]
    return entry.removesuffix("-db") == target.removesuffix("-db")


def reached(r: dict) -> bool:
    """The job's keychain is on the list a read goes through. Judged here from the lists the
    record holds, not from the job's own `on_list`, because the job judged it wrongly once:
    in sitting 2 the domain's list held the keychain and the effective list did not."""
    search = r.get("search") or {}
    target = search.get("target") or ""
    home = (r.get("facts") or {}).get("home_env", "")
    effective = search.get("search_list") or []
    return (
        search.get("on_list") is True
        and bool(target)
        and any(_same(e, target, home) for e in effective)
    )


def _part(name: str, read: dict) -> str:
    canary = "CANARY READ" if read.get("value_equals_canary") else "no canary"
    return f"{name}: {canary}, {read.get('outcome')}, OSStatus {read.get('osstatus')}"


def line(r: dict) -> str:
    head = f"{r.get('arm')}/{r.get('mode')}"
    if "failed" in r:
        return f"{head}: FAILED in the job, {r['failed']}"
    facts = r.get("facts", {})
    who = f"uid {facts.get('uid')}, console {facts.get('console_user')}"
    search = r.get("search")
    off_list = search is not None and not reached(r)
    held = " (its own domain list has it)" if off_list and search.get("domain_on_list") else ""
    if r.get("action") == "search" or (off_list and "read_path" not in r):
        if off_list:
            return f"{head}: NOT ON THE SEARCH LIST ({search.get('domain')}){held}, no read ({who})"
        return f"{head}: on the search list ({search.get('domain')}) ({who})"
    if "read" not in r and "read_path" not in r:
        step = r.get("prepare", r.get("reset", {}))
        return f"{head}: {r.get('action')} {json.dumps(step)} ({who})"
    parts = []
    if "read" in r:
        parts.append(_part("list", r["read"]))
    elif off_list:
        parts.append(f"list: NOT ON THE SEARCH LIST ({search.get('domain')}){held}")
    else:
        parts.append("list: no list in this job")
    if "read_path" in r:
        parts.append(_part("path", r["read_path"]))
    unlock = r.get("unlock", {})
    if unlock.get("rc") or unlock.get("errors"):
        parts.insert(0, "UNLOCK FAILED")
    return f"{head}: {'; '.join(parts)} ({who})"


def records(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(text) for text in f if text.strip()]


def prepared(path: str) -> bool:
    """Every `prepare` in this file worked: return code 0, which shows only the last line
    of `security -i`, and no failed line. A failed one makes the next arm meaningless."""
    found = records(path)
    return bool(found) and all(
        r.get("prepare", {}).get("rc") == 0 and not r["prepare"].get("errors") for r in found
    )


def listed(path: str) -> bool:
    """Every job in this file had the keychain on its own search list. A reading job that set
    no list at all fails too: that is how f6df90b read past the keychain in sitting 1."""
    found = records(path)
    return bool(found) and all(reached(r) for r in found)


def unlocked(path: str) -> bool:
    """Every job in this file unlocked the keychain: rc 0 and no errors. A job that recorded
    no unlock at all fails too. C1 (James on #114): the runner stops on a failed unlock,
    because an arm read on a keychain that stayed locked tests nothing."""
    found = records(path)
    return bool(found) and all(
        isinstance(r.get("unlock"), dict)
        and not r["unlock"].get("rc")
        and not r["unlock"].get("errors")
        for r in found
    )


def winner(path: str) -> str:
    """Route and partition of the first half of arm 3 that read the canary, the list route
    first because it leaves the host's read path as it is, or nothing."""
    found = {r.get("arm"): r for r in records(path)}
    for route, key in (("list", "read"), ("path", "read_path")):
        for arm, partition in HALVES:
            if ((found.get(arm) or {}).get(key) or {}).get("value_equals_canary"):
                return f"{route} {partition}"
    return ""


if __name__ == "__main__":
    if sys.argv[1] == "--prepared":
        sys.exit(0 if prepared(sys.argv[2]) else 1)
    if sys.argv[1] == "--unlocked":
        sys.exit(0 if unlocked(sys.argv[2]) else 1)
    if sys.argv[1] == "--listed":
        sys.exit(0 if listed(sys.argv[2]) else 1)
    if sys.argv[1] == "--winner":
        sys.stdout.write(winner(sys.argv[2]))  # no newline: no winner writes nothing at all
        sys.exit(0)
    for record in records(sys.argv[1]):
        print(line(record))
