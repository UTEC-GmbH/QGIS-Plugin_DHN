import pytest
from qgis.core import QgsFeature, QgsField, QgsFields, QgsGeometry, QgsPointXY
from qgis.PyQt.QtCore import QMetaType

from modules.constants import Names, NewLineLayerFields, NewPointLayerFields
from modules.vector_analysis_tools import VectorAnalysisTools


def _make_tools() -> VectorAnalysisTools:
    tools = object.__new__(VectorAnalysisTools)
    tools.dim_field_name = None
    tools.load_field_name = None
    return tools


def test_get_connected_attributes_uses_org_id_and_merged_notes() -> None:
    tools = _make_tools()
    fields = QgsFields()
    fields.append(QgsField(NewLineLayerFields.org_id.field_name, QMetaType.Type.Int))
    fields.append(QgsField(NewLineLayerFields.notes.field_name, QMetaType.Type.QString))

    feat = QgsFeature(fields, 999)
    feat.setAttribute(NewLineLayerFields.org_id.field_name, 10)
    feat.setAttribute(
        NewLineLayerFields.notes.field_name,
        "Merger of Original IDs: [10, 12]; Dimensions: [50]",
    )

    attrs = tools.get_connected_attributes([feat])

    assert attrs[NewPointLayerFields.connected_fid.field_name] == Names.separator.join(
        ["10", "12"]
    )


def test_get_connected_attributes_uses_original_fid_when_present() -> None:
    tools = _make_tools()
    fields = QgsFields()
    fields.append(QgsField("original_fid", QMetaType.Type.Int))

    feat = QgsFeature(fields, 555)
    feat.setAttribute("original_fid", 42)

    attrs = tools.get_connected_attributes([feat])

    assert attrs[NewPointLayerFields.connected_fid.field_name] == "42"


def test_get_connected_attributes_falls_back_to_feature_id() -> None:
    tools = _make_tools()
    feat = QgsFeature(QgsFields(), 77)

    attrs = tools.get_connected_attributes([feat])

    assert attrs[NewPointLayerFields.connected_fid.field_name] == "77"


def test_get_point_along_line_follows_bent_polyline_from_start_and_end() -> None:
    tools = _make_tools()
    feat = QgsFeature()
    # L-shaped polyline: (0, 0) -> (0, 0.3) -> (5, 0.3)
    feat.setGeometry(
        QgsGeometry.fromPolylineXY(
            [QgsPointXY(0, 0), QgsPointXY(0, 0.3), QgsPointXY(5, 0.3)]
        )
    )

    # Distance 0.5 from (0, 0): 0.3 along vertical + 0.2 along horizontal -> (0.2, 0.3)
    pt_from_start = tools.get_point_along_line(QgsPointXY(0, 0), feat, 0.5)
    assert pt_from_start is not None
    assert pt_from_start.x() == pytest.approx(0.2)
    assert pt_from_start.y() == pytest.approx(0.3)

    # Distance 0.5 from (5, 0.3): -> (4.5, 0.3)
    pt_from_end = tools.get_point_along_line(QgsPointXY(5, 0.3), feat, 0.5)
    assert pt_from_end is not None
    assert pt_from_end.x() == pytest.approx(4.5)
    assert pt_from_end.y() == pytest.approx(0.3)


def test_get_adjacent_vertex_at_endpoint_returns_next_vertex() -> None:
    tools = _make_tools()
    feat = QgsFeature()
    feat.setGeometry(
        QgsGeometry.fromPolylineXY(
            [QgsPointXY(0, 0), QgsPointXY(0, 1), QgsPointXY(5, 1)]
        )
    )

    next_from_start = tools.get_adjacent_vertex_at_endpoint(feat, QgsPointXY(0, 0))
    next_from_end = tools.get_adjacent_vertex_at_endpoint(feat, QgsPointXY(5, 1))

    assert next_from_start == QgsPointXY(0, 1)
    assert next_from_end == QgsPointXY(0, 1)
