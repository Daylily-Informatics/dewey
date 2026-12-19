"""Render and recognize ordered pages in a dedicated PDFium process."""

import csv
import io
import json
import subprocess
import sys

import pypdfium2
from PIL import Image, ImageDraw, ImageOps

from dewey_service.ocr_runtime import tesseract_executable


def document_pages(data, media_type, selected=None):
    if media_type == "application/pdf":
        with pypdfium2.PdfDocument(data) as document:
            for index in range(len(document)) if selected is None else (selected - 1,):
                if not 0 <= index < len(document):
                    raise ValueError("Page is unavailable")
                page = document[index]
                try:
                    bitmap = page.render(scale=2.5, may_draw_forms=False)
                    try:
                        with bitmap.to_pil() as image:
                            yield index + 1, image
                    finally:
                        bitmap.close()
                finally:
                    page.close()
    else:
        with Image.open(io.BytesIO(data)) as source:
            count = getattr(source, "n_frames", 1)
            for index in range(count) if selected is None else (selected - 1,):
                if not 0 <= index < count:
                    raise ValueError("Page is unavailable")
                source.seek(index)
                with ImageOps.exif_transpose(source) as oriented, oriented.convert("RGB") as image:
                    yield index + 1, image


def recognize_page(image, page):
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    output = subprocess.run(
        [tesseract_executable(), "stdin", "stdout", "-l", "eng", "--psm", "11", "tsv"],
        input=stream.getvalue(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
    ).stdout.decode()
    width, height = image.size
    words, lines, previous = [], [], None
    for row in csv.DictReader(io.StringIO(output), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row["level"] != "5" or not row["text"].strip():
            continue
        line = (row["block_num"], row["par_num"], row["line_num"])
        if line != previous:
            lines.append([])
            previous = line
        lines[-1].append(row["text"])
        left, top, w, h = (int(row[key]) for key in ("left", "top", "width", "height"))
        words.append(
            {
                "index": len(words),
                "text": row["text"],
                "confidence": float(row["conf"]),
                "box": [left / width, top / height, w / width, h / height],
            }
        )
    return {"page": page, "width_px": width, "height_px": height, "words": words}, "\n".join(
        " ".join(line) for line in lines
    )


def main():
    mode, media_type = sys.argv[1:3]
    data = sys.stdin.buffer.read()
    if mode == "render":
        for _, image in document_pages(data, media_type, int(sys.argv[3])):
            left, top, width, height = map(float, sys.argv[4:8])
            with image.convert("RGBA") as base:
                overlay = Image.new("RGBA", base.size)
                try:
                    w, h = base.size
                    ImageDraw.Draw(overlay).rectangle(
                        (left * w, top * h, (left + width) * w, (top + height) * h),
                        fill=(255, 222, 45, 83),
                        outline=(155, 68, 0, 255),
                        width=max(2, round(w / 500)),
                    )
                    base.alpha_composite(overlay)
                    base.save(sys.stdout.buffer, format="PNG")
                finally:
                    overlay.close()
        return
    if mode != "ocr":
        raise ValueError("Unknown representation")
    pages, text = [], []
    for number, image in document_pages(data, media_type):
        page, content = recognize_page(image, number)
        pages.append(page)
        text.append(content)
    json.dump({"pages": pages, "text": "\n\n".join(text).strip()}, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
