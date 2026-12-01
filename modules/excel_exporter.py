"""Module: excel_exporter.py

This module contains the ExcelExporter class for exporting results.
"""

import copy
import posixpath
import re
import tempfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from xml.etree import ElementTree as ET

from qgis.core import (
    QgsCoordinateTransformContext,
    QgsFeature,
    QgsVariantUtils,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QCoreApplication

from .constants import (
    FittingType,
    Names,
    NewLineLayerFields,
    NewPointLayerFields,
    PipeType,
)
from .context import PluginContext
from .logs_and_errors import log_debug, lvl, raise_runtime_error

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DOCUMENT_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
_T_JUNCTION_PIPE_COUNT = 3
_T_JUNCTION_BRANCH_PIPE_COUNT = 1
_T_JUNCTION_MAIN_PIPE_COUNT = 2
_SINGLE_RESISTANCE_VALUE = 2


@dataclass(frozen=True)
class _HandoverRow:
    branch: str
    designation: str
    length: float
    consumer: str | None
    heat_load: float | None
    bend_count: int
    connected_buildings: tuple[str, ...] = ()
    original_diameter: int | None = None
    pipe_type: str = ""
    strong_branch_resistance: int = 0
    weak_branch_resistance: int = 0
    t_fork_resistance: int = 0


@dataclass(frozen=True)
class _SummaryData:
    pipe_runs: tuple[tuple[str, float], ...]
    fitting_counts: tuple[tuple[str, int], ...]
    detailed_fittings: tuple[tuple[str, int] | None, ...]
    questionable_points: tuple[str, int] | None = None
    handover_rows: tuple[_HandoverRow | None, ...] = ()


@dataclass(frozen=True)
class _StyleIds:
    bold: int
    header_left: int
    header_right: int
    length: int
    bold_length: int
    heat_load: int
    amount: int
    bold_amount: int


@dataclass(frozen=True)
class _TableSpec:
    label_column: str
    value_column: str
    values: tuple[tuple[str, float | int] | None, ...]
    total_label: str
    total_value: float | int
    bold_style: int
    value_style: int | None
    bold_value_style: int | None
    extra_item: tuple[str, int] | None = None


class ExcelExporter:
    """A class to handle exporting analysis results to Excel."""

    def export_results(
        self, fittings_layer: QgsVectorLayer, pipe_layer: QgsVectorLayer
    ) -> None:
        """Export the analysis results to an XLSX file.

        Args:
            fittings_layer: The layer containing the point features (fittings).
            pipe_layer: The layer containing the line features (pipe runs).
        """
        # --- Prepare output directory ---
        output_dir: Path = PluginContext.project_path().parent / Names.excel_dir
        output_dir.mkdir(parents=True, exist_ok=True)

        # --- Prepare plugin output file ---
        layer_name: str = fittings_layer.name().removesuffix(
            Names.new_fittings_layer_suffix
        )
        output_file_name: str = f"{Names.excel_file_output} - {layer_name}.xlsx"
        output_path: Path = output_dir / output_file_name

        summary_data: _SummaryData = self._create_summary_data(
            fittings_layer, pipe_layer
        )

        # --- Export point features (fittings) to plugin output file ---
        sheet_name: str = QCoreApplication.translate("XlsxExport", "Fittings")
        self._write_to_plugin_output_file(fittings_layer, output_path, sheet_name)

        # --- Export line features (pipe runs) to plugin output file ---
        sheet_name: str = QCoreApplication.translate("XlsxExport", "Pipe Runs")
        self._write_to_plugin_output_file(pipe_layer, output_path, sheet_name)

        self._write_summary_and_handover_sheets(output_path, summary_data)

    def _create_summary_data(
        self, fittings_layer: QgsVectorLayer, pipe_layer: QgsVectorLayer
    ) -> _SummaryData:
        """Aggregate the summary tables and handover rows from the exported layers."""
        fitting_indices = {
            field: self._field_index(fittings_layer, field.field_name)
            for field in (
                NewPointLayerFields.type,
                NewPointLayerFields.dim_1,
                NewPointLayerFields.dim_2,
                NewPointLayerFields.angle,
                NewPointLayerFields.designation,
                NewPointLayerFields.load_heat,
                NewPointLayerFields.connected,
            )
        }
        pipe_indices = {
            field: self._field_index(pipe_layer, field.field_name)
            for field in (
                NewLineLayerFields.dim,
                NewLineLayerFields.length,
                NewLineLayerFields.branch,
                NewLineLayerFields.designation,
                NewLineLayerFields.type,
                NewLineLayerFields.conn_buildings,
            )
        }

        tee_points = self._collect_t_junctions(fittings_layer, fitting_indices)
        fitting_counts: dict[tuple[str, str], int] = defaultdict(int)
        fitting_type_counts: dict[str, int] = defaultdict(int)
        house_connection_loads: dict[str, float | None] = {}
        bend_counts: dict[str, int] = defaultdict(int)
        handover_pipes: list[_HandoverRow] = []
        questionable_type: str = FittingType.QUESTIONABLE.translated
        questionable_count: int = 0
        bend_type: str = FittingType.BEND.translated
        house_connection_type: str = FittingType.HOUSE_CONN.translated
        for feature in fittings_layer.getFeatures():
            fitting_type_value = self._attribute_value(
                feature, fitting_indices[NewPointLayerFields.type]
            )
            fitting_type: str = str(fitting_type_value or "")

            if fitting_type == house_connection_type:
                designation_value = self._attribute_value(
                    feature, fitting_indices[NewPointLayerFields.designation]
                )
                if designation_value is not None:
                    load_value = self._attribute_value(
                        feature, fitting_indices[NewPointLayerFields.load_heat]
                    )
                    house_connection_loads[str(designation_value)] = (
                        float(load_value) if load_value is not None else None
                    )
            elif fitting_type == bend_type:
                connected_value = self._attribute_value(
                    feature, fitting_indices[NewPointLayerFields.connected]
                )
                if connected_value:
                    connected_designations = {
                        designation.strip()
                        for designation in str(connected_value).split(Names.separator)
                        if designation.strip()
                    }
                    for designation in connected_designations:
                        bend_counts[designation] += 1

            if fitting_type == questionable_type:
                questionable_count += 1
                continue

            fitting_type_counts[fitting_type] += 1

            dim_1 = self._attribute_value(
                feature, fitting_indices[NewPointLayerFields.dim_1]
            )
            dim_2 = self._attribute_value(
                feature, fitting_indices[NewPointLayerFields.dim_2]
            )
            angle = self._attribute_value(
                feature, fitting_indices[NewPointLayerFields.angle]
            )
            category: str = self._fitting_category(
                dim_1, dim_2, angle if fitting_type == bend_type else None
            )
            fitting_counts[(fitting_type, category)] += 1

        pipe_lengths: dict[int | None, float] = defaultdict(float)
        for feature in pipe_layer.getFeatures():
            diameter_value = self._attribute_value(
                feature, pipe_indices[NewLineLayerFields.dim]
            )
            diameter: int | None = (
                int(diameter_value) if diameter_value is not None else None
            )
            length_value = self._attribute_value(
                feature, pipe_indices[NewLineLayerFields.length]
            )
            branch_value = self._attribute_value(
                feature, pipe_indices[NewLineLayerFields.branch]
            )
            designation_value = self._attribute_value(
                feature, pipe_indices[NewLineLayerFields.designation]
            )
            pipe_type_value = self._attribute_value(
                feature, pipe_indices[NewLineLayerFields.type]
            )
            if (
                length_value is None
                or branch_value is None
                or designation_value is None
                or pipe_type_value is None
            ):
                raise_runtime_error(
                    f"Pipe feature {feature.id()} is missing its branch, designation, "
                    "type, or route length."
                )
            pipe_length = float(length_value)
            pipe_lengths[diameter] += pipe_length
            designation = str(designation_value)
            consumer: str | None = None
            heat_load: float | None = None
            connected_buildings_value = self._attribute_value(
                feature, pipe_indices[NewLineLayerFields.conn_buildings]
            )
            connected_buildings = (
                tuple(
                    value.strip()
                    for value in str(connected_buildings_value).split(Names.separator)
                    if value.strip()
                )
                if connected_buildings_value
                else ()
            )
            if pipe_type_value == PipeType.CONN.translated:
                if connected_buildings:
                    consumer = Names.separator.join(connected_buildings)
                elif re.fullmatch(r"a\d+-\d+", designation):
                    consumer = f"H{designation[1:]}"
                    connected_buildings = (consumer,)
            if pipe_type_value == PipeType.CONN.translated:
                heat_load = self._total_connected_heat_load(
                    connected_buildings, house_connection_loads
                )

            handover_pipes.append(
                _HandoverRow(
                    branch=str(branch_value),
                    designation=designation,
                    length=pipe_length,
                    consumer=consumer,
                    heat_load=heat_load,
                    bend_count=2 * bend_counts.get(designation, 0),
                    connected_buildings=connected_buildings,
                    original_diameter=diameter,
                    pipe_type=str(pipe_type_value),
                )
            )

        handover_pipes = self._classify_and_apply_t_junction_resistances(
            handover_pipes, tee_points, house_connection_loads
        )

        pipe_rows = tuple(
            (f"DN {diameter}" if diameter is not None else "", length)
            for diameter, length in sorted(
                pipe_lengths.items(),
                key=lambda item: (
                    item[0] is None,
                    item[0] if item[0] is not None else 0,
                ),
            )
        )
        fitting_rows = tuple(sorted(fitting_type_counts.items()))
        detailed_rows: list[tuple[str, int] | None] = []
        previous_fitting_type: str | None = None
        for (fitting_type, category), count in sorted(fitting_counts.items()):
            if (
                previous_fitting_type is not None
                and fitting_type != previous_fitting_type
            ):
                detailed_rows.append(None)
            label = f"{fitting_type} / {category}" if category else fitting_type
            detailed_rows.append((label, count))
            previous_fitting_type = fitting_type
        handover_rows: list[_HandoverRow | None] = []
        previous_branch: str | None = None
        for handover_row in sorted(handover_pipes, key=self._handover_sort_key):
            if previous_branch is not None and handover_row.branch != previous_branch:
                handover_rows.append(None)
            handover_rows.append(handover_row)
            previous_branch = handover_row.branch
        return _SummaryData(
            pipe_rows,
            fitting_rows,
            tuple(detailed_rows),
            (questionable_type, questionable_count) if questionable_count > 0 else None,
            tuple(handover_rows),
        )

    @staticmethod
    def _handover_sort_key(
        pipe: _HandoverRow,
    ) -> tuple[int, int, str, str]:
        """Sort branches in reverse order and each branch from its tip upstream."""
        branch, designation = pipe.branch, pipe.designation
        match = re.fullmatch(r"([A-Za-z])(\d+)-(\d+)", designation)
        if match is None:
            raise_runtime_error(
                f"Pipe designation '{designation}' is not in the expected format."
            )
        try:
            branch_number = int(branch)
        except ValueError:
            raise_runtime_error(
                f"Pipe feature has invalid branch identifier '{branch}'."
            )

        if branch_number != int(match.group(2)):
            raise_runtime_error(
                f"Pipe feature branch '{branch}' does not match designation "
                f"'{designation}'."
            )
        return (
            -branch_number,
            int(match.group(3)),
            match.group(1).lower(),
            designation,
        )

    @staticmethod
    def _total_connected_heat_load(
        connected_buildings: tuple[str, ...],
        house_connection_loads: dict[str, float | None],
    ) -> float | None:
        if not connected_buildings:
            return None
        loads = [
            house_connection_loads.get(building) for building in connected_buildings
        ]
        if any(load is None for load in loads):
            return None
        return sum(load for load in loads if load is not None)

    @staticmethod
    def _collect_t_junctions(
        fittings_layer: QgsVectorLayer,
        fitting_indices: dict[NewPointLayerFields, int],
    ) -> list[tuple[str, tuple[str, ...]]]:
        tee_points: list[tuple[str, tuple[str, ...]]] = []
        t_piece_type = FittingType.T_PIECE.translated
        for feature in fittings_layer.getFeatures():
            fitting_type = ExcelExporter._attribute_value(
                feature, fitting_indices[NewPointLayerFields.type]
            )
            if str(fitting_type or "") != t_piece_type:
                continue
            point_designation = ExcelExporter._attribute_value(
                feature, fitting_indices[NewPointLayerFields.designation]
            )
            connected_value = ExcelExporter._attribute_value(
                feature, fitting_indices[NewPointLayerFields.connected]
            )
            if point_designation is None or not connected_value:
                continue
            connected_pipes = tuple(
                designation.strip()
                for designation in str(connected_value).split(Names.separator)
                if designation.strip()
            )
            tee_points.append((str(point_designation), connected_pipes))
        return tee_points

    @staticmethod
    def _classify_t_junctions(
        tee_points: list[tuple[str, tuple[str, ...]]],
        pipe_types: dict[str, str],
        pipe_heating_loads: dict[str, float | None],
    ) -> dict[str, tuple[int, int, int]]:
        main_types: set[str] = {PipeType.MAIN.translated, PipeType.FORK.translated}
        connection_type: str = PipeType.CONN.translated
        resistance_counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])

        for fitting_designation, pipe_designations in tee_points:
            connected_pipes: tuple[str, ...] = tuple(sorted(set(pipe_designations)))
            if len(connected_pipes) != _T_JUNCTION_PIPE_COUNT:
                log_debug(
                    f"Could not classify T-piece '{fitting_designation}': "
                    f"expected {_T_JUNCTION_PIPE_COUNT} connected pipes, "
                    f"found {len(connected_pipes)}.",
                    lvl.Warning,
                )
                continue

            missing_pipes: set[str] = set(connected_pipes).difference(pipe_types)
            if missing_pipes:
                log_debug(
                    f"Could not classify T-piece '{fitting_designation}': "
                    f"unknown pipe designations {', '.join(sorted(missing_pipes))}.",
                    lvl.Warning,
                )
                continue

            if all(pipe_types[pipe] in main_types for pipe in connected_pipes):
                resistance_index: int = 2
            else:
                connection_pipes = [
                    pipe
                    for pipe in connected_pipes
                    if pipe_types[pipe] == connection_type
                ]
                main_pipes = [
                    pipe for pipe in connected_pipes if pipe_types[pipe] in main_types
                ]
                if (
                    len(connection_pipes) != _T_JUNCTION_BRANCH_PIPE_COUNT
                    or len(main_pipes) != _T_JUNCTION_MAIN_PIPE_COUNT
                ):
                    log_debug(
                        f"Could not classify T-piece '{fitting_designation}': "
                        "connected pipes do not match a supported branch layout.",
                        lvl.Warning,
                    )
                    continue

                branch_load = pipe_heating_loads.get(connection_pipes[0])
                main_loads = [pipe_heating_loads.get(pipe) for pipe in main_pipes]
                if branch_load is None or any(load is None for load in main_loads):
                    log_debug(
                        f"Could not classify T-piece '{fitting_designation}': "
                        "heating load is missing from one or more connected pipes.",
                        lvl.Warning,
                    )
                    continue

                main_load = max(load for load in main_loads if load is not None)
                resistance_index = 1 if branch_load < main_load else 0

            fitting_suffix = (
                fitting_designation[1:]
                if fitting_designation.startswith("T")
                else ""
            )
            assigned_pipes = [
                pipe for pipe in connected_pipes if pipe[1:] == fitting_suffix
            ]
            if len(assigned_pipes) != 1:
                log_debug(
                    f"Could not assign T-piece '{fitting_designation}' to one "
                    "connected pipe row.",
                    lvl.Warning,
                )
                continue

            resistance_counts[assigned_pipes[0]][resistance_index] += (
                _SINGLE_RESISTANCE_VALUE
            )

        return {
            designation: (counts[0], counts[1], counts[2])
            for designation, counts in resistance_counts.items()
        }

    @staticmethod
    def _classify_and_apply_t_junction_resistances(
        pipes: list[_HandoverRow],
        tee_points: list[tuple[str, tuple[str, ...]]],
        house_connection_loads: dict[str, float | None],
    ) -> list[_HandoverRow]:
        pipe_types = {pipe.designation: pipe.pipe_type for pipe in pipes}
        pipe_heating_loads = {
            pipe.designation: ExcelExporter._total_connected_heat_load(
                pipe.connected_buildings, house_connection_loads
            )
            for pipe in pipes
        }
        resistance_counts = ExcelExporter._classify_t_junctions(
            tee_points, pipe_types, pipe_heating_loads
        )
        updated_pipes: list[_HandoverRow] = []
        for pipe in pipes:
            strong, weak, t_fork = resistance_counts.get(
                pipe.designation, (0, 0, 0)
            )
            updated_pipes.append(
                replace(
                    pipe,
                    strong_branch_resistance=strong,
                    weak_branch_resistance=weak,
                    t_fork_resistance=t_fork,
                )
            )
        return updated_pipes

    @staticmethod
    def _selection_references(
        connected_buildings: tuple[str, ...],
        consumer_rows: dict[str, set[int]],
        column: str,
    ) -> tuple[str, ...]:
        missing_buildings: set[str] = set(connected_buildings).difference(consumer_rows)
        if missing_buildings:
            raise_runtime_error(
                "Connected buildings have no corresponding Abnehmer rows: "
                f"{', '.join(sorted(missing_buildings))}."
            )

        row_numbers = sorted(
            {
                row_number
                for building in connected_buildings
                for row_number in consumer_rows[building]
            }
        )
        if not row_numbers:
            return ()

        occupied_rows = {
            row_number
            for building_rows in consumer_rows.values()
            for row_number in building_rows
        }
        ranges: list[tuple[int, int]] = []
        range_start = range_end = row_numbers[0]
        for row_number in row_numbers[1:]:
            if row_number == range_end + 1:
                range_end = row_number
                continue
            if not any(
                occupied_row in occupied_rows
                for occupied_row in range(range_end + 1, row_number)
            ):
                range_end = row_number
                continue
            ranges.append((range_start, range_end))
            range_start = range_end = row_number
        ranges.append((range_start, range_end))

        references = [
            f"{column}{start}" if start == end else f"{column}{start}:{column}{end}"
            for start, end in ranges
        ]
        return tuple(references)

    @classmethod
    def _selection_formula(
        cls,
        connected_buildings: tuple[str, ...],
        consumer_rows: dict[str, set[int]],
    ) -> str | None:
        references = cls._selection_references(connected_buildings, consumer_rows, "C")
        if not references:
            return None
        if len(references) == 1:
            return f"AbnehmerBereich({references[0]})"
        return f"AbnehmerBereich(({', '.join(references)}))"

    @classmethod
    def _sum_formula(
        cls,
        connected_buildings: tuple[str, ...],
        consumer_rows: dict[str, set[int]],
        column: str,
    ) -> str | None:
        references = cls._selection_references(
            connected_buildings, consumer_rows, column
        )
        return f"SUM({', '.join(references)})" if references else None

    @staticmethod
    def _field_index(layer: QgsVectorLayer, field_name: str) -> int:
        """Return a required field index or report a clear export error."""
        index: int = layer.fields().indexFromName(field_name)
        if index < 0:
            raise_runtime_error(
                f"Required field '{field_name}' not found in layer '{layer.name()}'."
            )
        return index

    @staticmethod
    def _attribute_value(feature: QgsFeature, index: int) -> object | None:
        """Return a field value as Python data, normalizing Qt null variants."""
        value = feature.attribute(index)
        return None if QgsVariantUtils.isNull(value) else value

    @staticmethod
    def _fitting_category(dim_1: object, dim_2: object, angle: object) -> str:
        """Format dimensions and an optional bend-angle band for the summary."""
        category_parts: list[str] = [
            f"DN {int(dimension)}"
            for dimension in (dim_1, dim_2)
            if dimension is not None
        ]

        if angle is not None:
            angle_degrees: int = int(angle)
            upper_bound: int = max(45, ((angle_degrees + 44) // 45) * 45)
            lower_bound: int = max(0, upper_bound - 45)
            category_parts.append(f"{lower_bound}° - {upper_bound}°")

        return " / ".join(category_parts)

    def _locate_or_add_summary_sheet(
        self,
        sheets_element: ET.Element,
        relationships_root: ET.Element,
        content_types_root: ET.Element,
        sheet_paths: dict[str, str],
        summary_name: str,
    ) -> tuple[ET.Element, str, dict[str, bytes]]:
        """Find or create the summary sheet; return (sheet, path, additions)."""
        summary_aliases = {summary_name, "Summary", "Zusammenfassung"}
        summary_sheet = next(
            (sheet for sheet in sheets_element if sheet.get("name") in summary_aliases),
            None,
        )
        additions: dict[str, bytes] = {}
        if summary_sheet is None:
            summary_sheet, summary_sheet_path = self._add_summary_sheet(
                sheets_element,
                relationships_root,
                content_types_root,
                sheet_paths,
                summary_name,
            )
            additions[summary_sheet_path] = b""
        else:
            relationship_id = summary_sheet.get(f"{{{_DOCUMENT_REL_NS}}}id")
            summary_sheet_path = sheet_paths.get(relationship_id or "", "")
            if not summary_sheet_path:
                raise_runtime_error(
                    "Could not locate the existing Excel summary sheet."
                )
            summary_sheet.set("name", summary_name)
            sheets_element.remove(summary_sheet)
            sheets_element.insert(0, summary_sheet)
        return summary_sheet, summary_sheet_path, additions

    def _locate_or_add_handover_sheet(
        self,
        sheets_element: ET.Element,
        relationships_root: ET.Element,
        content_types_root: ET.Element,
        sheet_paths: dict[str, str],
        summary_sheet: ET.Element,
    ) -> tuple[ET.Element, str, dict[str, bytes]]:
        """Find or create the handover sheet immediately after the summary."""
        handover_sheet = next(
            (sheet for sheet in sheets_element if sheet.get("name") == "Übergabe"),
            None,
        )
        additions: dict[str, bytes] = {}
        if handover_sheet is None:
            handover_sheet, handover_sheet_path = self._add_summary_sheet(
                sheets_element,
                relationships_root,
                content_types_root,
                sheet_paths,
                "Übergabe",
            )
            additions[handover_sheet_path] = b""
        else:
            relationship_id = handover_sheet.get(f"{{{_DOCUMENT_REL_NS}}}id")
            handover_sheet_path = sheet_paths.get(relationship_id or "", "")
            if not handover_sheet_path:
                raise_runtime_error(
                    "Could not locate the existing Excel handover sheet."
                )

        sheets_element.remove(handover_sheet)
        insertion_index = list(sheets_element).index(summary_sheet) + 1
        sheets_element.insert(insertion_index, handover_sheet)
        return handover_sheet, handover_sheet_path, additions

    def _locate_pipe_sheet(
        self,
        sheets_element: ET.Element,
        sheet_paths: dict[str, str],
    ) -> tuple[ET.Element, str]:
        """Find the pipe-runs sheet element and its archive path."""
        pipe_sheet_name: str = QCoreApplication.translate("XlsxExport", "Pipe Runs")
        pipe_sheet_aliases = {pipe_sheet_name, "Pipe Runs", "Leitungstrassen"}
        pipe_sheet = next(
            (
                sheet
                for sheet in sheets_element
                if sheet.get("name") in pipe_sheet_aliases
            ),
            None,
        )
        if pipe_sheet is None:
            raise_runtime_error(
                f"Could not locate the Excel sheet '{pipe_sheet_name}'."
            )
        pipe_relationship_id = pipe_sheet.get(f"{{{_DOCUMENT_REL_NS}}}id")
        pipe_sheet_path = sheet_paths.get(pipe_relationship_id or "", "")
        if not pipe_sheet_path:
            raise_runtime_error(
                f"Could not locate the Excel sheet '{pipe_sheet_name}'."
            )
        return pipe_sheet, pipe_sheet_path

    def _write_summary_and_handover_sheets(
        self, output_path: Path, summary_data: _SummaryData
    ) -> None:
        """Write the formatted summary and handover sheets into the workbook."""
        temp_path: Path | None = None
        try:
            with zipfile.ZipFile(output_path, "r") as source:
                names: set[str] = set(source.namelist())
                workbook_root = ET.fromstring(source.read("xl/workbook.xml"))  # noqa: S314
                relationships_root = ET.fromstring(  # noqa: S314
                    source.read("xl/_rels/workbook.xml.rels")
                )
                content_types_root = ET.fromstring(source.read("[Content_Types].xml"))  # noqa: S314
                styles_root = ET.fromstring(source.read("xl/styles.xml"))  # noqa: S314
                shared_strings = (
                    self._read_shared_strings(source)
                    if "xl/sharedStrings.xml" in names
                    else []
                )

                sheets_element = workbook_root.find(self._tag(_MAIN_NS, "sheets"))
                if sheets_element is None:
                    raise_runtime_error("The Excel workbook has no sheets section.")
                sheet_paths = self._worksheet_paths(sheets_element, relationships_root)

                summary_name: str = QCoreApplication.translate("XlsxExport", "Summary")
                (
                    summary_sheet,
                    summary_sheet_path,
                    additions,
                ) = self._locate_or_add_summary_sheet(
                    sheets_element,
                    relationships_root,
                    content_types_root,
                    sheet_paths,
                    summary_name,
                )
                _handover_sheet, handover_sheet_path, handover_additions = (
                    self._locate_or_add_handover_sheet(
                        sheets_element,
                        relationships_root,
                        content_types_root,
                        sheet_paths,
                        summary_sheet,
                    )
                )
                additions.update(handover_additions)

                _pipe_sheet, pipe_sheet_path = self._locate_pipe_sheet(
                    sheets_element, sheet_paths
                )

                style_ids = self._add_excel_styles(styles_root)
                pipe_sheet_root = ET.fromstring(source.read(pipe_sheet_path))  # noqa: S314
                self._apply_pipe_length_format(
                    pipe_sheet_root,
                    shared_strings,
                    NewLineLayerFields.length.field_name,
                    style_ids.length,
                )

                replacements = {
                    "xl/workbook.xml": self._xml_bytes(workbook_root, _MAIN_NS),
                    "xl/_rels/workbook.xml.rels": self._xml_bytes(
                        relationships_root, _PACKAGE_REL_NS
                    ),
                    "[Content_Types].xml": self._xml_bytes(
                        content_types_root, _CONTENT_TYPES_NS
                    ),
                    "xl/styles.xml": self._xml_bytes(styles_root, _MAIN_NS),
                    summary_sheet_path: self._summary_worksheet_xml(
                        summary_data,
                        style_ids,
                    ),
                    handover_sheet_path: self._handover_worksheet_xml(
                        summary_data.handover_rows,
                        style_ids,
                    ),
                }

                for path in sheet_paths.values():
                    if path in {summary_sheet_path, handover_sheet_path}:
                        continue
                    sheet_root = (
                        pipe_sheet_root
                        if path == pipe_sheet_path
                        else ET.fromstring(source.read(path))  # noqa: S314
                    )
                    self._hide_grid_lines(sheet_root)
                    replacements[path] = self._xml_bytes(sheet_root, _MAIN_NS)

                for path in additions:
                    additions[path] = replacements.pop(path)

                with tempfile.NamedTemporaryFile(
                    dir=output_path.parent,
                    prefix=f"{output_path.stem}_",
                    suffix=".xlsx",
                    delete=False,
                ) as temp_file:
                    temp_path = Path(temp_file.name)

                with zipfile.ZipFile(
                    temp_path, "w", compression=zipfile.ZIP_DEFLATED
                ) as destination:
                    destination.comment = source.comment
                    for item in source.infolist():
                        data = replacements.pop(item.filename, None)
                        if data is None:
                            data = source.read(item.filename)
                        destination.writestr(item, data)
                    for name, data in additions.items():
                        destination.writestr(
                            name, data, compress_type=zipfile.ZIP_DEFLATED
                        )

            temp_path.replace(output_path)
            temp_path = None
        except (OSError, KeyError, ET.ParseError, zipfile.BadZipFile) as error:
            raise_runtime_error(f"Could not format Excel workbook: {error}")
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    @staticmethod
    def _worksheet_paths(
        sheets_element: ET.Element, relationships_root: ET.Element
    ) -> dict[str, str]:
        """Map workbook sheet relationship IDs to their worksheet paths."""
        relationships = {
            relationship.get("Id"): relationship.get("Target")
            for relationship in relationships_root.findall(
                ExcelExporter._tag(_PACKAGE_REL_NS, "Relationship")
            )
        }
        paths: dict[str, str] = {}
        for sheet in sheets_element:
            relationship_id = sheet.get(f"{{{_DOCUMENT_REL_NS}}}id")
            target = relationships.get(relationship_id)
            if relationship_id is None or target is None:
                continue
            path = (
                target.lstrip("/")
                if target.startswith("/")
                else posixpath.normpath(posixpath.join("xl", target))
            )
            paths[relationship_id] = path
        return paths

    @staticmethod
    def _add_summary_sheet(
        sheets_element: ET.Element,
        relationships_root: ET.Element,
        content_types_root: ET.Element,
        sheet_paths: dict[str, str],
        sheet_name: str,
    ) -> tuple[ET.Element, str]:
        """Register a new summary worksheet as the workbook's first sheet."""
        sheet_numbers = [
            int(match.group(1))
            for path in sheet_paths.values()
            if (match := re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", path))
        ]
        sheet_number: int = max(sheet_numbers, default=0) + 1
        sheet_path: str = f"xl/worksheets/sheet{sheet_number}.xml"

        relationship_ids = [
            int(match.group(1))
            for relation in relationships_root.findall(
                ExcelExporter._tag(_PACKAGE_REL_NS, "Relationship")
            )
            if (match := re.fullmatch(r"rId(\d+)", relation.get("Id", "")))
        ]
        relationship_id: str = f"rId{max(relationship_ids, default=0) + 1}"
        ET.SubElement(
            relationships_root,
            ExcelExporter._tag(_PACKAGE_REL_NS, "Relationship"),
            {
                "Id": relationship_id,
                "Type": f"{_DOCUMENT_REL_NS}/worksheet",
                "Target": f"worksheets/sheet{sheet_number}.xml",
            },
        )

        sheet_ids = [int(sheet.get("sheetId", "0")) for sheet in sheets_element]
        sheet = ET.Element(
            ExcelExporter._tag(_MAIN_NS, "sheet"),
            {
                "name": sheet_name,
                "sheetId": str(max(sheet_ids, default=0) + 1),
                "state": "visible",
                f"{{{_DOCUMENT_REL_NS}}}id": relationship_id,
            },
        )
        sheets_element.insert(0, sheet)
        sheet_paths[relationship_id] = sheet_path

        part_name = f"/{sheet_path}"
        if not any(
            item.get("PartName") == part_name
            for item in content_types_root.findall(
                ExcelExporter._tag(_CONTENT_TYPES_NS, "Override")
            )
        ):
            ET.SubElement(
                content_types_root,
                ExcelExporter._tag(_CONTENT_TYPES_NS, "Override"),
                {
                    "PartName": part_name,
                    "ContentType": (
                        "application/vnd.openxmlformats-officedocument."
                        "spreadsheetml.worksheet+xml"
                    ),
                },
            )
        return sheet, sheet_path

    @staticmethod
    def _read_shared_strings(source: zipfile.ZipFile) -> list[str]:
        """Load the workbook shared-string table."""
        root = ET.fromstring(source.read("xl/sharedStrings.xml"))  # noqa: S314
        return [
            "".join(
                text.text or "" for text in item.iter(ExcelExporter._tag(_MAIN_NS, "t"))
            )
            for item in root.findall(ExcelExporter._tag(_MAIN_NS, "si"))
        ]

    @staticmethod
    def _cell_text(cell: ET.Element, shared_strings: list[str]) -> str | None:
        """Read a shared-string or inline-string cell."""
        value = cell.find(ExcelExporter._tag(_MAIN_NS, "v"))
        if cell.get("t") == "s" and value is not None and value.text is not None:
            return shared_strings[int(value.text)]
        if cell.get("t") == "inlineStr":
            return "".join(
                text.text or "" for text in cell.iter(ExcelExporter._tag(_MAIN_NS, "t"))
            )
        return None

    @staticmethod
    def _add_font_flag(font: ET.Element, flag: str) -> None:
        """Insert a font flag element (e.g. bold, underline) in the correct position."""
        flag_tag = ExcelExporter._tag(_MAIN_NS, flag)
        if font.find(flag_tag) is not None:
            return

        font_element_order = (
            "name",
            "charset",
            "family",
            "b",
            "i",
            "strike",
            "outline",
            "shadow",
            "condense",
            "extend",
            "color",
            "sz",
            "u",
            "vertAlign",
            "scheme",
        )
        flag_order = font_element_order.index(flag)
        insertion_index = next(
            (
                index
                for index, element in enumerate(font)
                if element.tag.rsplit("}", 1)[-1] in font_element_order
                and font_element_order.index(element.tag.rsplit("}", 1)[-1])
                > flag_order
            ),
            len(font),
        )
        font.insert(insertion_index, ET.Element(flag_tag))

    @staticmethod
    def _find_or_add_style(  # noqa: PLR0913
        cell_styles: ET.Element,
        font_id: int,
        num_fmt_id: int,
        *,
        bold: bool,
        number_format: bool,
        horizontal: str | None = None,
        wrap_text: bool = False,
    ) -> int:
        """Find an existing cell style or add a new one; return its index."""
        attributes = {
            "numFmtId": str(num_fmt_id),
            "fontId": str(font_id),
            "fillId": "0",
            "borderId": "0",
            "xfId": "0",
            "applyFont": "1" if bold else None,
            "applyNumberFormat": "1" if number_format else None,
            "applyAlignment": "1" if horizontal is not None or wrap_text else None,
        }
        for index, style in enumerate(cell_styles):
            alignment = style.find(ExcelExporter._tag(_MAIN_NS, "alignment"))
            alignment_value = (
                (alignment.get("horizontal"), alignment.get("wrapText") == "1")
                if alignment is not None
                else (None, False)
            )
            if all(
                style.get(key) == value
                for key, value in attributes.items()
                if value is not None
            ) and alignment_value == (horizontal, wrap_text):
                return index
        style_attrs = {
            key: value for key, value in attributes.items() if value is not None
        }
        style_id = len(cell_styles)
        cell_style = ET.SubElement(
            cell_styles, ExcelExporter._tag(_MAIN_NS, "xf"), style_attrs
        )
        if horizontal is not None or wrap_text:
            alignment_attributes = {}
            if horizontal is not None:
                alignment_attributes["horizontal"] = horizontal
            if wrap_text:
                alignment_attributes["wrapText"] = "1"
            ET.SubElement(
                cell_style,
                ExcelExporter._tag(_MAIN_NS, "alignment"),
                alignment_attributes,
            )
        cell_styles.set("count", str(len(cell_styles)))
        return style_id

    @staticmethod
    def _ensure_bold_font_id(fonts: ET.Element) -> int:
        """Return the index of the bold (non-underline) font, creating it if needed."""
        bold_font_id = next(
            (
                index
                for index, font in enumerate(fonts)
                if font.find(ExcelExporter._tag(_MAIN_NS, "b")) is not None
                and font.find(ExcelExporter._tag(_MAIN_NS, "u")) is None
            ),
            None,
        )
        if bold_font_id is None:
            bold_font = copy.deepcopy(fonts[0])
            ExcelExporter._add_font_flag(bold_font, "b")
            bold_font_id = len(fonts)
            fonts.append(bold_font)
            fonts.set("count", str(len(fonts)))
        return bold_font_id

    @staticmethod
    def _ensure_header_font_id(fonts: ET.Element, bold_font_id: int) -> int:
        """Return the index of the bold+underline header font, creating it if needed."""
        header_font_id = next(
            (
                index
                for index, font in enumerate(fonts)
                if font.find(ExcelExporter._tag(_MAIN_NS, "b")) is not None
                and font.find(ExcelExporter._tag(_MAIN_NS, "u")) is not None
            ),
            None,
        )
        if header_font_id is None:
            header_font = copy.deepcopy(fonts[bold_font_id])
            ExcelExporter._add_font_flag(header_font, "u")
            header_font_id = len(fonts)
            fonts.append(header_font)
            fonts.set("count", str(len(fonts)))
        return header_font_id

    @staticmethod
    def _ensure_number_format_id(num_fmts: ET.Element, format_code: str) -> int:
        """Find or add a custom number format and return its ID."""
        num_format = next(
            (
                element
                for element in num_fmts.findall(ExcelExporter._tag(_MAIN_NS, "numFmt"))
                if element.get("formatCode") == format_code
            ),
            None,
        )
        if num_format is not None:
            return int(num_format.get("numFmtId", "0"))

        used_format_ids = [
            int(element.get("numFmtId", "0"))
            for element in num_fmts.findall(ExcelExporter._tag(_MAIN_NS, "numFmt"))
        ]
        format_id = max(163, *used_format_ids) + 1
        ET.SubElement(
            num_fmts,
            ExcelExporter._tag(_MAIN_NS, "numFmt"),
            {"numFmtId": str(format_id), "formatCode": format_code},
        )
        return format_id

    @staticmethod
    def _add_excel_styles(
        styles_root: ET.Element,
    ) -> "_StyleIds":
        """Add summary font and number formats and return their style IDs."""
        num_fmts = styles_root.find(ExcelExporter._tag(_MAIN_NS, "numFmts"))
        if num_fmts is None:
            num_fmts = ET.Element(ExcelExporter._tag(_MAIN_NS, "numFmts"))
            styles_root.insert(0, num_fmts)
        length_format_id = ExcelExporter._ensure_number_format_id(
            num_fmts, '#,##0.0 "m"'
        )
        heat_load_format_id = ExcelExporter._ensure_number_format_id(
            num_fmts, '#,##0.0 "kW"'
        )
        num_fmts.set("count", str(len(num_fmts)))

        fonts = styles_root.find(ExcelExporter._tag(_MAIN_NS, "fonts"))
        cell_xfs = styles_root.find(ExcelExporter._tag(_MAIN_NS, "cellXfs"))
        if fonts is None or cell_xfs is None or len(fonts) == 0:
            raise_runtime_error("The Excel workbook has incomplete style definitions.")

        bold_font_id = ExcelExporter._ensure_bold_font_id(fonts)
        header_font_id = ExcelExporter._ensure_header_font_id(fonts, bold_font_id)

        foas = ExcelExporter._find_or_add_style
        bold_style = foas(cell_xfs, bold_font_id, 164, bold=True, number_format=False)
        header_left_style = foas(
            cell_xfs,
            header_font_id,
            164,
            bold=True,
            number_format=False,
            horizontal="left",
            wrap_text=True,
        )
        header_right_style = foas(
            cell_xfs,
            header_font_id,
            164,
            bold=True,
            number_format=False,
            horizontal="right",
            wrap_text=True,
        )
        length_style = foas(
            cell_xfs, 0, length_format_id, bold=False, number_format=True
        )
        bold_length_style = foas(
            cell_xfs, bold_font_id, length_format_id, bold=True, number_format=True
        )
        heat_load_style = foas(
            cell_xfs, 0, heat_load_format_id, bold=False, number_format=True
        )
        amount_style = foas(cell_xfs, 0, 3, bold=False, number_format=True)
        bold_amount_style = foas(
            cell_xfs, bold_font_id, 3, bold=True, number_format=True
        )
        return _StyleIds(
            bold=bold_style,
            header_left=header_left_style,
            header_right=header_right_style,
            length=length_style,
            bold_length=bold_length_style,
            heat_load=heat_load_style,
            amount=amount_style,
            bold_amount=bold_amount_style,
        )

    @staticmethod
    def _find_length_column(
        sheet_data: ET.Element,
        length_field_name: str,
        shared_strings: list[str],
    ) -> str:
        """Scan the header row and return the column letter for the length field."""
        header_row = next((row for row in sheet_data if row.get("r") == "1"), None)
        if header_row is None:
            raise_runtime_error("The Excel pipe-run sheet has no header row.")
        for cell in header_row.findall(ExcelExporter._tag(_MAIN_NS, "c")):
            if ExcelExporter._cell_text(cell, shared_strings) == length_field_name:
                match = re.match(r"[A-Z]+", cell.get("r", ""))
                if match is not None:
                    return match.group(0)
        raise_runtime_error(
            f"Could not find the '{length_field_name}' column in the pipe-run sheet."
        )
        # pyrefly: ignore[unreachable]
        return ""

    @staticmethod
    def _apply_pipe_length_format(
        worksheet: ET.Element,
        shared_strings: list[str],
        length_field_name: str,
        style_id: int,
    ) -> None:
        """Apply the metre number format to numeric route-length cells."""
        sheet_data = worksheet.find(ExcelExporter._tag(_MAIN_NS, "sheetData"))
        if sheet_data is None:
            raise_runtime_error("The Excel pipe-run sheet has no cell data.")

        length_column = ExcelExporter._find_length_column(
            sheet_data, length_field_name, shared_strings
        )

        for row in sheet_data:
            if row.get("r") == "1":
                continue
            for cell in row.findall(ExcelExporter._tag(_MAIN_NS, "c")):
                cell_column = re.match(r"[A-Z]+", cell.get("r", ""))
                if cell_column is None or cell_column.group(0) != length_column:
                    continue
                if cell.get("t") in {"s", "inlineStr", "str"}:
                    continue
                if cell.find(ExcelExporter._tag(_MAIN_NS, "v")) is not None:
                    cell.set("s", str(style_id))

    @classmethod
    def _hide_grid_lines(cls, worksheet: ET.Element) -> None:
        """Ensure the worksheet view hides grid lines."""
        views = worksheet.find(cls._tag(_MAIN_NS, "sheetViews"))
        if views is None:
            worksheet_element_order = (
                "sheetPr",
                "dimension",
                "sheetViews",
                "sheetFormatPr",
                "cols",
                "sheetData",
            )
            insertion_index = next(
                (
                    index
                    for index, element in enumerate(worksheet)
                    if element.tag.rsplit("}", 1)[-1] in worksheet_element_order
                    and worksheet_element_order.index(element.tag.rsplit("}", 1)[-1])
                    > worksheet_element_order.index("sheetViews")
                ),
                len(worksheet),
            )
            views = ET.Element(cls._tag(_MAIN_NS, "sheetViews"))
            worksheet.insert(insertion_index, views)

        view = views.find(cls._tag(_MAIN_NS, "sheetView"))
        if view is None:
            view = ET.SubElement(
                views,
                cls._tag(_MAIN_NS, "sheetView"),
                {"workbookViewId": "0"},
            )
        view.set("showGridLines", "0")

    @classmethod
    def _summary_worksheet_xml(
        cls,
        summary_data: _SummaryData,
        style_ids: _StyleIds,
    ) -> bytes:
        """Create the summary worksheet."""
        root = ET.Element(cls._tag(_MAIN_NS, "worksheet"))
        pipe_table_rows = len(summary_data.pipe_runs) + 2
        fittings_table_rows = len(summary_data.fitting_counts) + (
            4 if summary_data.questionable_points is not None else 2
        )
        detailed_table_rows = len(summary_data.detailed_fittings) + 2
        row_count = max(pipe_table_rows, fittings_table_rows, detailed_table_rows)
        last_row: int = 3 + row_count
        ET.SubElement(root, cls._tag(_MAIN_NS, "dimension"), {"ref": f"B3:I{last_row}"})
        views = ET.SubElement(root, cls._tag(_MAIN_NS, "sheetViews"))
        ET.SubElement(
            views,
            cls._tag(_MAIN_NS, "sheetView"),
            {"workbookViewId": "0", "showGridLines": "0"},
        )
        ET.SubElement(
            root,
            cls._tag(_MAIN_NS, "sheetFormatPr"),
            {"defaultRowHeight": "15"},
        )
        columns = ET.SubElement(root, cls._tag(_MAIN_NS, "cols"))
        widths = (15, 17, 15, 20, 17, 8, 8, 28, 8)
        for column, width in enumerate(widths, start=1):
            ET.SubElement(
                columns,
                cls._tag(_MAIN_NS, "col"),
                {
                    "min": str(column),
                    "max": str(column),
                    "width": str(width),
                    "customWidth": "1",
                },
            )

        sheet_data = ET.SubElement(root, cls._tag(_MAIN_NS, "sheetData"))
        header = ET.SubElement(sheet_data, cls._tag(_MAIN_NS, "row"), {"r": "3"})
        for column, label in (
            ("B", QCoreApplication.translate("XlsxExport", "Pipe Runs")),
            ("C", QCoreApplication.translate("XlsxExport", "Pipe run length")),
            ("E", QCoreApplication.translate("XlsxExport", "Fittings")),
            ("F", QCoreApplication.translate("XlsxExport", "Amount")),
            ("H", QCoreApplication.translate("XlsxExport", "Fittings")),
            ("I", QCoreApplication.translate("XlsxExport", "Amount")),
        ):
            style = (
                style_ids.header_right
                if column in {"C", "F", "I"}
                else style_ids.header_left
            )
            cls._add_text_cell(header, f"{column}3", label, style)

        total_label: str = QCoreApplication.translate("XlsxExport", "Total")
        for index in range(row_count):
            row_number: int = index + 4
            row = ET.SubElement(
                sheet_data,
                cls._tag(_MAIN_NS, "row"),
                {"r": str(row_number)},
            )
            cls._add_summary_cells(
                row,
                index,
                _TableSpec(
                    label_column="B",
                    value_column="C",
                    values=summary_data.pipe_runs,
                    total_label=total_label,
                    total_value=sum(length for _, length in summary_data.pipe_runs),
                    bold_style=style_ids.bold,
                    value_style=style_ids.length,
                    bold_value_style=style_ids.bold_length,
                ),
            )
            cls._add_summary_cells(
                row,
                index,
                _TableSpec(
                    label_column="E",
                    value_column="F",
                    values=summary_data.fitting_counts,
                    total_label=total_label,
                    total_value=sum(count for _, count in summary_data.fitting_counts),
                    bold_style=style_ids.bold,
                    value_style=style_ids.amount,
                    bold_value_style=style_ids.bold_amount,
                    extra_item=summary_data.questionable_points,
                ),
            )
            cls._add_summary_cells(
                row,
                index,
                _TableSpec(
                    label_column="H",
                    value_column="I",
                    values=summary_data.detailed_fittings,
                    total_label=total_label,
                    total_value=sum(
                        item[1]
                        for item in summary_data.detailed_fittings
                        if item is not None
                    ),
                    bold_style=style_ids.bold,
                    value_style=style_ids.amount,
                    bold_value_style=style_ids.bold_amount,
                ),
            )

        ET.SubElement(
            root,
            cls._tag(_MAIN_NS, "pageMargins"),
            {
                "left": "0.7",
                "right": "0.7",
                "top": "0.75",
                "bottom": "0.75",
                "header": "0.3",
                "footer": "0.3",
            },
        )
        return cls._xml_bytes(root, _MAIN_NS)

    @classmethod
    def _handover_worksheet_xml(
        cls,
        handover_rows: tuple[_HandoverRow | None, ...],
        style_ids: _StyleIds,
    ) -> bytes:
        """Create the handover worksheet."""
        hr = 8  # Header row for the handover table
        last_row: int = hr + len(handover_rows)
        root = ET.Element(cls._tag(_MAIN_NS, "worksheet"))
        ET.SubElement(
            root,
            cls._tag(_MAIN_NS, "dimension"),
            {"ref": f"B{hr}:AJ{last_row}"},
        )
        views = ET.SubElement(root, cls._tag(_MAIN_NS, "sheetViews"))
        ET.SubElement(
            views,
            cls._tag(_MAIN_NS, "sheetView"),
            {"workbookViewId": "0", "showGridLines": "0"},
        )
        ET.SubElement(
            root,
            cls._tag(_MAIN_NS, "sheetFormatPr"),
            {"defaultRowHeight": "15"},
        )
        columns = ET.SubElement(root, cls._tag(_MAIN_NS, "cols"))
        # Spalten B bis R (2 bis 18) auf 14 Zeichen Breite setzen
        for column, width in ((f"{c}", "14") for c in range(2, 18)):
            ET.SubElement(
                columns,
                cls._tag(_MAIN_NS, "col"),
                {
                    "min": column,
                    "max": column,
                    "width": width,
                    "customWidth": "1",
                },
            )
        ET.SubElement(
            columns,
            cls._tag(_MAIN_NS, "col"),
            {"min": "36", "max": "36", "width": "14", "customWidth": "1"},
        )

        sheet_data = ET.SubElement(root, cls._tag(_MAIN_NS, "sheetData"))
        head = ET.SubElement(sheet_data, cls._tag(_MAIN_NS, "row"), {"r": f"{hr}"})
        cls._add_text_cell(head, f"B{hr}", "Teilstrecke", style_ids.header_left)
        cls._add_text_cell(head, f"C{hr}", "Abnehmer", style_ids.header_left)
        cls._add_text_cell(head, f"D{hr}", "Trassenlänge", style_ids.header_right)
        cls._add_text_cell(head, f"E{hr}", "Heizleistung", style_ids.header_right)
        cls._add_text_cell(head, f"F{hr}", "Summe Heizleistung", style_ids.header_right)
        cls._add_text_cell(head, f"G{hr}", "WW-Leistung", style_ids.header_right)
        cls._add_text_cell(head, f"H{hr}", "Summe WW-Leistung", style_ids.header_right)
        cls._add_text_cell(head, f"I{hr}", "Anzahl Abnehmer", style_ids.header_right)
        cls._add_text_cell(head, f"J{hr}", "Summe Abnehmer", style_ids.header_right)
        cls._add_text_cell(head, f"K{hr}", "Auswahl Abnehmer", style_ids.header_right)
        cls._add_text_cell(head, f"L{hr}", "maßgebender Strang", style_ids.header_right)
        cls._add_text_cell(head, f"M{hr}", "Bogen", style_ids.header_right)
        cls._add_text_cell(head, f"N{hr}", "Zweig stark", style_ids.header_right)
        cls._add_text_cell(head, f"O{hr}", "Zweig schwach", style_ids.header_right)
        cls._add_text_cell(head, f"P{hr}", "T-Gabel", style_ids.header_right)
        cls._add_text_cell(head, f"Q{hr}", "Armatur Anzahl", style_ids.header_right)
        cls._add_text_cell(head, f"R{hr}", "Armatur Typ", style_ids.header_right)
        cls._add_text_cell(head, f"AJ{hr}", "Alt. Rohrdim", style_ids.header_right)

        consumer_rows: dict[str, set[int]] = defaultdict(set)
        for row_number, item in enumerate(handover_rows, start=9):
            if item is not None and item.consumer is not None:
                for building in item.connected_buildings:
                    consumer_rows[building].add(row_number)

        for index, item in enumerate(handover_rows, start=9):
            row = ET.SubElement(
                sheet_data,
                cls._tag(_MAIN_NS, "row"),
                {"r": str(index)},
            )
            if item is not None:
                cls._add_text_cell(row, f"B{index}", item.designation)
                if item.consumer is not None:
                    cls._add_text_cell(row, f"C{index}", item.consumer)
                cls._add_number_cell(row, f"D{index}", item.length, style_ids.length)
                if item.consumer is not None and item.heat_load is not None:
                    cls._add_number_cell(
                        row, f"E{index}", item.heat_load, style_ids.heat_load
                    )
                cls._add_load_total_cells(row, index, item, consumer_rows, style_ids)
                if item.consumer is not None:
                    cls._add_number_cell(row, f"I{index}", 1, style_ids.amount)
                cls._add_formula_cell(
                    row,
                    f"J{index}",
                    cls._sum_formula(item.connected_buildings, consumer_rows, "I"),
                    style_ids.amount,
                )
                cls._add_formula_cell(
                    row,
                    f"K{index}",
                    cls._selection_formula(item.connected_buildings, consumer_rows),
                )
                cls._add_pipe_resistance_cells(row, index, item, style_ids.amount)
                cls._add_original_diameter_cell(
                    row, f"AJ{index}", item.original_diameter
                )

        ET.SubElement(
            root,
            cls._tag(_MAIN_NS, "pageMargins"),
            {
                "left": "0.7",
                "right": "0.7",
                "top": "0.75",
                "bottom": "0.75",
                "header": "0.3",
                "footer": "0.3",
            },
        )
        return cls._xml_bytes(root, _MAIN_NS)

    @classmethod
    def _add_summary_cells(
        cls,
        row: ET.Element,
        index: int,
        spec: _TableSpec,
    ) -> None:
        row_number: str = row.get("r", "")
        if index < len(spec.values):
            item = spec.values[index]
            if item is not None:
                label, value = item
                cls._add_text_cell(row, f"{spec.label_column}{row_number}", label)
                cls._add_number_cell(
                    row,
                    f"{spec.value_column}{row_number}",
                    value,
                    spec.value_style,
                )
        elif index == len(spec.values) + 1:
            cls._add_text_cell(
                row,
                f"{spec.label_column}{row_number}",
                spec.total_label,
                spec.bold_style,
            )
            cls._add_number_cell(
                row,
                f"{spec.value_column}{row_number}",
                spec.total_value,
                spec.bold_value_style or spec.bold_style,
            )
        elif spec.extra_item is not None and index == len(spec.values) + 3:
            label, value = spec.extra_item
            cls._add_text_cell(row, f"{spec.label_column}{row_number}", label)
            cls._add_number_cell(
                row,
                f"{spec.value_column}{row_number}",
                value,
                spec.value_style,
            )

    @staticmethod
    def _add_text_cell(
        row: ET.Element, reference: str, value: str, style_id: int | None = None
    ) -> None:
        attributes = {"r": reference, "t": "inlineStr"}
        if style_id is not None:
            attributes["s"] = str(style_id)
        cell = ET.SubElement(row, ExcelExporter._tag(_MAIN_NS, "c"), attributes)
        inline_string = ET.SubElement(cell, ExcelExporter._tag(_MAIN_NS, "is"))
        text = ET.SubElement(inline_string, ExcelExporter._tag(_MAIN_NS, "t"))
        text.text = value

    @staticmethod
    def _add_formula_cell(
        row: ET.Element,
        reference: str,
        formula: str | None,
        style_id: int | None = None,
    ) -> None:
        if formula is None:
            return
        attributes = {"r": reference}
        if style_id is not None:
            attributes["s"] = str(style_id)
        cell = ET.SubElement(row, ExcelExporter._tag(_MAIN_NS, "c"), attributes)
        formula_element = ET.SubElement(cell, ExcelExporter._tag(_MAIN_NS, "f"))
        formula_element.text = formula

    @classmethod
    def _add_load_total_cells(
        cls,
        row: ET.Element,
        index: int,
        item: _HandoverRow,
        consumer_rows: dict[str, set[int]],
        style_ids: _StyleIds,
    ) -> None:
        for column, source_column in (("F", "E"), ("H", "G")):
            cls._add_formula_cell(
                row,
                f"{column}{index}",
                cls._sum_formula(
                    item.connected_buildings, consumer_rows, source_column
                ),
                style_ids.heat_load,
            )

    @staticmethod
    def _add_nonzero_number_cell(
        row: ET.Element,
        reference: str,
        value: int,
        style_id: int,
    ) -> None:
        if value:
            ExcelExporter._add_number_cell(row, reference, value, style_id)

    @classmethod
    def _add_pipe_resistance_cells(
        cls, row: ET.Element, index: int, item: _HandoverRow, style_id: int
    ) -> None:
        cls._add_nonzero_number_cell(row, f"M{index}", item.bend_count, style_id)
        for column, resistance in (
            ("N", item.strong_branch_resistance),
            ("O", item.weak_branch_resistance),
            ("P", item.t_fork_resistance),
        ):
            cls._add_nonzero_number_cell(
                row, f"{column}{index}", resistance, style_id
            )

    @staticmethod
    def _add_original_diameter_cell(
        row: ET.Element, reference: str, diameter: int | None
    ) -> None:
        if diameter is not None:
            ExcelExporter._add_number_cell(row, reference, diameter)

    @staticmethod
    def _add_number_cell(
        row: ET.Element,
        reference: str,
        value: float,
        style_id: int | None = None,
    ) -> None:
        attributes = {"r": reference}
        if style_id is not None:
            attributes["s"] = str(style_id)
        cell = ET.SubElement(row, ExcelExporter._tag(_MAIN_NS, "c"), attributes)
        number = ET.SubElement(cell, ExcelExporter._tag(_MAIN_NS, "v"))
        number.text = str(value)

    @staticmethod
    def _tag(namespace: str, local_name: str) -> str:
        return f"{{{namespace}}}{local_name}"

    @staticmethod
    def _xml_bytes(root: ET.Element, default_namespace: str) -> bytes:
        ET.register_namespace("", default_namespace)
        ET.register_namespace("r", _DOCUMENT_REL_NS)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    def _write_to_plugin_output_file(
        self, layer: QgsVectorLayer, output_path: Path, sheet_name: str
    ) -> None:
        """Write a vector layer to an Excel file using QgsVectorFileWriter.

        Args:
            layer: The layer to write.
            output_path: The path to the output file.
            sheet_name: The name of the sheet in the Excel file.
        """

        log_debug(f"Exporting Excel sheet '{sheet_name}'...")
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "XLSX"
        options.datasourceOptions = ["GEOMETRY=NO"]
        options.layerName = sheet_name

        if output_path.exists():
            options.actionOnExistingFile = (
                QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
            )
        else:
            options.actionOnExistingFile = (
                QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
            )

        write_layer: tuple = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, str(output_path), QgsCoordinateTransformContext(), options
        )

        if write_layer[0] == QgsVectorFileWriter.WriterError.NoError:
            log_debug(f"Excel file saved to \n{output_path}", lvl.Success)
        else:
            raise_runtime_error(
                f"Could not write to file \n{output_path}\n({write_layer[1]})"
            )
