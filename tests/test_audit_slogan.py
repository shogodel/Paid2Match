"""Regression tests for the slogan + footer change set (audit 2026-11-28).

Two staleness bugs found by the audit, both non-rendering but real:

1. messages.pot was never regenerated for the slogan change: it still
   carried the old slogan msgids, so the next `pybabel update` would have
   re-added them to the .po files as active entries. The template must
   track the source strings.
2. The dead "Made in Canada" msgid lingered in all three .po files
   (nothing renders it since the footer credit line replaced it).
"""

import gettext
import io

from babel.messages.pofile import read_po

OLD_SLOGAN = "The referral network for hiring"
OLD_LEAD_FRAGMENT = "humans hire humans"
NEW_SLOGAN = "Peer-to-peer payments for social media. Don't pay blindly."
DEAD_MSGID = "Made in Canada"


def _po_catalog(path):
    with open(path, encoding="utf-8") as f:
        return {m.id: m.string for m in read_po(f) if m.id}


def _mo_catalog(path):
    with open(path, "rb") as f:
        return gettext.GNUTranslations(f)._catalog


class TestSloganCatalogFreshness:
    def test_pot_tracks_the_new_slogan(self):
        """messages.pot must contain the new slogan and none of the
        retired strings — otherwise the next pybabel update re-infects
        the .po files."""
        catalog = _po_catalog("messages.pot")
        assert NEW_SLOGAN in catalog
        assert OLD_SLOGAN not in catalog
        assert not any(OLD_LEAD_FRAGMENT in msgid for msgid in catalog)
        assert DEAD_MSGID not in catalog

    def test_po_files_have_no_retired_slogan_or_dead_entry(self):
        """No .po file may carry the old slogan, the old lead, or the
        dead 'Made in Canada' entry (nothing renders it anymore)."""
        for lang in ("en", "fr", "es"):
            catalog = _po_catalog(
                f"translations/{lang}/LC_MESSAGES/messages.po"
            )
            assert NEW_SLOGAN in catalog, f"{lang}: new slogan missing"
            assert OLD_SLOGAN not in catalog, f"{lang}: old slogan present"
            assert not any(
                OLD_LEAD_FRAGMENT in msgid for msgid in catalog
            ), f"{lang}: old lead present"
            assert DEAD_MSGID not in catalog, f"{lang}: dead entry present"

    def test_mo_files_have_no_retired_slogan_or_dead_entry(self):
        """The compiled catalogs must match the .po files: no retired
        slogan, no old lead, no dead entry."""
        for lang in ("en", "fr", "es"):
            catalog = _mo_catalog(
                f"translations/{lang}/LC_MESSAGES/messages.mo"
            )
            assert OLD_SLOGAN not in catalog, f"{lang}: old slogan in .mo"
            assert not any(
                OLD_LEAD_FRAGMENT in msgid
                for msgid in catalog
                if isinstance(msgid, str)
            ), f"{lang}: old lead in .mo"
            assert DEAD_MSGID not in catalog, f"{lang}: dead entry in .mo"
