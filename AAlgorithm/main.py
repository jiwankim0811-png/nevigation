"""
Cartographic A* Lab — 네비게이션 거점 도로망 A*(에이스타) 최단 경로 시각화 백엔드 서버

주요 기능:
1. 주요 거점(교차로·지점)과 도로 구간(가중치) 그래프에 대해 A* 최단 경로 알고리즘 수행
   - 평가 함수: f(n) = g(n) + h(n)
   - 지원 휴리스틱: 유클리드 거리(euclidean), 맨해튼 거리(manhattan),
                    체비쇼프 거리(chebyshev), Dijkstra 비교용 h=0(zero)
2. 단계(Step)별 상태 스냅샷 및 비용 히스토그램 데이터 생성:
   - 현재 확장 거점(current_node) 및 선택 간선(selected_edge)
   - 열린 목록(open_set - f(n) 오름차순 우선순위 큐), 닫힌 목록(closed_set / visited)
   - 거점별 비용 배열(cost_histogram: g(n), h(n), f(n), parent, 상태, 갱신 여부)
   - 현재 누적 경로 비용(total_cost), 후보 간선(candidate_edges), 확정/현재 경로(path_nodes, path_edges)
3. 메타데이터 제공:
   - 단계별 실제 실행 소요 시간(elapsed_ms, step_elapsed_ms)
   - 누적 연산 횟수(operations) 및 시간 복잡도(O(E log V) / 최악 O(V²)) 진행 상태
   - 동일 도로망 기준 휴리스틱별 효율 비교(유클리드 vs 맨해튼 vs 체비쇼프 vs Dijkstra)
4. Pydantic v2 입력값 검증, GAS 출처 CORS 설정, Cloud Run 배포 호환
"""

from __future__ import annotations

import heapq
import math
import os
import random
import time
from typing import Dict, List, Literal, Optional, Tuple

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator, model_validator


# =============================================================================
# 1. FastAPI 앱 초기화 및 CORS 설정
# =============================================================================

app = FastAPI(
    title="Cartographic A* Lab Navigation API",
    description="A* 알고리즘 기반 네비게이션 거점 도로망 최단 경로 탐색 및 단계별 히스토그램 시각화 API",
    version="1.0.0",
)

# Google Apps Script 웹앱 출처 및 로컬 테스트 환경 CORS 허용
ALLOWED_ORIGINS = [
    "https://script.google.com",
    "https://script.googleusercontent.com",
    "http://localhost:3000",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=r"^https://.*\.googleusercontent\.com$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 기본 좌표-비용 환산 기준 (SVG 900x360 좌표에서 65px ≈ 1.0 기본 거리 단위)
DEFAULT_COORD_SCALE = 65.0

HeuristicType = Literal["euclidean", "manhattan", "chebyshev", "zero"]

HEURISTIC_LABELS: Dict[str, str] = {
    "euclidean": "유클리드 거리 (직선)",
    "manhattan": "맨해튼 거리 (격자)",
    "chebyshev": "체비쇼프 거리 (대각)",
    "zero": "Dijkstra 비교 (h=0)",
}


# =============================================================================
# 2. Pydantic 요청 스키마 및 입력값 검증
# =============================================================================


class NodeInput(BaseModel):
    """네비게이션 거점(교차로·지점) 입력 모델"""

    id: str = Field(..., min_length=1, max_length=32, description="거점 고유 ID (예: V0)")
    label: Optional[str] = Field(None, max_length=48, description="거점 표시명 (예: 시청 교차로)")
    zone: Optional[str] = Field(None, max_length=48, description="도로망 권역 라벨")
    x: Optional[float] = Field(None, ge=0.0, le=900.0, description="선택적 SVG X 좌표 (0~900)")
    y: Optional[float] = Field(None, ge=0.0, le=360.0, description="선택적 SVG Y 좌표 (0~360)")

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        """거점 ID 앞뒤 공백 제거 및 빈 값 검증"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("거점 ID는 비어 있을 수 없습니다.")
        return cleaned

    @field_validator("label", "zone")
    @classmethod
    def clean_optional_text(cls, value: Optional[str]) -> Optional[str]:
        """선택적 문자열 공백 정리"""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class EdgeInput(BaseModel):
    """무방향 도로 구간(간선) 입력 모델"""

    u: str = Field(..., min_length=1, max_length=32, description="출발 측 거점 ID")
    v: str = Field(..., min_length=1, max_length=32, description="도착 측 거점 ID")
    weight: float = Field(..., gt=0.0, le=1_000_000.0, description="도로 이동 비용(거리 km 또는 시간 분, 0 초과)")

    @field_validator("u", "v")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        """간선 양 끝 거점 ID 공백 정리"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("간선의 거점 ID는 비어 있을 수 없습니다.")
        return cleaned

    @field_validator("weight")
    @classmethod
    def validate_finite_weight(cls, value: float) -> float:
        """도로 가중치가 유한한 양수인지 확인"""
        if not math.isfinite(value) or value <= 0:
            raise ValueError("도로 가중치는 0보다 큰 유한한 숫자여야 합니다.")
        return round(float(value), 2)

    @model_validator(mode="after")
    def validate_no_self_loop(self) -> "EdgeInput":
        """자기 자신으로 돌아오는 루프 간선 금지"""
        if self.u == self.v:
            raise ValueError(f"자기 루프 도로는 허용되지 않습니다: {self.u} - {self.v}")
        return self


class AStarRequest(BaseModel):
    """A* 최단 경로 탐색 실행 요청 모델"""

    nodes: List[NodeInput] = Field(..., min_length=2, max_length=30, description="거점 목록 (2~30개)")
    edges: List[EdgeInput] = Field(..., min_length=1, max_length=300, description="도로 간선 목록 (1개 이상)")
    start_node: str = Field(..., min_length=1, max_length=32, description="출발 거점 ID (Start)")
    goal_node: str = Field(..., min_length=1, max_length=32, description="목적지 거점 ID (Goal)")
    heuristic: HeuristicType = Field(
        default="euclidean",
        description="휴리스틱 함수 종류: euclidean, manhattan, chebyshev, zero",
    )
    unit: str = Field(default="km", max_length=12, description="도로 비용 단위 (예: km, 분)")

    @field_validator("start_node", "goal_node")
    @classmethod
    def clean_endpoint_node(cls, value: str) -> str:
        """출발지/목적지 거점 ID 공백 제거"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("출발지 및 목적지 거점 ID를 입력해 주세요.")
        return cleaned

    @model_validator(mode="after")
    def validate_graph_integrity(self) -> "AStarRequest":
        """그래프 무결성 검증: 중복 거점, 미등록 간선 정점, 중복 간선, 출발/목적지 유효성"""
        node_ids: List[str] = []
        seen_nodes = set()
        for node in self.nodes:
            if node.id in seen_nodes:
                raise ValueError(f"중복된 거점 ID가 있습니다: '{node.id}'")
            seen_nodes.add(node.id)
            node_ids.append(node.id)

        if self.start_node not in seen_nodes:
            raise ValueError(
                f"출발 거점 '{self.start_node}'이(가) 거점 목록({', '.join(node_ids)})에 존재하지 않습니다."
            )
        if self.goal_node not in seen_nodes:
            raise ValueError(
                f"목적지 거점 '{self.goal_node}'이(가) 거점 목록({', '.join(node_ids)})에 존재하지 않습니다."
            )
        if self.start_node == self.goal_node:
            raise ValueError("출발 거점과 목적지 거점은 서로 다른 거점이어야 합니다.")

        seen_edges = set()
        for edge in self.edges:
            if edge.u not in seen_nodes or edge.v not in seen_nodes:
                raise ValueError(
                    f"도로 간선 ({edge.u} — {edge.v})에 등록되지 않은 거점이 포함되어 있습니다."
                )
            pair = tuple(sorted((edge.u, edge.v)))
            if pair in seen_edges:
                raise ValueError(
                    f"동일한 두 거점 사이에 중복 도로가 존재합니다: {edge.u} — {edge.v}"
                )
            seen_edges.add(pair)

        return self


class GenerateGraphRequest(BaseModel):
    """네비게이션 도로망 자동 생성 및 A* 탐색 요청 모델"""

    node_count: int = Field(default=8, ge=4, le=12, description="생성할 거점 수 (4~12)")
    extra_edge_ratio: float = Field(
        default=0.55,
        ge=0.1,
        le=0.95,
        description="기본 연결 트리 외 우회 도로 추가 비율",
    )
    heuristic: HeuristicType = Field(
        default="euclidean",
        description="A* 휴리스틱 함수 종류",
    )
    unit: str = Field(default="km", max_length=12, description="도로 비용 단위")
    seed: Optional[int] = Field(default=None, description="재현 가능한 난수 시드 (선택)")


# =============================================================================
# 3. 거점 좌표 배치 및 네비게이션 도로망 생성 유틸리티
# =============================================================================

# 도로망 자동 생성 시 부여할 현실적인 교차로/주요 거점 명칭 풀
DEFAULT_LANDMARKS = [
    ("시청 교차로", "ZONE 1 · 도심 서부"),
    ("중앙역 환승센터", "ZONE 1 · 도심 서부"),
    ("강변 분기점", "ZONE 1 · 도심 서부"),
    ("광화문 사거리", "ZONE 1 · 도심 서부"),
    ("테크노밸리 입구", "ZONE 2 · 간선 교차망"),
    ("대학로 사거리", "ZONE 2 · 간선 교차망"),
    ("종합운동장 로터리", "ZONE 2 · 간선 교차망"),
    ("남부 터미널", "ZONE 2 · 간선 교차망"),
    ("물류단지 IC", "ZONE 3 · 광역 동부"),
    ("동부 고속분기점", "ZONE 3 · 광역 동부"),
    ("공항 연결램프", "ZONE 3 · 광역 동부"),
    ("북부 순환JC", "ZONE 3 · 광역 동부"),
]


def assign_node_coordinates(nodes: List[NodeInput]) -> List[Dict[str, object]]:
    """
    좌표가 없는 거점들에 대해 3개 권역(좌→중→우) 기반의 읽기 쉬운 SVG 좌표(900x360)를 자동 배정합니다.
    사용자가 직접 좌표(x, y)를 입력한 거점은 해당 좌표를 그대로 보존합니다.
    """
    total = len(nodes)
    col_x = [130.0, 450.0, 770.0]
    zone_names = [
        "ZONE 1 · 도심 서부",
        "ZONE 2 · 간선 교차망",
        "ZONE 3 · 광역 동부",
    ]

    # 거점들을 3개 열에 균등 분배 (출발지 V0은 좌측, 목적지 마지막 노드는 우측에 배치되기 쉬움)
    columns: List[List[int]] = [[], [], []]
    for idx in range(total):
        col_idx = min(2, (idx * 3) // total)
        columns[col_idx].append(idx)

    coords: Dict[int, Tuple[float, float, str]] = {}
    for col_idx, indices in enumerate(columns):
        count = len(indices)
        for row_idx, node_idx in enumerate(indices):
            y_pos = 180.0 if count == 1 else 74.0 + (212.0 * row_idx / (count - 1))
            x_jitter = 0.0
            if count >= 3:
                x_jitter = -34.0 if row_idx % 2 == 0 else 34.0
            elif count == 2 and col_idx == 1:
                x_jitter = -24.0 if row_idx == 0 else 24.0
            coords[node_idx] = (
                round(col_x[col_idx] + x_jitter, 1),
                round(y_pos, 1),
                zone_names[col_idx],
            )

    normalized_nodes: List[Dict[str, object]] = []
    for idx, node in enumerate(nodes):
        auto_x, auto_y, auto_zone = coords[idx]
        normalized_nodes.append(
            {
                "id": node.id,
                "label": node.label or f"거점 {node.id}",
                "zone": node.zone or auto_zone,
                "x": round(node.x, 1) if node.x is not None else auto_x,
                "y": round(node.y, 1) if node.y is not None else auto_y,
            }
        )
    return normalized_nodes


def generate_navigation_graph(req: GenerateGraphRequest) -> AStarRequest:
    """
    출발 거점(V0)에서 목적지 거점(V{n-1})까지 다양한 우회 경로가 존재하는
    연결성 보장 네비게이션 도로망을 생성합니다.

    도로 가중치는 유클리드 직선 거리 대비 1.05~1.55배(실제 도로 굴곡 및 혼잡 반영)로 설정되어
    유클리드 휴리스틱 h(n)의 허용성(Admissibility: h(n) <= h*(n))을 자연스럽게 만족합니다.
    """
    rng = random.Random(req.seed)
    n = req.node_count

    nodes: List[NodeInput] = []
    for i in range(n):
        landmark_name, zone_name = DEFAULT_LANDMARKS[i % len(DEFAULT_LANDMARKS)]
        nodes.append(NodeInput(id=f"V{i}", label=landmark_name, zone=zone_name))

    positioned = assign_node_coordinates(nodes)
    pos_map = {str(item["id"]): (float(item["x"]), float(item["y"])) for item in positioned}

    def calc_road_weight(u_id: str, v_id: str) -> float:
        """두 거점 간 유클리드 거리에 실제 도로 굴곡·혼잡 계수(1.05~1.55)를 반영한 이동 비용 산출"""
        x1, y1 = pos_map[u_id]
        x2, y2 = pos_map[v_id]
        dist = math.hypot(x2 - x1, y2 - y1)
        base_dist = max(0.8, dist / DEFAULT_COORD_SCALE)
        # 실제 도로 이동 비용 >= 직선 거리 (유클리드 휴리스틱 허용성 보장)
        congestion_factor = rng.uniform(1.05, 1.55)
        return round(base_dist * congestion_factor, 1)

    edges_map: Dict[Tuple[str, str], float] = {}

    # 1단계: 기본 연결 신장 트리 구축 (가까운 기존 거점 우선 연결)
    order = [f"V{i}" for i in range(n)]
    connected = [order[0]]
    for node_id in order[1:]:
        candidates = sorted(
            connected,
            key=lambda c: math.hypot(
                pos_map[node_id][0] - pos_map[c][0],
                pos_map[node_id][1] - pos_map[c][1],
            ),
        )
        pick_pool = candidates[: min(2, len(candidates))]
        target = rng.choice(pick_pool)
        pair = tuple(sorted((node_id, target)))
        edges_map[pair] = calc_road_weight(pair[0], pair[1])
        connected.append(node_id)

    # 2단계: 우회 도로(추가 간선) 생성 — 출발지↔목적지 직통 간선은 제외해 다단계 탐색 유도
    start_id = "V0"
    goal_id = f"V{n - 1}"
    goal_pair = tuple(sorted((start_id, goal_id)))
    all_pairs: List[Tuple[float, Tuple[str, str]]] = []
    for i in range(n):
        for j in range(i + 1, n):
            pair = tuple(sorted((f"V{i}", f"V{j}")))
            if pair in edges_map or pair == goal_pair:
                continue
            d = math.hypot(
                pos_map[pair[0]][0] - pos_map[pair[1]][0],
                pos_map[pair[0]][1] - pos_map[pair[1]][1],
            )
            all_pairs.append((d, pair))

    all_pairs.sort(key=lambda item: item[0])
    max_extra = max(3, min(len(all_pairs), int(n * (0.7 + req.extra_edge_ratio))))
    candidate_pool = all_pairs[: min(len(all_pairs), max_extra + 5)]
    rng.shuffle(candidate_pool)

    for _, pair in candidate_pool[:max_extra]:
        edges_map[pair] = calc_road_weight(pair[0], pair[1])

    edges = [
        EdgeInput(u=pair[0], v=pair[1], weight=w)
        for pair, w in sorted(edges_map.items(), key=lambda kv: (kv[0][0], kv[0][1]))
    ]

    return AStarRequest(
        nodes=[
            NodeInput(
                id=str(item["id"]),
                label=str(item["label"]),
                zone=str(item["zone"]),
                x=float(item["x"]),
                y=float(item["y"]),
            )
            for item in positioned
        ],
        edges=edges,
        start_node=start_id,
        goal_node=goal_id,
        heuristic=req.heuristic,
        unit=req.unit,
    )


# =============================================================================
# 4. 휴리스틱 계산 및 시간 복잡도 메타데이터 유틸리티
# =============================================================================


def compute_admissible_scale(
    edges: List[EdgeInput],
    pos_map: Dict[str, Tuple[float, float]],
) -> float:
    """
    사용자가 임의의 도로 가중치를 입력한 경우에도 유클리드 휴리스틱 h(n)가
    실제 간선 가중치를 과대평가하지 않도록 안전한 좌표 환산 스케일을 보정합니다.
    (h(u, v) = dist / scale <= edge.weight 를 만족하도록 scale >= max(dist / weight))
    """
    scale = DEFAULT_COORD_SCALE
    for edge in edges:
        x1, y1 = pos_map[edge.u]
        x2, y2 = pos_map[edge.v]
        dist = math.hypot(x2 - x1, y2 - y1)
        if dist > 0 and edge.weight > 0:
            required_scale = dist / edge.weight
            if required_scale > scale:
                scale = required_scale
    return round(scale, 3)


def calc_heuristic(
    node_id: str,
    goal_id: str,
    pos_map: Dict[str, Tuple[float, float]],
    heuristic: HeuristicType,
    coord_scale: float,
) -> float:
    """
    현재 거점(node_id)에서 목적지 거점(goal_id)까지의 휴리스틱 예상 비용 h(n)을 계산합니다.
    """
    if node_id == goal_id or heuristic == "zero":
        return 0.0

    x1, y1 = pos_map[node_id]
    x2, y2 = pos_map[goal_id]
    dx = abs(x2 - x1) / coord_scale
    dy = abs(y2 - y1) / coord_scale

    if heuristic == "euclidean":
        return round(math.hypot(dx, dy), 2)
    if heuristic == "manhattan":
        return round(dx + dy, 2)
    if heuristic == "chebyshev":
        return round(max(dx, dy), 2)
    return 0.0


def build_complexity_meta(
    v_count: int,
    e_count: int,
    operations: int,
    step_idx: int,
    expanded_count: int,
    heuristic: str,
) -> Dict[str, object]:
    """
    A* 알고리즘(이진 힙 우선순위 큐 기반)의 단계별 연산량과 이론적 시간 복잡도
    O(E log V) 및 밀집 그래프 상한 O(V²) 대비 진행 상태를 계산합니다.
    """
    log_v = math.log2(max(2, v_count))
    theoretical_e_log_v = round(e_count * log_v, 2)
    theoretical_v_squared = v_count * v_count

    progress_pct = round(min(100.0, (expanded_count / max(1, v_count)) * 100.0), 1)
    bound_utilization_pct = round(
        min(100.0, (operations / max(1.0, theoretical_e_log_v)) * 100.0), 1
    )

    return {
        "heuristic": heuristic,
        "heuristic_label": HEURISTIC_LABELS.get(heuristic, heuristic),
        "formula": "O(E log V)",
        "worst_case": "O(V²)",
        "v": v_count,
        "e": e_count,
        "expanded_nodes": expanded_count,
        "theoretical_e_log_v": theoretical_e_log_v,
        "theoretical_v_squared": theoretical_v_squared,
        "operations": operations,
        "step_idx": step_idx,
        "progress_pct": progress_pct,
        "bound_utilization_pct": bound_utilization_pct,
    }


def reconstruct_path(
    target_node: Optional[str],
    parent: Dict[str, Optional[str]],
    edge_weight_map: Dict[Tuple[str, str], float],
) -> Tuple[List[str], List[Dict[str, object]]]:
    """
    parent 포인터를 역추적하여 출발 거점부터 target_node까지의 거점 순서와 도로 간선 목록을 복원합니다.
    """
    if target_node is None:
        return [], []

    path_nodes: List[str] = []
    curr: Optional[str] = target_node
    guard = 0
    while curr is not None and guard <= len(parent) + 1:
        path_nodes.append(curr)
        curr = parent.get(curr)
        guard += 1
    path_nodes.reverse()

    path_edges: List[Dict[str, object]] = []
    for idx in range(len(path_nodes) - 1):
        u, v = path_nodes[idx], path_nodes[idx + 1]
        pair = tuple(sorted((u, v)))
        path_edges.append(
            {
                "u": u,
                "v": v,
                "weight": edge_weight_map.get(pair, 0.0),
            }
        )
    return path_nodes, path_edges


# =============================================================================
# 5. A*(에이스타) 알고리즘 핵심 로직 및 단계별 스냅샷/히스토그램 생성
# =============================================================================


def _execute_astar_core(
    normalized_nodes: List[Dict[str, object]],
    edges: List[EdgeInput],
    start_node: str,
    goal_node: str,
    heuristic: HeuristicType,
    unit: str,
    coord_scale: float,
    record_snapshots: bool = True,
) -> Dict[str, object]:
    """
    A* 최단 경로 알고리즘 핵심 실행 엔진입니다.
    f(n) = g(n) + h(n) 평가값이 가장 작은 거점을 우선순위 큐(최소 힙)에서 꺼내 확장하며,
    record_snapshots=True일 때 매 단계 스냅샷과 거점 비용 히스토그램을 기록합니다.
    """
    total_start_time = time.perf_counter()

    node_order = [str(n["id"]) for n in normalized_nodes]
    label_map = {str(n["id"]): str(n["label"]) for n in normalized_nodes}
    pos_map: Dict[str, Tuple[float, float]] = {
        str(n["id"]): (float(n["x"]), float(n["y"])) for n in normalized_nodes
    }

    # 인접 리스트 및 간선 가중치 조회 테이블 구축
    adj: Dict[str, List[Tuple[str, float]]] = {nid: [] for nid in node_order}
    edge_weight_map: Dict[Tuple[str, str], float] = {}
    for edge in edges:
        adj[edge.u].append((edge.v, edge.weight))
        adj[edge.v].append((edge.u, edge.weight))
        edge_weight_map[tuple(sorted((edge.u, edge.v)))] = edge.weight

    # 결정적 탐색 순서를 위해 인접 리스트 정렬
    for nid in adj:
        adj[nid].sort(key=lambda item: (item[1], item[0]))

    v_count = len(node_order)
    e_count = len(edges)

    # 모든 거점의 휴리스틱 예상 비용 h(n) 사전 계산
    h_score: Dict[str, float] = {
        nid: calc_heuristic(nid, goal_node, pos_map, heuristic, coord_scale)
        for nid in node_order
    }
    g_score: Dict[str, float] = {nid: math.inf for nid in node_order}
    f_score: Dict[str, float] = {nid: math.inf for nid in node_order}
    parent: Dict[str, Optional[str]] = {nid: None for nid in node_order}

    # Open Set(탐색 후보) 및 Closed Set(확장 완료) 초기화
    open_set: set = {start_node}
    closed_order: List[str] = []
    closed_set: set = set()
    operations: int = 0

    g_score[start_node] = 0.0
    f_score[start_node] = round(0.0 + h_score[start_node], 2)
    # 힙 항목: (f(n), h(n), node_id) — f(n)이 같으면 목적지에 더 가까운 h(n) 우선 선택
    min_heap: List[Tuple[float, float, str]] = [(f_score[start_node], h_score[start_node], start_node)]
    operations += 1

    def serialize_open_queue() -> List[Dict[str, object]]:
        """현재 Open Set 거점들을 f(n) 오름차순(동률 시 h(n) 오름차순)으로 정렬해 반환"""
        ordered = sorted(
            open_set,
            key=lambda nid: (f_score[nid], h_score[nid], nid),
        )
        return [
            {
                "node": nid,
                "label": label_map[nid],
                "g": round(g_score[nid], 2),
                "h": round(h_score[nid], 2),
                "f": round(f_score[nid], 2),
                "parent": parent[nid],
            }
            for nid in ordered
        ]

    def compute_candidate_edges() -> List[Dict[str, object]]:
        """Open Set에 속한 후보 거점들의 현재 최적 진입 간선(parent -> node) 목록 반환"""
        candidates = []
        for nid in sorted(open_set):
            par = parent.get(nid)
            if par is not None:
                pair = tuple(sorted((par, nid)))
                candidates.append(
                    {
                        "u": par,
                        "v": nid,
                        "weight": edge_weight_map.get(pair, 0.0),
                    }
                )
        candidates.sort(key=lambda item: (f_score.get(str(item["v"]), math.inf), str(item["v"])))
        return candidates

    def serialize_histogram(
        current_node: Optional[str],
        updated_nodes: List[str],
        path_nodes: List[str],
    ) -> Tuple[Dict[str, Optional[float]], Dict[str, Optional[float]], Dict[str, Optional[float]], List[Dict[str, object]]]:
        """
        단계별 거점 비용 히스토그램(g(n) + h(n) = f(n)) 시각화를 위한 직렬화 배열을 생성합니다.
        미도달 거점의 g(n), f(n)은 JSON 호환을 위해 None(무한대 ∞)으로 표현합니다.
        """
        g_dict: Dict[str, Optional[float]] = {}
        h_dict: Dict[str, Optional[float]] = {}
        f_dict: Dict[str, Optional[float]] = {}
        histogram: List[Dict[str, object]] = []

        updated_set = set(updated_nodes)
        path_set = set(path_nodes)

        for nid in node_order:
            g_val = None if math.isinf(g_score[nid]) else round(g_score[nid], 2)
            h_val = round(h_score[nid], 2)
            f_val = None if math.isinf(f_score[nid]) else round(f_score[nid], 2)
            g_dict[nid] = g_val
            h_dict[nid] = h_val
            f_dict[nid] = f_val

            # 시각화 상태 분류 (우선순위: current > path > closed > open > unvisited)
            if nid == current_node:
                status = "current"
            elif nid in path_set and len(path_set) > 1:
                status = "path"
            elif nid in closed_set:
                status = "closed"
            elif nid in open_set:
                status = "open"
            else:
                status = "unvisited"

            histogram.append(
                {
                    "node": nid,
                    "label": label_map[nid],
                    "g": g_val,
                    "h": h_val,
                    "f": f_val,
                    "parent": parent[nid],
                    "status": status,
                    "is_start": nid == start_node,
                    "is_goal": nid == goal_node,
                    "visited": nid in closed_set,
                    "in_open": nid in open_set,
                    "updated": nid in updated_set,
                }
            )
        return g_dict, h_dict, f_dict, histogram

    def make_snapshot(
        step_idx: int,
        phase: str,
        title: str,
        description: str,
        current_node: Optional[str],
        selected_edge: Optional[Dict[str, object]],
        updated_nodes: List[str],
        path_nodes: List[str],
        path_edges: List[Dict[str, object]],
        current_total_cost: Optional[float],
        step_start_ts: float,
    ) -> Dict[str, object]:
        """단일 탐색 단계(Step)의 전체 상태 스냅샷 객체 생성"""
        now = time.perf_counter()
        elapsed_ms = round((now - total_start_time) * 1000.0, 4)
        step_elapsed_ms = round((now - step_start_ts) * 1000.0, 4)

        g_dict, h_dict, f_dict, cost_histogram = serialize_histogram(
            current_node=current_node,
            updated_nodes=updated_nodes,
            path_nodes=path_nodes,
        )

        return {
            "step": step_idx,
            "phase": phase,
            "title": title,
            "description": description,
            "current_node": current_node,
            "selected_edge": selected_edge,
            "open_set": serialize_open_queue(),
            "closed_set": list(closed_order),
            "visited": list(closed_order),
            "g_score": g_dict,
            "h_score": h_dict,
            "f_score": f_dict,
            "key": f_dict,
            "cost_histogram": cost_histogram,
            "parent": dict(parent),
            "updated_nodes": list(updated_nodes),
            "candidate_edges": compute_candidate_edges(),
            "path_nodes": list(path_nodes),
            "path_edges": list(path_edges),
            "total_cost": None if current_total_cost is None else round(current_total_cost, 2),
            "elapsed_ms": elapsed_ms,
            "step_elapsed_ms": step_elapsed_ms,
            "operations": operations,
            "complexity": build_complexity_meta(
                v_count=v_count,
                e_count=e_count,
                operations=operations,
                step_idx=step_idx,
                expanded_count=len(closed_set),
                heuristic=heuristic,
            ),
        }

    steps: List[Dict[str, object]] = []

    # -------------------------------------------------------------------------
    # Step 0: 초기 상태 스냅샷 (출발 거점 g=0, f=h(S), Open Set에 등록)
    # -------------------------------------------------------------------------
    if record_snapshots:
        steps.append(
            make_snapshot(
                step_idx=0,
                phase="init",
                title=f"초기화 — 출발 거점 {start_node} 등록",
                description=(
                    f"출발 거점 {start_node}({label_map[start_node]})의 실제 이동 비용 g=0, "
                    f"목적지 {goal_node}({label_map[goal_node]})까지의 예상 비용 h={h_score[start_node]}{unit}로 "
                    f"초기 평가값 f={f_score[start_node]}{unit}을 산출해 Open Set에 등록했습니다."
                ),
                current_node=None,
                selected_edge=None,
                updated_nodes=[start_node],
                path_nodes=[start_node],
                path_edges=[],
                current_total_cost=0.0,
                step_start_ts=total_start_time,
            )
        )

    # -------------------------------------------------------------------------
    # Step 1 ~ k: A* 우선순위 큐 기반 최단 경로 탐색 루프
    # -------------------------------------------------------------------------
    step_counter = 0
    found = False
    final_path_nodes: List[str] = []
    final_path_edges: List[Dict[str, object]] = []
    final_cost: Optional[float] = None

    while min_heap:
        step_ts = time.perf_counter()

        # 우선순위 큐에서 총 평가 비용 f(n)이 가장 작은 거점 추출
        popped_f, _, u = heapq.heappop(min_heap)
        operations += 1

        # 이미 Closed Set에 확정된 구버전(stale) 힙 항목은 무시
        if u in closed_set:
            continue

        open_set.discard(u)
        closed_set.add(u)
        closed_order.append(u)
        step_counter += 1

        # 직전 부모 거점에서 현재 거점 u로 들어온 간선 정보
        selected_edge: Optional[Dict[str, object]] = None
        if parent[u] is not None:
            pair = tuple(sorted((str(parent[u]), u)))
            selected_edge = {
                "u": parent[u],
                "v": u,
                "weight": edge_weight_map.get(pair, 0.0),
            }

        # 목적지 거점(Goal) 도달 확인
        if u == goal_node:
            found = True
            final_cost = round(g_score[u], 2)
            final_path_nodes, final_path_edges = reconstruct_path(u, parent, edge_weight_map)

            if record_snapshots:
                route_preview = " → ".join(final_path_nodes)
                steps.append(
                    make_snapshot(
                        step_idx=step_counter,
                        phase="complete",
                        title=f"Step {step_counter} · 목적지 {goal_node} 도달 — 최적 경로 확정",
                        description=(
                            f"Open Set 최소 평가 거점 {goal_node}({label_map[goal_node]})을 확장하며 "
                            f"최단 경로({route_preview})가 총 비용 {final_cost}{unit}으로 확정되었습니다."
                        ),
                        current_node=u,
                        selected_edge=selected_edge,
                        updated_nodes=[],
                        path_nodes=final_path_nodes,
                        path_edges=final_path_edges,
                        current_total_cost=final_cost,
                        step_start_ts=step_ts,
                    )
                )
            break

        # 인접 거점 완화(Relaxation): tentative_g = g(u) + weight(u, neighbor)
        updated_nodes: List[str] = []
        for neighbor, weight in adj[u]:
            operations += 1  # 인접 도로 간선 검사
            if neighbor in closed_set:
                continue

            tentative_g = round(g_score[u] + weight, 2)
            if tentative_g < g_score[neighbor]:
                parent[neighbor] = u
                g_score[neighbor] = tentative_g
                f_score[neighbor] = round(tentative_g + h_score[neighbor], 2)
                open_set.add(neighbor)
                heapq.heappush(min_heap, (f_score[neighbor], h_score[neighbor], neighbor))
                operations += 1  # 우선순위 큐 삽입 및 비용 갱신
                updated_nodes.append(neighbor)

        if record_snapshots:
            curr_path_nodes, curr_path_edges = reconstruct_path(u, parent, edge_weight_map)
            relax_txt = (
                ", ".join(f"{n}(f={f_score[n]})" for n in updated_nodes)
                if updated_nodes
                else "비용이 개선된 인접 후보 없음"
            )
            if selected_edge is None:
                title = f"Step {step_counter} · 출발 거점 {u} 확장"
                desc = (
                    f"출발 거점 {u}({label_map[u]}, f={f_score[u]})를 Closed Set으로 확정하고 "
                    f"인접 거점의 g·f 비용을 평가했습니다 ({relax_txt})."
                )
            else:
                title = f"Step {step_counter} · 거점 {u} 확장 (f={f_score[u]}{unit})"
                desc = (
                    f"Open Set에서 f(n)=g+h가 가장 작은 {u}({label_map[u]}, g={g_score[u]}, h={h_score[u]})를 "
                    f"간선 ({selected_edge['u']}→{u}, {selected_edge['weight']}{unit})으로 선택했습니다. "
                    f"인접 갱신: {relax_txt}."
                )

            steps.append(
                make_snapshot(
                    step_idx=step_counter,
                    phase="expand",
                    title=title,
                    description=desc,
                    current_node=u,
                    selected_edge=selected_edge,
                    updated_nodes=updated_nodes,
                    path_nodes=curr_path_nodes,
                    path_edges=curr_path_edges,
                    current_total_cost=round(g_score[u], 2),
                    step_start_ts=step_ts,
                )
            )

    # 목적지에 도달할 수 없는 비연결 그래프 처리
    if not found and record_snapshots:
        step_counter += 1
        steps.append(
            make_snapshot(
                step_idx=step_counter,
                phase="no_path",
                title=f"Step {step_counter} · 목적지 {goal_node} 도달 불가",
                description=(
                    f"Open Set이 모두 소진되었으나 출발 거점 {start_node}에서 목적지 {goal_node}까지 "
                    f"연결된 도로 경로를 찾지 못했습니다. 도로 연결 상태를 확인해 주세요."
                ),
                current_node=None,
                selected_edge=None,
                updated_nodes=[],
                path_nodes=[],
                path_edges=[],
                current_total_cost=None,
                step_start_ts=time.perf_counter(),
            )
        )

    total_elapsed_ms = round((time.perf_counter() - total_start_time) * 1000.0, 4)

    return {
        "found": found,
        "path_nodes": final_path_nodes,
        "path_edges": final_path_edges,
        "total_cost": final_cost,
        "expanded_count": len(closed_set),
        "total_operations": operations,
        "total_elapsed_ms": total_elapsed_ms,
        "steps": steps,
    }


def run_astar_with_snapshots(req: AStarRequest) -> Dict[str, object]:
    """
    요청된 도로망에 대해 선택된 휴리스틱으로 A* 단계별 스냅샷을 생성하고,
    동일 도로망에서 4가지 휴리스틱(유클리드·맨해튼·체비쇼프·Dijkstra)의
    탐색 효율 비교 벤치마크 결과를 함께 반환합니다.
    """
    normalized_nodes = assign_node_coordinates(req.nodes)
    pos_map = {str(n["id"]): (float(n["x"]), float(n["y"])) for n in normalized_nodes}
    coord_scale = compute_admissible_scale(req.edges, pos_map)

    # 메인 A* 탐색 실행 (전체 스냅샷 기록)
    main_result = _execute_astar_core(
        normalized_nodes=normalized_nodes,
        edges=req.edges,
        start_node=req.start_node,
        goal_node=req.goal_node,
        heuristic=req.heuristic,
        unit=req.unit,
        coord_scale=coord_scale,
        record_snapshots=True,
    )

    # 동일 도로망 기준 휴리스틱별 효율 비교 실행 (스냅샷 생략으로 고속 처리)
    comparison_modes: List[HeuristicType] = ["euclidean", "manhattan", "chebyshev", "zero"]
    heuristic_comparison: List[Dict[str, object]] = []
    for mode in comparison_modes:
        if mode == req.heuristic:
            bench = main_result
        else:
            bench = _execute_astar_core(
                normalized_nodes=normalized_nodes,
                edges=req.edges,
                start_node=req.start_node,
                goal_node=req.goal_node,
                heuristic=mode,
                unit=req.unit,
                coord_scale=coord_scale,
                record_snapshots=False,
            )
        heuristic_comparison.append(
            {
                "heuristic": mode,
                "label": HEURISTIC_LABELS[mode],
                "found": bench["found"],
                "expanded_nodes": bench["expanded_count"],
                "operations": bench["total_operations"],
                "total_cost": bench["total_cost"],
                "elapsed_ms": bench["total_elapsed_ms"],
                "is_active": mode == req.heuristic,
            }
        )

    v_count = len(normalized_nodes)
    e_count = len(req.edges)
    steps = main_result["steps"]

    return {
        "ok": True,
        "graph": {
            "nodes": normalized_nodes,
            "edges": [{"u": e.u, "v": e.v, "weight": e.weight} for e in req.edges],
            "start_node": req.start_node,
            "goal_node": req.goal_node,
            "heuristic": req.heuristic,
            "heuristic_label": HEURISTIC_LABELS[req.heuristic],
            "coord_scale": coord_scale,
            "unit": req.unit,
        },
        "summary": {
            "found": main_result["found"],
            "vertex_count": v_count,
            "edge_count": e_count,
            "path_nodes": main_result["path_nodes"],
            "path_length": len(main_result["path_nodes"]),
            "total_cost": main_result["total_cost"],
            "expanded_nodes": main_result["expanded_count"],
            "total_steps": max(0, len(steps) - 1),
            "total_elapsed_ms": main_result["total_elapsed_ms"],
            "total_operations": main_result["total_operations"],
            "complexity": build_complexity_meta(
                v_count=v_count,
                e_count=e_count,
                operations=int(main_result["total_operations"]),
                step_idx=max(0, len(steps) - 1),
                expanded_count=int(main_result["expanded_count"]),
                heuristic=req.heuristic,
            ),
            "heuristic_comparison": heuristic_comparison,
        },
        "steps": steps,
    }


# =============================================================================
# 6. HTTP API 엔드포인트 정의
# =============================================================================


@app.get("/", summary="루트 상태 확인")
@app.get("/health", summary="GAS 및 Cloud Run 헬스체크")
def health_check() -> Dict[str, object]:
    """
    GAS 웹앱 연결 점검 및 Cloud Run 배포 스모크 테스트용 헬스체크 엔드포인트입니다.
    """
    return {
        "status": "ok",
        "service": "cartographic-astar-navigation-api",
        "version": "1.0.0",
        "gemini_api_key_loaded": bool(os.getenv("GEMINI_API_KEY")),
    }


@app.post("/api/astar/run", summary="사용자 입력 도로망 A* 최단 경로 탐색")
def api_run_astar(request: AStarRequest) -> Dict[str, object]:
    """
    사용자가 입력한 거점·도로 간선·출발/목적지 거점·휴리스틱을 검증한 뒤
    A* 알고리즘의 단계별 스냅샷과 비용 히스토그램 데이터를 반환합니다.
    """
    try:
        return run_astar_with_snapshots(request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"A* 알고리즘 연산 중 오류 발생: {exc}") from exc


@app.post("/api/astar/generate", summary="네비게이션 도로망 자동 생성 및 A* 탐색 실행")
def api_generate_and_run_astar(request: GenerateGraphRequest) -> Dict[str, object]:
    """
    지정된 거점 수로 연결성이 보장된 네비게이션 도로망을 생성하고,
    생성된 그래프에 대해 즉시 A* 알고리즘 단계별 스냅샷과 히스토그램을 계산해 반환합니다.
    """
    try:
        generated_req = generate_navigation_graph(request)
        return run_astar_with_snapshots(generated_req)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"도로망 생성 및 A* 연산 중 오류 발생: {exc}") from exc
