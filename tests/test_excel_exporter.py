from xml.etree import ElementTree as ET

from modules.excel_exporter import (
    _MAIN_NS,
    ExcelExporter,
    _HandoverRow,
    _StyleIds,
)


def test_selection_formula_groups_contiguous_consumer_rows() -> None:
    formula = ExcelExporter._selection_formula(
        ("H02-001", "H02-002"),
        {"H02-001": {9}, "H02-002": {10}},
    )

    assert formula == "AbnehmerBereich(C9:C10)"


def test_selection_formula_uses_single_cell_reference() -> None:
    formula = ExcelExporter._selection_formula(
        ("H02-001",),
        {"H02-001": {9}},
    )
    sum_formula = ExcelExporter._sum_formula(
        ("H02-001",),
        {"H02-001": {9}},
        "G",
    )

    assert formula == "AbnehmerBereich(C9)"
    assert sum_formula == "SUM(G9)"


def test_selection_formula_wraps_disjoint_ranges() -> None:
    connected_buildings = ("H02-001", "H02-002", "H02-003", "H02-004")
    consumer_rows = {
        "H02-001": {9},
        "H02-002": {10},
        "H02-099": {11},
        "H02-003": {12},
        "H02-004": {13},
    }
    formula = ExcelExporter._selection_formula(connected_buildings, consumer_rows)
    sum_formula = ExcelExporter._sum_formula(connected_buildings, consumer_rows, "I")

    assert formula == "AbnehmerBereich((C9:C10, C12:C13))"
    assert sum_formula == "SUM(I9:I10, I12:I13)"


def test_handover_worksheet_writes_selection_as_formula() -> None:
    handover_rows = (
        _HandoverRow("2", "a02-01", 1.0, "H02-001", None, 0, ("H02-001",)),
        _HandoverRow("2", "a02-02", 1.0, "H02-002", None, 0, ("H02-002",)),
        None,
        _HandoverRow("2", "a02-03", 1.0, "H02-003", None, 2, ("H02-003",)),
        _HandoverRow(
            "2",
            "a02-04",
            1.0,
            None,
            None,
            0,
            ("H02-001", "H02-002", "H02-003"),
            original_diameter=50,
        ),
    )
    style_ids = _StyleIds(0, 0, 0, 0, 0, 0, 0, 0)
    worksheet = ET.fromstring(
        ExcelExporter._handover_worksheet_xml(handover_rows, style_ids)
    )

    cells = {cell.get("r"): cell for cell in worksheet.findall(f".//{{{_MAIN_NS}}}c")}

    assert cells["K13"].find(f"{{{_MAIN_NS}}}f").text == "AbnehmerBereich(C9:C12)"
    assert cells["F13"].find(f"{{{_MAIN_NS}}}f").text == ("SUM(E9:E12)")
    assert cells["H13"].find(f"{{{_MAIN_NS}}}f").text == ("SUM(G9:G12)")
    assert cells["J13"].find(f"{{{_MAIN_NS}}}f").text == ("SUM(I9:I12)")
    assert "M13" not in cells
    assert cells["M12"].find(f"{{{_MAIN_NS}}}v").text == "2"
    assert cells["AJ13"].find(f"{{{_MAIN_NS}}}v").text == "50"
    assert cells["K13"].find(f"{{{_MAIN_NS}}}is") is None
    assert worksheet.find(f"{{{_MAIN_NS}}}dimension").get("ref") == "B8:AJ13"
