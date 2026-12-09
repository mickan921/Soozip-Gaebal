"""Use APT's source parser to discover mirrors on the online Ubuntu workstation."""
from email.parser import Parser
from functools import cache
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from .models import BuildError

SUITES = ("noble", "noble-updates", "noble-security")
COMPONENTS = ("main", "restricted", "universe", "multiverse")
ARCHIVE = "https://archive.ubuntu.com/ubuntu/"
SECURITY = "https://security.ubuntu.com/ubuntu/"
CA_BUNDLE = Path("/etc/ssl/certs/ca-certificates.crt")
UBUNTU_KEY = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"


def host_mirrors(apt_options=()):
    # Cached Release metadata identifies main-only mirrors. --no-release-info
    # also sees newly edited sources before the host has run apt update.
    def targets(*args):
        result = subprocess.run(["apt-get", *apt_options, "indextargets", *args,
                                 "Identifier: Packages", "Architecture: amd64"],
                                capture_output=True, text=True)
        if result.returncode:
            raise BuildError("APT could not read the host sources. Check apt-get indextargets on the online machine.")
        return result.stdout.splitlines()

    origins = {}
    for line in targets("--format", "$(REPO_URI)\t$(RELEASE)\t$(ORIGIN)"):
        uri, suite, origin = line.split("\t")
        origins[uri, suite] = origin

    @cache
    def signing_key(entry):
        # indextargets identifies a line in a .list or a stanza in a .sources.
        # Consult its key restriction when there is no cached Origin yet.
        name, index = entry.rsplit(":", 1)
        source = Path(name)
        content = source.read_text()
        offset = int(index) - 1
        if source.suffix == ".sources":
            content = "\n".join(line for line in content.splitlines() if not line.startswith("#"))
            stanzas = re.split(r"\n(?:[ \t]*\n)+", content.strip())
            return Parser().parsestr(stanzas[offset]).get("Signed-By", "").strip()
        line = content.splitlines()[offset].partition("#")[0]
        match = re.search(r"\bsigned-by=([^\s\]]+)", line, re.I)
        return match[1] if match else ""

    candidates = {}
    for line in targets("--no-release-info", "--format",
                        "$(REPO_URI)\t$(RELEASE)\t$(SOURCESENTRY)\t$(COMPONENT)"):
        uri, suite, entry, component = line.split("\t")
        if suite in SUITES and component in COMPONENTS:
            candidates.setdefault((uri, suite, entry), set()).add(component)

    mirrors = {suite: [] for suite in SUITES}
    for (uri, suite, entry), components in candidates.items():
        url = urlsplit(uri)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.query or url.fragment or any(char.isspace() for char in uri)):
            continue
        origin = origins.get((uri, suite))
        if origin and origin != "$(ORIGIN)":
            if origin != "Ubuntu":
                continue
        else:
            # A newly selected mirror may have no cached Release yet.
            key = signing_key(entry)
            if key and key != UBUNTU_KEY:
                continue
            filename = Path(entry.rsplit(":", 1)[0]).name
            if (not key and filename not in ("ubuntu.sources", "ubuntu.list") and
                    url.path.rstrip("/") != "/ubuntu" and components == {"main"}):
                continue
        if uri not in mirrors[suite]:
            mirrors[suite].append(uri)
    return mirrors


def write_mirror_sources(directory, mirrors):
    directory.mkdir()
    stanzas = []
    selected = {}
    for suite in SUITES:
        addresses = mirrors[suite] or (mirrors["noble"] if suite == "noble-updates" else [])
        fallback = [SECURITY, ARCHIVE] if suite == "noble-security" else [ARCHIVE]
        selected[suite] = list(dict.fromkeys([*addresses, *fallback]))
        filename = suite + ".mirrors"
        (directory / filename).write_text("".join(
            f"{uri}\tpriority:{index}\n" for index, uri in enumerate(selected[suite], 1)))
        stanzas.append(f"Types: deb\nURIs: mirror+file:/etc/apt/soozip/{filename}\nSuites: {suite}\n"
                       f"Components: {' '.join(COMPONENTS)}\nArchitectures: amd64\n"
                       f"Signed-By: {UBUNTU_KEY}\n")
    (directory / "ubuntu.sources").write_text("\n".join(stanzas))
    return selected
