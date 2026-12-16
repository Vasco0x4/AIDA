"""
PDF report: WeasyPrint may only load inline images (data:image/...).

Finding fields and methodology.md are Markdown written by the AI or by users,
and Markdown keeps raw HTML. The report must neither read the backend's files
(file://) nor fetch URLs from its network position, and must not embed what it
would get (<link rel="attachment">). Inline images and the logo still render.

Each test first renders the same HTML with WeasyPrint's default fetcher, to
show that the check would catch the leak.
"""
import base64
import http.server
import io
import re
import threading

import pytest
from PIL import Image
from weasyprint import HTML

from models.card import Card
from services.report_service import InlineImagesOnly, generate_pdf_report

IMAGE = re.compile(rb"/Subtype\s*/Image")   # one per distinct image in the PDF


def png(color) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (48, 32), color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def default_pdf(html: str) -> bytes:
    """What WeasyPrint makes of the HTML with its default URL fetcher."""
    out = io.BytesIO()
    HTML(string=html).write_pdf(out)
    return out.getvalue()


def add_finding(db, assessment, **fields) -> None:
    db.add(Card(assessment_id=assessment.id, card_type="finding", title="Finding",
                severity="HIGH", status="confirmed", **fields))
    db.commit()


async def report(db, assessment) -> bytes:
    return (await generate_pdf_report(db, assessment.id)).getvalue()


@pytest.fixture
def server():
    """A local web server that records every path asked for."""
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.hits = hits
    httpd.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield httpd
    httpd.shutdown()
    httpd.server_close()


async def test_local_files_are_neither_read_nor_attached(db, make, tmp_path):
    secret = tmp_path / "backend.env"
    secret.write_text("SECRET_KEY=must-not-leave-the-backend\n")
    url = secret.as_uri()
    html = (
        '<link rel="attachment" href="file:///etc/hostname">\n\n'
        f'<link rel="attachment" href="{url}">\n\n'
        f'<a rel="attachment" href="{url}">notes</a>\n\n'
        f'<img src="{url}">\n\n'
        f'<style>@import url("{url}");</style>\n\n'
        f'<div style="background-image: url({url})">x</div>\n'
    )
    assert b"/EmbeddedFile" in default_pdf(html)

    assessment = make.assessment()
    add_finding(db, assessment, proof=html, technical_analysis=html, notes=html)
    pdf = await report(db, assessment)
    assert b"/EmbeddedFile" not in pdf
    assert b"must-not-leave-the-backend" not in pdf


async def test_internal_urls_are_not_fetched(db, make, server):
    u = server.url
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
           f'<image href="{u}/from-svg.png" width="10" height="10"/></svg>')
    html = (
        '<img src="http://127.0.0.1:8000/api/system/host-helper">\n\n'
        f'<img src="{u}/img.png">\n\n'
        f'<link rel="stylesheet" href="{u}/style.css">\n\n'
        f'<link rel="attachment" href="{u}/attachment.txt">\n\n'
        f'<style>@import url("{u}/import.css");</style>\n\n'
        f'<div style="background-image: url({u}/background.png)">x</div>\n\n'
        f'<img src="data:image/svg+xml;base64,{base64.b64encode(svg.encode()).decode()}">\n'
    )
    default_pdf(html)
    assert len(server.hits) >= 5, server.hits
    server.hits.clear()

    assessment = make.assessment()
    add_finding(db, assessment, technical_analysis=html, proof=f"![shot]({u}/markdown.png)")
    await report(db, assessment)
    assert server.hits == []


async def test_inline_images_and_the_logo_still_render(db, make):
    plain = make.assessment()
    add_finding(db, plain, proof="Proof without any picture.")
    pictured = make.assessment()
    add_finding(db, pictured, proof=(
        f"Login page:\n\n![login page]({png((220, 38, 38))})\n\n"
        f'<img src="{png((37, 99, 235))}" alt="admin panel">\n'
    ))

    logo_only = len(IMAGE.findall(await report(db, plain)))
    assert logo_only >= 1            # the logo (its alpha channel is one more image)
    assert len(IMAGE.findall(await report(db, pictured))) == logo_only + 2


def test_the_fetcher_only_lets_inline_images_through():
    fetcher = InlineImagesOnly()
    for url in ("file:///etc/hostname", "http://127.0.0.1:8000/health",
                "https://example.com/logo.png", "ftp://example.com/x",
                "data:text/css,body{}", "data:application/octet-stream;base64,TVqQ",
                " data:image/png;base64,AAAA"):
        with pytest.raises(ValueError):
            fetcher.fetch(url)
    for url in (png((0, 0, 0)), "DATA:image/png;base64," + png((1, 1, 1)).split(",", 1)[1]):
        assert fetcher.fetch(url).read()[:8] == b"\x89PNG\r\n\x1a\n"
