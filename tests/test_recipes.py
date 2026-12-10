from pathlib import Path
import unittest

try:
    import yaml
except ImportError:  # CI installs it; stdlib-only locally
    yaml = None

ROOT = Path(__file__).resolve().parents[1]
RECIPES = ROOT / "recipes"


def load(name):
    return yaml.safe_load((RECIPES / name).read_text())


def includes(name):
    return [m["from-file"] for m in load(name)["modules"] if m.get("from-file")]


def modules(name, _seen=()):
    """The effective module list, with `from-file` includes expanded."""
    if name in _seen:
        raise ValueError(f"cyclic from-file: {' -> '.join(_seen + (name,))}")
    out = []
    for m in load(name)["modules"]:
        inc = m.get("from-file")
        if not inc:
            out.append(m)
        else:
            out.extend(modules(inc, _seen + (name,)))
    return out


def flat_types(name):
    return [m["type"] for m in modules(name)]


def flatpaks(name):
    return {
        p
        for m in modules(name)
        if m.get("type") == "default-flatpaks"
        for c in m["configurations"]
        for p in c.get("install", [])
    }


@unittest.skipUnless(yaml, "PyYAML not installed")
class RecipeSplitTests(unittest.TestCase):
    def test_recipes_parse_and_include_the_shared_files(self):
        for name in ("recipe.yml", "recipe-desktop.yml"):
            self.assertIn("common.yml", includes(name), name)
            self.assertIn("flatpaks.yml", includes(name), name)
        self.assertEqual(load("recipe-desktop.yml")["name"], "fawos-desktop")

    def test_gaming_pieces_only_in_desktop(self):
        self.assertIn("sunshine", (RECIPES / "recipe-desktop.yml").read_text())
        for name in ("recipe.yml", "common.yml"):
            self.assertNotIn("sunshine", (RECIPES / name).read_text())

    def test_initramfs_before_signing_before_systemd_at_the_end(self):
        for name in ("recipe.yml", "recipe-desktop.yml"):
            types = flat_types(name)
            self.assertLess(types.index("initramfs"), types.index("signing"))
            self.assertEqual(types[-2:], ["signing", "systemd"])

    def test_desktop_files_not_in_laptop_recipe(self):
        self.assertNotIn("system-desktop", (RECIPES / "recipe.yml").read_text())
        self.assertIn("system-desktop", (RECIPES / "recipe-desktop.yml").read_text())


@unittest.skipUnless(yaml, "PyYAML not installed")
class AutoUpdateTests(unittest.TestCase):
    """Stock updaters bypass fawos-update's 7-day hold, so they must stay off."""

    def test_stock_auto_updaters_disabled_and_notifier_enabled(self):
        for name in ("recipe.yml", "recipe-desktop.yml"):
            m = [m for m in load(name)["modules"] if m.get("type") == "systemd"][-1]
            self.assertTrue(
                {"bootc-fetch-apply-updates.timer", "flatpak-system-updates.timer"}
                <= set(m["system"]["disabled"]),
                name,
            )
            self.assertIn("flatpak-user-updates.timer", m["user"]["disabled"], name)
            self.assertIn("fawos-update-notify.service", m["user"]["enabled"], name)


@unittest.skipUnless(yaml, "PyYAML not installed")
class FlatpakListTests(unittest.TestCase):
    """The list is shared, so it cannot drift between the two images again."""

    def test_laptop_flatpaks_are_a_subset_of_desktop(self):
        missing = flatpaks("recipe.yml") - flatpaks("recipe-desktop.yml")
        self.assertFalse(missing, f"missing from recipe-desktop.yml: {sorted(missing)}")

    def test_shared_list_has_thunderbird_and_localsend(self):
        shared = flatpaks("flatpaks.yml")
        self.assertTrue(
            {"org.mozilla.thunderbird", "org.localsend.localsend_app"} <= shared, shared
        )

    def test_steam_only_on_the_desktop_image(self):
        self.assertIn("com.valvesoftware.Steam", flatpaks("recipe-desktop.yml"))
        self.assertNotIn("com.valvesoftware.Steam", flatpaks("recipe.yml"))


@unittest.skipUnless(yaml, "PyYAML not installed")
class LocalSendTests(unittest.TestCase):
    """LocalSend must be installed everywhere *and* reachable from a phone.

    Inbound 53317 is what makes phone → PC work; PC → phone only uses outgoing
    traffic, so dropping the ports fails one direction and looks like an app bug.
    """

    def test_installed_in_both_images(self):
        for name in ("recipe.yml", "recipe-desktop.yml"):
            self.assertIn("org.localsend.localsend_app", flatpaks(name), name)

    def test_inbound_ports_open_in_public_zone(self):
        import xml.etree.ElementTree as ET

        zone = ET.parse(ROOT / "files/system/etc/firewalld/zones/public.xml").getroot()
        ports = {(p.get("port"), p.get("protocol")) for p in zone.iter("port")}
        self.assertTrue({("53317", "tcp"), ("53317", "udp")} <= ports, ports)
        # The zone file replaces the stock one, so the defaults must survive.
        services = {s.get("name") for s in zone.iter("service")}
        self.assertTrue({"ssh", "mdns", "dhcpv6-client"} <= services, services)

    def test_reconciler_unit_enabled_in_both_images(self):
        # firewalld keeps its own copy of the zone in /etc, so the zone shipped in
        # the image is not enough on machines that already exist.
        for name in ("recipe.yml", "recipe-desktop.yml"):
            m = [m for m in load(name)["modules"] if m.get("type") == "systemd"][-1]
            self.assertIn("fawos-firewall.service", m["system"]["enabled"], name)


if __name__ == "__main__":
    unittest.main()
