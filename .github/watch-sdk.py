#!/usr/bin/env python3
"""Tells, in an issue, about new versions of Proton's JavaScript SDK and changed plans for it.

ezproton stops working when Proton changes Drive's encryption, until it uses an SDK that supports that. Proton
announces it in the SDK's README and changelogs. Run by .github/workflows/watch-sdk.yml; with --show, it only
shows what it would write.

What was already told is kept in the issue itself: each text ends with a hidden line about that."""

import hashlib
import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

SDK = "https://github.com/ProtonDriveApps/sdk"
RAW = "https://raw.githubusercontent.com/ProtonDriveApps/sdk/HEAD/"
TITLE = "Watch Proton's SDK for Drive's new encryption"
SEEN = re.compile(r"<!-- seen: (\d+\.\d+\.\d+) (\w+) -->")
# How gh names the workflow: --author takes the second, and JSON gives the first.
BOT = ("app/github-actions", "github-actions[bot]")
TELLING = re.compile(r"crypt|migrat|breaking|deprecat", re.I)


def key(version):
    return tuple(map(int, version.split(".")))


def versions(changelog):
    """{version: its part of the changelog}"""
    parts = re.split(r"(?m)^## js/v(\d+\.\d+\.\d+)\b.*\n", changelog)
    if len(parts) < 3:
        sys.exit("The SDK's changelog has no versions in it. Did Proton change how it looks?")
    return dict(zip(parts[1::2], (part.strip() for part in parts[2::2])))


def plans(readme):
    """What the README says about the state of the SDK, with the date of the new encryption."""
    found = re.search(r"(?ms)^## Current Status\n(.*?)(?=^## |\Z)", readme)
    if not found:
        sys.exit("The SDK's README has no \"Current Status\" any more. Look at it: " + SDK)
    return found[1].strip()


def quote(text):
    """As code, so that nothing in it links to an issue or notifies anyone."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"{fence}text\n{text[:15000]}\n{fence}"


def news(changelog, readme, used, seen):
    """What to write, or None. `seen` is (version, digest of the plans) from the last time, or None."""
    found, status = versions(changelog), plans(readme)
    digest = hashlib.sha256(" ".join(status.split()).encode()).hexdigest()[:16]
    since, old_digest = seen or (used, None)
    new = sorted((version for version in found if key(version) > key(since)), key=key, reverse=True)
    if not new and digest == old_digest:
        return None
    changes = "\n\n".join(f"{version}\n{found[version]}" for version in new)
    out = []
    if digest != old_digest:
        out.append(("**Proton changed what it says about its plans.** " if seen else "What Proton says about its plans")
                   + f" ([README]({SDK}#current-status)):\n\n{quote(status)}")
    if new:
        out.append(f"New versions of the SDK: {', '.join(new)}. ezproton uses {used}. "
                   f"([changelog]({SDK}/blob/HEAD/client/js/CHANGELOG.md))\n\n{quote(changes)}")
        telling = [line.strip() for line in changes.splitlines() if TELLING.search(line)]
        out.append("**These lines may be about the new encryption:**\n\n" + quote("\n".join(telling)) if telling else
                   "Nothing in there seems to be about the new encryption.")
    latest = max([*found, since], key=key)
    return "\n\n".join([*out, f"<!-- seen: {latest} {digest} -->"])


def last_seen(issue):
    """Only what the workflow wrote itself counts: anyone can comment."""
    texts = [issue["body"], *(comment["body"] for comment in issue["comments"]
                              if comment["author"]["login"] in BOT)]
    marks = [mark for text in texts for mark in SEEN.findall(text)]
    return marks[-1] if marks else None


def get(path):
    with urllib.request.urlopen(RAW + path, timeout=60) as answer:
        return answer.read().decode()


def gh(*args, **kwargs):
    return subprocess.run(["gh", *args], check=True, text=True, stdout=subprocess.PIPE, **kwargs).stdout


def main():
    build = (Path(__file__).resolve().parent.parent / "sdk/build.sh").read_text()
    used = re.search(r"(?m)^sdk_version=(\S+)", build)[1]
    issues = json.loads(gh("issue", "list", "--author", BOT[1], "--state", "all", "--limit", "100",
                           "--json", "number,title,state,body,comments"))
    issue = max((i for i in issues if i["title"] == TITLE), key=lambda i: i["number"], default=None)
    text = news(get("client/js/CHANGELOG.md"), get("README.md"), used, last_seen(issue) if issue else None)
    if text is None:
        print("Nothing new.")
    elif "--show" in sys.argv:
        print(text)
    elif issue and issue["state"] == "OPEN":
        print(gh("issue", "comment", str(issue["number"]), "--body-file", "-", input=text))
    else:
        intro = ("ezproton stops working when Proton changes Drive's encryption, until it uses an SDK that supports that. "
                 "Every week, this issue gets a comment if there's a new SDK or if Proton's plans changed. Close it once "
                 "ezproton supports the new encryption; later news then opens a new one.\n\n")
        print(gh("issue", "create", "--title", TITLE, "--body-file", "-", input=intro + text))


if __name__ == "__main__":
    main()
