"""Render one PDF page to PNG in a dedicated process, without storing document bytes."""

from __future__ import annotations

import sys

import pypdfium2


def main():
    # Standard PDFium wheels do not enable JavaScript/XFA. Do not initialize a
    # form environment, execute actions, or follow links from document content.
    with pypdfium2.PdfDocument(sys.stdin.buffer.read()) as document:
        page = document[0]
        width, height = page.get_size()
        bitmap = page.render(scale=min(768 / width, 1024 / height), may_draw_forms=False)
        try:
            image = bitmap.to_pil()
            try:
                image.save(sys.stdout.buffer, format="PNG")
            finally:
                image.close()
        finally:
            bitmap.close()
            page.close()


if __name__ == "__main__":
    main()
