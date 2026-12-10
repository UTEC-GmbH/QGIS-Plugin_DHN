from unittest.mock import Mock

from qgis.core import QgsGeometry, QgsPointXY

from modules.constants import (
    FittingType,
    NewLineLayerFields,
    NewPointLayerFields,
    PipeType,
)
from modules.graph_definitions import NetworkEdge, Node
from modules.network_numbering import NetworkNumberer


def _create_numberer(
    loads: list[object],
    pipes_by_point: dict[int, list[Mock]],
    include_load_field: bool = True,
) -> tuple[NetworkNumberer, Mock]:
    point_field_indices = {
        NewPointLayerFields.type.field_name: 0,
        NewPointLayerFields.designation.field_name: 1,
        NewPointLayerFields.notes.field_name: 2,
        NewPointLayerFields.load_heat.field_name: 3,
    }
    if not include_load_field:
        point_field_indices.pop(NewPointLayerFields.load_heat.field_name)
    pipe_field_indices = {
        NewLineLayerFields.type.field_name: 0,
        NewLineLayerFields.dim.field_name: 1,
    }

    point_layer = Mock()
    point_layer.fields.return_value.lookupField.side_effect = (
        lambda name: point_field_indices.get(name, -1)
    )
    provider = Mock()
    point_layer.dataProvider.return_value = provider
    house_connections = []
    for fid, load in enumerate(loads, 1):
        feature = Mock()
        attributes = {
            0: FittingType.HOUSE_CONN.translated,
            3: load,
        }
        feature.attribute.side_effect = attributes.get
        feature.id.return_value = fid
        feature.geometry.return_value = QgsGeometry.fromPointXY(
            QgsPointXY(fid, 0)
        )
        house_connections.append(feature)
    point_layer.getFeatures.return_value = house_connections

    pipe_layer = Mock()
    pipe_layer.fields.return_value.lookupField.side_effect = (
        lambda name: pipe_field_indices.get(name, -1)
    )

    numberer = object.__new__(NetworkNumberer)
    numberer.point_layer = point_layer
    numberer.pipe_layer = pipe_layer
    numberer._get_pipes_at_point = Mock(
        side_effect=lambda point: pipes_by_point.get(int(point.x()), [])
    )
    return numberer, provider


def _pipe(pipe_type: str, dimension: object) -> Mock:
    feature = Mock()
    feature.attribute.side_effect = {0: pipe_type, 1: dimension}.get
    return feature


def test_heating_plant_falls_back_to_largest_connecting_pipe_dimension() -> None:
    numberer, provider = _create_numberer(
        [None, "invalid"],
        {
            1: [_pipe(PipeType.CONN.translated, 32)],
            2: [
                _pipe(PipeType.CONN.translated, 65),
                _pipe(PipeType.MAIN.translated, 200),
            ],
        },
    )

    numberer._assign_heating_plant()

    assert provider.changeAttributeValues.call_args.args[0] == {
        2: {
            0: FittingType.HEAT.translated,
            1: "HZ",
        }
    }


def test_heating_plant_uses_largest_load_before_pipe_dimension() -> None:
    numberer, provider = _create_numberer(
        [500, 300],
        {
            1: [_pipe(PipeType.CONN.translated, 32)],
            2: [_pipe(PipeType.CONN.translated, 100)],
        },
    )

    numberer._assign_heating_plant()

    assert provider.changeAttributeValues.call_args.args[0] == {
        1: {
            0: FittingType.HEAT.translated,
            1: "HZ",
        }
    }
    numberer._get_pipes_at_point.assert_not_called()


def test_heating_plant_falls_back_when_load_field_is_missing() -> None:
    numberer, provider = _create_numberer(
        [None, None],
        {
            1: [_pipe(PipeType.CONN.translated, 32)],
            2: [_pipe(PipeType.CONN.translated, 65)],
        },
        include_load_field=False,
    )

    numberer._assign_heating_plant()

    assert provider.changeAttributeValues.call_args.args[0] == {
        2: {
            0: FittingType.HEAT.translated,
            1: "HZ",
        }
    }


def test_existing_heating_plant_takes_priority() -> None:
    numberer, provider = _create_numberer([500, 300], {})
    existing = numberer.point_layer.getFeatures.return_value[1]
    existing.attribute.side_effect = {
        0: FittingType.HEAT.translated,
        1: "HZ",
        3: 300,
    }.get

    feature_id = numberer._determine_heating_plant_feature_id()

    assert feature_id == 2
    numberer._assign_heating_plant(feature_id)
    assert provider.changeAttributeValues.call_args.args[0] == {
        2: {
            0: FittingType.HEAT.translated,
            1: "HZ",
        }
    }


def test_network_orientation_uses_explicit_root() -> None:
    numberer = object.__new__(NetworkNumberer)
    root = Node(0, 0)
    branch = Node(1, 0)
    endpoint = Node(2, 0)
    adjacency = {
        root: [NetworkEdge(1, branch)],
        branch: [NetworkEdge(1, root), NetworkEdge(2, endpoint)],
        endpoint: [NetworkEdge(2, branch)],
    }

    orientation = numberer._orient_network_by_depth(adjacency, root)

    assert orientation.root == root
    assert orientation.node_depth == {
        root: 0,
        branch: 1,
        endpoint: 2,
    }
