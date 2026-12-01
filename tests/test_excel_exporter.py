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

    assert formula == "AbnehmerBereich(C9)"


def test_selection_formula_wraps_disjoint_ranges() -> None:
    formula = ExcelExporter._selection_formula(
        ("H02-001", "H02-002", "H02-003", "H02-004"),
        {
            "H02-001": {9},
            "H02-002": {10},
            "H02-099": {11},
            "H02-003": {12},
            "H02-004": {13},
        },
    )

    assert formula == "AbnehmerBereich((C9:C10, C12:C13))"


def test_handover_worksheet_writes_selection_as_formula() -> None:
    handover_rows = (
        _HandoverRow("2", "a02-01", 1.0, "H02-001", None, 0, ("H02-001",)),
        _HandoverRow("2", "a02-02", 1.0, "H02-002", None, 0, ("H02-002",)),
        None,
        _HandoverRow("2", "a02-03", 1.0, "H02-003", None, 0, ("H02-003",)),
        _HandoverRow(
            "2",
            "a02-04",
            1.0,
            None,
            None,
            0,
            ("H02-001", "H02-002", "H02-003"),
        ),
    )
    style_ids = _StyleIds(0, 0, 0, 0, 0, 0, 0, 0)
    worksheet = ET.fromstring(
        ExcelExporter._handover_worksheet_xml(handover_rows, style_ids)
    )

    selection_cell = next(
        cell
        for cell in worksheet.findall(f".//{{{_MAIN_NS}}}c")
        if cell.get("r") == "K13"
    )
    formula = selection_cell.find(f"{{{_MAIN_NS}}}f")

    assert formula is not None
    assert formula.text == "AbnehmerBereich(C9:C12)"
    assert selection_cell.find(f"{{{_MAIN_NS}}}is") is None
