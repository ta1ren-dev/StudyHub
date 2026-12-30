"""Tests for document extractors (PDF/scanned/DOCX/PPTX/IPYNB/code/binaries) and bundle packer."""

from __future__ import annotations

import json
from pathlib import Path

import docx
import pymupdf
from pptx import Presentation
from typer.testing import CliRunner

from studyhub.bundler import (
    BundleItemPlan,
    BundlePlan,
    CourseManifest,
    ManifestFileEntry,
    extract_text,
    html_to_markdown,
    pack_bundles,
    write_manifest,
)
from studyhub.cli import app


def test_extract_pdf_normal_and_scanned(tmp_path: Path) -> None:
    # 1. Text-rich PDF (>50 chars/page)
    normal_pdf = tmp_path / "lecture.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text(
        (50, 72),
        "Differential equations lecture 1. Ordinary differential equations and Cauchy problem. "
        "Existence and uniqueness theorem for first-order systems with Lipschitz condition.",
    )
    doc.save(str(normal_pdf))
    doc.close()

    res_ok = extract_text(normal_pdf)
    assert res_ok.extractable is True
    assert res_ok.is_scanned_or_empty is False
    assert res_ok.page_count == 1
    assert "Cauchy problem" in res_ok.text

    # 2. Scanned/empty PDF (<50 chars/page) -> flagged is_scanned_or_empty=True
    scanned_pdf = tmp_path / "scan.pdf"
    doc2 = pymupdf.open()
    p1 = doc2.new_page()
    p1.insert_text((50, 72), "1")  # tiny page number only
    doc2.new_page()
    doc2.save(str(scanned_pdf))
    doc2.close()

    res_scan = extract_text(scanned_pdf)
    assert res_scan.extractable is False
    assert res_scan.is_scanned_or_empty is True
    assert res_scan.page_count == 2
    assert res_scan.skip_reason is not None


def test_extract_docx_pptx_ipynb_code_and_non_extractable_binaries(tmp_path: Path) -> None:
    # DOCX with heading + table
    docx_path = tmp_path / "lab.docx"
    d = docx.Document()
    d.add_heading("Лабораторная работа 1", level=1)
    d.add_paragraph("Реализовать метод Рунге-Кутты 4-го порядка.")
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Критерий"
    table.cell(0, 1).text = "Баллы"
    table.cell(1, 0).text = "Точность"
    table.cell(1, 1).text = "10"
    d.save(str(docx_path))

    res_docx = extract_text(docx_path)
    assert res_docx.extractable is True
    assert "# Лабораторная работа 1" in res_docx.text
    assert "| Критерий | Баллы |" in res_docx.text

    # PPTX with slide + speaker notes
    pptx_path = tmp_path / "slides.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Матрицы и собственные числа"
    slide.placeholders[1].text = "Теорема Гамильтона-Кэли"
    slide.notes_slide.notes_text_frame.text = "Спросить на экзамене!"
    prs.save(str(pptx_path))

    res_pptx = extract_text(pptx_path)
    assert res_pptx.extractable is True
    assert "Матрицы и собственные числа" in res_pptx.text
    assert "Спросить на экзамене!" in res_pptx.text

    # IPYNB stripping base64 images cleanly
    nb_path = tmp_path / "practice.ipynb"
    nb_path.write_text(
        json.dumps(
            {
                "metadata": {"language_info": {"name": "python"}},
                "cells": [
                    {
                        "cell_type": "markdown",
                        "source": [
                            "# График\n",
                            "![img](data:image/png;base64,AAAAABBBBBCCCCC1234567890==)\n",
                        ],
                    },
                    {
                        "cell_type": "code",
                        "source": ["import math\n", "print(math.pi)\n"],
                        "outputs": [
                            {"output_type": "display_data", "data": {"image/png": "HUGEBASE64"}}
                        ],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    res_nb = extract_text(nb_path)
    assert res_nb.extractable is True
    assert "```python" in res_nb.text
    assert "import math" in res_nb.text
    assert "AAAAABBBBBCCCCC" not in res_nb.text
    assert "HUGEBASE64" not in res_nb.text

    # CP1251 Russian code file
    cpp_path = tmp_path / "solver.cpp"
    cpp_path.write_bytes("// Решение ОДУ\nint main() { return 0; }\n".encode("cp1251"))
    res_cpp = extract_text(cpp_path)
    assert res_cpp.extractable is True
    assert "Решение ОДУ" in res_cpp.text

    # Non-extractable binary/legacy/archive/media formats never crash
    for fname in ("old.doc", "old.ppt", "arch.zip", "arch.rar", "photo.png", "video.mp4"):
        p = tmp_path / fname
        p.write_bytes(b"\x00\x01\x02binary")
        res = extract_text(p)
        assert res.extractable is False
        assert res.skip_reason is not None

    # Corrupt PDF never crashes
    corrupt_pdf = tmp_path / "broken.pdf"
    corrupt_pdf.write_bytes(b"not a real pdf")
    res_corrupt = extract_text(corrupt_pdf)
    assert res_corrupt.extractable is False
    assert res_corrupt.skip_reason is not None

    # HTML -> Markdown helper
    md = html_to_markdown("<h2>Заголовок</h2><p>Текст с <a href='https://tsu.ru'>ссылкой</a></p>")
    assert "## Заголовок" in md
    assert "[ссылкой](https://tsu.ru)" in md


def test_pack_bundles_splits_at_file_boundaries_without_truncation(
    isolated_workspace: Path,
) -> None:
    course_dir = isolated_workspace / "courses" / "Диффуры"
    raw_dir = course_dir / "raw"
    raw_dir.mkdir(parents=True)

    f1 = raw_dir / "10_lec1.txt"
    f2 = raw_dir / "11_lec2.py"
    f3 = raw_dir / "12_lec3.txt"
    f_bin = raw_dir / "13_archive.zip"

    body1 = "Лекция 1: " + ("текст диффуров " * 40)
    body2 = "def euler(f, y0, h):\n    return y0 + h * f(y0)\n" + ("# коммент\n" * 30)
    body3 = "Лекция 3: " + ("устойчивость по Ляпунову " * 40)
    f1.write_text(body1, encoding="utf-8")
    f2.write_text(body2, encoding="utf-8")
    f3.write_text(body3, encoding="utf-8")
    f_bin.write_bytes(b"PK\x03\x04")

    manifest = CourseManifest(
        generated_at_iso="2026-12-30T10:00:00+07:00",
        course_id=6634,
        course_name="Дифференциальные и разностные уравнения",
        course_dir_name="Диффуры",
        total_files=4,
        extractable_files=3,
        scanned_or_non_extractable_files=1,
        files=[
            ManifestFileEntry(
                id="6634:10:lec1.txt",
                module_id=10,
                module_type="resource",
                section="Лекции",
                filename="lec1.txt",
                raw_rel_path="raw/10_lec1.txt",
                extension=".txt",
                size_bytes=len(body1.encode()),
                extractable=True,
                char_count=len(body1),
            ),
            ManifestFileEntry(
                id="6634:11:lec2.py",
                module_id=11,
                module_type="resource",
                section="Код",
                filename="lec2.py",
                raw_rel_path="raw/11_lec2.py",
                extension=".py",
                size_bytes=len(body2.encode()),
                extractable=True,
                char_count=len(body2),
            ),
            ManifestFileEntry(
                id="6634:12:lec3.txt",
                module_id=12,
                module_type="resource",
                section="Лекции",
                filename="lec3.txt",
                raw_rel_path="raw/12_lec3.txt",
                extension=".txt",
                size_bytes=len(body3.encode()),
                extractable=True,
                char_count=len(body3),
            ),
            ManifestFileEntry(
                id="6634:13:archive.zip",
                module_id=13,
                module_type="resource",
                section="Архив",
                filename="archive.zip",
                raw_rel_path="raw/13_archive.zip",
                extension=".zip",
                size_bytes=4,
                extractable=False,
                skip_reason="Archive format (.zip)",
            ),
        ],
    )
    write_manifest(manifest, course_dir / "manifest.json")

    plan = BundlePlan(
        bundles=[
            BundleItemPlan(
                name="diff_reference",
                title="Справочный по диффурам",
                files=[
                    "6634:10:lec1.txt",
                    "6634:11:lec2.py",
                    "6634:12:lec3.txt",
                    "6634:13:archive.zip",
                ],
            )
        ]
    )

    # Small max_bundle_chars forces multi-part split strictly on file boundaries
    reports = pack_bundles(course_dir=course_dir, plan=plan, max_bundle_chars=1500)
    assert len(reports) == 1
    rep = reports[0]
    assert len(rep.output_files) >= 2
    assert rep.output_files[0].name == "diff_reference_part1.md"
    assert rep.output_files[1].name == "diff_reference_part2.md"
    assert len(rep.skipped_sources) == 1
    assert rep.skipped_sources[0][0] == "archive.zip"

    combined = "\n".join(p.read_text(encoding="utf-8") for p in rep.output_files)
    # Zero text truncation + clear source headers + code fenced properly
    assert body1.strip() in combined
    assert body2.strip() in combined
    assert body3.strip() in combined
    assert "## Источник: lec1.txt" in combined
    assert "```python" in combined

    # Test CLI `studyhub bundle` offline execution
    plan_file = isolated_workspace / "plan.json"
    plan_file.write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "bundle",
            "--course",
            "Диффуры",
            "--plan",
            str(plan_file),
            "--config",
            str(isolated_workspace / "config.yaml"),
            "--env",
            str(isolated_workspace / ".env"),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "Bundle OK" in res.output
    assert "archive.zip" in res.output
