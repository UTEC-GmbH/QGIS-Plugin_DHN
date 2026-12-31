"""Module: network_numbering.py

This module contains the logic to number the network, assigning branches
and designations to pipes.
"""

from collections import deque
from typing import TYPE_CHECKING

from qgis.core import (
    QgsFeature,
    QgsFeatureRequest,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsSpatialIndex,
    QgsVectorLayer,
)

from .constants import (
    FittingType,
    Names,
    NewLineLayerFields,
    NewPointLayerFields,
    Numbers,
    PipeType,
)
from .graph_definitions import (
    BranchStart,
    InitializedBranch,
    MainPipeGraph,
    NetworkEdge,
    NetworkOrientation,
    Node,
    PipeInfo,
    TraversalContext,
)
from .logs_and_errors import log_debug, lvl, raise_runtime_error
from .vector_analysis_tools import VectorAnalysisTools

if TYPE_CHECKING:
    from qgis.core import QgsRectangle


class NetworkNumberer:
    """Classifies and numbers network branches."""

    def __init__(self, pipe_layer: QgsVectorLayer, point_layer: QgsVectorLayer) -> None:
        """Initialize the NetworkNumberer.

        Args:
            pipe_layer: The vector layer containing the pipe network.
            point_layer: The vector layer containing the point features (fittings).
        """
        self.pipe_layer: QgsVectorLayer = pipe_layer
        self.point_layer: QgsVectorLayer = point_layer
        # Build spatial index locally for pipe lookups
        self.pipe_index = QgsSpatialIndex(pipe_layer.getFeatures())

        self.heating_plant_fid: int | None = None

    def run(self) -> None:
        """Orchestrate the network numbering process.

        This method assigns branch numbers and unique designations to each pipe
        segment in the main network.
        """
        log_debug("Processing network numbering...")

        # 1. Build a graph of the main pipe network.
        main_graph: MainPipeGraph = self._build_main_pipe_graph()
        log_debug(
            f"Main pipe graph built: {len(main_graph.pipe_info)} pipes, "
            f"{len(main_graph.adjacency)} nodes."
        )
        if not main_graph.adjacency:
            return

        # 2. Orient the network by depth, starting from a root node.
        heating_plant_fid: int | None = self._determine_heating_plant_feature_id()
        self.heating_plant_fid = heating_plant_fid
        heating_plant_root: Node | None = None
        if heating_plant_fid is not None:
            heating_plant_feat: QgsFeature = self.point_layer.getFeature(
                heating_plant_fid
            )
            if heating_plant_feat.isValid():
                geometry = heating_plant_feat.geometry()
                if geometry and not geometry.isNull() and not geometry.isEmpty():
                    heating_plant_root = self._find_main_node_for_hc(
                        QgsPointXY(geometry.asPoint()),
                        main_graph.adjacency,
                    )

        orientation: NetworkOrientation = self._orient_network_by_depth(
            main_graph.adjacency,
            heating_plant_root,
        )
        log_debug(
            f"Network oriented from root {orientation.root} "
            f"(heating_plant_root={heating_plant_root}): "
            f"{len(orientation.node_depth)} reachable nodes."
        )

        # 3. Trace the main branches of the network.
        branches: list[tuple[Node, list[NetworkEdge]]] = self._trace_network_branches(
            main_graph.adjacency,
            main_graph.pipe_info,
            orientation.root,
            orientation.node_depth,
        )
        total_branch_edges = sum(len(edges) for _, edges in branches)
        log_debug(
            f"Traced {len(branches)} branches with {total_branch_edges} total edges."
        )

        # 4. Map house connections to their corresponding main network nodes.
        node_hcs: dict[Node, list[int]] = self._map_hcs_to_main_nodes(
            main_graph.adjacency
        )

        # 5. Apply the calculated branch and designation numbering to the layers.
        self._apply_numbering(branches, node_hcs, main_graph.adjacency)
        self._assign_heating_plant_conn_pipe(heating_plant_fid)
        self._populate_connected_pipe_designations()
        self._assign_heating_plant(heating_plant_fid)

        # 6. Populate downstream connected buildings (Hxxx-yyy) for Excel export.
        self._populate_connected_buildings(
            main_graph.adjacency,
            orientation.root,
            orientation.node_depth,
            node_hcs,
        )

    def _determine_heating_plant_feature_id(self) -> int | None:
        """Determine the heating plant feature before network numbering starts."""
        fields = self.point_layer.fields()
        idx_type = fields.lookupField(NewPointLayerFields.type.field_name)
        idx_desig = fields.lookupField(NewPointLayerFields.designation.field_name)
        idx_notes = fields.lookupField(NewPointLayerFields.notes.field_name)
        idx_load_heat = fields.lookupField(NewPointLayerFields.load_heat.field_name)

        if -1 in (idx_type, idx_desig, idx_notes):
            log_debug(
                "Could not assign heating plant: required fields missing.",
                level=lvl.Warning,
            )
            return None

        all_features = list(self.point_layer.getFeatures())

        heat_type = FittingType.HEAT.translated
        for feat in all_features:
            if feat.attribute(idx_type) == heat_type:
                return feat.id()

        house_conn_type = FittingType.HOUSE_CONN.translated
        best_fid: int | None = None
        max_load: float = -1.0
        max_dim: int | None = None

        house_connections = [
            feat for feat in all_features if feat.attribute(idx_type) == house_conn_type
        ]
        if idx_load_heat != -1:
            for feat in house_connections:
                load_val = feat.attribute(idx_load_heat)
                if load_val is None:
                    continue
                try:
                    numeric_load = float(load_val)
                except (TypeError, ValueError):
                    continue
                if numeric_load > max_load:
                    max_load = numeric_load
                    best_fid = feat.id()

        if best_fid is None:
            pipe_fields = self.pipe_layer.fields()
            idx_pipe_type = pipe_fields.lookupField(NewLineLayerFields.type.field_name)
            idx_pipe_dim = pipe_fields.lookupField(NewLineLayerFields.dim.field_name)
            if -1 in (idx_pipe_type, idx_pipe_dim):
                log_debug(
                    "Could not assign heating plant: "
                    "pipe type or dimension field missing.",
                    level=lvl.Warning,
                )
                return None

            conn_pipe_type = PipeType.CONN.translated
            for feat in house_connections:
                geometry = feat.geometry()
                if not geometry or geometry.isNull() or geometry.isEmpty():
                    continue
                hc_point = QgsPointXY(geometry.asPoint())
                for pipe in self._get_pipes_at_point(hc_point):
                    if pipe.attribute(idx_pipe_type) != conn_pipe_type:
                        continue
                    dim_val = pipe.attribute(idx_pipe_dim)
                    if dim_val is None:
                        continue
                    try:
                        numeric_dim = int(dim_val)
                    except (TypeError, ValueError):
                        continue
                    if max_dim is None or numeric_dim > max_dim:
                        max_dim = numeric_dim
                        best_fid = feat.id()

            if best_fid is None:
                log_debug(
                    "No house connection with a valid heat load or connecting pipe "
                    "dimension found for heating plant.",
                    level=lvl.Warning,
                )
                return None

        return best_fid

    def _assign_heating_plant(self, feature_id: int | None = None) -> None:
        """Assign the heating plant to the selected feature."""
        fields = self.point_layer.fields()
        idx_type = fields.lookupField(NewPointLayerFields.type.field_name)
        idx_desig = fields.lookupField(NewPointLayerFields.designation.field_name)
        idx_notes = fields.lookupField(NewPointLayerFields.notes.field_name)

        if -1 in (idx_type, idx_desig, idx_notes):
            log_debug(
                "Could not assign heating plant: required fields missing.",
                level=lvl.Warning,
            )
            return

        if feature_id is None:
            feature_id = self._determine_heating_plant_feature_id()
        if feature_id is None:
            return

        provider = self.point_layer.dataProvider()
        if provider is None:
            return

        provider.changeAttributeValues(
            {
                feature_id: {
                    idx_type: FittingType.HEAT.translated,
                    idx_desig: "HZ",
                }
            }
        )
        log_debug(f"Assigned feature {feature_id} as heating plant (HZ).")

    def _assign_heating_plant_conn_pipe(
        self,
        heating_plant_fid: int | None,
        designation: str = "a001-999",
        branch: str = "001",
    ) -> None:
        """Set the designation of the connecting pipe attached to the heating plant."""
        if heating_plant_fid is None:
            return

        hc_feat: QgsFeature = self.point_layer.getFeature(heating_plant_fid)
        if not hc_feat.isValid():
            return

        geometry = hc_feat.geometry()
        if not geometry or geometry.isNull() or geometry.isEmpty():
            return

        hp_point = QgsPointXY(geometry.asPoint())
        pipes = self._get_pipes_at_point(hp_point)

        pipe_fields = self.pipe_layer.fields()
        idx_type = pipe_fields.lookupField(NewLineLayerFields.type.field_name)
        idx_desig = pipe_fields.lookupField(NewLineLayerFields.designation.field_name)
        idx_branch = pipe_fields.lookupField(NewLineLayerFields.branch.field_name)
        if -1 in (idx_type, idx_desig, idx_branch):
            log_debug(
                """Could not assign heating plant pipe designation: 
                required fields missing.""",
                level=lvl.Warning,
            )
            return

        conn_type = PipeType.CONN.translated
        conn_pipes = [p for p in pipes if p.attribute(idx_type) == conn_type]
        if not conn_pipes:
            log_debug(
                f"No connecting pipe found at heating plant {heating_plant_fid}.",
                level=lvl.Warning,
            )
            return

        if not self.pipe_layer.isEditable() and not self.pipe_layer.startEditing():
            raise_runtime_error(
                "Failed to start editing the pipe layer for heating plant pipe."
            )

        for pipe in conn_pipes:
            self.pipe_layer.changeAttributeValue(pipe.id(), idx_desig, designation)
            self.pipe_layer.changeAttributeValue(pipe.id(), idx_branch, branch)

        if not self.pipe_layer.commitChanges():
            raise_runtime_error(
                "Failed to commit heating plant connecting pipe designation."
            )

    def _build_main_pipe_graph(self) -> MainPipeGraph:
        """Build a graph representation of the main pipe network.

        Returns:
            A MainPipeGraph object containing the adjacency list and pipe info.
        """
        adjacency_map: dict[Node, list[NetworkEdge]] = {}
        pipe_info: dict[int, PipeInfo] = {}

        fields: QgsFields = self.pipe_layer.fields()
        type_idx: int = fields.lookupField(NewLineLayerFields.type.field_name)
        dim_idx: int = fields.lookupField(NewLineLayerFields.dim.field_name)
        main_types: set[str] = {PipeType.MAIN.translated, PipeType.FORK.translated}

        for feat in self.pipe_layer.getFeatures():
            if feat.attribute(type_idx) not in main_types:
                continue

            endpoints: list[QgsPointXY] = VectorAnalysisTools.get_start_end_of_line(
                feat
            )
            if len(endpoints) != Numbers.min_points_line:
                continue

            fid = feat.id()
            node_1 = Node(round(endpoints[0].x(), 4), round(endpoints[0].y(), 4))
            node_2 = Node(round(endpoints[1].x(), 4), round(endpoints[1].y(), 4))
            adjacency_map.setdefault(node_1, []).append(NetworkEdge(fid, node_2))
            adjacency_map.setdefault(node_2, []).append(NetworkEdge(fid, node_1))

            dim_val = feat.attribute(dim_idx)
            try:
                dim: int = int(dim_val) if dim_val is not None else 0
            except (ValueError, TypeError):
                dim = 0

            if geom := feat.geometry():
                pipe_info[fid] = PipeInfo(dim=dim, length=geom.length())

        return MainPipeGraph(adjacency=adjacency_map, pipe_info=pipe_info)

    def _orient_network_by_depth(
        self,
        adjacency_map: dict[Node, list[NetworkEdge]],
        root: Node | None = None,
    ) -> NetworkOrientation:
        """Orient the network by calculating node depth via BFS from a root.

        Args:
            adjacency_map: The adjacency list of the graph.
            root: Optional main-network node to use as the network origin.

        Returns:
            A NetworkOrientation object containing the root node and depth map.
        """
        if root is None or root not in adjacency_map:
            root = max(adjacency_map, key=lambda n: len(adjacency_map[n]))
        node_depth: dict[Node, int] = {root: 0}
        queue: deque[Node] = deque([root])

        while queue:
            current_node: Node = queue.popleft()
            for edge in adjacency_map.get(current_node, []):
                if edge.neighbor not in node_depth:
                    node_depth[edge.neighbor] = node_depth[current_node] + 1
                    queue.append(edge.neighbor)

        return NetworkOrientation(root=root, node_depth=node_depth)

    def _trace_network_branches(
        self,
        adjacency_map: dict[Node, list[NetworkEdge]],
        pipe_info: dict[int, PipeInfo],
        root: Node,
        node_depth: dict[Node, int],
    ) -> list[tuple[Node, list[NetworkEdge]]]:
        """Trace the main branches of the network.

        Args:
            adjacency_map: The adjacency list of the network graph.
            pipe_info: A dictionary containing information about pipes.
            root: The root node of the network.
            node_depth: A dictionary mapping nodes to their depth.

        Returns:
            A list of tuples, each containing a start Node and a list of NetworkEdges
            representing a branch.
        """
        branches: list[tuple[Node, list[NetworkEdge]]] = []
        visited_pipes: set[int] = set()
        branch_queue: deque[BranchStart] = deque([BranchStart(root, None)])

        context = TraversalContext(
            adj=adjacency_map,
            pipe_info=pipe_info,
            node_depth=node_depth,
            visited_pipes=visited_pipes,
            branch_queue=branch_queue,
        )

        while branch_queue:
            branch_start: BranchStart = branch_queue.popleft()

            initialized: InitializedBranch = self._initialize_branch(
                branch_start, context
            )
            current_branch: list[NetworkEdge] = initialized.branch_segments
            curr_node: Node = initialized.current_node

            if branch_start.first_pipe_id is not None and not current_branch:
                continue

            self._extend_branch(current_branch, curr_node, context)

            if current_branch:
                branches.append((branch_start.node, current_branch))

        return branches

    def _initialize_branch(
        self,
        branch_start: BranchStart,
        context: TraversalContext,
    ) -> InitializedBranch:
        """Initialize a new branch segment.

        Args:
            branch_start: The starting configuration for the branch.
            context: The traversal context.

        Returns:
            An InitializedBranch object containing the branch segments and current node.
        """
        current_branch: list[NetworkEdge] = []
        curr_node: Node = branch_start.node

        if branch_start.first_pipe_id is not None and (
            edge := next(
                (
                    edge_candidate
                    for edge_candidate in context.adj.get(curr_node, [])
                    if edge_candidate.pipe_id == branch_start.first_pipe_id
                ),
                None,
            )
        ):
            current_branch.append(edge)
            context.visited_pipes.add(edge.pipe_id)
            curr_node = edge.neighbor

        return InitializedBranch(branch_segments=current_branch, current_node=curr_node)

    def _extend_branch(
        self,
        current_branch: list[NetworkEdge],
        start_node: Node,
        context: TraversalContext,
    ) -> None:
        """Extend the branch along the main path and queue side branches.

        Args:
            current_branch: The list of edges currently in the branch.
            start_node: The node to start extending from.
            context: The traversal context.
        """
        curr_node: Node = start_node
        is_first_step = True
        while True:
            candidates: list[NetworkEdge] = self._get_sorted_candidates(
                curr_node, context
            )

            if not candidates:
                break

            """Gabelung nach dem Startknoten: aktuellen Strang beenden und
            alle unbesuchten Kandidaten als eigene Folge-Stränge einreihen."""
            is_fork_node = len(context.adj.get(curr_node, [])) >= Numbers.min_fork
            if not is_first_step and is_fork_node:
                for edge in candidates:
                    context.branch_queue.append(BranchStart(curr_node, edge.pipe_id))
                break

            is_first_step = False

            best_edge: NetworkEdge = candidates[0]
            current_branch.append(best_edge)
            context.visited_pipes.add(best_edge.pipe_id)

            for other_edge in candidates[1:]:
                context.branch_queue.append(BranchStart(curr_node, other_edge.pipe_id))

            curr_node = best_edge.neighbor

    def _get_sorted_candidates(
        self,
        node: Node,
        context: TraversalContext,
    ) -> list[NetworkEdge]:
        """Get valid outgoing pipes sorted by dimension and length.

        Args:
            node: The current node.
            context: The traversal context.

        Returns:
            A list of NetworkEdge candidates sorted by dimension and length.
        """
        current_depth: int = context.node_depth.get(node, 0)

        # Heuristic: Don't go "backwards" against the depth-first orientation
        candidates: list[NetworkEdge] = [
            edge
            for edge in context.adj.get(node, [])
            if edge.pipe_id not in context.visited_pipes
            and context.node_depth.get(edge.neighbor, 0) >= current_depth
        ]

        candidates.sort(
            key=lambda edge_item: (
                context.pipe_info[edge_item.pipe_id].dim,
                context.pipe_info[edge_item.pipe_id].length,
            ),
            reverse=True,
        )
        return candidates

    def _map_hcs_to_main_nodes(
        self, adjacency_map: dict[Node, list[NetworkEdge]]
    ) -> dict[Node, list[int]]:
        """Map house connection points to their corresponding main network nodes.

        Args:
            adjacency_map: The adjacency list of the main network.

        Returns:
            A dictionary mapping main network nodes to lists of house connection
            feature IDs.
        """
        node_hcs: dict[Node, list[int]] = {}
        hc_req: QgsFeatureRequest = QgsFeatureRequest().setFilterExpression(
            f'"{NewPointLayerFields.type.field_name}" = '
            f"'{FittingType.HOUSE_CONN.translated}'"
        )

        for hc_feat in self.point_layer.getFeatures(hc_req):
            if not (geom := hc_feat.geometry()):
                continue
            hc_pt = geom.asPoint()
            # Trace from the HC point to find the main node it connects to
            if main_node := self._find_main_node_for_hc(hc_pt, adjacency_map):
                node_hcs.setdefault(main_node, []).append(hc_feat.id())

        return node_hcs

    def _build_downstream_tree(
        self,
        adjacency_map: dict[Node, list[NetworkEdge]],
        root: Node,
        node_depth: dict[Node, int],
    ) -> tuple[
        dict[Node, tuple[Node, int] | None],
        dict[Node, list[tuple[Node, int]]],
        list[Node],
    ]:
        """Build a directed spanning tree from root and return post-order nodes."""
        parent_edge: dict[Node, tuple[Node, int] | None] = {root: None}
        children: dict[Node, list[tuple[Node, int]]] = {root: []}
        visited_pipes: set[int] = set()
        bfs_queue: deque[Node] = deque([root])
        discovery_order: list[Node] = [root]

        while bfs_queue:
            curr = bfs_queue.popleft()
            curr_depth = node_depth.get(curr, 0)
            for edge in adjacency_map.get(curr, []):
                if edge.pipe_id in visited_pipes:
                    continue
                nxt = edge.neighbor
                if (
                    nxt not in parent_edge
                    and node_depth.get(nxt, curr_depth + 1) > curr_depth
                ):
                    visited_pipes.add(edge.pipe_id)
                    parent_edge[nxt] = (curr, edge.pipe_id)
                    children.setdefault(curr, []).append((nxt, edge.pipe_id))
                    children.setdefault(nxt, [])
                    bfs_queue.append(nxt)
                    discovery_order.append(nxt)

        return parent_edge, children, list(reversed(discovery_order))

    def _populate_connected_buildings(
        self,
        adjacency_map: dict[Node, list[NetworkEdge]],
        root: Node,
        node_depth: dict[Node, int],
        node_hcs: dict[Node, list[int]],
    ) -> None:
        """Populate NewLineLayerFields.conn_buildings with downstream HC designations."""
        pipe_fields = self.pipe_layer.fields()
        idx_conn_buildings = pipe_fields.lookupField(
            NewLineLayerFields.conn_buildings.field_name
        )
        idx_pipe_type = pipe_fields.lookupField(NewLineLayerFields.type.field_name)
        idx_pipe_desig = pipe_fields.lookupField(
            NewLineLayerFields.designation.field_name
        )
        idx_pt_desig = self.point_layer.fields().lookupField(
            NewPointLayerFields.designation.field_name
        )
        if -1 in (idx_conn_buildings, idx_pipe_type, idx_pipe_desig, idx_pt_desig):
            log_debug(
                "Could not populate connected buildings: required fields missing.",
                level=lvl.Warning,
            )
            return

        # HC-Bezeichnungen (Hxxx-yyy) nach Feature-ID laden (ohne Heizzentrale)
        hc_designations: dict[int, str] = {}
        for hc_fids in node_hcs.values():
            for hc_fid in hc_fids:
                if hc_fid == self.heating_plant_fid:
                    continue
                feat = self.point_layer.getFeature(hc_fid)
                if not feat.isValid():
                    continue
                desig = str(feat.attribute(idx_pt_desig) or "").strip()
                if desig:
                    hc_designations[hc_fid] = desig

        parent_edge, children, post_order = self._build_downstream_tree(
            adjacency_map, root, node_depth
        )

        node_buildings: dict[Node, set[str]] = {}
        for node, hc_fids in node_hcs.items():
            names = {hc_designations[fid] for fid in hc_fids if fid in hc_designations}
            if names:
                node_buildings[node] = names

        all_buildings: list[str] = sorted(set(hc_designations.values()))

        # 1. Teilbaum-Gebäude von den Blättern zur Wurzel (HZ) aufsummieren
        subtree_buildings: dict[Node, set[str]] = {
            node: set(buildings) for node, buildings in node_buildings.items()
        }
        for node in post_order:
            parent_info = parent_edge.get(node)
            if parent_info is None:
                continue
            parent_node, _ = parent_info
            subtree_buildings.setdefault(parent_node, set()).update(
                subtree_buildings.get(node, ())
            )

        # 2. Jeder Haupt-/Gabelungsleitung (u -> v) die Gebäude des Unterbaums von v geben
        pipe_buildings: dict[int, set[str]] = {}
        for parent_node, child_edges in children.items():
            for child_node, pipe_id in child_edges:
                pipe_buildings.setdefault(pipe_id, set()).update(
                    subtree_buildings.get(child_node, ())
                )

        # 3. Schreiben (inkl. Sonderfall a001-999 = gesamtes Netz)
        if not self.pipe_layer.isEditable() and not self.pipe_layer.startEditing():
            raise_runtime_error(
                "Failed to start editing pipe_layer for connected buildings."
            )

        conn_type = PipeType.CONN.translated
        for pipe in self.pipe_layer.getFeatures():
            fid = pipe.id()
            pipe_type = pipe.attribute(idx_pipe_type)
            desig = str(pipe.attribute(idx_pipe_desig) or "").strip()

            if desig == "a001-999":
                buildings = all_buildings
            elif pipe_type == conn_type:
                buildings = (
                    [f"H{desig[1:]}"]
                    if desig.startswith("a") and len(desig) > 1
                    else []
                )
            else:
                buildings = sorted(pipe_buildings.get(fid, ()))

            value = Names.separator.join(buildings) if buildings else None
            self.pipe_layer.changeAttributeValue(fid, idx_conn_buildings, value)

        if not self.pipe_layer.commitChanges():
            raise_runtime_error("Failed to commit connected buildings to pipe_layer.")

    def _apply_numbering(
        self,
        branches: list[tuple[Node, list[NetworkEdge]]],
        node_hcs: dict[Node, list[int]],
        adjacency_map: dict[Node, list[NetworkEdge]],
    ) -> None:
        """Apply branch and designation numbering to pipe and point layers.

        Args:
            branches: A list of branches, where each branch is a tuple of
                (start_node, list of edges).
            node_hcs: A dictionary mapping nodes to connected house connections.
            adjacency_map: The adjacency list of the main network.
        """
        pipe_fields: QgsFields = self.pipe_layer.fields()
        idx_desig_pipe: int = pipe_fields.lookupField(
            NewLineLayerFields.designation.field_name
        )
        idx_branch_pipe: int = pipe_fields.lookupField(
            NewLineLayerFields.branch.field_name
        )
        idx_type_pipe: int = pipe_fields.lookupField(NewLineLayerFields.type.field_name)

        idx_desig_pt: int = self.point_layer.fields().lookupField(
            NewPointLayerFields.designation.field_name
        )

        self.pipe_layer.startEditing()
        self.point_layer.startEditing()
        assigned_hcs: set[int] = set()

        for index, (start_node, branch_pipes) in enumerate(branches, 1):
            branch_id: str = f"{index:03d}"

            # Build list of (edge, u, v) to allow checking both nodes later
            annotated_edges: list[tuple[NetworkEdge, Node, Node]] = []
            curr_node = start_node
            for edge in branch_pipes:
                annotated_edges.append((edge, curr_node, edge.neighbor))
                curr_node = edge.neighbor

            counter = 1
            hc_counter = 1

            # Iterate in reverse to start numbering from the tip
            for edge, node_start, node_end in reversed(annotated_edges):
                degree_start = len(adjacency_map.get(node_start, []))
                degree_end = len(adjacency_map.get(node_end, []))
                is_fork = (
                    degree_start >= Numbers.min_fork or degree_end >= Numbers.min_fork
                )

                self.pipe_layer.changeAttributeValue(
                    edge.pipe_id, idx_branch_pipe, branch_id
                )

                pipe_designation = ""

                # Check for HCs at the end of the segment (v)
                hcs = [
                    hc_fid
                    for hc_fid in node_hcs.get(node_end, [])
                    if hc_fid not in assigned_hcs
                ]
                if hcs:
                    hcs.sort(key=self._get_conn_pipe_length, reverse=True)

                    for hc_fid in hcs:
                        assigned_hcs.add(hc_fid)
                        hc_num_str: str = f"{branch_id}-{hc_counter:03d}"
                        self.point_layer.changeAttributeValue(
                            hc_fid, idx_desig_pt, f"H{hc_num_str}"
                        )
                        self._update_conn_pipe_name(hc_fid, f"a{hc_num_str}", branch_id)
                        hc_counter += 1

                        num_str: str = f"{branch_id}-{counter:03d}"
                        pipe_designation = f"v{num_str}"

                    counter += 1
                else:
                    num_str = f"{branch_id}-{counter:03d}"
                    pipe_designation = f"g{num_str}"
                    counter += 1

                # Apply fork overrides (all pipes connected to a fork start with 'g')
                if is_fork:
                    pipe_designation = f"g{pipe_designation[1:]}"
                    self.pipe_layer.changeAttributeValue(
                        edge.pipe_id, idx_type_pipe, PipeType.FORK.translated
                    )
                else:
                    self.pipe_layer.changeAttributeValue(
                        edge.pipe_id, idx_type_pipe, PipeType.MAIN.translated
                    )

                self.pipe_layer.changeAttributeValue(
                    edge.pipe_id, idx_desig_pipe, pipe_designation
                )

            # The root node has no upstream pipe, so its HCs are not visited as
            # the end node of an edge. Assign them to the first branch instead.
            if index == 1:
                root_hcs = [
                    hc_fid
                    for hc_fid in node_hcs.get(start_node, [])
                    if hc_fid not in assigned_hcs and hc_fid != self.heating_plant_fid
                ]
                if root_hcs:
                    root_hcs.sort(key=self._get_conn_pipe_length, reverse=True)

                    for hc_fid in root_hcs:
                        assigned_hcs.add(hc_fid)
                        hc_num_str = f"{branch_id}-{hc_counter:03d}"
                        self.point_layer.changeAttributeValue(
                            hc_fid, idx_desig_pt, f"H{hc_num_str}"
                        )
                        self._update_conn_pipe_name(hc_fid, f"a{hc_num_str}", branch_id)
                        hc_counter += 1

        self.pipe_layer.commitChanges()
        self.point_layer.commitChanges()

    def _populate_connected_pipe_designations(self) -> None:
        """Store the designations of pipes associated with each point."""
        connected_fid_idx: int = self.point_layer.fields().lookupField(
            NewPointLayerFields.connected_fid.field_name
        )
        connected_idx: int = self.point_layer.fields().lookupField(
            NewPointLayerFields.connected.field_name
        )
        point_type_idx: int = self.point_layer.fields().lookupField(
            NewPointLayerFields.type.field_name
        )
        point_dim_idx: int = self.point_layer.fields().lookupField(
            NewPointLayerFields.dim_1.field_name
        )
        point_designation_idx: int = self.point_layer.fields().lookupField(
            NewPointLayerFields.designation.field_name
        )
        designation_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.designation.field_name
        )
        pipe_type_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.type.field_name
        )
        pipe_dim_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.dim.field_name
        )
        org_id_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.org_id.field_name
        )
        notes_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.notes.field_name
        )

        if (
            connected_fid_idx == -1
            or connected_idx == -1
            or point_type_idx == -1
            or point_dim_idx == -1
            or point_designation_idx == -1
            or designation_idx == -1
            or pipe_type_idx == -1
            or pipe_dim_idx == -1
            or org_id_idx == -1
            or notes_idx == -1
        ):
            raise_runtime_error(
                "Could not find connected-pipe fields in result layers."
            )

        fitting_prefixes: dict[str, str] = {
            FittingType.BEND.translated: "B",
            FittingType.REDUCER.translated: "R",
            FittingType.T_PIECE.translated: "T",
            FittingType.QUESTIONABLE.translated: "F",
        }

        if not self.point_layer.isEditable() and not self.point_layer.startEditing():
            raise_runtime_error(
                "Failed to start editing the point layer "
                "for connected-pipe designations."
            )

        conn_pipe_type = PipeType.CONN.translated
        fitting_counts: dict[tuple[str, str], int] = {}

        for point_feature in sorted(
            self.point_layer.getFeatures(),
            key=lambda feature: feature.id(),
        ):
            geometry: QgsGeometry = point_feature.geometry()
            if not geometry or geometry.isNull() or geometry.isEmpty():
                continue

            fitting_type = point_feature.attribute(point_type_idx)
            pipes_at_point: list[QgsFeature] = self._get_pipes_at_point(
                QgsPointXY(geometry.asPoint())
            )

            if fitting_type == FittingType.BEND.translated:
                connected_value = point_feature.attribute(connected_fid_idx)
                connected_fids: set[str] = {
                    connected_fid.strip()
                    for connected_fid in str(connected_value or "").split(
                        Names.separator
                    )
                    if connected_fid.strip()
                }

                matching_pipes: list[QgsFeature] = [
                    pipe
                    for pipe in pipes_at_point
                    if connected_fids.intersection(
                        self._get_pipe_original_ids(pipe, org_id_idx, notes_idx)
                    )
                ]

                bend_dim = point_feature.attribute(point_dim_idx)
                same_dim_pipes: list[QgsFeature] = [
                    pipe
                    for pipe in matching_pipes
                    if bend_dim is not None and pipe.attribute(pipe_dim_idx) == bend_dim
                ]

                if same_dim_pipes:
                    matching_pipes = same_dim_pipes

                connected_pipes: list[QgsFeature] = (
                    [
                        min(
                            matching_pipes,
                            key=lambda pipe: str(pipe.attribute(designation_idx) or ""),
                        )
                    ]
                    if matching_pipes
                    else []
                )
            else:
                connected_pipes = pipes_at_point

            designations: list[str] = sorted(
                {
                    str(designation)
                    for pipe in connected_pipes
                    if (designation := pipe.attribute(designation_idx))
                }
            )

            self.point_layer.changeAttributeValue(
                point_feature.id(),
                connected_idx,
                Names.separator.join(designations),
            )

            prefix = fitting_prefixes.get(fitting_type)

            if prefix:
                numbered_designations: list[tuple[int, int, str]] = []
                branches_at_point: set[int] = set()

                for pipe in connected_pipes:
                    designation = pipe.attribute(designation_idx)
                    if not designation:
                        continue

                    designation_str = str(designation)
                    branch, separator, number = designation_str[1:].partition("-")

                    if separator and branch.isdecimal() and number.isdecimal():
                        branch_int = int(branch)

                        numbered_designations.append(
                            (branch_int, int(number), designation_str)
                        )

                        if (
                            pipe_type_idx == -1
                            or pipe.attribute(pipe_type_idx) != conn_pipe_type
                        ):
                            branches_at_point.add(branch_int)

                if numbered_designations:
                    lowest_designation = min(numbered_designations)[2]

                    is_branch_fork = (
                        fitting_type == FittingType.T_PIECE.translated
                        and len(branches_at_point) > 1
                    )

                    if is_branch_fork:
                        branch_chain = "-".join(
                            f"{b:03d}" for b in sorted(branches_at_point)
                        )
                        fitting_designation = f"{prefix}{branch_chain}"

                    elif fitting_type == FittingType.T_PIECE.translated:
                        conn_codes = sorted(
                            {
                                desig[1:]
                                for pipe in pipes_at_point
                                if pipe_type_idx != -1
                                and pipe.attribute(pipe_type_idx) == conn_pipe_type
                                and (
                                    desig := str(
                                        pipe.attribute(designation_idx) or ""
                                    ).strip()
                                ).startswith("a")
                                and desig != "a001-999"
                            }
                        )

                        fitting_designation = (
                            f"T{conn_codes[0]}"
                            if conn_codes
                            else f"{prefix}{lowest_designation[1:]}"
                        )

                    elif fitting_type in (
                        FittingType.BEND.translated,
                        FittingType.REDUCER.translated,
                    ):
                        count_key = (prefix, lowest_designation)
                        fitting_number = fitting_counts.get(count_key, 0) + 1
                        fitting_counts[count_key] = fitting_number

                        fitting_designation = (
                            f"{prefix}{lowest_designation}-{fitting_number:02d}"
                        )

                    else:
                        fitting_designation = f"{prefix}{lowest_designation[1:]}"

                    self.point_layer.changeAttributeValue(
                        point_feature.id(),
                        point_designation_idx,
                        fitting_designation,
                    )

        if not self.point_layer.commitChanges():
            raise_runtime_error(
                "Failed to commit connected-pipe designations to the point layer."
            )

    @staticmethod
    def _get_pipe_original_ids(
        pipe: QgsFeature, org_id_idx: int, notes_idx: int
    ) -> set[str]:
        """Return source IDs represented by a result pipe, including merged IDs."""
        original_ids: set[str] = set()
        org_id = pipe.attribute(org_id_idx)
        if org_id is not None:
            original_ids.add(str(org_id))

        notes = str(pipe.attribute(notes_idx) or "")
        marker = "Merger of Original IDs: ["
        merged_ids = notes.partition(marker)[2].partition("]")[0]
        original_ids.update(
            original_id.strip()
            for original_id in merged_ids.split(",")
            if original_id.strip()
        )
        return original_ids

    def _get_conn_pipe_length(self, house_connection_fid: int) -> float:
        """Get the length of the connecting pipe for a given HC.

        Args:
            house_connection_fid: The feature ID of the house connection.

        Returns:
            The length of the connecting pipe, or 0.0 if not found.
        """
        hc_feat: QgsFeature = self.point_layer.getFeature(house_connection_fid)
        if not hc_feat.isValid():
            return 0.0

        hc_pt: QgsPointXY = hc_feat.geometry().asPoint()
        pipes: list[QgsFeature] = self._get_pipes_at_point(hc_pt)
        conn_type = PipeType.CONN.translated
        type_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.type.field_name
        )

        for pipe in pipes:
            if (pipe.attribute(type_idx) == conn_type) and (geom := pipe.geometry()):
                return geom.length()
        return 0.0

    def _find_main_node_for_hc(
        self,
        house_connection_point: QgsPointXY,
        adjacency_map: dict[Node, list[NetworkEdge]],
    ) -> Node | None:
        """Find the main pipe node connected to a house connection point.

        Args:
            house_connection_point: The geometry point of the house connection.
            adjacency_map: The adjacency list of the network.

        Returns:
            The connected Node if found, otherwise None.
        """
        key = Node(
            round(house_connection_point.x(), 4), round(house_connection_point.y(), 4)
        )
        if key in adjacency_map:
            return key

        pipes: list[QgsFeature] = self._get_pipes_at_point(house_connection_point)
        conn_type = PipeType.CONN.translated
        type_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.type.field_name
        )

        for pipe in pipes:
            if pipe.attribute(type_idx) == conn_type:
                endpoints: list[QgsPointXY] = VectorAnalysisTools.get_start_end_of_line(
                    pipe
                )
                for p in endpoints:
                    node_key = Node(round(p.x(), 4), round(p.y(), 4))
                    if node_key in adjacency_map:
                        return node_key
        return None

    def _update_conn_pipe_name(
        self, house_connection_fid: int, name: str, branch: str
    ) -> None:
        """Update the designation of the connection pipe(s) for a given HC.

        Args:
            house_connection_fid: The feature ID of the house connection.
            name: The new designation name.
            branch: The branch ID.
        """
        hc_feat: QgsFeature = self.point_layer.getFeature(house_connection_fid)
        if not hc_feat.isValid():
            return

        hc_pt: QgsPointXY = hc_feat.geometry().asPoint()
        pipes: list[QgsFeature] = self._get_pipes_at_point(hc_pt)
        conn_type = PipeType.CONN.translated
        type_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.type.field_name
        )
        desig_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.designation.field_name
        )
        branch_idx: int = self.pipe_layer.fields().lookupField(
            NewLineLayerFields.branch.field_name
        )

        for pipe in pipes:
            if pipe.attribute(type_idx) == conn_type:
                self.pipe_layer.changeAttributeValue(pipe.id(), desig_idx, name)
                self.pipe_layer.changeAttributeValue(pipe.id(), branch_idx, branch)

    def _get_pipes_at_point(self, point: QgsPointXY) -> list[QgsFeature]:
        """Find pipes intersecting a point within a small search radius.

        Args:
            point: The center point for the search.

        Returns:
            A list of pipe features that intersect the search buffer.
        """
        search_geom: QgsGeometry = QgsGeometry.fromPointXY(point).buffer(
            Numbers.search_radius, 5
        )
        rect: QgsRectangle = search_geom.boundingBox()

        candidate_ids: list[int] = self.pipe_index.intersects(rect)
        return [
            feat
            for fid in candidate_ids
            if (feat := self.pipe_layer.getFeature(fid))
            and feat.geometry().intersects(search_geom)
        ]
