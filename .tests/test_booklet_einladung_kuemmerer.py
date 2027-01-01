"""Tests für die Einladungs- und Mitmachen-Seite mit Hintergrundbild und die Kümmerer-Porträts.

Die PDF-Tests laufen nur, wenn WeasyPrint samt Pango geladen werden kann
(unter Windows z. B. mit WEASYPRINT_DLL_DIRECTORIES auf den Tesseract-Ordner).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import fitz
from PIL import Image

from src.core.models.booklet import BookletPage, BookletRequest
from src.core.resource_tracking import ResourceCalculator
from src.processors.booklet.images import portrait_square
from src.processors.booklet.render import BookletRenderer, portrait_positions_mm
from src.processors.booklet.tokens import BACKDROP_PX, PORTRAIT_PX, photo_frame_for
from src.processors.booklet_processor import BookletProcessor


def _weasyprint_available() -> bool:
    try:
        from weasyprint import HTML  # type: ignore
        HTML(string="<p>x</p>").write_pdf()
        return True
    except Exception:
        return False


WEASYPRINT_OK = _weasyprint_available()

INTRO = (
    "Seit fünf Jahren sammeln Brixnerinnen und Brixner mit b*coop Ideen für ihre Stadt "
    "und setzen sie gemeinsam um.\n\n**Blättere, und schau, wo du mitmachen willst.**"
)
OUTRO = (
    "1. Eine Idee spricht dich an? Scanne ihren QR-Code.\n"
    "2. Du hast selbst eine Idee? Trag sie im bwiki ein.\n"
    "3. Du willst erst einmal schauen? Komm zu einem offenen Treffen."
)


class TestModel(unittest.TestCase):
    def test_text_page_has_image_slot_only_with_image(self) -> None:
        with_image = BookletPage.from_dict({"type": "text", "image_url": "https://x/y.jpg"}, 0)
        without = BookletPage.from_dict({"type": "text"}, 1)
        self.assertTrue(with_image.has_image_slot)
        self.assertFalse(without.has_image_slot)

    def test_caretakers_and_kicker_are_parsed(self) -> None:
        page = BookletPage.from_dict({
            "type": "project",
            "kicker": "Einladung",
            "caretakers": [{"initials": "AN", "image_url": "https://x/a.jpg"}, {"initials": "MK"}, {"initials": ""}],
        }, 0)
        self.assertEqual(page.kicker, "Einladung")
        self.assertEqual([c.initials for c in page.caretakers], ["AN", "MK"])
        self.assertEqual(page.to_dict()["caretakers"][0]["image_url"], "https://x/a.jpg")

    def test_schema_rejects_caretaker_without_initials(self) -> None:
        from src.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            BookletRequest.from_dict({"pages": [{"type": "project", "caretakers": [{"image_url": "x"}]}]})


class TestGeometry(unittest.TestCase):
    def test_backdrop_frame_is_full_page_with_bleed(self) -> None:
        mm, px = photo_frame_for("text")
        self.assertEqual(mm, (126, 126))
        self.assertEqual(px, BACKDROP_PX)
        self.assertEqual(px, (1488, 1488))

    def test_portrait_positions(self) -> None:
        self.assertEqual(portrait_positions_mm(0), [])
        self.assertEqual(portrait_positions_mm(1), [(0, 0)])
        self.assertEqual(portrait_positions_mm(3), [(21, 0), (10.5, 0), (0, 0)])
        # Neun passen in eine Reihe: 84 mm Versatz plus 14 mm Porträt, Satzspiegel 100 mm
        nine = portrait_positions_mm(9)
        self.assertEqual(nine[0], (84, 0))
        self.assertEqual({top for _, top in nine}, {0})
        # Die zehnte Person steht rechtsbündig in der untersten Reihe, die erste Reihe rückt nach oben
        ten = portrait_positions_mm(10)
        self.assertEqual(ten[0], (84, -12))
        self.assertEqual(ten[9], (0, 0))

    def test_portrait_square_is_gray_and_never_upscaled(self) -> None:
        big = portrait_square(Image.new("RGB", (900, 1400), (200, 40, 40)))
        self.assertEqual(big.size, (PORTRAIT_PX, PORTRAIT_PX))
        r, g, b = big.getpixel((10, 10))
        self.assertTrue(r == g == b)
        small = portrait_square(Image.new("RGB", (80, 60), (10, 200, 10)))
        self.assertEqual(small.size, (60, 60))


class TestPagesWithPortraitsAndBackdrop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        BookletProcessor.work_root = self.tmp / "work"
        photo = self.tmp / "foto.jpg"
        Image.new("RGB", (3000, 2000), (60, 110, 70)).save(photo, "JPEG", quality=90)
        face = self.tmp / "gesicht.jpg"
        Image.new("RGB", (600, 800), (190, 150, 120)).save(face, "JPEG", quality=90)
        self.request = BookletRequest.from_dict({
            "title": "Testheft",
            "pages": [
                {"type": "cover", "id": "cover", "title": "b*coop Projektheft", "image_url": str(photo)},
                {"type": "text", "id": "einladung", "template": "intro", "kicker": "Einladung",
                 "heading": "Brixen ist voller Ideen.", "markdown": INTRO, "image_url": str(photo), "focus": {"y": 30}},
                {"type": "project", "id": "garten", "title": "b*garden", "theme": "Natur", "text": "Ein Garten für alle.",
                 "image_url": str(photo), "organization": {"name": "b*coop"},
                 "caretakers": [{"initials": "AN", "image_url": str(face)}, {"initials": "MK"}]},
                {"type": "project", "id": "viele", "title": "Viele Hände", "theme": "Leben", "text": "Fünf Menschen.",
                 "caretakers": [{"initials": "A1", "image_url": str(self.tmp / "fehlt.jpg")},
                                {"initials": "B2"}, {"initials": "C3"}, {"initials": "D4"}, {"initials": "E5"}]},
                {"type": "text", "id": "mitmachen", "template": "outro", "kicker": "Mitmachen",
                 "heading": "Wo passt du dazu?", "markdown": OUTRO, "qr_url": "https://wiki.bcommonslab.org"},
                {"type": "back", "id": "back", "markdown": "wiki.bcommonslab.org"},
            ],
        })
        self.processor = BookletProcessor(ResourceCalculator(), process_id="job-einladung")
        self.images = self.processor.prepare_images(self.request)

    def tearDown(self) -> None:
        BookletProcessor.work_root = None
        self._tmp.cleanup()

    def test_backdrop_image_is_prepared_only_where_given(self) -> None:
        by_page = {r.page_id: r for r in self.images.images}
        self.assertIn("einladung", by_page)
        self.assertNotIn("mitmachen", by_page)
        self.assertEqual((by_page["einladung"].output_width, by_page["einladung"].output_height), (1488, 1488))

    def test_portraits_ready_missing_and_error(self) -> None:
        status = {(p.page_id, p.index): p.status for p in self.images.portraits}
        self.assertEqual(status[("garten", 0)], "ready")
        self.assertEqual(status[("garten", 1)], "missing")
        self.assertEqual(status[("viele", 0)], "error")
        # Alle werden aufbereitet, auch ab der vierten Person
        self.assertEqual(status[("viele", 4)], "missing")
        work = Path(self.images.work_dir) / "images"
        self.assertTrue((work / "garten-portrait-1.jpg").is_file())
        self.assertIn("images/garten-portrait-1.jpg", self.images.assets)

    def test_html_has_all_portraits_and_backdrop(self) -> None:
        html = BookletRenderer().render_html(self.request, self.images)
        self.assertIn('src="images/garten-portrait-1.jpg"', html)
        self.assertIn('<span class="initials">MK</span>', html)
        self.assertIn('<span class="initials">A1</span>', html)  # Ladefehler: Initialen
        self.assertIn('<span class="initials">E5</span>', html)  # fünfte Person statt Zähler
        self.assertNotIn('<span class="initials">+', html)
        self.assertIn('style="right: 10.5mm; top: 0.0mm"', html)  # erstes von zwei Porträts
        self.assertIn('<span class="category">NATUR</span>', html)  # Thema bleibt links im Balken
        self.assertIn('class="backdrop" src="images/einladung.jpg"', html)
        self.assertIn('<div class="kicker">Einladung</div>', html)
        self.assertIn("<ol>", html)
        self.assertIn('<span class="panel-foot-label">wiki.bcommonslab.org</span>', html)
        # Mitmachen ohne Bild: dunkle Markenfläche statt Foto
        self.assertIn('<div class="bleed plate-dark"></div>', html)

    def test_pdf_backdrop_resolution_and_text(self) -> None:
        if not WEASYPRINT_OK:
            self.skipTest("WeasyPrint/Pango nicht verfügbar")
        result = self.processor.render_pdf(self.request, self.images)
        assert result.pdf is not None
        self.assertTrue(result.pdf["page_count_ok"])
        intro_page = result.pdf["pages"][1]
        backdrop = max(intro_page["images"], key=lambda i: i["box_mm"]["width"])
        self.assertAlmostEqual(backdrop["box_mm"]["width"], 126.0, delta=0.3)
        self.assertGreaterEqual(backdrop["ppi"], 299)

        doc = fitz.open(str(Path(result.work_dir) / "heft.pdf"))
        try:
            self.assertIn("Brixen ist voller Ideen.", doc[1].get_text())
            self.assertIn("NATUR", doc[2].get_text())
            self.assertIn("MK", doc[2].get_text())
        finally:
            doc.close()

    def test_mail_copy_is_trimmed_and_smaller(self) -> None:
        if not WEASYPRINT_OK:
            self.skipTest("WeasyPrint/Pango nicht verfügbar")
        result = self.processor.render_pdf(self.request, self.images)
        assert result.pdf is not None
        mail = result.pdf["mail"]
        self.assertEqual(mail["file"], "heft-mail.pdf")
        self.assertIn("heft-mail.pdf", result.assets)
        self.assertLess(mail["bytes"], mail["print_bytes"])

        doc = fitz.open(str(Path(result.work_dir) / "heft-mail.pdf"))
        try:
            page = doc[1]
            # Ohne Beschnitt: 120 mm statt 126 mm
            self.assertAlmostEqual(page.rect.width * 25.4 / 72, 120.0, delta=0.3)
            self.assertIn("Brixen ist voller Ideen.", page.get_text())
            xref = max(page.get_images(full=True), key=lambda i: i[2] * i[3])[0]
            info = doc.extract_image(xref)
            rect = page.get_image_rects(xref)[0]
            ppi = info["width"] / (rect.width / 72.0)
            self.assertLess(ppi, 160)
        finally:
            doc.close()


if __name__ == "__main__":
    unittest.main()
