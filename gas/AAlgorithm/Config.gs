/**
 * Cloud Run 배포 URL 동기화 설정 파일 (Config.gs)
 * github-cloudrun-setup Step 6에 의해 배포된 Cloud Run 서비스 URL이 자동 기입됩니다.
 * PropertiesService('PYTHON_SERVER_URL')가 우선 적용되며, 미설정 시 이 값을 기본값으로 사용합니다.
 */
var DEFAULT_PYTHON_SERVER_URL = 'https://aalgorithm-navigation-server-epaw6mtefq-du.a.run.app';
