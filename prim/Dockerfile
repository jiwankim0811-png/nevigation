# Python 3.12 슬림 이미지 기반 Cloud Run 배포용 Dockerfile
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

# 의존성 선설치 (도커 레이어 캐시 최적화)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 서버 소스 복사
COPY main.py .

EXPOSE 8080

# Cloud Run 환경 변수 PORT(기본 8080)로 FastAPI 실행
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8080}"]
