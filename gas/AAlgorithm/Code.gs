/**
 * Cartographic A* Lab — Google Apps Script 백엔드 프록시 (Code.gs)
 *
 * 역할 및 아키텍처 분리:
 * 1. 웹앱 HTML 템플릿(index.html) 렌더링 및 분리된 스타일 시트(style.html) 주입
 * 2. PropertiesService를 통한 Python FastAPI(Cloud Run) 서버 URL 안전 보관
 *    (프론트엔드 HTML/JS 코드에 백엔드 URL을 직접 노출·하드코딩하지 않음)
 * 3. 모든 Python 서버 통신은 반드시 UrlFetchApp.fetch()를 통해 GAS 서버 측에서 중계:
 *    - GET  /health              : 실시간 서버 헬스체크 및 지연 시간 측정
 *    - POST /api/astar/run       : 사용자 입력 거점·도로·출발/목적지 기반 A* 탐색
 *    - POST /api/astar/generate  : 연결성 보장 네비게이션 도로망 자동 생성 + A* 탐색
 * 4. Cloud Run 배포 자동화 웹훅(doPost)으로 PYTHON_SERVER_URL 자동 동기화 지원
 */

var PYTHON_SERVER_URL_KEY = 'PYTHON_SERVER_URL';

// =============================================================================
// 1. 웹앱 진입점(doGet), HTML Include 유틸리티, 배포 URL 동기화 웹훅(doPost)
// =============================================================================

/**
 * GAS 웹앱 GET 요청 처리기
 * index.html 내부의 <?!= include('style'); ?> 구문을 평가해 style.html을 주입합니다.
 *
 * @param {GoogleAppsScript.Events.DoGet} e - HTTP GET 이벤트 객체
 * @returns {GoogleAppsScript.HTML.HtmlOutput} 렌더링된 웹앱 HTML 출력
 */
function doGet(e) {
  var template = HtmlService.createTemplateFromFile('index');
  return template
    .evaluate()
    .setTitle('Cartographic A* Lab — A* 네비게이션 최단 경로 시각화')
    .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.ALLOWALL)
    .addMetaTag('viewport', 'width=device-width, initial-scale=1.0');
}

/**
 * HTML 템플릿 내부에서 분리된 파일(style.html 등)을 삽입하기 위한 헬퍼 함수
 *
 * @param {string} filename - 확장자를 제외한 GAS HTML 파일명
 * @returns {string} 해당 파일의 원문 HTML/CSS 문자열
 */
function include(filename) {
  return HtmlService.createHtmlOutputFromFile(filename).getContent();
}

/**
 * Cloud Run 배포 파이프라인(GitHub Actions 등)에서 전달된 서비스 URL을
 * Script Properties(PYTHON_SERVER_URL)에 자동 저장하는 웹훅 엔드포인트
 *
 * @param {GoogleAppsScript.Events.DoPost} e - HTTP POST 이벤트 객체
 * @returns {GoogleAppsScript.Content.TextOutput} JSON 결과 응답
 */
function doPost(e) {
  try {
    var rawBody = e && e.postData && e.postData.contents ? e.postData.contents : '{}';
    var body = JSON.parse(rawBody);
    var incomingUrl = String(body.serviceUrl || body.pythonServerUrl || body.url || '').trim();

    if (!incomingUrl || !/^https?:\/\//i.test(incomingUrl)) {
      return ContentService.createTextOutput(
        JSON.stringify({ ok: false, message: '유효한 http/https serviceUrl이 필요합니다.' })
      ).setMimeType(ContentService.MimeType.JSON);
    }

    var normalized = incomingUrl.replace(/\/+$/, '');
    PropertiesService.getScriptProperties().setProperty(PYTHON_SERVER_URL_KEY, normalized);

    return ContentService.createTextOutput(
      JSON.stringify({
        ok: true,
        serviceName: body.serviceName || 'aalgorithm',
        savedKey: PYTHON_SERVER_URL_KEY,
        savedUrl: normalized
      })
    ).setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService.createTextOutput(
      JSON.stringify({
        ok: false,
        message: err && err.message ? err.message : '웹훅 처리 중 오류가 발생했습니다.'
      })
    ).setMimeType(ContentService.MimeType.JSON);
  }
}

// =============================================================================
// 2. Python FastAPI 서버 URL 관리 및 연결 제어 (PropertiesService + /health)
// =============================================================================

/**
 * 스크립트 속성에서 Python FastAPI 서버 기본 URL을 읽어옵니다.
 * Config.gs의 DEFAULT_PYTHON_SERVER_URL이 존재하는 경우 최초 1회 폴백으로 활용합니다.
 *
 * @returns {string} 정규화된 서버 URL (미설정 시 빈 문자열)
 */
function getPythonServerUrl_() {
  var props = PropertiesService.getScriptProperties();
  var raw = props.getProperty(PYTHON_SERVER_URL_KEY);
  if (raw && raw.trim()) {
    return raw.trim().replace(/\/+$/, '');
  }
  if (typeof DEFAULT_PYTHON_SERVER_URL === 'string' && DEFAULT_PYTHON_SERVER_URL.trim()) {
    var fallback = DEFAULT_PYTHON_SERVER_URL.trim().replace(/\/+$/, '');
    props.setProperty(PYTHON_SERVER_URL_KEY, fallback);
    return fallback;
  }
  return '';
}

/**
 * 사용자가 상단 서버 설정 바에서 Python FastAPI / Cloud Run URL을 저장할 때 호출됩니다.
 * 저장 직후 /health 연결 점검 결과를 반환합니다.
 *
 * @param {string} url - 등록할 FastAPI 서버 URL
 * @returns {Object} 저장 및 연결 확인 결과
 */
function savePythonServerUrl(url) {
  var cleaned = String(url || '').trim().replace(/\/+$/, '');
  if (!cleaned || !/^https?:\/\//i.test(cleaned)) {
    return {
      connected: false,
      status: 'error',
      httpStatus: 0,
      message: '올바른 http:// 또는 https:// 형식의 서버 URL을 입력해 주세요.',
      latencyMs: 0
    };
  }

  PropertiesService.getScriptProperties().setProperty(PYTHON_SERVER_URL_KEY, cleaned);
  return connectPythonServer();
}

/**
 * FastAPI 서버의 GET /health 엔드포인트를 UrlFetchApp으로 호출해 연결 상태를 확인합니다.
 * 웹앱 초기 로드 시 자동 호출되며, '연결하기' 버튼 수동 재연결에도 사용됩니다.
 *
 * @returns {Object} 연결 상태, HTTP 코드, 응답 지연 시간(latencyMs)
 */
function connectPythonServer() {
  var baseUrl = getPythonServerUrl_();
  var startedAt = Date.now();

  if (!baseUrl) {
    return {
      connected: false,
      status: 'unconfigured',
      httpStatus: 0,
      message: 'PYTHON_SERVER_URL이 설정되지 않았습니다. 설정 아이콘에서 서버 URL을 등록하세요.',
      latencyMs: 0
    };
  }

  try {
    var endpoint = baseUrl + '/health';
    var response = UrlFetchApp.fetch(endpoint, {
      method: 'get',
      muteHttpExceptions: true,
      followRedirects: true
    });

    var code = response.getResponseCode();
    var latencyMs = Date.now() - startedAt;
    var isOk = code >= 200 && code < 300;

    return {
      connected: isOk,
      status: isOk ? 'connected' : 'error',
      httpStatus: code,
      message: isOk ? 'FastAPI 서버 연결됨' : '서버 응답 오류 (HTTP ' + code + ')',
      latencyMs: latencyMs
    };
  } catch (err) {
    return {
      connected: false,
      status: 'unreachable',
      httpStatus: 0,
      message: err && err.message ? '서버 연결 실패: ' + err.message : 'Python 서버에 연결할 수 없습니다.',
      latencyMs: Date.now() - startedAt
    };
  }
}

/**
 * 사용자가 '연결끊기' 버튼을 눌렀을 때 클라이언트 연결 세션을 해제합니다.
 *
 * @returns {Object} 연결 해제 상태 객체
 */
function disconnectPythonServer() {
  return {
    connected: false,
    status: 'disconnected',
    httpStatus: 0,
    message: 'Python 서버 연결이 해제되었습니다.',
    latencyMs: 0
  };
}

// =============================================================================
// 3. FastAPI A* 알고리즘 API 프록시 (UrlFetchApp 전담 통신 계층)
// =============================================================================

/**
 * FastAPI POST JSON 요청을 공통 처리하고 표준화된 결과 객체를 반환하는 내부 헬퍼
 *
 * @param {string} path - API 경로 (예: '/api/astar/run')
 * @param {Object} payload - 요청 JSON 본문
 * @returns {Object} { ok, data, error, httpStatus, latencyMs }
 */
function postToPythonServer_(path, payload) {
  var baseUrl = getPythonServerUrl_();
  var startedAt = Date.now();

  if (!baseUrl) {
    return {
      ok: false,
      data: null,
      httpStatus: 0,
      latencyMs: 0,
      error: 'PYTHON_SERVER_URL 스크립트 속성이 설정되지 않았습니다. 상단 설정(⚙) 버튼에서 Cloud Run/FastAPI URL을 등록해 주세요.'
    };
  }

  try {
    var endpoint = baseUrl + path;
    var response = UrlFetchApp.fetch(endpoint, {
      method: 'post',
      contentType: 'application/json',
      payload: JSON.stringify(payload || {}),
      muteHttpExceptions: true,
      followRedirects: true
    });

    var code = response.getResponseCode();
    var text = response.getContentText();
    var latencyMs = Date.now() - startedAt;

    var parsed = null;
    try {
      parsed = text ? JSON.parse(text) : null;
    } catch (parseErr) {
      parsed = null;
    }

    if (code >= 200 && code < 300 && parsed) {
      return {
        ok: true,
        data: parsed,
        httpStatus: code,
        latencyMs: latencyMs,
        error: null
      };
    }

    // FastAPI / Pydantic 검증 에러(422) 메시지 추출
    var errorMsg = '서버 요청 실패 (HTTP ' + code + ')';
    if (parsed && parsed.detail) {
      if (typeof parsed.detail === 'string') {
        errorMsg = parsed.detail;
      } else if (Array.isArray(parsed.detail) && parsed.detail.length > 0) {
        errorMsg = parsed.detail
          .map(function (item) {
            return item.msg || JSON.stringify(item);
          })
          .join(' / ');
      }
    }

    return {
      ok: false,
      data: null,
      httpStatus: code,
      latencyMs: latencyMs,
      error: errorMsg
    };
  } catch (err) {
    return {
      ok: false,
      data: null,
      httpStatus: 0,
      latencyMs: Date.now() - startedAt,
      error: err && err.message ? '네트워크 통신 오류: ' + err.message : 'Python 서버 호출 중 예기치 않은 오류가 발생했습니다.'
    };
  }
}

/**
 * 사용자가 직접 입력한 거점·도로 간선·출발/목적지 거점 데이터를 FastAPI(/api/astar/run)로 전달해
 * A* 최단 경로 탐색 스냅샷 및 거점 비용 히스토그램을 반환합니다.
 *
 * @param {Object} payload - { nodes, edges, start_node, goal_node, heuristic, unit }
 * @returns {Object} 표준화된 API 응답 객체
 */
function runAStarAlgorithm(payload) {
  if (!payload || !Array.isArray(payload.nodes) || payload.nodes.length < 2) {
    return {
      ok: false,
      data: null,
      httpStatus: 400,
      latencyMs: 0,
      error: '최소 2개 이상의 거점(교차로·지점)을 입력해 주세요.'
    };
  }

  if (!Array.isArray(payload.edges) || payload.edges.length < 1) {
    return {
      ok: false,
      data: null,
      httpStatus: 400,
      latencyMs: 0,
      error: '최소 1개 이상의 도로 간선을 입력해 주세요.'
    };
  }

  if (!payload.start_node || !payload.goal_node) {
    return {
      ok: false,
      data: null,
      httpStatus: 400,
      latencyMs: 0,
      error: '출발 거점(Start)과 목적지 거점(Goal)을 모두 지정해 주세요.'
    };
  }

  if (String(payload.start_node).trim() === String(payload.goal_node).trim()) {
    return {
      ok: false,
      data: null,
      httpStatus: 400,
      latencyMs: 0,
      error: '출발 거점과 목적지 거점은 서로 다른 거점이어야 합니다.'
    };
  }

  return postToPythonServer_('/api/astar/run', payload);
}

/**
 * 사용자가 '도로망 자동 생성' 버튼을 눌렀을 때 FastAPI(/api/astar/generate)를 호출해
 * 연결성이 보장된 네비게이션 도로망을 생성하고 A* 최단 경로 탐색 스냅샷을 반환합니다.
 *
 * @param {Object} options - { node_count, heuristic, unit }
 * @returns {Object} 표준화된 API 응답 객체
 */
function generateAndRunAStar(options) {
  var safeOptions = {
    node_count: Number(options && options.node_count ? options.node_count : 8),
    heuristic: (options && options.heuristic) || 'euclidean',
    unit: (options && options.unit) || 'km'
  };

  return postToPythonServer_('/api/astar/generate', safeOptions);
}
