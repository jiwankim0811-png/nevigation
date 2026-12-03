"""
TopoPrim Lab — 네비게이션 도로망 프림(Prim) MST 탐색 시각화 백엔드 서버

주요 기능:
1. 주요 거점(교차로·지점)과 도로 구간(가중치) 그래프에 대해 프림(Prim) 알고리즘 수행
2. 단계(Step)별 상태 스냅샷 생성:
   - 현재 선택된 간선(selected_edge)
   - MST 포함 정점 집합(visited)
   - 각 정점별 최소 연결 비용 배열(key - 히스토그램 시각화용)
   - 직전 연결 정점(parent)
   - 누적 총 연결 비용(total_cost) 및 확정 간선 목록(mst_edges)
3. 단계별 실제 실행 소요 시간(elapsed_ms), 누적 연산 횟수(operations),
   시간 복잡도(O(E log V) / O(V^2)) 진행 상태 메타데이터 제공
4. Pydantic 기반 입력값 검증, GAS 출처 CORS 설정, Cloud Run 배포 호환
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
    title="TopoPrim Lab Navigation MST API",
    description="프림(Prim) 알고리즘 기반 네비게이션 도로망 최소 비용 신장 트리(MST) 단계별 탐색 API",
    version="1.0.0",
)

# GAS 웹앱 출처 및 로컬 개발 환경 CORS 허용 설정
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


# =============================================================================
# 2. Pydantic 요청/응답 스키마 및 입력값 검증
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
        """거점 ID 공백 제거 및 유효성 검사"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("거점 ID는 비어 있을 수 없습니다.")
        return cleaned

    @field_validator("label", "zone")
    @classmethod
    def clean_optional_text(cls, value: Optional[str]) -> Optional[str]:
        """선택적 문자열 앞뒤 공백 정리"""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class EdgeInput(BaseModel):
    """무방향 도로 구간(간선) 입력 모델"""

    u: str = Field(..., min_length=1, max_length=32, description="출발 거점 ID")
    v: str = Field(..., min_length=1, max_length=32, description="도착 거점 ID")
    weight: float = Field(..., gt=0.0, le=1_000_000.0, description="도로 비용(거리 km 또는 소요 시간 분, 0 초과)")

    @field_validator("u", "v")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        """간선 양 끝 거점 ID 공백 제거"""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("간선의 거점 ID는 비어 있을 수 없습니다.")
        return cleaned

    @field_validator("weight")
    @classmethod
    def validate_finite_weight(cls, value: float) -> float:
        """가중치가 유한한 양수인지 확인"""
        if not math.isfinite(value) or value <= 0:
            raise ValueError("도로 가중치는 0보다 큰 유한한 숫자여야 합니다.")
        return round(float(value), 2)

    @model_validator(mode="after")
    def validate_no_self_loop(self) -> "EdgeInput":
        """자기 자신으로 돌아오는 루프 도로 방지"""
        if self.u == self.v:
            raise ValueError(f"자기 루프 간선은 허용되지 않습니다: {self.u} - {self.v}")
        return self


class PrimRequest(BaseModel):
    """프림 알고리즘 탐색 실행 요청 모델"""

    nodes: List[NodeInput] = Field(..., min_length=2, max_length=30, description="거점 목록 (2~30개)")
    edges: List[EdgeInput] = Field(..., min_length=1, max_length=300, description="도로 간선 목록 (1개 이상)")
    start_node: str = Field(..., min_length=1, max_length=32, description="탐색 시작 거점 ID")
    algorithm_mode: Literal["heap", "array"] = Field(
        default="heap",
        description="탐색 구현 방식: heap=우선순위 큐 O(E log V), array=선형 배열 O(V^2)",
    )
    unit: str = Field(default="km", max_length=12, description="가중치 표시 단위 (예: km, 분)")

    @field_validator("start_node")
    @classmethod
    def clean_start_node(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("시작 거점 ID를 입력해 주세요.")
        return cleaned

    @model_validator(mode="after")
    def validate_graph_integrity(self) -> "PrimRequest":
        """그래프 무결성 검증: 중복 거점, 존재하지 않는 간선 정점, 중복 간선, 시작 정점 확인"""
        node_ids: List[str] = []
        seen_nodes = set()
        for node in self.nodes:
            if node.id in seen_nodes:
                raise ValueError(f"중복된 거점 ID가 있습니다: '{node.id}'")
            seen_nodes.add(node.id)
            node_ids.append(node.id)

        if self.start_node not in seen_nodes:
            raise ValueError(
                f"시작 거점 '{self.start_node}'이(가) 거점 목록({', '.join(node_ids)})에 존재하지 않습니다."
            )

        seen_edges = set()
        for edge in self.edges:
            if edge.u not in seen_nodes or edge.v not in seen_nodes:
                raise ValueError(
                    f"간선 ({edge.u} - {edge.v})에 등록되지 않은 거점이 포함되어 있습니다."
                )
            pair = tuple(sorted((edge.u, edge.v)))
            if pair in seen_edges:
                raise ValueError(
                    f"동일한 두 거점 사이에 중복 도로가 존재합니다: {edge.u} - {edge.v}"
                )
            seen_edges.add(pair)

        return self


class GenerateGraphRequest(BaseModel):
    """네비게이션 도로망 자동 생성 및 프림 탐색 요청 모델"""

    node_count: int = Field(default=6, ge=4, le=12, description="생성할 거점 수 (4~12)")
    extra_edge_ratio: float = Field(
        default=0.45,
        ge=0.1,
        le=0.9,
        description="기본 연결 트리 외 추가 도로 비율",
    )
    algorithm_mode: Literal["heap", "array"] = Field(
        default="heap",
        description="프림 알고리즘 구현 모드",
    )
    unit: str = Field(default="km", max_length=12, description="도로 가중치 단위")
    seed: Optional[int] = Field(default=None, description="재현 가능한 시드 값 (선택)")


# =============================================================================
# 3. 좌표 배치 및 네비게이션 도로망 생성 유틸리티
# =============================================================================

# 랜덤 도로망 생성 시 사용할 현실적인 교차로/거점 명칭 풀
DEFAULT_LANDMARKS = [
    ("시청 교차로", "ZONE 1 · 도심 진입"),
    ("중앙역 환승센터", "ZONE 1 · 도심 진입"),
    ("강변 분기점", "ZONE 1 · 도심 진입"),
    ("테크노밸리 입구", "ZONE 2 · 간선 교차망"),
    ("대학로 사거리", "ZONE 2 · 간선 교차망"),
    ("종합운동장 로터리", "ZONE 2 · 간선 교차망"),
    ("남부 터미널", "ZONE 2 · 간선 교차망"),
    ("물류단지 IC", "ZONE 3 · 광역 허브"),
    ("공항 연결램프", "ZONE 3 · 광역 허브"),
    ("동부 고속분기점", "ZONE 3 · 광역 허브"),
    ("항만 물류허브", "ZONE 3 · 광역 허브"),
    ("북부 순환JC", "ZONE 3 · 광역 허브"),
]


def assign_node_coordinates(nodes: List[NodeInput]) -> List[Dict[str, object]]:
    """
    좌표가 없는 거점들에 대해 3-Zone(좌·중·우) 기반의 읽기 쉬운 SVG 좌표(900x340)를 자동 배정합니다.
    사용자가 좌표를 직접 전달한 경우 해당 좌표를 그대로 보존합니다.
    """
    total = len(nodes)
    # 3개 권역(X축 컬럼)으로 균등 분할 배치
    col_x = [145.0, 450.0, 755.0]
    zone_names = [
        "ZONE 1 · 도심 진입",
        "ZONE 2 · 간선 교차망",
        "ZONE 3 · 광역 허브",
    ]

    # 각 열에 몇 개의 노드를 둘지 계산
    columns: List[List[int]] = [[], [], []]
    for idx in range(total):
        # 2개씩 묶어 좌→중→우 배치하거나 균등 분배
        col_idx = min(2, (idx * 3) // total)
        columns[col_idx].append(idx)

    coords: Dict[int, Tuple[float, float, str]] = {}
    for col_idx, indices in enumerate(columns):
        count = len(indices)
        for row_idx, node_idx in enumerate(indices):
            # 상하 여백을 두고 균등 분포 + 홀수/짝수 미세 오프셋으로 간선 겹침 완화
            y_pos = 170.0 if count == 1 else 78.0 + (184.0 * row_idx / (count - 1))
            x_jitter = 0.0
            if count >= 3:
                x_jitter = -28.0 if row_idx % 2 == 0 else 28.0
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


def generate_navigation_graph(req: GenerateGraphRequest) -> PrimRequest:
    """
    연결성이 보장된 네비게이션 도로망(거점 + 무방향 가중치 간선)을 무작위 생성합니다.
    인접 거점 간 도로 우선 연결 후 추가 우회 도로를 덧붙여 현실적인 교차로 망을 구성합니다.
    """
    rng = random.Random(req.seed)
    n = req.node_count

    # 거점 노드 생성 (좌표는 자동 배치 함수가 계산)
    nodes: List[NodeInput] = []
    for i in range(n):
        landmark_name, zone_name = DEFAULT_LANDMARKS[i % len(DEFAULT_LANDMARKS)]
        nodes.append(NodeInput(id=f"V{i}", label=landmark_name, zone=zone_name))

    positioned = assign_node_coordinates(nodes)
    pos_map = {item["id"]: (float(item["x"]), float(item["y"])) for item in positioned}

    def calc_road_weight(u_id: str, v_id: str) -> float:
        """두 거점 간 유클리드 거리 기반으로 현실적인 도로 가중치(1.0~18.0) 산출"""
        x1, y1 = pos_map[u_id]
        x2, y2 = pos_map[v_id]
        dist = math.hypot(x2 - x1, y2 - y1)
        # 기본 거리 스케일 + 교통 혼잡 변동 계수 적용
        base_cost = max(1.0, (dist / 65.0) * rng.uniform(0.75, 1.45))
        return round(base_cost, 1)

    edges_map: Dict[Tuple[str, str], float] = {}

    # 1단계: 무작위 신장 트리(Spanning Tree)로 모든 거점이 최소 1개 이상 연결되도록 보장
    order = [f"V{i}" for i in range(n)]
    connected = [order[0]]
    remaining = order[1:]
    for node_id in remaining:
        # 거리상 가까운 이미 연결된 거점 중 하나를 우선 선택해 자연스러운 도로망 형성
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

    # 2단계: 우회 도로(추가 간선) 생성 — 가까운 거점 쌍 우선 추가
    all_pairs: List[Tuple[float, Tuple[str, str]]] = []
    for i in range(n):
        for j in range(i + 1, n):
            pair = (f"V{i}", f"V{j}")
            if pair not in edges_map:
                d = math.hypot(
                    pos_map[pair[0]][0] - pos_map[pair[1]][0],
                    pos_map[pair[0]][1] - pos_map[pair[1]][1],
                )
                all_pairs.append((d, pair))

    all_pairs.sort(key=lambda item: item[0])
    # 너무 빽빽하지 않으면서 프림 알고리즘 비교가 잘 보이도록 추가 간선 개수 제한
    max_extra = max(2, min(len(all_pairs), int(n * (0.6 + req.extra_edge_ratio))))
    candidate_pool = all_pairs[: min(len(all_pairs), max_extra + 4)]
    rng.shuffle(candidate_pool)

    for _, pair in candidate_pool[:max_extra]:
        edges_map[pair] = calc_road_weight(pair[0], pair[1])

    edges = [
        EdgeInput(u=pair[0], v=pair[1], weight=w)
        for pair, w in sorted(edges_map.items(), key=lambda kv: (kv[0][0], kv[0][1]))
    ]

    return PrimRequest(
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
        start_node="V0",
        algorithm_mode=req.algorithm_mode,
        unit=req.unit,
    )


# =============================================================================
# 4. 프림(Prim) 알고리즘 핵심 로직 및 단계별 스냅샷 생성
# =============================================================================


def build_complexity_meta(
    mode: str,
    v_count: int,
    e_count: int,
    operations: int,
    step_idx: int,
    expected_steps: int,
) -> Dict[str, object]:
    """
    현재 단계의 누적 연산 횟수와 이론적 시간 복잡도(O(E log V), O(V^2)) 대비
    진행 상태 메타데이터를 계산합니다.
    """
    log_v = math.log2(max(2, v_count))
    theoretical_e_log_v = round(e_count * log_v, 2)
    theoretical_v_squared = v_count * v_count

    active_formula = "O(E log V)" if mode == "heap" else "O(V²)"
    active_bound = theoretical_e_log_v if mode == "heap" else float(theoretical_v_squared)

    progress_pct = round(min(100.0, (step_idx / max(1, expected_steps)) * 100.0), 1)
    bound_utilization_pct = round(min(100.0, (operations / max(1.0, active_bound)) * 100.0), 1)

    return {
        "mode": mode,
        "formula": active_formula,
        "v": v_count,
        "e": e_count,
        "theoretical_e_log_v": theoretical_e_log_v,
        "theoretical_v_squared": theoretical_v_squared,
        "operations": operations,
        "progress_pct": progress_pct,
        "bound_utilization_pct": bound_utilization_pct,
    }


def compute_frontier_edges(
    edges: List[EdgeInput],
    visited_set: set,
) -> List[Dict[str, object]]:
    """
    현재 MST 포함 정점 집합(visited)과 미방문 정점을 연결하는
    모든 후보 간선(Cut / Frontier Edges) 목록을 가중치 오름차순으로 반환합니다.
    """
    frontier = []
    for edge in edges:
        u_in = edge.u in visited_set
        v_in = edge.v in visited_set
        if u_in != v_in:
            frontier.append({"u": edge.u, "v": edge.v, "weight": edge.weight})
    frontier.sort(key=lambda item: (item["weight"], item["u"], item["v"]))
    return frontier


def run_prim_with_snapshots(req: PrimRequest) -> Dict[str, object]:
    """
    프림(Prim) 알고리즘을 실행하며 각 단계(Step)별 상태 스냅샷과 히스토그램 데이터를 생성합니다.

    지원 모드:
    - heap  : 이진 힙(우선순위 큐) 기반 O(E log V) 탐색
    - array : 미방문 정점 선형 탐색 기반 O(V^2) 탐색

    반환 구조:
    - graph: 정규화된 거점(좌표 포함), 도로 간선, 시작 거점, 단위
    - summary: 최종 총 비용, 연결 성공 여부, 총 단계 수, 전체 소요 시간, 누적 연산 횟수
    - steps: 각 Step별 스냅샷 배열 (selected_edge, visited, key, parent, total_cost,
             mst_edges, candidate_edges, elapsed_ms, operations, complexity 등)
    """
    total_start_time = time.perf_counter()

    # 거점 정규화 및 인접 리스트 구축
    normalized_nodes = assign_node_coordinates(req.nodes)
    node_order = [str(n["id"]) for n in normalized_nodes]
    label_map = {str(n["id"]): str(n["label"]) for n in normalized_nodes}

    adj: Dict[str, List[Tuple[str, float]]] = {nid: [] for nid in node_order}
    for edge in req.edges:
        adj[edge.u].append((edge.v, edge.weight))
        adj[edge.v].append((edge.u, edge.weight))

    # 결정적(Deterministic) 탐색 순서를 위해 인접 리스트를 (가중치, 정점ID) 순으로 정렬
    for nid in adj:
        adj[nid].sort(key=lambda item: (item[1], item[0]))

    v_count = len(node_order)
    e_count = len(req.edges)
    expected_steps = v_count  # Step 0(초기화) 이후 최대 V개 정점 편입

    # 알고리즘 상태 변수 초기화
    key: Dict[str, float] = {nid: math.inf for nid in node_order}
    parent: Dict[str, Optional[str]] = {nid: None for nid in node_order}
    visited_order: List[str] = []
    visited_set: set = set()
    mst_edges: List[Dict[str, object]] = []
    total_cost: float = 0.0
    operations: int = 0

    # 시작 거점의 최소 연결 비용(key)을 0으로 초기화
    key[req.start_node] = 0.0
    operations += 1

    def serialize_keys(updated_nodes: List[str]) -> Tuple[Dict[str, Optional[float]], List[Dict[str, object]]]:
        """
        JSON 직렬화를 위해 무한대(math.inf)를 None으로 변환하고,
        프론트엔드 막대 히스토그램에 바로 바인딩할 수 있는 정렬 배열(key_list)을 생성합니다.
        """
        key_dict: Dict[str, Optional[float]] = {}
        key_list: List[Dict[str, object]] = []
        updated_set = set(updated_nodes)

        for nid in node_order:
            val = None if math.isinf(key[nid]) else round(key[nid], 2)
            key_dict[nid] = val
            key_list.append(
                {
                    "node": nid,
                    "label": label_map[nid],
                    "key": val,
                    "parent": parent[nid],
                    "visited": nid in visited_set,
                    "updated": nid in updated_set,
                }
            )
        return key_dict, key_list

    def make_snapshot(
        step_idx: int,
        phase: str,
        title: str,
        description: str,
        current_node: Optional[str],
        selected_edge: Optional[Dict[str, object]],
        updated_nodes: List[str],
        step_start_ts: float,
    ) -> Dict[str, object]:
        """단일 단계(Step) 스냅샷 객체 생성"""
        now = time.perf_counter()
        elapsed_ms = round((now - total_start_time) * 1000.0, 4)
        step_elapsed_ms = round((now - step_start_ts) * 1000.0, 4)
        key_dict, key_list = serialize_keys(updated_nodes)

        return {
            "step": step_idx,
            "phase": phase,
            "title": title,
            "description": description,
            "current_node": current_node,
            "selected_edge": selected_edge,
            "visited": list(visited_order),
            "key": key_dict,
            "key_list": key_list,
            "parent": dict(parent),
            "updated_nodes": list(updated_nodes),
            "candidate_edges": compute_frontier_edges(req.edges, visited_set),
            "mst_edges": list(mst_edges),
            "total_cost": round(total_cost, 2),
            "elapsed_ms": elapsed_ms,
            "step_elapsed_ms": step_elapsed_ms,
            "operations": operations,
            "complexity": build_complexity_meta(
                mode=req.algorithm_mode,
                v_count=v_count,
                e_count=e_count,
                operations=operations,
                step_idx=step_idx,
                expected_steps=expected_steps,
            ),
        }

    steps: List[Dict[str, object]] = []

    # -------------------------------------------------------------------------
    # Step 0: 초기 상태 스냅샷 (시작 거점 key=0, 나머지 ∞)
    # -------------------------------------------------------------------------
    steps.append(
        make_snapshot(
            step_idx=0,
            phase="init",
            title=f"초기화 — 출발 거점 {req.start_node} 설정",
            description=(
                f"출발 거점 {req.start_node}({label_map[req.start_node]})의 최소 연결 비용(Key)을 0으로 설정하고, "
                f"나머지 {v_count - 1}개 거점을 무한대(∞)로 초기화했습니다."
            ),
            current_node=None,
            selected_edge=None,
            updated_nodes=[req.start_node],
            step_start_ts=total_start_time,
        )
    )

    # -------------------------------------------------------------------------
    # Step 1 ~ V: 프림(Prim) 탐욕적 MST 확장 루프
    # -------------------------------------------------------------------------
    step_counter = 0

    if req.algorithm_mode == "heap":
        # 우선순위 큐(최소 힙) 기반 O(E log V) 구현
        min_heap: List[Tuple[float, str]] = [(0.0, req.start_node)]
        operations += 1

        while min_heap and len(visited_set) < v_count:
            step_ts = time.perf_counter()

            # 이미 방문한 정점의 구버전(stale) 힙 항목 건너뛰기
            current_weight, u = heapq.heappop(min_heap)
            operations += 1
            if u in visited_set:
                continue

            # 1) 최소 가중치 거점 u를 MST에 편입
            step_counter += 1
            visited_set.add(u)
            visited_order.append(u)

            selected_edge: Optional[Dict[str, object]] = None
            if parent[u] is not None:
                selected_edge = {
                    "u": parent[u],
                    "v": u,
                    "weight": round(current_weight, 2),
                }
                mst_edges.append(selected_edge)
                total_cost = round(total_cost + current_weight, 2)

            # 2) 새로 편입된 거점 u의 인접 미방문 거점 key 완화(Relaxation)
            updated_nodes: List[str] = []
            for neighbor, weight in adj[u]:
                operations += 1  # 인접 간선 검사 연산
                if neighbor not in visited_set and weight < key[neighbor]:
                    key[neighbor] = weight
                    parent[neighbor] = u
                    heapq.heappush(min_heap, (weight, neighbor))
                    operations += 1  # 힙 삽입(Key 갱신) 연산
                    updated_nodes.append(neighbor)

            # 단계별 설명 생성
            is_last = len(visited_set) == v_count
            if selected_edge is None:
                title = f"Step {step_counter} · 출발 거점 {u} 편입"
                relax_txt = (
                    ", ".join(f"{n}={key[n]}{req.unit}" for n in updated_nodes)
                    if updated_nodes
                    else "인접 미방문 거점 없음"
                )
                desc = (
                    f"출발 거점 {u}({label_map[u]})을(를) MST에 편입하고 인접 도로 비용을 갱신했습니다 "
                    f"({relax_txt})."
                )
            else:
                title = (
                    f"Step {step_counter} · 도로 ({selected_edge['u']} — {u}, "
                    f"{selected_edge['weight']}{req.unit}) 확정"
                )
                relax_txt = (
                    f"인접 거점 Key 갱신: {', '.join(f'{n}={key[n]}{req.unit}' for n in updated_nodes)}."
                    if updated_nodes
                    else "추가로 더 짧아진 인접 도로가 없습니다."
                )
                desc = (
                    f"후보 도로 중 최소 비용 간선 ({selected_edge['u']} — {u}, {selected_edge['weight']}{req.unit})을 "
                    f"탐욕적으로 선택해 {u}({label_map[u]})을(를) 연결했습니다. {relax_txt}"
                )

            steps.append(
                make_snapshot(
                    step_idx=step_counter,
                    phase="complete" if is_last else "select",
                    title=title,
                    description=desc,
                    current_node=u,
                    selected_edge=selected_edge,
                    updated_nodes=updated_nodes,
                    step_start_ts=step_ts,
                )
            )
    else:
        # 선형 배열 탐색 기반 O(V^2) 구현
        while len(visited_set) < v_count:
            step_ts = time.perf_counter()

            # 1) 미방문 거점 중 최소 key 값을 가진 정점을 선형 탐색(O(V))
            u: Optional[str] = None
            min_key = math.inf
            for candidate in node_order:
                operations += 1  # 정점 비교 연산
                if candidate not in visited_set and key[candidate] < min_key:
                    min_key = key[candidate]
                    u = candidate

            # 더 이상 도달 가능한 미방문 거점이 없으면(비연결 그래프) 탐색 중단
            if u is None:
                break

            step_counter += 1
            visited_set.add(u)
            visited_order.append(u)

            selected_edge = None
            if parent[u] is not None:
                selected_edge = {
                    "u": parent[u],
                    "v": u,
                    "weight": round(min_key, 2),
                }
                mst_edges.append(selected_edge)
                total_cost = round(total_cost + min_key, 2)

            # 2) 새로 편입된 거점 u의 인접 미방문 거점 key 갱신
            updated_nodes = []
            for neighbor, weight in adj[u]:
                operations += 1  # 인접 간선 비교 연산
                if neighbor not in visited_set and weight < key[neighbor]:
                    key[neighbor] = weight
                    parent[neighbor] = u
                    operations += 1  # Key 갱신 연산
                    updated_nodes.append(neighbor)

            is_last = len(visited_set) == v_count
            if selected_edge is None:
                title = f"Step {step_counter} · 출발 거점 {u} 편입"
                relax_txt = (
                    ", ".join(f"{n}={key[n]}{req.unit}" for n in updated_nodes)
                    if updated_nodes
                    else "인접 미방문 거점 없음"
                )
                desc = (
                    f"[배열 탐색 O(V²)] 출발 거점 {u}({label_map[u]})을(를) MST에 편입하고 "
                    f"인접 도로 비용을 갱신했습니다 ({relax_txt})."
                )
            else:
                title = (
                    f"Step {step_counter} · 도로 ({selected_edge['u']} — {u}, "
                    f"{selected_edge['weight']}{req.unit}) 확정"
                )
                relax_txt = (
                    f"인접 거점 Key 갱신: {', '.join(f'{n}={key[n]}{req.unit}' for n in updated_nodes)}."
                    if updated_nodes
                    else "추가로 더 짧아진 인접 도로가 없습니다."
                )
                desc = (
                    f"[배열 탐색 O(V²)] 미방문 거점 전수 비교로 최소 비용 도로 "
                    f"({selected_edge['u']} — {u}, {selected_edge['weight']}{req.unit})을 선택했습니다. {relax_txt}"
                )

            steps.append(
                make_snapshot(
                    step_idx=step_counter,
                    phase="complete" if is_last else "select",
                    title=title,
                    description=desc,
                    current_node=u,
                    selected_edge=selected_edge,
                    updated_nodes=updated_nodes,
                    step_start_ts=step_ts,
                )
            )

    # 최종 요약 메타데이터 산출
    total_elapsed_ms = round((time.perf_counter() - total_start_time) * 1000.0, 4)
    unreachable_nodes = [nid for nid in node_order if nid not in visited_set]
    is_connected = len(unreachable_nodes) == 0

    return {
        "ok": True,
        "graph": {
            "nodes": normalized_nodes,
            "edges": [{"u": e.u, "v": e.v, "weight": e.weight} for e in req.edges],
            "start_node": req.start_node,
            "algorithm_mode": req.algorithm_mode,
            "unit": req.unit,
        },
        "summary": {
            "is_connected": is_connected,
            "unreachable_nodes": unreachable_nodes,
            "vertex_count": v_count,
            "edge_count": e_count,
            "mst_edge_count": len(mst_edges),
            "total_cost": round(total_cost, 2),
            "total_steps": len(steps) - 1,
            "total_elapsed_ms": total_elapsed_ms,
            "total_operations": operations,
            "complexity": build_complexity_meta(
                mode=req.algorithm_mode,
                v_count=v_count,
                e_count=e_count,
                operations=operations,
                step_idx=len(steps) - 1,
                expected_steps=expected_steps,
            ),
        },
        "steps": steps,
    }


# =============================================================================
# 5. HTTP API 엔드포인트 정의
# =============================================================================


@app.get("/", summary="루트 상태 확인")
@app.get("/health", summary="GAS 및 Cloud Run 헬스체크")
def health_check() -> Dict[str, object]:
    """
    GAS 웹앱 시작 연결 확인 및 Cloud Run 스모크 테스트용 헬스체크 엔드포인트입니다.
    """
    return {
        "status": "ok",
        "service": "topoprim-navigation-api",
        "version": "1.0.0",
        "gemini_api_key_loaded": bool(os.getenv("GEMINI_API_KEY")),
    }


@app.post("/api/prim/run", summary="사용자 입력 도로망 프림(Prim) MST 탐색")
def api_run_prim(request: PrimRequest) -> Dict[str, object]:
    """
    사용자가 입력한 거점·도로 간선·출발 거점을 검증한 뒤
    프림(Prim) 알고리즘의 단계별 스냅샷과 히스토그램 데이터를 반환합니다.
    """
    try:
        return run_prim_with_snapshots(request)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"프림 알고리즘 연산 중 오류 발생: {exc}") from exc


@app.post("/api/prim/generate", summary="네비게이션 도로망 자동 생성 및 프림 탐색 실행")
def api_generate_and_run_prim(request: GenerateGraphRequest) -> Dict[str, object]:
    """
    지정된 거점 수로 연결성이 보장된 네비게이션 도로망을 생성하고,
    생성된 그래프에 대해 즉시 프림(Prim) 알고리즘 단계별 스냅샷을 계산해 반환합니다.
    """
    try:
        generated_req = generate_navigation_graph(request)
        return run_prim_with_snapshots(generated_req)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"도로망 생성 및 탐색 중 오류 발생: {exc}") from exc


# =============================================================================
# 6. 로컬 개발 실행 진입점 가드
# =============================================================================

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
