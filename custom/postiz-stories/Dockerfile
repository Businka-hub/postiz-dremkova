FROM python:3.12-alpine
RUN pip install --no-cache-dir "psycopg[binary]==3.2.*" "pillow==11.*"
COPY stories.py /stories.py
VOLUME /data
CMD ["python", "-u", "/stories.py"]
