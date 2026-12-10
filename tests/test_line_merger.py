from qgis.core import (
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsSpatialIndex,
    QgsVectorLayer,
)

from modules.graph_definitions import Node
from modules.line_merger import LineMerger


def test_split_point_near_existing_vertex_does_not_create_zero_length_edge() -> None:
    merger = LineMerger(None)
    split_point = QgsPointXY(1.00001, 0)
    split_feature = QgsFeature()
    split_feature.setId(1)
    split_feature.setGeometry(QgsGeometry.fromPointXY(split_point))
    split_point_index = QgsSpatialIndex()
    split_point_index.addFeature(split_feature)
    split_point_geoms = {split_feature.id(): split_point}
    part_points = [QgsPointXY(0, 0), QgsPointXY(1, 0), QgsPointXY(2, 0)]

    modified_points = merger._inject_split_points_into_part(
        part_points, split_point_index, split_point_geoms
    )
    segments = merger._split_part_at_points(modified_points, {Node(1, 0)})

    assert len(segments) == 2
    assert all(
        Node(round(segment[0].x(), 4), round(segment[0].y(), 4))
        != Node(round(segment[-1].x(), 4), round(segment[-1].y(), 4))
        for segment in segments
    )


def test_repeated_vertex_at_split_point_does_not_create_zero_length_edge() -> None:
    merger = LineMerger(None)
    split_point = QgsPointXY(0, 0)
    source_layer = QgsVectorLayer("LineString", "source", "memory")
    source_feature = QgsFeature()
    source_feature.setGeometry(
        QgsGeometry.fromPolylineXY(
            [split_point, split_point, QgsPointXY(1, 0)]
        )
    )
    source_layer.dataProvider().addFeature(source_feature)

    graph = merger._build_graph(
        source_layer,
        {Node(0, 0)},
        {},
        QgsSpatialIndex(),
    )

    assert len(graph.edges) == 1
    edge = next(iter(graph.edges.values()))
    assert edge.start_node != edge.end_node
