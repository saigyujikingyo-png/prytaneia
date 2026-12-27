"""Synthetic employee-supplied forms generated in memory, without Office or network access."""

from io import BytesIO
import zipfile
from xml.sax.saxutils import escape

from office_form_parts import REL, REL_XML, TYPES, SHEET, WORD

EXAMPLE = dict(
    customer="示例甲",
    date="2030-01-06",
    quantity="800",
    unit_price="38.50",
    amount="30800.00",
)
INITIAL = dict(
    customer="示例乙",
    date="2029-12-01",
    quantity="500",
    unit_price="38.50",
    amount="19250.00",
)
NAMES = dict(
    customer="客户", date="日期", quantity="数量", unit_price="单价", amount="金额"
)
ONE = {
    "sheet": "采购意向",
    "cells": {
        "customer": "B4",
        "date": "F4",
        "quantity": "D8",
        "unit_price": "E8",
        "amount": "F8",
    },
}
TWO = {
    "sheet": "采购意向",
    "cells": dict(ONE["cells"], quantity="E8", unit_price="F8", amount="G8"),
}


def package(parts):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for name, content in parts.items():
            if type(content) is str:
                content = (
                    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>' + content
                ).encode()
            out.writestr(
                zipfile.ZipInfo(name, (2026, 12, 1, 0, 0, 0)),
                content,
                compress_type=zipfile.ZIP_DEFLATED,
            )
    return buf.getvalue()


def types(parts):
    root = (
        '<Types xmlns="'
        + TYPES
        + '"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
    )
    for path, tag in parts.items():
        root += f'<Override PartName="/{path}" ContentType="application/vnd.openxmlformats-officedocument.{tag}+xml"/>'
    return root + "</Types>"


def links(pairs):
    return (
        '<Relationships xmlns="'
        + REL_XML
        + '">'
        + "".join(
            f'<Relationship Id="rId{i}" Type="{REL}/{kind}" Target="{path}"/>'
            for i, (kind, path) in enumerate(pairs, 1)
        )
        + "</Relationships>"
    )


def book(*, v2=False, hidden="合成内部核对", customer="示例乙", quantity="500"):
    a, b, c = ("E", "F", "G") if v2 else ("D", "E", "F")

    def txt(at, val, s=0):
        return f'<c r="{at}" s="{s}" t="inlineStr"><is><t>{escape(val)}</t></is></c>'

    width = "G" if v2 else "F"
    content = (
        f'<worksheet xmlns="{SHEET}"><sheetViews><sheetView workbookViewId="0" showGridLines="0"/></sheetViews>'
        '<sheetFormatPr defaultRowHeight="23"/><cols><col min="1" max="7" width="15.5" customWidth="1"/></cols><sheetData>'
        f'<row r="1" ht="37" customHeight="1">{txt("A1", "采购意向 · 演练样表", 1)}</row>'
        f'<row r="4">{txt("A4", "客户", 1)}{txt("B4", customer)}{txt("E4", "日期", 1)}{txt("F4", "2029-12-01")}</row>'
        f'<row r="7">{txt("A7", "品名", 1)}{txt("C7", "单位", 1)}{txt(a + "7", "数量", 1)}{txt(b + "7", "单价", 1)}{txt(c + "7", "金额", 1)}</row>'
        f'<row r="8">{txt("A8", "示例样品")}{txt("C8", "kg")}<c r="{a}8"><v>{quantity}</v></c><c r="{b}8" s="2"><v>38.50</v></c>'
        f'<c r="{c}8" s="2"><f>ROUND({a}8*{b}8,2)</f><v>19250.00</v></c></row>'
        f'<row r="12">{txt("B12", "固定说明")}</row></sheetData>'
        '<mergeCells count="2"><mergeCell ref="A1:F1"/><mergeCell ref="B12:F12"/></mergeCells>'
        '<pageMargins left="0.25" right="0.25" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>'
        '<pageSetup paperSize="9" orientation="landscape" fitToWidth="1"/></worksheet>'
    )
    return package(
        {
            "[Content_Types].xml": types(
                {
                    "xl/workbook.xml": "spreadsheetml.sheet.main",
                    "xl/worksheets/sheet1.xml": "spreadsheetml.worksheet",
                    "xl/worksheets/sheet2.xml": "spreadsheetml.worksheet",
                    "xl/styles.xml": "spreadsheetml.styles",
                }
            ),
            "_rels/.rels": links([("officeDocument", "xl/workbook.xml")]),
            "xl/workbook.xml": f'''<workbook xmlns="{SHEET}" xmlns:r="{REL}"><sheets><sheet name="采购意向" sheetId="1" r:id="rId1"/><sheet name="内部样例" sheetId="2" state="hidden" r:id="rId2"/></sheets><definedNames><definedName name="_xlnm.Print_Area" localSheetId="0">'采购意向'!$A$1:'PLACE'$16</definedName></definedNames><calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>'''.replace(
                "'PLACE'", "$" + width
            ),
            "xl/_rels/workbook.xml.rels": links(
                [
                    ("worksheet", "worksheets/sheet1.xml"),
                    ("worksheet", "worksheets/sheet2.xml"),
                    ("styles", "styles.xml"),
                ]
            ),
            "xl/styles.xml": f'''<styleSheet xmlns="{SHEET}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><color rgb="FF21486B"/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FFE8F1F8"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="3"><xf xfId="0" numFmtId="0" fontId="0" fillId="0" borderId="0"/><xf xfId="0" numFmtId="0" fontId="1" fillId="2" borderId="0" applyFill="1"/><xf xfId="0" numFmtId="4" fontId="0" fillId="0" borderId="0" applyNumberFormat="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>''',
            "xl/worksheets/sheet1.xml": content,
            "xl/worksheets/sheet2.xml": f'<worksheet xmlns="{SHEET}"><sheetData><row r="1">{txt("A1", hidden)}</row></sheetData></worksheet>',
        }
    )


def letter():
    def tag(key):
        first, second = INITIAL[key][:1], INITIAL[key][1:]
        return (
            f'<w:r><w:t>{NAMES[key]}　</w:t></w:r><w:sdt><w:sdtPr><w:tag w:val="hestia.{key}"/><w:text/></w:sdtPr>'
            f"<w:sdtContent><w:r><w:rPr><w:b/></w:rPr><w:t>{first}</w:t></w:r>"
            f"<w:r><w:rPr><w:b/></w:rPr><w:t>{second}</w:t></w:r></w:sdtContent></w:sdt>"
        )

    body = "".join(
        "<w:p>" + tag(k) + "</w:p>" for k in ("customer", "quantity", "unit_price")
    )
    return package(
        {
            "[Content_Types].xml": types(
                {
                    "word/document.xml": "wordprocessingml.document.main",
                    "word/header1.xml": "wordprocessingml.header",
                }
            ),
            "_rels/.rels": links([("officeDocument", "word/document.xml")]),
            "word/_rels/document.xml.rels": links([("header", "header1.xml")]),
            "word/header1.xml": f'<w:hdr xmlns:w="{WORD}"><w:p>{tag("date")}</w:p></w:hdr>',
            "word/document.xml": f'''<w:document xmlns:w="{WORD}" xmlns:r="{REL}"><w:body>
<w:p><w:r><w:t>合成来函 · 个人草稿</w:t></w:r></w:p>{body}
<w:tbl><w:tblPr><w:tblW w:w="5000" w:type="pct"/></w:tblPr><w:tblGrid><w:gridCol w:w="8000"/></w:tblGrid><w:tr><w:tc><w:p>{tag("amount")}</w:p></w:tc></w:tr></w:tbl>
<w:p><w:r><w:t>固定说明</w:t></w:r></w:p><w:sectPr><w:headerReference w:type="default" r:id="rId1"/><w:pgSz w:w="11906" w:h="16838"/></w:sectPr></w:body></w:document>''',
        }
    )


def slides():
    ns = (
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="'
        + REL
        + '"'
    )
    return package(
        {
            "[Content_Types].xml": types(
                {
                    "ppt/presentation.xml": "presentationml.presentation.main",
                    "ppt/slides/slide1.xml": "presentationml.slide",
                }
            ),
            "_rels/.rels": links([("officeDocument", "ppt/presentation.xml")]),
            "ppt/_rels/presentation.xml.rels": links([("slide", "slides/slide1.xml")]),
            "ppt/presentation.xml": f'<p:presentation {ns}><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
            '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
            "ppt/slides/slide1.xml": f"<p:sld {ns}><p:cSld><p:spTree>"
            '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
            '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
            '<p:spPr><a:xfrm><a:off x="914400" y="914400"/><a:ext cx="6900000" cy="1100000"/></a:xfrm>'
            '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr><p:txBody><a:bodyPr/><a:lstStyle/>'
            '<a:p><a:r><a:rPr lang="zh-CN" sz="2000"/><a:t>Hestia 800 kg</a:t></a:r></a:p></p:txBody>'
            "</p:sp></p:spTree></p:cSld></p:sld>",
        }
    )
