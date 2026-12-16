FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=7000 \
    TOKEN_FILE=/data/token.json

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY addon_server.py tg_to_drive.py ./

# token.json (or a service-account file) lives in a mounted volume, never in the image
VOLUME /data
EXPOSE 7000

HEALTHCHECK --interval=60s --timeout=5s --retries=3 \
  CMD python -c "import os,urllib.request as u; s=os.environ.get('ADDON_SECRET','').strip('/'); u.urlopen('http://127.0.0.1:%s/%smanifest.json' % (os.environ.get('PORT','7000'), s+'/' if s else ''))" || exit 1

# Series come from the SERIES env var (see docker-compose.yml / .env)
CMD ["python", "addon_server.py"]
