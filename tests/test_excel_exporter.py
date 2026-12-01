from xml.etree import ElementTree as ET

from modules.constants import PipeType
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
            strong_branch_resistance=2,
            weak_branch_resistance=2,
            t_fork_resistance=2,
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
    assert "N12" not in cells
    assert "O12" not in cells
    assert "P12" not in cells
    assert cells["N13"].find(f"{{{_MAIN_NS}}}v").text == "2"
    assert cells["O13"].find(f"{{{_MAIN_NS}}}v").text == "2"
    assert cells["P13"].find(f"{{{_MAIN_NS}}}v").text == "2"
    assert cells["AJ13"].find(f"{{{_MAIN_NS}}}v").text == "50"
    assert cells["K13"].find(f"{{{_MAIN_NS}}}is") is None
    assert worksheet.find(f"{{{_MAIN_NS}}}dimension").get("ref") == "B8:AJ13"


def test_t_junction_resistances_use_pipe_loads_and_point_designation() -> None:
    tee_points = [
        ("T02-001", ("g02-001", "g02-002", "a02-003")),
        ("T02-004", ("g02-004", "v02-005", "a02-006")),
        ("T03-001", ("g03-001", "v03-002", "g03-003")),
        ("T04-001", ("g04-001", "g04-002", "a04-003")),
    ]
    pipe_types = {
        "g02-001": PipeType.MAIN.translated,
        "g02-002": PipeType.FORK.translated,
        "a02-003": PipeType.CONN.translated,
        "g02-004": PipeType.MAIN.translated,
        "v02-005": PipeType.FORK.translated,
        "a02-006": PipeType.CONN.translated,
        "g03-001": PipeType.MAIN.translated,
        "v03-002": PipeType.FORK.translated,
        "g03-003": PipeType.MAIN.translated,
        "g04-001": PipeType.MAIN.translated,
        "g04-002": PipeType.FORK.translated,
        "a04-003": PipeType.CONN.translated,
    }
    pipe_heating_loads = {
        "g02-001": 100.0,
        "g02-002": 60.0,
        "a02-003": 30.0,
        "g02-004": 70.0,
        "v02-005": 50.0,
        "a02-006": 80.0,
        "g04-001": 50.0,
        "g04-002": 20.0,
        "a04-003": None,
    }

    resistances = ExcelExporter._classify_t_junctions(
        tee_points, pipe_types, pipe_heating_loads
    )

    assert resistances == {
        "g02-001": (0, 2, 0),
        "g02-004": (2, 0, 0),
        "g03-001": (0, 0, 2),
    }

    updated_pipes = ExcelExporter._classify_and_apply_t_junction_resistances(
        [
            _HandoverRow(
                "2",
                designation,
                1.0,
                None,
                None,
                0,
                connected_buildings=(f"H{designation[1:]}",),
                pipe_type=pipe_types[designation],
            )
            for designation in pipe_types
        ],
        tee_points,
        {
            f"H{designation[1:]}": pipe_heating_loads.get(designation)
            for designation in pipe_types
        },
    )

    assert {
        pipe.designation: (
            pipe.strong_branch_resistance,
            pipe.weak_branch_resistance,
            pipe.t_fork_resistance,
        )
        for pipe in updated_pipes
        if (
            pipe.strong_branch_resistance
            or pipe.weak_branch_resistance
            or pipe.t_fork_resistance
        )
    } == resistances
