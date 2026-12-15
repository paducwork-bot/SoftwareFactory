# Trusted operator build only. The Mission runner never builds upstream Dockerfiles.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN python -m pip install --disable-pip-version-check --only-binary=:all: --no-cache-dir \
    annotated-types==0.8.0 anyio==4.16.0 asgiref==3.13.0 click==8.5.1 Django==5.2.9 \
    fastapi==0.116.2 h11==0.16.0 idna==3.22 psycopg==3.2.10 psycopg-binary==3.2.10 \
    pydantic==2.14.4 pydantic_core==2.50.5 redis==6.4.0 sqlparse==0.6.1 starlette==0.48.0 \
    typing-inspection==0.4.5 typing_extensions==4.16.0 uvicorn==0.35.0
