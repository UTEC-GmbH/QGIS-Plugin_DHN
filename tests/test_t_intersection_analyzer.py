from unittest.mock import Mock

import pytest
from qgis.core import QgsFeature, QgsGeometry, QgsPointXY

from modules.constants import Numbers
from modules.t_intersection_analyzer import TIntersectionAnalyzer


def test_connecting_bend_is_offset_from_t_piece() -> None:
    analyzer = object.__new__(TIntersectionAnalyzer)
    connecting_pipe = QgsFeature()
    bend_direction = QgsPointXY(0, 2)
    analyzer.get_adjacent_vertex_at_endpoint = Mock(return_value=bend_direction)
    analyzer.calculate_angle = Mock(side_effect=[60.0, 130.0])
    analyzer.create_bend = Mock(return_value=1)

    created_count = analyzer._check_and_create_connecting_bend(
        QgsPointXY(0, 0),
        QgsPointXY(-2, 0),
        QgsPointXY(2, 0),
        connecting_pipe,
    )

    assert created_count == 1
    bend_point = analyzer.create_bend.call_args.args[0]
    assert bend_point.x() == pytest.approx(0)
    assert bend_point.y() == pytest.approx(Numbers.distance_t_bend)
    assert bend_point.distance(QgsPointXY(0, 0)) == pytest.approx(
        Numbers.distance_t_bend
    )
    assert analyzer.create_bend.call_args.args[1] == [connecting_pipe]


def test_t_bend_follows_bent_merged_pipe_geometry() -> None:
    analyzer = object.__new__(TIntersectionAnalyzer)
    # L-shaped merged pipe: starts at (0, 0), goes up to (0, 1), then right to (5, 1)
    connecting_pipe = QgsFeature()
    connecting_pipe.setGeometry(
        QgsGeometry.fromPolylineXY(
            [QgsPointXY(0, 0), QgsPointXY(0, 1), QgsPointXY(5, 1)]
        )
    )
    analyzer.create_bend = Mock(return_value=1)

    created_count = analyzer._create_t_bend(
        QgsPointXY(0, 0),
        QgsPointXY(0, 1),
        [connecting_pipe],
        30.0,
        "test",
    )

    assert created_count == 1
    bend_point = analyzer.create_bend.call_args.args[0]
    # Must lie on the first vertical segment (x == 0, y == 0.25), not off-line toward (5, 1)
    assert bend_point.x() == pytest.approx(0)
    assert bend_point.y() == pytest.approx(Numbers.distance_t_bend)
