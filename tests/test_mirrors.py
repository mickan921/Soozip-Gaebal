"""Exercise host source discovery using APT itself, without fetching indexes."""
from pathlib import Path
import shutil
import tempfile
import unittest

from offline_apt_builder.mirrors import ARCHIVE, SECURITY, UBUNTU_KEY, host_mirrors, write_mirror_sources


@unittest.skipUnless(shutil.which("apt-get"), "Ubuntu APT required")
class MirrorTests(unittest.TestCase):
    def test_enabled_host_mirrors_and_signed_fallback_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = root / "sources.list.d"
            parts.mkdir()
            lists = root / "empty-indexes"
            lists.mkdir()
            primary = root / "sources.list"
            primary.write_text(
                "# deb https://disabled.example/ubuntu noble main\n"
                "deb https://mirror.kakao.com/ubuntu noble main\n"
                "deb-src https://source.example/ubuntu noble main\n"
                "deb [arch=arm64] https://ports.example/ubuntu noble main\n"
                "deb [signed-by=/other.gpg] https://vendor.example/ubuntu noble main\n"
                "deb https://ppa.launchpadcontent.net/example/ppa/ubuntu noble main\n")
            (parts / "ubuntu.sources").write_text(
                "Types: deb\nEnabled: no\nURIs: https://disabled.example/ubuntu\n"
                "Suites: noble\nComponents: main\n\n"
                "Types: deb\nURIs: https://second.example/archive\n"
                "Suites: noble\n noble-updates noble-backports\nComponents: main\n"
                f"Signed-By: {UBUNTU_KEY}\n\n"
                "Types: deb\nURIs: https://security.example/archive\n"
                "Suites: noble-security\nComponents: main\n")
            (parts / "old.list.save").write_text("deb https://old.example/ubuntu noble main\n")
            options = ["-o", f"Dir::Etc::sourcelist={primary}", "-o", f"Dir::Etc::sourceparts={parts}",
                       "-o", f"Dir::State::lists={lists}"]
            mirrors = host_mirrors(options)
            self.assertEqual(mirrors, {
                "noble": ["https://mirror.kakao.com/ubuntu/", "https://second.example/archive/"],
                "noble-updates": ["https://second.example/archive/"],
                "noble-security": ["https://security.example/archive/"]})
            dest = root / "result"
            selected = write_mirror_sources(dest, mirrors)
            self.assertEqual(selected["noble"], mirrors["noble"] + [ARCHIVE])
            self.assertEqual(selected["noble-security"], mirrors["noble-security"] + [SECURITY, ARCHIVE])
            self.assertEqual((dest / "noble.mirrors").read_text().splitlines(), [
                f"{uri}\tpriority:{i}" for i, uri in enumerate(selected["noble"], 1)])
            self.assertEqual((dest / "ubuntu.sources").read_text().count("Signed-By: " + UBUNTU_KEY), 3)
            primary.write_text("deb https://changed.example/ubuntu noble main\n")
            self.assertEqual(host_mirrors(options)["noble"][0], "https://changed.example/ubuntu/")
