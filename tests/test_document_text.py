"""Synthetic documents, never user mail or a network resource."""

import io
import zipfile

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from src.mail.document_text import MAX_BYTES, MAX_TEXT, extract


def package(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in entries.items():
            archive.writestr(path, data)
    return buffer.getvalue()


def pdf(pages=1, *, blank=False, encrypted=False):
    writer = PdfWriter()
    for number in range(1, pages + 1):
        page = writer.add_blank_page(350, 350)
        if not blank:
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({
                    NameObject("/F1"): DictionaryObject({
                        NameObject("/Type"): NameObject("/Font"),
                        NameObject("/Subtype"): NameObject("/Type1"),
                        NameObject("/BaseFont"): NameObject("/Helvetica"),
                    }),
                }),
            })
            content = DecodedStreamObject()
            content.set_data(f"BT /F1 14 Tf 50 50 Td (ORDER-{number:03d}) Tj ET".encode())
            page.replace_contents(content)
    if encrypted:
        writer.encrypt("test")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "cp1251"])
def test_text_encoding_and_exact_limit(encoding):
    sample = "Срок отгрузки 5 мая " + "А" * MAX_TEXT
    assert extract("1.TXT", sample[:MAX_TEXT].encode(encoding)) == (sample[:MAX_TEXT], False)
    assert extract("2.txt", sample.encode(encoding)) == (sample[:MAX_TEXT], True)


@pytest.mark.parametrize("extension, delimiter", [("csv", ","), ("CSV", ";"), ("tsv", "\t")])
def test_delimited_preserves_identifiers_quotes_and_values(extension, delimiter):
    data = f'Заказ{delimiter}Цена\n"00123"{delimiter}"18,50"'.encode()
    assert extract("file." + extension, data) == ("Заказ\tЦена\n00123\t18,50", False)
    assert extract("file." + extension, (b"a" + delimiter.encode()) * 1000)[1]
    assert extract("file." + extension, b"x\n" * 2100)[1]


def test_xlsx_shared_strings_and_sparse_columns_only_saved_formula_values():
    data = package({
        "xl/sharedStrings.xml": '<sst xmlns="urn:sheet"><si><r><t>ORDER-</t></r><r><t>001</t></r></si></sst>',
        "xl/worksheets/sheet2.xml": '<worksheet><sheetData><row><c r="A3"><v>200</v></c></row></sheetData></worksheet>',
        "xl/worksheets/sheet1.xml": (
            '<worksheet xmlns="urn:sheet"><sheetData><row><c r="A1" t="inlineStr"><is><t>Артикул</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>Цена</t></is></c></row>'
            '<row><c r="A2" t="s"><v>0</v></c><c r="C2"><f>DO_NOT_RUN()</f><v>18.50</v></c></row>'
            '<row><c r="C3"><f>NOT_CACHED()</f></c></row></sheetData></worksheet>'
        ),
    })
    text, partial = extract("order.xlsx", data)
    assert text == "Лист 1\nАртикул\t\tЦена\nORDER-001\t\t18.50\nЛист 2\n200"
    assert partial


def test_real_sheet_rows_and_pdf_pages_survive_empty_rows():
    from src.api.document_sources import resolve

    xlsx = package({"xl/worksheets/sheet1.xml": (
        '<worksheet><sheetData><row r="7" hidden="1"><c r="A7"><v>123</v></c></row>'
        '<row r="9"><c r="C9"><v>309</v></c></row></sheetData></worksheet>'
    )})
    for filename, data, line, expected in (("x.xlsx", xlsx, 2, {"sheet": 1, "row": 9}),
                                           ("x.pdf", pdf(2), 4, {"page": 2})):
        locations = []
        text, partial = extract(filename, data, locations=locations)
        doc = dict(id=4, part_id=1, source_ref="b"*64, filename=filename, partial=partial,
                   text=text, locations=locations)
        _, files, citations = resolve(f"Fact [#4:1:{line}]", [doc], [4], set())
        assert citations[0]["location"] == {"line": line, **expected}
        assert files[0]["location"] == citations[0]["location"]


def test_xlsx_uses_internal_workbook_order_omitting_unreferenced_or_hidden_values():
    hidden = '<worksheet><sheetData><row><c><v>SECRET</v></c></row></sheetData></worksheet>'
    data = package({
        "xl/workbook.xml": (
            '<workbook xmlns:r="urn:rel"><sheets><sheet name="Заказ" r:id="a"/>'
            '<sheet name="Скрытый" state="veryHidden" r:id="b"/><sheet name="Ссылка" r:id="c"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships><Relationship Id="a" Target="/xl/worksheets/sheet2.xml"/>'
            '<Relationship Id="b" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="c" TargetMode="External" Target="worksheets/sheet3.xml"/></Relationships>'
        ),
        "xl/worksheets/sheet1.xml": hidden,
        "xl/worksheets/sheet3.xml": hidden,
        "xl/worksheets/sheet4.xml": hidden,
        "xl/worksheets/sheet2.xml": (
            '<worksheet><cols><col hidden="1" min="2" max="2"/></cols><sheetData>'
            '<row hidden="1"><c><v>SECRET</v></c></row>'
            '<row><c><v>00123</v></c><c><v>SECRET</v></c><c><v>18.50</v></c></row>'
            '</sheetData></worksheet>'
        ),
    })
    assert extract("sheet.xlsx", data) == ("Лист 1 · Заказ\n00123\t\t18.50", True)


def test_docx_preserves_split_runs_and_drops_deleted_text_and_formulas():
    data = package({"word/document.xml": (
        '<w:document xmlns:w="urn:word"><w:body>'
        '<w:p><w:r><w:t>ORDER-</w:t></w:r><w:r><w:t>001</w:t><w:br/><w:t>Отгрузка</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>5 мая</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        '<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>HIDDEN</w:t></w:r>'
        '<w:del><w:r><w:delText>HIDDEN</w:delText></w:r></w:del><w:r>'
        '<w:instrText>DO_NOT_RUN</w:instrText></w:r></w:p></w:body></w:document>')})
    assert extract("order.docx", data) == ("ORDER-001\nОтгрузка\n5 мая", False)


def test_odt_includes_only_body_paragraphs_and_line_breaks():
    data = package({"content.xml": (
        '<document xmlns="urn:odf"><meta><p>hidden</p></meta><body><text><h>Заказ</h>'
        '<p>ORDER-<span>001</span><line-break/>5 мая<annotation><p>hidden</p></annotation></p>'
        '</text></body></document>')})
    assert extract("order.odt", data) == ("Заказ\nORDER-001\n5 мая", False)


def test_ods_bounds_repeated_rows_and_cells_and_ignores_formula_expressions():
    data = package({"content.xml": (
        '<document xmlns="urn:odf"><body><spreadsheet><table><table-row>'
        '<table-cell><p>ORDER-001</p></table-cell><table-cell number-columns-repeated="2"/>'
        '<table-cell value="18.50" formula="DO_NOT_RUN()"/></table-row>'
        '<table-row number-rows-repeated="999999999"><table-cell><p>ok</p></table-cell></table-row>'
        '</table></spreadsheet></body></document>')})
    text, partial = extract("order.ods", data)
    assert text.splitlines()[1] == "ORDER-001\t\t\t18.50"
    assert len(text.splitlines()) == 2001 and partial and "DO_NOT_RUN" not in text


def test_pdf_page_limit_and_no_ocr():
    assert extract("one.pdf", pdf()) == ("Страница 1\nORDER-001", False)
    text, partial = extract("many.pdf", pdf(pages=41))
    assert "ORDER-040" in text and "ORDER-041" not in text and partial
    with pytest.raises(ValueError, match="текстовый слой"):
        extract("blank.pdf", pdf(blank=True))
    with pytest.raises(ValueError, match="паролем"):
        extract("encrypted.pdf", pdf(encrypted=True))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_xml_rejects_doctype_even_with_other_encodings(encoding):
    content = '<!DOCTYPE document [<!ENTITY x "hidden">]><document><body><p>&x;</p></body></document>'
    with pytest.raises(ValueError, match="объявления"):
        extract("doc.docx", package({"word/document.xml": content.encode(encoding)}))


@pytest.mark.parametrize("name,data", [
    ("text.txt", b" " * 32),
    ("unknown.exe", b"sample"),
    ("binary.csv", b"a\x00b"),
    ("bad.xlsx", b"not a zip"),
    ("bad.pdf", b"not a PDF"),
    ("bad.docx", package({"word/document.xml": "<p>" * 80 + "SECRET" + "</p>" * 80})),
    ("bad.odt", package({"content.xml": '<bad>', "../hidden": b"data"})),
    ("bad.docx", package({"word/document.xml": "<document><body><p>SECRET" + " " * (7 * 1024 * 1024) + "</p></body></document>"})),
])
def test_bad_files_raise_safe_errors(name, data):
    with pytest.raises(ValueError) as err:
        extract(name, data)
    assert name not in str(err.value) and "SECRET" not in str(err.value)


def test_oversize_file_rejected_before_decode():
    with pytest.raises(ValueError, match="8 МиБ"):
        extract("oversize.txt", b"x" * (MAX_BYTES + 1))
