from xml.etree import ElementTree as ET

from modules.constants import FittingType, PipeType
from modules.excel_exporter import (
    _MAIN_NS,
    ExcelExporter,
    _HandoverRow,
    _StyleIds,
    _SummaryData,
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


def test_t_junction_classification_collects_missing_attribute_fittings() -> None:
    tee_points = [
        ("T02-001", ("g02-001", "g02-002")),
        ("T02-002", ("g02-001", "g02-002", "x99-999")),
        ("T02-003", ("g02-001", "g02-002", "a02-003")),
    ]
    pipe_types = {
        "g02-001": PipeType.MAIN.translated,
        "g02-002": PipeType.FORK.translated,
        "a02-003": PipeType.CONN.translated,
    }
    pipe_heating_loads = {
        "g02-001": 50.0,
        "g02-002": 20.0,
        "a02-003": None,
    }

    resistances, issues = ExcelExporter._classify_t_junctions_with_issues(
        tee_points, pipe_types, pipe_heating_loads
    )

    assert resistances == {}
    assert len(issues) == 3
    assert issues[0][0] == "T02-001"
    assert "found 2" in issues[0][1]
    assert issues[1][0] == "T02-002"
    assert "x99-999" in issues[1][1]
    assert issues[2][0] == "T02-003"
    assert "Heating load is missing" in issues[2][1]


def test_summary_worksheet_lists_missing_attribute_fittings() -> None:
    summary_data = _SummaryData(
        pipe_runs=(("DN 50", 12.5),),
        fitting_counts=(("T-Piece", 1),),
        detailed_fittings=(("T-Piece / DN 50", 1),),
        missing_attribute_fittings=(
            ("T02-001", "Expected 3 connected pipes, found 2."),
            ("T02-003", "Heating load is missing from one or more connected pipes."),
        ),
    )
    style_ids = _StyleIds(0, 0, 0, 0, 0, 0, 0, 0)
    worksheet = ET.fromstring(
        ExcelExporter._summary_worksheet_xml(summary_data, style_ids)
    )

    cells = {cell.get("r"): cell for cell in worksheet.findall(f".//{{{_MAIN_NS}}}c")}
    assert worksheet.find(f"{{{_MAIN_NS}}}dimension").get("ref") == "B3:L7"
    assert cells["K3"].find(f".//{{{_MAIN_NS}}}t").text == "Missing attributes"
    assert cells["L3"].find(f".//{{{_MAIN_NS}}}t").text == "Reason"
    assert cells["K4"].find(f".//{{{_MAIN_NS}}}t").text == "T02-001"
    assert (
        cells["L4"].find(f".//{{{_MAIN_NS}}}t").text
        == "Expected 3 connected pipes, found 2."
    )
    assert cells["K5"].find(f".//{{{_MAIN_NS}}}t").text == "T02-003"
    assert cells["K7"].find(f".//{{{_MAIN_NS}}}t").text == "Total"
    assert cells["L7"].find(f"{{{_MAIN_NS}}}v").text == "2"


def test_missing_fitting_attributes_checks_non_t_piece_fittings() -> None:
    assert ExcelExporter._missing_fitting_attributes(
        fitting_type="",
        designation="X01",
        connected=None,
        dim_1=None,
        dim_2=None,
        angle=None,
        load_heat=None,
    ) == ["type"]
    assert ExcelExporter._missing_fitting_attributes(
        fitting_type=FittingType.BEND.translated,
        designation="B01",
        connected=" / ",
        dim_1=None,
        dim_2=None,
        angle=None,
        load_heat=None,
    ) == ["connected pipes", "diameter 1", "bend angle"]
    assert ExcelExporter._missing_fitting_attributes(
        fitting_type=FittingType.HOUSE_CONN.translated,
        designation=" ",
        connected=None,
        dim_1=32,
        dim_2=None,
        angle=None,
        load_heat=None,
    ) == ["designation", "heating load"]
    assert ExcelExporter._missing_fitting_attributes(
        fitting_type=FittingType.REDUCER.translated,
        designation="R01",
        connected="g01 / g02",
        dim_1=80,
        dim_2=None,
        angle=None,
        load_heat=None,
    ) == ["diameter 2"]
